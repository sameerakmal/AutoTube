import { useState } from 'react'
import type { FormEvent } from 'react'
import { Sparkles } from 'lucide-react'
import { Link } from 'react-router-dom'
import { api, useAction, useData } from './api'
import type { Strategy } from './types'
import { Data, date, Empty, Feedback, Heading, human, metric, Pager, Panel, Pill } from './ui'

function StrategyRun({ item }: { item: Strategy }) {
  const [choice, setChoice] = useState('0')
  const decide = useAction((body: { recommendation_index: number | null; note: string }) =>
    api('/dashboard/strategies/' + item.id + '/decision', { method: 'POST', body }))
  const decision = item.decision
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const note = String(new FormData(event.currentTarget).get('note')).trim()
    if (note) decide.mutate({ recommendation_index: choice === 'reject' ? null : Number(choice), note })
  }
  return <Panel title={'Recommendations · ' + date(item.created_at)} action={<Pill value={decision ?
    decision.recommendation_index === null ? 'rejected' : 'approved' : 'awaiting_approval'} />}>
    <div className="panel-body stack">
      <div className="split"><strong>Source · {human(item.provider)}</strong>{item.reason && <span className="muted">{human(item.reason)}</span>}</div>
      {item.recommendations.length === 0 ? <Empty title="No eligible recommendations" /> : <div className="dual-grid">
        {item.recommendations.map((recommendation, index) => <article className="recommendation" key={index}>
          <div className="split"><strong>{recommendation.topic}</strong>{decision?.recommendation_index === index && <Pill value="approved" />}</div>
          <p className="muted">{human(recommendation.intent)} · {recommendation.topic_family} · {recommendation.duration_seconds} s</p>
          <p><strong>Confidence</strong> {metric(recommendation.confidence * 100)}%</p>
          <p>{recommendation.rationale}</p>
          <p><strong>Hook</strong> {recommendation.hook}</p>
          <p><strong>Pacing and visuals</strong> {recommendation.pacing} · {recommendation.visual_style}</p>
          {recommendation.evidence_ids.length ? <details className="disclosure"><summary>Supporting YouTube snapshots</summary>
            <ul className="detail-list">{recommendation.evidence_ids.map((id) => {
              const snapshot = item.evidence[id]
              return snapshot && <li key={id}><strong>{date(snapshot.collected_at)}</strong>
                <p>Engaged views · {snapshot.metrics.engagedViews == null ? 'Unavailable' : metric(snapshot.metrics.engagedViews)}</p>
                <Link to={'/library/' + snapshot.video_id}>View Short</Link></li>
            })}</ul>
            {recommendation.observations.map((observation, index) => <p key={index}>
              {human(observation.dimension)} · {human(observation.status)} · {Object.entries(observation.groups)
                .map(([group, ids]) => group + ' (n = ' + ids.length + ')').join(', ')}
            </p>)}
          </details> : <p className="muted">Exploratory recommendation. Supporting YouTube data is unavailable.</p>}
        </article>)}
      </div>}
      <Feedback error={decide.error} success={decide.isSuccess ? 'Strategy decision saved.' : undefined} />
      {!decision && !!item.recommendations.length && <form className="stack decision-form" onSubmit={submit}>
        <label>Decision<select value={choice} onChange={(event) => setChoice(event.target.value)}>
          {item.recommendations.map((rec, index) => <option value={index} key={index}>Approve · {rec.topic}</option>)}
          <option value="reject">Reject recommendations</option>
        </select></label>
        <label>Decision note<input name="note" required maxLength={400} /></label>
        <button className="button primary" disabled={decide.isPending}>{decide.isPending ? 'Saving…' : 'Save decision'}</button>
      </form>}
      {decision && <div className="stack">
        <p><strong>Operator decision</strong> · {date(decision.decided_at)} · {decision.note}</p>
        {decision.recommendation_index !== null && <>
          <p>Choose this direction when starting a new live Short. It informs topic selection, the script, pacing, and visuals.</p>
          <Link className="button" to={'/studio?strategy=' + encodeURIComponent(item.id)}>Use in Content Studio</Link>
          {item.applied.length ? <ul className="detail-list">{item.applied.map((run) => <li key={run.id}>
            <Link to={'/studio/' + run.id}>{run.topic ?? 'Automatic topic selection'}</Link> · {date(run.created_at)}
          </li>)}</ul> : <p className="muted">No workflows have used this direction yet.</p>}
        </>}
      </div>}
    </div>
  </Panel>
}

export function StrategyPage() {
  const [page, setPage] = useState(0)
  const query = useData<Strategy[]>('/dashboard/strategies?page=' + page)
  const propose = useAction(() => api('/dashboard/strategies', { method: 'POST' }))
  return <>
    <Heading title="AI Strategy" description="Review editorial recommendations and trace where approved directions are used."
      action={<button className="button primary" disabled={propose.isPending} onClick={() => propose.mutate(undefined, { onSuccess: () => setPage(0) })}>
        <Sparkles size={17} />{propose.isPending ? 'Drafting…' : 'Draft recommendations'}
      </button>} />
    <Feedback error={propose.error} success={propose.isSuccess ? 'Recommendations drafted.' : undefined} />
    <Data query={query}>{(items) => <>
      {items.length ? items.map((item) => <StrategyRun key={item.id} item={item} />)
        : <Panel><Empty title="No strategy history on this page">Draft recommendations to review editorial experiments and any available YouTube evidence.</Empty></Panel>}
      <Pager page={page} count={items.length} size={15} change={setPage} />
    </>}</Data>
  </>
}
