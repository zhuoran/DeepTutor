import { describe, expect, it } from "vitest";

import { reduceTodayFetch, type TodayBody } from "@/features/learning/today/TodayTasks";

const body = (over: Partial<TodayBody> = {}): TodayBody => ({
  state: "ready",
  student_view: { title: "学习任务", engineering_simulation: true },
  tasks: [
    {
      assignment_ref: { id: "asg_a", version: 1 },
      status: "issued",
      paused: false,
      attempt_count: 0,
      intervention_count: 0,
      content_state: "pending_content",
      content_state_code: "not_registered",
      release_ready: false,
    },
  ],
  ...over,
});

describe("reduceTodayFetch 状态机", () => {
  it("加载中→200 ready", () => {
    const s0 = { kind: "loading" } as const;
    const s1 = reduceTodayFetch(s0, { type: "response", epoch: 1, current: 1, status: 200, body: body() });
    expect(s1.kind).toBe("ready");
  });

  it("200 empty / unbound 分别成态", () => {
    const empty = reduceTodayFetch({ kind: "loading" }, { type: "response", epoch: 1, current: 1, status: 200, body: { state: "empty", tasks: [] } });
    expect(empty.kind === "ready" && empty.body.state).toBe("empty");
    const unbound = reduceTodayFetch({ kind: "loading" }, { type: "response", epoch: 1, current: 1, status: 200, body: { state: "unbound", tasks: [] } });
    expect(unbound.kind === "ready" && unbound.body.state).toBe("unbound");
  });

  it("401→auth，403→forbidden，其他→error", () => {
    expect(reduceTodayFetch({ kind: "loading" }, { type: "response", epoch: 1, current: 1, status: 401, body: null }).kind).toBe("auth");
    expect(reduceTodayFetch({ kind: "loading" }, { type: "response", epoch: 1, current: 1, status: 403, body: null }).kind).toBe("forbidden");
    expect(reduceTodayFetch({ kind: "loading" }, { type: "response", epoch: 1, current: 1, status: 503, body: null }).kind).toBe("error");
  });

  it("迟到响应（epoch 过期）不改变当前态——切号/切工作区后旧 A 响应不泄给 B", () => {
    const current = reduceTodayFetch({ kind: "loading" }, { type: "response", epoch: 2, current: 2, status: 200, body: body() });
    const stale = reduceTodayFetch(current, { type: "response", epoch: 1, current: 2, status: 200, body: body() });
    expect(stale).toBe(current);
    const staleError = reduceTodayFetch(current, { type: "response", epoch: 1, current: 2, status: 401, body: null });
    expect(staleError).toBe(current);
  });

  it("reset 清空旧数据回 loading（不回填缓存）", () => {
    const ready = reduceTodayFetch({ kind: "loading" }, { type: "response", epoch: 1, current: 1, status: 200, body: body() });
    expect(reduceTodayFetch(ready, { type: "reset" }).kind).toBe("loading");
  });

  it("过期请求事件不改态", () => {
    const ready = reduceTodayFetch({ kind: "loading" }, { type: "response", epoch: 1, current: 1, status: 200, body: body() });
    expect(reduceTodayFetch(ready, { type: "request", epoch: 1, current: 2 })).toBe(ready);
  });
});
