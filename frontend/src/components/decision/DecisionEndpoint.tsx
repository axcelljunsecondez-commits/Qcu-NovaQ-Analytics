import { headingText } from '../../lib/headingText'
import { TokenActionButton } from '../billing/TokenActionButton'
import { useTranslation } from 'react-i18next'
import type { WorkflowDecision } from '../../api/workflow'
import { SELECTED_LOAD_METHOD_V1, type SimMcOut } from '../../api/types'
import { CheckCountStrip } from '../queueSimulation/CheckCountStrip'
import { CheckMethodDetails } from '../queueSimulation/CheckMethodDetails'
import { plainDecision } from '../../lib/decisionPlain'
import { showSelectedRawPassGuidance } from '../../lib/selectedRawPassGuidance'

interface DecisionEndpointProps {
  decision: WorkflowDecision | null
  separate: boolean
  decisionStale: boolean
  isPending: boolean
  error: string | null
  onDerive: () => void
  /** Rows of the Many variations run this decision used (evidence_ids.mc); empty when it is not the current run. */
  mcRows?: SimMcOut[]
}

const statusClasses: Record<WorkflowDecision['status'], string> = {
  insufficient_evidence: 'badge-warn',
  revise: 'badge-bad',
  adopt: 'badge-ok',
  conditional: 'badge-warn',
}

export function DecisionEndpoint({
  decision,
  separate,
  decisionStale,
  isPending,
  error,
  onDerive,
  mcRows = [],
}: DecisionEndpointProps) {
  const { t } = useTranslation()
  return (
    <div className="decision-endpoint">
      <div className="topbar">
        <div>
          <div className="topbar-eyebrow">{t('decision.eyebrow')}</div>
          <h1 lang="en" className="page-title">{headingText(t, 'decision.plain.heading')}</h1>
          <p className="page-caption">{t('decision.plain.description')}</p>
        </div>
        <TokenActionButton action="run_checks" type="button" className="btn-primary" disabled={isPending} onClick={onDerive}>
          {isPending ? t('common.loading') : t('decision.derive')}
        </TokenActionButton>
      </div>

      {decisionStale && <div className="alert alert-warn" role="status">{t('decision.plain.stale')} {t('decision.stale')}</div>}
      {error && <div role="alert" className="alert alert-error">{error}</div>}
      {(!decision || decisionStale) && (
        <div role="alert" className="alert alert-warn">{t('decision.gatedNoOptimization')}</div>
      )}
      {(!decision || decisionStale) && (
        <div className="card">
          <h2 lang="en" className="card-title">{headingText(t, 'decision.no_decision')}</h2>
          <p className="form-hint">{t('decision.no_decision_help')}</p>
        </div>
      )}
      {decision && !decisionStale && (
        <div className="card decision-card">
          <span className={`badge ${statusClasses[decision.status]}`}>
            {t(`decision.status.${decision.status}`)}
          </span>
          <h2 lang="en" className="decision-title" data-testid="decision-plain">{(() => {
            const plain = plainDecision({ status: decision.status, separate, failedPeriods: separate ? decision.failed_periods : decision.facts?.failed_periods,
              failedCount: separate ? decision.facts?.failed_checks : decision.facts?.failed_intervals,
              totalCount: separate ? decision.facts?.validation_checks : decision.facts?.validation_intervals,
              missing: decision.missing_evidence, inadequatePeriods: separate ? decision.inadequate_periods : decision.facts?.insufficient_periods,
              todayOverloaded: decision.facts?.today_overloaded_periods })
            return plain ? headingText(t, plain.key, plain.params) : decision.headline
          })()}</h2>
          {/* Phase E (owner O-E1, O-E2): separate lines only; the recorded decision counts, never derived. */}
          {separate && <>
            <CheckCountStrip total={decision.facts?.validation_checks} passed={decision.load_uncertainty?.pass_count}
              failed={decision.load_uncertainty?.fail_count} insufficient={decision.load_uncertainty?.insufficient_count} />
            <CheckMethodDetails rows={mcRows} />
          </>}
          {separate && <p className="alert alert-warn" data-testid="selected-decision-scope">
            {decision.selected_load_method === SELECTED_LOAD_METHOD_V1 ? t('decision.plain.selected_load_assessment_notice') : <>
              <strong>{t('decision.plain.selected_scope_label')}</strong>{' '}{t('decision.plain.selected_scope_body')}
            </>}
          </p>}
          <p className="decision-headline">{decision.headline}</p>
          <p className="decision-recommendation">{decision.recommendation}</p>
          {/* Owner 2026-11-26: pilot guidance when the cited Many variations run passed everywhere but the check was unsettled. */}
          {separate && showSelectedRawPassGuidance({ status: decision.status, mcRows, loadUncertainty: decision.load_uncertainty }) && (
            <p className="alert alert-info" data-testid="selected-raw-pass-guidance">{t('decision.plain.selected_insufficient_raw_pass')}</p>
          )}

          <h3 lang="en" className="section-title">{headingText(t, 'decision.evidence')}</h3>
          <ul className="decision-evidence">
            {decision.rationale.map((item) => <li key={item}>{item}</li>)}
          </ul>

          {decision.missing_evidence.length > 0 && (
            <>
              <h3 lang="en" className="section-title">{headingText(t, 'decision.missing')}</h3>
              <ul className="decision-evidence">
                {decision.missing_evidence.map((item) => <li key={item}>{item}</li>)}
              </ul>
            </>
          )}
          <div className="alert alert-warn">{decision.provenance_warning}</div>
          {separate && <details className="decision-details"><summary>{t('decision.plain.details')}</summary>
            <p>{t('decision.plain.selected_scope_details')}</p>
          </details>}
        </div>
      )}

    </div>
  )
}
