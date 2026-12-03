import { createBrowserRouter, RouterProvider } from 'react-router'
import { lazy, Suspense, useMemo, type ReactNode } from 'react'
import type { User } from '@/api/client'
import { useMe, useResetCount } from '@/auth'
import { Layout } from '@/components/Layout'
import { ErrorState, Loading } from '@/components/ui'
import { AccountsPage } from '@/pages/AccountsPage'
import { CommandCentrePage } from '@/pages/CommandCentrePage'
import { LoginPage } from '@/pages/LoginPage'
import { NotFoundPage, RouteError } from '@/pages/ErrorPages'

// Chart-heavy pages load on demand to keep the first load small.
const AccountPage = lazy(() => import('@/pages/account/AccountPage').then((m) => ({ default: m.AccountPage })))
const ApprovalsPage = lazy(() => import('@/pages/approvals/ApprovalsPage').then((m) => ({ default: m.ApprovalsPage })))
const AgentRegisterPage = lazy(() => import('@/pages/AgentRegisterPage').then((m) => ({ default: m.AgentRegisterPage })))
const GovernancePage = lazy(() => import('@/pages/GovernancePage').then((m) => ({ default: m.GovernancePage })))
const AuditPage = lazy(() => import('@/pages/AuditPage').then((m) => ({ default: m.AuditPage })))
const RiskPage = lazy(() => import('@/pages/risk/RiskPage').then((m) => ({ default: m.RiskPage })))
const PortfolioPage = lazy(() => import('@/pages/PortfolioPage').then((m) => ({ default: m.PortfolioPage })))
const PipelinePage = lazy(() => import('@/pages/pipeline/PipelinePage').then((m) => ({ default: m.PipelinePage })))

function Lazy({ children }: { children: ReactNode }) {
  return <Suspense fallback={<Loading />}>{children}</Suspense>
}

function buildRouter(user: User) {
  return createBrowserRouter([
    {
      element: <Layout user={user} />,
      children: [
        {
          // Errors render inside the layout, so navigation stays usable.
          errorElement: <RouteError />,
          children: [
            { index: true, element: <CommandCentrePage user={user} /> },
            { path: 'accounts', element: <AccountsPage /> },
            { path: 'accounts/:id', element: <Lazy><AccountPage /></Lazy> },
            { path: 'deals', element: <Lazy><PipelinePage /></Lazy> },
            { path: 'risk', element: <Lazy><RiskPage /></Lazy> },
            { path: 'portfolio', element: <Lazy><PortfolioPage /></Lazy> },
            { path: 'approvals', element: <Lazy><ApprovalsPage /></Lazy> },
            { path: 'audit', element: <Lazy><AuditPage /></Lazy> },
            { path: 'agents', element: <Lazy><AgentRegisterPage /></Lazy> },
            { path: 'governance', element: <Lazy><GovernancePage /></Lazy> },
            { path: '*', element: <NotFoundPage /> },
          ],
        },
      ],
    },
  ])
}

function SignedIn({ user }: { user: User }) {
  // Rebuild routes when the persona changes, so role-specific pages update. The key remounts the
  // pages, so none of the previous persona's rows, counts or scan steps stay while new data loads.
  // A demo reset bumps the count, which remounts them in the same way.
  const resets = useResetCount()
  const router = useMemo(() => buildRouter(user), [user])
  return <RouterProvider key={`${user.id}:${resets}`} router={router} />
}

export default function App() {
  const me = useMe()
  if (me.isPending) return <Loading label="Starting…" />
  if (me.isError) return <ErrorState error={me.error} onRetry={() => void me.refetch()} />
  return me.data ? <SignedIn user={me.data} /> : <LoginPage />
}
