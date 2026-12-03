import { lazy, Suspense } from 'react'
import { createBrowserRouter, Navigate, Outlet, useLocation, useParams } from 'react-router-dom'
import { AuthProvider } from './auth/AuthProvider'
import { RequireAuth } from './auth/RequireAuth'
import { RequireRole } from './auth/RequireRole'
import { AppLayout } from './components/layout/AppLayout'
import { PublicShell } from './components/layout/PublicShell'
import { AnalysisWorkspace } from './components/analysis/AnalysisWorkspace'
import { ApiState } from './components/ui/ApiState'
import { localBillingVisible, ownerTokenGrantsVisible, tokenBalanceVisible } from './api/localBilling'
import { settingsSections } from './components/layout/navigation'
import { isHelpTopic } from './lib/helpGuides'
import { NotFoundPage } from './pages/NotFoundPage'

// oxlint-disable react/only-export-components -- router module intentionally owns lazy route components and router config
const LoginPage = lazy(() => import('./pages/LoginPage').then((m) => ({ default: m.LoginPage })))
const RegisterPage = lazy(() => import('./pages/RegisterPage').then((m) => ({ default: m.RegisterPage })))
const VerifyEmailPage = lazy(() => import('./pages/VerifyEmailPage').then((m) => ({ default: m.VerifyEmailPage })))
const ForgotPasswordPage = lazy(() => import('./pages/ForgotPasswordPage').then((m) => ({ default: m.ForgotPasswordPage })))
const ResetPasswordPage = lazy(() => import('./pages/ResetPasswordPage').then((m) => ({ default: m.ResetPasswordPage })))
const HomePage = lazy(() => import('./pages/HomePage').then((m) => ({ default: m.HomePage })))
const GuidedSetupPage = lazy(() => import('./pages/GuidedSetupPage').then((m) => ({ default: m.GuidedSetupPage })))
const QuickCalculatorPage = lazy(() => import('./pages/QuickCalculatorPage').then((m) => ({ default: m.QuickCalculatorPage })))
const OptimizePage = lazy(() =>
  import('./pages/OptimizePage').then((m) => ({ default: m.OptimizePage })),
)
const QueueSimulationPage = lazy(() => import('./pages/QueueSimulationPage').then((m) => ({ default: m.QueueSimulationPage })))
const ResultsPage = lazy(() => import('./pages/ResultsPage').then((m) => ({ default: m.ResultsPage })))
const ReportsPage = lazy(() =>
  import('./pages/ReportsPage').then((m) => ({ default: m.ReportsPage })),
)
const HelpPage = lazy(() => import('./pages/HelpPage').then((m) => ({ default: m.HelpPage })))
const SettingsPage = lazy(() => import('./pages/SettingsPage').then((m) => ({ default: m.SettingsPage })))
const AnalysesPage = lazy(() => import('./pages/AnalysesPage').then((m) => ({ default: m.AnalysesPage })))
const NewAnalysisPage = lazy(() => import('./pages/NewAnalysisPage').then((m) => ({ default: m.NewAnalysisPage })))
const AnalysisSetupPage = lazy(() => import('./pages/AnalysisSetupPage').then((m) => ({ default: m.AnalysisSetupPage })))
const DecisionEndpointPage = lazy(() => import('./components/analysis/DecisionEndpointPage').then((m) => ({ default: m.DecisionEndpointPage })))
const TokenPricingPage = lazy(() => import('./pages/TokenPricingPage').then((m) => ({ default: m.TokenPricingPage })))
const TokenBalancePage = lazy(() => import('./pages/TokenBalancePage').then((m) => ({ default: m.TokenBalancePage })))
const AdminTokensPage = lazy(() => import('./pages/AdminTokensPage').then((m) => ({ default: m.AdminTokensPage })))
const OwnerTokenGrantPage = lazy(() => import('./pages/OwnerTokenGrantPage').then((m) => ({ default: m.OwnerTokenGrantPage })))
const ContactPage = lazy(() => import('./pages/ContactPage').then((m) => ({ default: m.ContactPage })))
const PolicyPage = lazy(() => import('./pages/PolicyPage').then((m) => ({ default: m.PolicyPage })))

// oxlint-disable-next-line react/only-export-components -- router module intentionally mixes layout components with the router constant
function RootLayout() {
  return (
    <AuthProvider>
      <Suspense fallback={<ApiState.Loading />}>
        <Outlet />
      </Suspense>
    </AuthProvider>
  )
}

// oxlint-disable-next-line react/only-export-components -- router module intentionally mixes layout components with the router constant
function HelpTopicRoute() {
  const { topic } = useParams()
  return isHelpTopic(topic) ? <HelpPage /> : <NotFoundPage />
}

// Redirects within the app and keeps the query and hash (deep links survive renames).
// oxlint-disable-next-line react/only-export-components -- router module intentionally mixes layout components with the router constant
function KeepQueryRedirect({ to }: { to: string }) {
  const location = useLocation()
  return <Navigate to={`${to}${location.search}${location.hash}`} replace />
}

// The workspace Current and Compare pages became Analysis results (spec §5): /results?analysis=:id.
// oxlint-disable-next-line react/only-export-components -- router module intentionally mixes layout components with the router constant
function ResultsRedirect() {
  const { analysisId } = useParams()
  return <Navigate to={`/results?analysis=${analysisId ?? ''}`} replace />
}

// Reports moved out of the workspace to /reports?analysis=:id (B8 Reports page, D33).
// oxlint-disable-next-line react/only-export-components -- router module intentionally mixes layout components with the router constant
function ReportsRedirect() {
  const { analysisId } = useParams()
  return <Navigate to={`/reports?analysis=${analysisId ?? ''}`} replace />
}

// Old workspace links use the standard simulation and keep their other query/hash values.
// oxlint-disable-next-line react/only-export-components -- router module intentionally mixes layout components with the router constant
function SimulateRedirect() {
  const { analysisId } = useParams()
  const location = useLocation()
  const params = new URLSearchParams(location.search)
  params.delete('mode')
  params.set('analysis', analysisId ?? '')
  return <Navigate to={`/simulation/results?${params.toString()}${location.hash}`} replace />
}

export function createAppRouter() {
  return createBrowserRouter([
    {
      element: <RootLayout />,
      children: [
        { path: '/', element: <HomePage /> },
        {
          path: '/login',
          element: <LoginPage />,
        },
        { path: '/register', element: <RegisterPage /> },
        { path: '/verify-email', element: <VerifyEmailPage /> },
        { path: '/forgot-password', element: <ForgotPasswordPage /> },
        { path: '/reset-password', element: <ResetPasswordPage /> },
        // Public pages (spec §5): Help (U8) and the guest Quick calculator (U9 + B2); PublicShell picks the frame.
        {
          element: <PublicShell />,
          children: [
            { path: '/help', element: <HelpPage /> },
            { path: '/help/:topic', element: <HelpTopicRoute /> },
            { path: '/calculator', element: <QuickCalculatorPage /> },
            { path: '/privacy', element: <PolicyPage policy="privacy" /> },
            { path: '/terms', element: <PolicyPage policy="terms" /> },
            ...(localBillingVisible ? [{ path: '/pricing', element: <TokenPricingPage /> }] : []),
            ...(ownerTokenGrantsVisible ? [{ path: '/contact', element: <ContactPage /> }] : []),
            { path: '*', element: <NotFoundPage /> },
          ],
        },
        {
          element: <RequireAuth />,
          children: [
            // No mandatory onboarding (spec §12, D2); preferences live in Settings.
            { path: '/onboarding', element: <Navigate to="/settings/preferences" replace /> },
            {
              element: <AppLayout />,
              children: [
                { path: '/analyses', element: <AnalysesPage /> },
                { path: '/analyses/new', element: <NewAnalysisPage /> },
                {
                  path: '/analyses/:analysisId',
                  element: <AnalysisWorkspace />,
                  children: [
                    { index: true, element: <Navigate to="data" replace /> },
                    { path: 'data', element: <AnalysisSetupPage /> },
                    // Compatibility: the Setup page is now Data and setup (spec §5).
                    { path: 'setup', element: <KeepQueryRedirect to="../data" /> },
                    { path: 'guided-setup', element: <GuidedSetupPage /> },
                    // Compatibility: Current and Compare are now Analysis results (spec §5, D21).
                    { path: 'current', element: <ResultsRedirect /> },
                    { path: 'plans', element: <OptimizePage /> },
                    // Compatibility: Optimize is now Suggested plans (spec §5).
                    { path: 'optimize', element: <KeepQueryRedirect to="../plans" /> },
                    { path: 'compare', element: <ResultsRedirect /> },
                    { path: 'simulate', element: <SimulateRedirect /> },
                    { path: 'decision', element: <DecisionEndpointPage /> },
                    { path: 'reports', element: <ReportsRedirect /> },
                  ],
                },
                { path: '/results', element: <ResultsPage /> },
                { path: '/reports', element: <ReportsPage /> },
                { path: '/simulation', element: <KeepQueryRedirect to="/simulation/results" /> },
                { path: '/simulation/results', element: <QueueSimulationPage page="results" /> },
                { path: '/simulation/replay', element: <QueueSimulationPage page="replay" /> },
                { path: '/simulation/checks', element: <QueueSimulationPage page="checks" /> },
                { path: '/tools/calculator', element: <QuickCalculatorPage /> },
                ...(tokenBalanceVisible ? [{ path: '/tokens', element: <TokenBalancePage /> }] : []),
                { path: '/settings', element: <Navigate to="/settings/account" replace /> },
                ...settingsSections.filter((section) => section !== 'users').map((section) => ({
                  path: `/settings/${section}`, element: <SettingsPage section={section} />,
                })),
                {
                  path: '/settings/users',
                  element: <RequireRole role="admin" />,
                  children: [
                    { index: true, element: <SettingsPage section="users" /> },
                    ...(tokenBalanceVisible ? [{
                      path: ':accountId/tokens',
                      element: ownerTokenGrantsVisible ? <OwnerTokenGrantPage /> : <AdminTokensPage />,
                    }] : []),
                  ],
                },
                // Compatibility redirects (spec §5). /settings/users keeps the admin-only check.
                { path: '/dashboard', element: <Navigate to="/analyses" replace /> },
                { path: '/datasets', element: <Navigate to="/settings/files" replace /> },
                { path: '/analysis', element: <Navigate to="/tools/calculator" replace /> },
                { path: '/account', element: <Navigate to="/settings/account" replace /> },
                { path: '/admin', element: <Navigate to="/settings/users" replace /> },
              ],
            },
          ],
        },
      ],
    },
  ])
}

export const router = createAppRouter()
