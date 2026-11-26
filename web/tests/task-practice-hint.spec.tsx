import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import TaskPractice from "@/features/learning/today/TaskPractice";
import { initI18n } from "@/i18n/init";

initI18n("en");
afterEach(cleanup);

const OPENED = {
  item: { id: "pep_g5u_p8_ex2", version: 1, stem: "0.72×60=____" },
  hints: [],
  independent_mastery_pending: true,
  binding: { content_manifest_sha256: "a".repeat(64) },
  answer_format: { max_length: 32 },
};

const HINT = {
  intervention_id: "hint_today_1",
  item_ref: { id: "pep_g5u_p8_ex2", version: 1 },
  content_manifest_sha256: "a".repeat(64),
  hint_version: 1,
  level: 1,
  text: "先估计积的大致范围，再按整数乘法计算。",
  trigger: "student_requested_hint_v1",
  at: "2026-11-26T10:00:00+00:00",
};

const TASK = {
  assignment_ref: { id: "asg_fix", version: 1 },
  status: "in_progress",
  paused: false,
  attempt_count: 1,
  intervention_count: 0,
  content_state: "ready",
  content_state_code: "ok",
  release_ready: false,
  can_answer: true,
} as const;

type Call = { path: string; init?: RequestInit };
let calls: Call[] = [];
let respond: (call: Call) => Response = () => Response.json({});
let respondedHints: unknown[] = [];

beforeEach(() => {
  calls = [];
  respondedHints = [];
  vi.stubGlobal("fetch", vi.fn(async (input: string, init?: RequestInit) => {
    const path = new URL(input, "http://localhost").pathname;
    calls.push({ path, init });
    if (path === "/api/student-today/items") {
      return Response.json({ ...OPENED, hints: respondedHints });
    }
    return respond({ path, init });
  }));
  // default: hint POST responds the persisted hint
  respond = ({ path }) =>
    path === "/api/student-today/hint"
      ? Response.json({ hint: HINT, duplicate: false, independent_mastery_pending: true, engineering_simulation: true })
      : Response.json({});
});


const openTask = async () => {
  render(
    <TaskPractice
      task={TASK}
      workspace="math"
      onSubmitted={() => {}}
    />,
  );
  fireEvent.click(await screen.findByRole("button", { name: "Start" }));
  await screen.findByText("0.72×60=____");
};

it("shows the hint only after the server persisted it, and keeps the answer form usable", async () => {
  await openTask();
  expect(screen.queryByText(HINT.text)).toBeNull();

  fireEvent.click(screen.getByRole("button", { name: "Hint" }));
  await screen.findByText(HINT.text);

  const hintCall = calls.find(c => c.path === "/api/student-today/hint");
  expect(hintCall).toBeDefined();
  expect(JSON.parse(String(hintCall!.init?.body))).toEqual({
    assignment_ref: { id: "asg_fix", version: 1 },
    item: { id: "pep_g5u_p8_ex2", version: 1 },
    content_manifest_sha256: "a".repeat(64),
  });

  // 派单§5：点提示后可继续作答（允许重新开始），不得被 result 锁死
  const input = screen.getByLabelText("Your answer");
  expect(input).not.toBeDisabled();
  fireEvent.change(input, { target: { value: "43.2" } });
  expect(screen.getByRole("button", { name: "Submit" })).not.toBeDisabled();
});

it("does not show any help text when the hint request fails", async () => {
  await openTask();
  respond = () => new Response("boom", { status: 503 });
  fireEvent.click(screen.getByRole("button", { name: "Hint" }));
  await waitFor(() => expect(calls.some(c => c.path === "/api/student-today/hint")).toBe(true));
  await waitFor(() =>
    expect(screen.getByRole("alert").textContent).toMatch(/unavailable|temporarily/i),
  );
  expect(screen.queryByText(HINT.text)).toBeNull();
});

it("reads persisted hints back from open without calling the hint endpoint again", async () => {
  respondedHints = [HINT];
  await openTask();
  expect(screen.getByText(HINT.text)).toBeTruthy();
  expect(calls.some(c => c.path === "/api/student-today/hint")).toBe(false);
});

it("one layer only: after the hint is shown the button is gone, so no second request", async () => {
  await openTask();
  fireEvent.click(screen.getByRole("button", { name: "Hint" }));
  await screen.findByText(HINT.text);
  expect(calls.filter(c => c.path === "/api/student-today/hint")).toHaveLength(1);
  // 一层足够：按钮替换为提示文本，不存在可再次点击的 Hint 按钮
  expect(screen.queryByRole("button", { name: "Hint" })).toBeNull();
});

it("renders saved hints and the pending-independence note in review history", async () => {
  render(
    <TaskPractice
      task={{ ...TASK, attempt_count: 1 }}
      workspace="math"
      onSubmitted={() => {}}
    />,
  );
  const review = {
    assignment_ref: { id: "asg_fix", version: 1 },
    status: "in_progress",
    attempts: [{ attempt_id: "att_1", answer: "1.23", result: "incorrect", at: "2026-11-26T09:00:00+00:00" }],
    hints: [HINT],
    independent_mastery_pending: true,
  };
  respond = () => Response.json(review);
  fireEvent.click(screen.getByRole("button", { name: "Review" }));
  await screen.findByText(HINT.text);
  expect(screen.getByText(/Independent mastery pending/)).toBeTruthy();
});

it("in-flight hint is aborted on unmount and a late response never shows; buttons stay locked while saving", async () => {
  const root = render(
    <TaskPractice
      task={TASK}
      workspace="math"
      onSubmitted={() => {}}
    />,
  );
  fireEvent.click(await root.findByRole("button", { name: "Start" }));
  await root.findByText("0.72×60=____");
  let resolveHint!: (value: Response) => void;
  respond = ({ path }) => {
    if (path === "/api/student-today/hint") {
      const late = new Promise<Response>(resolve => { resolveHint = resolve; });
      return late as unknown as Response;
    }
    return Response.json({});
  };
  fireEvent.click(root.getByRole("button", { name: "Hint" }));
  await waitFor(() => expect(calls.some(c => c.path === "/api/student-today/hint")).toBe(true));
  // 保存中：全部按钮经 busy 锁定，不存在并发 Start/Review 请求
  expect(root.getByRole("button", { name: "Start" })).toBeDisabled();
  // 卸载（换号/离开页面）：在途请求被卸载清理 abort
  root.unmount();
  await act(async () => {
    resolveHint(Response.json({ hint: HINT, duplicate: false, independent_mastery_pending: true }));
  });
  // 重新挂载后不残留旧提示，也不展示迟到的帮助文本
  render(
    <TaskPractice
      task={TASK}
      workspace="math"
      onSubmitted={() => {}}
    />,
  );
  fireEvent.click(await screen.findByRole("button", { name: "Start" }));
  await screen.findByText("0.72×60=____");
  expect(screen.queryByText(HINT.text)).toBeNull();
});

it("disables the hint button before the first attempt and enables it after a submit", async () => {
  render(
    <TaskPractice
      task={{ ...TASK, attempt_count: 0 }}
      workspace="math"
      onSubmitted={() => {}}
    />,
  );
  fireEvent.click(await screen.findByRole("button", { name: "Start" }));
  await screen.findByText("0.72×60=____");
  // 首次未提交：禁用（服务端 hint_requires_attempt 校验兜底不变）
  expect(screen.getByRole("button", { name: "Hint" })).toBeDisabled();

  // 提交一次后启用
  respond = ({ path }) =>
    path === "/api/student-today/submit"
      ? Response.json({ result: "incorrect", attempt_count: 1 })
      : Response.json({});
  fireEvent.change(screen.getByLabelText("Your answer"), { target: { value: "1.23" } });
  fireEvent.click(screen.getByRole("button", { name: "Submit" }));
  await waitFor(() => expect(screen.getByRole("button", { name: "Hint" })).not.toBeDisabled());
});
