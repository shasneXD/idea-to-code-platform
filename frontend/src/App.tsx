import { useState } from 'react'

const stages = ['Requirements', 'Design', 'Jira plan', 'Code', 'Review', 'Deploy']
const apiBase = import.meta.env.VITE_API_URL ?? 'http://localhost:8000'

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
type PendingAction = {
  kind: 'clarification' | 'requirements_approval' | 'design_approval'
  questions?: Clarification[]
}
type Run = {
  run_id: string
  status: string
  current_stage: string
  idea: string
  requirements?: RequirementDraft
  design_spec?: DesignSpec
  design_approved?: boolean
  clarification_questions: Clarification[]
  pending_action: PendingAction | null
  errors?: { code: string; message: string }[]
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${apiBase}${path}`, {
    ...init,
    headers: { 'Content-Type': 'application/json', ...init?.headers },
  })
  if (!response.ok) {
    const detail = await response.json().catch(() => null) as { detail?: string | { message?: string } } | null
    const message = typeof detail?.detail === 'string' ? detail.detail : detail?.detail?.message
    throw new Error(message ?? `API returned ${response.status}`)
  }
  return response.json() as Promise<T>
}

export default function App() {
  const [idea, setIdea] = useState('')
  const [run, setRun] = useState<Run | null>(null)
  const [answers, setAnswers] = useState<Record<string, string>>({})
  const [feedback, setFeedback] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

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

  async function decideRequirements(decision: 'approved' | 'changes_requested' | 'rejected') {
    if (!run) return
    setBusy(true)
    setError('')
    try {
      const updated = await request<Run>(`/api/runs/${run.run_id}/requirements/approval`, {
        method: 'POST',
        body: JSON.stringify({ decision, feedback }),
      })
      setRun(updated)
      setFeedback('')
      setAnswers(Object.fromEntries(updated.clarification_questions.map(question => [question.id, ''])))
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Could not update the requirements')
    } finally {
      setBusy(false)
    }
  }

  async function decideDesign(decision: 'approved' | 'changes_requested' | 'rejected') {
    if (!run) return
    setBusy(true)
    setError('')
    try {
      const updated = await request<Run>(`/api/runs/${run.run_id}/design/approval`, {
        method: 'POST',
        body: JSON.stringify({ decision, feedback }),
      })
      setRun(updated)
      setFeedback('')
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Could not update the design')
    } finally {
      setBusy(false)
    }
  }

  const needsClarification = run?.pending_action?.kind === 'clarification'
  const needsApproval = run?.pending_action?.kind === 'requirements_approval'
  const needsDesignApproval = run?.pending_action?.kind === 'design_approval'
  const activeStage = run?.current_stage === 'design' ? 1 : 0

  return <main className="shell">
    <header className="topbar"><a className="brand" href="/" aria-label="Idea to Code home"><span className="brand-icon">✳</span> idea<span>to</span>code</a><span className="status-pill"><i /> WORKSPACE READY</span></header>
    <section className="hero">
      <div className="eyebrow"><span /> YOUR IDEA, ENGINEERED</div>
      <h1>From a spark to<br /><em>something real.</em></h1>
      <p className="intro">Describe what you want to build. Follow every decision from product requirements to a tested, deployed application.</p>
      <div className="journey" aria-label="Build workflow">{stages.map((stage, index) => <div className="journey-step" key={stage}><span className={index === activeStage ? 'step-number active' : 'step-number'}>{String(index + 1).padStart(2, '0')}</span><span>{stage}</span>{index < stages.length - 1 && <b>—</b>}</div>)}</div>
      <form className="idea-card" onSubmit={startRun}>
        <label htmlFor="idea">WHAT WOULD YOU LIKE TO CREATE?</label>
        <textarea id="idea" value={idea} onChange={event => setIdea(event.target.value)} minLength={8} maxLength={4000} placeholder="For example: Create a website for my flower shop, where customers can browse seasonal bouquets and place an order…" required />
        <div className="form-footer"><span>Start with the rough idea. We’ll clarify the details together.</span><button disabled={busy || idea.trim().length < 8}>{busy ? 'Starting…' : <>Start building <span>↗</span></>}</button></div>
      </form>
      {error && <p className="error" role="alert">{error}</p>}
      {run && <section className="run-card" aria-live="polite">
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
          <div className="approval-actions"><button className="action-button" disabled={busy} onClick={() => decideRequirements('approved')}>Approve requirements</button><button className="secondary-button" disabled={busy || !feedback.trim()} onClick={() => decideRequirements('changes_requested')}>Request changes</button><button className="text-button" disabled={busy} onClick={() => decideRequirements('rejected')}>Reject draft</button></div>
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
          <div className="approval-actions"><button className="action-button" disabled={busy} onClick={() => decideDesign('approved')}>Approve design</button><button className="secondary-button" disabled={busy || !feedback.trim()} onClick={() => decideDesign('changes_requested')}>Request changes</button><button className="text-button" disabled={busy} onClick={() => decideDesign('rejected')}>Reject design</button></div>
        </section>}

        {run.status === 'completed' && <p className="completion-note">Design approved. This run is ready for Jira planning.</p>}
        {run.status === 'failed' && <p className="error" role="alert">{run.errors?.[run.errors.length - 1]?.message ?? 'The workflow failed. Review its error details before continuing.'}</p>}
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
