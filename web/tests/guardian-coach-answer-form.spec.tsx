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
  getCoachAnswers,
  getCoachEvidence,
  getCoachTasks,
  getGuardianMaterials,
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
