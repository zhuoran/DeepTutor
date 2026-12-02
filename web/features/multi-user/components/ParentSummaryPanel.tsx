"use client";

// Z23 家长摘要：按当前锚定任务拉取事实预填草稿（服务端只回查真实证据，不调 LLM、
// 不自动外发），教练可编辑后显式确认保存；每版定格确认人与事实指纹，新事实到来后
// 旧版本标「未涵盖新证据」，旧版本仍可回查、不覆写。
// Z23 review 修复（B3）：确认时把编辑时所见的 current_sha 作为
// expected_evidence_sha256 传给服务端；期间有新事实写入则服务端 409 拒绝，前端
// 拉回最新证据并提示核对后重确认——不把确认瞬间的指纹盖到旧草稿上冒充涵盖。
//
// 加载语义：父组件用 key 绑定学员+锚定任务，切换即整体重挂（草稿区天然重置）；
// reloadKey 变化＝静默刷新（已存版本与 stale 标记更新，教练已手动编辑的草稿不自动
// 改写）；「按最新事实刷新草稿」＝强制重置为最新预填。effect 体内不做同步 setState
// （react-hooks/set-state-in-effect），全部状态回写都在异步回调里。

import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import {
  confirmCoachParentSummary,
  fetchCoachParentSummaries,
  GuardianApiError,
  type CoachParentSummariesResponse,
  type CoachRef,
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
  anchorRef: CoachRef;
  reloadKey: number;
}

export function ParentSummaryPanel({ learnerUserId, anchorRef, reloadKey }: Props) {
  const { t, i18n } = useTranslation();
  const gen = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const confirmAbort = useRef<AbortController | null>(null);
  // contentRef/lastPrefillRef：镜像编辑区内容与最近一次预填文本，静默刷新时判断
  // 教练是否已手动编辑（编辑过的草稿不自动改写，只有显式「按事实刷新」才覆盖）。
  const contentRef = useRef("");
  const lastPrefillRef = useRef("");

  const [data, setData] = useState<CoachParentSummariesResponse | null>(null);
  const [content, setContent] = useState("");
  const [loading, setLoading] = useState(true);
  const [listError, setListError] = useState<string | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [confirmError, setConfirmError] = useState<string | null>(null);
  const [confirmedMessage, setConfirmedMessage] = useState<string | null>(null);

  const load = useCallback(
    (force: boolean) => {
      const current = ++gen.current;
      abortRef.current?.abort();
      const controller = new AbortController();
      abortRef.current = controller;
      const anchor: CoachRef = { id: anchorRef.id, version: anchorRef.version };
      void fetchCoachParentSummaries(learnerUserId, anchor, controller.signal)
        .then((res) => {
          if (current !== gen.current || controller.signal.aborted) return;
          setData(res);
          if (
            force ||
            contentRef.current === "" ||
            contentRef.current === lastPrefillRef.current
          ) {
            contentRef.current = res.prefill;
            lastPrefillRef.current = res.prefill;
            setContent(res.prefill);
          }
        })
        .catch((reason: unknown) => {
          if (current !== gen.current || controller.signal.aborted) return;
          // 从未成功加载过才显式报错（首载失败可重试）；静默刷新失败保持上次呈现。
          if (lastPrefillRef.current === "" && contentRef.current === "") {
            setListError((reason as Error).message);
          }
        })
        .finally(() => {
          if (current === gen.current && !controller.signal.aborted) setLoading(false);
        });
    },
    [learnerUserId, anchorRef.id, anchorRef.version],
  );

  useEffect(() => {
    load(false);
    return () => {
      gen.current += 1;
      abortRef.current?.abort();
      confirmAbort.current?.abort();
    };
  }, [load, reloadKey]);

  const handleRefreshFromFacts = () => {
    setLoading(true);
    setListError(null);
    setConfirmedMessage(null);
    load(true);
  };

  const handleContentChange = (value: string) => {
    contentRef.current = value;
    setContent(value);
  };

  const handleConfirm = () => {
    if (confirming || !contentRef.current.trim()) return;
    const controller = new AbortController();
    confirmAbort.current?.abort();
    confirmAbort.current = controller;
    setConfirming(true);
    setConfirmError(null);
    setConfirmedMessage(null);
    // B3：绑定编辑时所见的指纹；服务端不等=期间有新事实→409，不静默盖章。
    const expectedSha = data?.current_sha ?? null;
    void confirmCoachParentSummary(
      learnerUserId,
      { id: anchorRef.id, version: anchorRef.version },
      contentRef.current.trim(),
      expectedSha,
      controller.signal,
    )
      .then((res) => {
        if (controller.signal.aborted) return;
        setConfirmedMessage(
          res.duplicate
            ? t("Saved (duplicate, no new record)")
            : t("Parent summary confirmed and saved"),
        );
        load(false);
      })
      .catch((reason: unknown) => {
        if (controller.signal.aborted) return;
        if (
          reason instanceof GuardianApiError &&
          reason.code === "summary_facts_changed"
        ) {
          // 保留手动编辑；静默拉回最新证据（未编辑过的草稿会更新预填），
          // 教练核对后再确认，第二次确认自动带新指纹。
          setConfirmError(
            t(
              "New facts arrived while confirming; the latest evidence has been loaded. Please review and confirm again.",
            ),
          );
          load(false);
          return;
        }
        setConfirmError((reason as Error).message);
      })
      .finally(() => {
        if (!controller.signal.aborted) setConfirming(false);
      });
  };

  return (
    <div className="space-y-3 rounded-md border border-[var(--border)] p-3 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <span className="font-medium">{t("Parent summary (coach-side only)")}</span>
          <span className="rounded bg-amber-500/10 px-1.5 py-0.5 text-amber-700 dark:text-amber-400">
            {t("Engineering simulation only")}
          </span>
        </div>
        <button
          type="button"
          onClick={handleRefreshFromFacts}
          disabled={loading}
          className="rounded-md border border-[var(--border)] px-2 py-1 disabled:opacity-50"
        >
          {loading ? t("Loading…") : t("Refresh draft from facts")}
        </button>
      </div>
      <p className="text-[var(--muted-foreground)]">
        {t(
          "Prefill is assembled from verifiable facts (original answer, help vs independent work, latest retest, unresolved points, next step). Edit freely, then confirm explicitly. Confirmed versions stay on the coach side only; nothing is sent automatically.",
        )}
      </p>

      {listError && (
        <p className="rounded-md bg-red-500/10 px-2 py-1 text-red-600">{listError}</p>
      )}

      {data && (
        <>
          <p className="text-[var(--muted-foreground)]">
            {t("Anchor task")}: {anchorRef.id}
            {anchorRef.version > 0 ? `@${anchorRef.version}` : ""} ·{" "}
            {t("Objective")}: {data.objective_ref.id}
          </p>
          <textarea
            value={content}
            rows={10}
            maxLength={2000}
            disabled={confirming}
            onChange={(e) => handleContentChange(e.target.value)}
            className="w-full rounded-md border border-[var(--border)] bg-[var(--background)] px-3 py-2"
          />
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={handleConfirm}
              disabled={confirming || !content.trim()}
              className="rounded-md border border-[var(--border)] px-3 py-1.5 disabled:opacity-50"
            >
              {confirming ? t("Saving…") : t("Confirm and save this version")}
            </button>
            <span className="text-[var(--muted-foreground)]">
              {t("Facts fingerprint")}: {data.current_sha.slice(0, 12)}…
            </span>
          </div>
          {confirmError && (
            <p className="rounded-md bg-red-500/10 px-2 py-1 text-red-600">
              {confirmError}
            </p>
          )}
          {confirmedMessage && (
            <p className="rounded-md bg-emerald-500/10 px-2 py-1 text-emerald-700 dark:text-emerald-400">
              {confirmedMessage}
            </p>
          )}

          {data.summaries.length > 0 && (
            <div className="space-y-1.5">
              <div className="text-[var(--muted-foreground)]">
                {t("Confirmed versions ({{count}})", { count: data.summaries.length })}
              </div>
              {data.summaries
                .slice()
                .reverse()
                .map((summary) => (
                  <details
                    key={summary.summary_id}
                    className="rounded-md border border-[var(--border)] p-2"
                  >
                    <summary className="cursor-pointer">
                      <span className="text-[var(--muted-foreground)]">
                        {formatAt(summary.confirmed_at, i18n.language as Language)}
                        {` · ${summary.confirmed_by_username ?? t("Unknown")}`}
                      </span>
                      {summary.stale && (
                        <span className="ml-2 rounded bg-amber-500/10 px-1.5 py-0.5 text-amber-700 dark:text-amber-400">
                          {t("Newer facts arrived; this version does not cover them")}
                        </span>
                      )}
                    </summary>
                    <p className="mt-1 whitespace-pre-wrap break-words">
                      {summary.content}
                    </p>
                  </details>
                ))}
            </div>
          )}
        </>
      )}
    </div>
  );
}
