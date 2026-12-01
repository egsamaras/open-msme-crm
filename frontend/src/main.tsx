import { MutationCache, QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import App from './App'
import { ApiError } from './api/client'
import { infoKey } from './auth'
import './index.css'

const queryClient: QueryClient = new QueryClient({
  defaultOptions: { queries: { retry: 1, refetchOnWindowFocus: false } },
  mutationCache: new MutationCache({
    // 503 is the agent kill switch on a start: an agent was paused since /api/info was read, so
    // refresh the banner and the start buttons now rather than at the next poll. (An approval of a
    // paused agent answers 409; useResolveApproval refreshes it.)
    onError: (error) => {
      if (error instanceof ApiError && error.status === 503) void queryClient.invalidateQueries({ queryKey: infoKey })
    },
  }),
})

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <App />
    </QueryClientProvider>
  </StrictMode>,
)
