import { act, cleanup, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { AppShellProvider, useAppShell } from '@/context/AppShellContext'
import {
  LANGUAGE_STORAGE_KEY,
  RESPONSE_LANGUAGE_STORAGE_KEY,
  writeStoredLanguage,
  writeStoredResponseLanguage,
} from '@/context/app-shell-storage'
import { updateRecoveryPrincipal } from '@/lib/recovery-principal'
import { apiFetch } from '@/lib/api'

// This fixture exercises language adoption, independently of auth bootstrap.
vi.mock('@/lib/auth', () => ({ fetchAuthStatus: vi.fn(async () => null) }))
vi.mock('@/lib/api', () => ({
  apiFetch: vi.fn(),
  apiUrl: (path: string) => path,
}))

function LanguageProbe() {
  const { language, languageReady } = useAppShell()
  return (
    <output data-testid="language" data-ready={languageReady}>
      {language}
    </output>
  )
}

const principal = (id: string) =>
  updateRecoveryPrincipal({ enabled: true, authenticated: true, user_id: id })

beforeEach(() => {
  updateRecoveryPrincipal(null)
  localStorage.clear()
  vi.mocked(apiFetch).mockReset()
  vi.mocked(apiFetch).mockResolvedValue({
    ok: true,
    json: async () => ({ language: 'zh', response_language: 'zh' }),
  } as Response)
})

afterEach(() => {
  cleanup()
  updateRecoveryPrincipal(null)
})

it('adopts the account server settings on a new browser', async () => {
  vi.mocked(apiFetch).mockResolvedValue({
    ok: true,
    json: async () => ({ language: 'uk', response_language: 'fr' }),
  } as Response)
  principal('alice')
  render(
    <AppShellProvider>
      <LanguageProbe />
    </AppShellProvider>
  )

  await waitFor(() => {
    expect(screen.getByTestId('language')).toHaveTextContent('uk')
    expect(screen.getByTestId('language')).toHaveAttribute('data-ready', 'true')
  })
  expect(localStorage.getItem(LANGUAGE_STORAGE_KEY)).toBe('uk')
  expect(localStorage.getItem(RESPONSE_LANGUAGE_STORAGE_KEY)).toBe('fr')
})

it('supersedes the stale "en" an older release auto-wrote once the account says Chinese (D050/B1)', async () => {
  localStorage.setItem(LANGUAGE_STORAGE_KEY, 'en')
  localStorage.setItem(RESPONSE_LANGUAGE_STORAGE_KEY, 'en')
  principal('alice')
  render(
    <AppShellProvider>
      <LanguageProbe />
    </AppShellProvider>
  )

  await waitFor(() => {
    expect(screen.getByTestId('language')).toHaveTextContent('zh')
    expect(screen.getByTestId('language')).toHaveAttribute('data-ready', 'true')
  })
  expect(localStorage.getItem(LANGUAGE_STORAGE_KEY)).toBe('zh')
  expect(localStorage.getItem(RESPONSE_LANGUAGE_STORAGE_KEY)).toBe('zh')
})

it('falls back to the cached choice only while the server is unreachable', async () => {
  localStorage.setItem(LANGUAGE_STORAGE_KEY, 'en')
  localStorage.setItem(RESPONSE_LANGUAGE_STORAGE_KEY, 'en')
  vi.mocked(apiFetch).mockRejectedValue(new TypeError('offline'))
  principal('alice')
  render(
    <AppShellProvider>
      <LanguageProbe />
    </AppShellProvider>
  )

  await waitFor(() => {
    expect(screen.getByTestId('language')).toHaveTextContent('en')
    expect(screen.getByTestId('language')).toHaveAttribute('data-ready', 'true')
  })
})

it("never lets a previous account's late response overwrite the new session", async () => {
  const resolvers: Array<(value: Response) => void> = []
  vi.mocked(apiFetch).mockImplementation(async (input: RequestInfo | URL) => {
    // The display-settings sync in AppShellContext fetches too; only the
    // language route is driven by this fixture.
    if (String(input) !== '/api/settings/ui') {
      return { ok: true, json: async () => ({}) } as Response
    }
    return new Promise<Response>((resolve) => {
      resolvers.push(resolve)
    })
  })
  principal('alice')
  render(
    <AppShellProvider>
      <LanguageProbe />
    </AppShellProvider>
  )
  // alice's sync is pending in resolvers[0]; a login as bob starts resolvers[1].
  act(() => principal('bob'))
  expect(resolvers.length).toBe(2)

  // alice's server said en; it must be discarded — not applied over bob's.
  await act(async () => {
    resolvers[0]({
      ok: true,
      json: async () => ({ language: 'en' }),
    } as Response)
  })
  expect(screen.getByTestId('language')).toHaveTextContent('zh')
  expect(localStorage.getItem(LANGUAGE_STORAGE_KEY)).toBeNull()

  await act(async () => {
    resolvers[1]({
      ok: true,
      json: async () => ({ language: 'uk' }),
    } as Response)
  })
  await waitFor(() => {
    expect(screen.getByTestId('language')).toHaveTextContent('uk')
  })
  expect(localStorage.getItem(LANGUAGE_STORAGE_KEY)).toBe('uk')
})

it('keeps a newer local choice over a late server response', async () => {
  let resolveServer!: (value: Response) => void
  vi.mocked(apiFetch).mockImplementation(async (input: RequestInfo | URL) => {
    if (String(input) !== '/api/settings/ui') {
      return { ok: true, json: async () => ({}) } as Response
    }
    return new Promise<Response>((resolve) => {
      resolveServer = resolve
    })
  })
  principal('alice')
  render(
    <AppShellProvider>
      <LanguageProbe />
    </AppShellProvider>
  )

  // The settings page applies a fresh choice while the response is in flight.
  act(() => {
    writeStoredLanguage('en')
    writeStoredResponseLanguage('en')
  })
  await waitFor(() => {
    expect(screen.getByTestId('language')).toHaveTextContent('en')
  })

  // The stale server payload (the pre-change zh) must not clobber the user's
  // newer explicit pick.
  await act(async () => {
    resolveServer({
      ok: true,
      json: async () => ({ language: 'zh', response_language: 'zh' }),
    } as Response)
  })
  expect(screen.getByTestId('language')).toHaveTextContent('en')
  expect(localStorage.getItem(LANGUAGE_STORAGE_KEY)).toBe('en')
})

it('reveals the Chinese default immediately for anonymous visitors', async () => {
  render(
    <AppShellProvider>
      <LanguageProbe />
    </AppShellProvider>
  )

  await waitFor(() => {
    expect(screen.getByTestId('language')).toHaveTextContent('zh')
    expect(screen.getByTestId('language')).toHaveAttribute('data-ready', 'true')
  })
  expect(vi.mocked(apiFetch)).not.toHaveBeenCalled()
})
