"use client";

// Z23 教练待办（只读投影）：在途复测待复核 / 复测到期未作答 / 判定后跟进到期 /
// 交接约定检查到期。每条只呈现台账与复测表的真实事实（原答、已给帮助、最近独立
// 结果、负责人、下一步），不发明教学阈值；点击「打开锚定任务」回到既有任务证据流。
// Z23 review 修复：learnerUserId 可选——不传=跨学生汇总（Guardian 设置页入口），
// 条目携带学员身份，点击打开=先选中学生再锚定其精确版本任务。

import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import {
  fetchCoachTodos,
  type CoachRef,
  type CoachTodoItem,
} from "@/lib/guardian-api";
import { formatDate, type Language } from "@/lib/datetime";

// 与 GuardianCoachAnswerForm 相同的本地化展示：ISO 时间按界面语言格式化，无效值回退原文。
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

const CATEGORY_LABELS: Record<CoachTodoItem["category"], string> = {
  retest_review: "Retest awaiting review",
  retest_due: "Retest due (no independent answer)",
  check_due: "Follow-up check due",
  handover_check_due: "Handover follow-up due",
};

const OVERDUE_CATEGORIES = new Set<CoachTodoItem["category"]>([
  "retest_due",
  "check_due",
  "handover_check_due",
]);

interface Props {
  // 单学生模式=只看该学员；不传=跨学生汇总（服务端按教练授权范围聚合）
  learnerUserId?: string | null;
  reloadKey: number;
  // 单学生模式：在当前表单内锚定任务（GuardianCoachAnswerForm 挂载）
  onSelectTask?: (ref: CoachRef) => void;
  // 跨学生模式：条目点击=选中学生并锚定其任务（Guardian 设置页挂载）
  onSelectTodo?: (item: CoachTodoItem) => void;
}

export function CoachTodoPanel({
  learnerUserId,
  reloadKey,
  onSelectTask,
  onSelectTodo,
}: Props) {
  const aggregate = !learnerUserId;
  const { t, i18n } = useTranslation();
  const gen = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const [todos, setTodos] = useState<CoachTodoItem[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  // 加载语义：挂载/reloadKey 变化→静默拉取（异步 setState 才回写，effect 体内
  // 不做同步 setState，符合 react-hooks/set-state-in-effect）；手动刷新按钮先置
  // loading 再拉取。loading 初值 true 覆盖首载。
  const refresh = useCallback(() => {
    const current = ++gen.current;
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    void fetchCoachTodos(learnerUserId ?? undefined, controller.signal)
      .then((res) => {
        if (current !== gen.current || controller.signal.aborted) return;
        setTodos(res.todos);
        setError(null);
      })
      .catch((reason: unknown) => {
        if (current !== gen.current || controller.signal.aborted) return;
        setError((reason as Error).message);
      })
      .finally(() => {
        if (current === gen.current && !controller.signal.aborted) setLoading(false);
      });
  }, [learnerUserId]);

  useEffect(() => {
    refresh();
    return () => abortRef.current?.abort();
  }, [refresh, reloadKey]);

  const handleManualRefresh = () => {
    setLoading(true);
    refresh();
  };

  return (
    <div className="space-y-3 rounded-md border border-[var(--border)] p-3 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <span className="font-medium">{t("Coach to-dos")}</span>
          <span className="rounded bg-amber-500/10 px-1.5 py-0.5 text-amber-700 dark:text-amber-400">
            {t("Engineering simulation only")}
          </span>
        </div>
        <button
          type="button"
          onClick={handleManualRefresh}
          disabled={loading}
          className="rounded-md border border-[var(--border)] px-2 py-1 disabled:opacity-50"
        >
          {loading ? t("Loading…") : t("Refresh")}
        </button>
      </div>

      {error && (
        <p className="rounded-md bg-red-500/10 px-2 py-1 text-red-600">{error}</p>
      )}

      {!error && !loading && (todos === null || todos.length === 0) && (
        <p className="text-[var(--muted-foreground)]">{t("No to-dos right now.")}</p>
      )}

      {todos && todos.length > 0 && (
        <ul className="space-y-2">
          {todos.map((item) => (
            <li
              key={`${item.learner_user_id ?? ""}:${item.category}:${
                item.retest_id ?? item.handover?.handover_id ?? item.objective_ref?.id
              }`}
              className="space-y-1.5 rounded-md border border-[var(--border)] p-2"
            >
              <div className="flex flex-wrap items-center gap-2">
                {aggregate && (
                  <span className="rounded bg-[var(--muted)] px-1.5 py-0.5 font-medium">
                    {t("Student")}: {item.learner_username ?? item.learner_user_id}
                  </span>
                )}
                <span
                  className={
                    OVERDUE_CATEGORIES.has(item.category)
                      ? "rounded bg-amber-500/10 px-1.5 py-0.5 text-amber-700 dark:text-amber-400"
                      : "rounded bg-blue-500/10 px-1.5 py-0.5 text-blue-700 dark:text-blue-400"
                  }
                >
                  {t(CATEGORY_LABELS[item.category])}
                </span>
                <span className="text-[var(--muted-foreground)]">
                  {t("Since")} {formatAt(item.triggered_at, i18n.language as Language)}
                </span>
                {item.objective_ref && (
                  <button
                    type="button"
                    onClick={() => {
                      if (!item.anchor_assignment_ref) return;
                      if (aggregate) {
                        if (item.learner_user_id) onSelectTodo?.(item);
                      } else {
                        onSelectTask?.(item.anchor_assignment_ref);
                      }
                    }}
                    disabled={
                      !item.anchor_assignment_ref ||
                      (aggregate && (!item.learner_user_id || !onSelectTodo))
                    }
                    className="ml-auto rounded-md border border-[var(--border)] px-2 py-0.5 disabled:opacity-50"
                  >
                    {t("Open anchor task")}
                  </button>
                )}
              </div>

              {item.objective_ref && (
                <p className="text-[var(--muted-foreground)]">
                  {t("Objective")}: {item.objective_ref.id}
                  {item.objective_ref.version > 0
                    ? `@${item.objective_ref.version}`
                    : ""}
                </p>
              )}

              {item.school_answer && (
                <div className="rounded-md bg-[var(--muted)]/40 px-2 py-1">
                  <p className="whitespace-pre-wrap break-words">
                    {item.school_answer.stem}
                  </p>
                  <p className="text-[var(--muted-foreground)]">
                    {t("Original answer")}:{" "}
                    <span className="text-[var(--foreground)]">
                      {item.school_answer.answer}
                    </span>
                    {item.school_answer.grading_note
                      ? ` · ${t("Grading note")}: ${item.school_answer.grading_note}`
                      : ""}
                  </p>
                </div>
              )}

              {item.category !== "handover_check_due" && (
                <p className="text-[var(--muted-foreground)]">
                  {t("Help given")}:{" "}
                  {item.hints.count > 0
                    ? t("{{count}} hint(s)", { count: item.hints.count })
                    : t("None")}
                  {item.hints.count > 0 && item.hints.first_at
                    ? ` · ${t("First at")} ${formatAt(item.hints.first_at, i18n.language as Language)}`
                    : ""}
                  {item.latest_independent
                    ? ` · ${t("Latest independent answer")}: ${
                        item.latest_independent.result === "correct"
                          ? t("Correct")
                          : t("Incorrect")
                      }（${formatAt(item.latest_independent.at, i18n.language as Language)}）`
                    : ` · ${t("Latest independent answer")}: ${t("Pending verification")}`}
                </p>
              )}

              <p>
                {t("Owner")}:{" "}
                <span className="text-[var(--foreground)]">
                  {item.handover?.owner_username ?? t("Unassigned")}
                </span>
                {item.handover && ` · ${t("Next step")}: ${item.handover.next_step}`}
              </p>

              <p className="rounded-md bg-[var(--muted)]/40 px-2 py-1">
                {t("Suggested next step")}: {item.suggested_next_step}
              </p>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
