import { expect, test } from '@playwright/test'
import { approvalCard, goTo, liftPauses, signIn, viewAs } from './helpers'

// Runs after 07, which ends with a demo reset: every count below is from a fresh seed.
test.afterEach(async ({ request }) => liftPauses(request))

test('governance: pause and resume the credit memo agent, read its card and trace, then the override metrics', async ({ page }) => {
  const reason = 'Memo prompt under model-risk review'

  // The admin pauses the credit memo drafter from its card, with a reason.
  await signIn(page, 'admin@demo.local')
  await goTo(page, 'Agent register')
  const card = page.getByRole('article', { name: 'Credit memo drafter' })
  await card.getByRole('button', { name: 'Pause Credit memo drafter' }).click()
  const pause = page.getByRole('dialog', { name: 'Pause Credit memo drafter?' })
  await pause.getByRole('textbox', { name: 'Reason' }).fill(reason)
  await pause.getByRole('button', { name: 'Pause' }).click()
  await expect(pause).toBeHidden()
  await expect(card).toContainText('Paused by Demo Admin')
  const banner = page.getByRole('region', { name: 'Agents paused' })
  await expect(banner).toContainText('Credit memo drafter')
  await expect(banner).toContainText(reason)

  // The RM sees the banner too, and Draft credit memo is off, saying why.
  await viewAs(page, 'rm')
  await goTo(page, 'Pipeline')
  await page.getByText('Gulf Spice', { exact: true }).click()
  const deal = page.getByRole('dialog', { name: 'Gulf Spice' })
  await expect(page.getByRole('region', { name: 'Agents paused' })).toBeVisible()
  const draft = deal.getByRole('button', { name: 'Draft credit memo' })
  await expect(draft).toBeDisabled()
  await expect(draft).toHaveAccessibleDescription(`Credit memo drafter is paused: ${reason}`)
  await page.keyboard.press('Escape')

  // The admin resumes it (a reason again); the banner goes.
  await viewAs(page, 'admin')
  await goTo(page, 'Agent register')
  await card.getByRole('button', { name: 'Resume Credit memo drafter' }).click()
  const resume = page.getByRole('dialog', { name: 'Resume Credit memo drafter?' })
  await resume.getByRole('textbox', { name: 'Reason' }).fill('Review signed off')
  await resume.getByRole('button', { name: 'Resume' }).click()
  await expect(resume).toBeHidden()
  await expect(page.getByRole('region', { name: 'Agents paused' })).toBeHidden()

  // The register: a model card per agent, with prompts and who approves what.
  for (const title of ['Pre-meeting briefing', 'Credit memo drafter', 'Early-warning review', 'Portfolio scan', 'KYB document check']) {
    await expect(page.getByRole('article', { name: title })).toBeVisible()
  }
  await expect(card.getByRole('region', { name: 'cam_draft.sections' })).toContainText(/Prompt SHA-256\s*[0-9a-f]{64}/)
  await expect(card.getByRole('list', { name: 'Guards for cam_draft.sections' })).toContainText('number_grounding')

  // The RM drafts the memo now that the agent runs again.
  await viewAs(page, 'rm')
  await goTo(page, 'Pipeline')
  await page.getByText('Gulf Spice', { exact: true }).click()
  await expect(draft).toBeEnabled()
  await draft.click()
  await expect(deal).toContainText('Sent for four-eyes review.')
  await page.keyboard.press('Escape')

  // The credit officer inspects the run behind the approval: which prompt, and what was sent.
  await viewAs(page, 'credit')
  await goTo(page, 'Approvals')
  const memo = approvalCard(page, 'Submit a credit memo', 'Gulf Spice')
  await expect(memo).toContainText(/Drafted by mock · cam_draft\.sections v\d+ · [0-9a-f]{7}/)
  await memo.getByRole('button', { name: 'Inspect what the agent did' }).click()
  const run = page.getByRole('dialog', { name: 'Agent run' })
  const call = run.getByRole('listitem', { name: 'Model call: cam_draft.sections' })
  await expect(call).toContainText(/cam_draft\.sections v\d+ · [0-9a-f]{7}/)
  const sent = call.getByRole('region', { name: 'Sent to the model' })
  await expect(sent).toContainText('names pseudonymised')
  await sent.getByRole('button', { name: 'Field paths sent' }).click()
  await expect(sent.getByRole('listitem').first()).toBeVisible()
  await run.getByRole('button', { name: 'Close' }).click()
  await expect(run).toHaveCount(0)

  // Edit and approve: an override the Governance page counts.
  await memo.getByLabel('Preliminary risk grade and recommendation').fill('Recommend approval with a 1.25x minimum DSCR covenant.')
  await memo.getByRole('button', { name: 'Approve with my edits' }).click()
  await expect(memo).toHaveCount(0)

  // Compliance reads the outcome counts and the most edited fields.
  await viewAs(page, 'compliance')
  await goTo(page, 'Governance')
  await expect(page.getByRole('heading', { name: 'Governance', level: 1 })).toBeVisible()
  await page.getByLabel('Period').selectOption({ label: 'All time' })
  const kpis = page.getByRole('list', { name: 'Key figures' })
  await expect(kpis.getByRole('listitem').filter({ hasText: /^Proposals/ })).toContainText('1 decided, 0 waiting')
  await expect(kpis.getByRole('listitem').filter({ hasText: /^Override rate/ })).toContainText(/100(\.0)?%/)
  await expect(page.getByRole('img', { name: /Decision outcomes per agent/ })).toHaveAccessibleName(
    /Credit memo drafter: 0 approved, 1 edited, 0 rejected, 0 waiting/,
  )
  const row = page.getByRole('table', { name: 'Decisions, runs and model usage per agent' }).getByRole('row', { name: /Credit memo drafter/ })
  await expect(row.getByRole('cell').nth(2)).toHaveText('1') // Edited
  const fields = page.getByRole('list', { name: 'Most edited fields' })
  await expect(fields.getByRole('listitem').filter({ hasText: 'Submit a credit memo' })).toContainText('sections[recommendation].body')
})
