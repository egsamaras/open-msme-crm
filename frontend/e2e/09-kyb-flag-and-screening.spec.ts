import { expect, test } from '@playwright/test'
import { approvalCard, goTo, openAccount, signIn, viewAs } from './helpers'

// Runs after 08 on the seed 07 reset to. Marina Cafe is seeded FLAGGED; Oasis Clinics' largest
// owner is a possible match on the fictional screening list.

test('a person asks to clear a KYB flag and a compliance officer approves it (four-eyes)', async ({ page }) => {
  await signIn(page, 'rm@demo.local')
  await openAccount(page, 'Marina Cafe')
  await page.getByRole('tab', { name: /Owners & documents/ }).click()
  const banner = page.getByRole('region', { name: 'KYB flag' })
  await expect(banner).toContainText('KYB is flagged.')

  // The RM asks; the agent only drafts the rationale for the reviewer.
  await banner.getByRole('button', { name: 'Ask to clear the flag' }).click()
  const dialog = page.getByRole('dialog', { name: 'Ask to clear the KYB flag' })
  await dialog.getByLabel(/Why, in your words/).fill('The corrected licence was verified at the branch; the CR number now matches.')
  await dialog.getByRole('button', { name: 'Send for approval' }).click()
  await expect(dialog).toContainText('Sent for approval. Someone other than you must approve it.')
  await dialog.getByRole('button', { name: 'Close' }).click()
  await expect(banner).toContainText('A request to clear it is waiting for approval.')

  // The RM who asked can't approve their own request.
  await goTo(page, 'Approvals')
  const card = approvalCard(page, 'Clear a KYB flag', 'Marina Cafe')
  await expect(card).toContainText('asked for by Layla Rahman')
  await expect(card.getByRole('button', { name: 'Approve' })).toHaveCount(0)

  // Compliance approves; the flag is cleared.
  await viewAs(page, 'compliance')
  await goTo(page, 'Approvals')
  await expect(card.getByRole('list', { name: 'Evidence' })).toBeVisible()
  await card.getByRole('button', { name: 'Approve', exact: true }).click()
  await expect(card).toHaveCount(0)

  await openAccount(page, 'Marina Cafe')
  await page.getByRole('tab', { name: /Owners & documents/ }).click()
  await expect(page.getByRole('heading', { name: 'Documents' })).toBeVisible()
  await expect(page.getByRole('region', { name: 'KYB flag' })).toHaveCount(0)
})

test('compliance resolves a screening match as a false positive; another person approves; the RM never sees it', async ({ page }) => {
  await signIn(page, 'compliance@demo.local')
  await openAccount(page, 'Oasis Clinics')
  await page.getByRole('tab', { name: /Owners & documents/ }).click()
  const screening = page.getByRole('region', { name: 'Owner screening' })
  await expect(screening).toContainText('Yousef Darwish')
  await expect(screening).toContainText('Possible match')

  await screening.getByRole('button', { name: 'Ask for a decision on Yousef Darwish' }).click()
  const dialog = page.getByRole('dialog', { name: 'Ask for a screening decision' })
  await dialog.getByRole('radio', { name: 'False positive' }).check()
  await dialog.getByLabel(/Why, in your words/).fill('Date of birth and nationality on file differ from the list entry.')
  await dialog.getByRole('button', { name: 'Send for approval' }).click()
  await expect(dialog).toContainText('Sent for approval.')
  await dialog.getByRole('button', { name: 'Close' }).click()
  await expect(screening).toContainText('Decision waiting for approval')

  // Four-eyes: the compliance officer who asked can't approve it.
  await goTo(page, 'Approvals')
  const card = approvalCard(page, 'Resolve a screening match', 'Oasis Clinics')
  await expect(card).toContainText('False positive')
  await expect(card.getByRole('button', { name: 'Approve' })).toHaveCount(0)

  // No tipping-off: the account's RM never sees screening requests.
  await viewAs(page, 'rm')
  await goTo(page, 'Approvals')
  await expect(page.getByRole('heading', { name: 'Approvals', level: 1 })).toBeVisible()
  // The heading shows before the list loads; wait until the list itself is in (cards or the
  // empty state, with no loading indicator), so the check below can't pass on a loading page.
  await expect(page.getByRole('article').or(page.getByText('Nothing waiting for approval')).first()).toBeVisible()
  await expect(page.getByRole('status').filter({ hasText: 'Loading' })).toHaveCount(0)
  await expect(card).toHaveCount(0)

  // An admin approves; the match is closed as a false positive.
  await viewAs(page, 'admin')
  await goTo(page, 'Approvals')
  await card.getByRole('button', { name: 'Approve', exact: true }).click()
  await expect(card).toHaveCount(0)

  await openAccount(page, 'Oasis Clinics')
  await page.getByRole('tab', { name: /Owners & documents/ }).click()
  await expect(screening).toContainText('False positive')
  await expect(screening.getByRole('button', { name: /Ask for a decision/ })).toHaveCount(0)
})
