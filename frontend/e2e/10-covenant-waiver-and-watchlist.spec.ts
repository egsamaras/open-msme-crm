import { expect, test } from '@playwright/test'
import { approvalCard, goTo, openAccount, signIn, viewAs } from './helpers'

// Pearl Bay Foods' term-loan DSCR covenant is seeded to breach its latest quarterly test.
test('the RM asks for a covenant waiver and a credit officer approves it (four-eyes)', async ({ page }) => {
  await signIn(page, 'rm@demo.local')
  await openAccount(page, 'Pearl Bay Foods')
  await page.getByRole('tab', { name: 'Facilities' }).click()

  const ask = page.getByRole('button', { name: /^Request a waiver for the .+ test of DSCR/ }).first()
  await ask.click()
  const dialog = page.getByRole('dialog', { name: 'Request a covenant waiver' })
  await expect(dialog.getByLabel('Waived until')).toHaveValue(/^\d{4}-\d{2}-\d{2}$/)
  await dialog.getByLabel(/Why, in your words/).fill('One-off loss on a recalled product line; the client sent a recovery plan.')
  await dialog.getByRole('button', { name: 'Send for approval' }).click()
  await expect(dialog).toContainText('Sent for approval.')
  await dialog.getByRole('button', { name: 'Close' }).click()
  await expect(page.getByText('Waiver request waiting for approval')).toBeVisible()

  // The RM can't approve it; the credit officer can, and may only bring the end date forward.
  await goTo(page, 'Approvals')
  const card = approvalCard(page, 'Waive a covenant test', 'Pearl Bay Foods')
  await expect(card).toContainText('asked for by Layla Rahman')
  await expect(card.getByRole('button', { name: 'Approve' })).toHaveCount(0)

  await viewAs(page, 'credit')
  await goTo(page, 'Approvals')
  await expect(card.getByLabel(/^Waived until/)).toBeVisible()
  await card.getByRole('button', { name: 'Approve', exact: true }).click()
  await expect(card).toHaveCount(0)

  // The breached test now shows as waived, with who approved the waiver.
  await openAccount(page, 'Pearl Bay Foods')
  await page.getByRole('tab', { name: 'Facilities' }).click()
  const covenant = page.getByRole('region', { name: /^Covenant DSCR/ }).filter({ hasText: 'Waived until' })
  await expect(covenant).toContainText('approved by Omar Faris')
  await expect(covenant.getByRole('table')).toContainText('Waived')
  await expect(page.getByRole('button', { name: /^Request a waiver for the .+ test of DSCR/ })).toHaveCount(0)
})

// Nakheel Dates is seeded on the watchlist with nothing serious open, so it may come off.
test('the RM asks to take an account off the watchlist and a credit officer approves it', async ({ page }) => {
  await signIn(page, 'rm@demo.local')
  await openAccount(page, 'Nakheel Dates')
  const watch = page.getByRole('region', { name: 'Credit watch' })
  await watch.getByRole('button', { name: 'Ask to take off the watchlist' }).click()
  const dialog = page.getByRole('dialog', { name: 'Ask to take off the watchlist' })
  await dialog.getByLabel(/Why, in your words/).fill('Season trading recovered and the action plan is complete.')
  await dialog.getByRole('button', { name: 'Send for approval' }).click()
  await expect(dialog).toContainText('Sent for approval.')
  await dialog.getByRole('button', { name: 'Close' }).click()
  await expect(watch).toContainText('A watchlist request is waiting for approval.')

  await viewAs(page, 'credit')
  await goTo(page, 'Approvals')
  const card = approvalCard(page, 'Take off the watchlist', 'Nakheel Dates')
  await expect(card).toContainText('asked for by Layla Rahman')
  await card.getByRole('button', { name: 'Approve', exact: true }).click()
  await expect(card).toHaveCount(0)

  await openAccount(page, 'Nakheel Dates')
  await expect(watch).toContainText('Credit watch: Standard.')
})
