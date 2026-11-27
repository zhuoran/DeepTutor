"use client";

import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import {
  getCoachAnswers,
  getCoachEvidence,
  getCoachTasks,
  recordCoachAnswer,
  type CoachAnswerEntry,
  type CoachEvidenceResponse,
  type CoachHintEntry,
  type CoachTaskItem,
  type RecordCoachAnswerResult,
} from "@/lib/guardian-api";
import { formatDate, type Language } from "@/lib/datetime";

interface Props {
  learnerUserId: string;
  learnerUsername: string;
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

export function GuardianCoachAnswerForm({
  learnerUserId,
  learnerUsername,
}: Props) {
  const { t, i18n } = useTranslation();
  const requestGen = useRef(0);
  const submitAbort = useRef<AbortController | null>(null);
  const reviewAbort = useRef<AbortController | null>(null);
  const evidenceAbort = useRef<AbortController | null>(null);

  const [loading, setLoading] = useState(true);
  const [tasksState, setTasksState] = useState<"ready" | "empty" | "unbound">(
    "empty",
  );
  const [tasks, setTasks] = useState<CoachTaskItem[]>([]);
  const [selectedKey, setSelectedKey] = useState<string>("");
  const [stem, setStem] = useState("");
  const [answer, setAnswer] = useState("");
  const [gradingNote, setGradingNote] = useState("");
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
  const [error, setError] = useState<string | null>(null);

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
        const preferred =
          res.tasks.find((item) => item.status === "draft") ?? res.tasks[0];
        if (preferred) {
          setSelectedKey(taskKey(preferred));
        }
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
    setReviewAnswers([]);
    setReviewHints([]);
    setIndependentPending(false);
    setEvidence(null);
    setEvidenceError(null);
    if (!selectedTask || selectedTask.status === "draft") {
      setLoadingReview(false);
      setLoadingEvidence(false);
      return;
    }

    const gen = requestGen.current;
    const controller = new AbortController();
    reviewAbort.current = controller;
    setLoadingReview(true);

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
        setError((reason as Error).message);
      })
      .finally(() => {
        if (gen === requestGen.current && !controller.signal.aborted) setLoadingReview(false);
      });

    // Z19 跨会话证据：所选学生+任务锚定同版本 objective_ref，跨该学生多任务只读回查。
    const evidenceController = new AbortController();
    evidenceAbort.current = evidenceController;
    setLoadingEvidence(true);
    void getCoachEvidence(
      learnerUserId,
      selectedTask.assignment_ref.id,
      selectedTask.assignment_ref.version,
      evidenceController.signal,
    )
      .then((res) => {
        if (gen !== requestGen.current || evidenceController.signal.aborted) return;
        setEvidence(res);
      })
      .catch((reason: unknown) => {
        if (gen !== requestGen.current || evidenceController.signal.aborted) return;
        setEvidenceError((reason as Error).message);
      })
      .finally(() => {
        if (gen === requestGen.current && !evidenceController.signal.aborted) setLoadingEvidence(false);
      });

    return () => {
      controller.abort();
      evidenceController.abort();
    };
  }, [selectedTask, learnerUserId]);

  const handleTaskChange = (nextKey: string) => {
    setSelectedKey(nextKey);
    setStem("");
    setAnswer("");
    setGradingNote("");
    setSubmitResult(null);
    setReviewAnswers([]);
    setReviewHints([]);
    setIndependentPending(false);
    setEvidence(null);
    setLoadingEvidence(false);
    setEvidenceError(null);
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
              {(independentPending || Boolean(evidence?.independent_mastery_pending)) && (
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
                  {/* 独立掌握待验横幅在上方回看区按任务展示；跨会话区给固定下一步指引
                      （界面本地化文案，不透传 API 固定中文）。 */}
                  <p className="font-medium">
                    {t("Next step: verify the calculation reasoning and the learner's self-check, then arrange an independent retest.")}
                  </p>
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
                              {/* 首次作答与订正可分辨：无提示的正确也不据此判独立掌握。 */}
                              <div>
                                <span className="font-medium">
                                  {index === 0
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
        </div>
      )}
    </section>
  );
}
