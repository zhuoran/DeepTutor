"use client";

import { useCallback, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from "react";
import { useTranslation } from "react-i18next";
import { flushSync } from "react-dom";
import TaskPractice from "./TaskPractice";
import type { StudentTaskRetest } from "@/lib/guardian-api";
import { formatDate, type Language } from "@/lib/datetime";
import { apiFetch } from "@/shared/api/client";
import { scopedUrl } from "@/lib/workspace-scope";
import { useActiveWorkspaceId } from "@/hooks/useActiveWorkspaceId";
import { RECOVERY_PRINCIPAL_CHANGED, recoveryPrincipal, updateRecoveryPrincipal } from "@/lib/recovery-principal";

export type TodayTask = {
  assignment_ref: { id: string; version: number };
  status: string;
  paused: boolean;
  attempt_count: number;
  intervention_count: number;
  content_state: "pending_content" | "ready";
  content_state_code: string;
  release_ready: false;
  can_answer?: boolean;
  retest?: StudentTaskRetest;
};

export type TodayBody = {
  state: "ready" | "empty" | "unbound";
  student_view?: { title?: string; note?: string; engineering_simulation?: boolean };
  tasks?: TodayTask[];
};

export type TodayUiState =
  | { kind: "loading" }
  | { kind: "ready"; body: TodayBody }
  | { kind: "auth" }
  | { kind: "forbidden" }
  | { kind: "error" };

/** 纯状态机：fetch 结果 + 当前请求代号 → UI 态；迟到响应一律丢弃。 */
export function reduceTodayFetch(
  state: TodayUiState,
  event:
    | { type: "request"; epoch: number; current: number }
    | { type: "response"; epoch: number; current: number; status: number; body: TodayBody | null }
    | { type: "reset" },
): TodayUiState {
  switch (event.type) {
    case "reset":
      return { kind: "loading" };
    case "request":
      return event.epoch === event.current ? { kind: "loading" } : state;
    case "response": {
      if (event.epoch !== event.current) return state; // 迟到响应拒绝（含切号/切工作区后的旧响应）
      if (event.status === 200) {
        const body = event.body;
        return body && ["ready", "empty", "unbound"].includes(body.state) && Array.isArray(body.tasks)
          && body.tasks.every(task => task && typeof task.assignment_ref?.id === "string"
            && Number.isInteger(task.assignment_ref.version) && task.assignment_ref.version > 0
            && typeof task.status === "string" && typeof task.paused === "boolean"
            && Number.isInteger(task.attempt_count) && task.attempt_count >= 0
            && Number.isInteger(task.intervention_count) && task.intervention_count >= 0
            && ["ready", "pending_content"].includes(task.content_state) && task.release_ready === false)
          ? { kind: "ready", body } : { kind: "error" };
      }
      if (event.status === 401) return { kind: "auth" };
      if (event.status === 403) return { kind: "forbidden" };
      return { kind: "error" };
    }
  }
}

const STATUS_LABEL: Record<string, string> = {
  issued: "Assigned",
  in_progress: "In progress",
  awaiting_check: "Awaiting check",
  needs_support: "Needs support",
  paused: "Paused (cannot start yet)",
};

// Z20 复测判定结果（教练判定后学生可见；已判定不再接受作答）。
const RETEST_DECISION_LABEL: Record<string, string> = {
  close: "Closed: mastered independently",
  remediate: "Remediation needed",
  diagnose: "Diagnostic needed",
  absent: "Absent: no independent answer",
};

function formatAt(value: string, lang: Language): string {
  const date = new Date(value);
  return Number.isNaN(date.getTime())
    ? value
    : formatDate(date, lang, {
        year: "numeric",
        month: "short",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
      });
}

function subscribePrincipal(notify: () => void) {
  window.addEventListener(RECOVERY_PRINCIPAL_CHANGED, notify);
  return () => window.removeEventListener(RECOVERY_PRINCIPAL_CHANGED, notify);
}

export default function TodayTasks() {
  const { t, i18n } = useTranslation();
  const principal = useSyncExternalStore(subscribePrincipal, recoveryPrincipal, () => null);
  const workspace = useActiveWorkspaceId();
  const scopeKey = `${principal ?? ""}|${workspace}`;
  const currentScope = useRef(scopeKey);
  useLayoutEffect(() => { currentScope.current = scopeKey; }, [scopeKey]);
  const [display, setDisplay] = useState<{ scope: string; state: TodayUiState }>({ scope: scopeKey, state: { kind: "loading" } });
  const epochRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const reset = useCallback(() => {
    epochRef.current++;
    abortRef.current?.abort();
    setDisplay({ scope: currentScope.current, state: { kind: "loading" } });
  }, []);
  const load = useCallback(async () => {
    reset();
    const controller = new AbortController();
    abortRef.current = controller;
    const epoch = epochRef.current;
    const isCurrent = () => !controller.signal.aborted && epoch === epochRef.current && scopeKey === currentScope.current;
    const request = (path: string) => apiFetch(scopedUrl(path, workspace), { cache: "no-store", signal: controller.signal, skipAuthRedirect: true });
    const accept = (status: number, body: TodayBody | null = null) => {
      if (isCurrent()) setDisplay({ scope: scopeKey, state: reduceTodayFetch({ kind: "loading" }, { type: "response", epoch, current: epochRef.current, status, body }) });
    };
    try {
      const auth = await request("/api/auth/status");
      if (!isCurrent()) return;
      if (!auth.ok) { accept(auth.status); return; }
      const before = await auth.json();
      if (!isCurrent()) return;
      if (before.enabled !== true) { accept(403); return; }
      if (before.authenticated !== true || typeof before.user_id !== "string" || !before.user_id) { accept(401); return; }
      updateRecoveryPrincipal(before);
      if (!isCurrent() || recoveryPrincipal() !== principal) return;
      const response = await request("/api/student-today/tasks");
      const body = response.status === 200 ? await response.json() as TodayBody : null;
      if (!isCurrent()) return;
      if (response.status !== 200) { accept(response.status); return; }
      // Cookies can change in another tab while the task request is in flight.
      const authAfter = await request("/api/auth/status");
      if (!isCurrent()) return;
      if (!authAfter.ok) { accept(authAfter.status); return; }
      const after = await authAfter.json();
      if (!isCurrent()) return;
      if (after.enabled !== true) { accept(403); return; }
      if (after.authenticated !== true || typeof after.user_id !== "string" || !after.user_id) { accept(401); return; }
      updateRecoveryPrincipal(after);
      if (!isCurrent() || before.user_id !== after.user_id || recoveryPrincipal() !== principal) return;
      accept(200, body);
    } catch { accept(0); }
  }, [principal, reset, scopeKey, workspace]);

  useEffect(() => {
    void load();
    const refresh = () => { if (!document.hidden) void load(); };
    const storage = (event: StorageEvent) => { if (event.key === "deeptutor.authBoundary") void load(); };
    const hide = () => flushSync(reset); // Remove records from the DOM before a shared tab enters bfcache.
    window.addEventListener("focus", refresh);
    window.addEventListener("pageshow", refresh);
    window.addEventListener("pagehide", hide);
    window.addEventListener("storage", storage);
    window.addEventListener("deeptutor:before-workspace-switch", reset);
    window.addEventListener("deeptutor:workspace-switch-error", refresh);
    window.addEventListener(RECOVERY_PRINCIPAL_CHANGED, reset);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      window.removeEventListener("focus", refresh);
      window.removeEventListener("pageshow", refresh);
      window.removeEventListener("pagehide", hide);
      window.removeEventListener("storage", storage);
      window.removeEventListener("deeptutor:before-workspace-switch", reset);
      window.removeEventListener("deeptutor:workspace-switch-error", refresh);
      window.removeEventListener(RECOVERY_PRINCIPAL_CHANGED, reset);
      document.removeEventListener("visibilitychange", refresh);
      abortRef.current?.abort();
    };
  }, [load, reset]);
  const state = display.scope === scopeKey ? display.state : { kind: "loading" } as const;

  const recordAttempt = (ref: TodayTask["assignment_ref"], count: number) => {
    setDisplay(previous => {
      if (previous.scope !== scopeKey || previous.state.kind !== "ready") return previous;
      const body = previous.state.body;
      return {
        ...previous,
        state: {
          kind: "ready",
          body: { ...body, tasks: body.tasks?.map(task => (
            task.assignment_ref.id === ref.id && task.assignment_ref.version === ref.version
              ? { ...task, attempt_count: count, status: task.status === "issued" ? "in_progress" : task.status }
              : task
          )) },
        },
      };
    });
  };

  if (state.kind === "loading") return <p className="py-8 text-sm opacity-70">{t("Loading learning tasks...")}</p>;
  if (state.kind === "auth") return <p className="py-8 text-sm">{t("Your session has expired. Sign in again to view learning tasks.")}</p>;
  if (state.kind === "forbidden") return <p className="py-8 text-sm">{t("This account cannot view student tasks. Ask your coach to check your sign-in.")}</p>;
  if (state.kind === "error") return (
    <div className="py-8 text-sm">
      <p>{t("Learning tasks are temporarily unavailable. Please try again.")}</p>
      <button type="button" className="mt-2 rounded border px-3 py-1" onClick={() => void load()}>{t("Retry")}</button>
    </div>
  );

  const body = state.body;
  if (body.state === "unbound") return <p className="py-8 text-sm">{t("This account is not linked to a student. Ask your coach to link it.")}</p>;
  const tasks = body.tasks ?? [];
  if (tasks.length === 0) return <p className="py-8 text-sm">{t("No outstanding tasks.")}</p>;

  return (
    <section aria-label={t("Learning tasks")} className="mx-auto w-full max-w-3xl px-4 py-6">
      <h1 className="text-lg font-semibold">{t("Learning tasks")}</h1>
      <p className="mt-1 text-xs opacity-70">{t("Outstanding tasks, not filtered by date. Internal simulation records.")}</p>
      <ul className="mt-4 space-y-3">
        {tasks.map((task, index) => (
          <li key={`${task.assignment_ref.id}:${task.assignment_ref.version}`} className="rounded-lg border p-4">
            <div className="flex items-center justify-between gap-3">
              <span className="text-sm font-medium">{t("Task {{number}}", { number: index + 1 })}</span>
              <span className="text-xs opacity-75">{t(STATUS_LABEL[task.status] ?? "Status pending")}</span>
            </div>
            <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs opacity-80">
              <span>{t("Attempts: {{count}}", { count: task.attempt_count })}</span>
              <span>{t("Coach follow-ups: {{count}}", { count: task.intervention_count })}</span>
              {task.content_state === "pending_content" ? (
                <span className="font-medium">{t("Awaiting preparation (content is not approved; cannot start).")}</span>
              ) : (
                <span>{t("Content prepared (engineering verification only).")}</span>
              )}
            </div>
            {task.retest && (
              // Z20：复测卡明确“何时能开始/是否已判定”，未到期不作答、已判定不再作答。
              <p role="note" className="mt-2 rounded border border-amber-300 bg-amber-50 p-2 text-xs dark:border-amber-700 dark:bg-amber-950">
                {task.retest.decided ? (
                  <>
                    {t(RETEST_DECISION_LABEL[task.retest.decision ?? ""] ?? "Decided")}
                    {" · "}
                    {t("Answers are closed for this retest.")}
                  </>
                ) : task.retest.is_due ? (
                  t("Independent retest: no hints. Answer on your own, then explain your reasoning.")
                ) : (
                  t("Independent retest scheduled: you can start after {{time}}.", {
                    time: formatAt(task.retest.due_at, i18n.language as Language),
                  })
                )}
              </p>
            )}
            {(task.can_answer === true || task.attempt_count > 0) && (
              <TaskPractice
                task={task}
                workspace={workspace}
                onSubmitted={count => recordAttempt(task.assignment_ref, count)}
              />
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}
