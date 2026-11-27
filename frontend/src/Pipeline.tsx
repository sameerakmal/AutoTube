import { useState } from 'react'
import { GitBranch, Play, Plus } from 'lucide-react'
import { Link, useParams } from 'react-router-dom'
import { api, useAction, useData } from './api'
import type { Checkpoint, Run, RunDetail, RunError, Script, VideoDetail } from './types'
import { Data, date, Empty, Feedback, Heading, human, Pager, Panel, Pill } from './ui'

export function CheckpointLog({ items }: { items: Checkpoint[] }) {
  if (!items.length) return <Empty title="No checkpoints saved">Checkpoints appear after LangGraph executes a step.</Empty>
  return <ol className="timeline">{items.map((item) => <li key={item.id}>
    <div className="timeline-icon"><GitBranch size={15} /></div>
    <div><strong>{human(item.stage)}</strong><p>{item.next.length ? 'Routed to ' + item.next.map(human).join(', ') : 'No next node recorded'}</p>
      {item.status && <p>{human(item.status)}</p>}
      <code title={item.id}>{item.id.slice(0, 13)}</code></div>
    <time dateTime={item.timestamp}>{date(item.timestamp)}</time>
  </li>)}</ol>
}

export function Diagnostics({ errors, retries }: { errors: RunError[]; retries: Record<string, number> }) {
  return <div className="stack">
    {Object.entries(retries).length > 0 && <ul className="detail-list">{Object.entries(retries).map(([stage, count]) =>
      <li key={stage}>{human(stage)} <strong>{count} {count === 1 ? 'retry' : 'retries'}</strong></li>)}</ul>}
    {errors.map((error, index) => <div className="notice error" key={index}>
      <div><strong>{human(error.code)}</strong><p>{error.message}</p><small>{human(error.stage)} · {error.retryable ? 'Retryable' : 'Terminal'}</small></div>
    </div>)}
  </div>
}

function Critic({ script, index }: { script: Script; index: number }) {
  const critic = script.evaluation
  return <details open={index === 0} className="disclosure"><summary>Script evaluation {critic ? '· ' + critic.score + '/100' : '· Pending'}</summary>
    {critic && <div className="stack">
      <Pill value={critic.passed ? 'approved' : 'rejected'} />
      {critic.revision_target && <p>Revision route · {human(critic.revision_target)}</p>}
      <ul className="detail-list">{critic.review.segments.map((segment) => <li key={segment.segment_id}>
        <strong>{human(segment.segment_id)} · {human(segment.verdict)}</strong><p>{segment.reason}</p></li>)}
        {[...critic.issues, ...critic.review.improvements].map((item, index) => <li key={index}>{item}</li>)}
      </ul>
    </div>}
  </details>
}

export function ProductionPipeline({ id }: { id: string }) {
  const video = useData<VideoDetail>('/dashboard/media/' + id, 5_000)
  const resume = useAction(() => api('/dashboard/media/' + id + '/resume', { method: 'POST' }))
  return <Data query={video}>{(data) => <>
    <div className="panel-body stack">
      <div className="split"><Pill value={data.status} />
        {data.resumable && !data.busy && <button className="button" onClick={() => resume.mutate()} disabled={resume.isPending}><Play size={16} />Resume production</button>}
      </div>
      <Feedback error={resume.error} success={resume.isSuccess ? 'Production recovery requested.' : undefined} />
      {data.next && <p>Next recovery stage · {human(data.next)}</p>}
      <Diagnostics errors={data.errors} retries={data.retries} />
    </div>
    <CheckpointLog items={data.checkpoints} />
    {data.publication_status && <div className="panel-body split">
      <Link to={'/approvals/' + data.id}>Publication revision {data.revision}</Link>
      <Pill value={data.publication_status} />
    </div>}
    {data.review_checkpoints.length > 0 && <details className="panel-body">
      <summary>Review checkpoints</summary><CheckpointLog items={data.review_checkpoints} />
    </details>}
  </>}</Data>
}

function WorkflowDetail({ id }: { id: string }) {
  const run = useData<RunDetail>('/dashboard/runs/' + id, 4_000)
  const resume = useAction(() => api('/dashboard/runs/' + id + '/resume', { method: 'POST' }))
  return <Data query={run}>{(data) => <>
    <Link className="back-link" to="/pipeline">All workflows</Link>
    <div className="split record-heading"><div><h2>{data.topic ?? 'Automatic topic selection'}</h2>
      <p className="muted">{human(data.mode)} · {date(data.created_at)}</p></div>
      {data.resumable && <button className="button primary" disabled={resume.isPending} onClick={() => resume.mutate()}><Play size={16} />Resume workflow</button>}
    </div>
    <Feedback error={resume.error} success={resume.isSuccess ? 'Workflow recovery requested.' : undefined} />
    <div className="overview-grid">
      <div className="stack">
        <Panel title="Research checkpoints" action={<Pill value={data.status} />}>
          <CheckpointLog items={data.checkpoints} />
        </Panel>
        {data.videos.map((item) => <Panel key={item.id} title={'Production · ' + human(item.stage)}
          action={<Link to={'/library/' + item.id}>View video</Link>}><ProductionPipeline id={item.id} /></Panel>)}
      </div>
      <div className="stack">
        <Panel title="Decisions and retries">
          <div className="panel-body stack">
            <div className="split"><strong>{human(data.stage)}</strong>{data.busy && <Pill value="running" />}</div>
            {data.decision && <p>{data.decision}</p>}
            {data.unavailable && <div className="notice error">{data.unavailable}</div>}
            {data.dispatch_error && <div className="notice error" role="alert">{data.dispatch_error.message}</div>}
            <Diagnostics errors={data.errors} retries={data.retries} />
            {data.notes.length > 0 && <section aria-label="Research activity">
              <h3>Research activity</h3>
              <ol className="stack">
                {data.notes.map((note, index) => <li className="muted" key={index}>{note}</li>)}
              </ol>
            </section>}
          </div>
        </Panel>
        <Panel title="Critic feedback"><div className="panel-body stack">
          {data.scripts.length ? [...data.scripts].reverse().map((script, index) => <Critic key={index} script={script} index={index} />)
            : <Empty title="No scripts evaluated yet" />}
        </div></Panel>
      </div>
    </div>
  </>}</Data>
}

export function PipelinePage() {
  const { runId } = useParams()
  const [page, setPage] = useState(0)
  const runs = useData<Run[]>('/dashboard/runs?page=' + page, 5_000, !runId)
  return <>
    <Heading title="Agent Pipeline" description="Inspect LangGraph execution, routing, checkpoints, and critic decisions."
      action={<Link className="button primary" to="/studio"><Plus size={17} />New Short</Link>} />
    {runId ? <WorkflowDetail key={runId} id={runId} /> : <Panel title="Workflow runs"><Data query={runs}>{(items) => <>
      {items.length ? <div className="table-wrap"><table><thead><tr><th>Topic</th><th>Status</th><th>Stage</th><th>Updated</th></tr></thead>
        <tbody>{items.map((item) => <tr key={item.id}><td><Link to={'/pipeline/' + item.id}>{item.topic ?? 'Automatic topic selection'}</Link>
          <div className="muted">{human(item.mode)}</div></td><td data-label="Status"><Pill value={item.status} /></td>
          <td data-label="Stage">{human(item.stage)}</td><td data-label="Updated">{date(item.updated_at)}</td></tr>)}</tbody></table></div>
        : <Empty title="No workflows on this page" />}
      <Pager page={page} count={items.length} size={30} change={setPage} />
    </>}</Data></Panel>}
  </>
}
