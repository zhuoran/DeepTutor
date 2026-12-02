import { apiFetch, apiUrl } from "@/lib/api";

export interface GuardianRelationship {
  id: string;
  guardian_user_id: string;
  guardian_username: string;
  learner_user_id: string;
  learner_username: string;
  permissions: string[];
  revoked_at?: string | null;
}

export interface GuardianReport {
  reading?: GuardianReadingSummary;
  learner: { id: string; username: string; disabled: boolean };
  assigned_materials: Array<{
    book_id: string;
    title?: string;
    permission: string;
  }>;
  grant_summary: {
    model_count: number;
    knowledge_base_count: number;
    skill_count: number;
  };
}

export interface GuardianReadingSummary {
  help_status?: "available" | "unavailable";
  help_total?: number;
  help_events?: Array<{
    material_id: string;
    material_title?: string;
    locator: number;
    question_id: string;
    question: string;
    help_kind: string;
    created_at: number;
  }>;
  reading_status: "available" | "not_initialized" | "migration_required";
  quiz_status: "available" | "not_initialized" | "migration_required";
  progress_total: number;
  progress: Array<{
    material_id: string;
    material_title?: string;
    latest_locator: number;
    latest_percentage: number;
    furthest_locator: number;
    furthest_percentage: number;
    updated_at: number;
  }>;
  activities: Array<{
    activity_id: string;
    material_id: string;
    extension_id: string;
    action: string;
    locator: number;
    created_at: number;
  }>;
  quiz_total: number;
  quizzes: Array<{
    id: number;
    question_id: string;
    material_id: string;
    material_title: string | null;
    section_title: string | null;
    question: string;
    is_correct: boolean | null;
    hints_used: number;
    attempt_count: number;
  }>;
  limit: number;
}

export interface GuardianMaterial {
  book_id: string;
  title?: string;
  assigned: boolean;
  permission: string;
}

export interface GuardianRestrictions {
  age_band: "6-8" | "9-12" | "13-15";
  allow_upload: boolean;
  allowed_surfaces: Array<"books" | "chat" | "reading" | "learning">;
  extensions: string[];
}

export interface GuardianExtension {
  id: string;
  name: string;
  version: string;
}

export interface CoachRef {
  id: string;
  version: number;
}

export interface CoachTaskItem {
  display_index: number;
  student_ref: CoachRef;
  assignment_ref: CoachRef;
  objective_ref: CoachRef;
  status: string;
  has_coach_answer: boolean;
}

export interface CoachTasksResponse {
  state: "ready" | "empty" | "unbound";
  learner_user_id: string;
  student_ref: CoachRef | null;
  tasks: CoachTaskItem[];
  engineering_simulation: boolean;
}

export interface RecordCoachAnswerPayload {
  student_ref: CoachRef;
  assignment_ref: CoachRef;
  objective_ref: CoachRef;
  stem: string;
  answer: string;
  grading_note: string;
  // Z21：从照片识别草稿确认时回链；手录路径不带或为 null。
  recognition_id?: string | null;
}

export interface RecordCoachAnswerResult {
  answer_ref: string;
  answer_sha256: string;
  confirmed: boolean;
  duplicate: boolean;
  engineering_simulation: boolean;
}

export interface CoachAnswerEntry {
  answer_ref: string;
  answer_sha256: string;
  objective_ref: CoachRef;
  assignment_ref: CoachRef;
  stem: string;
  answer: string;
  grading_note: string;
  created_at: string;
  // Z21：该原答来源的照片识别行（服务端回链投影，手录为 null）。
  recognition?: CoachRecognitionRow | null;
}

export interface CoachHintEntry {
  intervention_id: string;
  item_ref: CoachRef;
  content_manifest_sha256: string;
  hint_version: number;
  level: number;
  text: string;
  trigger: string;
  at: string;
}

export interface CoachAnswersReviewResponse {
  assignment_ref: CoachRef;
  answers: CoachAnswerEntry[];
  hints: CoachHintEntry[];
  independent_mastery_pending: boolean;
  engineering_simulation: boolean;
}

export interface CoachAttemptEntry {
  attempt_id: string;
  answer: string | null;
  result: string;
  item_ref: CoachRef;
  at: string;
  phase?: string;
  correction_reason: string | null;
  self_check: string | null;
  reasoning?: string | null;
}

export interface CoachEvidenceTask {
  assignment_ref: CoachRef;
  status: string;
  created_at: string;
  school_answers: CoachAnswerEntry[];
  attempts: CoachAttemptEntry[];
  hints: CoachHintEntry[];
}

export interface CoachEvidenceResponse {
  learner_user_id: string;
  student_ref: CoachRef;
  objective_ref: CoachRef;
  tasks: CoachEvidenceTask[];
  independent_mastery_pending: boolean;
  next_step: string;
  retest_state?: RetestState;
  engineering_simulation: boolean;
}

// Z20 延迟独立复测：候选扫描/安排/列表/判定（教练侧）与学生任务列表投影（学生侧）。
export interface RetestAnchorSummary {
  assignment_ref: CoachRef;
  objective_ref: CoachRef;
  status: string;
  stem?: string | null;
  school_answer_present: boolean;
  hint_count: number;
  corrected_after_help?: boolean;
}

export interface RetestCandidate {
  item_ref: CoachRef;
  family_id: string;
  stem: string;
}

export interface RetestCandidatesResponse {
  state: "ready" | "blocked";
  learner_user_id: string;
  student_ref: CoachRef;
  anchor: RetestAnchorSummary;
  blockers: Array<{ code: string; message: string }>;
  candidates: RetestCandidate[];
  pending_count: number;
  engineering_simulation: boolean;
}

export interface RetestScoringDraft {
  status?: string;
  basis?: string;
  criteria?: unknown;
  point_allocation?: unknown;
}

export interface RetestAttempt extends CoachAttemptEntry {
  phase: string;
  reasoning: string | null;
}

export interface RetestRow {
  retest_id: string;
  student_id: string;
  anchor_ref: CoachRef;
  objective_ref: CoachRef;
  assignment_ref: CoachRef;
  item_ref: CoachRef;
  family_id: string;
  stem: string;
  scoring: RetestScoringDraft | null;
  package_manifest_sha256: string;
  engineering_fixture: boolean;
  due_at: string;
  note: string;
  created_by: string;
  created_at: string;
  decision: string | null;
  assisted: boolean | null;
  assistance_note: string | null;
  reasoning_confirmed: boolean | null;
  reasoning_note: string | null;
  next_check_at: string | null;
  decided_by: string | null;
  decided_at: string | null;
  decided: boolean;
  status: string | null;
  attempts: RetestAttempt[];
  hints: CoachHintEntry[];
  delayed_attempt_count: number;
}

export interface RetestsResponse {
  state: "ready" | "empty";
  learner_user_id: string;
  student_ref: CoachRef;
  retests: RetestRow[];
  engineering_simulation: boolean;
}

export interface RetestArrangeResult {
  retest: RetestRow;
  assignment_ref: CoachRef;
  engineering_simulation: boolean;
}

export interface RetestDecisionResult {
  retest: RetestRow;
  duplicate: boolean;
  engineering_simulation: boolean;
}

export interface RetestState {
  independent_mastery_pending: boolean;
  active_retest: { retest_id: string; due_at: string } | null;
  closed_retest: {
    retest_id: string;
    decided_at: string;
    next_check_at: string | null;
  } | null;
  latest_retest?: {
    retest_id: string;
    decision: string | null;
    decided: boolean;
    due_at: string;
    decided_at: string | null;
    next_check_at: string | null;
  } | null;
}

export interface StudentTaskRetest {
  retest_id: string;
  due_at: string;
  anchor_assignment_ref: CoachRef;
  objective_ref: CoachRef;
  decision: string | null;
  decided: boolean;
  is_due: boolean;
}

export class GuardianApiError extends Error {
  status: number;
  code: string | null;

  constructor(message: string, status: number, code: string | null) {
    super(message);
    this.name = "GuardianApiError";
    this.status = status;
    this.code = code;
  }
}

function extractErrorCode(value: unknown): string | null {
  if (typeof value !== "object" || value === null || !("detail" in value)) {
    return null;
  }
  const detail = (value as { detail: unknown }).detail;
  if (
    typeof detail === "object" &&
    detail !== null &&
    "code" in detail &&
    typeof (detail as { code: unknown }).code === "string"
  ) {
    return (detail as { code: string }).code;
  }
  return null;
}

function extractDetail(value: unknown): string | null {
  if (typeof value !== "object" || value === null || !("detail" in value)) {
    return null;
  }
  const detail = (value as { detail: unknown }).detail;
  if (typeof detail === "string") return detail;
  if (
    typeof detail === "object" &&
    detail !== null &&
    "message" in detail &&
    typeof (detail as { message: unknown }).message === "string"
  ) {
    return (detail as { message: string }).message;
  }
  return null;
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await apiFetch(apiUrl(path), init);
  const data: unknown = await res.json().catch(() => null);
  if (!res.ok) {
    throw new GuardianApiError(
      extractDetail(data) ?? "Request failed",
      res.status,
      extractErrorCode(data),
    );
  }
  return data as T;
}

export async function listGuardianRelationships(): Promise<
  GuardianRelationship[]
> {
  const data = await request<{ relationships: GuardianRelationship[] }>(
    "/api/multi-user/me/guardianships",
  );
  return data.relationships;
}

export async function listAdminGuardianRelationships(): Promise<
  GuardianRelationship[]
> {
  const data = await request<{ relationships: GuardianRelationship[] }>(
    "/api/multi-user/guardians",
  );
  return data.relationships;
}

export async function authorizeGuardianRelationship(
  guardianId: string,
  learnerId: string,
  permissions: string[],
): Promise<GuardianRelationship> {
  const data = await request<{ relationship: GuardianRelationship }>(
    "/api/multi-user/guardians",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        guardian_user_id: guardianId,
        learner_user_id: learnerId,
        permissions,
      }),
    },
  );
  return data.relationship;
}

export async function revokeGuardianRelationship(
  relationshipId: string,
): Promise<void> {
  await request(
    `/api/multi-user/guardians/${encodeURIComponent(relationshipId)}`,
    { method: "DELETE" },
  );
}

export async function revokeMyGuardianRelationship(
  relationshipId: string,
): Promise<void> {
  await request(
    `/api/multi-user/me/guardianships/${encodeURIComponent(relationshipId)}`,
    { method: "DELETE" },
  );
}

export function getGuardianReport(learnerId: string): Promise<GuardianReport> {
  return request<GuardianReport>(
    `/api/multi-user/learners/${encodeURIComponent(learnerId)}/guardian-report`,
  );
}

export async function resetLearnerCredentials(
  learnerId: string,
  newPassword: string,
): Promise<void> {
  await request(
    `/api/multi-user/learners/${encodeURIComponent(learnerId)}/credentials/reset`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ new_password: newPassword }),
    },
  );
}

export async function getGuardianMaterials(
  learnerId: string,
): Promise<GuardianMaterial[]> {
  const data = await request<{ materials: GuardianMaterial[] }>(
    `/api/multi-user/learners/${encodeURIComponent(learnerId)}/materials`,
  );
  return data.materials;
}

export async function saveGuardianMaterials(
  learnerId: string,
  bookIds: string[],
): Promise<void> {
  await request(
    `/api/multi-user/learners/${encodeURIComponent(learnerId)}/materials`,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ book_ids: bookIds }),
    },
  );
}

export async function getGuardianRestrictions(learnerId: string): Promise<{
  restrictions: GuardianRestrictions;
  available_extensions: GuardianExtension[];
}> {
  return request(
    `/api/multi-user/learners/${encodeURIComponent(learnerId)}/restrictions`,
  );
}

export async function saveGuardianRestrictions(
  learnerId: string,
  restrictions: GuardianRestrictions,
): Promise<GuardianRestrictions> {
  const data = await request<{ restrictions: GuardianRestrictions }>(
    `/api/multi-user/learners/${encodeURIComponent(learnerId)}/restrictions`,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(restrictions),
    },
  );
  return data.restrictions;
}

export function getCoachTasks(
  learnerId: string,
  signal?: AbortSignal,
): Promise<CoachTasksResponse> {
  return request<CoachTasksResponse>(
    `/api/student-today/coach/tasks?learner_user_id=${encodeURIComponent(learnerId)}`,
    { signal },
  );
}

export function recordCoachAnswer(
  payload: RecordCoachAnswerPayload,
  signal?: AbortSignal,
): Promise<RecordCoachAnswerResult> {
  return request<RecordCoachAnswerResult>("/api/student-today/coach/answers", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    signal,
  });
}

export function getCoachAnswers(
  assignmentId: string,
  assignmentVersion: number,
  signal?: AbortSignal,
): Promise<CoachAnswersReviewResponse> {
  const params = new URLSearchParams({
    assignment_id: assignmentId,
    assignment_version: String(assignmentVersion),
  });
  return request<CoachAnswersReviewResponse>(
    `/api/student-today/coach/answers?${params.toString()}`,
    { signal },
  );
}

export function getCoachEvidence(
  learnerUserId: string,
  assignmentId: string,
  assignmentVersion: number,
  signal?: AbortSignal,
): Promise<CoachEvidenceResponse> {
  const params = new URLSearchParams({
    learner_user_id: learnerUserId,
    assignment_id: assignmentId,
    assignment_version: String(assignmentVersion),
  });
  return request<CoachEvidenceResponse>(
    `/api/student-today/coach/evidence?${params.toString()}`,
    { signal },
  );
}

export function getRetestCandidates(
  learnerUserId: string,
  assignmentId: string,
  assignmentVersion: number,
  signal?: AbortSignal,
): Promise<RetestCandidatesResponse> {
  const params = new URLSearchParams({
    learner_user_id: learnerUserId,
    assignment_id: assignmentId,
    assignment_version: String(assignmentVersion),
  });
  return request<RetestCandidatesResponse>(
    `/api/student-today/coach/retests/candidates?${params.toString()}`,
    { signal },
  );
}

export function arrangeRetest(
  payload: {
    learner_user_id: string;
    anchor_ref: CoachRef;
    item_ref: CoachRef;
    due_at: string;
    note?: string;
  },
  signal?: AbortSignal,
): Promise<RetestArrangeResult> {
  return request<RetestArrangeResult>("/api/student-today/coach/retests", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    signal,
  });
}

export function listRetests(
  learnerUserId: string,
  signal?: AbortSignal,
): Promise<RetestsResponse> {
  return request<RetestsResponse>(
    `/api/student-today/coach/retests?learner_user_id=${encodeURIComponent(learnerUserId)}`,
    { signal },
  );
}

export function decideRetest(
  payload: {
    learner_user_id: string;
    retest_id: string;
    decision: "close" | "remediate" | "diagnose" | "absent";
    assisted: boolean;
    assistance_note?: string;
    reasoning_confirmed: boolean;
    reasoning_note?: string;
    next_check_at?: string | null;
  },
  signal?: AbortSignal,
): Promise<RetestDecisionResult> {
  return request<RetestDecisionResult>(
    "/api/student-today/coach/retests/decision",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal,
    },
  );
}

// Z21 教练照片识别：上传作业照片（base64 请求体）、框选一道题识别、照片/识别记录回看。
// 识别只出草稿，不确认错因、不下发；确认仍走既有 recordCoachAnswer 事务。
export interface CoachRecognitionFlags {
  low_confidence?: boolean;
  answer_unclear?: boolean;
  missing_student_work?: boolean;
  notes?: string;
}

export interface CoachRecognitionRow {
  recognition_id: string;
  photo_id: string;
  student_id: string;
  crop_mime: string;
  rect: number[];
  status: "draft" | "failed" | "confirmed";
  stem_draft: string | null;
  answer_draft: string | null;
  grading_note_draft: string | null;
  flags: CoachRecognitionFlags | null;
  created_at: string;
  confirmed_at: string | null;
  confirmed_by: string | null;
  linked_answer_ref: string | null;
}

export interface CoachPhotoRow {
  photo_id: string;
  student_id: string;
  mime: string;
  size_bytes: number;
  created_at: string;
  recognitions: CoachRecognitionRow[];
}

export interface CoachPhotoUploadResponse {
  photo: Omit<CoachPhotoRow, "recognitions"> & { content_sha256: string };
  learner_user_id: string;
  student_ref: CoachRef;
  engineering_simulation: boolean;
}

export interface CoachRecognizeResponse {
  // confirmed 仅出现在照片工作台回看已确认行时（只读对照，不可再填入）。
  status: "draft" | "failed" | "confirmed";
  error_code: string | null;
  message: string;
  recognition: CoachRecognitionRow;
  learner_user_id: string;
  student_ref: CoachRef;
  engineering_simulation: boolean;
}

export interface CoachPhotosResponse {
  state: "ready" | "empty";
  learner_user_id: string;
  student_ref: CoachRef;
  photos: CoachPhotoRow[];
  engineering_simulation: boolean;
}

export function uploadCoachPhoto(
  learnerUserId: string,
  imageB64: string,
  signal?: AbortSignal,
): Promise<CoachPhotoUploadResponse> {
  return request<CoachPhotoUploadResponse>(
    "/api/student-today/coach/photo-intake/photos",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ learner_user_id: learnerUserId, image_b64: imageB64 }),
      signal,
    },
  );
}

export function recognizeCoachPhoto(
  learnerUserId: string,
  photoId: string,
  rect: number[],
  signal?: AbortSignal,
): Promise<CoachRecognizeResponse> {
  return request<CoachRecognizeResponse>(
    "/api/student-today/coach/photo-intake/recognitions",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        learner_user_id: learnerUserId,
        photo_id: photoId,
        rect,
      }),
      signal,
    },
  );
}

export function listCoachPhotos(
  learnerUserId: string,
  signal?: AbortSignal,
): Promise<CoachPhotosResponse> {
  return request<CoachPhotosResponse>(
    `/api/student-today/coach/photo-intake/photos?learner_user_id=${encodeURIComponent(learnerUserId)}`,
    { signal },
  );
}

// 原图/服务端裁剪图私读走同源 cookie 认证，直接作为 <img src>。
export function coachPhotoFileUrl(photoId: string): string {
  return apiUrl(
    `/api/student-today/coach/photo-intake/photos/${encodeURIComponent(photoId)}/file`,
  );
}

export function coachRecognitionCropUrl(recognitionId: string): string {
  return apiUrl(
    `/api/student-today/coach/photo-intake/recognitions/${encodeURIComponent(recognitionId)}/crop`,
  );
}

// ---------------------------------------------------------------------------
// Z23 两人交接与家长反馈：教练待办（只读投影）/ append-only 交接链（CAS）/
// 家长摘要（预填草稿 → 教练显式确认，版本与事实指纹可回查）。
// ---------------------------------------------------------------------------

export interface CoachHandoverRow {
  handover_id: string;
  student_id: string;
  parent_handover_id: string | null;
  owner_user_id: string | null;
  owner_username: string | null;
  next_step: string;
  next_check_at: string | null;
  note: string;
  operator_user_id: string;
  operator_username: string | null;
  created_at: string;
}

export interface CoachTodoHandoverState {
  handover_id: string;
  owner_user_id: string | null;
  owner_username?: string | null;
  next_step: string;
  next_check_at: string | null;
  updated_at: string;
  operator_user_id: string;
  operator_username?: string | null;
}

export interface CoachTodoItem {
  category:
    | "retest_review"
    | "retest_due"
    | "check_due"
    | "handover_check_due";
  student_id: string;
  learner_user_id: string | null;
  learner_username: string | null;
  objective_ref: CoachRef | null;
  anchor_assignment_ref: CoachRef | null;
  retest_id: string | null;
  retest_assignment_ref: CoachRef | null;
  retest_due_at: string | null;
  retest_next_check_at: string | null;
  retest_decision: string | null;
  triggered_at: string;
  school_answer: {
    answer_ref: string;
    stem: string;
    answer: string;
    grading_note: string;
    created_at: string;
    assignment_ref: CoachRef;
  } | null;
  hints: { count: number; first_at: string | null; last_at: string | null };
  latest_independent: {
    attempt_id: string;
    result: string;
    at: string;
  } | null;
  handover: CoachTodoHandoverState | null;
  suggested_next_step: string;
}

export interface CoachTodosResponse {
  state: "ready" | "empty";
  // 单学生模式=该学员；跨学生汇总模式=null
  learner_user_id: string | null;
  student_ref: CoachRef | null;
  todos: CoachTodoItem[];
  engineering_simulation: boolean;
}

export interface CoachAuthorizedCoach {
  user_id: string;
  username: string | null;
}

export interface CoachHandoversResponse {
  current: CoachHandoverRow | null;
  history: CoachHandoverRow[];
  learner_user_id: string;
  student_ref: CoachRef;
  authorized_coaches: CoachAuthorizedCoach[];
  engineering_simulation: boolean;
}

export interface CoachHandoverSavePayload {
  learner_user_id: string;
  base_handover_id: string | null;
  owner_user_id: string | null;
  next_step: string;
  next_check_at: string | null;
  note: string;
}

export interface CoachHandoverSaveResponse {
  handover: CoachHandoverRow;
  duplicate: boolean;
  learner_user_id: string;
  student_ref: CoachRef;
  authorized_coaches: CoachAuthorizedCoach[];
  engineering_simulation: boolean;
}

export interface CoachParentSummaryRow {
  summary_id: string;
  student_id: string;
  objective_ref: CoachRef;
  content: string;
  evidence_refs: Record<string, unknown>;
  evidence_sha256: string;
  confirmed_by: string;
  confirmed_by_username: string | null;
  confirmed_at: string;
  stale: boolean;
}

export interface CoachParentSummariesResponse {
  learner_user_id: string;
  student_ref: CoachRef;
  anchor_assignment_ref: CoachRef;
  objective_ref: CoachRef;
  current_sha: string;
  prefill: string;
  summaries: CoachParentSummaryRow[];
  engineering_simulation: boolean;
}

export interface CoachParentSummaryConfirmResponse {
  summary: CoachParentSummaryRow;
  duplicate: boolean;
  current_sha: string;
  learner_user_id: string;
  student_ref: CoachRef;
  engineering_simulation: boolean;
}

export function fetchCoachTodos(
  // 不传=跨学生汇总（服务端按教练授权范围聚合）
  learnerUserId?: string | null,
  signal?: AbortSignal,
): Promise<CoachTodosResponse> {
  const query = learnerUserId
    ? `?learner_user_id=${encodeURIComponent(learnerUserId)}`
    : "";
  return request<CoachTodosResponse>(
    `/api/student-today/coach/todos${query}`,
    { signal },
  );
}

export function fetchCoachHandovers(
  learnerUserId: string,
  signal?: AbortSignal,
): Promise<CoachHandoversResponse> {
  return request<CoachHandoversResponse>(
    `/api/student-today/coach/handovers?learner_user_id=${encodeURIComponent(learnerUserId)}`,
    { signal },
  );
}

export function saveCoachHandover(
  payload: CoachHandoverSavePayload,
  signal?: AbortSignal,
): Promise<CoachHandoverSaveResponse> {
  return request<CoachHandoverSaveResponse>(
    "/api/student-today/coach/handovers",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal,
    },
  );
}

export function fetchCoachParentSummaries(
  learnerUserId: string,
  anchorRef: CoachRef,
  signal?: AbortSignal,
): Promise<CoachParentSummariesResponse> {
  return request<CoachParentSummariesResponse>(
    `/api/student-today/coach/parent-summaries?learner_user_id=${encodeURIComponent(
      learnerUserId,
    )}&assignment_id=${encodeURIComponent(anchorRef.id)}&assignment_version=${anchorRef.version}`,
    { signal },
  );
}

export function confirmCoachParentSummary(
  learnerUserId: string,
  anchorRef: CoachRef,
  content: string,
  // 确认时绑定编辑时所见事实指纹；期间有新事实服务端 409 拒绝静默盖章
  expectedSha256?: string | null,
  signal?: AbortSignal,
): Promise<CoachParentSummaryConfirmResponse> {
  const body: Record<string, unknown> = {
    learner_user_id: learnerUserId,
    assignment_ref: anchorRef,
    content,
  };
  if (expectedSha256) {
    body.expected_evidence_sha256 = expectedSha256;
  }
  return request<CoachParentSummaryConfirmResponse>(
    "/api/student-today/coach/parent-summaries",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      signal,
    },
  );
}
