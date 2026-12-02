import { expect, test, type Page } from '@playwright/test'
import { approvalCard, goTo, openAccount, viewAs } from './helpers'

/** Development-only reset from the header: wipe, re-seed, land on the Command centre. */
async function resetDemo(page: Page) {
  await page.getByRole('button', { name: 'Reset demo data' }).click()
  const dialog = page.getByRole('dialog', { name: 'Reset demo data?' })
  await dialog.getByRole('button', { name: 'Wipe and re-seed' }).click()
  await expect(dialog).toHaveCount(0)
  await expect(page.getByRole('heading', { name: /Good day/ })).toBeVisible()
}

// Runs after 01-06 on the shared database: it starts by resetting it, so it doesn't depend on them,
// and it ends with a reset, so 08 starts from a fresh seed.
test('demo helpers: one-click sign-in, tour, hand-off, outbox, new deal, task and reset', async ({ page }) => {
  // One click on the login page signs in as a seeded persona, no password.
  await page.goto('/')
  const personas = page.getByRole('region', { name: 'Demo personas (development only)' })
  await personas.getByRole('button', { name: 'Sign in as Layla Rahman (Relationship manager)' }).click()
  await expect(page.getByRole('heading', { name: 'Good day, Layla' })).toBeVisible()

  // Start from a fresh seed: the tour card shows every step as not done.
  await resetDemo(page)
  const tour = page.getByRole('region', { name: 'Demo tour' })
  await expect(tour).toContainText('0 of 5 steps done')
  await expect(tour.getByRole('list', { name: 'Tour steps' }).getByText('(not done yet)')).toHaveCount(5)

  // "Take me there" opens the step's page (here Gulf Spice's Owners & documents, as the RM).
  await tour.getByRole('button', { name: 'Take me there: Run a KYB check, as Layla Rahman' }).click()
  await expect(page.getByRole('heading', { level: 1, name: 'Gulf Spice' })).toBeVisible()
  await expect(page.getByRole('tab', { name: /Owners & documents/ })).toHaveAttribute('aria-selected', 'true')

  // The scan, then the RM approves Falcon Steel's simulated email as proposed.
  await goTo(page, 'Risk radar')
  await page.getByRole('button', { name: 'Run portfolio scan' }).click()
  await expect(page.getByText('6 alerts across your accounts, 6 new.')).toBeVisible()
  await page.getByRole('link', { name: 'Review the proposals' }).click()
  const email = approvalCard(page, 'Send an email (simulated)', 'Falcon Steel')
  await email.getByRole('button', { name: 'Approve', exact: true }).click()
  await expect(email).toHaveCount(0)
  await expect(page.getByRole('status').filter({ hasText: 'Simulated email saved to the outbox.' })).toBeVisible()

  // Four-eyes blocks the RM on Oasis Clinics' escalation; "Review as …" hands it to the reviewer.
  const escalation = approvalCard(page, 'Escalate an early-warning alert', 'Oasis Clinics')
  await expect(escalation.getByRole('button', { name: 'Approve' })).toHaveCount(0)
  await escalation.getByRole('button', { name: 'Review as Omar Faris (Credit officer)' }).click()
  await expect(page.getByText('Omar Faris', { exact: true }).first()).toBeVisible()
  await escalation.getByRole('button', { name: 'Approve', exact: true }).click()
  await expect(escalation).toHaveCount(0)
  await expect(page.getByRole('status').filter({ hasText: 'Escalate an early-warning alert: Oasis Clinics.' })).toContainText(
    'moved to Investigating',
  )
  // Step 2 of the tour counts once no escalation waits: Omar approves Dunes Freight's and Pearl
  // Bay's (its term loan's covenant breached at the latest quarter-end) too.
  for (const name of ['Dunes Freight', 'Pearl Bay Foods']) {
    const card = approvalCard(page, 'Escalate an early-warning alert', name)
    await card.getByRole('button', { name: 'Approve', exact: true }).click()
    await expect(card).toHaveCount(0)
  }

  // The approved email is on the account, marked SIMULATED.
  await openAccount(page, 'Falcon Steel')
  await page.getByRole('tab', { name: /^Interactions/ }).click()
  const outbox = page.getByRole('region', { name: 'Simulated emails' })
  await expect(outbox.getByText('SIMULATED', { exact: true })).toBeVisible()

  // Back as the RM: a new deal starts as a lead and shows on the board.
  await viewAs(page, 'rm')
  await goTo(page, 'Pipeline')
  const leads = page.getByRole('region', { name: 'Lead' }).getByRole('button').filter({ hasText: 'Falcon Steel' })
  const before = await leads.count()
  await page.getByRole('button', { name: 'New deal' }).click()
  const dialog = page.getByRole('dialog', { name: 'New deal' })
  await dialog.getByLabel('Account').selectOption({ label: 'Falcon Steel' })
  await dialog.getByLabel('Title').fill('Coil import LC line')
  await dialog.getByLabel('Product').selectOption({ index: 1 })
  await dialog.getByLabel(/Requested amount/).fill('250,000')
  await dialog.getByRole('button', { name: 'Create deal' }).click()
  const drawer = page.getByRole('dialog', { name: 'Falcon Steel' })
  // It opens straight away in the drawer, as a lead for the amount entered.
  await expect(drawer).toContainText('StageLead')
  await expect(drawer).toContainText('250,000')
  await drawer.getByRole('button', { name: 'Close' }).click()
  await expect(leads).toHaveCount(before + 1)

  // Add task on the Command centre: assigned to the RM, listed with the open tasks.
  await goTo(page, 'Command centre')
  await page.getByRole('button', { name: 'Add task' }).click()
  const form = page.getByRole('form', { name: 'New task' })
  await form.getByLabel('Account').selectOption({ label: 'Falcon Steel' })
  await form.getByLabel('Task').fill('Call Falcon Steel about the LC line')
  await form.getByRole('button', { name: 'Add task' }).click()
  await expect(form).toHaveCount(0)
  await expect(page.getByRole('checkbox', { name: 'Mark "Call Falcon Steel about the LC line" as done' })).toBeVisible()

  // The tour noticed the scan and the escalation; Reset demo data puts it back to all-not-done.
  await expect(tour).toContainText('2 of 5 steps done')
  await resetDemo(page)
  await expect(tour).toContainText('0 of 5 steps done')
  await expect(tour.getByRole('list', { name: 'Tour steps' }).getByText('(not done yet)')).toHaveCount(5)
  // The added task went with the reset (the re-seed has no such task).
  await expect(page.getByRole('checkbox', { name: 'Mark "Call Falcon Steel about the LC line" as done' })).toHaveCount(0)
})
