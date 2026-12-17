"""弹幕保鲜与分集占位修复的回归测试（v2.9.5 架构）。"""
import asyncio
import inspect
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import select

import src.api.dandan.comments as dandan_comments_api
import src.fork_freshness as ff
import src.tasks as tasks_pkg
from src.db.orm_models import Anime, AnimeSource, Episode
from src.internal_tasks import BasePollingTask
from src.schemas.dandan import Comment, CommentResponse
from src.workflows.danmaku import predownload_flow

T0 = datetime(2026, 9, 29, 19, 0, 0)


class FakeTaskManager:
    def __init__(self):
        self.calls = []
        self.factories = []
        self.busy = set()

    async def submit_task(self, factory, title, unique_key=None, **kw):
        if unique_key in self.busy:
            raise HTTPException(status_code=409, detail="dup")
        self.calls.append((title, unique_key))
        self.factories.append(factory)
        return "task-id", asyncio.Event()


class FakeConfig:
    def __init__(self, values=None):
        self.values = values or {}

    async def get(self, key, default=None):
        return self.values.get(key, default)


async def _rows(sf):
    async with sf() as s:
        return {r["item_id"]: dict(r) for r in (await s.execute(select(ff._schedule))).mappings().all()}


async def _heal_rows(sf):
    async with sf() as s:
        return {r["episode_id"]: dict(r) for r in (await s.execute(select(ff._heal))).mappings().all()}


async def _add_source(sf, title, counts, fetched, item_ids=None, kind="tv_series", source_no=1):
    async with sf() as s:
        a = Anime(title=title, type=kind, season=1, createdAt=T0)
        s.add(a)
        await s.flush()
        src = AnimeSource(animeId=a.id, sourceOrder=1, providerName="tencent", mediaId=f"m{source_no}", createdAt=T0)
        s.add(src)
        await s.flush()
        ids = {}
        for idx, c in counts.items():
            eid = 25000000000000 + source_no * 10000 + idx
            s.add(
                Episode(
                    id=eid,
                    sourceId=src.id,
                    title=f"第 {idx} 集",
                    episodeIndex=idx,
                    providerEpisodeId=f"p{idx}",
                    commentCount=c,
                    fetchedAt=fetched.get(idx),
                    mediaServerEpisodeId=(item_ids or {}).get(idx),
                )
            )
            ids[idx] = eid
        await s.commit()
        return ids


async def _set_episode(sf, eid, **values):
    async with sf() as s:
        e = await s.get(Episode, eid)
        for k, v in values.items():
            setattr(e, k, v)
        await s.commit()


def test_freshness_pure_logic():
    today = date(2026, 9, 29)
    assert ff.choose_plan("Episode", today, today) == (ff.FULL_PLAN, False)
    assert ff.choose_plan("Episode", today - timedelta(days=3), today) == (ff.LATE_PLAN, False)
    assert ff.choose_plan("Episode", today - timedelta(days=14), today) is not None
    assert ff.choose_plan("Episode", today - timedelta(days=15), today) is None
    assert ff.choose_plan("Episode", None, today) is None
    assert ff.choose_plan("Episode", today + timedelta(days=1), today) == (ff.FULL_PLAN, False)
    assert ff.choose_plan("Movie", today - timedelta(days=30), today) == (ff.FULL_PLAN, False)
    assert ff.choose_plan("Movie", today - timedelta(days=90), today) == (ff.PROBE_PLAN, True)
    assert ff.choose_plan("Movie", None, today) == (ff.PROBE_PLAN, True)
    assert ff.choose_plan("Season", today, today) is None
    assert ff.choose_plan("Series", today, today) is None

    p = ff.FULL_PLAN
    assert ff.due_stage(p, 0, T0, T0 + timedelta(minutes=59)) is None
    assert ff.due_stage(p, 0, T0, T0 + timedelta(hours=1)) == 0
    assert ff.due_stage(p, 1, T0, T0 + timedelta(hours=9)) == 3
    assert ff.due_stage(p, 0, T0, T0 + timedelta(days=30)) == len(p) - 1
    assert ff.due_stage(p, len(p), T0, T0 + timedelta(days=30)) is None

    now = T0
    hot = dict(in_hot_window=True, healed_recently=False)
    cold = dict(in_hot_window=False, healed_recently=False)
    assert ff.should_refresh_next(30000, 11000, now - timedelta(hours=2), now, **hot)
    assert not ff.should_refresh_next(30000, 11000, now - timedelta(minutes=30), now, **hot)
    assert ff.should_refresh_next(29522, 15906, now - timedelta(days=2), now, **cold)
    assert not ff.should_refresh_next(29522, 15906, now - timedelta(hours=5), now, **cold)
    assert not ff.should_refresh_next(29522, 25875, now - timedelta(days=2), now, **cold)
    assert not ff.should_refresh_next(29522, 15906, now - timedelta(days=2), now, in_hot_window=False, healed_recently=True)
    assert not ff.should_refresh_next(1500, 500, now - timedelta(days=2), now, **cold)
    assert not ff.should_refresh_next(29522, 0, now - timedelta(days=2), now, **cold)
    assert not ff.should_refresh_next(29522, 100, None, now, **cold)

    old = now - timedelta(days=3)
    real = [29853, 29623, 28458, 31836, 29522, 15906, 15818, 25875, 11344, 417]
    eps = [ff.EpisodeStat(i, 30 + i, c, old) for i, c in enumerate(real)]
    eps[8].fetched_at = eps[9].fetched_at = now - timedelta(hours=1)
    assert sorted(e.index for e in ff.find_thin(eps, now)) == [35, 36]
    assert ff.find_thin([ff.EpisodeStat(i, i, c, old) for i, c in enumerate([30000, 100, 30000])], now) == []
    assert ff.find_thin([ff.EpisodeStat(i, i, c, old) for i, c in enumerate([1500, 1400, 100, 1600, 1500])], now) == []
    assert [e.index for e in ff.find_thin([ff.EpisodeStat(i, i, c, old) for i, c in enumerate([30000, 0, 29000, 31000, 9000, 30000])], now)] == [4]


@pytest.mark.asyncio
async def test_freshness_db_lifecycle(db_env, monkeypatch):
    sf = db_env.sf
    tm = FakeTaskManager()
    deps = ff._Deps(sf, tm, None, None, FakeConfig())

    # 1. 入库登记
    monkeypatch.setattr(ff, "get_now", lambda: T0)
    ep = {"ItemType": "Episode", "SeriesName": "兰香如故", "SeasonNumber": 1, "EpisodeNumber": 38, "Name": "第 38 集", "PremiereDate": "2026-09-29"}
    await ff.register_ingest(sf, {**ep, "ItemId": "item38"})
    await ff.register_ingest(sf, {**ep, "ItemId": "item38"})
    await ff.register_ingest(sf, {**ep, "ItemId": "itemold", "EpisodeNumber": 1, "PremiereDate": "2026-08-01"})
    await ff.register_ingest(sf, {**ep, "ItemId": "itemlate", "EpisodeNumber": 36, "PremiereDate": "2026-09-25"})
    await ff.register_ingest(sf, {**ep, "ItemId": None})
    await ff.register_ingest(sf, {"ItemType": "Movie", "Name": "无双", "ItemId": "movie1", "PremiereDate": "2018-09-30"})
    await ff.register_ingest(sf, {"ItemType": "Season", "Name": "第 1 季", "ItemId": "season1", "PremiereDate": "2026-09-29"})
    await ff.register_ingest(sf, {"ItemType": "Episode", "SeriesName": "坏数据", "ItemId": "bad", "PremiereDate": "not-a-date", "SeasonNumber": "x"})
    r = await _rows(sf)
    assert sorted(r) == ["item38", "itemlate", "movie1"]
    assert r["item38"]["plan"] == "1,2,4,8,16,24,48,72,168"
    assert r["item38"]["next_refresh_at"] == T0 + timedelta(hours=1)
    assert r["item38"]["label"] == "兰香如故 S01E38"
    assert r["itemlate"]["plan"] == "24,168" and not r["itemlate"]["probe"]
    assert r["movie1"]["plan"] == "24" and r["movie1"]["probe"] and r["movie1"]["label"] == "无双"

    # 2. 到期处理
    async with sf() as s:
        await ff._process_due(s, deps, T0 + timedelta(minutes=30))
    assert tm.calls == [] and (await _rows(sf))["item38"]["stage"] == 0

    async with sf() as s:
        await ff._process_due(s, deps, T0 + timedelta(hours=1, minutes=3))
    r = await _rows(sf)
    assert tm.calls == [] and r["item38"]["stage"] == 0 and r["item38"]["next_refresh_at"] == T0 + timedelta(hours=1, minutes=33)

    ids = await _add_source(sf, "兰香如故", {37: 25875, 38: 11344}, {37: T0 - timedelta(days=1), 38: T0 + timedelta(minutes=4)}, {38: "item38", 36: "itemlate"})
    async with sf() as s:
        await ff._process_due(s, deps, T0 + timedelta(hours=1, minutes=35))
    r = await _rows(sf)
    assert tm.calls == [("弹幕保鲜: 兰香如故 S01E38（入库后第 1 小时）", f"refresh-episode-{ids[38]}")]
    assert r["item38"]["stage"] == 1 and r["item38"]["next_refresh_at"] == T0 + timedelta(hours=2) and r["item38"]["last_count"] == 11344

    tm.calls.clear()
    await _set_episode(sf, ids[38], fetchedAt=T0 + timedelta(hours=1, minutes=36), commentCount=14000)
    async with sf() as s:
        await ff._process_due(s, deps, T0 + timedelta(hours=9))
    r = await _rows(sf)
    assert [c[0] for c in tm.calls] == ["弹幕保鲜: 兰香如故 S01E38（入库后第 8 小时）"]
    assert r["item38"]["stage"] == 4 and r["item38"]["next_refresh_at"] == T0 + timedelta(hours=16)

    tm.calls.clear()
    await _set_episode(sf, ids[38], fetchedAt=T0 + timedelta(hours=15, minutes=50))
    async with sf() as s:
        await ff._process_due(s, deps, T0 + timedelta(hours=16))
    r = await _rows(sf)
    assert tm.calls == [] and r["item38"]["stage"] == 5

    tm.calls.clear()
    tm.busy.add(f"refresh-episode-{ids[38]}")
    await _set_episode(sf, ids[38], fetchedAt=T0 + timedelta(hours=16))
    async with sf() as s:
        await ff._process_due(s, deps, T0 + timedelta(hours=24))
    r = await _rows(sf)
    assert tm.calls == [] and r["item38"]["stage"] == 6
    tm.busy.clear()

    async with sf() as s:
        await ff._process_due(s, deps, T0 + timedelta(days=8))
    r = await _rows(sf)
    assert r["item38"]["stage"] == 9 and r["item38"]["next_refresh_at"] is None and r["item38"]["note"] == "已完成"
    assert r["itemlate"]["next_refresh_at"] is None and r["itemlate"]["note"] == "库里没有对应的弹幕"

    # 3. 电影试探
    tm.calls.clear()
    async with sf() as s:
        await s.execute(ff._schedule.delete().where(ff._schedule.c.item_id == "movie1"))
        await s.commit()
    await ff.register_ingest(sf, {"ItemType": "Movie", "Name": "无双", "ItemId": "movie1", "PremiereDate": "2018-09-30"})
    mids = await _add_source(sf, "无双", {1: 20000}, {1: T0}, {1: "movie1"}, kind="movie", source_no=2)
    await ff.register_ingest(sf, {"ItemType": "Movie", "Name": "新电影", "ItemId": "movie2", "PremiereDate": None})
    m2 = await _add_source(sf, "新电影", {1: 5000}, {1: T0}, {1: "movie2"}, kind="movie", source_no=3)
    async with sf() as s:
        await ff._process_due(s, deps, T0 + timedelta(hours=24, minutes=1))
    r = await _rows(sf)
    assert sorted(c[0] for c in tm.calls) == ["弹幕保鲜: 新电影（入库后第 24 小时）", "弹幕保鲜: 无双（入库后第 24 小时）"]
    assert r["movie1"]["stage"] == 1 and r["movie1"]["next_refresh_at"] == T0 + timedelta(hours=24, minutes=21) and r["movie1"]["last_count"] == 20000

    await _set_episode(sf, mids[1], commentCount=20300)
    await _set_episode(sf, m2[1], commentCount=9000)
    tm.calls.clear()
    async with sf() as s:
        await ff._process_due(s, deps, T0 + timedelta(hours=24, minutes=25))
    r = await _rows(sf)
    assert r["movie1"]["next_refresh_at"] is None and r["movie1"]["note"] == "弹幕已不再增长"
    assert r["movie2"]["plan"] == "24,72,168,336" and not r["movie2"]["probe"] and r["movie2"]["next_refresh_at"] == T0 + timedelta(hours=72) and tm.calls == []
    async with sf() as s:
        await ff._process_due(s, deps, T0 + timedelta(hours=72, minutes=1))
    assert [c[0] for c in tm.calls] == ["弹幕保鲜: 新电影（入库后第 72 小时）"]

    # 4. 播放时刷新下一集
    tm.calls.clear()
    now = T0 + timedelta(hours=3)
    monkeypatch.setattr(ff, "get_now", lambda: now)
    await ff.register_ingest(sf, {**ep, "ItemId": "hot40", "EpisodeNumber": 40})
    real = {30: 29853, 31: 29623, 32: 28458, 33: 31836, 34: 29522, 35: 15906, 36: 15818, 39: 0, 40: 9000, 41: 28000}
    fetched = {i: now - timedelta(days=3) for i in real}
    fetched[40] = now - timedelta(hours=2)
    fetched[41] = now - timedelta(minutes=30)
    play = await _add_source(sf, "连看测试", real, fetched, {40: "hot40"}, source_no=4)
    args = (sf, tm, None, None, FakeConfig())

    await ff.on_play(play[34], *args)
    assert tm.calls == [("弹幕保鲜: 连看测试 S01E35（播放上一集时刷新）", f"refresh-episode-{play[35]}")]
    assert play[35] in await _heal_rows(sf)
    tm.calls.clear()
    await ff.on_play(play[34], *args)
    assert tm.calls == []
    ff._play_seen.clear()
    await ff.on_play(play[34], *args)
    assert tm.calls == []
    await ff.on_play(play[30], *args)
    assert tm.calls == []
    await ff.on_play(play[36], *args)
    assert tm.calls == []
    await ff.on_play(play[39], *args)
    assert [c[0] for c in tm.calls] == ["弹幕保鲜: 连看测试 S01E40（播放上一集时刷新）"]
    assert play[40] not in await _heal_rows(sf)
    tm.calls.clear()
    await ff.on_play(play[40], *args)
    assert tm.calls == []
    await ff.on_play(999, *args)
    assert tm.calls == []
    ff._play_seen.clear()
    await ff.on_play(play[34], sf, tm, None, None, FakeConfig({ff.ENABLED_KEY: "false"}))
    assert tm.calls == []

    # 5. 夜间补抓
    tm.calls.clear()
    ff._play_seen.clear()
    async with sf() as s:
        await s.execute(ff._heal.delete())
        await s.commit()
    night = datetime(2026, 10, 3, 4, 10)
    await ff._heal_thin_episodes(deps, datetime(2026, 10, 3, 3, 59))
    assert tm.calls == []
    await ff._heal_thin_episodes(deps, night)
    assert sorted(c[0] for c in tm.calls) == [
        "弹幕保鲜: 连看测试 S01E35（弹幕偏少，补抓）",
        "弹幕保鲜: 连看测试 S01E36（弹幕偏少，补抓）",
    ]
    h = await _heal_rows(sf)
    assert h[play[35]]["count_before"] == 15906 and h[play[36]]["count_before"] == 15818
    tm.calls.clear()
    await ff._heal_thin_episodes(deps, night + timedelta(minutes=5))
    assert tm.calls == []
    await ff._heal_thin_episodes(deps, night + timedelta(days=1))
    assert tm.calls == []
    await ff._heal_thin_episodes(deps, night + timedelta(days=31))
    assert len(tm.calls) == 2

    tm.calls.clear()
    async with sf() as s:
        await s.execute(ff._heal.delete())
        await s.commit()
    many = {i: (30000 if i % 2 else 9000) for i in range(1, 61)}
    await _add_source(sf, "大量偏少", many, {i: night - timedelta(days=5) for i in many}, source_no=5)
    await ff._heal_thin_episodes(deps, night + timedelta(days=40))
    assert len(tm.calls) == ff.HEAL_LIMIT

    # 6. 总开关 tick（v2.9.5 使用 app.state.config_service）
    class App:
        pass

    app = App()
    app.state = App()
    app.state.db_session_factory, app.state.task_manager = sf, tm
    app.state.scraper_manager = app.state.rate_limiter = None
    app.state.config_service = FakeConfig({ff.ENABLED_KEY: "false"})
    tm.calls.clear()
    monkeypatch.setattr(ff, "get_now", lambda: T0 + timedelta(days=400))
    await ff.tick(app)
    assert tm.calls == []
    app.state.config_service = FakeConfig()
    await ff.tick(app)


@pytest.mark.asyncio
async def test_episode_url_change_updates_provider_id_and_title(db_env):
    async with db_env.db.transaction():
        anime = await db_env.db.anime.create(title="占位测试", type="tv_series", season=1)
        src = await db_env.db.source.create(anime_id=anime.id, provider_name="tencent", media_id="m9", source_order=1)
        eid = await db_env.db.episode.create_episode_if_not_exists(
            anime.id, src.id, 39, "花絮", "https://v.qq.com/x/cover/c/trailer.html", "trailer"
        )

    async with db_env.db.transaction():
        await db_env.db.episode.create_episode_if_not_exists(anime.id, src.id, 39, "第 39 集", None, "failover")
        e = await db_env.db._session.get(Episode, eid)
        assert e.providerEpisodeId == "trailer" and e.title == "花絮"

    async with db_env.db.transaction():
        await db_env.db.episode.create_episode_if_not_exists(
            anime.id, src.id, 39, "第 39 集", "https://v.qq.com/x/cover/c/real.html", "real"
        )
        e = await db_env.db._session.get(Episode, eid)
        assert e.providerEpisodeId == "real"
        assert e.sourceUrl.endswith("real.html")
        assert e.title == "第 39 集"

    async with db_env.db.transaction():
        await db_env.db.episode.create_episode_if_not_exists(
            anime.id, src.id, 39, "别的标题", "https://v.qq.com/x/cover/c/real.html", "real"
        )
        e = await db_env.db._session.get(Episode, eid)
        assert e.title == "第 39 集"


@pytest.mark.asyncio
async def test_comments_route_invokes_on_play_without_touching_predownload_flow(db_env, monkeypatch):
    """播放钩子位于 /comment/{episodeId} 路由层，且不污染受完整性保护的 predownload_flow.py。"""
    # 1. predownload_flow.py 必须保持上游纯净，不得引用 fork_freshness
    predownload_src = (
        Path(__file__).resolve().parent.parent / "src" / "workflows" / "danmaku" / "predownload_flow.py"
    ).read_text(encoding="utf-8")
    assert "fork_freshness" not in predownload_src

    seen = []

    async def fake_on_play(current_episode_id, session_factory, task_manager, scraper_manager, rate_limiter, config_service):
        seen.append((current_episode_id, session_factory is db_env.sf, task_manager, scraper_manager, rate_limiter, config_service))

    async def fake_workflow(**kwargs):
        if kwargs["episodeId"] == 42:
            return CommentResponse(count=1, comments=[Comment(cid=1, p="1.0,1,25,16777215", m="hi")])
        return CommentResponse(count=0, comments=[])

    async def fake_timing_rules(result, *_a, **_kw):
        return result

    tm = FakeTaskManager()
    cfg = FakeConfig({"preDownloadNextEpisodeEnabled": "false"})
    mgr_sentinel = object()
    rl_sentinel = object()

    monkeypatch.setattr(dandan_comments_api, "freshness_on_play", fake_on_play)
    monkeypatch.setattr(dandan_comments_api, "workflow_get_comments_for_dandan", fake_workflow)
    monkeypatch.setattr(dandan_comments_api, "apply_playback_timing_rules", fake_timing_rules)
    monkeypatch.setattr(dandan_comments_api, "get_task_manager", lambda: tm)
    monkeypatch.setattr(dandan_comments_api, "get_scraper_manager", lambda: mgr_sentinel)
    monkeypatch.setattr(dandan_comments_api, "get_rate_limiter", lambda: rl_sentinel)
    monkeypatch.setattr(dandan_comments_api, "get_config_service", lambda: cfg)

    # 2. 有弹幕返回时，即便 preDownloadNextEpisodeEnabled=false 也会触发 on_play
    resp = await dandan_comments_api.get_comments_for_dandan(
        request=None, episodeId=42, chConvert=0, fromTime=0, withRelated=True,
        async_mode=False, offsetSeconds=None, mode=None, sourceDurationSeconds=None,
        targetDurationSeconds=None, token="tok",
    )
    assert resp.count == 1
    assert seen == [(42, True, tm, mgr_sentinel, rl_sentinel, cfg)]

    # 3. 空弹幕响应不触发 on_play
    seen.clear()
    empty_resp = await dandan_comments_api.get_comments_for_dandan(
        request=None, episodeId=99, chConvert=0, fromTime=0, withRelated=True,
        async_mode=False, offsetSeconds=None, mode=None, sourceDurationSeconds=None,
        targetDurationSeconds=None, token="tok",
    )
    assert empty_resp.count == 0
    assert seen == []

    # 4. predownload_next_episode_flow 本身在 preDownloadNextEpisodeEnabled=false 时直接返回 None 且不触碰 on_play
    res = await predownload_flow.predownload_next_episode_flow(
        current_episode_id=42,
        config_service=cfg,
        task_manager=tm,
        scraper_manager=None,
        rate_limiter=None,
    )
    assert res is None
    assert seen == []


@pytest.mark.asyncio
async def test_submit_refresh_passes_config_service_matching_signature(monkeypatch):
    captured = {}
    sig = inspect.signature(tasks_pkg.refresh_episode_task)
    assert "config_service" in sig.parameters

    async def fake_refresh(**kwargs):
        captured.update(kwargs)
        return "ok"

    monkeypatch.setattr(tasks_pkg, "refresh_episode_task", fake_refresh)
    tm = FakeTaskManager()
    cfg = FakeConfig()
    deps = ff._Deps(None, tm, "mgr", "rl", cfg)

    await ff._submit_refresh(deps, 77, "刷新测试")
    assert len(tm.factories) == 1
    await tm.factories[0]("sess", "cb")
    assert captured == {
        "episodeId": 77,
        "session": "sess",
        "manager": "mgr",
        "rate_limiter": "rl",
        "progress_callback": "cb",
        "config_service": cfg,
    }


def test_internal_task_auto_discovered():
    names = {cls.name for cls in BasePollingTask.get_all_tasks()}
    assert "fork_danmaku_freshness" in names
