"use client";

// Z23 教练交接卡：append-only 交接链的当前态 + 编辑保存（CAS）。
// base=当前最新行 id，过期提交 409 提示刷新（保存失败时自动拉回当前态供第二人
// 接手，不静默覆盖）；同内容重试幂等；负责人只是标签，下拉只列出对该学生有
// 「布置学习材料」授权的真实关系，写入仍由服务端按真实授权校验。

import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import {
  fetchCoachHandovers,
  listGuardianRelationships,
  saveCoachHandover,
  type CoachHandoverRow,
} from "@/lib/guardian-api";
import { formatDate, type Language } from "@/lib/datetime";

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

interface Props {
  learnerUserId: string;
  onChanged: () => void;
}

export function CoachHandoverCard({ learnerUserId, onChanged }: Props) {
  const { t, i18n } = useTranslation();
  const gen = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const saveAbort = useRef<AbortController | null>(null);

  const [current, setCurrent] = useState<CoachHandoverRow | null>(null);
  const [history, setHistory] = useState<CoachHandoverRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [listError, setListError] = useState<string | null>(null);

  const [coaches, setCoaches] = useState<
    { user_id: string; username: string }[]
  >([]);

  const [nextStep, setNextStep] = useState("");
  const [nextCheckAt, setNextCheckAt] = useState("");
  const [ownerId, setOwnerId] = useState("");
  const [note, setNote] = useState("");
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [savedMessage, setSavedMessage] = useState<string | null>(null);

  const refresh = () => {
    const currentGen = ++gen.current;
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    void fetchCoachHandovers(learnerUserId, controller.signal)
      .then((res) => {
        if (currentGen !== gen.current || controller.signal.aborted) return;
        setCurrent(res.current);
        setHistory(res.history);
        setListError(null);
      })
      .catch((reason: unknown) => {
        if (currentGen !== gen.current || controller.signal.aborted) return;
        setListError((reason as Error).message);
      })
      .finally(() => {
        if (currentGen === gen.current && !controller.signal.aborted) setLoading(false);
      });
  };

  useEffect(() => {
    gen.current += 1;
    abortRef.current?.abort();
    saveAbort.current?.abort();
    setLoading(true);
    setCurrent(null);
    setHistory([]);
    setListError(null);
    setNextStep("");
    setNextCheckAt("");
    setOwnerId("");
    setNote("");
    setSaving(false);
    setSaveError(null);
    setSavedMessage(null);
    refresh();
    return () => {
      gen.current += 1;
      abortRef.current?.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [learnerUserId]);

  // 负责人候选＝对该学生有 assign_materials 授权的现行关系（含本人）；
  // 列表只作输入便利，写入仍由服务端按真实授权校验。
  useEffect(() => {
    const controller = new AbortController();
    void listGuardianRelationships()
      .then((rows) => {
        if (controller.signal.aborted) return;
        const seen = new Set<string>();
        const found: { user_id: string; username: string }[] = [];
        for (const row of rows) {
          if (
            row.learner_user_id !== learnerUserId ||
            row.revoked_at ||
            !row.permissions.includes("assign_materials") ||
            seen.has(row.guardian_user_id)
          ) {
            continue;
          }
          seen.add(row.guardian_user_id);
          found.push({
            user_id: row.guardian_user_id,
            username: row.guardian_username,
          });
        }
        setCoaches(found);
      })
      .catch(() => {
        if (!controller.signal.aborted) setCoaches([]);
      });
    return () => controller.abort();
  }, [learnerUserId]);

  const handleSubmit = (event: React.FormEvent) => {
    event.preventDefault();
    if (saving || !nextStep.trim()) return;
    const controller = new AbortController();
    saveAbort.current?.abort();
    saveAbort.current = controller;
    setSaving(true);
    setSaveError(null);
    setSavedMessage(null);
    const moment = nextCheckAt ? new Date(nextCheckAt) : null;
    void saveCoachHandover(
      {
        learner_user_id: learnerUserId,
        base_handover_id: current ? current.handover_id : null,
        owner_user_id: ownerId || null,
        next_step: nextStep.trim(),
        next_check_at: moment ? moment.toISOString() : null,
        note: note.trim(),
      },
      controller.signal,
    )
      .then((res) => {
        if (controller.signal.aborted) return;
        setSavedMessage(
          res.duplicate
            ? t("Saved (duplicate, no new record)")
            : t("Handover saved"),
        );
        setNextStep("");
        setNextCheckAt("");
        setOwnerId("");
        setNote("");
        refresh();
        onChanged();
      })
      .catch((reason: unknown) => {
        if (controller.signal.aborted) return;
        setSaveError((reason as Error).message);
        // CAS 过期（他人已更新）→ 拉回当前态供第二人接手，不静默覆盖。
        refresh();
      })
      .finally(() => {
        if (!controller.signal.aborted) setSaving(false);
      });
  };

  return (
    <div className="space-y-3 rounded-md border border-[var(--border)] p-3 text-xs">
      <div className="font-medium">{t("Coach handover")}</div>
      <p className="text-[var(--muted-foreground)]">
        {t(
          "Record who owns the follow-up and the next step; the second coach can take over after re-login. The owner is a label only and does not grant any data access.",
        )}
      </p>

      {listError && (
        <p className="rounded-md bg-red-500/10 px-2 py-1 text-red-600">{listError}</p>
      )}

      {loading ? (
        <p className="text-[var(--muted-foreground)]">{t("Loading…")}</p>
      ) : current ? (
        <div className="space-y-1 rounded-md bg-[var(--muted)]/40 px-2 py-1.5">
          <p>
            {t("Owner")}:{" "}
            <span className="font-medium">
              {current.owner_username ?? t("Unassigned")}
            </span>
            {` · ${t("Recorded by")}: ${current.operator_username ?? t("Unknown")}`}
          </p>
          <p className="whitespace-pre-wrap break-words">
            {t("Next step")}: {current.next_step}
          </p>
          <p className="text-[var(--muted-foreground)]">
            {t("Next check")}:{" "}
            {current.next_check_at
              ? formatAt(current.next_check_at, i18n.language as Language)
              : t("Not scheduled")}
            {` · ${t("Updated at")} ${formatAt(current.created_at, i18n.language as Language)}`}
          </p>
          {current.note && (
            <p className="whitespace-pre-wrap break-words text-[var(--muted-foreground)]">
              {t("Note")}: {current.note}
            </p>
          )}
        </div>
      ) : (
        <p className="text-[var(--muted-foreground)]">
          {t("No handover record yet for this learner.")}
        </p>
      )}

      <form onSubmit={handleSubmit} className="space-y-2">
        <label className="block">
          <span className="mb-1 block text-[var(--muted-foreground)]">
            {t("Next step (required)")}
          </span>
          <textarea
            value={nextStep}
            rows={2}
            maxLength={500}
            disabled={saving}
            onChange={(e) => setNextStep(e.target.value)}
            className="w-full rounded-md border border-[var(--border)] bg-[var(--background)] px-3 py-2"
          />
        </label>
        <div className="flex flex-wrap gap-2">
          <label className="block flex-1">
            <span className="mb-1 block text-[var(--muted-foreground)]">
              {t("Next check (optional, later than now)")}
            </span>
            <input
              type="datetime-local"
              value={nextCheckAt}
              disabled={saving}
              onChange={(e) => setNextCheckAt(e.target.value)}
              className="h-9 w-full rounded-md border border-[var(--border)] bg-[var(--background)] px-2"
            />
          </label>
          <label className="block flex-1">
            <span className="mb-1 block text-[var(--muted-foreground)]">
              {t("Owner (optional)")}
            </span>
            <select
              value={ownerId}
              disabled={saving}
              onChange={(e) => setOwnerId(e.target.value)}
              className="h-9 w-full rounded-md border border-[var(--border)] bg-[var(--background)] px-2"
            >
              <option value="">{t("Unassigned")}</option>
              {coaches.map((coach) => (
                <option key={coach.user_id} value={coach.user_id}>
                  {coach.username}
                </option>
              ))}
            </select>
          </label>
        </div>
        <label className="block">
          <span className="mb-1 block text-[var(--muted-foreground)]">
            {t("Handover note (optional)")}
          </span>
          <textarea
            value={note}
            rows={2}
            maxLength={500}
            disabled={saving}
            onChange={(e) => setNote(e.target.value)}
            className="w-full rounded-md border border-[var(--border)] bg-[var(--background)] px-3 py-2"
          />
        </label>
        <button
          type="submit"
          disabled={saving || !nextStep.trim()}
          className="rounded-md border border-[var(--border)] px-3 py-1.5 disabled:opacity-50"
        >
          {saving ? t("Saving…") : t("Save handover")}
        </button>
        {saveError && (
          <p className="rounded-md bg-red-500/10 px-2 py-1 text-red-600">{saveError}</p>
        )}
        {savedMessage && (
          <p className="rounded-md bg-emerald-500/10 px-2 py-1 text-emerald-700 dark:text-emerald-400">
            {savedMessage}
          </p>
        )}
      </form>

      {history.length > 0 && (
        <details className="rounded-md border border-[var(--border)] p-2">
          <summary className="cursor-pointer text-[var(--muted-foreground)]">
            {t("Handover history ({{count}})", { count: history.length })}
          </summary>
          <ol className="mt-2 space-y-1.5">
            {history.map((row) => (
              <li
                key={row.handover_id}
                className="rounded-md bg-[var(--muted)]/40 px-2 py-1"
              >
                <p className="text-[var(--muted-foreground)]">
                  {formatAt(row.created_at, i18n.language as Language)}
                  {` · ${row.operator_username ?? t("Unknown")} → ${
                    row.owner_username ?? t("Unassigned")
                  }`}
                </p>
                <p className="whitespace-pre-wrap break-words">{row.next_step}</p>
              </li>
            ))}
          </ol>
        </details>
      )}
    </div>
  );
}
