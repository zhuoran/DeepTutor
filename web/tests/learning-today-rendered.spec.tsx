import zh from "@/locales/zh/app.json"
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import TodayTasks from '@/features/learning/today/TodayTasks'
import { updateRecoveryPrincipal } from '@/lib/recovery-principal'

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string, values?: Record<string, unknown>) => ((zh as Record<string, string>)[key] ?? key).replace(/{{(\w+)}}/g, (_, name: string) => String(values?.[name] ?? '')) }) }))

let workspace = 'math'
vi.mock('@/hooks/useActiveWorkspaceId', () => ({ useActiveWorkspaceId: () => workspace }))
const status = (id = 'A') => ({ enabled: true, authenticated: true, user_id: id, username: id })
const body = (count = 5) => ({ state: 'ready', tasks: [{ assignment_ref: { id: 'internal_assignment', version: 1 }, status: 'issued', paused: false, attempt_count: count, intervention_count: 0, content_state: 'pending_content', content_state_code: 'not_registered', release_ready: false }] })
function deferred<T>() { let resolve!: (value: T) => void; const promise = new Promise<T>(r => { resolve = r }); return { promise, resolve } }
let actor = 'A'
let respond: (url: URL, init?: RequestInit) => Promise<Response>
let fetcher: ReturnType<typeof vi.fn>
beforeEach(() => {
  workspace = 'math'; actor = 'A'
  updateRecoveryPrincipal(status())
  respond = async () => Response.json(body())
  fetcher = vi.fn(async (input: string, init?: RequestInit) => {
    const url = new URL(input, 'http://localhost')
    expect(init?.cache).toBe('no-store')
    expect(init?.credentials).toBe('include')
    if (url.pathname === '/api/auth/status') return Response.json(status(actor))
    expect(url.pathname).toBe('/api/student-today/tasks')
    return respond(url, init)
  })
  vi.stubGlobal('fetch', fetcher)
})
afterEach(() => { cleanup(); vi.unstubAllGlobals(); updateRecoveryPrincipal(null) })

describe('学习任务实际组件', () => {
  it('加载与待备课可见，不把内部任务ID当学生标题', async () => {
    const pending = deferred<Response>(); respond = () => pending.promise
    render(<TodayTasks />)
    expect(screen.getByText(/正在加载/)).toBeInTheDocument()
    await waitFor(() => expect(fetcher.mock.calls.some(c => String(c[0]).includes('student-today'))).toBe(true))
    await act(async () => pending.resolve(Response.json(body())))
    expect(await screen.findByText(/待备课/)).toBeInTheDocument()
    expect(screen.queryByText(/internal_assignment/)).not.toBeInTheDocument()
    expect(screen.getByText(/暂未按日期筛选/)).toBeInTheDocument()
  })
  it('只对可作答工程任务显示开始按钮', async () => {
    const display = body(0)
    respond = async () => Response.json({
      ...display,
      tasks: [{ ...display.tasks[0], content_state: 'ready', can_answer: true }],
    })
    render(<TodayTasks />)
    expect(await screen.findByRole('button', { name: '开始' })).toBeEnabled()
  })
  it.each([
    [200, { state: 'empty', tasks: [] }, /暂无待完成任务/],
    [200, { state: 'unbound', tasks: [] }, /未绑定/],
    [401, null, /登录已失效/], [403, null, /当前账号/], [503, null, /暂时无法加载/],
    [200, { unexpected: true }, /暂时无法加载/],
  ])('HTTP %s 和正文分别呈现正确状态', async (code, data, message) => {
    respond = async () => Response.json(data, { status: code })
    render(<TodayTasks />)
    expect(await screen.findByText(message)).toBeInTheDocument()
  })
  it('切号立即隐藏A数据，B响应就绪后不被迟到A覆盖', async () => {
    const old = deferred<Response>(); const next = deferred<Response>()
    let calls = 0
    respond = () => (++calls === 1 ? Promise.resolve(Response.json(body(5))) : actor === 'A' ? old.promise : next.promise)
    render(<TodayTasks />)
    expect(await screen.findByText('作答 5 次')).toBeInTheDocument()
    fireEvent.focus(window)
    await waitFor(() => expect(calls).toBe(2))
    act(() => { actor = 'B'; updateRecoveryPrincipal(status('B')) })
    expect(screen.queryByText('作答 5 次')).not.toBeInTheDocument()
    await waitFor(() => expect(calls).toBe(3))
    await act(async () => next.resolve(Response.json(body(9))))
    expect(await screen.findByText('作答 9 次')).toBeInTheDocument()
    await act(async () => old.resolve(Response.json(body(5))))
    expect(screen.queryByText('作答 5 次')).not.toBeInTheDocument()
  })
  it('切工作区重读且拒绝旧工作区响应', async () => {
    const old = deferred<Response>(); respond = url => url.searchParams.get('dt_workspace') === 'math' ? old.promise : Promise.resolve(Response.json(body(9)))
    const view = render(<TodayTasks />)
    await waitFor(() => expect(fetcher.mock.calls.some(c => String(c[0]).includes('student-today'))).toBe(true))
    workspace = 'science'; view.rerender(<TodayTasks />)
    expect(await screen.findByText('作答 9 次')).toBeInTheDocument()
    await act(async () => old.resolve(Response.json(body(5))))
    expect(screen.queryByText('作答 5 次')).not.toBeInTheDocument()
  })
  it('pagehide清除DOM中的任务，恢复时重核账号', async () => {
    render(<TodayTasks />)
    expect(await screen.findByText('作答 5 次')).toBeInTheDocument()
    fireEvent(window, new Event('pagehide'))
    expect(screen.queryByText('作答 5 次')).not.toBeInTheDocument()
    actor = 'B'; respond = async () => Response.json(body(9))
    fireEvent(window, new Event('pageshow'))
    expect(await screen.findByText('作答 9 次')).toBeInTheDocument()
  })
})
