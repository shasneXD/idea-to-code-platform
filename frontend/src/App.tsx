import { useEffect, useRef, useState } from 'react'

const stages = ['Requirements', 'Design', 'Jira plan', 'Code', 'Review']
const apiBase = import.meta.env.VITE_API_URL ?? 'http://localhost:8000'
const LAST_RUN_KEY = 'idea-to-code:last-run-id'
const LAST_IDEA_KEY = 'idea-to-code:last-idea'
const SESSION_EXPIRED = 'idea-to-code:session-expired'
let accessToken = ''

type Clarification = { id: string; question: string; why_it_matters: string }
type RequirementDraft = {
  problem: string
  product_objective: string
  users: string[]
  functional_requirements: string[]
  non_functional_requirements: string[]
  pages_and_features: string[]
  acceptance_criteria: string[]
  constraints: string[]
  assumptions: string[]
  missing_information: string[]
}
type DesignPage = { id: string; title: string; purpose: string; sections: { name: string; purpose: string; components: string[] }[] }
type DesignSpec = {
  summary: string
  navigation: string[]
  pages: DesignPage[]
  shared_components: string[]
  user_flows: { name: string; steps: string[]; completion: string }[]
  responsive_behavior: { mobile: string; tablet: string; desktop: string }
  design_system: { brand_direction: string; colors: Record<string, string>; typography: Record<string, string>; spacing_and_shape: string; accessibility: string[] }
  states_and_errors: { area: string; state: string; user_feedback: string }[]
  assumptions: string[]
  open_questions: string[]
}
const evidenceLabels = {
  source: 'Source review', test_suite: 'Project tests', woocommerce_cart_totals: 'WooCommerce cart totals',
  woocommerce_variation_stock: 'WooCommerce variation stock', local_preview: 'Local WordPress preview', manual: 'Human confirmation',
}
type CriterionEvidence = { criterion_id: string; target: string; evidence_type: keyof typeof evidenceLabels; source_paths?: string[]; check_id?: string | null }
const jiraWorkstreamLabels = {
  frontend: 'Frontend', backend: 'Backend', database: 'Database', deployment: 'Deployment', testing: 'Testing', other: 'Other',
}
type JiraWorkstream = keyof typeof jiraWorkstreamLabels
type JiraRequirement = { id: string; text: string; source: string; required_workstream?: JiraWorkstream | null }
type JiraTask = {
  summary: string
  description: string
  acceptance_criteria: string[]
  acceptance_evidence?: CriterionEvidence[]
  workstream?: JiraWorkstream | null
  requirement_ids?: string[]
}
type JiraStory = { summary: string; description: string; acceptance_criteria: string[]; tasks: JiraTask[] }
type JiraPlan = { epic_summary: string; epic_description: string; stories: JiraStory[]; planning_notes: string[]; requirement_catalog?: JiraRequirement[] }
type JiraIssue = { key: string; summary: string; tasks?: JiraIssue[] }
type JiraIssueMap = { project_key: string; jira_base_url: string; epic?: JiraIssue; stories: JiraIssue[]; issue_count: number }
type Architecture = {
  summary: string
  frontend: string
  backend: string
  data_storage: string
  testing_strategy: string[]
  repository_structure: { path: string; purpose: string }[]
  decisions: { title: string; rationale: string }[]
  implementation_plan: { jira_task_key: string; summary: string; dependencies: string[]; acceptance_criteria: string[] }[]
}
type CodingTask = { jira_task_key: string; summary: string; status: string; implementation_summary?: string }
type VerificationCheck = { name: string; kind: string; status: string; command?: string[] | null; duration_ms?: number; summary?: string; output?: string }
type AcceptanceAssessment = Partial<CriterionEvidence> & {
  jira_task_key: string; criterion: string; status: 'met' | 'not_met' | 'unclear'; evidence_paths: string[];
  evidence_checks?: string[]; evidence_snippets?: { path: string; quote: string }[]; explanation: string; workspace_digest?: string | null;
}
const verificationStatusLabels: Record<string, string> = { passed: 'Passed', failed: 'Failed', needs_human: 'Not verified' }
function criterionStatusLabel(item: AcceptanceAssessment, digest?: string | null) {
  if (!digest || item.workspace_digest !== digest) return 'Not verified'
  if (item.status === 'not_met') return 'Not met'
  const proof = item.evidence_type === 'source'
    ? item.evidence_snippets?.length && item.evidence_snippets.every(snippet => item.source_paths?.includes(snippet.path))
    : item.check_id && item.evidence_checks?.length
  return item.status === 'met' && item.criterion_id && proof ? 'Met' : 'Not verified'
}
type ApprovalKind = 'requirements_approval' | 'design_approval' | 'jira_plan_approval' | 'architecture_approval'
type ApprovalDecision = 'approved' | 'changes_requested' | 'rejected'
type ApprovalAction = { kind: ApprovalKind; approval_id: string; artifact_hash: string }
type PendingAction = (ApprovalAction & { can_request_changes: boolean; questions?: never })
  | { kind: 'clarification' | 'retry_design'; questions?: Clarification[] }
type RecoveryKind = 'retry_jira_plan' | 'retry_jira_creation' | 'retry_architecture' | 'retry_coding' | 'recover_coding' | 'resume_workflow'
type AvailableAction = { kind: RecoveryKind } | ApprovalAction
const approvalEndpoints: Record<ApprovalKind, string> = {
  requirements_approval: 'requirements',
  design_approval: 'design',
  jira_plan_approval: 'jira',
  architecture_approval: 'architecture',
}
const deliveryRecovery = {
  retry_jira_plan: { path: '/jira/plan/retry', label: 'Retry Jira plan drafting' },
  retry_jira_creation: { path: '/jira/retry', label: 'Retry Jira creation' },
  retry_architecture: { path: '/architecture/retry', label: 'Retry architecture drafting' },
  resume_workflow: { path: '/resume', label: 'Resume saved workflow' },
}
type Run = {
  run_id: string
  status: string
  current_stage: string
  idea: string
  requirements?: RequirementDraft
  design_spec?: DesignSpec
  design_approved?: boolean
  jira_plan?: JiraPlan
  jira_project_key?: string
  jira_plan_approved?: boolean
  jira_plan_revision_count?: number
  jira_issue_map?: JiraIssueMap
  jira_partial_issue_map?: JiraIssueMap
  architecture?: Architecture
  architecture_approved?: boolean
  architecture_feedback?: string
  coding_tasks?: CodingTask[]
  coding_task_index?: number
  retry_counts?: { coding?: number; coding_recoveries?: number; verification?: number }
  test_results?: { status: string; checks: VerificationCheck[] }
  acceptance_criteria_results?: AcceptanceAssessment[]
  acceptance_evidence_action?: { source_criteria_count: number } | null
  verification_results?: { status: string; workspace_digest?: string | null; local_preview?: { verified_at: string; url: string; theme: string }; source_evidence_note?: string; criteria_review_status?: string; criteria_review_reason?: string; frontend_bootstrap_available?: boolean }
  verification_activity?: string | null
  verification_pending?: boolean
  verification_after_setup?: boolean
  wordpress_setup?: { themes: string[]; local_preview_available?: boolean; ready: boolean; first_check: boolean; dependency_recheck?: boolean; order_check_pending?: boolean; install_command: string } | null
  frontend_setup_path?: string
  coding_workspace_path?: string
  coding_results?: {
    jira_task_key: string
    summary: string
    files: { path: string; purpose: string }[]
    retrieved_sources?: { path: string; score: number | null; start_line: number; end_line: number }[]
    indexed_chunks?: number
    retrieval?: string
  }[]
  clarification_questions: Clarification[]
  pending_action: PendingAction | null
  available_actions: AvailableAction[]
  integrations?: { jira_configured: boolean; jira_destination_changed?: boolean; jira_revision_help?: string | null }
  errors?: { code: string; message: string }[]
}

class ApiError extends Error {
  constructor(message: string, readonly status: number) { super(message) }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const token = accessToken
  const headers = new Headers(init?.headers)
  if (!headers.has('Content-Type')) headers.set('Content-Type', 'application/json')
  if (token && !headers.has('Authorization')) headers.set('Authorization', `Bearer ${token}`)
  const response = await fetch(`${apiBase}${path}`, {
    ...init,
    headers,
  })
  if (token && token !== accessToken) throw new ApiError('Your session ended.', 401)
  if (!response.ok) {
    const detail = await response.json().catch(() => null) as { detail?: string | { message?: string } } | null
    const message = typeof detail?.detail === 'string' ? detail.detail : detail?.detail?.message
    if (response.status === 401 && token && token === accessToken) {
      accessToken = ''
      window.dispatchEvent(new Event(SESSION_EXPIRED))
    }
    throw new ApiError(message ?? `API returned ${response.status}`, response.status)
  }
  const data = await response.json() as T
  if (token && token !== accessToken) throw new ApiError('Your session ended.', 401)
  return data
}

export default function App() {
  const [accessMode, setAccessMode] = useState<'checking' | 'local' | 'bearer'>('checking')
  const [actor, setActor] = useState<string | null>(null)
  const [tokenInput, setTokenInput] = useState('')
  const accessReady = accessMode === 'local' || actor !== null
  const [idea, setIdea] = useState('')
  const [run, setRun] = useState<Run | null>(null)
  const [answers, setAnswers] = useState<Record<string, string>>({})
  const [feedback, setFeedback] = useState('')
  const [submitting, setBusy] = useState(false)
  const verificationPanel = useRef<HTMLElement>(null)
  const [verificationAction, setVerificationAction] = useState<'verify' | 'setup' | 'evidence' | 'preview' | null>(null)
  const [step, setStep] = useState<string | null>(null)
  const busy = submitting || Boolean(run?.verification_activity)
  const verifying = verificationAction === 'verify' || Boolean(run?.verification_activity)
  const runId = run?.run_id
  const restoredActivity = Boolean(run?.verification_activity)
  useEffect(() => {
    if (!verifying || !runId) return
    let active = true
    let timer: number
    async function poll() {
      try {
        const activity = await request<{step: string | null}>(`/api/runs/${runId}/verification/activity`)
        if (!active) return
        setStep(activity.step)
        if (restoredActivity && !activity.step && verificationAction !== 'verify') {
          const updated = await request<Run>(`/api/runs/${runId}`)
          if (active) setRun(updated)
        }
      } catch {
        if (active) setStep('Waiting for a status update from the backend')
      }
      if (active) timer = window.setTimeout(poll, 1500)
    }
    void poll()
    return () => { active = false; window.clearTimeout(timer) }
  }, [runId, verifying, restoredActivity, verificationAction])
  const [error, setError] = useState('')

  useEffect(() => {
    let active = true
    request<{authentication_required: boolean}>('/api/access')
      .then(mode => {
        if (!active) return
        setAccessMode(mode.authentication_required ? 'bearer' : 'local')
        if (!mode.authentication_required) setIdea(window.localStorage.getItem(LAST_IDEA_KEY) ?? '')
      })
      .catch(() => { if (active) setError('Could not connect to the API.') })
    return () => { active = false }
  }, [])

  useEffect(() => {
    function sessionExpired() {
      setActor(null)
      setRun(null)
      setIdea('')
      setAnswers({})
      setFeedback('')
      setError('Your session ended. Enter an access token to continue.')
    }
    window.addEventListener(SESSION_EXPIRED, sessionExpired)
    return () => window.removeEventListener(SESSION_EXPIRED, sessionExpired)
  }, [])

  useEffect(() => {
    if (!accessReady) return
    let active = true
    const runId = new URLSearchParams(window.location.search).get('run') ||
      (accessMode === 'local' ? window.localStorage.getItem(LAST_RUN_KEY) : null)
    if (runId) {
      request<Run>(`/api/runs/${encodeURIComponent(runId)}`)
        .then(savedRun => { if (active) setRun(savedRun) })
        .catch((cause: unknown) => { if (active) setError(cause instanceof Error ? cause.message : 'The saved run could not be restored.') })
    }
    return () => { active = false }
  }, [accessMode, accessReady])

  useEffect(() => {
    if (run) {
      if (accessMode === 'local') {
        window.localStorage.setItem(LAST_RUN_KEY, run.run_id)
        window.localStorage.setItem(LAST_IDEA_KEY, run.idea)
      }
      const url = new URL(window.location.href)
      url.searchParams.set('run', run.run_id)
      window.history.replaceState(null, '', url)
    }
  }, [accessMode, run])

  useEffect(() => {
    if (accessMode === 'local' && !run) window.localStorage.setItem(LAST_IDEA_KEY, idea)
  }, [accessMode, idea, run])

  async function signIn(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const token = tokenInput.trim()
    if (!token) return
    setBusy(true)
    setError('')
    try {
      const session = await request<{actor: string}>('/api/session', { headers: { Authorization: `Bearer ${token}` } })
      accessToken = token
      setTokenInput('')
      setActor(session.actor)
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Could not sign in.')
    } finally {
      setBusy(false)
    }
  }

  function signOut() {
    accessToken = ''
    setActor(null)
    setRun(null)
    setIdea('')
    setAnswers({})
    setFeedback('')
    setError('')
    const url = new URL(window.location.href)
    url.searchParams.delete('run')
    window.history.replaceState(null, '', url)
  }

  async function startRun(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setBusy(true)
    setError('')
    try {
      const created = await request<Run>('/api/runs', {
        method: 'POST',
        body: JSON.stringify({ idea }),
      })
      setRun(created)
      setAnswers(Object.fromEntries(created.clarification_questions.map(question => [question.id, ''])))
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Could not start a run')
    } finally {
      setBusy(false)
    }
  }

  async function submitAnswers(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!run) return
    setBusy(true)
    setError('')
    try {
      const updated = await request<Run>(`/api/runs/${run.run_id}/clarifications`, {
        method: 'POST',
        body: JSON.stringify({ answers }),
      })
      setRun(updated)
      setAnswers(Object.fromEntries(updated.clarification_questions.map(question => [question.id, ''])))
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Could not submit your answers')
    } finally {
      setBusy(false)
    }
  }

  async function retryDesign() {
    if (!run || busy) return
    setBusy(true)
    setError('')
    try {
      setRun(await request<Run>(`/api/runs/${run.run_id}/design/retry`, { method: 'POST' }))
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Could not retry design generation')
    } finally {
      setBusy(false)
    }
  }

  async function decideApproval(kind: ApprovalKind, decision: ApprovalDecision) {
    const review = run?.pending_action
    if (!run || busy || !review || review.kind !== kind || !('approval_id' in review)) return
    const path = `/api/runs/${encodeURIComponent(run.run_id)}`
    setBusy(true)
    setError('')
    try {
      const updated = await request<Run>(`${path}/${approvalEndpoints[kind]}/approval`, {
        method: 'POST',
        body: JSON.stringify({ decision, feedback, approval_id: review.approval_id, artifact_hash: review.artifact_hash }),
      })
      setRun(updated)
      setFeedback('')
      setAnswers(Object.fromEntries((updated.clarification_questions ?? []).map(question => [question.id, ''])))
    } catch (cause) {
      if (cause instanceof ApiError && cause.status === 409) {
        try {
          const current = await request<Run>(path)
          setRun(current)
          setFeedback('')
          setAnswers(Object.fromEntries((current.clarification_questions ?? []).map(question => [question.id, ''])))
        } catch {
          setError(`${cause.message} Refresh the page to load the current review.`)
          return
        }
      }
      setError(cause instanceof Error ? cause.message : 'Could not save the review decision')
    } finally {
      setBusy(false)
    }
  }

  async function retryDelivery(kind: keyof typeof deliveryRecovery) {
    if (!run) return
    setBusy(true)
    setError('')
    try {
      setRun(await request<Run>(`/api/runs/${run.run_id}${deliveryRecovery[kind].path}`, { method: 'POST' }))
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Could not resume the run')
    } finally {
      setBusy(false)
    }
  }

  async function retryCoding() {
    if (!run) return
    setBusy(true)
    setError('')
    try {
      setRun(await request<Run>(`/api/runs/${run.run_id}/coding/retry`, { method: 'POST' }))
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Could not retry the coding task')
    } finally {
      setBusy(false)
    }
  }

  async function recoverCoding() {
    if (!run) return
    const reason = window.prompt('What did you check or fix before resuming? This authorizes one more OpenAI coding attempt.')
    if (!reason?.trim()) return
    setBusy(true)
    setError('')
    try {
      setRun(await request<Run>(`/api/runs/${run.run_id}/coding/recover`, {
        method: 'POST',
        body: JSON.stringify({ reason: reason.trim() }),
      }))
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Could not recover the coding task')
    } finally {
      setBusy(false)
    }
  }

  async function runVerification(retry = false) {
    if (!run) return
    setVerificationAction('verify')
    setStep(null)
    setBusy(true)
    setError('')
    try {
      setRun(await request<Run>(`/api/runs/${run.run_id}/verification/${retry ? 'retry' : 'start'}`, { method: 'POST' }))
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Could not run verification')
    } finally {
      setVerificationAction(null)
      setStep(null)
      setBusy(false)
    }
  }

  async function updateEvidence(action: 'evidence' | 'preview') {
    if (!run || busy) return
    setVerificationAction(action)
    setBusy(true)
    setError('')
    try {
      const path = action === 'preview' ? 'local-preview' : 'evidence'
      setRun(await request<Run>(`/api/runs/${run.run_id}/verification/${path}`, { method: 'POST' }))
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Could not update acceptance evidence')
    } finally {
      setVerificationAction(null)
      setBusy(false)
    }
  }

  async function createFrontendScaffold() {
    if (!run) return
    setVerificationAction('setup')
    setStep(null)
    setBusy(true)
    setError('')
    try {
      setRun(await request<Run>(`/api/runs/${run.run_id}/verification/frontend-scaffold`, { method: 'POST' }))
      window.requestAnimationFrame(() => verificationPanel.current?.scrollIntoView({ block: 'start' }))
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Could not add the frontend project setup')
    } finally {
      setVerificationAction(null)
      setStep(null)
      setBusy(false)
    }
  }

  async function importBackup(event: React.ChangeEvent<HTMLInputElement>) {
    const file = event.target.files?.[0]
    if (!file) return
    setBusy(true)
    setError('')
    try {
      const backup = JSON.parse(await file.text()) as object
      const restored = await request<Run>('/api/runs/import', {
        method: 'POST',
        body: JSON.stringify(backup),
      })
      setRun(restored)
      setIdea(restored.idea)
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Could not import the saved run')
    } finally {
      event.target.value = ''
      setBusy(false)
    }
  }

  const needsClarification = run?.pending_action?.kind === 'clarification'
  const needsApproval = run?.pending_action?.kind === 'requirements_approval'
  const lastError = run?.errors?.[run.errors.length - 1]
  const needsDesignApproval = run?.pending_action?.kind === 'design_approval'
  const jiraApproval = run?.pending_action?.kind === 'jira_plan_approval'
  const jiraRequirementCatalog = run?.jira_plan?.requirement_catalog ?? []
  const jiraRequirementIds = new Set(jiraRequirementCatalog.map(requirement => requirement.id))
  const canRequestChanges = run?.pending_action && 'can_request_changes' in run.pending_action && run.pending_action.can_request_changes
  const recovery = run?.available_actions?.find(action => !('approval_id' in action))?.kind
  const confirmedJira = run?.jira_issue_map ?? run?.jira_partial_issue_map
  const needsArchitectureApproval = run?.pending_action?.kind === 'architecture_approval'
  const stageIndex: Record<string, number> = { requirements: 0, clarification: 0, design: 1, planning: 2, architecture: 2, coding: 3, verification: 4, github: 4, deployment: 5, complete: 5 }
  const activeStage = run ? (stageIndex[run.current_stage] ?? 0) : 0

  return <main className="shell">
    <header className="topbar"><a className="brand" href="/" aria-label="Idea to Code home"><span className="brand-icon">✳</span> idea<span>to</span>code</a><span className="status-pill"><i /> WORKSPACE READY</span></header>
    <section className="hero">
      <div className="eyebrow"><span /> YOUR IDEA, ENGINEERED</div>
      <h1>From a spark to<br /><em>something real.</em></h1>
      <p className="intro">Describe what you want to build. Follow the reviews from product requirements through code and verification.</p>
      <div className="journey" aria-label="Build workflow">{stages.map((stage, index) => <div className="journey-step" key={stage}><span className={index === activeStage ? 'step-number active' : 'step-number'}>{String(index + 1).padStart(2, '0')}</span><span>{stage}</span>{index < stages.length - 1 && <b>—</b>}</div>)}</div>
      {accessMode === 'checking' && (error
        ? <button className="secondary-button" onClick={() => window.location.reload()}>Retry API connection</button>
        : <p role="status">Connecting to the API…</p>)}
      {accessMode === 'bearer' && !actor && <form className="idea-card" onSubmit={signIn}>
        <label className="question" htmlFor="access-token"><strong>Workspace access token</strong></label>
        <input id="access-token" type="password" value={tokenInput} onChange={event => setTokenInput(event.target.value)} maxLength={256} autoComplete="off" required />
        <div className="form-footer"><span>Use the token issued for your account.</span><button disabled={busy || !tokenInput.trim()}>Sign in</button></div>
      </form>}
      {actor && <p><span>Signed in as {actor}</span> <button className="text-button" disabled={busy} onClick={signOut}>Sign out</button></p>}
      {accessReady && <form className="idea-card" onSubmit={startRun}>
        <label htmlFor="idea">WHAT WOULD YOU LIKE TO CREATE?</label>
        <textarea id="idea" value={idea} onChange={event => setIdea(event.target.value)} minLength={8} maxLength={4000} placeholder="For example: Create a website for my flower shop, where customers can browse seasonal bouquets and place an order…" required />
        <div className="form-footer"><span>Start with the rough idea. We’ll clarify the details together.</span><button disabled={busy || idea.trim().length < 8}>{submitting && !verificationAction ? 'Starting…' : <>Start building <span>↗</span></>}</button></div>
      </form>}
      {accessMode === 'local' && <label className="restore-run">Have an approved run backup? Restore it here<input type="file" accept="application/json,.json" onChange={importBackup} disabled={busy} /></label>}
      {error && <p className="error" role="alert">{error}</p>}
      {accessReady && run && <section className="run-card" aria-live="polite">
        <div className="run-heading"><div><div className="eyebrow">REQUIREMENTS WORKFLOW</div><h2>{run.idea}</h2><p>Run ID <code>{run.run_id}</code></p></div><div className="run-state"><span>{run.status.replaceAll('_', ' ')}</span><small>Stage: {run.current_stage}</small></div></div>

        {needsClarification && <form className="review-panel" onSubmit={submitAnswers}>
          <h3>A few details will shape the first version</h3>
          <p>Answer what you know. If a decision is still open, write “not decided” and it will stay visible in the requirements draft.</p>
          {run.pending_action?.questions?.map(question => <label className="question" key={question.id}>
            <strong>{question.question}</strong><small>{question.why_it_matters}</small>
            <textarea required value={answers[question.id] ?? ''} onChange={event => setAnswers(current => ({ ...current, [question.id]: event.target.value }))} />
          </label>)}
          <button className="action-button" disabled={busy}>{busy ? 'Updating…' : 'Continue to requirements'}</button>
        </form>}

        {run.requirements && <section className="requirements-panel">
          <div className="eyebrow">STRUCTURED REQUIREMENTS DRAFT</div>
          <p><strong>Problem</strong><br />{run.requirements.problem}</p>
          <p><strong>Objective</strong><br />{run.requirements.product_objective}</p>
          <RequirementList title="Users" values={run.requirements.users} />
          <RequirementList title="Functional requirements" values={run.requirements.functional_requirements} />
          <RequirementList title="Non-functional requirements" values={run.requirements.non_functional_requirements} />
          <RequirementList title="Pages and features" values={run.requirements.pages_and_features} />
          <RequirementList title="Acceptance criteria" values={run.requirements.acceptance_criteria} />
          <RequirementList title="Constraints" values={run.requirements.constraints} />
          <RequirementList title="Assumptions" values={run.requirements.assumptions} />
          <RequirementList title="Still to decide" values={run.requirements.missing_information} />
        </section>}

        {needsApproval && <section className="review-panel">
          <h3>Review the requirements</h3>
          <p>Approval records your decision and completes this milestone. Downstream design and Jira work will use this approved draft.</p>
          <label className="question"><strong>Request changes</strong><small>Describe any edits before asking for another draft.</small><textarea value={feedback} onChange={event => setFeedback(event.target.value)} placeholder="Optional unless requesting changes" /></label>
          <div className="approval-actions"><button className="action-button" disabled={busy} onClick={() => decideApproval('requirements_approval', 'approved')}>Approve requirements</button>{canRequestChanges && <button className="secondary-button" disabled={busy || !feedback.trim()} onClick={() => decideApproval('requirements_approval', 'changes_requested')}>Request changes</button>}<button className="text-button" disabled={busy} onClick={() => decideApproval('requirements_approval', 'rejected')}>Reject draft</button></div>
        </section>}

        {run.pending_action?.kind === 'retry_design' && <section className="review-panel">
          <h3>Design generation paused</h3>
          <p>{lastError?.code === 'DESIGN_GENERATION_FAILED'
            ? lastError.message
            : 'Your requirements approval is saved. You can retry the design for this run.'}</p>
          <button className="action-button" disabled={busy} onClick={retryDesign}>{busy ? 'Generating design…' : 'Retry design generation'}</button>
        </section>}

        {run.design_spec && <section className="design-panel">
          <div className="eyebrow">DESIGN SPECIFICATION</div>
          <h3>{run.design_spec.summary}</h3>
          <div className="design-navigation"><strong>Navigation</strong><div>{run.design_spec.navigation.map(item => <span key={item}>{item}</span>)}</div></div>
          <div className="design-pages"><strong>Page previews</strong>{run.design_spec.pages.map(page => <article className="design-page" key={page.id}>
            <div className="design-page-title"><h4>{page.title}</h4><small>{page.purpose}</small></div>
            {page.sections.map(section => <div className="design-section" key={section.name}><strong>{section.name}</strong><small>{section.purpose}</small><div>{section.components.map(component => <span key={component}>{component}</span>)}</div></div>)}
          </article>)}</div>
          <DesignList title="Shared components" values={run.design_spec.shared_components} />
          <div className="design-system"><strong>Design system proposal</strong><p>{run.design_spec.design_system.brand_direction}</p><div className="color-swatches">{Object.entries(run.design_spec.design_system.colors).map(([name, color]) => <span key={name}><i style={{ backgroundColor: color }} />{name}<small>{color}</small></span>)}</div><p>{Object.entries(run.design_spec.design_system.typography).map(([key, value]) => `${key}: ${value}`).join(' · ')}</p><p>{run.design_spec.design_system.spacing_and_shape}</p></div>
          <div className="responsive-grid"><div><strong>Mobile</strong><p>{run.design_spec.responsive_behavior.mobile}</p></div><div><strong>Tablet</strong><p>{run.design_spec.responsive_behavior.tablet}</p></div><div><strong>Desktop</strong><p>{run.design_spec.responsive_behavior.desktop}</p></div></div>
          {run.design_spec.user_flows.map(flow => <div className="flow-card" key={flow.name}><strong>{flow.name}</strong><ol>{flow.steps.map((step, index) => <li key={`${flow.name}-${index}`}>{step}</li>)}</ol><small>{flow.completion}</small></div>)}
          <DesignList title="States and errors" values={run.design_spec.states_and_errors.map(item => `${item.area} · ${item.state}: ${item.user_feedback}`)} />
          <DesignList title="Assumptions" values={run.design_spec.assumptions} />
          <DesignList title="Open design decisions" values={run.design_spec.open_questions} />
        </section>}

        {needsDesignApproval && <section className="review-panel">
          <h3>Review the design specification</h3>
          <p>Approve it to make this design the input for the Jira planning milestone. Suggested styles and unresolved questions are labeled above.</p>
          <label className="question"><strong>Request design changes</strong><small>Describe edits; the workflow allows at most two automated revision passes.</small><textarea value={feedback} onChange={event => setFeedback(event.target.value)} placeholder="Optional unless requesting changes" /></label>
          <div className="approval-actions"><button className="action-button" disabled={busy} onClick={() => decideApproval('design_approval', 'approved')}>Approve design</button>{canRequestChanges && <button className="secondary-button" disabled={busy || !feedback.trim()} onClick={() => decideApproval('design_approval', 'changes_requested')}>Request changes</button>}<button className="text-button" disabled={busy} onClick={() => decideApproval('design_approval', 'rejected')}>Reject design</button></div>
        </section>}

        {run.jira_plan && <section className="jira-panel">
          <div className="eyebrow">JIRA DELIVERY PLAN</div>
          <h3>{run.jira_plan.epic_summary}</h3>
          <p>{run.jira_plan.epic_description}</p>
          {run.jira_plan.stories.map((story, index) => <article className="jira-story" key={`${index}-${story.summary}`}>
            <div><span className="jira-index">STORY {String(index + 1).padStart(2, '0')}</span><h4>{story.summary}</h4></div>
            <p>{story.description}</p>
            <RequirementList title="Acceptance criteria" values={story.acceptance_criteria} />
            <div className="jira-tasks"><strong>Engineering tasks</strong>{story.tasks.map((task, taskIndex) => <div className="jira-task" key={`${taskIndex}-${task.summary}`}>
              <strong>{task.summary}</strong><p>{task.description}</p>
              {task.workstream && <p><strong>Workstream</strong> · {jiraWorkstreamLabels[task.workstream]}</p>}
              {!!task.requirement_ids?.length && <p><strong>Linked requirements</strong> · {task.requirement_ids.map((id, index) => <span key={id}>
                {index > 0 && ', '}
                {jiraRequirementIds.has(id) ? <a href={`#jira-requirement-${encodeURIComponent(id)}`}><code>{id}</code></a> : <code>{id}</code>}
              </span>)}</p>}
              <ul>{task.acceptance_criteria.map((criterion, criterionIndex) => {
                const evidence = task.acceptance_evidence?.[criterionIndex]
                return <li key={evidence?.criterion_id ?? `${criterionIndex}-${criterion}`}>{criterion}
                  {evidence && <small> · {evidenceLabels[evidence.evidence_type]} · {evidence.target}
                    {evidence.source_paths?.length ? <> · {evidence.source_paths.join(', ')}</>
                      : evidence.check_id ? <> · {evidence.check_id}</>
                      : evidence.evidence_type !== 'manual' && <> · Binding required</>}</small>}
                </li>
              })}</ul>
            </div>)}</div>
          </article>)}
          {jiraRequirementCatalog.length > 0 && <div className="requirement-list">
            <strong>Requirement catalog</strong>
            <ul>{jiraRequirementCatalog.map(requirement => {
              const workstream = requirement.required_workstream && <small> · Required workstream {jiraWorkstreamLabels[requirement.required_workstream]}</small>
              const designGroup = requirement.source.startsWith('design.') && requirement.source !== 'design.summary'
              return <li key={requirement.id} id={`jira-requirement-${requirement.id}`}>
                {designGroup ? <details>
                  <summary><code>{requirement.id}</code> · Approved design · {requirement.source.slice('design.'.length).replaceAll('_', ' ')}{workstream}</summary>
                  <p style={{ overflowWrap: 'anywhere' }}>{requirement.text}</p>
                </details> : <><code>{requirement.id}</code> · {requirement.text}{workstream}</>}
              </li>
            })}</ul>
          </div>}
          <RequirementList title="Planning notes" values={run.jira_plan.planning_notes} />
          {jiraApproval && <section className="review-panel jira-approval">
            <h3>Review before creating Jira issues</h3>
            <p>This plan contains one epic, {run.jira_plan.stories.length} stories, and their engineering subtasks.{run.jira_project_key && <> Drafted for Jira project <code>{run.jira_project_key}</code>.</>}</p>
            {!run.integrations?.jira_configured && <p className="integration-notice">Jira is not configured yet. Add JIRA_BASE_URL, JIRA_EMAIL, JIRA_API_TOKEN, and JIRA_PROJECT_KEY to the .env file in the repository root, then restart the API. The plan stays saved while you configure access.</p>}
            {run.integrations?.jira_configured && run.integrations.jira_destination_changed && <p className="integration-notice">This draft needs a review for the configured Jira project. Request a plan revision or restore the original destination.</p>}
            {(run.jira_plan_revision_count ?? 0) < 2 && <label className="question"><strong>Request plan changes</strong><small>{run.integrations?.jira_revision_help ?? 'Explain any scope or acceptance-criteria changes.'}</small><textarea value={feedback} onChange={event => setFeedback(event.target.value)} placeholder="Optional unless requesting changes" /></label>}
            <div className="approval-actions"><button className="action-button" disabled={busy || !run.integrations?.jira_configured || run.integrations.jira_destination_changed} onClick={() => decideApproval('jira_plan_approval', 'approved')}>Approve and create Jira issues</button>{canRequestChanges && <button className="secondary-button" disabled={busy || !feedback.trim()} onClick={() => decideApproval('jira_plan_approval', 'changes_requested')}>Request changes</button>}<button className="text-button" disabled={busy} onClick={() => decideApproval('jira_plan_approval', 'rejected')}>Reject plan</button></div>
          </section>}
        </section>}

        {confirmedJira?.issue_count ? <section className="jira-panel jira-created">
          <div className="eyebrow">{run.jira_issue_map ? 'JIRA ISSUES CREATED' : 'CONFIRMED JIRA ISSUES SO FAR'} · {confirmedJira.issue_count} ITEMS</div>
          <h3>Project {confirmedJira.project_key}</h3>
          {confirmedJira.epic && <JiraIssueLink baseUrl={confirmedJira.jira_base_url} issue={confirmedJira.epic} label="EPIC" />}
          {confirmedJira.stories.map(story => <article className="jira-created-story" key={story.key}>
            <JiraIssueLink baseUrl={confirmedJira.jira_base_url} issue={story} label="STORY" />
            {story.tasks?.map(task => <JiraIssueLink key={task.key} baseUrl={confirmedJira.jira_base_url} issue={task} label="TASK" />)}
          </article>)}
        </section> : null}

        {run.architecture && <section className="review-panel">
          <div className="eyebrow">TECHNICAL ARCHITECTURE</div>
          <h3>Build approach</h3>
          <p>{run.architecture.summary}</p>
          <div className="responsive-grid"><div><strong>Frontend</strong><p>{run.architecture.frontend}</p></div><div><strong>Backend</strong><p>{run.architecture.backend}</p></div><div><strong>Data</strong><p>{run.architecture.data_storage}</p></div></div>
          <RequirementList title="Testing strategy" values={run.architecture.testing_strategy} />
          <RequirementList title="Repository structure" values={run.architecture.repository_structure.map(item => `${item.path} — ${item.purpose}`)} />
          <RequirementList title="Architecture decisions" values={run.architecture.decisions.map(item => `${item.title}: ${item.rationale}`)} />
          <div className="requirement-list">
            <strong>Jira tasks queued for individual implementation</strong>
            <ol>
              {run.architecture.implementation_plan.map(task => <li key={task.jira_task_key}>
                {confirmedJira ? <a
                  href={jiraIssueUrl(confirmedJira.jira_base_url, task.jira_task_key)}
                  target="_blank"
                  rel="noreferrer"
                  title={`Open ${task.jira_task_key} in Jira`}
                >{task.summary} <span aria-hidden="true">↗</span></a> : task.summary}
              </li>)}
            </ol>
          </div>
          {needsArchitectureApproval && <>
            <p>Review and approve this architecture before any code-generation API calls. Code generation requires OpenAI API billing and an API key.</p>
            <label className="question"><strong>Request architecture changes</strong><small>Explain the changes before requesting a revision.</small><textarea value={feedback} onChange={event => setFeedback(event.target.value)} placeholder="Optional unless requesting changes" /></label>
            <div className="approval-actions"><button className="action-button" disabled={busy} onClick={() => decideApproval('architecture_approval', 'approved')}>Approve architecture and start coding</button>{canRequestChanges && <button className="secondary-button" disabled={busy || !feedback.trim()} onClick={() => decideApproval('architecture_approval', 'changes_requested')}>Request changes</button>}<button className="text-button" disabled={busy} onClick={() => decideApproval('architecture_approval', 'rejected')}>Reject architecture</button></div>
          </>}
        </section>}

        {run.coding_tasks && <section className="review-panel">
          <div className="eyebrow">TASK-BY-TASK IMPLEMENTATION</div>
          <h3>{run.coding_task_index ?? 0} of {run.coding_tasks.length} Jira tasks implemented</h3>
          {run.coding_workspace_path && <p>Isolated workspace: <code>{run.coding_workspace_path}</code></p>}
          <ol>{run.coding_tasks.map(task => <li key={task.jira_task_key}><code>{task.jira_task_key}</code> {task.summary} — {task.status.replaceAll('_', ' ')}{task.implementation_summary ? `: ${task.implementation_summary}` : ''}</li>)}</ol>
          {run.coding_results?.map(result => <div className="requirement-list" key={result.jira_task_key}><strong>{result.jira_task_key}: {result.summary}</strong><p>{result.retrieval ?? 'RAG'} retrieved context from {result.retrieved_sources?.length ?? 0} file(s), indexing {result.indexed_chunks ?? 0} code chunk(s).</p>{result.retrieved_sources?.map(source => <p key={`${result.jira_task_key}-${source.path}`}><code>{source.path}:{source.start_line}-{source.end_line}</code>{source.score != null && ` · relevance ${source.score.toFixed(2)}`}</p>)}<ul>{result.files.map(file => <li key={file.path}><code>{file.path}</code> — {file.purpose}</li>)}</ul></div>)}
          {recovery === 'retry_coding' && <button className="secondary-button retry-button" disabled={busy} onClick={retryCoding}>{busy ? 'Retrying…' : 'Retry current coding task'}</button>}
          {recovery === 'recover_coding' && <>
            <p>Automated retries are exhausted. After checking the backend error and API billing, you can authorize one recovery attempt for this task. It may use API credits.</p>
            <button className="secondary-button retry-button" disabled={busy} onClick={recoverCoding}>{busy ? 'Resuming…' : 'Resume after investigation'}</button>
          </>}
        </section>}

        {verifying && <p role="status" className="completion-note">{step || run.verification_activity || 'Requesting verification…'}</p>}
        {run.verification_pending && !verifying && <section className="review-panel">
          <h3>Verification is ready to resume</h3>
          <button className="action-button" disabled={busy} onClick={() => runVerification()}>Resume verification</button>
        </section>}
        {run.status === 'completed' && run.current_stage === 'coding' && <section className="review-panel">
          <div className="eyebrow">MILESTONE 6 · TEST AND REVIEW</div>
          <h3>Coding is complete. Verify the saved workspace.</h3>
          <p>This runs the project’s configured checks in disposable containers, then compares the results and source files with the Jira acceptance criteria. Criteria review may use API credits when OpenAI is configured.</p>
          <button className="action-button" disabled={busy} onClick={() => runVerification()}>{verifying ? 'Running checks…' : 'Run tests and review'}</button>
        </section>}
        {run.verification_results && <section ref={verificationPanel} className="review-panel verification-panel">
          <div className="eyebrow">{run.verification_after_setup || run.wordpress_setup?.first_check || verifying ? 'PREVIOUS VERIFICATION' : 'VERIFICATION'} · {verificationStatusLabels[run.verification_results.status] ?? run.verification_results.status.replaceAll('_', ' ')}</div>
          {run.verification_results.workspace_digest
            ? <p>Workspace snapshot <code>{run.verification_results.workspace_digest.slice(0, 12)}</code>. Reverify after editing the workspace.</p>
            : <p>This saved report has no workspace snapshot digest. Reverify to confirm the evidence.</p>}
          {run.verification_after_setup && !verifying && <div role="status" className="requirement-list">
            <strong>Frontend setup is ready</strong>
            <p>The report below predates setup. Install the dependencies in a second terminal, then select “Verify frontend setup”.</p>
            <pre>{`cd '${run.frontend_setup_path?.replaceAll("'", "'\\''")}'
npm install --ignore-scripts`}</pre>
          </div>}
          {run.verification_after_setup && <button className="action-button" disabled={busy} onClick={() => runVerification(true)}>{verifying ? (step || 'Running checks…') : 'Verify frontend setup'}</button>}
          {run.wordpress_setup && <div className="requirement-list">
            <strong>WordPress theme · {run.wordpress_setup.themes.join(', ')}</strong>
            {run.wordpress_setup.dependency_recheck && <p>The previous check ran without WooCommerce. Select “Verify WordPress theme” to check the saved theme with the plugin active.</p>}
            {run.wordpress_setup.order_check_pending && <p>Test a cart quantity change and the stock balance after processing a guest order in a temporary shop.</p>}
            <p>The smoke test parses PHP, activates the theme in a temporary WordPress site and renders its home page. Checkout and email delivery need separate tests.</p>
            {!run.wordpress_setup.ready && <>
              <p>Start Docker and build the verification image, then return here to run the theme checks.</p>
              <pre>{run.wordpress_setup.install_command}</pre>
            </>}
            {!run.verification_pending &&
              <button className="action-button" disabled={busy} onClick={() => runVerification(true)}>{verifying ? (step || 'Verifying theme…') : run.verification_results.status === 'passed' || (run.retry_counts?.verification ?? 0) >= 2 && !run.wordpress_setup.first_check ? 'Reverify edited workspace' : run.wordpress_setup.order_check_pending ? 'Verify cart and stock' : 'Verify WordPress theme'}</button>}
          </div>}
          {run.wordpress_setup?.local_preview_available && <div className="requirement-list">
            <strong>Local storefront preview</strong>
            <p>In a new terminal at the platform repository root, run the command below. Keep it open while browsing the temporary shop.</p>
            <pre>{`PYTHONPATH=backend ./backend/.venv/bin/python -m app.services.wordpress_preview ${run.run_id}`}</pre>
            <button className="secondary-button" disabled={busy} onClick={() => updateEvidence('preview')}>
              {verificationAction === 'preview' ? 'Checking home page…' : 'Verify local preview'}
            </button>
            {run.verification_results.local_preview && <p>
              <a href={run.verification_results.local_preview.url} target="_blank" rel="noreferrer">Open local storefront ↗</a>
              {' · Last verified '}{new Date(run.verification_results.local_preview.verified_at).toLocaleString()}
            </p>}
            <p>The hosted preview, checkout, and email delivery require separate checks.</p>
          </div>}
          <h3>Test and build checks</h3>
          {run.test_results?.checks.map((check, index) => <details className="requirement-list verification-check" key={`${check.name}-${index}`}>
            <summary><strong>{check.name}</strong><span className={`verification-status ${check.status}`}>{check.status}</span><small>{check.summary}</small></summary>
            {check.command && <p>Command: <code>{check.command.join(' ')}</code></p>}
            {check.duration_ms !== undefined && <p>Duration: {(check.duration_ms / 1000).toFixed(1)}s</p>}
            {check.output && <pre>{check.output}</pre>}
          </details>)}
          <h3>Jira acceptance criteria</h3>
          {run.acceptance_evidence_action && !run.verification_pending && <div className="requirement-list">
            <p>Use the checks recorded for this run.{run.acceptance_evidence_action.source_criteria_count > 0 &&
              ` One model call will check the matching workspace snapshot for ${run.acceptance_evidence_action.source_criteria_count} criteria with missing citations.`}</p>
            <button className="secondary-button" disabled={busy} onClick={() => updateEvidence('evidence')}>{verificationAction === 'evidence' ? 'Updating evidence…' : 'Update acceptance evidence'}</button>
          </div>}
          {run.verification_results.source_evidence_note && <p role="status">{run.verification_results.source_evidence_note}</p>}
          {run.acceptance_criteria_results?.length ? run.acceptance_criteria_results.map((item, index) => <div className="requirement-list" key={`${item.jira_task_key}-${item.criterion_id ?? index}`}>
            {Boolean(item.evidence_checks?.length) && <small>Runtime evidence · {item.evidence_checks?.join(', ')}</small>}
            {item.evidence_type && <small>{evidenceLabels[item.evidence_type]} · {item.target}{item.source_paths?.length ? <> · {item.source_paths.join(', ')}</> : item.check_id ? <> · {item.check_id}</> : null}</small>}
            <strong><code>{item.jira_task_key}</code> · {criterionStatusLabel(item, run.verification_results?.workspace_digest)}</strong><p>{item.criterion}</p><small>{item.explanation}</small>
            {Boolean(item.evidence_snippets?.length) ? <details><summary>Show cited source</summary>
              {item.evidence_snippets?.map((excerpt, index) => <div key={`${excerpt.path}-${index}`}><code>{excerpt.path}</code><pre>{excerpt.quote}</pre></div>)}
            </details> : item.evidence_paths.length > 0 && <p>Evidence: {item.evidence_paths.map(path => <code key={path}>{path} </code>)}</p>}
          </div>) : <p>No Jira acceptance criteria were available for automated review.</p>}
          {run.verification_results.criteria_review_reason && <p>{run.verification_results.criteria_review_reason}</p>}
          {run.verification_results.status !== 'passed' && run.current_stage === 'verification' && !run.frontend_setup_path && run.verification_results.frontend_bootstrap_available && <div className="requirement-list">
            <strong>Missing frontend project setup?</strong>
            <p>If the report says no test/build command was found, add the standard React/Vite shell to this saved workspace. It creates only missing setup files and preserves the generated pages.</p>
            <button className="secondary-button" disabled={busy} onClick={createFrontendScaffold}>{verificationAction === 'setup' ? 'Adding setup…' : 'Add frontend project setup'}</button>
          </div>}
          {!run.verification_pending && !run.verification_after_setup && !run.wordpress_setup && <button className="secondary-button retry-button" disabled={busy} onClick={() => runVerification(true)}>{verifying ? (step || 'Running checks…') : run.verification_results.status === 'passed' || (run.retry_counts?.verification ?? 0) >= 2 ? 'Reverify edited workspace' : 'Rerun checks after reviewing'}</button>}
          {run.verification_results.status === 'passed' && <p className="completion-note">Checks passed and each acceptance criterion has recorded evidence.</p>}
        </section>}
        {run.status === 'completed' && !run.jira_issue_map && <p className="completion-note">Design approved. This run is ready for Jira planning.</p>}
        {(recovery === 'retry_jira_plan' || recovery === 'retry_jira_creation' || recovery === 'retry_architecture' || recovery === 'resume_workflow') && <button className="secondary-button retry-button" disabled={busy || (recovery === 'retry_jira_creation' && !run.integrations?.jira_configured)} onClick={() => retryDelivery(recovery)}>{busy ? 'Retrying…' : recovery === 'retry_jira_creation' && lastError?.code === 'JIRA_OUTCOME_UNKNOWN' ? 'Reconcile Jira issues' : deliveryRecovery[recovery].label}</button>}
        {run.status === 'failed' && run.pending_action?.kind !== 'retry_design' && <p className="error" role="alert">{lastError?.message ?? 'The workflow failed. Review its error details before continuing.'}</p>}
      </section>}
    </section>
    <footer>Human approval at every important step <span>·</span> Your work stays yours</footer>
  </main>
}

function RequirementList({ title, values }: { title: string; values: string[] }) {
  if (!values.length) return null
  return <div className="requirement-list"><strong>{title}</strong><ul>{values.map((value, index) => <li key={`${title}-${index}`}>{value}</li>)}</ul></div>
}

function DesignList({ title, values }: { title: string; values: string[] }) {
  if (!values.length) return null
  return <div className="requirement-list"><strong>{title}</strong><ul>{values.map((value, index) => <li key={`${title}-${index}`}>{value}</li>)}</ul></div>
}

function jiraIssueUrl(baseUrl: string, issueKey: string) {
  return `${baseUrl.replace(/\/$/, '')}/browse/${encodeURIComponent(issueKey)}`
}

function JiraIssueLink({ baseUrl, issue, label }: { baseUrl: string; issue: JiraIssue; label: string }) {
  return <div className="jira-issue-link">
    <a href={jiraIssueUrl(baseUrl, issue.key)} target="_blank" rel="noreferrer">
      <strong>{issue.summary}</strong> <span aria-hidden="true">↗</span>{' '}
      <small className="jira-index">{label} · <code>{issue.key}</code></small>
    </a>
  </div>
}
