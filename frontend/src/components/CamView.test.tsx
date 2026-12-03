import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { CamRatios } from './CamView'

const ASSUMPTIONS = { rate_pct: '7.50', repayment: '60 months, straight-line', ebitda_basis: 'average of the last 3 monthly snapshots' }

describe('CamRatios', () => {
  it('shows the security figures the server computed', () => {
    render(
      <CamRatios
        cam={{
          ratios: { dscr_current: '1.8', security_coverage_pct: '190.33', pro_forma_coverage_pct: '103.82', tangible_coverage_pct: '190.33', ltv_pct: null, pro_forma_ltv_pct: '41.5' },
          assumptions: ASSUMPTIONS,
        }}
      />,
    )
    expect(screen.getByRole('row', { name: /Security coverage with the new facility/ })).toHaveTextContent('103.82%')
    expect(screen.getByRole('row', { name: /Loan to value on current limits/ })).toHaveTextContent('n/a')
    expect(screen.getByRole('row', { name: /Loan to value with the new facility/ })).toHaveTextContent('41.5%')
  })

  it('leaves the pro forma LTV row out of a memo drafted before it existed', () => {
    render(<CamRatios cam={{ ratios: { dscr_current: '1.8', ltv_pct: '33.33' }, assumptions: ASSUMPTIONS }} />)
    expect(screen.getByRole('row', { name: /Loan to value on current limits/ })).toHaveTextContent('33.33%')
    expect(screen.queryByRole('row', { name: /Loan to value with the new facility/ })).toBeNull()
  })

  it('leaves the security rows out of a memo drafted before the register', () => {
    render(<CamRatios cam={{ ratios: { dscr_current: '1.8' }, assumptions: ASSUMPTIONS }} />)
    expect(screen.queryByRole('row', { name: /Security coverage/ })).toBeNull()
    expect(screen.getByRole('row', { name: /DSCR today/ })).toBeInTheDocument()
  })
})
