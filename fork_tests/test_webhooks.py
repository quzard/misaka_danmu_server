"""Jellyfin Webhook 与按季探测编排的回归测试（覆盖 v2.9.5 解析层 + 编排层拆分）。"""
import asyncio
import json
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from fastapi import HTTPException
from sqlalchemy import select

import src.fork_freshness as ff
from src.services.webhook_service import WebhookService
from src.webhook import _jellyfin_fork
from src.webhook.jellyfin import JellyfinWebhook
from src.workflows import webhook_dispatch, webhook_receive, webhook_season_probe


class FakeConfig:
    def __init__(self, values=None):
        self.values = values or {}

    async def get(self, key, default=None):
        return self.values.get(key, default)


class SearchResult:
    def __init__(self, title, season, type="tv_series"):
        self.title = title
        self.season = season
        self.type = type


class FakeRequest:
    def __init__(self, body, content_type="application/json"):
        self._body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.headers = {"content-type": content_type}

    async def body(self):
        return self._body

    async def json(self):
        return json.loads(self._body)


async def _run_webhook(monkeypatch, body, config=None, content_type="application/json"):
    _jellyfin_fork._recent_triggers.clear()
    calls = []
    search_calls = []
    conflict_keys = set((config or {}).get("_conflict_keys", []))

    async def fake_search_all(scraper_manager, keywords, episode_info=None, max_results_per_source=None, *, metadata_manager=None):
        search_calls.append(list(keywords))
        return [
            SearchResult("兰香如故", 1),
            SearchResult("兰香如故 第二季", 2),
            SearchResult("兰香如故之外传", 3),
            SearchResult("兰香如故", 1, "movie"),
        ]

    async def fake_submit_webhook_search(event, context):
        if event.unique_key in conflict_keys:
            calls.append({"conflict": event.unique_key})
            raise HTTPException(status_code=409, detail="dup")
        calls.append({"title": event.task_title, "key": event.unique_key, "payload": event.payload})

    async def fake_delete_flow(**kwargs):
        calls.append({"delete": kwargs["item_type"], "server": kwargs["server_type"], "item_id": kwargs["item_id"]})

    monkeypatch.setattr(webhook_season_probe, "search_all", fake_search_all)
    monkeypatch.setattr(webhook_dispatch, "submit_webhook_search", fake_submit_webhook_search)
    monkeypatch.setattr(webhook_receive, "handle_webhook_delete_flow", fake_delete_flow)

    service = WebhookService({"jellyfin": JellyfinWebhook})
    ctx = webhook_dispatch.WebhookDispatchContext(
        task_manager=None,
        scraper_manager=None,
        metadata_manager=None,
        config_service=FakeConfig(config),
        ai_service=None,
        rate_limiter=None,
        title_recognition_manager=None,
    )

    bodies = body if isinstance(body, list) else [body]
    for item in bodies:
        await webhook_receive.receive_webhook_event(service, "jellyfin", FakeRequest(item, content_type), ctx)

    # 等待后台按季探测任务结束
    for _ in range(50):
        pending = list(webhook_season_probe._background_tasks)
        if not pending:
            break
        await asyncio.gather(*pending, return_exceptions=True)

    return calls, search_calls


JF_EP = {
    "NotificationType": "ItemAdded",
    "ItemType": "Episode",
    "Name": "第2集",
    "ItemId": "ep-1",
    "SeriesName": "兰香如故",
    "SeriesId": "series-1",
    "SeasonId": "season-1",
    "SeasonNumber": 1,
    "EpisodeNumber": 2,
    "Year": 2025,
    "PremiereDate": "2026-09-01",
    "Provider_tmdb": "123",
    "Provider_imdb": "tt1",
    "Provider_tvdb": "9",
}
JF_UD = {"NotificationType": "UserDataSaved", "NotificationUsername": "qiu", "Played": False, "Favorite": False, "Likes": False}
JF_SERIES = {"ItemType": "Series", "Name": "兰香如故", "ItemId": "series-1", "Year": 2025, "Provider_tmdb": "555", "Provider_Douban": "db1"}
JF_SEASON = {"ItemType": "Season", "Name": "第 2 季", "ItemId": "season-2", "SeriesName": "兰香如故", "SeriesId": "series-1", "SeasonNumber": 2, "Year": 2025}


def test_jellyfin_webhook_is_stateless_parser():
    handler = JellyfinWebhook()
    assert handler.events == []
    for legacy_attr in ("_session_factory", "config_manager", "scraper_manager", "dispatch_task"):
        assert not hasattr(handler, legacy_attr)


@pytest.mark.asyncio
async def test_itemadded_episode_json_and_form(monkeypatch):
    calls, _ = await _run_webhook(monkeypatch, JF_EP)
    assert len(calls) == 1
    assert calls[0]["key"] == "webhook-search-兰香如故-S1-E2"
    assert calls[0]["payload"]["season"] == 1
    assert calls[0]["payload"]["currentEpisodeIndex"] == 2
    assert calls[0]["payload"]["mediaServerEpisodeId"] == "ep-1"
    assert calls[0]["payload"]["year"] == 2026

    form_body = urlencode({"payload": json.dumps(JF_EP)}).encode()
    calls_form, _ = await _run_webhook(monkeypatch, form_body, content_type="application/x-www-form-urlencoded")
    assert calls_form == calls


@pytest.mark.asyncio
async def test_itemadded_movie_and_ignored_types(monkeypatch):
    calls, _ = await _run_webhook(
        monkeypatch,
        {"NotificationType": "ItemAdded", "ItemType": "Movie", "Name": "无双", "ItemId": "m-1", "PremiereDate": "2018-09-30"},
    )
    assert len(calls) == 1
    assert calls[0]["payload"]["mediaType"] == "movie"
    assert calls[0]["payload"]["year"] == 2018
    assert calls[0]["payload"]["mediaServerSeriesId"] == "m-1"
    assert calls[0]["payload"]["mediaServerEpisodeId"] == "m-1"

    for ignored in (
        {**JF_SERIES, "NotificationType": "ItemAdded"},
        {**JF_SEASON, "NotificationType": "ItemAdded"},
        {**JF_EP, "NotificationType": "PlaybackStart"},
    ):
        c, _ = await _run_webhook(monkeypatch, ignored)
        assert c == []


@pytest.mark.asyncio
async def test_user_data_saved_filtering_and_dedup(monkeypatch):
    # 非主动操作或版本同步忽略
    for ignored in (
        {**JF_EP, **JF_UD, "SaveReason": "PlaybackProgress"},
        {**JF_EP, **JF_UD, "SaveReason": "PlaybackFinished", "Played": True},
        {**JF_EP, **JF_UD, "SaveReason": "TogglePlayed", "Played": False},
        {**JF_EP, **JF_UD, "SaveReason": "TogglePlayed", "Played": True, "PlayCount": 0},
        {**JF_SERIES, **JF_UD, "SaveReason": "UpdateUserRating"},
        {**JF_EP, **JF_UD, "SeriesName": "快乐驿站", "SeasonNumber": None, "EpisodeNumber": None, "SaveReason": "TogglePlayed", "Played": True, "PlayCount": 1},
    ):
        calls, _ = await _run_webhook(monkeypatch, ignored)
        assert calls == []

    # 单集标记已看触发一次；相同载荷连发三次防重为一次
    calls, _ = await _run_webhook(
        monkeypatch,
        [{**JF_EP, **JF_UD, "SaveReason": "TogglePlayed", "Played": True, "PlayCount": 2}] * 3,
    )
    assert len(calls) == 1
    assert calls[0]["key"] == "webhook-search-兰香如故-S1-E2"

    # 批量整剧标记已看多集各自触发
    bulk = [{**JF_EP, **JF_UD, "SaveReason": "TogglePlayed", "Played": True, "PlayCount": 1, "EpisodeNumber": n, "ItemId": f"ep-{n}"} for n in (1, 2, 3)]
    bulk_calls, _ = await _run_webhook(monkeypatch, bulk)
    assert [c["payload"]["currentEpisodeIndex"] for c in bulk_calls] == [1, 2, 3]


@pytest.mark.asyncio
async def test_missing_season_number_defaults_to_s01(monkeypatch):
    calls_ud, _ = await _run_webhook(
        monkeypatch,
        {**JF_EP, **JF_UD, "SeriesName": "编辑部的故事", "SeasonNumber": None, "EpisodeNumber": 3, "SaveReason": "TogglePlayed", "Played": True, "PlayCount": 1},
    )
    assert len(calls_ud) == 1
    assert calls_ud[0]["key"] == "webhook-search-编辑部的故事-S1-E3"

    calls_add, _ = await _run_webhook(
        monkeypatch,
        {**JF_EP, "SeriesName": "编辑部的故事", "SeasonNumber": None, "EpisodeNumber": 3},
    )
    assert len(calls_add) == 1
    assert calls_add[0]["key"] == "webhook-search-编辑部的故事-S1-E3"


@pytest.mark.asyncio
async def test_season_probe_and_conflict_handling(monkeypatch):
    # 收藏整剧 -> 探测第 1、2 季，忽略外传第 3 季与电影
    calls, search_calls = await _run_webhook(
        monkeypatch,
        {**JF_SERIES, **JF_UD, "SaveReason": "UpdateUserRating", "Favorite": True},
    )
    assert search_calls == [["兰香如故"]]
    assert [c["key"] for c in calls] == ["webhook-search-兰香如故-S1-全季", "webhook-search-兰香如故-S2-全季"]

    # S1 返回 409 时不中断，继续分发 S2
    calls_409, _ = await _run_webhook(
        monkeypatch,
        {**JF_SERIES, **JF_UD, "SaveReason": "UpdateUserRating", "Favorite": True},
        config={"_conflict_keys": ["webhook-search-兰香如故-S1-全季"]},
    )
    assert calls_409[0] == {"conflict": "webhook-search-兰香如故-S1-全季"}
    assert calls_409[1]["key"] == "webhook-search-兰香如故-S2-全季"

    # 点赞指定季 -> 直接分发单季，不触发全网探测
    calls_season, search_season = await _run_webhook(
        monkeypatch,
        {**JF_SEASON, **JF_UD, "SaveReason": "UpdateUserRating", "Likes": True, "PremiereDate": "2026-03-01"},
    )
    assert search_season == []
    assert [c["key"] for c in calls_season] == ["webhook-search-兰香如故-S2-全季"]
    assert calls_season[0]["payload"]["mediaServerSeasonId"] == "season-2"

    # 无季号 Season -> 回退按季探测
    calls_no_num, search_no_num = await _run_webhook(
        monkeypatch,
        {**JF_SEASON, **JF_UD, "SeasonNumber": None, "Name": "Season Unknown", "SaveReason": "UpdateUserRating", "Favorite": True},
    )
    assert search_no_num == [["兰香如故"]]
    assert [c["key"] for c in calls_no_num] == ["webhook-search-兰香如故-S1-全季", "webhook-search-兰香如故-S2-全季"]

    # 收藏电影 -> 直接分发电影
    calls_movie, _ = await _run_webhook(
        monkeypatch,
        {**JF_UD, "ItemType": "Movie", "Name": "无双", "ItemId": "m-1", "Year": 2018, "SaveReason": "UpdateUserRating", "Favorite": True},
    )
    assert len(calls_movie) == 1
    assert calls_movie[0]["payload"]["mediaType"] == "movie"


@pytest.mark.asyncio
async def test_webhook_switch_and_filter_skip_probe(monkeypatch):
    calls_off, search_off = await _run_webhook(
        monkeypatch,
        {**JF_SERIES, **JF_UD, "SaveReason": "UpdateUserRating", "Favorite": True},
        config={"webhookEnabled": "false"},
    )
    assert calls_off == [] and search_off == []

    calls_bl, search_bl = await _run_webhook(
        monkeypatch,
        {**JF_SERIES, **JF_UD, "SaveReason": "UpdateUserRating", "Favorite": True},
        config={"webhookFilterRegex": "兰香"},
    )
    assert calls_bl == [] and search_bl == []


@pytest.mark.asyncio
async def test_item_deleted_and_legacy_item_removed(monkeypatch):
    calls_del, _ = await _run_webhook(monkeypatch, {**JF_EP, "NotificationType": "ItemDeleted"})
    assert calls_del == [{"delete": "Episode", "server": "jellyfin", "item_id": "ep-1"}]

    calls_rem, _ = await _run_webhook(monkeypatch, {**JF_EP, "NotificationType": "ItemRemoved"})
    assert calls_rem == [{"delete": "Episode", "server": "jellyfin", "item_id": "ep-1"}]


@pytest.mark.asyncio
async def test_itemadded_registers_freshness_via_receive_webhook_event(db_env, monkeypatch):
    monkeypatch.setattr(ff, "get_now", lambda: ff.datetime(2026, 9, 29, 19, 0, 0))
    payload = {**JF_EP, "PremiereDate": "2026-09-29"}
    await _run_webhook(monkeypatch, payload)
    async with db_env.sf() as s:
        rows = (await s.execute(select(ff._schedule))).mappings().all()
    assert len(rows) == 1
    assert rows[0]["item_id"] == "ep-1"
    assert rows[0]["label"] == "兰香如故 S01E02"
