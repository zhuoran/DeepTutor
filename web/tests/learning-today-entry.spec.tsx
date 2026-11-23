import zh from "@/locales/zh/app.json"
import { render, screen } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import { LayoutLearningHome } from '@/features/ui-layout/slots'
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (s: string) => (zh as Record<string, string>)[s] ?? s }) }))
vi.mock('@/features/ui-layout/modern', () => ({ modernSlots: { LearningHome: () => <div>modern learning</div> } }))
vi.mock('@/features/ui-layout/classic', () => ({ classicSlots: { LearningHome: () => <div>classic learning</div> } }))
it('default modern learning home offers the shared task entry', () => {
  render(<LayoutLearningHome />)
  expect(screen.getByText('modern learning')).toBeInTheDocument()
  expect(screen.getByRole('link', { name: '学习任务' }).getAttribute('href')).toMatch(/^\/learning\/today/)
})
