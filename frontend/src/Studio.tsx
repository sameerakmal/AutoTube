import { useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { FileText, Plus } from 'lucide-react'
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { api, useAction, useData } from './api'
import type { Run, RunDetail, Script, Strategy, VideoDetail } from './types'
import { Data, date, Empty, Feedback, Heading, human, LinkOut, Panel, Pill, VideoPreview } from './ui'

export function ScriptText({ script }: { script: Script }) {
  const statements = [
    { label: 'Hook', ...script.draft.hook },
    ...script.draft.scenes.map((scene, index) => ({ label: 'Scene ' + (index + 1), ...scene })),
    { label: 'Closing', ...script.draft.closing },
  ]
  return <div className="stack">
    <ol className="detail-list">{statements.map((item) => <li key={item.label}>
      <strong>{item.label}</strong><p>{item.narration}</p>
      {item.evidence_ids.length > 0 && <span className="muted">Evidence {item.evidence_ids.join(', ')}</span>}
    </li>)}</ol>
    {script.evidence.length > 0 && <details className="disclosure"><summary>Verified excerpts</summary><ul className="detail-list">
      {script.evidence.map((item) => <li key={item.evidence_id}><strong>{item.evidence_id} · {item.source_id}</strong><p>{item.excerpt}</p></li>)}
    </ul></details>}
  </div>
}

function StartForm({ selectedStrategy }: { selectedStrategy: string | null }) {
  const [mode, setMode] = useState<'auto' | 'manual'>('auto')
  const [topic, setTopic] = useState('')
  const [strategy, setStrategy] = useState(selectedStrategy ?? '')
  const previous = useRef<{ intent: string; id: string } | null>(null)
  const navigate = useNavigate()
  const strategies = useData<Strategy[]>('/dashboard/strategies?approved=true')
  const generate = useAction((body: { request_id: string; topic?: string; strategy_id?: string }) =>
    api<{ id: string }>('/dashboard/runs', { method: 'POST', body }))

  function submit(event: FormEvent) {
    event.preventDefault()
    const input = mode === 'manual' ? { topic: topic.trim() } : strategy ? { strategy_id: strategy } : {}
    if (mode === 'manual' && !topic.trim()) return
    const intent = JSON.stringify(input)
    if (previous.current?.intent !== intent) previous.current = { intent, id: crypto.randomUUID() }
    generate.mutate({ request_id: previous.current.id, ...input }, { onSuccess: ({ id }) => navigate('/studio/' + id) })
  }

  return <Panel title="Generate a Short">
    <form className="panel-body stack" onSubmit={submit}>
      <fieldset className="choice-field">
        <legend>Topic selection</legend>
        <label className="radio-card"><input type="radio" name="mode" checked={mode === 'auto'} onChange={() => setMode('auto')} />
          <span><strong>Automatic</strong><small>Rank candidates from approved research sources.</small></span></label>
        <label className="radio-card"><input type="radio" name="mode" checked={mode === 'manual'} onChange={() => setMode('manual')} />
          <span><strong>Manual topic</strong><small>Research an idea you supply.</small></span></label>
      </fieldset>
      {mode === 'manual' ? <label>Topic<input value={topic} onChange={(event) => setTopic(event.target.value)}
        required maxLength={160} placeholder="Enter a topic for your Short" /></label> : <Data query={strategies}>{(items) => {
        const approved = items.filter((item) => item.decision?.recommendation_index != null)
        return <label>Approved strategy<select value={strategy} onChange={(event) => setStrategy(event.target.value)}>
          <option value="">Use channel settings</option>
          {strategy && !approved.some((item) => item.id === strategy) && <option value={strategy}>Selected approved strategy</option>}
          {approved.map((item) => <option value={item.id} key={item.id}>{item.recommendations[item.decision!.recommendation_index!]?.topic}</option>)}
        </select></label>
      }}</Data>}
      <p className="muted">Generation runs through research, script review, and render QA. Completed dashboard runs stage a draft for review.</p>
      <Feedback error={generate.error} />
      <button className="button primary" disabled={generate.isPending}><Plus size={17} />{generate.isPending ? 'Starting…' : 'Start generation'}</button>
    </form>
  </Panel>
}

export function StudioMedia({ id }: { id: string }) {
  const query = useData<VideoDetail>('/dashboard/media/' + id, 5_000)
  return <Data query={query}>{(video) => <>
    <Panel title="Video preview" action={<Pill value={video.status} />}>
      <div className="panel-body stack">
        <VideoPreview url={video.preview_url} poster={video.thumbnail_url} />
        <Link to={'/approvals/' + video.id}>Review and edit metadata</Link>
      </div>
    </Panel>
    {video.narration && <Panel title="Narration"><div className="panel-body stack">
      <p>{human(video.narration.engine)} · {video.narration.voice} · {video.narration.seconds.toFixed(1)} s</p>
      <audio controls preload="none" src={video.narration.url} aria-label="Narration preview" />
    </div></Panel>}
    <Panel title="Visuals">{video.visuals.length ? <div className="visual-grid panel-body">
      {video.visuals.map((visual, index) => <figure key={visual.url}>
        {visual.kind === 'still' ? <img src={visual.url} alt={visual.title ?? human(visual.segment)} loading="lazy" />
          : <video src={visual.url} controls preload="metadata" aria-label={visual.title ?? human(visual.segment)} />}
        <figcaption>{human(visual.segment)}<small>{human(visual.provider)} · Asset {index + 1}</small></figcaption>
      </figure>)}
    </div> : <Empty title="Visuals are unavailable" />}</Panel>
  </>}</Data>
}

function StudioRun({ id }: { id: string }) {
  const run = useData<RunDetail>('/dashboard/runs/' + id, 4_000)
  const [selection, setSelection] = useState<string>()
  return <Data query={run}>{(data) => {
    const script = data.scripts.at(-1)
    const video = data.videos.find((item) => item.id === selection) ?? data.videos.find((item) => item.preview_url) ?? data.videos[0]
    return <>
      <Link className="back-link" to="/studio">Back to Content Studio</Link>
      <div className="split record-heading"><div><h2>{data.topic ?? 'Automatic topic selection'}</h2>
        <p className="muted">{human(data.stage)} · {date(data.created_at)}</p></div>
        <Pill value={data.status} /></div>
      {data.dispatch_error && <Feedback error={new Error(data.dispatch_error.message)} />}
      <div className="overview-grid">
        <div className="stack">
          <Panel title="Script" action={<Link to={'/pipeline/' + data.id}>Open pipeline</Link>}>
            {script ? <div className="panel-body stack">
              <Pill value={script.evaluation ? script.evaluation.passed ? 'approved' : 'rejected' : 'waiting_approval'} />
              <ScriptText script={script} />
            </div> : <Empty title="Script unavailable">The script will appear when the draft node runs.</Empty>}
          </Panel>
          <Panel title="Research sources">
            {data.sources.length ? <ul className="detail-list panel-body">{data.sources.map((source) => <li key={source.id}>
              <LinkOut url={source.url}>{source.title}</LinkOut><p className="muted">{source.id} · Retrieved {date(source.retrieved_at)}</p>
            </li>)}</ul> : <Empty title="No source documents saved" />}
          </Panel>
          {data.strategy && <Panel title="Applied strategy"><div className="panel-body stack">
            <strong>{data.strategy.topic}</strong><p>{data.strategy.hook}</p><p>{data.strategy.pacing} · {data.strategy.visual_style}</p>
            <Link to="/strategy">Strategy history</Link>
          </div></Panel>}
        </div>
        <div className="stack">
          {data.videos.length > 1 && <label>Production version<select value={video?.id} onChange={(event) => setSelection(event.target.value)}>
            {data.videos.map((item) => <option key={item.id} value={item.id}>{date(item.created_at)} · {human(item.status)}</option>)}
          </select></label>}
          {video ? <StudioMedia key={video.id} id={video.id} /> : <Panel title="Production"><Empty title="No production yet">Production starts after the script passes review.</Empty></Panel>}
        </div>
      </div>
    </>
  }}</Data>
}

export function StudioPage() {
  const { runId } = useParams()
  const [params] = useSearchParams()
  const runs = useData<Run[]>('/dashboard/runs?page=0', 5_000, !runId)
  return <>
    <Heading title="Content Studio" description="Generate and inspect Shorts from research through final render." />
    {runId ? <StudioRun key={runId} id={runId} /> : <div className="overview-grid">
      <StartForm key={params.get('strategy')} selectedStrategy={params.get('strategy')} />
      <Panel title="Recent Shorts" action={<FileText size={18} className="muted" />}>
        <Data query={runs}>{(items) => items.length ? <div className="item-list">{items.slice(0, 8).map((item) =>
          <Link to={'/studio/' + item.id} key={item.id}><div><strong>{item.topic ?? 'Automatic topic selection'}</strong>
            <p>{date(item.created_at)}</p></div><Pill value={item.status} /></Link>
        )}</div> : <Empty title="No workflows yet" />}</Data>
      </Panel>
    </div>}
  </>
}
