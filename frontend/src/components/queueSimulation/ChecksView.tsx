import { headingText } from '../../lib/headingText'
import simulationDefaults from '../../api/simulation-defaults.json'
import { useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { SELECTED_LOAD_METHOD_V1, type SelectedDecision, type SelectedValidationQueue, type SimMcOut, type SimValidateOut } from '../../api/types'
import {
  createWorkflowDecision,
  hasUnconfirmedDecision,
  runSelectedDecision,
  runSelectedMc,
  runSelectedValidation,
  runWorkflowMc,
  runWorkflowMcCurrent,
  runWorkflowValidation,
  runWorkflowValidationCurrent,
  workflowDecisionCreditContext,
  type CheckVerdict,
  type FullDayPeriod,
} from '../../api/workflow'
import { fmt, fmtDecimal, fmtPct, fmtPctDecimal } from '../../lib/format'
import { localCreditsEnabled } from '../../lib/creditProtocol'
import {
  MC_MAX_TRIALS,
  decisionStatusLabel,
  isSelectedDecision,
  isSelectedMcResult,
  isSelectedValidationResult,
  parseSeed,
  requestError,
  storedNumberDiffers,
  storedSeedDiffers,
  validProbability,
} from '../../lib/simulationEvidence'
import { plainDecision, type PlainDecision } from '../../lib/decisionPlain'
import { ManyVariationsChart, ManyVariationsInfo } from './ManyVariationsChart'
import { CheckCountStrip } from './CheckCountStrip'
import { CheckMethodDetails } from './CheckMethodDetails'
import { showSelectedRawPassGuidance } from '../../lib/selectedRawPassGuidance'
import { mcRangeText } from '../../lib/manyVariations'
import { DecisionDetailsDialog } from './DecisionDetailsDialog'
import { suggestedRun, type RunChoice, type SimulationContext } from './simulationContext'

type Status = 'done' | 'not_run' | 'pass' | 'fail' | 'insufficient'

/**
 * Keeps the ⓘ OUTSIDE the <summary> (a button inside a summary is a nested interactive control, review
 * K-UC-9) while it still shows next to the heading: an empty slot in the summary keeps its place, and the ⓘ
 * is laid over that slot. Re-placed when the card resizes (the summary wraps on narrow screens).
 */
function useInfoOverSlot(enabled: boolean) {
  const frame = useRef<HTMLDivElement>(null)
  const slot = useRef<HTMLSpanElement>(null)
  const [place, setPlace] = useState<{ left: number; top: number } | null>(null)
  useLayoutEffect(() => {
    if (!enabled) return
    const measure = () => {
      if (!frame.current || !slot.current) return
      const outer = frame.current.getBoundingClientRect()
      const inner = slot.current.getBoundingClientRect()
      setPlace((before) => (before && before.left === inner.left - outer.left && before.top === inner.top - outer.top ? before
        : { left: inner.left - outer.left, top: inner.top - outer.top }))
    }
    measure()
    if (typeof ResizeObserver === 'undefined' || !frame.current) return
    const observer = new ResizeObserver(measure)
    observer.observe(frame.current)
    return () => observer.disconnect()
  }, [enabled])
  return { frame, slot, place }
}

/** `reason` is null when no reason sentence applies (owner OQ-2: a selected-load FAIL whose raw run passed). */
type CheckFailure = { time: string; queue?: string | null; reason: string | null }

function CheckOutcome({ status, failures = [] }: { status: Status; failures?: CheckFailure[] }) {
  const { t } = useTranslation()
  if (status === 'not_run') return null
  if (status === 'pass') return <div role="status" className="alert alert-ok">{t('simulation.passed')}</div>
  if (status === 'insufficient') return <div role="status" className="alert alert-warn">{t('simulation.sep_validation_insufficient')}</div>
  return (
    <div role="alert" className="alert alert-error" data-testid="validation-failure">
      <strong>{t('simulation.sep_validation_fail')}</strong>
      {failures.length === 0 ? <p>{t('simulation.failure_reason_unavailable')}</p> : (
        <ul>{failures.map(({ time, queue, reason }) => <li key={JSON.stringify([time, queue])}>
          <strong>{time}{queue && <> · {queue}</>}</strong>{reason !== null && <>{' — '}{reason}</>}
        </li>)}</ul>
      )}
    </div>
  )
}

function CheckLine({ name, required, status, info, children }: { name: string; required: boolean; status: Status; info?: ReactNode; children?: ReactNode }) {
  const { t } = useTranslation()
  const { frame, slot, place } = useInfoOverSlot(Boolean(info))
  const badge = status === 'pass' || status === 'done' ? 'badge-ok' : status === 'fail' ? 'badge-bad' : status === 'insufficient' ? 'badge-warn' : 'badge-neutral'
  const details = (
    <details className="card check-line">
      <summary>
        <strong lang="en">{name}</strong>
        {/* The explanation shows next to the heading but lives outside the summary, so using it never opens or closes the check (spec 2026-10-29 §8.1). */}
        {info && <span ref={slot} className="check-line-info-slot" aria-hidden="true" />}
        <span className="badge badge-neutral">{t(required ? 'simulation.check_required' : 'simulation.check_optional')}</span>
        <span className={`badge ${badge}`}>{t(`simulation.check_status_${status}`)}</span>
        <span className="form-hint">{t('simulation.check_details')}</span>
      </summary>
      {children}
    </details>
  )
  if (!info) return details
  return (
    <div ref={frame} className="check-line-frame">
      {details}
      <span className="check-line-info" data-testid="check-line-info" style={place ? { left: place.left, top: place.top } : undefined}>{info}</span>
    </div>
  )
}

/** The plain answer to "Should we use this plan?" (spec §7.9), built only from the stored Decision's fields. */
function PlainAnswer({ plain }: { plain: PlainDecision | null }) {
  const { t } = useTranslation()
  return plain ? <strong data-testid="decision-plain">{t(plain.key, plain.params)}</strong> : null
}

function knownDecisionStatus(status: unknown): boolean {
  return status === 'adopt' || status === 'conditional' || status === 'revise' || status === 'insufficient_evidence'
}

/** A nullable status can still carry a saved explanation, but cannot name an outcome. */
function hasSeparateDecisionDetails(value: unknown): value is SelectedDecision {
  if (isSelectedDecision(value)) return true
  return typeof value === 'object' && value !== null && 'provenance' in value && value.provenance === 'SELECTED'
    && 'status' in value && value.status === null && 'rationale' in value && Array.isArray(value.rationale)
}

function DecisionExplanation({ status, saved, disabled, children }: { status: string | null; saved: boolean; disabled: boolean; children: ReactNode }) {
  const { t } = useTranslation()
  return saved && status !== null ? <DecisionDetailsDialog label={t(`decision.status.${status}`)} disabled={disabled}>{children}</DecisionDetailsDialog>
    : <details className="decision-details"><summary>{t('decision.plain.details')}</summary>{children}</details>
}

function PrecisionBadge({ level }: { level: SimMcOut['failure_rate_precision'] }) {
  if (!level) return <span className="badge badge-neutral">—</span>
  const style = level === 'high' ? 'badge-ok' : level === 'moderate' ? 'badge-warn' : 'badge-bad'
  return <span className={`badge ${style}`}>{level}</span>
}

function useMcSettings(planTarget: number | null, defaultSeed: string) {
  const [trials, setTrials] = useState(String(simulationDefaults.num_trials))
  const [threshold, setThreshold] = useState(String(planTarget ?? simulationDefaults.failure_threshold))
  const [cap, setCap] = useState(String(simulationDefaults.failure_rate_cap))
  const [seed, setSeed] = useState(defaultSeed)
  return { trials, setTrials, threshold, setThreshold, cap, setCap, seed, setSeed }
}

type McSettings = ReturnType<typeof useMcSettings>

function McFields({ settings, planTarget, idPrefix }: { settings: McSettings; planTarget: number | null; idPrefix: string }) {
  const { t } = useTranslation()
  return (
    <div className="form-row">
      <div className="form-field"><label htmlFor={`${idPrefix}-trials`}>{t('simulation.trials')}</label><input id={`${idPrefix}-trials`} type="number" value={settings.trials} onChange={(e) => settings.setTrials(e.target.value)} /><span className="form-hint">{t('simulation.default_value', { value: simulationDefaults.num_trials })}</span></div>
      <div className="form-field"><label htmlFor={`${idPrefix}-threshold`}>{planTarget !== null ? t('simulation.sep_mc_threshold_plan', { target: planTarget }) : t('simulation.threshold')}</label><input id={`${idPrefix}-threshold`} type="number" step="any" value={settings.threshold} onChange={(e) => settings.setThreshold(e.target.value)} /></div>
      <div className="form-field"><label htmlFor={`${idPrefix}-cap`}>{t('simulation.failure_rate_cap')}</label><input id={`${idPrefix}-cap`} type="number" step="any" value={settings.cap} onChange={(e) => settings.setCap(e.target.value)} /><span className="form-hint">{t('simulation.default_value', { value: simulationDefaults.failure_rate_cap })}</span></div>
      <div className="form-field"><label htmlFor={`${idPrefix}-seed`}>{t('simulation.seed')}</label><input id={`${idPrefix}-seed`} type="number" step={1} value={settings.seed} onChange={(e) => settings.setSeed(e.target.value)} /></div>
    </div>
  )
}

function mcError(settings: McSettings, t: (key: string, options?: Record<string, string>) => string): string | null {
  const trials = Number(settings.trials)
  if (!Number.isInteger(trials) || trials < 1 || trials > MC_MAX_TRIALS) return t('simulation.trials_range_error', { max: String(MC_MAX_TRIALS) })
  if (!validProbability(Number(settings.threshold))) return t('simulation.threshold_range_error')
  if (!validProbability(Number(settings.cap))) return t('simulation.cap_range_error')
  return null
}

/** The stored Many variations rows as a table (the chart's table alternative); percentages use the decimal rule (B8). */
function McTable({ rows }: { rows: SimMcOut[] }) {
  const { t } = useTranslation()
  const showLine = rows.some((row) => typeof row.queue_id === 'string' && row.queue_id.trim() !== '')
  return (
    <div className="table-scroll" role="region" aria-label={t('simulation.mc_table_caption')} tabIndex={0}>
      <table><caption className="sr-only">{t('simulation.mc_table_caption')}</caption><thead><tr><th scope="col">{t('common.time')}</th>{showLine && <th scope="col">{t('analyses.service_line')}</th>}<th scope="col">{t('simulation.status')}</th><th scope="col">{t('simulation.rho_mean')}</th><th scope="col">{t('simulation.rho_p95_label')}</th><th scope="col">{t('simulation.failure_rate')}</th><th scope="col">{t('simulation.failure_rate_ci')}</th><th scope="col">{t('simulation.precision')}</th></tr></thead>
        <tbody>{rows.map((row, index) => <tr key={`${row.time}-${typeof row.queue_id === 'string' ? row.queue_id : ''}-${index}`}><th scope="row">{row.time}</th>{showLine && <td>{typeof row.queue_id === 'string' && row.queue_id.trim() !== '' ? row.queue_id : '—'}</td>}<td><span className={`badge ${row.status === 'PASS' ? 'badge-ok' : 'badge-bad'}`}>{row.status}</span></td><td>{fmtDecimal(row.rho_mean)}</td><td>{fmtDecimal(row.rho_p95)}</td><td>{fmtPctDecimal(row.failure_rate)}</td><td>{mcRangeText(row) ?? '—'}</td><td><PrecisionBadge level={row.failure_rate_precision} /></td></tr>)}</tbody>
      </table>
    </div>
  )
}

/** The raw Many variations verdict of a stored row; legacy rows (no `raw_mc_verdict`) recorded it as `validation_verdict`. */
function rawMcVerdict(queue: SelectedValidationQueue): string | null {
  return queue.raw_mc_verdict !== undefined ? queue.raw_mc_verdict : queue.validation_verdict
}

/** Separate-lines plan: Many variations → Results check → Decision (three existing requests). */
function SeparatePlanChecks({ context }: { context: SimulationContext }) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const { analysisId, planTarget, workflow } = context
  const scenario = context.scenario!
  const settings = useMcSettings(planTarget, '42')
  const [error, setError] = useState<string | null>(null)
  const refresh = () => queryClient.invalidateQueries({ queryKey: ['workflow', analysisId] })
  // Left at the plan target, the threshold is omitted so the backend applies (and records) the plan target.
  const thresholdIsPlanTarget = planTarget !== null && Number(settings.threshold) === planTarget
  const thresholdBelowTarget = planTarget !== null && settings.threshold.trim() !== '' && Number.isFinite(Number(settings.threshold)) && Number(settings.threshold) < planTarget
  const onError = (err: unknown) => setError(requestError(err, t('errors.server')))
  const mcRun = useMutation({
    mutationFn: () => runSelectedMc(analysisId, {
      num_trials: Number(settings.trials),
      ...(thresholdIsPlanTarget ? {} : { failure_threshold: Number(settings.threshold) }),
      failure_rate_cap: Number(settings.cap),
      seed: parseSeed(settings.seed),
    }),
    onSuccess: refresh,
    onError,
  })
  const validationRun = useMutation({ mutationFn: () => runSelectedValidation(analysisId), onSuccess: refresh, onError })
  const creditContext = localCreditsEnabled ? workflowDecisionCreditContext(workflow, settings) : undefined
  const decisionRun = useMutation({
    mutationFn: () => creditContext === undefined
      ? runSelectedDecision(analysisId)
      : runSelectedDecision(analysisId, creditContext),
    onSuccess: refresh,
    onError,
  })
  const hasDes = suggestedRun(context)?.kind === 'separate'
  const mcEvidence = mcRun.data?.evidence ?? workflow.mc ?? null
  const mcResult = mcEvidence && isSelectedMcResult(mcEvidence.result) && mcEvidence.result.scenario_id === scenario.id ? mcEvidence.result : null
  const validationEvidence = validationRun.data?.evidence ?? workflow.validation ?? null
  const validationResult = validationEvidence && isSelectedValidationResult(validationEvidence.result) && validationEvidence.result.scenario_id === scenario.id ? validationEvidence.result : null
  const decisionEvidence = decisionRun.data?.evidence ?? workflow.decision ?? null
  const persisted = decisionEvidence && hasSeparateDecisionDetails(decisionEvidence.result) && decisionEvidence.result.scenario_id === scenario.id ? decisionEvidence.result : null
  const fresh = decisionRun.data && hasSeparateDecisionDetails(decisionRun.data.decision) && decisionRun.data.decision.scenario_id === scenario.id ? decisionRun.data.decision : null
  const candidate = fresh ?? persisted
  const decision = error || workflow.decision_stale ? null : candidate
  const savedDecision = decision && knownDecisionStatus(decision.status) && (fresh ? decisionRun.data?.persisted === true : persisted !== null)
  const staleDecision = workflow.decision_stale
  const running = mcRun.isPending || validationRun.isPending || decisionRun.isPending

  async function checkPlan() {
    const problem = mcError(settings, t)
    if (problem) return setError(problem)
    setError(null)
    try {
      if (creditContext === undefined || !await hasUnconfirmedDecision(analysisId, true, creditContext)) {
        await mcRun.mutateAsync()
        await validationRun.mutateAsync()
      }
      await decisionRun.mutateAsync()
    } catch {
      // Each step reports its own error; later steps do not run.
    }
  }

  const validationStatus: Status = validationResult ? (validationResult.verdict.status === 'pass' ? 'pass' : validationResult.verdict.status === 'fail' ? 'fail' : 'insufficient') : 'not_run'
  // SEED-001: v1 evidence records the selected-load method; legacy evidence keeps its original wording.
  const loadAssessed = decision?.selected_load_method === SELECTED_LOAD_METHOD_V1
  // The missing-DES/MC hint is for truly missing raw evidence, not a completed but inconclusive v1 assessment.
  // A stored validation row records an unsupported or errored Many variations row only as 'inadequate', so read
  // that row's own status from the exact MC job this Results check used (never from a later run).
  const checkedMcRows = mcEvidence && mcResult && validationResult && mcEvidence.id === validationResult.mc_job_id ? mcResult.results : []
  // Owner 2026-11-26: the guidance reads only the Many variations job this decision cites (evidence_ids.mc).
  const decisionMcRows = decision && mcEvidence && mcResult && decision.evidence_ids?.mc === mcEvidence.id ? mcResult.results : []
  const rawPassGuidance = decision !== null && showSelectedRawPassGuidance({ status: decision.status, mcRows: decisionMcRows, loadUncertainty: decision.load_uncertainty })
  const mcRowUnavailable = (time: string, queueId: string | null) => checkedMcRows.some((row) => row.time === time
    && (row.queue_id ?? null) === queueId && (row.simulation_supported === false || row.status === 'ERROR' || Boolean(row.error)))
  const validationEvidenceMissing = validationResult !== null && (validationResult.selected_load_method !== SELECTED_LOAD_METHOD_V1
    || validationResult.periods.some((period) => period.des_ok === false || period.queues.some((queue) => queue.raw_mc_verdict === 'missing'
      || mcRowUnavailable(period.time, queue.queue_id))))
  return (
    <div className="page-stack">
      <section className="card" aria-labelledby="decision-title">
        <h2 lang="en" id="decision-title" className="section-title">{headingText(t, 'decision.plain.heading')}</h2>
        <p className="form-hint">{t('simulation.sep_selected_plan')}: {scenario.name}</p>
        {/* Phase E (owner O-E1): the recorded counts of this plan's Results check, shown exactly as stored. */}
        {validationResult && <>
          <CheckCountStrip total={validationResult.verdict.total} passed={validationResult.load_uncertainty?.pass_count}
            failed={validationResult.load_uncertainty?.fail_count} insufficient={validationResult.load_uncertainty?.insufficient_count} />
          <CheckMethodDetails rows={checkedMcRows} planTarget={planTarget} />
        </>}
        {decision ? (
          <div>
            <div role={decision.status === 'revise' || decision.status === 'insufficient_evidence' ? 'alert' : 'status'} className={`alert ${decision.status === 'revise' ? 'alert-error' : decision.status === 'adopt' ? 'alert-ok' : 'alert-warn'}`}>
              <PlainAnswer plain={plainDecision({ status: decision.status, separate: true, failedPeriods: decision.failed_periods,
                failedCount: decision.facts?.failed_checks, totalCount: decision.facts?.validation_checks,
                missing: decision.missing_evidence, inadequatePeriods: decision.inadequate_periods })} />
              {knownDecisionStatus(decision.status) && <>{' '}<span className="badge badge-neutral">{decisionStatusLabel(decision.status, t)}</span></>}
            </div>
            {rawPassGuidance && <p className="alert alert-info" data-testid="selected-raw-pass-guidance">{t('decision.plain.selected_insufficient_raw_pass')}</p>}
            <p className="alert alert-warn" data-testid="selected-decision-scope">
              {loadAssessed ? t('decision.plain.selected_load_assessment_notice') : <>
                <strong>{t('decision.plain.selected_scope_label')}</strong>{' '}{t('decision.plain.selected_scope_body')}
              </>}
            </p>
            <DecisionExplanation status={decision.status} saved={Boolean(savedDecision)} disabled={running}>
            <p>{t('decision.plain.selected_scope_details')}</p>
            {decision.headline && <p className="decision-headline">{decision.headline}</p>}
            {decision.recommendation && <p>{decision.recommendation}</p>}
            <h3 lang="en" className="section-title">{headingText(t, 'simulation.sep_decision_rationale')}</h3>
            <ul>{decision.rationale.map((line, index) => <li key={index}>{line}</li>)}</ul>
            <h3 lang="en" className="section-title">{headingText(t, 'simulation.sep_decision_evidence')}</h3>
            <div className="table-scroll" role="region" aria-label={t('simulation.sep_decision_evidence')} tabIndex={0}>
              <table><tbody>
                <tr><th scope="row">{t('simulation.sep_lane')} Δ</th><td>{decision.facts?.lane_delta === null || decision.facts?.lane_delta === undefined ? '—' : String(decision.facts.lane_delta)}</td></tr>
                <tr><th scope="row">{t('compare.sep_row_target')}</th><td>{decision.facts?.selected_target === null || decision.facts?.selected_target === undefined ? '—' : fmtPctDecimal(decision.facts.selected_target)}</td></tr>
                <tr><th scope="row">{t('simulation.sep_failed_checks')}</th><td>{decision.facts?.failed_checks == null || decision.facts?.validation_checks == null ? '—' : t('decision.plain.count', { failed: decision.facts.failed_checks, total: decision.facts.validation_checks })}</td></tr>
              </tbody></table>
            </div>
            {decision.failed_periods.length > 0 && (
              <div><h3 lang="en" className="section-title">{headingText(t, 'simulation.sep_decision_periods')}</h3><ul>{decision.failed_periods.map((time) => <li key={time}>{time}</li>)}</ul></div>
            )}
            </DecisionExplanation>
          </div>
        ) : staleDecision ? (
          <div className="alert alert-warn" role="status"><PlainAnswer plain={plainDecision({ status: null, stale: true, separate: true })} /></div>
        ) : error ? null : <p>{t('simulation.no_decision_yet')}</p>}
        <button type="button" className={savedDecision ? 'btn-secondary' : 'btn-primary'} onClick={() => void checkPlan()} disabled={running || !hasDes}>
          {running ? t('common.loading') : t('simulation.check_the_plan')}
        </button>
        {!hasDes && <p className="form-hint">{t('simulation.sep_need_des')}</p>}
        {error && <div role="alert" className="alert alert-error">{error}</div>}
      </section>

      <CheckLine name={headingText(t, 'simulation.check_variations')} required status={mcResult ? 'done' : 'not_run'} info={mcResult ? <ManyVariationsInfo rows={mcResult.results} /> : undefined}>
        <p className="form-hint">{t('simulation.sep_mc_measured')} {t('simulation.variations_label')}</p>
        {thresholdBelowTarget && <div role="status" className="alert alert-warn">{t('simulation.sep_mc_threshold_below_target')}</div>}
        <McFields settings={settings} planTarget={planTarget} idPrefix="sel-mc" />
        <button type="button" className="btn-secondary" disabled={running || !hasDes} onClick={() => { const problem = mcError(settings, t); if (problem) { setError(problem); return } setError(null); mcRun.mutate() }}>{t('simulation.sep_run_mc')}</button>
        {mcResult && (
          <ManyVariationsChart rows={mcResult.results} separate run="plan" planTarget={planTarget} seed={mcEvidence?.params.seed}>
            <div className="table-scroll" role="region" aria-label={t('simulation.tabs.mc')} tabIndex={0}>
              <table>
                <thead><tr><th scope="col">{t('common.time')}</th><th scope="col">{t('simulation.sep_lane')}</th><th scope="col">λ</th><th scope="col">ρ</th><th scope="col">Wq (min)</th><th scope="col">{t('simulation.sep_mc_failure')}</th></tr></thead>
                <tbody>{mcResult.results.map((row, index) => (
                  <tr key={`${row.time}-${row.queue_id ?? index}`}><th scope="row">{row.time}</th><td>{row.queue_id ?? '—'}</td><td>{fmt(row.lambda)}</td><td>{fmtDecimal(row.rho_mean)}</td><td>{fmt(row.Wq_mean === null ? null : row.Wq_mean * 60)}</td><td>{fmtPctDecimal(row.failure_rate)}</td></tr>
                ))}</tbody>
              </table>
            </div>
          </ManyVariationsChart>
        )}
      </CheckLine>

      <CheckLine name={headingText(t, 'simulation.check_results')} required status={validationStatus}>
        <button type="button" className="btn-secondary" disabled={running || !hasDes || mcResult === null} onClick={() => { setError(null); validationRun.mutate() }}>{t('simulation.sep_run_validation')}</button>
        {(!hasDes || mcResult === null) && <p className="form-hint">{t('simulation.sep_need_validation_evidence')}</p>}
        {validationResult && (
          <>
            <div className="table-scroll" role="region" aria-label={t('simulation.sep_validation_title')} tabIndex={0}>
              <table>
                <thead><tr><th scope="col">{t('common.time')}</th><th scope="col">{t('optimize.sep_col_lanes')}</th><th scope="col">{t('simulation.sep_col_des')}</th><th scope="col">{t('simulation.sep_col_mc')}</th><th scope="col">{t('simulation.sep_col_validation')}</th></tr></thead>
                <tbody>{validationResult.periods.map((period) => (
                  <tr key={period.time}>
                    <th scope="row">{period.time}</th><td>{period.active_queue_ids.length}</td><td>{period.des_ok ? '✓' : t('simulation.sep_des_incomplete')}</td>
                    <td>{period.queues.length === 0 ? '—' : period.queues.every((q) => rawMcVerdict(q) === 'pass') ? '✓' : period.queues.some((q) => rawMcVerdict(q) === 'fail') ? 'FAIL' : '—'}</td>
                    <td>{period.status === 'pass' ? '✓' : period.status === 'fail' ? 'FAIL' : period.status === 'insufficient' ? t('simulation.verdict.insufficient') : '—'}</td>
                  </tr>
                ))}</tbody>
              </table>
            </div>
            {validationResult.periods.map((period) => (
              <details key={period.time}>
                <summary>{t('compare.sep_candidate_detail')} · {period.time}</summary>
                <div className="table-scroll" role="region" aria-label={`${t('compare.sep_candidate_detail')} · ${period.time}`} tabIndex={0}>
                  <table>
                    <thead><tr><th scope="col">{t('simulation.sep_lane')}</th><th scope="col">ρ</th><th scope="col">Wq (min)</th><th scope="col">{t('simulation.sep_mc_failure')}</th><th scope="col">{t('simulation.sep_col_validation')}</th></tr></thead>
                    <tbody>{period.queues.map((queue) => (
                      <tr key={String(queue.queue_id)}>
                        <th scope="row">{queue.queue_id ?? '—'}</th><td>{fmtDecimal(queue.rho_sim)}</td><td>{fmt(queue.Wq_sim === null || queue.Wq_sim === undefined ? null : queue.Wq_sim * 60)}</td>
                        <td>{queue.mc_failure_rate === null || queue.mc_failure_rate === undefined ? '—' : fmt(queue.mc_failure_rate)}</td><td>{queue.validation_verdict === 'pass' ? '✓' : queue.validation_verdict === 'fail' ? 'FAIL' : queue.validation_verdict === 'inadequate' ? t('simulation.verdict.insufficient') : '—'}</td>
                      </tr>
                    ))}</tbody>
                  </table>
                </div>
              </details>
            ))}
            {validationStatus === 'insufficient' && validationEvidenceMissing && <p className="form-hint">{t('simulation.sep_validation_missing_reason')}</p>}
            <CheckOutcome status={validationStatus} failures={validationResult.verdict.failed.map((item) => {
              const [time, queue] = Array.isArray(item) ? item : [item.time, item.queue_id]
              const row = validationResult.periods.find((period) => period.time === time)?.queues.find((candidate) => candidate.queue_id === queue)
              // OQ-2 (owner): a selected-load FAIL whose raw run passed did not exceed the cap; show time and lane only.
              if (row?.raw_mc_verdict === 'pass') return { time, queue, reason: null }
              const cap = row?.failure_rate_cap ?? validationResult.failure_rate_cap
              return { time, queue, reason: cap != null && Number.isFinite(cap)
                ? t('simulation.failure_over_cap', { cap: fmtPct(cap) }) : t('simulation.failure_over_limit') }
            })} />
          </>
        )}
      </CheckLine>

    </div>
  )
}

/** The legacy shared path: Results check → Decision; Many variations stays optional. */
function LegacyPlanChecks({ context }: { context: SimulationContext }) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const { analysisId, planTarget, workflow } = context
  const settings = useMcSettings(planTarget, '')
  // Spec 2026-10-29: as for separate plans, a threshold left at the plan target is omitted so the
  // server applies and records the plan target.
  const thresholdIsPlanTarget = planTarget !== null && Number(settings.threshold) === planTarget
  const [validationHours, setValidationHours] = useState('24')
  const [validationTrials, setValidationTrials] = useState('10000')
  const [validationSeed, setValidationSeed] = useState('')
  const [error, setError] = useState<string | null>(null)
  const refresh = () => Promise.all([
    queryClient.invalidateQueries({ queryKey: ['workflow', analysisId] }),
    workflow.arrival_allowance_minutes
      ? queryClient.resetQueries({ queryKey: ['report-preview', analysisId, 'full'] })
      : undefined,
  ])
  const onError = (err: unknown) => setError(requestError(err, t('errors.server')))
  const mcRun = useMutation({
    mutationFn: () => runWorkflowMc(analysisId, {
      num_trials: Number(settings.trials),
      ...(thresholdIsPlanTarget ? {} : { failure_threshold: Number(settings.threshold) }),
      failure_rate_cap: Number(settings.cap),
      seed: parseSeed(settings.seed),
    }),
    onSuccess: refresh,
    onError,
  })
  const validationRun = useMutation({
    mutationFn: () => runWorkflowValidation(analysisId, {
      des_sim_hours: Number(validationHours), mc_trials: Number(validationTrials), mc_failure_threshold: Number(settings.threshold),
      mc_failure_rate_cap: Number(settings.cap), seed: parseSeed(validationSeed),
    }),
    onSuccess: refresh,
    onError,
  })
  const fullDay = workflow.decision_basis === 'full_day_run'
  const creditContext = localCreditsEnabled
    ? workflowDecisionCreditContext(workflow, fullDay
      ? settings
      : [validationHours, validationTrials, validationSeed, settings.threshold, settings.cap])
    : undefined
  const decisionRun = useMutation({
    mutationFn: () => creditContext === undefined
      ? createWorkflowDecision(analysisId)
      : createWorkflowDecision(analysisId, creditContext),
    onSuccess: refresh,
    onError,
  })
  const mcRows = mcRun.data?.evidence.result.results ?? workflow.mc?.result.results ?? []
  const mcSeed = (mcRun.data?.evidence ?? workflow.mc)?.params.seed
  const validationEvidence = validationRun.data?.evidence ?? workflow.validation
  const validationRows = validationEvidence?.result.results ?? []
  const savedCapValue = validationEvidence?.params.mc_failure_rate_cap
  const savedCap = typeof savedCapValue === 'number' && validProbability(savedCapValue) ? savedCapValue : null
  const settingsChanged = Boolean(validationEvidence) && (
    storedNumberDiffers(validationHours, validationEvidence?.params.des_sim_hours)
    || storedNumberDiffers(validationTrials, validationEvidence?.params.mc_trials)
    || storedNumberDiffers(settings.threshold, validationEvidence?.params.mc_failure_threshold)
    || storedNumberDiffers(settings.cap, validationEvidence?.params.mc_failure_rate_cap)
    || storedSeedDiffers(validationSeed, validationEvidence?.params.seed)
  )
  // K-SAI-2 (owner 2026-11-10): a period passes only as the server's Decision counts it (workflow.py
  // row_passes); every other period is a FAIL, with "not enough evidence" when its check could not finish.
  const periodPasses = (row: SimValidateOut, cap: number) => row.simulation_supported === true
    && !row.validation_reason && !['ERROR', 'Critical', 'Unstable'].includes(row.sim_status)
    && typeof row.mc_failure_rate === 'number' && Number.isFinite(row.mc_failure_rate) && row.mc_failure_rate >= 0
    && row.mc_failure_rate <= cap && row.mc_failure_rate_adequate === true
  const failures: CheckFailure[] = []
  if (savedCap !== null) {
    for (const row of validationRows) {
      if (periodPasses(row, savedCap)) continue
      const reasons: string[] = []
      if (row.sim_status === 'Critical' || row.sim_status === 'Unstable') {
        reasons.push(t('simulation.failure_workload', {
          level: t(row.sim_status === 'Critical' ? 'results.level.critical' : 'results.level.unstable'),
        }))
      }
      const measured = typeof row.mc_failure_rate === 'number' && Number.isFinite(row.mc_failure_rate) && row.mc_failure_rate >= 0
      if (row.mc_failure_rate_adequate === true && measured && row.mc_failure_rate > savedCap) {
        reasons.push(t('simulation.failure_over_cap', { cap: fmtPct(savedCap) }))
      }
      if (row.simulation_supported !== true || row.validation_reason || row.sim_status === 'ERROR'
        || row.mc_failure_rate_adequate !== true || !measured) {
        reasons.push([t('decision.status.insufficient_evidence'), row.validation_reason].filter(Boolean).join(': '))
      }
      failures.push({ time: row.time, reason: reasons.join(' ') || t('simulation.failure_reason_unavailable') })
    }
  }
  const validationStatus: Status = validationRows.length === 0 ? 'not_run'
    : failures.length > 0 ? 'fail'
      : savedCap !== null ? 'pass' : 'insufficient'
  const fresh = decisionRun.data?.decision
  const persisted = workflow.decision?.result
  const candidate = fresh ?? persisted ?? null
  const decision = error || workflow.decision_stale || (candidate?.scenario_id != null && candidate.scenario_id !== context.scenario?.id) ? null : candidate
  const savedDecision = decision && knownDecisionStatus(decision.status) && (fresh ? decisionRun.data?.persisted === true : persisted !== undefined)
  const staleDecision = workflow.decision_stale
  const running = mcRun.isPending || validationRun.isPending || decisionRun.isPending
  // OD-UX-13 "Full-day run first": the server names the basis a new Decision will use.
  const needsSuggestedRun = fullDay && workflow.full_day_run_id === null
  const usedRun = decision?.basis === 'full_day_run' ? decision.facts?.full_day_run ?? null : null
  const checkedPeriods = fullDay && savedDecision && decision.basis === 'full_day_run' && decision.scenario_id === context.scenario?.id
    ? decision.facts?.periods ?? [] : []
  const dayFailures = checkedPeriods.filter((period) => period.verdict === 'fail').map((period) => {
    const reasons = []
    if (period.day_run === 'fail') {
      reasons.push(period.target_utilization == null ? t('simulation.failure_workload_over_target')
        : t('simulation.failure_workload_over_saved_target', { target: fmtPct(period.target_utilization) }))
    }
    if (period.variations === 'fail') {
      reasons.push(period.variations_failure_cap == null ? t('simulation.failure_over_limit')
        : t('simulation.failure_over_cap', { cap: fmtPct(period.variations_failure_cap) }))
    }
    return { time: period.time, reason: reasons.join(' ') || t('simulation.failure_reason_unavailable') }
  })
  const dayCheckStatus: Status = dayFailures.length > 0 ? 'fail'
    : checkedPeriods.length > 0 && checkedPeriods.every((period) => period.verdict === 'pass') ? 'pass'
      : savedDecision && decision.basis === 'full_day_run' ? 'insufficient' : 'not_run'

  function validationProblem(): string | null {
    const trials = Number(validationTrials)
    const hours = Number(validationHours)
    if (!Number.isInteger(trials) || trials < 1 || trials > MC_MAX_TRIALS) return t('simulation.trials_range_error', { max: String(MC_MAX_TRIALS) })
    if (!Number.isFinite(hours) || hours <= 0 || hours > 168) return t('simulation.hours_range_error')
    if (!validProbability(Number(settings.threshold))) return t('simulation.threshold_range_error')
    if (!validProbability(Number(settings.cap))) return t('simulation.cap_range_error')
    return null
  }

  async function checkPlan() {
    if (needsSuggestedRun) return
    const problem = fullDay ? mcError(settings, t) : validationProblem()
    if (problem) return setError(problem)
    setError(null)
    try {
      if (creditContext === undefined || !await hasUnconfirmedDecision(analysisId, false, creditContext)) {
        if (fullDay) await mcRun.mutateAsync()
        else await validationRun.mutateAsync()
      }
      await decisionRun.mutateAsync()
    } catch {
      // The failing step shows its error.
    }
  }

  return (
    <div className="page-stack">
      <section className="card" aria-labelledby="legacy-decision-title">
        <h2 lang="en" id="legacy-decision-title" className="section-title">{headingText(t, 'decision.plain.heading')}</h2>
        {decision ? (
          <div className={`alert ${decision.status === 'revise' ? 'alert-error' : decision.status === 'conditional' || decision.status === 'adopt' ? 'alert-ok' : 'alert-warn'}`} role="status">
            <PlainAnswer plain={plainDecision({ status: decision.status, separate: false, failedPeriods: decision.facts?.failed_periods, failedCount: decision.facts?.failed_intervals, totalCount: decision.facts?.validation_intervals, missing: decision.missing_evidence, inadequatePeriods: decision.facts?.insufficient_periods, todayOverloaded: decision.facts?.today_overloaded_periods })} />
            {knownDecisionStatus(decision.status) && <>{' '}<span className="badge badge-neutral">{t(`decision.status.${decision.status}`)}</span></>}
            {usedRun && <p className="form-hint" data-testid="decision-basis">{t('simulation.basis_full_day', { run: usedRun.id, repeats: usedRun.replications ?? '—', rule: usedRun.closing_policy ? t(`continuous.closing_option_${usedRun.closing_policy}`) : '—' })}</p>}
          </div>
        ) : staleDecision ? (
          <div className="alert alert-warn" role="status"><PlainAnswer plain={plainDecision({ status: null, stale: true, separate: false })} /></div>
        ) : error ? null : <p>{t('simulation.no_decision_yet')}</p>}
        {fullDay && !usedRun && workflow.full_day_run_id != null && <p className="form-hint" data-testid="decision-next-basis">{t('simulation.basis_next_full_day', { run: workflow.full_day_run_id })}</p>}
        {decision?.facts?.periods && decision.facts.periods.length > 0 && <FullDayPeriods periods={decision.facts.periods} />}
        <div className="button-row">
          {decision && <DecisionExplanation status={decision.status} saved={Boolean(savedDecision)} disabled={running}>
            <p>{decision.headline}</p>{decision.recommendation && <p>{decision.recommendation}</p>}
            {decision.rationale.length > 0 && <>
              <h3 lang="en" className="section-title">{headingText(t, 'simulation.sep_decision_rationale')}</h3>
              <ul>{decision.rationale.map((line, index) => <li key={index}>{line}</li>)}</ul>
            </>}
          </DecisionExplanation>}
          {needsSuggestedRun && <p className="form-hint">{t('continuous.arrival_checks_run_first')}</p>}
          {!!workflow.arrival_allowance_minutes && !needsSuggestedRun && <p className="form-hint">{t('continuous.arrival_checks_basis')}</p>}
          <button type="button" className={savedDecision ? 'btn-secondary' : 'btn-primary'} onClick={() => void checkPlan()} disabled={running || needsSuggestedRun}>{running ? t('common.loading') : t('simulation.check_the_plan')}</button>
        </div>
        {error && <div role="alert" className="alert alert-error">{error}</div>}
      </section>
      {fullDay && (
        <CheckLine name={headingText(t, 'simulation.check_results')} required status={dayCheckStatus}>
          {dayCheckStatus === 'not_run' && <p className="form-hint">{t('simulation.full_day_check_first')}</p>}
          <CheckOutcome status={dayCheckStatus} failures={dayFailures} />
        </CheckLine>
      )}
      <CheckLine name={headingText(t, fullDay ? 'simulation.period_result_check' : 'simulation.check_results')} required={!fullDay} status={validationStatus}>
        <p className="form-hint">{t('simulation.validation_saved_scenario')}</p>
        <div className="form-row">
          <div className="form-field"><label htmlFor="validation-hours">{t('simulation.validate_des_hours')}</label><input id="validation-hours" type="number" value={validationHours} onChange={(e) => setValidationHours(e.target.value)} /></div>
          <div className="form-field"><label htmlFor="validation-trials">{t('simulation.trials')}</label><input id="validation-trials" type="number" value={validationTrials} onChange={(e) => setValidationTrials(e.target.value)} /></div>
          <div className="form-field"><label htmlFor="validation-seed">{t('simulation.seed')}</label><input id="validation-seed" type="number" value={validationSeed} onChange={(e) => setValidationSeed(e.target.value)} /></div>
        </div>
        <button type="button" className="btn-secondary" disabled={running} onClick={() => { const problem = validationProblem(); if (problem) { setError(problem); return } setError(null); validationRun.mutate() }}>{t('simulation.validate_run')}</button>
        {validationRows.length > 0 && (
          <>
            {settingsChanged && <div role="status" className="alert alert-warn">{t('simulation.validation_settings_changed')}</div>}
            {savedCap === null ? <div role="status" className="alert alert-warn">{t('simulation.validation_parameters_missing')}</div> : (
              <>
                <p className="form-hint">{t('simulation.validation_saved_cap', { cap: fmtPct(savedCap) })}</p>
              </>
            )}
            <div className="table-scroll" role="region" aria-label={t('simulation.validation_table_caption')} tabIndex={0}>
              <table><caption className="sr-only">{t('simulation.validation_table_caption')}</caption><thead><tr><th scope="col">{t('common.time')}</th><th scope="col">{t('simulation.status')}</th><th scope="col">{t('simulation.sim_wq')}</th><th scope="col">{t('simulation.failure_rate')}</th><th scope="col">{t('simulation.precision')}</th></tr></thead>
                <tbody>{validationRows.map((row) => <tr key={row.time}><th scope="row">{row.time}</th><td><span className={`badge ${savedCap === null ? 'badge-neutral' : periodPasses(row, savedCap) ? 'badge-ok' : 'badge-bad'}`}>{row.sim_status}</span></td><td>{fmt(row.sim_Wq == null ? null : row.sim_Wq * 60, 2)}</td><td>{fmtPct(row.mc_failure_rate)}</td><td><PrecisionBadge level={row.mc_failure_rate_precision} /></td></tr>)}</tbody>
              </table>
            </div>
          </>
        )}
        {validationStatus === 'insufficient' && validationRows.some((row) => row.validation_reason) &&
          <ul>{validationRows.filter((row) => row.validation_reason).map((row) => (
            <li key={row.time}><strong>{row.time}</strong>{' — '}{row.validation_reason}</li>
          ))}</ul>}
        <CheckOutcome status={validationStatus} failures={failures} />
      </CheckLine>
      <CheckLine name={headingText(t, 'simulation.check_variations')} required={fullDay} status={mcRows.length > 0 ? 'done' : 'not_run'}
        info={mcRows.length > 0 ? <ManyVariationsInfo rows={mcRows} /> : undefined}>
        <p className="form-hint">{t('simulation.variations_label')}</p>
        <McFields settings={settings} planTarget={planTarget} idPrefix="mc" />
        <button type="button" className="btn-secondary" disabled={running || needsSuggestedRun} onClick={() => { const problem = mcError(settings, t); if (problem) { setError(problem); return } setError(null); mcRun.mutate() }}>{t('simulation.run_mc')}</button>
        {mcRows.length > 0 && (
          <ManyVariationsChart rows={mcRows} separate={false} run="plan" planTarget={planTarget} seed={mcSeed}><McTable rows={mcRows} /></ManyVariationsChart>
        )}
      </CheckLine>
    </div>
  )
}

const VERDICT_BADGE: Record<CheckVerdict, string> = { pass: 'badge-ok', fail: 'badge-bad', insufficient: 'badge-neutral' }

/** OD-UX-13: each plan period as the stored full-day Decision judged it (nothing recomputed here). */
function FullDayPeriods({ periods }: { periods: FullDayPeriod[] }) {
  const { t } = useTranslation()
  return (
    <div className="table-scroll" role="region" aria-label={t('simulation.full_day_table_caption')} tabIndex={0} data-testid="full-day-periods">
      <table>
        <caption className="sr-only">{t('simulation.full_day_table_caption')}</caption>
        <thead><tr><th scope="col">{t('common.time')}</th><th scope="col">{t('simulation.full_day_busy')}</th><th scope="col">{t('simulation.plan_target')}</th><th scope="col">{t('simulation.variations_failing')}</th><th scope="col">{t('simulation.period_result')}</th></tr></thead>
        <tbody>{periods.map((period) => (
          <tr key={period.time}>
            <th scope="row">{period.time}</th>
            <td><span className={`badge ${VERDICT_BADGE[period.day_run]}`}>{fmtPct(period.day_run_utilization)}</span></td>
            <td>{fmtPct(period.target_utilization)}</td>
            <td><span className={`badge ${VERDICT_BADGE[period.variations]}`}>{fmtPct(period.variations_failure_rate)}</span></td>
            <td><span className={`badge ${VERDICT_BADGE[period.verdict]}`}>{t(`simulation.verdict.${period.verdict}`)}</span></td>
          </tr>
        ))}</tbody>
      </table>
    </div>
  )
}

/** Checks on today's staffing (no plan): Many variations, and for separate lines the Results check. */
function CurrentChecks({ context }: { context: SimulationContext }) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const { analysisId, workflow } = context
  const settings = useMcSettings(null, '')
  const [error, setError] = useState<string | null>(null)
  const refresh = () => queryClient.invalidateQueries({ queryKey: ['workflow', analysisId] })
  const onError = (err: unknown) => setError(requestError(err, t('errors.server')))
  const mcRun = useMutation({
    mutationFn: () => runWorkflowMcCurrent(analysisId, { num_trials: Number(settings.trials), failure_threshold: Number(settings.threshold), failure_rate_cap: Number(settings.cap), seed: parseSeed(settings.seed) }),
    onSuccess: refresh,
    onError,
  })
  const validationRun = useMutation({ mutationFn: () => runWorkflowValidationCurrent(analysisId), onSuccess: refresh, onError })
  const mcRows = mcRun.data?.evidence.result.results ?? workflow.mc_current?.result.results ?? []
  const mcSeed = (mcRun.data?.evidence ?? workflow.mc_current)?.params.seed
  const validation = validationRun.data?.evidence ?? workflow.validation_current
  const validationRows = validation?.result.results ?? []
  const verdict = validation?.result.verdict ?? null
  const running = mcRun.isPending || validationRun.isPending
  const status: Status = !verdict ? 'not_run' : verdict.status === 'pass' ? 'pass' : verdict.status === 'fail' ? 'fail' : 'insufficient'
  return (
    <div className="page-stack">
      <p className="alert alert-info" role="status">{t('simulation.current_checks_note')}</p>
      {error && <div role="alert" className="alert alert-error">{error}</div>}
      <CheckLine name={headingText(t, 'simulation.check_variations')} required={false} status={mcRows.length > 0 ? 'done' : 'not_run'}>
        <p className="form-hint">{t('simulation.variations_label')}</p>
        <McFields settings={settings} planTarget={null} idPrefix="mc" />
        <button type="button" className="btn-secondary" disabled={running} onClick={() => { const problem = mcError(settings, t); if (problem) { setError(problem); return } setError(null); mcRun.mutate() }}>{t('simulation.run_mc')}</button>
        {/* No "What is Many variations?" here: its text speaks of the plan, and this run checks today's staffing. */}
        {mcRows.length > 0 && (
          <ManyVariationsChart rows={mcRows} separate={context.separate} run="current" planTarget={null} seed={mcSeed}><McTable rows={mcRows} /></ManyVariationsChart>
        )}
      </CheckLine>
      <CheckLine name={headingText(t, 'simulation.check_results')} required={false} status={status}>
        {!context.separate ? <p className="form-hint">{t('simulation.current_validation_separate_only')}</p> : validationRows.length > 0 ? (
          <>
            <div className="table-scroll" role="region" aria-label={t('simulation.validation_table_caption')} tabIndex={0}>
              <table>
                <caption className="sr-only">{t('simulation.validation_table_caption')}</caption>
                <thead><tr><th scope="col">{t('common.time')}</th><th scope="col">{t('analyses.service_line')}</th><th scope="col">{t('simulation.failure_rate')}</th><th scope="col">{t('simulation.status')}</th></tr></thead>
                <tbody>{validationRows.map((row, index) => (
                  <tr key={`${row.time}-${row.queue_id}-${index}`}><th scope="row">{row.time}</th><td>{row.queue_id}</td><td>{fmtPct(row.mc_failure_rate)}</td>
                    <td><span className={`badge ${row.validation_verdict === 'pass' ? 'badge-ok' : row.validation_verdict === 'fail' ? 'badge-bad' : 'badge-neutral'}`}>{row.validation_verdict}</span></td></tr>
                ))}</tbody>
              </table>
            </div>
          </>
        ) : mcRows.length > 0 ? (
          <button type="button" className="btn-primary" disabled={running} onClick={() => validationRun.mutate()}>{t('simulation.validate_run')}</button>
        ) : <p className="form-hint">{t('simulation.validation_requires_mc')}</p>}
        {context.separate && <CheckOutcome status={status} failures={(verdict?.failed ?? []).map((item) => {
          const [time, queue] = Array.isArray(item) ? item : [item.time, item.queue_id]
          const cap = validationRows.find((row) => row.time === time && row.queue_id === queue)?.failure_rate_cap
          return { time, queue, reason: cap != null && Number.isFinite(cap)
            ? t('simulation.failure_over_cap', { cap: fmtPct(cap) }) : t('simulation.failure_over_limit') }
        })} />}
      </CheckLine>
    </div>
  )
}

/** Checks and decision (D28, D30): the Decision first, then one line per check. */
export function ChecksView({ context, run }: { context: SimulationContext; run: RunChoice }) {
  const identity = `${context.analysisId}-${context.scenario?.id ?? 'current'}`
  if (run === 'current') return <CurrentChecks context={context} />
  if (context.selectedSeparate) return <SeparatePlanChecks key={identity} context={context} />
  return <LegacyPlanChecks key={identity} context={context} />
}
