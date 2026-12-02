"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import {
  arrangeRetest,
  coachPhotoFileUrl,
  coachRecognitionCropUrl,
  decideRetest,
  getCoachAnswers,
  getCoachEvidence,
  getCoachTasks,
  getRetestCandidates,
  listRetests,
  recordCoachAnswer,
  type CoachAnswerEntry,
  type CoachEvidenceResponse,
  type CoachHintEntry,
  type CoachRef,
  type CoachTaskItem,
  type RecordCoachAnswerResult,
  type RetestCandidatesResponse,
  type RetestRow,
} from "@/lib/guardian-api";
import { formatDate, type Language } from "@/lib/datetime";
import { PhotoIntakePanel } from "@/features/multi-user/components/PhotoIntakePanel";
import { CoachHandoverCard } from "@/features/multi-user/components/CoachHandoverCard";
import { CoachTodoPanel } from "@/features/multi-user/components/CoachTodoPanel";
import { ParentSummaryPanel } from "@/features/multi-user/components/ParentSummaryPanel";

interface Props {
  learnerUserId: string;
  learnerUsername: string;
  // Z23 review 修复（B1）：设置页跨学生待办点击带入的精确锚定任务。
  // 父组件通过重挂载（key 变化）保证每次点击都拿到新值；表单在任务加载完成
  // 后优先选中锚定任务并回调清除。
  anchorRequest?: CoachRef | null;
  onAnchorConsumed?: () => void;
}

function taskKey(task: CoachTaskItem): string {
  return `${task.assignment_ref.id}@${task.assignment_ref.version}`;
}

// Z19：台账时间是 ISO 字符串；界面按当前语言本地化显示（无效值回退原文，旧记录友好）。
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

const RETEST_DECISION_LABEL: Record<string, string> = {
  close: "Close (mastered independently)",
  remediate: "Remediation needed",
  diagnose: "Diagnostic needed",
  absent: "Absent (no independent answer)",
};

function formatCriterion(item: unknown): string {
  if (typeof item === "string") return item;
  if (typeof item === "number" || typeof item === "boolean") return String(item);
  if (item == null) return "";
  try {
    return JSON.stringify(item);
  } catch {
    return String(item);
  }
}

// Z20 延迟独立复测：候选扫描 → 安排（明确到期时间）→ 判定（结项/补练/补诊断/缺席）。
// 列表行来自真实后端（含 delayed 作答史与评分要点）；界面只呈现与提交，
// 规则（到期校验/独立门槛/下次检查时间）全部以服务端校验为准，提交按钮做同门槛前置。
function RetestPanel({
  learnerUserId,
  anchorRef,
  onChanged,
}: {
  learnerUserId: string;
  anchorRef: CoachRef;
  onChanged: () => void;
}) {
  const { t, i18n } = useTranslation();
  const gen = useRef(0);
  // 列表刷新独立计数：refreshList 不再递增面板代际 gen，否则 arrange/decide
  // 成功回调里的 refreshList 会让 finally 的代际校验失败，arranging/deciding
  // 无法归零，同页后续安排/判定永久卡死。
  const listGen = useRef(0);
  const listAbort = useRef<AbortController | null>(null);
  const scanAbort = useRef<AbortController | null>(null);
  const arrangeAbort = useRef<AbortController | null>(null);
  const decideAbort = useRef<AbortController | null>(null);

  const [retests, setRetests] = useState<RetestRow[] | null>(null);
  const [listError, setListError] = useState<string | null>(null);
  const [scan, setScan] = useState<RetestCandidatesResponse | null>(null);
  const [scanning, setScanning] = useState(false);
  const [scanError, setScanError] = useState<string | null>(null);
  const [candidateKey, setCandidateKey] = useState("");
  const [dueAt, setDueAt] = useState("");
  const [note, setNote] = useState("");
  const [arranging, setArranging] = useState(false);
  const [arrangeError, setArrangeError] = useState<string | null>(null);
  const [arrangeOk, setArrangeOk] = useState(false);
  const [decision, setDecision] = useState("close");
  const [assisted, setAssisted] = useState(false);
  const [assistanceNote, setAssistanceNote] = useState("");
  const [reasoningConfirmed, setReasoningConfirmed] = useState(false);
  const [reasoningNote, setReasoningNote] = useState("");
  const [nextCheckAt, setNextCheckAt] = useState("");
  const [deciding, setDeciding] = useState(false);
  const [decisionError, setDecisionError] = useState<string | null>(null);
  const [decisionOk, setDecisionOk] = useState<string | null>(null);

  const anchorKey = `${anchorRef.id}@${anchorRef.version}`;

  const refreshList = useCallback(() => {
    const current = ++listGen.current;
    listAbort.current?.abort();
    const controller = new AbortController();
    listAbort.current = controller;
    void listRetests(learnerUserId, controller.signal)
      .then((res) => {
        if (current !== listGen.current) return;
        setRetests(res.retests);
        setListError(null);
      })
      .catch((reason: unknown) => {
        if (current !== listGen.current || controller.signal.aborted) return;
        setListError((reason as Error).message);
      });
  }, [learnerUserId]);

  useEffect(() => {
    refreshList();
    // 切换锚定任务：扫描/安排/判定为局部状态，全部复位（代际计数在 cleanup 中失效旧请求）。
    setScan(null);
    setScanError(null);
    setCandidateKey("");
    setDueAt("");
    setNote("");
    setArrangeError(null);
    setArrangeOk(false);
    setDecision("close");
    setAssisted(false);
    setAssistanceNote("");
    setReasoningConfirmed(false);
    setReasoningNote("");
    setNextCheckAt("");
    setDecisionError(null);
    setDecisionOk(null);
    // 在途标志一并复位：中断路径的 finally 会因 aborted 跳过，不复位会
    // 把 arranging/deciding/scanning 泄漏到切换后的新锚定任务上。
    setScanning(false);
    setArranging(false);
    setDeciding(false);
    return () => {
      gen.current += 1;
      listAbort.current?.abort();
      scanAbort.current?.abort();
      arrangeAbort.current?.abort();
      decideAbort.current?.abort();
    };
  }, [refreshList, anchorKey]);

  const runScan = () => {
    const current = gen.current;
    scanAbort.current?.abort();
    const controller = new AbortController();
    scanAbort.current = controller;
    setScanning(true);
    setScanError(null);
    setScan(null);
    void getRetestCandidates(
      learnerUserId,
      anchorRef.id,
      anchorRef.version,
      controller.signal,
    )
      .then((res) => {
        if (current !== gen.current || controller.signal.aborted) return;
        setScan(res);
        const first = res.candidates[0];
        if (first) {
          setCandidateKey(`${first.item_ref.id}@${first.item_ref.version}`);
        }
      })
      .catch((reason: unknown) => {
        if (current !== gen.current || controller.signal.aborted) return;
        setScanError((reason as Error).message);
      })
      .finally(() => {
        if (current === gen.current && !controller.signal.aborted) setScanning(false);
      });
  };

  const arrange = () => {
    const current = gen.current;
    const selected = scan?.candidates.find(
      (item) => `${item.item_ref.id}@${item.item_ref.version}` === candidateKey,
    );
    const dueMoment = dueAt ? new Date(dueAt) : null;
    if (!selected || !dueMoment || Number.isNaN(dueMoment.getTime())) return;
    arrangeAbort.current?.abort();
    const controller = new AbortController();
    arrangeAbort.current = controller;
    setArranging(true);
    setArrangeError(null);
    setArrangeOk(false);
    void arrangeRetest(
      {
        learner_user_id: learnerUserId,
        anchor_ref: anchorRef,
        item_ref: selected.item_ref,
        due_at: dueMoment.toISOString(),
        note: note.trim() || undefined,
      },
      controller.signal,
    )
      .then(() => {
        if (current !== gen.current || controller.signal.aborted) return;
        setArrangeOk(true);
        // 安排成功即清扫描区：锚定已有在途复测，再扫只会得到阻塞提示。
        setScan(null);
        setCandidateKey("");
        setDueAt("");
        setNote("");
        refreshList();
        onChanged();
      })
      .catch((reason: unknown) => {
        if (current !== gen.current || controller.signal.aborted) return;
        setArrangeError((reason as Error).message);
      })
      .finally(() => {
        if (current === gen.current && !controller.signal.aborted) setArranging(false);
      });
  };

  // 每锚定至多一个在途复测（部分唯一索引 retests_one_active）：后端已按真实时间戳排序，保留原序。
  const anchorRetests = (retests ?? []).filter(
    (row) =>
      row.anchor_ref.id === anchorRef.id &&
      row.anchor_ref.version === anchorRef.version,
  );
  const pendingRow = anchorRetests.find((row) => !row.decided);

  const decide = () => {
    const current = gen.current;
    if (!pendingRow) return;
    const nextMoment = nextCheckAt ? new Date(nextCheckAt) : null;
    if (decision !== "close" && (!nextMoment || Number.isNaN(nextMoment.getTime()))) return;
    decideAbort.current?.abort();
    const controller = new AbortController();
    decideAbort.current = controller;
    setDeciding(true);
    setDecisionError(null);
    setDecisionOk(null);
    void decideRetest(
      {
        learner_user_id: learnerUserId,
        retest_id: pendingRow.retest_id,
        decision: decision as "close" | "remediate" | "diagnose" | "absent",
        assisted,
        assistance_note: assistanceNote.trim() || undefined,
        reasoning_confirmed: reasoningConfirmed,
        reasoning_note: reasoningNote.trim() || undefined,
        next_check_at: nextMoment ? nextMoment.toISOString() : undefined,
      },
      controller.signal,
    )
      .then((res) => {
        if (current !== gen.current || controller.signal.aborted) return;
        setDecisionOk(
          res.duplicate
            ? t("Decision already recorded (duplicate submission ignored).")
            : t("Decision recorded."),
        );
        setAssisted(false);
        setAssistanceNote("");
        setReasoningConfirmed(false);
        setReasoningNote("");
        setNextCheckAt("");
        refreshList();
        onChanged();
      })
      .catch((reason: unknown) => {
        if (current !== gen.current || controller.signal.aborted) return;
        setDecisionError((reason as Error).message);
      })
      .finally(() => {
        if (current === gen.current && !controller.signal.aborted) setDeciding(false);
      });
  };

  return (
    <div className="space-y-3 rounded-md border border-[var(--border)] p-3 text-xs">
      <div className="font-medium">{t("Delayed independent retest")}</div>
      <p className="text-[var(--muted-foreground)]">
        {t(
          "Arrange a same-objective, unexposed reserved-check item with an explicit due time; judge the outcome against the scoring criteria.",
        )}
      </p>

      <div className="space-y-2">
        <button
          type="button"
          onClick={runScan}
          disabled={scanning}
          className="rounded-md border border-[var(--border)] px-3 py-1.5 disabled:opacity-50"
        >
          {scanning ? t("Scanning…") : t("Scan retest candidates")}
        </button>
        {scanError && (
          <p className="rounded-md bg-red-500/10 px-2 py-1 text-red-600">
            {scanError}
          </p>
        )}
        {scan && scan.state === "blocked" && (
          <ul className="space-y-1">
            {scan.blockers.map((blocker) => (
              <li
                key={blocker.code}
                className="rounded-md bg-amber-500/10 px-2 py-1 text-amber-700 dark:text-amber-400"
              >
                {blocker.message}
              </li>
            ))}
          </ul>
        )}
        {scan && scan.state === "ready" && (
          <div className="space-y-2">
            {scan.anchor.stem && (
              <div className="rounded-md bg-[var(--muted)]/40 px-2 py-1 text-[var(--muted-foreground)]">
                <span>{t("Anchor question stem")}: </span>
                <span className="whitespace-pre-wrap break-words text-[var(--foreground)]">
                  {scan.anchor.stem}
                </span>
              </div>
            )}
            {scan.candidates.length === 0 ? (
              <p className="text-[var(--muted-foreground)]">
                {t(
                  "No eligible retest candidates right now: approved numeric reserved-check items for this objective are exhausted.",
                )}
              </p>
            ) : (
              <div className="space-y-1">
                {scan.candidates.map((candidate) => (
                  <label
                    key={`${candidate.item_ref.id}@${candidate.item_ref.version}`}
                    className="flex items-start gap-2"
                  >
                    <input
                      type="radio"
                      name="retest-candidate"
                      checked={
                        candidateKey ===
                        `${candidate.item_ref.id}@${candidate.item_ref.version}`
                      }
                      onChange={() =>
                        setCandidateKey(
                          `${candidate.item_ref.id}@${candidate.item_ref.version}`,
                        )
                      }
                    />
                    <span>
                      <span className="whitespace-pre-wrap break-words">
                        {candidate.stem}
                      </span>
                      <span className="text-[var(--muted-foreground)]">
                        {" · "}
                        {t("Item family")}: {candidate.family_id || t("Unknown")}
                      </span>
                    </span>
                  </label>
                ))}
              </div>
            )}
            {scan.candidates.length > 0 && (
              <div className="space-y-2 rounded-md border border-[var(--border)] p-2">
                <label className="block">
                  <span className="mb-1 block text-[var(--muted-foreground)]">
                    {t("Due at (required, later than now)")}
                  </span>
                  <input
                    type="datetime-local"
                    value={dueAt}
                    disabled={arranging}
                    onChange={(e) => setDueAt(e.target.value)}
                    className="h-9 w-full rounded-md border border-[var(--border)] bg-[var(--background)] px-2"
                  />
                </label>
                <label className="block">
                  <span className="mb-1 block text-[var(--muted-foreground)]">
                    {t("Coach note (optional)")}
                  </span>
                  <textarea
                    value={note}
                    rows={2}
                    maxLength={500}
                    disabled={arranging}
                    onChange={(e) => setNote(e.target.value)}
                    className="w-full rounded-md border border-[var(--border)] bg-[var(--background)] px-3 py-2"
                  />
                </label>
                <button
                  type="button"
                  onClick={() => void arrange()}
                  disabled={arranging || !candidateKey || !dueAt}
                  className="rounded-md bg-[var(--primary)] px-3 py-1.5 font-medium text-[var(--primary-foreground)] disabled:opacity-50"
                >
                  {arranging ? t("Arranging…") : t("Arrange retest")}
                </button>
                {arrangeError && (
                  <p className="rounded-md bg-red-500/10 px-2 py-1 text-red-600">
                    {arrangeError}
                  </p>
                )}
              </div>
            )}
          </div>
        )}
      </div>

      {arrangeOk && (
        <p className="rounded-md bg-emerald-500/10 px-2 py-1 text-emerald-700 dark:text-emerald-400">
          {t(
            "Retest arranged. The learner can answer it from their task list after the due time.",
          )}
        </p>
      )}
      {decisionOk && (
        <p className="rounded-md bg-emerald-500/10 px-2 py-1 text-emerald-700 dark:text-emerald-400">
          {decisionOk}
        </p>
      )}

      {listError ? (
        <p className="text-[var(--muted-foreground)]">
          {t("Retest records are unavailable right now.")}
        </p>
      ) : !retests ? (
        <p className="text-[var(--muted-foreground)]">{t("Loading retests…")}</p>
      ) : anchorRetests.length === 0 ? (
        <p className="text-[var(--muted-foreground)]">
          {t("No retests arranged for this task yet.")}
        </p>
      ) : (
        <div className="space-y-2">
          {anchorRetests.map((row) => (
            <div
              key={row.retest_id}
              className="space-y-1 rounded-md border border-[var(--border)] p-2"
            >
              <div className="font-medium">
                {t("Retest {{id}}", { id: row.retest_id })}
                {" · "}
                {t("Due {{time}}", {
                  time: formatAt(row.due_at, i18n.language as Language),
                })}
                {" · "}
                {t(RETEST_DECISION_LABEL[row.decision ?? ""] ?? "Decision pending")}
              </div>
              <div className="whitespace-pre-wrap break-words">{row.stem}</div>
              {row.scoring && (() => {
                const criteriaItems = Array.isArray(row.scoring.criteria)
                  ? row.scoring.criteria.map(formatCriterion).filter(Boolean)
                  : [];
                const basis = typeof row.scoring.basis === "string" ? row.scoring.basis : "";
                const pendingHuman = row.scoring.status === "ai_draft_pending_human";
                if (criteriaItems.length === 0 && !basis && !pendingHuman) return null;
                return (
                  <div className="space-y-0.5 rounded-md bg-[var(--muted)]/30 p-2 text-[var(--muted-foreground)]">
                    {criteriaItems.length > 0 && (
                      <div>
                        <div className="font-medium text-[var(--foreground)]">
                          {t("Scoring criteria")}
                        </div>
                        <ul className="list-disc pl-4">
                          {criteriaItems.map((criterion, idx) => (
                            <li key={idx} className="whitespace-pre-wrap break-words">
                              {criterion}
                            </li>
                          ))}
                        </ul>
                      </div>
                    )}
                    {basis && (
                      <div>
                        {t("Scoring basis: {{text}}", { text: basis })}
                      </div>
                    )}
                    {pendingHuman && (
                      <div>{t("AI draft pending human verification")}</div>
                    )}
                  </div>
                );
              })()}
              <div className="text-[var(--muted-foreground)]">
                {t("Attempts: {{count}}", { count: row.delayed_attempt_count })}
                {" · "}
                {t("Hints: {{count}}", { count: row.hints.length })}
              </div>
              {row.attempts.map((attempt) => (
                <div key={attempt.attempt_id} className="space-y-0.5">
                  <div>
                    <span className="text-[var(--muted-foreground)]">
                      {t("Learner answer")}:{" "}
                    </span>
                    <span>
                      {attempt.answer ?? t("Answer not preserved (older record)")}
                    </span>
                    {" · "}
                    {t("Result: {{result}}", { result: attempt.result })}
                    {" · "}
                    {t("Used at")}:{" "}
                    {formatAt(attempt.at, i18n.language as Language)}
                  </div>
                  {attempt.reasoning && (
                    <div>
                      <span className="text-[var(--muted-foreground)]">
                        {t("Reasoning")}:{" "}
                      </span>
                      <span className="whitespace-pre-wrap break-words">
                        {attempt.reasoning}
                      </span>
                    </div>
                  )}
                  {attempt.self_check && (
                    <div>
                      <span className="text-[var(--muted-foreground)]">
                        {t("Self-check")}:{" "}
                      </span>
                      <span className="whitespace-pre-wrap break-words">
                        {attempt.self_check}
                      </span>
                    </div>
                  )}
                </div>
              ))}
              {row.decided ? (
                <div className="space-y-0.5 text-[var(--muted-foreground)]">
                  {row.assisted !== null && (
                    <div>
                      {t("Assisted during the retest")}:{" "}
                      {row.assisted ? t("Yes") : t("No")}
                      {row.assistance_note && ` · ${row.assistance_note}`}
                    </div>
                  )}
                  {row.reasoning_confirmed !== null && (
                    <div>
                      {t("Reasoning confirmed against the scoring criteria")}:{" "}
                      {row.reasoning_confirmed ? t("Yes") : t("No")}
                      {row.reasoning_note && ` · ${row.reasoning_note}`}
                    </div>
                  )}
                  {row.next_check_at && (
                    <div>
                      {t("Next check at")}:{" "}
                      {formatAt(row.next_check_at, i18n.language as Language)}
                    </div>
                  )}
                  {row.decided_at && (
                    <div>
                      {t("Decided at")}:{" "}
                      {formatAt(row.decided_at, i18n.language as Language)}
                    </div>
                  )}
                </div>
              ) : (
                <div className="space-y-2 rounded-md border border-[var(--border)] bg-[var(--muted)]/40 p-2">
                  <label className="block">
                    <span className="mb-1 block text-[var(--muted-foreground)]">
                      {t("Decision")}
                    </span>
                    <select
                      value={decision}
                      disabled={deciding}
                      onChange={(e) => setDecision(e.target.value)}
                      className="h-9 w-full rounded-md border border-[var(--border)] bg-[var(--background)] px-2"
                    >
                      {Object.entries(RETEST_DECISION_LABEL).map(([value, label]) => (
                        <option key={value} value={value}>
                          {t(label)}
                        </option>
                      ))}
                    </select>
                  </label>
                  <label className="flex items-center gap-2">
                    <input
                      type="checkbox"
                      checked={assisted}
                      disabled={deciding}
                      onChange={(e) => setAssisted(e.target.checked)}
                    />
                    {t("Learner received assistance during the retest")}
                  </label>
                  {decision === "close" && assisted && (
                    <p className="rounded-md bg-amber-500/10 px-2 py-1 text-amber-700 dark:text-amber-400">
                      {t(
                        "Assisted answers cannot be closed as independent mastery. Uncheck only if checked by mistake, or choose remediation/diagnostic.",
                      )}
                    </p>
                  )}
                  {assisted && (
                    <label className="block">
                      <span className="mb-1 block text-[var(--muted-foreground)]">
                        {t("Assistance note (required when assisted)")}
                      </span>
                      <textarea
                        value={assistanceNote}
                        rows={2}
                        maxLength={500}
                        disabled={deciding}
                        onChange={(e) => setAssistanceNote(e.target.value)}
                        className="w-full rounded-md border border-[var(--border)] bg-[var(--background)] px-3 py-2"
                      />
                    </label>
                  )}
                  <label className="flex items-center gap-2">
                    <input
                      type="checkbox"
                      checked={reasoningConfirmed}
                      disabled={deciding}
                      onChange={(e) => setReasoningConfirmed(e.target.checked)}
                    />
                    {t("Reasoning confirmed against the scoring criteria")}
                  </label>
                  {reasoningConfirmed && (
                    <label className="block">
                      <span className="mb-1 block text-[var(--muted-foreground)]">
                        {t("Reasoning note (optional)")}
                      </span>
                      <textarea
                        value={reasoningNote}
                        rows={2}
                        maxLength={500}
                        disabled={deciding}
                        onChange={(e) => setReasoningNote(e.target.value)}
                        className="w-full rounded-md border border-[var(--border)] bg-[var(--background)] px-3 py-2"
                      />
                    </label>
                  )}
                  {decision !== "close" && (
                    <label className="block">
                      <span className="mb-1 block text-[var(--muted-foreground)]">
                        {t(
                          "Next check at (required for remediation, diagnostic, or absent)",
                        )}
                      </span>
                      <input
                        type="datetime-local"
                        value={nextCheckAt}
                        disabled={deciding}
                        onChange={(e) => setNextCheckAt(e.target.value)}
                        className="h-9 w-full rounded-md border border-[var(--border)] bg-[var(--background)] px-2"
                      />
                    </label>
                  )}
                  <button
                    type="button"
                    onClick={() => void decide()}
                    disabled={
                      deciding ||
                      (assisted && !assistanceNote.trim()) ||
                      (decision === "close" && (assisted || !reasoningConfirmed)) ||
                      (decision !== "close" && !nextCheckAt)
                    }
                    className="rounded-md bg-[var(--primary)] px-3 py-1.5 font-medium text-[var(--primary-foreground)] disabled:opacity-50"
                  >
                    {deciding ? t("Recording…") : t("Record decision")}
                  </button>
                  {decisionError && (
                    <p className="rounded-md bg-red-500/10 px-2 py-1 text-red-600">
                      {decisionError}
                    </p>
                  )}
                </div>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

export function GuardianCoachAnswerForm({
  learnerUserId,
  learnerUsername,
  anchorRequest = null,
  onAnchorConsumed,
}: Props) {
  const { t, i18n } = useTranslation();
  const requestGen = useRef(0);
  const submitAbort = useRef<AbortController | null>(null);
  const reviewAbort = useRef<AbortController | null>(null);
  const evidenceAbort = useRef<AbortController | null>(null);
  // 挂载时快照锚定请求与消费回调：父组件用 key 重挂载保证新点击生效，表单不需要
  // 响应式追踪（也不把回调加入加载 effect 依赖，避免父组件渲染触发重复拉取）。
  const anchorRequestRef = useRef<CoachRef | null>(anchorRequest);
  const onAnchorConsumedRef = useRef(onAnchorConsumed);

  const [loading, setLoading] = useState(true);
  const [tasksState, setTasksState] = useState<"ready" | "empty" | "unbound">(
    "empty",
  );
  const [tasks, setTasks] = useState<CoachTaskItem[]>([]);
  const [selectedKey, setSelectedKey] = useState<string>("");
  const [stem, setStem] = useState("");
  const [answer, setAnswer] = useState("");
  const [gradingNote, setGradingNote] = useState("");
  // Z21：照片识别草稿回链 id；确认原答时随既有事务写入，手录保持 null。
  const [recognitionId, setRecognitionId] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [loadingReview, setLoadingReview] = useState(false);
  const [submitResult, setSubmitResult] =
    useState<RecordCoachAnswerResult | null>(null);
  const [reviewAnswers, setReviewAnswers] = useState<CoachAnswerEntry[]>([]);
  const [reviewHints, setReviewHints] = useState<CoachHintEntry[]>([]);
  const [independentPending, setIndependentPending] = useState(false);
  const [evidence, setEvidence] = useState<CoachEvidenceResponse | null>(null);
  const [loadingEvidence, setLoadingEvidence] = useState(false);
  const [evidenceError, setEvidenceError] = useState<string | null>(null);
  const [evidenceReloadKey, setEvidenceReloadKey] = useState(0);
  // Z23：待办/交接/摘要共用刷新计数（复测变化、交接保存、任务下发都会改变事实）。
  const [followupReloadKey, setFollowupReloadKey] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const loadedScopeRef = useRef<string>("");

  const handleRetestChanged = useCallback(() => {
    setEvidenceReloadKey((prev) => prev + 1);
    // Z23：复测安排/判定会改变待办投影与摘要事实指纹，一并联动刷新。
    setFollowupReloadKey((prev) => prev + 1);
  }, []);

  // Z23：交接保存成功后刷新待办与摘要（摘要 prefill/stale 含最新交接链）。
  const handleFollowupChanged = useCallback(() => {
    setFollowupReloadKey((prev) => prev + 1);
  }, []);

  useEffect(() => {
    const gen = ++requestGen.current;
    const controller = new AbortController();

    submitAbort.current?.abort();
    reviewAbort.current?.abort();
    evidenceAbort.current?.abort();
    setLoading(true);
    setTasksState("empty");
    setTasks([]);
    setSelectedKey("");
    setStem("");
    setAnswer("");
    setGradingNote("");
    setRecognitionId(null);
    setSubmitting(false);
    setLoadingReview(false);
    setSubmitResult(null);
    setReviewAnswers([]);
    setReviewHints([]);
    setIndependentPending(false);
    setEvidence(null);
    setLoadingEvidence(false);
    setEvidenceError(null);
    setError(null);

    void getCoachTasks(learnerUserId, controller.signal)
      .then((res) => {
        if (gen !== requestGen.current) return;
        setTasksState(res.state);
        setTasks(res.tasks);
        // 待办锚定优先于默认 draft 偏好：跨学生待办点击必须落在精确版本任务上。
        const anchor = anchorRequestRef.current;
        const anchored = anchor
          ? res.tasks.find(
              (item) =>
                item.assignment_ref.id === anchor.id &&
                item.assignment_ref.version === anchor.version,
            )
          : undefined;
        const preferred =
          anchored ?? res.tasks.find((item) => item.status === "draft") ?? res.tasks[0];
        if (preferred) {
          setSelectedKey(taskKey(preferred));
        }
        if (anchor) onAnchorConsumedRef.current?.();
      })
      .catch((reason: unknown) => {
        if (gen !== requestGen.current || controller.signal.aborted) return;
        setError((reason as Error).message);
      })
      .finally(() => {
        if (gen === requestGen.current) setLoading(false);
      });

    return () => {
      requestGen.current += 1;
      controller.abort();
      submitAbort.current?.abort();
      reviewAbort.current?.abort();
      evidenceAbort.current?.abort();
    };
  }, [learnerUserId]);

  const selectedTask =
    tasks.find((item) => taskKey(item) === selectedKey) ?? null;

  useEffect(() => {
    reviewAbort.current?.abort();
    evidenceAbort.current?.abort();
    const scope = selectedTask
      ? `${learnerUserId}|${taskKey(selectedTask)}|${selectedTask.status}`
      : "";
    const scopeChanged = loadedScopeRef.current !== scope;
    loadedScopeRef.current = scope;
    if (scopeChanged) {
      setReviewAnswers([]);
      setReviewHints([]);
      setIndependentPending(false);
      setEvidence(null);
      setEvidenceError(null);
    }
    if (!selectedTask || selectedTask.status === "draft") {
      setLoadingReview(false);
      setLoadingEvidence(false);
      return;
    }

    const gen = requestGen.current;
    const controller = new AbortController();
    reviewAbort.current = controller;
    if (scopeChanged) setLoadingReview(true);

    void getCoachAnswers(
      selectedTask.assignment_ref.id,
      selectedTask.assignment_ref.version,
      controller.signal,
    )
      .then((res) => {
        if (gen !== requestGen.current || controller.signal.aborted) return;
        setReviewAnswers(res.answers);
        setReviewHints(res.hints);
        setIndependentPending(res.independent_mastery_pending);
      })
      .catch((reason: unknown) => {
        if (gen !== requestGen.current || controller.signal.aborted) return;
        setIndependentPending(false);
        setError((reason as Error).message);
      })
      .finally(() => {
        if (gen === requestGen.current && !controller.signal.aborted) setLoadingReview(false);
      });

    // Z19/Z20 跨会话证据：所选学生+任务锚定同版本 objective_ref，跨该学生多任务只读回查；
    // 复测安排/判定后通过 evidenceReloadKey 刷新，保持同代际防过期与 Z19 故障兜底；
    // 刷新失败时清空旧 evidence，防止历史 close 压掉新读到的 pending=true。
    const evidenceController = new AbortController();
    evidenceAbort.current = evidenceController;
    if (scopeChanged) setLoadingEvidence(true);
    void getCoachEvidence(
      learnerUserId,
      selectedTask.assignment_ref.id,
      selectedTask.assignment_ref.version,
      evidenceController.signal,
    )
      .then((res) => {
        if (gen !== requestGen.current || evidenceController.signal.aborted) return;
        setEvidence(res);
        setEvidenceError(null);
      })
      .catch((reason: unknown) => {
        if (gen !== requestGen.current || evidenceController.signal.aborted) return;
        setEvidence(null);
        setEvidenceError((reason as Error).message);
      })
      .finally(() => {
        if (gen === requestGen.current && !evidenceController.signal.aborted) setLoadingEvidence(false);
      });

    return () => {
      controller.abort();
      evidenceController.abort();
    };
  }, [selectedTask, learnerUserId, evidenceReloadKey]);

  const handleTaskChange = (nextKey: string) => {
    setSelectedKey(nextKey);
    setStem("");
    setAnswer("");
    setGradingNote("");
    setRecognitionId(null);
    setSubmitResult(null);
    setReviewAnswers([]);
    setReviewHints([]);
    setIndependentPending(false);
    setEvidence(null);
    setLoadingEvidence(false);
    setEvidenceError(null);
    setError(null);
  };

  // Z23：待办「打开锚定任务」→ 回到既有任务流；找不到精确版本时不动作（待办卡内证据自足）。
  const handleOpenTodoAnchor = (ref: CoachRef) => {
    const target = tasks.find(
      (item) =>
        item.assignment_ref.id === ref.id &&
        item.assignment_ref.version === ref.version,
    );
    if (target) handleTaskChange(taskKey(target));
  };

  // Z21：照片识别草稿填入表单供教练更正；recognition_id 随确认事务回链。
  const handlePhotoDraft = (draft: {
    stem: string;
    answer: string;
    grading_note: string;
    recognition_id: string;
  }) => {
    setStem(draft.stem);
    setAnswer(draft.answer);
    setGradingNote(draft.grading_note);
    setRecognitionId(draft.recognition_id);
    setSubmitResult(null);
    setError(null);
  };

  const handleSubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!selectedTask || selectedTask.status !== "draft") return;
    const trimmedStem = stem.trim();
    const trimmedAnswer = answer.trim();
    const trimmedNote = gradingNote.trim();
    if (!trimmedStem || !trimmedAnswer) return;

    const gen = requestGen.current;
    submitAbort.current?.abort();
    const controller = new AbortController();
    submitAbort.current = controller;
    setSubmitting(true);
    setError(null);
    setSubmitResult(null);

    try {
      const result = await recordCoachAnswer(
        {
          student_ref: selectedTask.student_ref,
          assignment_ref: selectedTask.assignment_ref,
          objective_ref: selectedTask.objective_ref,
          stem: trimmedStem,
          answer: trimmedAnswer,
          grading_note: trimmedNote,
          recognition_id: recognitionId,
        },
        controller.signal,
      );
      if (gen !== requestGen.current) return;
      setSubmitResult(result);
      setTasks((prev) =>
        prev.map((item) =>
          taskKey(item) === taskKey(selectedTask)
            ? { ...item, status: "issued", has_coach_answer: true }
            : item,
        ),
      );
      // Z23：原答确认并下发后，摘要事实指纹已变化，静默刷新摘要待验状态。
      setFollowupReloadKey((prev) => prev + 1);
    } catch (reason: unknown) {
      if (gen !== requestGen.current || controller.signal.aborted) return;
      setError((reason as Error).message);
    } finally {
      if (gen === requestGen.current) setSubmitting(false);
    }
  };

  return (
    <section
      aria-label={t("School original answer (simulation)")}
      className="rounded-lg border border-[var(--border)] p-4"
    >
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <div>
          <h3 className="text-sm font-medium">
            {t("School original answer (simulation)")}
          </h3>
          <p className="mt-0.5 text-xs text-[var(--muted-foreground)]">
            {t(
              "Simulated permission environment (engineering verification only). Current learner: {{name}}",
              { name: learnerUsername },
            )}
          </p>
        </div>
      </div>

      {error && (
        <p className="mb-3 rounded-md bg-red-500/10 px-3 py-2 text-xs text-red-600">
          {error}
        </p>
      )}

      {/* Z23 教练待办：只投影复测/交接链真实事实（待复核/到期/跟进检查），
          每条可打开锚定任务回到既有原答/帮助/复测证据流；复测或交接变化后联动刷新。 */}
      {!loading && tasksState !== "unbound" && (
        <div className="mb-4 space-y-3">
          <CoachTodoPanel
            learnerUserId={learnerUserId}
            reloadKey={followupReloadKey}
            onSelectTask={handleOpenTodoAnchor}
          />
          {/* Z23 教练交接：append-only 链 + CAS 防并发覆盖；第二人刷新/重登后接手。 */}
          <CoachHandoverCard
            learnerUserId={learnerUserId}
            onChanged={handleFollowupChanged}
          />
        </div>
      )}

      {loading ? (
        <p className="text-xs text-[var(--muted-foreground)]">
          {t("Loading simulated tasks…")}
        </p>
      ) : tasksState === "unbound" ? (
        <p className="text-xs text-[var(--muted-foreground)]">
          {t("This learner is not linked to a simulated student.")}
        </p>
      ) : tasks.length === 0 ? (
        <p className="text-xs text-[var(--muted-foreground)]">
          {t("No draft or confirmed tasks for this learner.")}
        </p>
      ) : (
        <div className="space-y-4">
          <label className="block text-xs">
            <span className="mb-1 block text-[var(--muted-foreground)]">
              {t("Simulated task")}
            </span>
            <select
              value={selectedKey}
              disabled={submitting}
              onChange={(e) => handleTaskChange(e.target.value)}
              className="h-9 w-full rounded-md border border-[var(--border)] bg-[var(--background)] px-2 text-xs"
            >
              {tasks.map((task) => (
                <option key={taskKey(task)} value={taskKey(task)}>
                  {t("Task {{number}}", { number: task.display_index })} ·{" "}
                  {task.status === "draft" ? t("Draft") : t("Assigned")}
                </option>
              ))}
            </select>
          </label>

          {selectedTask && selectedTask.status === "draft" && (
            <form onSubmit={(e) => void handleSubmit(e)} className="space-y-3">
              {/* Z21：照片识别入口与草稿对照；填入草稿只预填字段，确认仍由下方表单显式提交。 */}
              <PhotoIntakePanel
                learnerUserId={learnerUserId}
                onDraft={handlePhotoDraft}
              />
              <label className="block text-xs">
                <span className="mb-1 block text-[var(--muted-foreground)]">
                  {t("School question stem")}
                </span>
                <textarea
                  value={stem}
                  required
                  maxLength={500}
                  rows={2}
                  disabled={submitting}
                  onChange={(e) => setStem(e.target.value)}
                  className="w-full rounded-md border border-[var(--border)] bg-[var(--background)] px-3 py-2 text-xs"
                />
              </label>

              <label className="block text-xs">
                <span className="mb-1 block text-[var(--muted-foreground)]">
                  {t("Original answer")}
                </span>
                <input
                  type="text"
                  value={answer}
                  required
                  maxLength={128}
                  disabled={submitting}
                  onChange={(e) => setAnswer(e.target.value)}
                  className="h-9 w-full rounded-md border border-[var(--border)] bg-[var(--background)] px-3 text-xs"
                />
              </label>

              <label className="block text-xs">
                <span className="mb-1 block text-[var(--muted-foreground)]">
                  {t("Grading note (optional)")}
                </span>
                <textarea
                  value={gradingNote}
                  maxLength={500}
                  rows={2}
                  disabled={submitting}
                  onChange={(e) => setGradingNote(e.target.value)}
                  className="w-full rounded-md border border-[var(--border)] bg-[var(--background)] px-3 py-2 text-xs"
                />
              </label>

              {/* 改进③：提交前明示识别关联，教练可显式取消——不影响草稿回看，只解除本次确认回链。 */}
              {recognitionId && (
                <p className="flex flex-wrap items-center gap-2 rounded-md bg-[var(--muted)] px-2 py-1.5 text-xs">
                  <span>
                    {t(
                      "Linked to a photo recognition: it will be confirmed together with this original answer.",
                    )}
                  </span>
                  <button
                    type="button"
                    onClick={() => setRecognitionId(null)}
                    className="underline"
                  >
                    {t("Unlink")}
                  </button>
                </p>
              )}

              <button
                type="submit"
                disabled={submitting || !stem.trim() || !answer.trim()}
                className="rounded-md bg-[var(--primary)] px-3 py-1.5 text-xs font-medium text-[var(--primary-foreground)] disabled:opacity-50"
              >
                {submitting
                  ? t("Confirming and issuing…")
                  : t("Confirm and issue draft")}
              </button>
            </form>
          )}

          {submitResult && (
            <div className="rounded-md bg-emerald-500/10 px-3 py-2 text-xs text-emerald-700 dark:text-emerald-400">
              {t("Original answer confirmed and draft task issued.")}
            </div>
          )}

          {selectedTask && selectedTask.status !== "draft" && (
            <div className="space-y-2 rounded-md border border-[var(--border)] bg-[var(--muted)]/40 p-3 text-xs">
              <div className="font-medium">
                {t("Confirmed original answer")}
              </div>
              {(independentPending ||
                Boolean(evidence && !evidenceError && evidence.independent_mastery_pending)) && (
                <p className="rounded-md bg-amber-500/10 px-2 py-1 text-amber-700 dark:text-amber-400">
                  {t("Independent mastery pending: this task is not yet verified as mastered independently.")}
                </p>
              )}
              {reviewHints.length > 0 && (
                <div className="space-y-1">
                  <div className="font-medium">
                    {t("Hints used by the learner")}
                  </div>
                  {reviewHints.map((entry) => (
                    <div key={entry.intervention_id} className="space-y-0.5">
                      <div>
                        <span className="text-[var(--muted-foreground)]">
                          {t("Hint (level {{level}})", { level: entry.level })}:{" "}
                        </span>
                        <span className="whitespace-pre-wrap break-words">{entry.text}</span>
                      </div>
                      <div className="text-[var(--muted-foreground)]">
                        {t("Used at")}:{" "}
                        {formatAt(entry.at, i18n.language as Language)}
                      </div>
                    </div>
                  ))}
                </div>
              )}
              {loadingReview ? (
                <p className="text-[var(--muted-foreground)]">
                  {t("Loading confirmed answer…")}
                </p>
              ) : reviewAnswers.length === 0 ? (
                <p className="text-[var(--muted-foreground)]">
                  {t("No confirmed original answer found for this task.")}
                </p>
              ) : (
                reviewAnswers.map((entry) => (
                  <div key={entry.answer_ref} className="space-y-1">
                    <div>
                      <span className="text-[var(--muted-foreground)]">
                        {t("School question stem")}:{" "}
                      </span>
                      <span>{entry.stem}</span>
                    </div>
                    <div>
                      <span className="text-[var(--muted-foreground)]">
                        {t("Original answer")}:{" "}
                      </span>
                      <span>{entry.answer}</span>
                    </div>
                    {entry.grading_note && (
                      <div>
                        <span className="text-[var(--muted-foreground)]">
                          {t("Grading note (optional)")}:{" "}
                        </span>
                        <span>{entry.grading_note}</span>
                      </div>
                    )}
                    {entry.recognition && (
                      <div className="space-y-1.5 rounded-md border border-[var(--border)] p-1.5">
                        {/* B3：已下发任务的识别原稿对照——草稿三字段＋flags＋原图入口，
                            让「确认的原答」与「照片识别原稿」可并排核验。 */}
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="rounded-md bg-[var(--muted)] px-1.5 py-0.5">
                            {t("From photo recognition")}
                          </span>
                          <span className="text-[var(--muted-foreground)]">
                            {t(
                              "Recognition draft (before manual confirmation)",
                            )}
                          </span>
                        </div>
                        <div className="flex flex-wrap gap-2">
                          <div className="space-y-0.5">
                            <div className="text-[var(--muted-foreground)]">
                              {t("Original photo")}
                            </div>
                            <img
                              src={coachPhotoFileUrl(
                                entry.recognition.photo_id,
                              )}
                              alt={t("Uploaded homework photo")}
                              className="block max-h-40 w-auto rounded-md border border-[var(--border)]"
                            />
                          </div>
                          <div className="space-y-0.5">
                            <div className="text-[var(--muted-foreground)]">
                              {t("Server-side crop (what the model saw)")}
                            </div>
                            <img
                              src={coachRecognitionCropUrl(
                                entry.recognition.recognition_id,
                              )}
                              alt={t("Selected question crop")}
                              className="block max-h-40 w-auto rounded-md border border-[var(--border)]"
                            />
                          </div>
                        </div>
                        <div>
                          <span className="text-[var(--muted-foreground)]">
                            {t("Stem draft")}:{" "}
                          </span>
                          <span className="whitespace-pre-wrap break-words">
                            {entry.recognition.stem_draft}
                          </span>
                        </div>
                        <div>
                          <span className="text-[var(--muted-foreground)]">
                            {t("Answer draft")}:{" "}
                          </span>
                          <span className="whitespace-pre-wrap break-words">
                            {entry.recognition.answer_draft}
                          </span>
                        </div>
                        {entry.recognition.grading_note_draft && (
                          <div>
                            <span className="text-[var(--muted-foreground)]">
                              {t("Grading note draft")}:{" "}
                            </span>
                            <span className="whitespace-pre-wrap break-words">
                              {entry.recognition.grading_note_draft}
                            </span>
                          </div>
                        )}
                        {entry.recognition.flags &&
                          (entry.recognition.flags.low_confidence ||
                            entry.recognition.flags.answer_unclear ||
                            entry.recognition.flags.missing_student_work ||
                            entry.recognition.flags.notes) && (
                            <p className="rounded-md bg-amber-500/10 px-2 py-1 text-amber-700 dark:text-amber-400">
                              {t("Recognition flags")}:{" "}
                              {[
                                entry.recognition.flags.low_confidence &&
                                  t("Low confidence"),
                                entry.recognition.flags.answer_unclear &&
                                  t("Answer unclear"),
                                entry.recognition.flags.missing_student_work &&
                                  t("Student work missing"),
                              ]
                                .filter(Boolean)
                                .join(" · ")}
                              {entry.recognition.flags.notes
                                ? ` ${entry.recognition.flags.notes}`
                                : ""}
                            </p>
                          )}
                      </div>
                    )}
                  </div>
                ))
              )}
            </div>
          )}

          {selectedTask && selectedTask.status !== "draft" && (
            <div className="space-y-2 rounded-md border border-[var(--border)] p-3 text-xs">
              <div className="font-medium">
                {t("Cross-session learning evidence (same objective)")}
              </div>
              {loadingEvidence ? (
                <p className="text-[var(--muted-foreground)]">
                  {t("Loading cross-session evidence…")}
                </p>
              ) : evidenceError ? (
                <p className="text-[var(--muted-foreground)]">
                  {t("Cross-session evidence is unavailable right now.")}
                </p>
              ) : evidence ? (
                <div className="space-y-2">
                  <p className="text-[var(--muted-foreground)]">
                    {t("Objective: {{id}} (v{{version}})", {
                      id: evidence.objective_ref.id,
                      version: evidence.objective_ref.version,
                    })}
                    {" · "}
                    {t("Tasks with the same objective: {{count}}", {
                      count: evidence.tasks.length,
                    })}
                  </p>
                  {/* Z20：按真实复测投影展示下一步与最近一轮状态（在途/结项/回流/未安排），不再硬编码。 */}
                  <p className="font-medium">
                    {evidence.retest_state?.active_retest ? (
                      t(
                        "Next step: wait for the learner to complete the scheduled independent retest after {{time}}, then record your decision.",
                        {
                          time: formatAt(
                            evidence.retest_state.active_retest.due_at,
                            i18n.language as Language,
                          ),
                        },
                      )
                    ) : !evidence.independent_mastery_pending &&
                      evidence.retest_state?.closed_retest ? (
                      t(
                        "Next step: objective closed via delayed independent retest; follow up at the next check if scheduled.",
                      )
                    ) : evidence.retest_state?.latest_retest?.decided ? (
                      evidence.retest_state.latest_retest.next_check_at ? (
                        t(
                          "Next step: follow up on {{decision}} and check again at {{time}}.",
                          {
                            decision: t(
                              RETEST_DECISION_LABEL[
                                evidence.retest_state.latest_retest.decision ?? ""
                              ] ?? "Decided",
                            ),
                            time: formatAt(
                              evidence.retest_state.latest_retest.next_check_at,
                              i18n.language as Language,
                            ),
                          },
                        )
                      ) : (
                        t("Next step: follow up on {{decision}}.", {
                          decision: t(
                            RETEST_DECISION_LABEL[
                              evidence.retest_state.latest_retest.decision ?? ""
                            ] ?? "Decided",
                          ),
                        })
                      )
                    ) : (
                      t(
                        "Next step: verify the calculation reasoning and the learner's self-check, then arrange an independent retest.",
                      )
                    )}
                  </p>
                  {evidence.retest_state && (
                    <p className="text-[var(--muted-foreground)]">
                      {evidence.retest_state.active_retest ? (
                        <>
                          {t("Independent mastery: pending; retest {{id}} is scheduled", {
                            id: evidence.retest_state.active_retest.retest_id,
                          })}
                          {" · "}
                          {t("due {{time}}", {
                            time: formatAt(
                              evidence.retest_state.active_retest.due_at,
                              i18n.language as Language,
                            ),
                          })}
                        </>
                      ) : !evidence.independent_mastery_pending &&
                        evidence.retest_state.closed_retest ? (
                        <>
                          {t("A closed retest exists (retest {{id}}); see the retest panel below.", {
                            id: evidence.retest_state.closed_retest.retest_id,
                          })}
                          {evidence.retest_state.closed_retest.next_check_at && (
                            <>
                              {" · "}
                              {t("Next check at")}:{" "}
                              {formatAt(
                                evidence.retest_state.closed_retest.next_check_at,
                                i18n.language as Language,
                              )}
                            </>
                          )}
                        </>
                      ) : evidence.retest_state.latest_retest?.decided ? (
                        <>
                          {t("Latest retest {{id}}: {{decision}}", {
                            id: evidence.retest_state.latest_retest.retest_id,
                            decision: t(
                              RETEST_DECISION_LABEL[
                                evidence.retest_state.latest_retest.decision ?? ""
                              ] ?? "Decided",
                            ),
                          })}
                          {evidence.retest_state.latest_retest.next_check_at && (
                            <>
                              {" · "}
                              {t("Next check at")}:{" "}
                              {formatAt(
                                evidence.retest_state.latest_retest.next_check_at,
                                i18n.language as Language,
                              )}
                            </>
                          )}
                        </>
                      ) : (
                        t("No delayed retest arranged for this objective yet.")
                      )}
                    </p>
                  )}
                  {evidence.tasks.map((task) => (
                    <div
                      key={`${task.assignment_ref.id}@${task.assignment_ref.version}`}
                      className="space-y-1 rounded-md border border-[var(--border)] p-2"
                    >
                      <div className="font-medium">
                        {t("Task {{id}} · created {{time}}", {
                          id: task.assignment_ref.id,
                          time: formatAt(task.created_at, i18n.language as Language),
                        })}
                      </div>
                      <div>
                        <span className="text-[var(--muted-foreground)]">
                          {t("School original answer")}:{" "}
                        </span>
                        {task.school_answers.length === 0 ? (
                          <span className="text-[var(--muted-foreground)]">
                            {t("No confirmed original answer found for this task.")}
                          </span>
                        ) : (
                          task.school_answers.map((entry) => (
                            <div key={entry.answer_ref} className="space-y-0.5">
                              <div>
                                <span className="text-[var(--muted-foreground)]">
                                  {t("School question stem")}:{" "}
                                </span>
                                <span>{entry.stem}</span>
                              </div>
                              <div>
                                <span className="text-[var(--muted-foreground)]">
                                  {t("Original answer")}:{" "}
                                </span>
                                <span>{entry.answer}</span>
                                <span className="text-[var(--muted-foreground)]">
                                  {" · "}
                                  {t("Used at")}:{" "}
                                  {formatAt(entry.created_at, i18n.language as Language)}
                                </span>
                              </div>
                              {entry.grading_note && (
                                <div>
                                  <span className="text-[var(--muted-foreground)]">
                                    {t("Grading note (optional)")}:{" "}
                                  </span>
                                  <span>{entry.grading_note}</span>
                                </div>
                              )}
                            </div>
                          ))
                        )}
                      </div>
                      <div className="space-y-0.5">
                        <span className="text-[var(--muted-foreground)]">
                          {t("In-app attempts")}:
                        </span>
                        {task.attempts.length === 0 ? (
                          <span className="text-[var(--muted-foreground)]">
                            {" "}
                            {t("No attempts recorded for this task.")}
                          </span>
                        ) : (
                          task.attempts.map((entry, index) => (
                            <div key={entry.attempt_id} className="space-y-0.5">
                              {/* Z20：延迟独立复测按 phase=delayed 标明，不再按序号误贴首次/订正；保留算理与自检。 */}
                              <div>
                                <span className="font-medium">
                                  {entry.phase === "delayed"
                                    ? t("Independent retest answer")
                                    : index === 0
                                      ? t("First in-app attempt")
                                      : t("Correction attempt")}
                                  :{" "}
                                </span>
                                <span>
                                  {entry.answer ??
                                    t("Answer not preserved (older record)")}
                                </span>
                              </div>
                              <div className="text-[var(--muted-foreground)]">
                                {t("Result: {{result}}", { result: entry.result })}
                                {" · "}
                                {t("Used at")}:{" "}
                                {formatAt(entry.at, i18n.language as Language)}
                              </div>
                              {entry.reasoning && (
                                <div className="text-[var(--muted-foreground)]">
                                  {t("Reasoning")}:{" "}
                                  <span className="whitespace-pre-wrap break-words">
                                    {entry.reasoning}
                                  </span>
                                </div>
                              )}
                              {entry.correction_reason && (
                                <div className="text-[var(--muted-foreground)]">
                                  {t("Correction reason: {{text}}", {
                                    text: entry.correction_reason,
                                  })}
                                </div>
                              )}
                              {entry.self_check && (
                                <div className="text-[var(--muted-foreground)]">
                                  {t("Self-check: {{text}}", {
                                    text: entry.self_check,
                                  })}
                                </div>
                              )}
                            </div>
                          ))
                        )}
                      </div>
                      <div className="space-y-0.5">
                        <span className="text-[var(--muted-foreground)]">
                          {t("Hints used by the learner")}:
                        </span>
                        {task.hints.length === 0 ? (
                          <span className="text-[var(--muted-foreground)]">
                            {" "}
                            {t("No hints recorded for this task.")}
                          </span>
                        ) : (
                          task.hints.map((hint) => (
                            <div key={hint.intervention_id}>
                              <span>
                                {t("Hint (level {{level}})", { level: hint.level })}:{" "}
                                {hint.text}
                              </span>
                              <span className="text-[var(--muted-foreground)]">
                                {" · "}
                                {t("Used at")}:{" "}
                                {formatAt(hint.at, i18n.language as Language)}
                              </span>
                            </div>
                          ))
                        )}
                      </div>
                    </div>
                  ))}
                </div>
              ) : null}
            </div>
          )}

          {/* Z20 延迟独立复测：与证据区同条件挂载，锚定为当前选中任务；操作后联动刷新父证据。 */}
          {selectedTask && selectedTask.status !== "draft" && (
            <RetestPanel
              learnerUserId={learnerUserId}
              anchorRef={selectedTask.assignment_ref}
              onChanged={handleRetestChanged}
            />
          )}

          {/* B3：已下发任务的照片工作台——只读回看（canFillDraft=false），不能填入表单；
              识别原稿对照在上方「已确认原答」区内随 answers 一并展示。 */}
          {selectedTask && selectedTask.status !== "draft" && (
            <PhotoIntakePanel
              learnerUserId={learnerUserId}
              onDraft={handlePhotoDraft}
              canFillDraft={false}
            />
          )}

          {/* Z23 家长摘要：同锚定任务（已下发）挂载；key 绑定学员+锚定任务，切换即
              整体重挂（草稿区天然重置为最新事实预填）；教练显式确认后保存版本，
              事实更新后旧版本标「不涵盖新事实」，仅教练端保存回看不自动发送。 */}
          {selectedTask && selectedTask.status !== "draft" && (
            <ParentSummaryPanel
              key={`${learnerUserId}|${selectedTask.assignment_ref.id}@${selectedTask.assignment_ref.version}`}
              learnerUserId={learnerUserId}
              anchorRef={selectedTask.assignment_ref}
              reloadKey={followupReloadKey}
            />
          )}
        </div>
      )}
    </section>
  );
}
