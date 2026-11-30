// Workflow steps in order (spec 2026-10-09 §4). Analysis results lives at /results (U6) and
// Queue simulation at /simulation/results (U7a); every other step is a workspace page.
export const analysisWorkflow = [
  ['data', 'nav.data_setup'],
  ['plans', 'nav.suggested_plans'],
  ['results', 'nav.analysis_results'],
  ['simulate', 'nav.queue_simulation'],
  ['decision', 'nav.decision'],
  ['reports', 'nav.reports'],
] as const

export function workflowStepHref(step: string, analysisId: number | string): string {
  if (step === 'results') return `/results?analysis=${analysisId}`
  if (step === 'simulate') return `/simulation/results?analysis=${analysisId}`
  return `/analyses/${analysisId}/${step}`
}

type WorkflowStep = typeof analysisWorkflow[number][0]

export type WorkflowRoute = { step: WorkflowStep; analysisId: number | null } | 'redirect' | null

/** Presentation classification. Redirect-only routes are transparent to a step entrance. */
export function workflowRoute(pathname: string, search: string): WorkflowRoute {
  const path = pathname.toLowerCase().replace(/\/+$/, '')
  const workspace = /^\/analyses\/([^/]+)(?:\/([^/]+))?$/.exec(path)
  const workspaceStep = workspace?.[2]
  if (path === '/simulation' || (workspace && path !== '/analyses/new' && (
    !workspaceStep || ['setup', 'optimize', 'current', 'compare', 'simulate', 'reports'].includes(workspaceStep)
  ))) return 'redirect'

  let step: WorkflowStep
  if (workspaceStep === 'data' || workspaceStep === 'plans' || workspaceStep === 'decision') step = workspaceStep
  else if (path === '/results') step = 'results'
  else if (path === '/reports') step = 'reports'
  else if (/^\/simulation\/(results|replay|checks)$/.test(path)) step = 'simulate'
  else return null

  const id = Number(workspace?.[1] ?? new URLSearchParams(search).get('analysis'))
  return { step, analysisId: Number.isInteger(id) && id > 0 ? id : null }
}
