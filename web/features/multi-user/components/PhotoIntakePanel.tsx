"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import {
  coachPhotoFileUrl,
  coachRecognitionCropUrl,
  listCoachPhotos,
  recognizeCoachPhoto,
  uploadCoachPhoto,
  type CoachPhotoRow,
  type CoachRecognizeResponse,
  type CoachRecognitionRow,
} from "@/lib/guardian-api";
import { formatDate, type Language } from "@/lib/datetime";

// Z21 教练照片识别：上传 → 框选一道题 → 服务端裁剪+视觉识别出草稿 → 教练更正后
// 在既有原答表单里明确确认。识别只出草稿，不确认错因、不下发任务；失败行与
// 照片全部保留，可重试或手录。框选只做预览输入，权威裁剪由服务端按原图计算。
export interface PhotoIntakeDraft {
  stem: string;
  answer: string;
  grading_note: string;
  recognition_id: string;
}

// 服务端 photo_intake._MIN_RECT_SPAN 同值：选区每边至少占原图 5%。
const MIN_RECT_SPAN = 0.05;
const MAX_ORIGINAL_BYTES = 8 * 1024 * 1024;

interface Rect {
  x0: number;
  y0: number;
  x1: number;
  y1: number;
}

function normalizeRect(a: Rect): Rect {
  return {
    x0: Math.min(a.x0, a.x1),
    y0: Math.min(a.y0, a.y1),
    x1: Math.max(a.x0, a.x1),
    y1: Math.max(a.y0, a.y1),
  };
}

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

function statusLabelKey(status: CoachRecognitionRow["status"]): string {
  if (status === "draft") return "Draft";
  if (status === "failed") return "Failed";
  return "Confirmed";
}

export function PhotoIntakePanel({
  learnerUserId,
  onDraft,
  canFillDraft = true,
}: {
  learnerUserId: string;
  onDraft: (draft: PhotoIntakeDraft) => void;
  // 已下发/无草稿任务时工作台只读回看：不提供「填入表单」，确认条件不放宽。
  canFillDraft?: boolean;
}) {
  const { t, i18n } = useTranslation();
  const gen = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const dragStartRef = useRef<{ x: number; y: number } | null>(null);

  const [photos, setPhotos] = useState<CoachPhotoRow[] | null>(null);
  const [loadingPhotos, setLoadingPhotos] = useState(false);
  const [photosError, setPhotosError] = useState<string | null>(null);
  const [activePhotoId, setActivePhotoId] = useState<string | null>(null);
  const [dragRect, setDragRect] = useState<Rect | null>(null);
  const [uploading, setUploading] = useState(false);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [recognizing, setRecognizing] = useState(false);
  const [recognizeError, setRecognizeError] = useState<string | null>(null);
  const [result, setResult] = useState<CoachRecognizeResponse | null>(null);
  const [overLimit, setOverLimit] = useState<string | null>(null);
  const [filledKey, setFilledKey] = useState<string>("");

  const refreshPhotos = useCallback(() => {
    const myGen = ++gen.current;
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    setLoadingPhotos(true);
    void listCoachPhotos(learnerUserId, controller.signal)
      .then((res) => {
        if (myGen !== gen.current) return;
        setPhotos(res.photos);
        setPhotosError(null);
        setActivePhotoId((prev) => {
          if (prev && res.photos.some((p) => p.photo_id === prev)) return prev;
          return res.photos.length > 0
            ? res.photos[res.photos.length - 1].photo_id
            : null;
        });
      })
      .catch((reason: unknown) => {
        if (myGen !== gen.current || controller.signal.aborted) return;
        setPhotos([]);
        setPhotosError((reason as Error).message);
      })
      .finally(() => {
        if (myGen === gen.current) setLoadingPhotos(false);
      });
  }, [learnerUserId]);

  useEffect(() => {
    setPhotos(null);
    setActivePhotoId(null);
    setDragRect(null);
    setResult(null);
    setUploadError(null);
    setRecognizeError(null);
    setOverLimit(null);
    setFilledKey("");
    refreshPhotos();
    return () => {
      gen.current += 1;
      abortRef.current?.abort();
    };
  }, [refreshPhotos]);

  const activePhoto =
    photos?.find((item) => item.photo_id === activePhotoId) ?? null;

  const handleUpload = async (file: File) => {
    setUploadError(null);
    setResult(null);
    setOverLimit(null);
    if (
      !["image/png", "image/jpeg", "image/webp"].includes(
        file.type.toLowerCase(),
      )
    ) {
      setUploadError(t("Only PNG/JPEG/WebP photos are accepted."));
      return;
    }
    if (file.size > MAX_ORIGINAL_BYTES) {
      setUploadError(t("Photo exceeds the 8MB limit."));
      return;
    }
    setUploading(true);
    const myGen = gen.current;
    try {
      const dataUrl = await new Promise<string>((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result ?? ""));
        reader.onerror = () => reject(new Error("read failed"));
        reader.readAsDataURL(file);
      });
      const base64 = dataUrl.slice(dataUrl.indexOf(",") + 1);
      const res = await uploadCoachPhoto(learnerUserId, base64);
      if (myGen === gen.current) {
        setActivePhotoId(res.photo.photo_id);
        setDragRect(null);
        refreshPhotos();
      }
    } catch (reason: unknown) {
      setUploadError((reason as Error).message);
    } finally {
      setUploading(false);
    }
  };

  const pointToFraction = (
    event: React.PointerEvent<HTMLDivElement>,
  ): { x: number; y: number } => {
    const box = event.currentTarget.getBoundingClientRect();
    return {
      x: Math.min(1, Math.max(0, (event.clientX - box.left) / box.width)),
      y: Math.min(1, Math.max(0, (event.clientY - box.top) / box.height)),
    };
  };

  const handlePointerDown = (event: React.PointerEvent<HTMLDivElement>) => {
    if (!activePhoto) return;
    event.preventDefault();
    event.currentTarget.setPointerCapture(event.pointerId);
    const point = pointToFraction(event);
    dragStartRef.current = point;
    setDragRect({ x0: point.x, y0: point.y, x1: point.x, y1: point.y });
    setResult(null);
    setOverLimit(null);
    setRecognizeError(null);
  };

  const handlePointerMove = (event: React.PointerEvent<HTMLDivElement>) => {
    const start = dragStartRef.current;
    if (!start) return;
    const point = pointToFraction(event);
    setDragRect({ x0: start.x, y0: start.y, x1: point.x, y1: point.y });
  };

  const handlePointerUp = (event: React.PointerEvent<HTMLDivElement>) => {
    const start = dragStartRef.current;
    dragStartRef.current = null;
    if (!start) return;
    const point = pointToFraction(event);
    const rect = normalizeRect({
      x0: start.x,
      y0: start.y,
      x1: point.x,
      y1: point.y,
    });
    setDragRect(
      rect.x1 - rect.x0 >= MIN_RECT_SPAN && rect.y1 - rect.y0 >= MIN_RECT_SPAN
        ? rect
        : null,
    );
  };

  const wholePhoto = () => {
    if (!activePhoto) return;
    setDragRect({ x0: 0, y0: 0, x1: 1, y1: 1 });
    setRecognizeError(null);
  };

  const handleRecognize = async () => {
    if (!activePhoto || !dragRect) return;
    const genNow = gen.current;
    setRecognizing(true);
    setRecognizeError(null);
    setResult(null);
    setOverLimit(null);
    try {
      const rect = normalizeRect(dragRect);
      const res = await recognizeCoachPhoto(learnerUserId, activePhoto.photo_id, [
        rect.x0,
        rect.y0,
        rect.x1,
        rect.y1,
      ]);
      if (genNow !== gen.current) return;
      setResult(res);
      refreshPhotos();
    } catch (reason: unknown) {
      if (genNow !== gen.current) return;
      setRecognizeError((reason as Error).message);
    } finally {
      // recognizing 是纯 UI 状态，必须无条件复位：refreshPhotos() 会自增 gen，
      // 若沿用 gen 守卫，成功路径的按钮会永久停留在「Recognizing…」不可重试。
      setRecognizing(false);
    }
  };

  const viewStoredRecognition = (row: CoachRecognitionRow) => {
    // B2：点历史识别记录时必须切到它所属的照片——否则主预览仍显示旧照片，
    // 叠上这条记录的选区就是错配，再点识别还会拿旧照片配新 rect 送后端。
    setActivePhotoId(row.photo_id);
    setRecognizeError(null);
    setDragRect({
      x0: row.rect[0],
      y0: row.rect[1],
      x1: row.rect[2],
      y1: row.rect[3],
    });
    setResult({
      status: row.status,
      error_code: null,
      message:
        row.status === "failed"
          ? canFillDraft
            ? t(
                "You can retry, retake the photo, or enter the original answer manually below — uploaded photos are kept.",
              )
            : t(
                "You can retry or retake the photo — uploaded photos are kept.",
              )
          : "",
      recognition: row,
      learner_user_id: learnerUserId,
      student_ref: { id: row.student_id, version: 0 },
      engineering_simulation: true,
    });
    setOverLimit(null);
  };

  const draft = result?.recognition;
  const draftUsable =
    result?.status === "draft" &&
    draft != null &&
    Boolean(draft.stem_draft?.trim()) &&
    Boolean(draft.answer_draft?.trim());
  // 工作台回看已确认行：只读对照，不可再次填入（确认回链已成）。
  const draftConfirmed = result?.status === "confirmed" && draft != null;

  const fillDraft = () => {
    if (!draftUsable || !draft || !canFillDraft) return;
    const stem = draft.stem_draft ?? "";
    const answer = draft.answer_draft ?? "";
    const note = draft.grading_note_draft ?? "";
    const over: string[] = [];
    if (stem.length > 500) over.push(t("Stem draft"));
    if (answer.length > 128) over.push(t("Answer draft"));
    if (note.length > 500) over.push(t("Grading note draft"));
    setOverLimit(
      over.length > 0
        ? t(
            "Draft is too long for some fields (stem ≤500, answer ≤128): please shorten manually. The full draft is saved on the server.",
          )
        : null,
    );
    onDraft({
      stem,
      answer,
      grading_note: note,
      recognition_id: draft.recognition_id,
    });
    setFilledKey(draft.recognition_id);
  };

  const flags = draft?.flags ?? null;

  return (
    <div className="space-y-3 rounded-md border border-dashed border-[var(--border)] p-3">
      <div>
        <div className="text-xs font-medium">
          {t("Photo intake (engineering simulation)")}
        </div>
        <p className="mt-0.5 text-xs text-[var(--muted-foreground)]">
          {t(
            "Recognition only produces a draft — it never confirms errors or issues tasks by itself.",
          )}
        </p>
      </div>

      <label className="block text-xs">
        <span className="mb-1 block text-[var(--muted-foreground)]">
          {t("Upload a homework photo (PNG/JPEG/WebP, ≤8MB)")}
        </span>
        <input
          type="file"
          accept="image/png,image/jpeg,image/webp"
          disabled={uploading}
          onChange={(e) => {
            const file = e.target.files?.[0];
            e.target.value = "";
            if (file) void handleUpload(file);
          }}
          className="text-xs"
        />
      </label>

      {uploading && (
        <p className="text-xs text-[var(--muted-foreground)]">
          {t("Uploading…")}
        </p>
      )}
      {uploadError && (
        <p className="rounded-md bg-red-500/10 px-3 py-2 text-xs text-red-600">
          {t("Upload failed: {{message}}", { message: uploadError })}
        </p>
      )}

      {loadingPhotos ? (
        <p className="text-xs text-[var(--muted-foreground)]">
          {t("Loading photos…")}
        </p>
      ) : photosError ? (
        <p className="rounded-md bg-red-500/10 px-3 py-2 text-xs text-red-600">
          {t("Photos are unavailable right now.")}
        </p>
      ) : !activePhoto ? (
        <p className="text-xs text-[var(--muted-foreground)]">
          {t("No photos yet for this learner.")}
        </p>
      ) : (
        <div className="space-y-2">
          <p className="text-xs text-[var(--muted-foreground)]">
            {t(
              "Drag on the photo to select one question, then run recognition. Or",
            )}{" "}
            <button
              type="button"
              onClick={wholePhoto}
              className="underline underline-offset-2"
            >
              {t("Select whole photo")}
            </button>
          </p>

          <div
            onPointerDown={handlePointerDown}
            onPointerMove={handlePointerMove}
            onPointerUp={handlePointerUp}
            className="relative inline-block max-w-full cursor-crosshair select-none overflow-hidden rounded-md border border-[var(--border)]"
          >
            <img
              src={coachPhotoFileUrl(activePhoto.photo_id)}
              alt={t("Uploaded homework photo")}
              className="block max-h-80 w-auto max-w-full"
              draggable={false}
            />
            {dragRect && (
              <div
                className="pointer-events-none absolute border-2 border-sky-500 bg-sky-500/10"
                style={{
                  left: `${Math.min(dragRect.x0, dragRect.x1) * 100}%`,
                  top: `${Math.min(dragRect.y0, dragRect.y1) * 100}%`,
                  width: `${Math.abs(dragRect.x1 - dragRect.x0) * 100}%`,
                  height: `${Math.abs(dragRect.y1 - dragRect.y0) * 100}%`,
                }}
              />
            )}
          </div>

          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => void handleRecognize()}
              disabled={recognizing || !dragRect}
              className="rounded-md bg-[var(--primary)] px-3 py-1.5 text-xs font-medium text-[var(--primary-foreground)] disabled:opacity-50"
            >
              {recognizing
                ? t("Recognizing… (may take a while)")
                : t("Run recognition")}
            </button>
          </div>

          {recognizeError && (
            <p className="rounded-md bg-red-500/10 px-3 py-2 text-xs text-red-600">
              {recognizeError}
            </p>
          )}

          {result && result.status === "failed" && (
            <div className="space-y-1 rounded-md bg-amber-500/10 px-3 py-2 text-xs text-amber-700 dark:text-amber-400">
              <p>
                {t("Recognition failed: {{message}}", {
                  message: result.message,
                })}
              </p>
              <p>
                {canFillDraft
                  ? t(
                      "You can retry, retake the photo, or enter the original answer manually below — uploaded photos are kept.",
                    )
                  : t(
                      "You can retry or retake the photo — uploaded photos are kept.",
                    )}
              </p>
            </div>
          )}

          {result && result.status !== "failed" && draft && (
            <div className="space-y-2 rounded-md border border-[var(--border)] p-2 text-xs">
              <div className="font-medium">
                {draftConfirmed
                  ? t("Recognized draft (confirmed original answer)")
                  : t("Recognized draft (not confirmed yet)")}
              </div>
              <div className="flex flex-wrap gap-3">
                <div className="space-y-1">
                  <div className="text-[var(--muted-foreground)]">
                    {t("Server-side crop (what the model saw)")}
                  </div>
                  <img
                    src={coachRecognitionCropUrl(draft.recognition_id)}
                    alt={t("Selected question crop")}
                    className="block max-h-40 w-auto rounded-md border border-[var(--border)]"
                  />
                </div>
                <div className="min-w-48 flex-1 space-y-1">
                  <div>
                    <span className="text-[var(--muted-foreground)]">
                      {t("Stem draft")}:{" "}
                    </span>
                    <span className="whitespace-pre-wrap break-words">
                      {draft.stem_draft}
                    </span>
                  </div>
                  <div>
                    <span className="text-[var(--muted-foreground)]">
                      {t("Answer draft")}:{" "}
                    </span>
                    <span className="whitespace-pre-wrap break-words">
                      {draft.answer_draft}
                    </span>
                  </div>
                  {draft.grading_note_draft && (
                    <div>
                      <span className="text-[var(--muted-foreground)]">
                        {t("Grading note draft")}:{" "}
                      </span>
                      <span className="whitespace-pre-wrap break-words">
                        {draft.grading_note_draft}
                      </span>
                    </div>
                  )}
                </div>
              </div>
              {flags && (flags.low_confidence || flags.notes) && (
                <p className="rounded-md bg-amber-500/10 px-2 py-1 text-amber-700 dark:text-amber-400">
                  {t(
                    "Low confidence: please verify against the photo, retype, or retake.",
                  )}
                  {flags.notes ? ` ${flags.notes}` : ""}
                </p>
              )}
              {flags?.answer_unclear && (
                <p className="rounded-md bg-amber-500/10 px-2 py-1 text-amber-700 dark:text-amber-400">
                  {t(
                    "Student's answer is unclear: please type it manually after checking the photo.",
                  )}
                </p>
              )}
              {flags?.missing_student_work && (
                <p className="rounded-md bg-amber-500/10 px-2 py-1 text-amber-700 dark:text-amber-400">
                  {t(
                    "Key student work is missing: please retype or retake the photo.",
                  )}
                </p>
              )}
              <div className="flex flex-wrap items-center gap-2">
                {!draftConfirmed && canFillDraft && (
                  <button
                    type="button"
                    onClick={fillDraft}
                    disabled={!draftUsable}
                    className="rounded-md bg-[var(--primary)] px-3 py-1.5 text-xs font-medium text-[var(--primary-foreground)] disabled:opacity-50"
                  >
                    {t("Fill draft into the form below")}
                  </button>
                )}
                {!draftConfirmed && !canFillDraft && (
                  <span className="text-[var(--muted-foreground)]">
                    {t(
                      "This task is not a draft: photos and recognitions are read-only here.",
                    )}
                  </span>
                )}
                {draftConfirmed && (
                  <span className="text-[var(--muted-foreground)]">
                    {t(
                      "This recognition is confirmed and linked to an original answer; it is kept for review only.",
                    )}
                  </span>
                )}
                {filledKey === draft.recognition_id && !draftConfirmed && (
                  <span className="text-emerald-700 dark:text-emerald-400">
                    {t("Draft filled. Review, correct, then confirm.")}
                  </span>
                )}
              </div>
              {overLimit && (
                <p className="rounded-md bg-amber-500/10 px-2 py-1 text-amber-700 dark:text-amber-400">
                  {overLimit}
                </p>
              )}
            </div>
          )}

          {photos && photos.length > 0 && (
            <div className="space-y-1">
              <div className="text-xs font-medium">
                {t("Photo workbench (kept across sessions)")}
              </div>
              {photos.map((photo) => (
                <div
                  key={photo.photo_id}
                  className={`flex flex-wrap items-start gap-2 rounded-md border p-2 text-xs ${
                    photo.photo_id === activePhotoId
                      ? "border-[var(--primary)]"
                      : "border-[var(--border)]"
                  }`}
                >
                  <button
                    type="button"
                    onClick={() => {
                      setActivePhotoId(photo.photo_id);
                      setDragRect(null);
                      setResult(null);
                    }}
                    className="shrink-0"
                  >
                    <img
                      src={coachPhotoFileUrl(photo.photo_id)}
                      alt={t("Uploaded homework photo")}
                      className="block h-16 w-auto rounded-md border border-[var(--border)]"
                    />
                  </button>
                  <div className="min-w-40 flex-1 space-y-1">
                    <div className="text-[var(--muted-foreground)]">
                      {formatAt(photo.created_at, i18n.language as Language)}
                    </div>
                    {photo.recognitions.length === 0 ? (
                      <div className="text-[var(--muted-foreground)]">
                        {t("No recognition for this photo yet.")}
                      </div>
                    ) : (
                      photo.recognitions.map((row) => (
                        <button
                          key={row.recognition_id}
                          type="button"
                          onClick={() => viewStoredRecognition(row)}
                          className={`mr-1 rounded-md border px-1.5 py-0.5 ${
                            result?.recognition.recognition_id ===
                            row.recognition_id
                              ? "border-sky-500"
                              : "border-[var(--border)]"
                          }`}
                        >
                          {t(statusLabelKey(row.status))}
                          {row.linked_answer_ref
                            ? ` · ${t("linked to answer")}`
                            : ""}
                        </button>
                      ))
                    )}
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
