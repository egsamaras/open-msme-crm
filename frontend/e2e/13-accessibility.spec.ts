import { expect, test } from '@playwright/test'
import { expectNoSeriousViolations } from './a11y'
import { approvalCard, goTo, liftPauses, openAccount, signIn, viewAs } from './helpers'

// Runs last, on the seed left by 07's reset and 08-12. It uses accounts those specs leave alone
// (Dunes Freight for Account 360, the Oasis Clinics deal for a credit memo; 09 only screens its
// owners; Gulf Spice's KYB check for the compliance pass, which 08 only opens as a deal). Every scan waits for a stable state through a role-based check first.
//
// No retries: a retry runs on the data the first attempt left (the server resets the database only
// when it starts), where the Oasis Clinics memo is already drafted and its button is gone, so it
// could only fail with a misleading timeout. The scan is deterministic, and the soft checks already
// list every page's findings in the one attempt.
test.describe.configure({ retries: 0 })
test.afterEach(async ({ request }) => liftPauses(request))

test('accessibility: WCAG 2.1 A/AA, no serious or critical axe findings on the main pages, for every persona', async ({ page }) => {
  test.setTimeout(180_000)
  await page.emulateMedia({ reducedMotion: 'reduce' })

  // Signed out.
  await page.goto('/')
  await expect(page.getByRole('button', { name: 'Sign in', exact: true })).toBeVisible()
  await expectNoSeriousViolations(page, 'Login')

  // The RM's Command centre, with the development tour card (a real region, so it is scanned too).
  // The tour and heading render at once; scan only after all four of the page's queries are in.
  const approvalCount = page.waitForResponse((r) => r.url().endsWith('/api/approvals/count') && r.ok())
  await signIn(page, 'rm@demo.local')
  await expect(page.getByRole('region', { name: 'Demo tour' })).toBeVisible()
  await approvalCount
  await expect(page.getByRole('status').filter({ hasText: /Loading/ })).toHaveCount(0)
  await expect(page.getByText('Avg utilisation')).toBeVisible()
  await expect(page.getByRole('heading', { level: 2, name: 'Reviews and renewals due' })).toBeVisible()
  await expect(page.getByRole('heading', { level: 2, name: 'My open tasks' })).toBeVisible()
  await expectNoSeriousViolations(page, 'Command centre')

  await goTo(page, 'Accounts')
  await expect(page.getByRole('link', { name: 'Dunes Freight', exact: true }).first()).toBeVisible()
  await expectNoSeriousViolations(page, 'Accounts')

  // Account 360: every tab, each scanned once its panel is in.
  await openAccount(page, 'Dunes Freight')
  for (const name of ['Overview', 'Facilities', 'Security', 'Financials', 'Owners & documents', 'Interactions', 'Alerts']) {
    const tab = page.getByRole('tab', { name: new RegExp(`^${name}`) })
    await tab.click()
    await expect(tab).toHaveAttribute('aria-selected', 'true')
    await expect(page.getByRole('tabpanel')).toBeVisible()
    await expect(page.getByRole('status').filter({ hasText: /Loading/ })).toHaveCount(0)
    await expectNoSeriousViolations(page, `Account 360, ${name}`)
  }

  await goTo(page, 'Risk radar')
  await expect(page.getByRole('heading', { level: 1, name: 'Risk radar' })).toBeVisible()
  await expect(page.getByRole('status').filter({ hasText: /Loading/ })).toHaveCount(0)
  await expectNoSeriousViolations(page, 'Risk radar')

  // Pipeline, then a deal drawer; draft a memo there so Approvals has a card to scan.
  await goTo(page, 'Pipeline')
  await expect(page.getByText('Oasis Clinics', { exact: true })).toBeVisible()
  await expectNoSeriousViolations(page, 'Pipeline')
  // One form dialog, open but not submitted.
  await page.getByRole('button', { name: 'New deal' }).click()
  const newDeal = page.getByRole('dialog', { name: 'New deal' })
  await expect(newDeal).toBeVisible()
  await expectNoSeriousViolations(page, 'New deal dialog')
  await page.keyboard.press('Escape')
  await expect(newDeal).toHaveCount(0)
  await page.getByText('Oasis Clinics', { exact: true }).click()
  const deal = page.getByRole('dialog', { name: 'Oasis Clinics' })
  await expect(deal.getByRole('button', { name: 'Draft credit memo' })).toBeEnabled()
  await expectNoSeriousViolations(page, 'Deal drawer')
  await deal.getByRole('button', { name: 'Draft credit memo' }).click()
  await expect(deal).toContainText('Sent for four-eyes review.')
  await expectNoSeriousViolations(page, 'Deal drawer, memo sent')
  await page.keyboard.press('Escape')
  await expect(deal).toHaveCount(0)

  // The credit officer edits a memo section (the editor in view), then inspects the run.
  await viewAs(page, 'credit')
  await goTo(page, 'Approvals')
  const memo = approvalCard(page, 'Submit a credit memo', 'Oasis Clinics')
  const field = memo.getByLabel('Preliminary risk grade and recommendation')
  await field.fill('Recommend approval with a 1.25x minimum DSCR covenant.')
  await expect(memo.getByRole('button', { name: 'Approve with my edits' })).toBeVisible()
  await expectNoSeriousViolations(page, 'Approvals, memo being edited')
  await memo.getByRole('button', { name: 'Inspect what the agent did' }).click()
  const run = page.getByRole('dialog', { name: 'Agent run' })
  const call = run.getByRole('listitem', { name: 'Model call: cam_draft.sections' }).first()
  await expect(call).toBeVisible()
  await expectNoSeriousViolations(page, 'Inspection drawer')
  // Open the prompt and the answer, so their scrolling text blocks are scanned too.
  await call.getByRole('button', { name: 'Prompt sent' }).click()
  await call.getByRole('button', { name: 'Raw response' }).click()
  await expect(call.getByRole('group', { name: 'User prompt' })).toBeVisible()
  await expect(call.getByRole('group', { name: /^Answer/ })).toBeVisible()
  await expectNoSeriousViolations(page, 'Inspection drawer, prompt and answer open')
  await run.getByRole('button', { name: 'Close' }).click()
  await expect(run).toHaveCount(0)

  await goTo(page, 'Portfolio')
  await expect(page.getByRole('heading', { level: 1, name: 'Portfolio' })).toBeVisible()
  await expect(page.getByRole('status').filter({ hasText: /Loading/ })).toHaveCount(0)
  await expectNoSeriousViolations(page, 'Portfolio')

  // The admin's pages.
  await viewAs(page, 'admin')
  await goTo(page, 'Audit trail')
  await expect(page.getByRole('status').filter({ hasText: 'Hash chain' })).toContainText('Hash chain intact')
  await expectNoSeriousViolations(page, 'Audit trail')

  await goTo(page, 'Governance')
  await expect(page.getByRole('heading', { level: 1, name: 'Governance' })).toBeVisible()
  await expect(page.getByText('Decision outcomes per agent')).toBeVisible()
  await expectNoSeriousViolations(page, 'Governance')
  // Phone width: the wide tables now scroll sideways, so their focusable groups are checked too.
  const desktop = page.viewportSize()
  await page.setViewportSize({ width: 375, height: 812 })
  await expect(page.getByRole('group', { name: 'Agent table' })).toBeVisible()
  await expectNoSeriousViolations(page, 'Governance at 375px')
  if (desktop) await page.setViewportSize(desktop)

  await goTo(page, 'Agent register')
  await expect(page.getByRole('article', { name: 'Credit memo drafter' })).toBeVisible()
  await expectNoSeriousViolations(page, 'Agent register')

  // Compliance sees what no other persona here does: owner screening, a read-only security
  // register (no buttons, so its scrolling table must take focus itself) and the KYB review queue.
  // The RM runs a KYB check first (07's reset left Gulf Spice's ownership mismatch in place), so
  // compliance has a card with its payload to review.
  await viewAs(page, 'rm')
  await openAccount(page, 'Gulf Spice')
  await page.getByRole('tab', { name: /^Owners & documents/ }).click()
  await page.getByRole('button', { name: 'Run KYB check' }).click()
  await expect(page.getByText('KYB check waiting for compliance review')).toBeVisible()

  await viewAs(page, 'compliance')
  await openAccount(page, 'Gulf Spice')
  const owners = page.getByRole('tab', { name: /^Owners & documents/ })
  await owners.click()
  await expect(owners).toHaveAttribute('aria-selected', 'true')
  await expect(page.getByRole('region', { name: 'Owner screening' })).toBeVisible()
  await expect(page.getByRole('status').filter({ hasText: /Loading/ })).toHaveCount(0)
  await expectNoSeriousViolations(page, 'Account 360, Owners & documents, as compliance')

  const security = page.getByRole('tab', { name: /^Security/ })
  await security.click()
  await expect(security).toHaveAttribute('aria-selected', 'true')
  await expect(page.getByRole('table', { name: 'Security items' })).toBeVisible()
  await expect(page.getByRole('button', { name: /^Revalue/ })).toHaveCount(0)
  await expectNoSeriousViolations(page, 'Account 360, Security, as compliance')
  await page.setViewportSize({ width: 375, height: 812 })
  await expect(page.getByRole('group', { name: 'Security table' })).toBeVisible()
  await expectNoSeriousViolations(page, 'Account 360, Security, as compliance at 375px')
  if (desktop) await page.setViewportSize(desktop)

  await goTo(page, 'Approvals')
  const kyb = approvalCard(page, 'Update a KYB record', 'Gulf Spice')
  await expect(kyb.getByRole('button', { name: 'Approve', exact: true })).toBeVisible()
  await expect(page.getByRole('status').filter({ hasText: /Loading/ })).toHaveCount(0)
  await expectNoSeriousViolations(page, 'Approvals, as compliance')
})
