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
  correction_reason: string | null;
  self_check: string | null;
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
  engineering_simulation: boolean;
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
  if (!res.ok) throw new Error(extractDetail(data) ?? "Request failed");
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
  // Z19：页面显式传当前学生，避免同 assignment_ref 跨学生碰撞；老调用不传学生仍兼容。
  opts: { studentRefId?: string; signal?: AbortSignal } = {},
): Promise<CoachAnswersReviewResponse> {
  const params = new URLSearchParams({
    assignment_id: assignmentId,
    assignment_version: String(assignmentVersion),
  });
  if (opts.studentRefId) {
    params.set("student_ref_id", opts.studentRefId);
  }
  return request<CoachAnswersReviewResponse>(
    `/api/student-today/coach/answers?${params.toString()}`,
    { signal: opts.signal },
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
