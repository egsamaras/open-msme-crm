import { expect, test } from '@playwright/test'
import { goTo, signIn, viewAs } from './helpers'

test('the portfolio page: concentration flags and the largest accounts, scoped to who is looking', async ({ page }) => {
  await signIn(page, 'credit@demo.local')
  await goTo(page, 'Portfolio')
  await expect(page.getByRole('heading', { name: 'Portfolio', level: 1 })).toBeVisible()
  await expect(page.getByRole('note').filter({ hasText: 'Illustrative FX' })).toContainText(
    'This is the only page that adds amounts across currencies.',
  )

  // Credit sees the whole bank: flags, the ten largest accounts and a breakdown per RM.
  const flags = page.getByRole('region', { name: 'Concentration flags' })
  await expect(flags).toContainText('For attention only; nothing is blocked.')
  await expect(flags.getByRole('listitem').first()).toContainText(/above the \d+(\.\d+)?% concentration threshold/)
  const top = page.getByRole('region', { name: 'Ten largest accounts' })
  await expect(top.getByRole('link')).toHaveCount(10)
  await expect(top.getByRole('link', { name: 'Sadaf Build' })).toBeVisible()
  // Souq Electrical is Yusuf Darwish's account and in the bank-wide top ten (Layla's list leaves it out below).
  await expect(top.getByRole('link', { name: 'Souq Electrical' })).toBeVisible()
  await expect(page.getByRole('region', { name: 'Relationship manager' })).toBeVisible()
  await expect(page.getByRole('region', { name: 'Country' })).toBeVisible()

  // An RM sees only their own book, and no breakdown by RM.
  await viewAs(page, 'rm')
  await goTo(page, 'Portfolio')
  await expect(page.getByText(/^8 accounts, \d+ facilities$/)).toBeVisible()
  await expect(page.getByRole('region', { name: 'Country' })).toBeVisible()
  await expect(page.getByRole('region', { name: 'Relationship manager' })).toHaveCount(0)
  // Layla's top ten holds only her own accounts: Sadaf Build is hers, Souq Electrical is Yusuf's.
  await expect(top.getByRole('link', { name: 'Sadaf Build' })).toBeVisible()
  await expect(top.getByRole('link', { name: 'Souq Electrical' })).toHaveCount(0)
})
