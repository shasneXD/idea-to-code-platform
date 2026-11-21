import { useState } from 'react'

const stages = ['Requirements', 'Design', 'Jira plan', 'Code', 'Review', 'Deploy']
const apiBase = import.meta.env.VITE_API_URL ?? 'http://localhost:8000'

type Run = { run_id: string; status: string; current_stage: string; idea: string }

export default function App() {
  const [idea, setIdea] = useState('')
  const [run, setRun] = useState<Run | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  async function startRun(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setBusy(true)
    setError('')
    try {
      const response = await fetch(`${apiBase}/api/runs`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ idea }),
      })
      if (!response.ok) throw new Error(`API returned ${response.status}`)
      setRun(await response.json() as Run)
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Could not start a run')
    } finally {
      setBusy(false)
    }
  }

  return <main className="shell">
    <header className="topbar"><a className="brand" href="/" aria-label="Idea to Code home"><span className="brand-icon">✳</span> idea<span>to</span>code</a><span className="status-pill"><i /> WORKSPACE READY</span></header>
    <section className="hero">
      <div className="eyebrow"><span /> YOUR IDEA, ENGINEERED</div>
      <h1>From a spark to<br /><em>something real.</em></h1>
      <p className="intro">Describe what you want to build. Follow every decision from product requirements to a tested, deployed application.</p>
      <div className="journey" aria-label="Build workflow">{stages.map((stage, index) => <div className="journey-step" key={stage}><span className={index === 0 ? 'step-number active' : 'step-number'}>{String(index + 1).padStart(2, '0')}</span><span>{stage}</span>{index < stages.length - 1 && <b>—</b>}</div>)}</div>
      <form className="idea-card" onSubmit={startRun}>
        <label htmlFor="idea">WHAT WOULD YOU LIKE TO CREATE?</label>
        <textarea id="idea" value={idea} onChange={event => setIdea(event.target.value)} minLength={8} maxLength={4000} placeholder="For example: Create a website for my flower shop, where customers can browse seasonal bouquets and place an order…" required />
        <div className="form-footer"><span>Start with the rough idea. We’ll clarify the details together.</span><button disabled={busy || idea.trim().length < 8}>{busy ? 'Starting…' : <>Start building <span>↗</span></>}</button></div>
      </form>
      {error && <p className="error" role="alert">{error}. Confirm the API is running at {apiBase}.</p>}
      {run && <section className="run-card" aria-live="polite"><div><div className="eyebrow">RUN STARTED</div><h2>{run.idea}</h2><p>Run ID <code>{run.run_id}</code></p></div><div className="run-state"><span>{run.status.replaceAll('_', ' ')}</span><small>Next: {run.current_stage}</small></div></section>}
    </section>
    <footer>Human approval at every important step <span>·</span> Your work stays yours</footer>
  </main>
}
