import AxeBuilder from '@axe-core/playwright'
import { expect, type Page } from '@playwright/test'

// WCAG 2.0 and 2.1, levels A and AA. Serious and critical findings fail; fix the component, never
// disable a rule. An exclude is allowed only for a named third-party node, with a comment saying why.
const TAGS = ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa']
const BLOCKING = new Set(['serious', 'critical'])

/** Scan the page as it is now; serious or critical findings fail the test (soft, so one run lists every page). */
export async function expectNoSeriousViolations(page: Page, label: string) {
  const { violations } = await new AxeBuilder({ page }).withTags(TAGS).analyze()
  const blocking = violations.filter((v) => v.impact != null && BLOCKING.has(v.impact))
  const report = blocking.map((v) => {
    const targets = v.nodes.slice(0, 3).map((n) => {
      const why = n.any[0]?.message ?? n.all[0]?.message ?? n.none[0]?.message
      return `    ${n.target.join(' ')}${why ? `\n      ${why}` : ''}`
    })
    const more = v.nodes.length > 3 ? [`    …and ${v.nodes.length - 3} more`] : []
    return [`  ${v.id} (${v.impact}): ${v.help}`, ...targets, ...more].join('\n')
  })
  expect.soft(report, `Accessibility findings on ${label}`).toEqual([])
}
