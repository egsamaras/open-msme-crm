import { expect, test } from '@playwright/test'
import { approvalCard, goTo, signIn } from './helpers'

test('scan the portfolio, approve outreach and an escalation, resolve an alert', async ({ page }) => {
  await signIn(page, 'rm@demo.local')
  await goTo(page, 'Risk radar')
  await expect(page.getByText('No open alerts')).toBeVisible()

  // The scan: fixed rules, then one review per flagged company, each waiting for approval, and a
  // watchlist proposal for Pearl Bay (its covenant breached the latest test).
  await page.getByRole('button', { name: 'Run portfolio scan' }).click()
  await expect(page.getByText('6 alerts across your accounts, 6 new.')).toBeVisible()
  const waiting = page.getByRole('listitem').filter({ hasText: 'Waiting for approval' })
  await expect(waiting.filter({ hasText: 'Review' })).toHaveCount(4)
  await expect(waiting.filter({ hasText: 'Watchlist proposal' })).toHaveCount(1)
  await expect(page.getByText('1 watchlist proposal for a credit officer to approve.')).toBeVisible()

  // The alert table fills in, most severe first, with the values that fired.
  const rows = page.getByRole('row')
  await expect(rows.filter({ hasText: 'Dunes Freight' })).toContainText('Cash-flow drop')
  const falcon = rows.filter({ hasText: 'Falcon Steel' })
  await expect(falcon.filter({ hasText: 'Utilisation spike' })).toContainText('above 90% for 35 days')
  // Falcon's property was valued 20 months ago: a second alert, in the same review.
  await expect(falcon.filter({ hasText: 'Valuation out of date' })).toContainText('Real estate last valued')
  await expect(rows.nth(1)).toContainText('High')

  // RM edits and approves the simulated email to Falcon Steel.
  await page.getByRole('link', { name: 'Review the proposals' }).click()
  const email = approvalCard(page, 'Send an email (simulated)', 'Falcon Steel')
  // Which model and prompt drafted it; the mock trips no guard, so there's nothing to acknowledge.
  await expect(email).toContainText(/Drafted by mock · ews_review\.draft v\d+ · [0-9a-f]{7}/)
  await expect(email.getByRole('checkbox', { name: 'I have reviewed these warnings' })).toHaveCount(0)
  await email.getByLabel('Subject').fill('Quick catch-up this week?')
  await email.getByRole('button', { name: 'Approve with my edits' }).click()
  await expect(email).toHaveCount(0)
  await expect(page.getByRole('status').filter({ hasText: 'Simulated email saved to the outbox.' })).toBeVisible()

  // The RM can't approve an escalation: four-eyes needs a credit officer.
  const escalation = approvalCard(page, 'Escalate an early-warning alert', 'Dunes Freight')
  await expect(escalation).toContainText('Needs a credit officer to review.')
  await expect(escalation.getByRole('button', { name: 'Approve' })).toHaveCount(0)

  // In development the card offers the hand-off: become the suggested reviewer, stay on the card.
  await escalation.getByRole('button', { name: 'Review as Omar Faris (Credit officer)' }).click()
  await expect(page.getByText('Omar Faris', { exact: true }).first()).toBeVisible()
  await expect(escalation).toBeInViewport()
  await escalation.getByRole('button', { name: 'Approve' }).click()
  await expect(escalation).toHaveCount(0)
  await expect(page.getByRole('status').filter({ hasText: 'moved to Investigating; call task created for Layla Rahman.' })).toBeVisible()
  await page.getByRole('tab', { name: 'Decided' }).click()
  await expect(approvalCard(page, 'Escalate an early-warning alert', 'Dunes Freight')).toContainText('Approved by Omar Faris')
  const sent = approvalCard(page, 'Send an email (simulated)', 'Falcon Steel')
  await expect(sent).toContainText('Edited and approved by Layla Rahman')
  // The decided card shows the reviewer's change, field by field (the server's diff).
  const changes = sent.getByRole('region', { name: 'What the reviewer changed' })
  const subject = changes.getByRole('listitem', { name: 'Changed subject' })
  await expect(subject.getByRole('group', { name: 'Approved' })).toHaveText('Quick catch-up this week?')

  // The approved email's simulated copy, opened on the account's Interactions tab.
  await sent.getByRole('link', { name: 'View simulated email' }).click()
  await expect(page.getByRole('tab', { name: /^Interactions/ })).toHaveAttribute('aria-selected', 'true')
  const outbox = page.getByRole('region', { name: 'Simulated emails' })
  await expect(outbox.getByRole('button', { name: 'Quick catch-up this week?' })).toHaveAttribute('aria-expanded', 'true')
  await expect(outbox.getByText('SIMULATED', { exact: true })).toBeVisible()

  // Back on the radar: Dunes is under investigation; resolve Oasis with a note. A high alert is
  // resolved by a credit officer, not the RM (still Omar Faris since the hand-off).
  await goTo(page, 'Risk radar')
  await expect(page.getByText('Omar Faris', { exact: true }).first()).toBeVisible()
  await expect(rows.filter({ hasText: 'Dunes Freight' })).toContainText('Investigating')
  const oasis = rows.filter({ hasText: 'Oasis Clinics' })
  await oasis.getByRole('button', { name: 'Resolve…' }).click()
  await oasis.getByLabel('How was it resolved?').fill('Cheques re-presented and cleared')
  await oasis.getByRole('button', { name: 'Resolve', exact: true }).click()
  await page.getByRole('tab', { name: 'Resolved' }).click()
  await expect(page.getByRole('row').filter({ hasText: 'Oasis Clinics' })).toContainText('Cheques re-presented and cleared')
})
