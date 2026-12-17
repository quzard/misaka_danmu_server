import { useEffect, useState } from 'react'
import Cookies from 'js-cookie'
import { fetchEventSource } from '@microsoft/fetch-event-source'

/**
 * 连接 /api/ui/task-status/live，每秒接收最新任务执行状态
 * 返回格式：{running: [{taskId, title}], pendingCount, pausedCount}
 */
export const useTaskStatusSSE = () => {
  const [data, setData] = useState({
    running: [],
    pendingCount: 0,
    pausedCount: 0,
  })
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    const token = Cookies.get('danmu_token')
    if (!token) {
      setLoading(false)
      return
    }

    const ctrl = new AbortController()

    fetchEventSource('/api/ui/task-status/live', {
      signal: ctrl.signal,
      headers: {
        Authorization: `Bearer ${token}`,
      },
      async onopen(response) {
        if (response.status === 401 || response.status === 403) {
          const authErr = new Error(`任务状态 SSE 认证失败: HTTP ${response.status}`)
          authErr.fatal = true
          throw authErr
        }
        if (!response.ok) {
          throw new Error(`任务状态 SSE 连接失败: HTTP ${response.status}`)
        }
        const contentType = response.headers.get('content-type') || ''
        if (contentType.split(';')[0].trim().toLowerCase() !== 'text/event-stream') {
          const typeErr = new Error(`任务状态 SSE 响应类型异常: ${contentType || 'unknown'}`)
          typeErr.fatal = true
          throw typeErr
        }
      },
      onmessage(ev) {
        const raw = ev.data?.trim()
        if (!raw) return
        try {
          const parsed = JSON.parse(raw)
          if (parsed.error) return
          setData(parsed)
          setLoading(false)
        } catch (err) {
          console.error('解析任务状态 SSE 失败:', err)
        }
      },
      onerror(err) {
        console.error('任务状态 SSE 连接错误:', err)
        setLoading(false)
        // 认证失败或已退出登录时抛出终止重连，避免 401 死循环
        if (err?.fatal || !Cookies.get('danmu_token')) {
          throw err
        }
        // 非致命网络波动返回 undefined，交由库自动重连
      },
    }).catch(err => {
      if (!ctrl.signal.aborted && err?.name !== 'AbortError') {
        console.error('任务状态 SSE 已停止:', err)
      }
    })

    return () => ctrl.abort()
  }, [])

  return { data, loading }
}
