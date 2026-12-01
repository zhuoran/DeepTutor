import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import LoginPage from "@/app/(auth)/login/page";
import RegisterPage from "@/app/(auth)/register/page";
// The real zh bundle: proves the keys the backend actually sends have Chinese
// mappings, without standing up an i18n runtime for a two-line assertion.
import zhApp from "../locales/zh/app.json";

const mocks = vi.hoisted(() => ({
  login: vi.fn(),
  register: vi.fn(),
}));

vi.mock("@/lib/auth", () => ({
  login: (...args: unknown[]) => mocks.login(...args),
  register: (...args: unknown[]) => mocks.register(...args),
  fetchAuthStatus: async () => null,
  checkIsFirstUser: async () => false,
  invalidateAuthStatusCache: vi.fn(),
  broadcastAuthBoundary: vi.fn(),
}));
vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: vi.fn() }),
  useSearchParams: () => ({ get: () => null }),
}));

// Marker t(): returns the real zh value for the known backend details, so the
// assertions prove the detail is ROUTED through t() (raw passthrough would
// show the English key). The mapping itself is the real zh bundle, imported
// above — no parallel test fixture to keep in sync.
const t = (key: string) => (zhApp as Record<string, string>)[key] ?? key;
vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t, i18n: { language: "zh" } }),
}));

async function submitLogin() {
  fireEvent.change(document.querySelector<HTMLInputElement>("#username")!, {
    target: { value: "z12_sim_a" },
  });
  fireEvent.change(document.querySelector<HTMLInputElement>("#password")!, {
    target: { value: "wrong-password" },
  });
  // Async act: the awaited login() continuation (setError) must land inside
  // the act scope or the act-strict setup kills it.
  await act(async () => {
    fireEvent.submit(document.querySelector("form")!);
  });
}

async function submitRegister() {
  const [pass, confirm] = Array.from(
    document.querySelectorAll<HTMLInputElement>("input[type=password]"),
  );
  fireEvent.change(document.querySelector<HTMLInputElement>("#username")!, {
    target: { value: "someone@example.com" },
  });
  fireEvent.change(pass, { target: { value: "long-enough-pass" } });
  fireEvent.change(confirm, { target: { value: "long-enough-pass" } });
  await act(async () => {
    fireEvent.submit(document.querySelector("form")!);
  });
}

beforeEach(() => {
  vi.clearAllMocks();
});

it("renders the wrong-password 401 through i18n, and zh carries the mapping (B3)", async () => {
  expect(zhApp["Incorrect username or password"]).toBe("用户名或密码不正确");
  mocks.login.mockResolvedValue({
    ok: false,
    error: "Incorrect username or password",
  });
  render(<LoginPage />);
  await submitLogin();
  // The zh value, not the English key: only a page that routes the server
  // detail through t() can produce this text.
  await waitFor(() => {
    expect(screen.getByText("用户名或密码不正确")).toBeTruthy();
  });
});

it("renders the closed-registration 403 through i18n, and zh carries the mapping (B3)", async () => {
  expect(
    zhApp["Self-registration is closed. Ask an administrator to create your account."],
  ).toBe("自助注册已关闭。请联系管理员创建账户。");
  mocks.register.mockResolvedValue({
    ok: false,
    error: "Self-registration is closed. Ask an administrator to create your account.",
  });
  render(<RegisterPage />);
  await submitRegister();
  await waitFor(() => {
    expect(
      screen.getByText("自助注册已关闭。请联系管理员创建账户。"),
    ).toBeTruthy();
  });
});
