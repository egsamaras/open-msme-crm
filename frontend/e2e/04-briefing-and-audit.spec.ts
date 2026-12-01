import { expect, test } from '@playwright/test'
import { goTo, liftPauses, openAccount, signIn, viewAs } from './helpers'

test('prepare a meeting briefing, then verify the audit chain', async ({ page }) => {
  await signIn(page, 'rm@demo.local')
  await openAccount(page, 'Dunes Freight')
  await page.getByRole('button', { name: 'Prepare briefing' }).click()
  const panel = page.getByRole('dialog', { name: 'Meeting briefing' })
  await expect(panel.getByRole('heading', { name: 'Talking points' })).toBeVisible()
  await expect(panel.getByRole('heading', { name: 'Product ideas' })).toBeVisible()
  await expect(panel).toContainText('FX line')

  await panel.getByRole('button', { name: 'Inspect what the agent did' }).click()
  const inspect = page.getByRole('dialog', { name: 'Agent run' })
  await expect(inspect).toContainText('compute_health_metrics')
  await expect(inspect).toContainText('Records the model used')
  // The model call: prompt fingerprint, what was sent (pseudonymised) and the guards that ran on it.
  const call = inspect.getByRole('listitem', { name: 'Model call: briefing.synthesize' })
  await expect(call).toContainText(/briefing\.synthesize v\d+ · [0-9a-f]{7}/)
  await expect(call.getByRole('region', { name: 'Sent to the model' })).toContainText('names pseudonymised')
  await call.getByRole('button', { name: 'Prompt sent' }).click()
  await expect(call).toContainText('Person names were replaced by tokens')
  await expect(inspect.getByRole('listitem', { name: 'Pseudonymisation: passed' })).toBeVisible()
  await expect(inspect.getByRole('listitem', { name: 'Guard number_grounding: passed' })).toBeVisible()

  await page.keyboard.press('Escape')
  await page.keyboard.press('Escape')
  await viewAs(page, 'compliance')
  await goTo(page, 'Audit trail')
  await expect(page.getByRole('status').filter({ hasText: 'Hash chain' })).toContainText('Hash chain intact')
  await expect(page.getByRole('cell', { name: 'approval.resolved' }).first()).toBeVisible()
})

test('read the agent register: a model card per agent, with its approvals and prompts', async ({ page }) => {
  await signIn(page, 'credit@demo.local')
  await goTo(page, 'Agent register')
  await expect(page.getByRole('heading', { name: 'Agent register', level: 1 })).toBeVisible()

  const cam = page.getByRole('article', { name: 'Credit memo drafter' })
  const submit = cam.getByRole('table', { name: 'Actions Credit memo drafter may propose' }).getByRole('row', { name: /Submit a credit memo/ })
  await expect(submit).toContainText('Credit officer or Admin')
  await expect(submit).toContainText('Yes, not the initiator')
  await expect(cam.getByRole('region', { name: 'cam_draft.sections' })).toContainText(/cam_draft\.sections version \d+/)

  const kyb = page.getByRole('article', { name: 'KYB document check' })
  await expect(kyb.getByText('Not pseudonymised', { exact: true })).toBeVisible()
  await expect(kyb.getByRole('list', { name: 'Writes KYB document check makes without approval' })).toContainText('VERIFIED')

  const scan = page.getByRole('article', { name: 'Portfolio scan' })
  await expect(scan.getByText('None: this agent calls no model.')).toBeVisible()

  await expect(page.getByRole('article', { name: 'Follow-up suggester (demo)' }).getByText('Development only', { exact: true })).toBeVisible()
})

test('compliance reads the governance metrics: what reviewers did with the drafts', async ({ page }) => {
  await signIn(page, 'compliance@demo.local')
  await goTo(page, 'Governance')
  await expect(page.getByRole('heading', { name: 'Governance', level: 1 })).toBeVisible()
  await page.getByLabel('Period').selectOption({ label: 'All time' })

  // Specs 01 and 02 edited an outreach email and a credit memo before approving them.
  const kpis = page.getByRole('list', { name: 'Key figures' })
  await expect(kpis).toContainText('Override rate')
  await expect(kpis).toContainText('Illustrative costNot set')
  const agents = page.getByRole('table', { name: 'Decisions, runs and model usage per agent' })
  await expect(agents.getByRole('row', { name: /Early-warning review/ })).toBeVisible()
  await expect(agents.getByRole('row', { name: /Credit memo drafter/ })).toBeVisible()
  const fields = page.getByRole('list', { name: 'Most edited fields' })
  await expect(fields.getByRole('listitem').filter({ hasText: 'Send an email (simulated)' })).toContainText('subject')
  await expect(fields.getByRole('listitem').filter({ hasText: 'Submit a credit memo' })).toContainText('sections[recommendation].body')
  await expect(page.getByRole('img', { name: /Decision outcomes per agent/ })).toBeVisible()

  // Not for relationship managers: no link, and the API says no.
  await viewAs(page, 'rm')
  await expect(page.getByRole('navigation', { name: 'Main' }).getByRole('link', { name: 'Governance' })).toHaveCount(0)
  expect((await page.request.get('/api/governance/metrics')).status()).toBe(403)
})

test.describe('kill switch', () => {
  test.afterEach(async ({ request }) => liftPauses(request))

  test('an admin pauses an agent with a reason: a banner everywhere, its start button off, then resumed', async ({ page }) => {
    await signIn(page, 'admin@demo.local')
    await goTo(page, 'Agent register')
    const briefing = page.getByRole('article', { name: 'Pre-meeting briefing' })
    await briefing.getByRole('button', { name: 'Pause Pre-meeting briefing' }).click()
    const dialog = page.getByRole('dialog', { name: 'Pause Pre-meeting briefing?' })
    await dialog.getByRole('textbox', { name: 'Reason' }).fill('Prompt change waiting for sign-off')
    await dialog.getByRole('button', { name: 'Pause' }).click()
    await expect(dialog).toBeHidden()
    await expect(briefing.getByText('Paused', { exact: true })).toBeVisible()
    await expect(briefing).toContainText('Paused by Demo Admin')

    const banner = page.getByRole('region', { name: 'Agents paused' })
    await expect(banner).toContainText('Pre-meeting briefing')
    await expect(banner).toContainText('Prompt change waiting for sign-off')

    await viewAs(page, 'rm')
    await openAccount(page, 'Dunes Freight')
    await expect(page.getByRole('region', { name: 'Agents paused' })).toBeVisible()
    const start = page.getByRole('button', { name: 'Prepare briefing' })
    await expect(start).toBeDisabled()
    await expect(start).toHaveAccessibleDescription('Pre-meeting briefing is paused: Prompt change waiting for sign-off')
    // Only an admin sees the controls.
    await goTo(page, 'Agent register')
    await expect(page.getByRole('article', { name: 'Pre-meeting briefing' }).getByText('Paused', { exact: true })).toBeVisible()
    await expect(page.getByRole('button', { name: 'Resume Pre-meeting briefing' })).toHaveCount(0)

    await viewAs(page, 'admin')
    await goTo(page, 'Agent register')
    await page.getByRole('button', { name: 'Resume Pre-meeting briefing' }).click()
    const resume = page.getByRole('dialog', { name: 'Resume Pre-meeting briefing?' })
    await resume.getByRole('textbox', { name: 'Reason' }).fill('Signed off')
    await resume.getByRole('button', { name: 'Resume' }).click()
    await expect(resume).toBeHidden()
    await expect(page.getByRole('region', { name: 'Agents paused' })).toBeHidden()
    await expect(page.getByRole('button', { name: 'Pause Pre-meeting briefing' })).toBeVisible()

    await viewAs(page, 'compliance')
    await goTo(page, 'Audit trail')
    await expect(page.getByRole('cell', { name: 'agent.paused' }).first()).toBeVisible()
    await expect(page.getByRole('cell', { name: 'agent.resumed' }).first()).toBeVisible()
  })
})
