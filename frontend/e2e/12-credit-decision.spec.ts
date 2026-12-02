import { expect, test } from '@playwright/test'
import { goTo, signIn } from './helpers'

// Sadaf Build's deal is seeded in Approval with no decision and a complete document checklist.
test('a credit officer records a decision with a condition, marks it met and books the facility', async ({ page }) => {
  await signIn(page, 'credit@demo.local')
  await goTo(page, 'Pipeline')
  await page.getByText('Sadaf Build', { exact: true }).click()
  const deal = page.getByRole('dialog', { name: 'Sadaf Build' })
  const panel = deal.getByRole('region', { name: 'Credit decision' })

  // The decision is a person's form, never an agent's proposal.
  const form = panel.getByRole('form', { name: 'Record the credit decision' })
  await form.getByLabel('Outcome').selectOption({ label: 'Approved with conditions' })
  await form.getByLabel('Tenor (months)').fill('24')
  await form.getByLabel('Rate (%)').fill('6.25')
  await form.getByLabel('Conditions precedent (one per line)').fill('Signed facility agreement on file')
  await form.getByRole('button', { name: 'Add covenant' }).click()
  await expect(form.getByLabel('Covenant 1 metric')).toHaveValue('DSCR')
  await form.getByLabel('Decision note').fill('Approved on the memo; standard DSCR covenant.')
  await form.getByRole('button', { name: 'Record decision' }).click()

  await expect(panel).toContainText('Approved with conditions')
  await expect(panel).toContainText('Decided by Omar Faris')
  const booking = panel.getByRole('group', { name: 'Booking' })
  await expect(booking).toContainText('1 condition precedent still open')
  await expect(booking.getByRole('button', { name: 'Book facility' })).toBeDisabled()

  // Every condition precedent must be met before booking.
  const conditions = panel.getByRole('list', { name: 'Conditions precedent' })
  await conditions.getByLabel('How it was met: Signed facility agreement on file').fill('Agreement signed and scanned to the file.')
  await conditions.getByRole('button', { name: 'Mark met' }).click()
  await expect(conditions).toContainText('Met')
  await expect(booking).toContainText('Ready to book.')

  await booking.getByLabel(/First drawdown/).fill('0')
  await booking.getByRole('button', { name: 'Book facility' }).click()
  await expect(panel).toContainText('Facility booked.')

  // The booked facility is on the account, with its covenant schedule (no test recorded yet).
  await panel.getByRole('link', { name: "Open the account's facilities" }).click()
  await expect(page.getByRole('heading', { level: 1, name: 'Sadaf Build' })).toBeVisible()
  await expect(page.getByRole('tab', { name: 'Facilities' })).toHaveAttribute('aria-selected', 'true')
  const covenant = page.getByRole('region', { name: 'Covenant DSCR >= 1.25' }).filter({ hasText: 'No test recorded yet.' })
  await expect(covenant).toHaveCount(1)
  await expect(covenant).toContainText('Tested quarterly')
})
