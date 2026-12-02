import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import GuardianSettingsPage from "@/features/settings/sections/GuardianSettingsSection";
import {
  arrangeRetest,
  confirmCoachParentSummary,
  fetchCoachHandovers,
  fetchCoachParentSummaries,
  fetchCoachTodos,
  getCoachAnswers,
  getCoachEvidence,
  getCoachTasks,
  getGuardianMaterials,
  getRetestCandidates,
  listCoachPhotos,
  listGuardianRelationships,
  listRetests,
  recordCoachAnswer,
  type CoachTasksResponse,
} from "@/lib/guardian-api";
import { initI18n } from "@/i18n/init";
import { formatDate } from "@/lib/datetime";

vi.mock("@/lib/guardian-api", () => ({
  getGuardianReport: vi.fn(),
  listGuardianRelationships: vi.fn(),
  getGuardianMaterials: vi.fn(),
  getGuardianRestrictions: vi.fn(),
  resetLearnerCredentials: vi.fn(),
  revokeMyGuardianRelationship: vi.fn(),
  getCoachTasks: vi.fn(),
  recordCoachAnswer: vi.fn(),
  getCoachAnswers: vi.fn(),
  getCoachEvidence: vi.fn(),
  getRetestCandidates: vi.fn(),
  arrangeRetest: vi.fn(),
  listRetests: vi.fn(),
  decideRetest: vi.fn(),
  // Z21：照片面板的调用链（未 mock 时 upload 后重载等路径会崩）
  listCoachPhotos: vi.fn(),
  uploadCoachPhoto: vi.fn(),
  recognizeCoachPhoto: vi.fn(),
  coachPhotoFileUrl: vi.fn((id: string) => `/photos/${id}/file`),
  coachRecognitionCropUrl: vi.fn((id: string) => `/recognitions/${id}/crop`),
  // Z23：待办/交接/摘要面板的调用链
  fetchCoachTodos: vi.fn(),
  fetchCoachHandovers: vi.fn(),
  saveCoachHandover: vi.fn(),
  fetchCoachParentSummaries: vi.fn(),
  confirmCoachParentSummary: vi.fn(),
}));

vi.mock("@/features/settings/store/useStagedSettings", () => ({
  useStagedSettings: <T,>(
    _key: string,
    live: T,
    setLive: (value: T) => void,
  ) => [live, setLive],
}));

initI18n("en");
afterEach(cleanup);

// Z19 review：时间按界面语言本地化展示，spec 侧复刻组件 formatAt 的同一 formatDate
// 调用（en → en-US）保证断言与渲染一致；\s 折叠对齐 testing-library 的文本归一化。
const formatAt = (value: string) =>
  formatDate(new Date(value), "en", {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  }).replace(/\s+/g, " ");

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(getGuardianMaterials).mockResolvedValue([]);
  // Z19：证据默认空负载，未显式 mock 的用例中组件内调用链也不会崩
  vi.mocked(getCoachEvidence).mockResolvedValue({
    learner_user_id: "A",
    student_ref: { id: "stu_A", version: 0 },
    objective_ref: { id: "obj_1", version: 1 },
    tasks: [],
    independent_mastery_pending: true,
    next_step: "核对算理与自检，再安排独立复测。",
    engineering_simulation: true,
  });
  // Z20：复测列表默认空负载，未显式 mock 的用例中面板照常渲染
  vi.mocked(listRetests).mockResolvedValue({
    state: "empty",
    learner_user_id: "u_a",
    student_ref: { id: "stu_A", version: 0 },
    retests: [],
    engineering_simulation: true,
  });
  // Z21：照片工作台默认空负载，未显式 mock 的用例中面板照常渲染
  vi.mocked(listCoachPhotos).mockResolvedValue({
    state: "ready",
    learner_user_id: "u_a",
    student_ref: { id: "stu_A", version: 0 },
    photos: [],
    engineering_simulation: true,
  });
  // Z23：待办/交接/摘要默认空负载，未显式 mock 的用例中面板照常渲染
  vi.mocked(fetchCoachTodos).mockResolvedValue({
    state: "ready",
    learner_user_id: "u_a",
    student_ref: { id: "stu_A", version: 0 },
    todos: [],
    engineering_simulation: true,
  });
  vi.mocked(fetchCoachHandovers).mockResolvedValue({
    current: null,
    history: [],
    learner_user_id: "u_a",
    student_ref: { id: "stu_A", version: 0 },
    authorized_coaches: [],
    engineering_simulation: true,
  });
  vi.mocked(fetchCoachParentSummaries).mockResolvedValue({
    learner_user_id: "u_a",
    student_ref: { id: "stu_A", version: 0 },
    anchor_assignment_ref: { id: "asg_1", version: 1 },
    objective_ref: { id: "obj_1", version: 1 },
    current_sha: "0".repeat(64),
    prefill: "【工程模拟演练】",
    summaries: [],
    engineering_simulation: true,
  });
});

it("only shows coach answer form when relationship has assign_materials", async () => {
  vi.mocked(listGuardianRelationships).mockResolvedValue([
    {
      id: "rel-a",
      guardian_user_id: "g1",
      guardian_username: "Coach",
      learner_user_id: "A",
      learner_username: "Learner A",
      permissions: ["view_reports"],
    },
  ]);

  render(<GuardianSettingsPage />);
  fireEvent.click(await screen.findByRole("button", { name: /Learner A/ }));
  await screen.findByText("Revoke access");

  expect(getCoachTasks).not.toHaveBeenCalled();
  expect(
    screen.queryByRole("region", { name: "School original answer (simulation)" }),
  ).toBeNull();
});

it("submits school original answer from the page and displays confirmed review", async () => {
  vi.mocked(listGuardianRelationships).mockResolvedValue([
    {
      id: "rel-a",
      guardian_user_id: "g1",
      guardian_username: "Coach",
      learner_user_id: "A",
      learner_username: "Learner A",
      permissions: ["assign_materials"],
    },
  ]);

  vi.mocked(getCoachTasks).mockResolvedValue({
    state: "ready",
    learner_user_id: "A",
    student_ref: { id: "stu_A", version: 0 },
    tasks: [
      {
        display_index: 1,
        student_ref: { id: "stu_A", version: 0 },
        assignment_ref: { id: "asg_1", version: 1 },
        objective_ref: { id: "obj_1", version: 1 },
        status: "draft",
        has_coach_answer: false,
      },
    ],
    engineering_simulation: true,
  });

  vi.mocked(recordCoachAnswer).mockResolvedValue({
    answer_ref: "coachans_123",
    answer_sha256: "abc",
    confirmed: true,
    duplicate: false,
    engineering_simulation: true,
  });

  vi.mocked(getCoachAnswers).mockResolvedValue({
    assignment_ref: { id: "asg_1", version: 1 },
    answers: [
      {
        answer_ref: "coachans_123",
        answer_sha256: "abc",
        objective_ref: { id: "obj_1", version: 1 },
        assignment_ref: { id: "asg_1", version: 1 },
        stem: "6.8 x 3 = ?",
        answer: "20.4",
        grading_note: "Align decimals",
        created_at: "2026-11-25T10:00:00Z",
      },
    ],
    hints: [],
    independent_mastery_pending: true,
    engineering_simulation: true,
  });

  render(<GuardianSettingsPage />);
  fireEvent.click(await screen.findByRole("button", { name: /Learner A/ }));

  await screen.findByText(/Simulated permission environment/);
  fireEvent.change(screen.getByLabelText("School question stem"), {
    target: { value: "6.8 x 3 = ?" },
  });
  fireEvent.change(screen.getByLabelText("Original answer"), {
    target: { value: "20.4" },
  });
  fireEvent.change(screen.getByLabelText("Grading note (optional)"), {
    target: { value: "Align decimals" },
  });
  fireEvent.click(
    screen.getByRole("button", { name: "Confirm and issue draft" }),
  );

  await waitFor(() => {
    expect(recordCoachAnswer).toHaveBeenCalledWith(
      {
        student_ref: { id: "stu_A", version: 0 },
        assignment_ref: { id: "asg_1", version: 1 },
        objective_ref: { id: "obj_1", version: 1 },
        stem: "6.8 x 3 = ?",
        answer: "20.4",
        grading_note: "Align decimals",
        // Z21：手录确认时 recognition_id 为 null；照片草稿确认时回链识别行。
        recognition_id: null,
      },
      expect.any(AbortSignal),
    );
  });

  await screen.findByText("Original answer confirmed and draft task issued.");
  await screen.findByText("6.8 x 3 = ?");
  expect(screen.getByText("20.4")).toBeTruthy();
  expect(screen.getByText("Align decimals")).toBeTruthy();
});

it("clears previous learner form, results, and ignores stale responses when switching learners", async () => {
  vi.mocked(listGuardianRelationships).mockResolvedValue([
    {
      id: "rel-a",
      guardian_user_id: "g1",
      guardian_username: "Coach",
      learner_user_id: "A",
      learner_username: "Learner A",
      permissions: ["assign_materials"],
    },
    {
      id: "rel-b",
      guardian_user_id: "g1",
      guardian_username: "Coach",
      learner_user_id: "B",
      learner_username: "Learner B",
      permissions: ["assign_materials"],
    },
  ]);

  vi.mocked(getCoachTasks).mockImplementation((id) => {
    if (id === "A") {
      return Promise.resolve({
        state: "ready",
        learner_user_id: "A",
        student_ref: { id: "stu_A", version: 0 },
        tasks: [
          {
            display_index: 1,
            student_ref: { id: "stu_A", version: 0 },
            assignment_ref: { id: "asg_a", version: 1 },
            objective_ref: { id: "obj_a", version: 1 },
            status: "issued",
            has_coach_answer: true,
          },
        ],
        engineering_simulation: true,
      });
    }
    return Promise.resolve({
      state: "unbound",
      learner_user_id: "B",
      student_ref: null,
      tasks: [],
      engineering_simulation: true,
    });
  });

  vi.mocked(getCoachAnswers).mockResolvedValueOnce({
    assignment_ref: { id: "asg_a", version: 1 },
    answers: [
      {
        answer_ref: "coachans_a",
        answer_sha256: "sha_a",
        objective_ref: { id: "obj_a", version: 1 },
        assignment_ref: { id: "asg_a", version: 1 },
        stem: "Question for A",
        answer: "Answer A",
        grading_note: "",
        created_at: "2026-11-25T10:00:00Z",
      },
    ],
    hints: [],
    independent_mastery_pending: true,
    engineering_simulation: true,
  });

  render(<GuardianSettingsPage />);
  fireEvent.click(await screen.findByRole("button", { name: /Learner A/ }));
  await screen.findByText("Question for A");

  // Switch to B and verify A's answer disappears immediately
  fireEvent.click(screen.getByRole("button", { name: /Learner B/ }));
  await screen.findByText("This learner is not linked to a simulated student.");
  expect(screen.queryByText("Question for A")).toBeNull();
  expect(screen.queryByText("Answer A")).toBeNull();

  // Also test stale async response from A arriving after switching to B
  cleanup();
  let resolveSlowA!: (value: CoachTasksResponse) => void;
  vi.mocked(getCoachTasks).mockImplementation((id) => {
    if (id === "A") {
      return new Promise((resolve) => {
        resolveSlowA = resolve;
      });
    }
    return Promise.resolve({
      state: "unbound",
      learner_user_id: "B",
      student_ref: null,
      tasks: [],
      engineering_simulation: true,
    });
  });

  render(<GuardianSettingsPage />);
  fireEvent.click(await screen.findByRole("button", { name: /Learner A/ }));
  fireEvent.click(screen.getByRole("button", { name: /Learner B/ }));
  await screen.findByText("This learner is not linked to a simulated student.");

  await act(async () => {
    resolveSlowA({
      state: "ready",
      learner_user_id: "A",
      student_ref: { id: "stu_A", version: 0 },
      tasks: [
        {
          display_index: 1,
          student_ref: { id: "stu_A", version: 0 },
          assignment_ref: { id: "asg_a", version: 1 },
          objective_ref: { id: "obj_a", version: 1 },
          status: "draft",
          has_coach_answer: false,
        },
      ],
      engineering_simulation: true,
    });
  });

  expect(screen.queryByLabelText("School question stem")).toBeNull();
  expect(
    screen.getByText("This learner is not linked to a simulated student."),
  ).toBeTruthy();
});

it("shows the learner's saved hint text, level, time, and the pending note", async () => {
  vi.mocked(listGuardianRelationships).mockResolvedValue([
    {
      id: "rel-a",
      guardian_user_id: "g1",
      guardian_username: "Coach",
      learner_user_id: "A",
      learner_username: "Learner A",
      permissions: ["assign_materials"],
    },
  ]);

  vi.mocked(getCoachTasks).mockResolvedValue({
    state: "ready",
    learner_user_id: "A",
    student_ref: { id: "stu_A", version: 0 },
    tasks: [
      {
        display_index: 1,
        student_ref: { id: "stu_A", version: 0 },
        assignment_ref: { id: "asg_1", version: 1 },
        objective_ref: { id: "obj_1", version: 1 },
        status: "issued",
        has_coach_answer: true,
      },
    ],
    engineering_simulation: true,
  });

  vi.mocked(getCoachAnswers).mockResolvedValue({
    assignment_ref: { id: "asg_1", version: 1 },
    answers: [],
    hints: [
      {
        intervention_id: "hint_today_1",
        item_ref: { id: "pep_g5u_p8_ex2", version: 1 },
        content_manifest_sha256: "a".repeat(64),
        hint_version: 1,
        level: 1,
        text: "Estimate first, then multiply as integers.",
        trigger: "student_requested_hint_v1",
        at: "2026-11-26T10:00:00Z",
      },
    ],
    independent_mastery_pending: true,
    engineering_simulation: true,
  });

  render(<GuardianSettingsPage />);
  fireEvent.click(await screen.findByRole("button", { name: /Learner A/ }));

  await screen.findByText("Hints used by the learner");
  expect(screen.getByText(/Estimate first, then multiply as integers/)).toBeTruthy();
  expect(screen.getByText(/Hint \(level 1\)/)).toBeTruthy();
  expect(screen.getByText(`Used at: ${formatAt("2026-11-26T10:00:00Z")}`)).toBeTruthy();
  expect(
    screen.getByText(/Independent mastery pending: this task is not yet verified as mastered independently./),
  ).toBeTruthy();
});

it("renders cross-session evidence across tasks with per-task attribution and next step", async () => {
  vi.mocked(listGuardianRelationships).mockResolvedValue([
    {
      id: "rel-a",
      guardian_user_id: "g1",
      guardian_username: "Coach",
      learner_user_id: "A",
      learner_username: "Learner A",
      permissions: ["assign_materials"],
    },
  ]);

  vi.mocked(getCoachTasks).mockResolvedValue({
    state: "ready",
    learner_user_id: "A",
    student_ref: { id: "stu_A", version: 0 },
    tasks: [
      {
        display_index: 1,
        student_ref: { id: "stu_A", version: 0 },
        assignment_ref: { id: "asg_1", version: 1 },
        objective_ref: { id: "obj_1", version: 1 },
        status: "issued",
        has_coach_answer: true,
      },
    ],
    engineering_simulation: true,
  });

  vi.mocked(getCoachAnswers).mockResolvedValue({
    assignment_ref: { id: "asg_1", version: 1 },
    answers: [],
    hints: [],
    independent_mastery_pending: true,
    engineering_simulation: true,
  });

  vi.mocked(getCoachEvidence).mockResolvedValue({
    learner_user_id: "A",
    student_ref: { id: "stu_A", version: 0 },
    objective_ref: { id: "obj_1", version: 1 },
    tasks: [
      {
        assignment_ref: { id: "asg_1", version: 1 },
        status: "issued",
        created_at: "2026-11-21T10:00:00Z",
        school_answers: [],
        attempts: [
          {
            attempt_id: "att_1",
            answer: "1.23",
            result: "incorrect",
            item_ref: { id: "pep_g5u_p8_ex2", version: 1 },
            at: "2026-11-26T09:00:00Z",
            correction_reason: null,
            self_check: null,
          },
          {
            attempt_id: "att_2",
            answer: "43.2",
            result: "correct",
            item_ref: { id: "pep_g5u_p8_ex2", version: 1 },
            at: "2026-11-26T09:05:00Z",
            correction_reason: "misplaced decimal point",
            self_check: "verified magnitude by estimating",
          },
        ],
        hints: [
          {
            intervention_id: "hint_today_1",
            item_ref: { id: "pep_g5u_p8_ex2", version: 1 },
            content_manifest_sha256: "a".repeat(64),
            hint_version: 1,
            level: 1,
            text: "Estimate first, then multiply as integers.",
            trigger: "student_requested_hint_v1",
            at: "2026-11-26T09:02:00Z",
          },
        ],
      },
      {
        assignment_ref: { id: "asg_2", version: 1 },
        status: "in_progress",
        created_at: "2026-11-22T10:00:00Z",
        school_answers: [
          {
            answer_ref: "coachans_1",
            answer_sha256: "a".repeat(64),
            objective_ref: { id: "obj_1", version: 1 },
            assignment_ref: { id: "asg_2", version: 1 },
            stem: "0.72 x 60 = ?",
            answer: "43.2",
            grading_note: "",
            created_at: "2026-11-22T09:00:00Z",
          },
        ],
        attempts: [],
        hints: [],
      },
    ],
    independent_mastery_pending: true,
    next_step: "核对算理与自检，再安排独立复测。",
    engineering_simulation: true,
  });

  const view = render(<GuardianSettingsPage />);
  fireEvent.click(await screen.findByRole("button", { name: /Learner A/ }));

  await screen.findByText("Cross-session learning evidence (same objective)");
  await waitFor(() => {
    expect(getCoachEvidence).toHaveBeenCalledWith(
      "A",
      "asg_1",
      1,
      expect.any(AbortSignal),
    );
  });
  // R3：回看调用保持旧单任务行为（不传 student_ref_id；台账 apply 已强制 task_owner_conflict）
  await waitFor(() => {
    expect(getCoachAnswers).toHaveBeenCalledWith("asg_1", 1, expect.any(AbortSignal));
  });

  // R4：下一步指引为界面本地化文案，不透传 API 固定中文
  expect(
    screen.getByText(
      "Next step: verify the calculation reasoning and the learner's self-check, then arrange an independent retest.",
    ),
  ).toBeTruthy();
  // 任务归属与发生时间本地化展示，按时间稳定排列
  expect(screen.getByText(`Task asg_1 · created ${formatAt("2026-11-21T10:00:00Z")}`)).toBeTruthy();
  expect(screen.getByText(`Task asg_2 · created ${formatAt("2026-11-22T10:00:00Z")}`)).toBeTruthy();
  // 首次作答与订正按来源标识，订正原因与自检随行展示
  expect(screen.getByText(/First in-app attempt/)).toBeTruthy();
  expect(screen.getByText(/Correction attempt/)).toBeTruthy();
  expect(screen.getByText(/^1\.23$/)).toBeTruthy();
  expect(screen.getByText(/Result: incorrect/)).toBeTruthy();
  expect(screen.getByText(/Result: correct/)).toBeTruthy();
  expect(screen.getByText(/Correction reason: misplaced decimal point/)).toBeTruthy();
  expect(screen.getByText(/Self-check: verified magnitude by estimating/)).toBeTruthy();
  expect(screen.getByText(/Estimate first, then multiply as integers/)).toBeTruthy();
  // R4：校内原答完整展示题面＋作答（作答值同时出现在订正行），归属时间已本地化
  expect(screen.getByText("0.72 x 60 = ?")).toBeTruthy();
  expect(screen.getAllByText("43.2")).toHaveLength(2);
  expect(
    screen.getByText(`· Used at: ${formatAt("2026-11-22T09:00:00Z")}`),
  ).toBeTruthy();
  // 界面不再出现原始 ISO 时间串（全部经本地化渲染）
  expect(view.container.textContent).not.toMatch(/\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}/);
});

it("handles close->rearrange with evidence 503 fallback, object criteria, delayed labels, and assisted uncheck", async () => {
  vi.mocked(listGuardianRelationships).mockResolvedValue([
    {
      id: "rel-a",
      guardian_user_id: "g1",
      guardian_username: "Coach",
      learner_user_id: "A",
      learner_username: "Learner A",
      permissions: ["assign_materials"],
    },
  ]);
  vi.mocked(getCoachTasks).mockResolvedValue({
    state: "ready",
    learner_user_id: "A",
    student_ref: { id: "stu_A", version: 0 },
    tasks: [
      {
        display_index: 1,
        student_ref: { id: "stu_A", version: 0 },
        assignment_ref: { id: "asg_1", version: 1 },
        objective_ref: { id: "obj_1", version: 1 },
        status: "in_progress",
        has_coach_answer: true,
      },
    ],
    engineering_simulation: true,
  });

  // 初始态：旧 close（两个接口均 pending=false，待验横幅应消失），且含对象元素的 criteria 不崩
  vi.mocked(getCoachAnswers)
    .mockResolvedValueOnce({
      assignment_ref: { id: "asg_1", version: 1 },
      answers: [],
      hints: [],
      independent_mastery_pending: false,
      engineering_simulation: true,
    })
    .mockResolvedValueOnce({
      assignment_ref: { id: "asg_1", version: 1 },
      answers: [],
      hints: [],
      independent_mastery_pending: true,
      engineering_simulation: true,
    });

  vi.mocked(getCoachEvidence)
    .mockResolvedValueOnce({
      learner_user_id: "A",
      student_ref: { id: "stu_A", version: 0 },
      objective_ref: { id: "obj_1", version: 1 },
      tasks: [
        {
          assignment_ref: { id: "asg_retest_1", version: 1 },
          status: "in_progress",
          created_at: "2026-11-26T10:00:00Z",
          school_answers: [],
          attempts: [
            {
              attempt_id: "att_delayed_1",
              answer: "60",
              result: "correct",
              item_ref: { id: "rc_1", version: 1 },
              at: "2026-11-27T10:00:00Z",
              phase: "delayed",
              correction_reason: null,
              self_check: "估算1.5x40=60",
              reasoning: "15x40=600再除以10",
            },
          ],
          hints: [],
        },
      ],
      independent_mastery_pending: false,
      next_step: "closed",
      retest_state: {
        independent_mastery_pending: false,
        active_retest: null,
        closed_retest: { retest_id: "rt_1", decided_at: "2026-11-27T11:00:00Z", next_check_at: null },
        latest_retest: {
          retest_id: "rt_1",
          decision: "close",
          decided: true,
          due_at: "2026-11-27T09:00:00Z",
          decided_at: "2026-11-27T11:00:00Z",
          next_check_at: null,
        },
      },
      engineering_simulation: true,
    })
    .mockRejectedValueOnce(new Error("evidence 503"));

  vi.mocked(listRetests)
    .mockResolvedValueOnce({
      state: "ready",
      learner_user_id: "A",
      student_ref: { id: "stu_A", version: 0 },
      retests: [
        {
          retest_id: "rt_1",
          student_id: "stu_A",
          anchor_ref: { id: "asg_1", version: 1 },
          objective_ref: { id: "obj_1", version: 1 },
          assignment_ref: { id: "asg_retest_1", version: 1 },
          item_ref: { id: "rc_1", version: 1 },
          family_id: "fam_1",
          stem: "1.5×40=____",
          scoring: {
            status: "ai_draft_pending_human",
            basis: "Draft basis",
            criteria: ["Plain text criterion", { rule: "decimal_shift", points: 2 }],
          },
          package_manifest_sha256: "a".repeat(64),
          engineering_fixture: true,
          due_at: "2026-11-27T09:00:00Z",
          note: "",
          created_by: "g1",
          created_at: "2026-11-26T10:00:00Z",
          decision: "close",
          assisted: false,
          assistance_note: null,
          reasoning_confirmed: true,
          reasoning_note: "ok",
          next_check_at: null,
          decided_by: "g1",
          decided_at: "2026-11-27T11:00:00Z",
          decided: true,
          status: "in_progress",
          attempts: [],
          hints: [],
          delayed_attempt_count: 1,
        },
      ],
      engineering_simulation: true,
    })
    .mockResolvedValueOnce({
      state: "ready",
      learner_user_id: "A",
      student_ref: { id: "stu_A", version: 0 },
      retests: [
        {
          retest_id: "rt_2",
          student_id: "stu_A",
          anchor_ref: { id: "asg_1", version: 1 },
          objective_ref: { id: "obj_1", version: 1 },
          assignment_ref: { id: "asg_retest_2", version: 1 },
          item_ref: { id: "rc_2", version: 1 },
          family_id: "fam_2",
          stem: "2.5×40=____",
          scoring: null,
          package_manifest_sha256: "a".repeat(64),
          engineering_fixture: true,
          due_at: "2026-11-28T09:00:00Z",
          note: "",
          created_by: "g1",
          created_at: "2026-11-27T12:00:00Z",
          decision: null,
          assisted: null,
          assistance_note: null,
          reasoning_confirmed: null,
          reasoning_note: null,
          next_check_at: null,
          decided_by: null,
          decided_at: null,
          decided: false,
          status: "issued",
          attempts: [],
          hints: [],
          delayed_attempt_count: 0,
        },
      ],
      engineering_simulation: true,
    });

  vi.mocked(getRetestCandidates).mockResolvedValue({
    state: "ready",
    learner_user_id: "A",
    student_ref: { id: "stu_A", version: 0 },
    anchor: {
      assignment_ref: { id: "asg_1", version: 1 },
      objective_ref: { id: "obj_1", version: 1 },
      status: "in_progress",
      stem: "0.72×60=____",
      school_answer_present: true,
      hint_count: 1,
      corrected_after_help: true,
    },
    blockers: [],
    candidates: [{ item_ref: { id: "rc_2", version: 1 }, family_id: "fam_2", stem: "2.5×40=____" }],
    pending_count: 0,
    engineering_simulation: true,
  });
  vi.mocked(arrangeRetest).mockResolvedValue({
    retest: {
      retest_id: "rt_2",
      student_id: "stu_A",
      anchor_ref: { id: "asg_1", version: 1 },
      objective_ref: { id: "obj_1", version: 1 },
      assignment_ref: { id: "asg_retest_2", version: 1 },
      item_ref: { id: "rc_2", version: 1 },
      family_id: "fam_2",
      stem: "2.5×40=____",
      scoring: null,
      package_manifest_sha256: "a".repeat(64),
      engineering_fixture: true,
      due_at: "2026-11-28T09:00:00Z",
      note: "",
      created_by: "g1",
      created_at: "2026-11-27T12:00:00Z",
      decision: null,
      assisted: null,
      assistance_note: null,
      reasoning_confirmed: null,
      reasoning_note: null,
      next_check_at: null,
      decided_by: null,
      decided_at: null,
      decided: false,
      status: "issued",
      attempts: [],
      hints: [],
      delayed_attempt_count: 0,
    },
    assignment_ref: { id: "asg_retest_2", version: 1 },
    engineering_simulation: true,
  });

  render(<GuardianSettingsPage />);
  fireEvent.click(await screen.findByRole("button", { name: /Learner A/ }));

  // 1. 正常 close：横幅消失，评分要点（含对象元素）安全渲染，delayed 作答标为 Independent retest answer 且显示算理/自检
  await screen.findByText("Plain text criterion");
  expect(screen.getByText('{"rule":"decimal_shift","points":2}')).toBeTruthy();
  expect(screen.getByText("AI draft pending human verification")).toBeTruthy();
  expect(screen.getByText(/Independent retest answer/)).toBeTruthy();
  expect(screen.getByText("15x40=600再除以10")).toBeTruthy();
  expect(screen.getByText(/估算1\.5x40=60/)).toBeTruthy();
  expect(
    screen.queryByText(
      "Independent mastery pending: this task is not yet verified as mastered independently.",
    ),
  ).toBeNull();

  // 2. 扫描后显示锚定题面并安排新复测；安排后 answers 返回 pending=true、evidence 503：
  //    旧 close 不得压掉待验横幅，且旧结项下一步不得残留
  fireEvent.click(screen.getByRole("button", { name: "Scan retest candidates" }));
  await screen.findByText("0.72×60=____");
  fireEvent.change(screen.getByLabelText("Due at (required, later than now)"), {
    target: { value: "2026-11-28T17:00" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Arrange retest" }));

  await screen.findByText(
    "Independent mastery pending: this task is not yet verified as mastered independently.",
  );
  await screen.findByText("Cross-session evidence is unavailable right now.");
  expect(
    screen.queryByText(
      "Next step: objective closed via delayed independent retest; follow up at the next check if scheduled.",
    ),
  ).toBeNull();

  // 3. 新在途复测的判定表单：选 remediate 勾选受助再切回 close，受助不自动清空、复选框未锁死且可手动取消，受助态阻 close
  const select = await screen.findByLabelText("Decision");
  const assistedBox = screen.getByLabelText(
    "Learner received assistance during the retest",
  ) as HTMLInputElement;
  fireEvent.change(select, { target: { value: "remediate" } });
  fireEvent.click(assistedBox);
  expect(assistedBox.checked).toBe(true);
  fireEvent.change(select, { target: { value: "close" } });
  expect(assistedBox.checked).toBe(true);
  expect(assistedBox.disabled).toBe(false);
  expect(
    (screen.getByRole("button", { name: "Record decision" }) as HTMLButtonElement).disabled,
  ).toBe(true);
  fireEvent.click(assistedBox);
  expect(assistedBox.checked).toBe(false);
});
