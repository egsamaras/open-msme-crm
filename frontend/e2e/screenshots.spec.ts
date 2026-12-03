import { expect, test, type Page } from '@playwright/test'
import { approvalCard, goTo, openAccount, signIn, viewAs } from './helpers'

// `npm run screenshots` rebuilds the README images in docs/screenshots from a fresh database.
test.use({ deviceScaleFactor: 2, viewport: { width: 1440, height: 900 } })

const shot = (page: Page, name: string) =>
  page.screenshot({ path: `../docs/screenshots/${name}.png`, animations: 'disabled', caret: 'hide' })

test('capture README screenshots', async ({ page }) => {
  test.setTimeout(180_000)
  await signIn(page, 'rm@demo.local')

  // Risk radar after a scan.
  await goTo(page, 'Risk radar')
  await page.getByRole('button', { name: 'Run portfolio scan' }).click()
  // Four reviews and Pearl Bay's watchlist proposal.
  await expect(page.getByRole('listitem').filter({ hasText: 'Waiting for approval' })).toHaveCount(5)
  await page.reload()
  await expect(page.getByRole('row').filter({ hasText: 'Dunes Freight' })).toBeVisible()
  await page.getByRole('row').filter({ hasText: 'Dunes Freight' }).getByText("Agent's root-cause analysis").click()
  await page.getByRole('tab', { name: 'Open' }).scrollIntoViewIfNeeded()
  await shot(page, 'risk-radar')

  // Command centre with the new alerts and approvals.
  await goTo(page, 'Command centre')
  await expect(page.getByText(/proposals? needs? your approval/)).toBeVisible()
  // The development-only tour card gets its own image, then is hidden so the page itself shows.
  const tour = page.getByRole('region', { name: 'Demo tour' })
  await expect(tour).toContainText('1 of 5 steps done')
  await tour.screenshot({ path: '../docs/screenshots/demo-tour.png', animations: 'disabled', caret: 'hide' })
  await tour.getByRole('button', { name: 'Hide tour' }).click()
  await expect(tour).toHaveCount(0)
  await page.evaluate(() => window.scrollTo(0, 0))
  await shot(page, 'command-centre')

  // Account 360, Security tab: Falcon Steel's register, coverage and LTV, with its stale valuation.
  await openAccount(page, 'Falcon Steel')
  await page.getByRole('tab', { name: 'Security' }).click()
  await expect(page.getByRole('heading', { level: 2, name: 'Security' })).toBeVisible()
  await expect(page.getByRole('table', { name: 'Security items' })).toBeVisible()
  await expect(page.getByRole('status').filter({ hasText: 'out of date' })).toBeVisible()
  await page.evaluate(() => window.scrollTo(0, 0))
  await shot(page, 'account-security')

  // Account 360 with the briefing co-pilot open.
  await openAccount(page, 'Dunes Freight')
  await page.getByRole('button', { name: 'Prepare briefing' }).click()
  const briefing = page.getByRole('dialog', { name: 'Meeting briefing' })
  await expect(briefing.getByRole('heading', { name: 'Product ideas' })).toBeVisible()
  await shot(page, 'briefing')
  await page.keyboard.press('Escape')

  // Credit memo: drafted by the RM, reviewed by a credit officer.
  await goTo(page, 'Pipeline')
  await page.getByText('Gulf Spice', { exact: true }).click()
  const drawer = page.getByRole('dialog', { name: 'Gulf Spice' })
  // The deal drawer before the memo: stages, the document checklist and owner screening.
  await expect(drawer.getByRole('heading', { name: 'Document checklist' })).toBeVisible()
  await expect(drawer.getByRole('region', { name: 'Owner screening' })).toBeVisible()
  await shot(page, 'pipeline')
  await drawer.getByRole('button', { name: 'Draft credit memo' }).click()
  await expect(drawer).toContainText('Sent for four-eyes review.')
  await page.keyboard.press('Escape')

  // KYB check on the seeded ownership mismatch.
  await openAccount(page, 'Gulf Spice')
  await page.getByRole('tab', { name: /Owners & documents/ }).click()
  await page.getByRole('button', { name: 'Run KYB check' }).click()
  await expect(page.getByText('KYB check waiting for compliance review')).toBeVisible()

  await viewAs(page, 'credit')
  await goTo(page, 'Approvals')
  const memo = approvalCard(page, 'Submit a credit memo', 'Gulf Spice')
  await memo.evaluate((el) => el.scrollIntoView({ block: 'start' }))
  await page.evaluate(() => window.scrollBy(0, -24))
  await shot(page, 'credit-memo-review')
  await page.evaluate(() => window.scrollTo(0, 0))

  const escalation = approvalCard(page, 'Escalate an early-warning alert', 'Dunes Freight')
  await escalation.getByRole('button', { name: 'Inspect what the agent did' }).click()
  await expect(page.getByRole('dialog', { name: 'Agent run' })).toContainText('Records the model used')
  await shot(page, 'inspection-drawer')
  await page.keyboard.press('Escape')

  await viewAs(page, 'compliance')
  await goTo(page, 'Approvals')
  await expect(approvalCard(page, 'Update a KYB record', 'Gulf Spice')).toBeVisible()
  await shot(page, 'kyb-review')

  await goTo(page, 'Audit trail')
  await expect(page.getByRole('status').filter({ hasText: 'Hash chain' })).toContainText('Hash chain intact')
  await shot(page, 'audit-trail')

  // A few decisions, so the Governance page has rates to show: approved as drafted, edited, rejected.
  await goTo(page, 'Approvals')
  const kyb = approvalCard(page, 'Update a KYB record', 'Gulf Spice')
  await kyb.getByRole('button', { name: 'Approve', exact: true }).click()
  await expect(kyb).toHaveCount(0)
  await viewAs(page, 'credit')
  await goTo(page, 'Approvals')
  const memoCard = approvalCard(page, 'Submit a credit memo', 'Gulf Spice')
  await memoCard.getByLabel('Preliminary risk grade and recommendation').fill('Recommend approval with a 1.25x minimum DSCR covenant.')
  await memoCard.getByRole('button', { name: 'Approve with my edits' }).click()
  await expect(memoCard).toHaveCount(0)
  await viewAs(page, 'rm')
  await goTo(page, 'Approvals')
  const falcon = approvalCard(page, 'Send an email (simulated)', 'Falcon Steel')
  await falcon.getByLabel('Note (optional)').fill('I spoke to them yesterday; no email needed.')
  await falcon.getByRole('button', { name: 'Reject' }).click()
  await expect(falcon).toHaveCount(0)

  // Governance: the agent register (model cards) and the override metrics.
  await goTo(page, 'Agent register')
  await expect(page.getByRole('heading', { name: 'Pre-meeting briefing' })).toBeVisible()
  await shot(page, 'agent-register')

  await viewAs(page, 'admin')
  await goTo(page, 'Governance')
  await expect(page.getByText('Decision outcomes per agent')).toBeVisible()
  await shot(page, 'governance')
})
