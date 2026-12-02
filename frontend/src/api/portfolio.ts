import { useQuery } from '@tanstack/react-query'
import { api, unwrap, type Schemas } from './client'

export type Portfolio = Schemas['PortfolioOut']
export type PortfolioBreakdown = Schemas['PortfolioBreakdown']
export type PortfolioSegment = Schemas['PortfolioSegment']

/** Exposure and concentration over the accounts you can see (illustrative FX). */
export function usePortfolio() {
  return useQuery({
    queryKey: ['portfolio'],
    queryFn: async () => unwrap(await api.GET('/api/portfolio')),
  })
}
