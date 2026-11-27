"use client";

import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { scopedUrl } from "@/lib/workspace-scope";
import { apiFetch } from "@/shared/api/client";
import type { TodayTask } from "./TodayTasks";

type HintEntry = {
  intervention_id: string;
  item_ref: { id: string; version: number };
  content_manifest_sha256: string;
  hint_version: number;
  level: number;
  text: string;
  trigger: string;
  at: string;
};

type Opened = {
  item: { id: string; version: number; stem: string };
  hints: HintEntry[];
  binding: { content_manifest_sha256: string };
  answer_format: { max_length: number };
};
type Attempt = {
  attempt_id: string;
  answer: string | null;
  result: string;
  correction_reason?: string | null;
  self_check?: string | null;
  phase?: string;
  reasoning?: string | null;
};
type ReviewBody = {
  attempts: Attempt[];
  hints: HintEntry[];
  independent_mastery_pending: boolean;
};

const BUTTON = "rounded border px-3 py-1 disabled:opacity-50";
const NOTE = "w-full rounded border bg-transparent px-2 py-1";
const MAX_NOTE_LENGTH = 500;

export default function TaskPractice({ task, workspace, onSubmitted }: {
  task: TodayTask;
  workspace: string;
  onSubmitted: (count: number) => void;
}) {
  const { t } = useTranslation();
  const [opened, setOpened] = useState<Opened | null>(null);
  const [history, setHistory] = useState<ReviewBody | null>(null);
  const [answer, setAnswer] = useState("");
  const [correctionReason, setCorrectionReason] = useState("");
  const [selfCheck, setSelfCheck] = useState("");
  const [reasoning, setReasoning] = useState("");
  const [result, setResult] = useState<string | null>(null);
  const [hintText, setHintText] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);
  const pending = useRef<AbortController | null>(null);
  const submission = useRef<{ payload: string; id: string } | null>(null);
  useEffect(() => () => pending.current?.abort(), []);
  // Z20 复测任务：无提示，独立作答后必写算理（后端 422 兜底不变，这里提前给门）。
  const isRetest = task.retest !== undefined;

  const request = async <T,>(path: string, accept: (body: T) => void, body?: object) => {
    if (pending.current) return;
    const controller = new AbortController();
    pending.current = controller;
    setBusy(true);
    setError(false);
    try {
      const response = await apiFetch(scopedUrl(path, workspace), {
        cache: "no-store",
        signal: controller.signal,
        ...(body && {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        }),
      });
      if (!response.ok) throw new Error("task unavailable");
      const data = await response.json() as T;
      if (!controller.signal.aborted) accept(data);
    } catch {
      if (!controller.signal.aborted) setError(true);
    } finally {
      pending.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  };

  const start = () => request<Opened>("/api/student-today/items", data => {
    submission.current = null;
    setOpened(data);
    setHistory(null);
    setAnswer("");
    setCorrectionReason("");
    setSelfCheck("");
    setReasoning("");
    setResult(null);
    // 开题读回已持久保存的提示（重登后可继续订正）；未保存过则不展示任何帮助。
    setHintText(data.hints.length > 0 ? data.hints[data.hints.length - 1].text : null);
  }, { assignment_ref: task.assignment_ref });

  const review = () => {
    const params = new URLSearchParams({
      assignment_id: task.assignment_ref.id,
      assignment_version: String(task.assignment_ref.version),
    });
    return request<ReviewBody>("/api/student-today/review?" + params, data => {
      setOpened(null);
      setResult(null);
      setHistory(data);
    });
  };

  const submit = () => {
    if (!opened || !answer.trim() || pending.current) return;
    if (isRetest && !reasoning.trim()) return;
    // 复测提交算理（必填）与自检（选填），服务端仅置空 correction_reason；学练提交订正/自检。
    const response = isRetest
      ? { answer, reasoning: reasoning.trim() || null, self_check: selfCheck.trim() || null }
      : { answer, correction_reason: correctionReason.trim() || null, self_check: selfCheck.trim() || null };
    const payload = JSON.stringify(response);
    if (submission.current?.payload !== payload) submission.current = { payload, id: crypto.randomUUID() };
    const { id, version } = opened.item;
    return request<{ result: string; attempt_count: number }>("/api/student-today/submit", data => {
      setResult(data.result);
      onSubmitted(data.attempt_count);
    }, {
      assignment_ref: task.assignment_ref,
      item: { id, version },
      content_manifest_sha256: opened.binding.content_manifest_sha256,
      attempt_id: submission.current.id,
      ...response,
    });
  };

  const hint = () => {
    if (!opened || hintText !== null) return;
    const { id, version } = opened.item;
    // 走共享 request 助手：pending.current 单飞（与 Start/Review/Submit 互斥）、
    // 卸载清理 abort、busy 锁定全部按钮、迟到响应按 aborted 丢弃。
    return request<{ hint: HintEntry; duplicate: boolean }>("/api/student-today/hint", data => {
      // 先落盘成功、后展示；请求体不带任何自报内容/时间。
      setHintText(data.hint.text);
    }, {
      assignment_ref: task.assignment_ref,
      item: { id, version },
      content_manifest_sha256: opened.binding.content_manifest_sha256,
    });
  };

  const outcome = (value: string) => value === "correct" ? t("Correct")
    : value === "incorrect" ? t("Incorrect") : t("Unknown");

  return (
    <div className="mt-3 space-y-2 text-sm">
      <div className="flex flex-wrap gap-2">
        {task.can_answer === true && (
          <button type="button" className={BUTTON} disabled={busy} onClick={start}>
            {t("Start")}
          </button>
        )}
        {task.attempt_count > 0 && (
          <button type="button" className={BUTTON} disabled={busy} onClick={review}>
            {t("Review")}
          </button>
        )}
      </div>
      {busy && <p role="status">{t("Loading...")}</p>}
      {error && <p role="alert">{t("Learning tasks are temporarily unavailable. Please try again.")}</p>}
      {opened && (
        <form className="space-y-2" onSubmit={event => { event.preventDefault(); void submit(); }}>
          <p>{opened.item.stem}</p>
          {!isRetest && (hintText === null ? (
            <button type="button" className={BUTTON}
              // 首次未提交前禁用（服务端 hint_requires_attempt 校验兜底不变）；
              // task.attempt_count 为任务卡快照，result 非空=本次会话已提交过。
              disabled={busy || (task.attempt_count === 0 && result === null)}
              onClick={hint}>
              {t("Hint")}
            </button>
          ) : (
            <p role="note">
              {t("Hint (level {{level}})", { level: 1 })}
              <span className="whitespace-pre-wrap break-words">{hintText}</span>
            </p>
          ))}
          {isRetest && (
            <p role="note">{t("Independent retest: no hints. Answer on your own, then explain your reasoning.")}</p>
          )}
          <label className="flex flex-wrap items-center gap-2">
            {t("Your answer")}
            <input
              className="rounded border bg-transparent px-2 py-1"
              autoComplete="off"
              inputMode="decimal"
              maxLength={opened.answer_format.max_length}
              value={answer}
              disabled={busy}
              onChange={event => setAnswer(event.target.value)}
            />
          </label>
          {isRetest ? (
            <>
              <label className="block">
                {t("Explain your reasoning (required)")}
                <textarea className={NOTE} rows={2} maxLength={MAX_NOTE_LENGTH} value={reasoning}
                  disabled={busy || result !== null} onChange={event => setReasoning(event.target.value)} />
              </label>
              <label className="block">
                {t("Self-check (optional)")}
                <textarea className={NOTE} rows={2} maxLength={MAX_NOTE_LENGTH} value={selfCheck}
                  disabled={busy || result !== null} onChange={event => setSelfCheck(event.target.value)} />
              </label>
            </>
          ) : (
            <>
              <label className="block">
                {t("Correction reason (optional)")}
                <textarea className={NOTE} rows={2} maxLength={MAX_NOTE_LENGTH} value={correctionReason}
                  disabled={busy || result !== null} onChange={event => setCorrectionReason(event.target.value)} />
              </label>
              <label className="block">
                {t("Self-check (optional)")}
                <textarea className={NOTE} rows={2} maxLength={MAX_NOTE_LENGTH} value={selfCheck}
                  disabled={busy || result !== null} onChange={event => setSelfCheck(event.target.value)} />
              </label>
            </>
          )}
          <button type="submit" className={BUTTON}
            disabled={busy || result !== null || !answer.trim() || (isRetest && !reasoning.trim())}>
            {t("Submit")}
          </button>
          {result && <p role="status">{outcome(result)}</p>}
        </form>
      )}
      {history && (
        <div className="space-y-1">
          {history.independent_mastery_pending && (
            <p role="note">{t("Independent mastery pending: this task is not yet verified as mastered independently.")}</p>
          )}
          <ul className="list-disc space-y-1 pl-5">
            {history.attempts.map(attempt => (
              <li key={attempt.attempt_id}>
                {t("Your answer")}: {attempt.answer ?? t("Unknown")} · {outcome(attempt.result)}
                {attempt.phase === "delayed" && <> · {t("Independent retest answer")}</>}
                {attempt.correction_reason && <p>{t("Correction reason")}: <span className="whitespace-pre-wrap break-words">{attempt.correction_reason}</span></p>}
                {attempt.self_check && <p>{t("Self-check")}: <span className="whitespace-pre-wrap break-words">{attempt.self_check}</span></p>}
                {attempt.reasoning && <p>{t("Reasoning")}: <span className="whitespace-pre-wrap break-words">{attempt.reasoning}</span></p>}
              </li>
            ))}
          </ul>
          {history.hints.length > 0 && (
            <ul className="list-disc space-y-1 pl-5">
              {history.hints.map(saved => (
                <li key={saved.intervention_id}>
                  {t("Hint (level {{level}})", { level: saved.level })}
                  <span className="whitespace-pre-wrap break-words">{saved.text}</span>
                  <span> · {saved.at}</span>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </div>
  );
}
