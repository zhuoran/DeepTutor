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
  getCoachTasks,
  getGuardianMaterials,
  listGuardianRelationships,
  recordCoachAnswer,
  type CoachTasksResponse,
} from "@/lib/guardian-api";
import { initI18n } from "@/i18n/init";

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

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(getGuardianMaterials).mockResolvedValue([]);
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
  expect(screen.getByText(/Used at: 2026-11-26T10:00:00Z/)).toBeTruthy();
  expect(
    screen.getByText(/Independent mastery pending: this task is not yet verified as mastered independently./),
  ).toBeTruthy();
});
