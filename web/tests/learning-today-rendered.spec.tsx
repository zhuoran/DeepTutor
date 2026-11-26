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
    expect(url.pathname).toMatch(/^\/api\/student-today\/(tasks|items|submit|review|hint)$/)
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
  it('提交订正理由和自检，并从回看恢复为纯文本', async () => {
    const notes = { correction_reason: '我重新检查了小数点的位置', self_check: '<b>我用估算核对了积</b>' }
    let submitted = false
    respond = async (url, init) => {
      switch (url.pathname) {
        case '/api/student-today/items':
          return Response.json({ item: { id: 'item', version: 1, stem: '小数乘法' }, hints: [], binding: { content_manifest_sha256: 'hash' }, answer_format: { max_length: 32 } })
        case '/api/student-today/submit':
          expect(JSON.parse(String(init?.body))).toMatchObject({ answer: '1.92', ...notes })
          submitted = true
          return Response.json({ result: 'correct', attempt_count: 1 })
        case '/api/student-today/review':
          return Response.json({ attempts: [{ attempt_id: 'one', answer: '1.92', result: 'correct', ...notes }], hints: [], independent_mastery_pending: true })
        default: {
          const display = body(submitted ? 1 : 0)
          return Response.json({ ...display, tasks: [{ ...display.tasks[0], content_state: 'ready', can_answer: true }] })
        }
      }
    }
    const page = render(<TodayTasks />)
    fireEvent.click(await screen.findByRole('button', { name: '开始' }))
    fireEvent.change(await screen.findByLabelText('你的作答'), { target: { value: '1.92' } })
    fireEvent.change(screen.getByLabelText('订正理由（选填）'), { target: { value: notes.correction_reason } })
    fireEvent.change(screen.getByLabelText('自检（选填）'), { target: { value: notes.self_check } })
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '提交' })) })
    expect(submitted).toBe(true)
    page.unmount()
    render(<TodayTasks />)
    const review = await screen.findByRole('button', { name: '审阅' })
    await act(async () => { fireEvent.click(review) })
    expect(screen.getByText(notes.correction_reason)).toBeInTheDocument()
    expect(screen.getByText(notes.self_check)).toBeInTheDocument()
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
