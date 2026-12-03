import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it } from 'vitest'
import { ScrollArea } from './ui'

describe('ScrollArea', () => {
  it('is a named group that takes keyboard focus, so a wide table can be scrolled without a mouse', async () => {
    render(
      <ScrollArea label="Ratios table" className="mt-2">
        <table>
          <tbody>
            <tr>
              <td>1.25x</td>
            </tr>
          </tbody>
        </table>
      </ScrollArea>,
    )
    const group = screen.getByRole('group', { name: 'Ratios table' })
    expect(group).toHaveClass('overflow-x-auto', 'mt-2')
    await userEvent.tab()
    expect(group).toHaveFocus()
  })
})
