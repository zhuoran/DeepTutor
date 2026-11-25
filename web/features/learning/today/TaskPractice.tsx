"use client";

import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { scopedUrl } from "@/lib/workspace-scope";
import { apiFetch } from "@/shared/api/client";
import type { TodayTask } from "./TodayTasks";

type Opened = {
  item: { id: string; version: number; stem: string };
  binding: { content_manifest_sha256: string };
  answer_format: { max_length: number };
};
type Attempt = {
  attempt_id: string;
  answer: string | null;
  result: string;
  correction_reason?: string | null;
  self_check?: string | null;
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
  const [history, setHistory] = useState<Attempt[] | null>(null);
  const [answer, setAnswer] = useState("");
  const [correctionReason, setCorrectionReason] = useState("");
  const [selfCheck, setSelfCheck] = useState("");
  const [result, setResult] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);
  const pending = useRef<AbortController | null>(null);
  const submission = useRef<{ payload: string; id: string } | null>(null);
  useEffect(() => () => pending.current?.abort(), []);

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
    setResult(null);
  }, { assignment_ref: task.assignment_ref });

  const review = () => {
    const params = new URLSearchParams({
      assignment_id: task.assignment_ref.id,
      assignment_version: String(task.assignment_ref.version),
    });
    return request<{ attempts: Attempt[] }>("/api/student-today/review?" + params, data => {
      setOpened(null);
      setResult(null);
      setHistory(data.attempts);
    });
  };

  const submit = () => {
    if (!opened || !answer.trim() || pending.current) return;
    const response = { answer, correction_reason: correctionReason.trim() || null, self_check: selfCheck.trim() || null };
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
          <label className="flex flex-wrap items-center gap-2">
            {t("Your answer")}
            <input
              className="rounded border bg-transparent px-2 py-1"
              autoComplete="off"
              inputMode="decimal"
              maxLength={opened.answer_format.max_length}
              value={answer}
              disabled={busy || result !== null}
              onChange={event => setAnswer(event.target.value)}
            />
          </label>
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
          <button type="submit" className={BUTTON} disabled={busy || result !== null || !answer.trim()}>
            {t("Submit")}
          </button>
          {result && <p role="status">{outcome(result)}</p>}
        </form>
      )}
      {history && (
        <ul className="list-disc space-y-1 pl-5">
          {history.map(attempt => (
            <li key={attempt.attempt_id}>
              {t("Your answer")}: {attempt.answer ?? t("Unknown")} · {outcome(attempt.result)}
              {attempt.correction_reason && <p>{t("Correction reason")}: <span className="whitespace-pre-wrap break-words">{attempt.correction_reason}</span></p>}
              {attempt.self_check && <p>{t("Self-check")}: <span className="whitespace-pre-wrap break-words">{attempt.self_check}</span></p>}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
