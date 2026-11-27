import { useState } from 'react'
import { CartesianGrid, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'
import { api, useAction, useData } from './api'
import type { Analytics as AnalyticsResult, Comparison, Snapshot } from './types'
import { Data, date, Empty, Feedback, Heading, human, metric, Panel, Pill } from './ui'

const metrics = {
  views: 'Views', engagedViews: 'Engaged views', likes: 'Likes', comments: 'Comments', shares: 'Shares',
  estimatedMinutesWatched: 'Minutes watched', averageViewDuration: 'Average view duration (s)',
  averageViewPercentage: 'Average viewed (%)', subscribersGained: 'Subscribers gained',
}
type Metric = keyof typeof metrics

export function ComparisonList({ items }: { items: Comparison[] }) {
  if (!items.length) return <Empty title="No cohort comparisons available" />
  return <ul className="detail-list panel-body">{items.map((item, index) => <li key={index}>
    <div className="split"><strong>{human(item.dimension)} · {metrics[item.metric as Metric] ?? human(item.metric)}</strong><Pill value={item.status} /></div>
    <p>{Object.entries(item.groups).map(([name, ids]) => name + ' (n = ' + ids.length + ')').join(' · ') || 'No qualifying groups'}</p>
    {item.higher_group && item.lower_group && <p>Higher observed value in {item.higher_group} compared with {item.lower_group}.</p>}
    {item.reason && <p className="muted">{human(item.reason)}</p>}
  </li>)}</ul>
}

function SnapshotData({ snapshot }: { snapshot: Snapshot }) {
  return <div className="stack">
    <div className="split"><strong>Collected {date(snapshot.collected_at)}</strong><Pill value={snapshot.status} /></div>
    {snapshot.start_date && snapshot.end_date && <p className="muted">Report range {snapshot.start_date} to {snapshot.end_date}</p>}
    {!!snapshot.reason && <p className="muted">{human(snapshot.reason)}</p>}
    <dl className="rows inset">{Object.entries(metrics).map(([key, label]) => <div key={key}>
      <dt>{label}</dt><dd>{snapshot.metrics[key] == null ? <span aria-label="Missing metric">—</span> : metric(snapshot.metrics[key])}</dd>
    </div>)}</dl>
  </div>
}

function HistoryChart({ snapshots, selected }: { snapshots: Snapshot[]; selected: Metric }) {
  const values = snapshots.map((snapshot) => ({
    at: new Date(snapshot.collected_at).getTime(), label: date(snapshot.collected_at), value: snapshot.metrics[selected] ?? null,
  }))
  const available = values.filter((point) => point.value !== null).length
  if (!available) return <Empty title="No values for this metric">Choose another metric or collect a YouTube snapshot.</Empty>
  return <div className="panel-body stack">
    <p className="muted">{available} reported {available === 1 ? 'snapshot' : 'snapshots'} out of {values.length}. Values reflect each snapshot’s report range.</p>
    <div className="chart" aria-label={metrics[selected] + ' by collection time'}>
      <ResponsiveContainer width="100%" height="100%">
        <LineChart data={values} margin={{ top: 10, right: 18, bottom: 8, left: 0 }}>
          <CartesianGrid stroke="#e5e9f0" vertical={false} />
          <XAxis dataKey="at" type="number" scale="time" domain={['dataMin', 'dataMax']}
            minTickGap={35} tick={{ fontSize: 12 }} tickFormatter={(at: number) => date(new Date(at).toISOString(), false)} />
          <YAxis width={48} tick={{ fontSize: 12 }} />
          <Tooltip labelFormatter={(at) => typeof at === 'number' ? date(new Date(at).toISOString()) : ''}
            formatter={(value) => [typeof value === 'number' ? metric(value) : 'Missing', metrics[selected]]} />
          <Line type="linear" dataKey="value" stroke="#3157c8" strokeWidth={2} dot={{ r: 4 }} connectNulls={false} isAnimationActive={false} />
        </LineChart>
      </ResponsiveContainer>
    </div>
    <details className="disclosure"><summary>Snapshot values</summary><ul className="detail-list">
      {values.map((point, index) => <li key={index}><div className="split"><span>{point.label}</span><strong>{point.value === null ? 'Missing' : metric(point.value)}</strong></div></li>)}
    </ul></details>
  </div>
}

export default function AnalyticsPage() {
  const [id, setId] = useState('')
  const [selected, setSelected] = useState<Metric>('views')
  const uploads = useData<{ id: string; title: string }[]>('/dashboard/analytics/videos')
  const query = useData<AnalyticsResult>('/dashboard/analytics' + (id ? '?video_id=' + encodeURIComponent(id) : ''))
  const collect = useAction((videoId: string) => api<Snapshot>('/dashboard/analytics/' + videoId + '/collect', { method: 'POST' }))
  return <>
    <Heading title="Analytics" description="Inspect YouTube snapshots and compare qualifying video cohorts." />
    <Panel title="YouTube data"><div className="panel-body stack">
      <Data query={uploads}>{(items) => items.length ?
        <div className="action-row align-end">
          <label>Video<select value={id} onChange={(event) => { collect.reset(); setId(event.target.value) }}>
            <option value="">Select an uploaded Short</option>{items.map((item) => <option value={item.id} key={item.id}>{item.title}</option>)}
          </select></label>
          <button className="button" disabled={!id || collect.isPending} onClick={() => collect.mutate(id)}>
            {collect.isPending ? 'Collecting…' : 'Collect or load snapshot'}
          </button>
        </div> : <Empty title="No verified uploads available" />}</Data>
      <Feedback error={collect.error} success={collect.isSuccess ? 'Snapshot response · ' + human(collect.data.status) : undefined} />
    </div></Panel>
    <Data query={query}>{({ report, history }) => {
      if (report.source !== 'youtube') return <Panel><Empty title="YouTube analytics unavailable" /></Panel>
      const snapshot = history.at(-1)
      const publishingComparisons = report.comparisons.filter((item) =>
        item.dimension === 'publishing_window' && item.metric === 'averageViewPercentage' && item.status === 'observed')
      const candidates = new Set(publishingComparisons.map((item) => item.higher_group))
      publishingComparisons.forEach((item) => candidates.delete(item.lower_group))
      const suggestedWindow = candidates.size === 1 ? [...candidates][0] : null
      return <>
        {!report.videos.length && <Panel><Empty title="No YouTube analytics available">{human(report.reason)}</Empty></Panel>}
        {!!report.videos.length && !id && <Panel title="Stored video samples"><ul className="detail-list panel-body">
          {report.videos.map(({ snapshot, topic, eligible, limitations }) => <li key={snapshot.id}>
            <div className="split"><button className="text-button" onClick={() => setId(snapshot.video_id)}>{topic ?? 'Untitled Short'}</button>
              <Pill value={snapshot.status} /></div>
            <p className="muted">{date(snapshot.collected_at)} · {eligible ? 'Qualifies for comparison' : limitations.map(human).join(', ') || 'Insufficient evidence'}</p>
          </li>)}
        </ul></Panel>}
        {id && <div className="overview-grid">
          <Panel title="Historical snapshots" action={<label className="sr-only" htmlFor="metric">Chart metric</label>}>
            <div className="panel-body"><select id="metric" value={selected} onChange={(event) => setSelected(event.target.value as Metric)}>
              {Object.entries(metrics).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
            </select></div>
            <HistoryChart snapshots={history} selected={selected} />
          </Panel>
          <Panel title="Latest snapshot"><div className="panel-body">
            {snapshot ? <SnapshotData snapshot={snapshot} /> : <Empty title="No stored snapshot for this Short" />}
          </div></Panel>
        </div>}
        {suggestedWindow && <Panel title="Publishing time trial"><p className="panel-body">
          First-week retention was higher in the sampled {suggestedWindow} window. Consider testing this window.
        </p></Panel>}
        <Panel title="Performance comparisons" action={<span className="muted">
          {report.videos.filter((video) => video.eligible).length} eligible / {report.videos.length} sampled
        </span>}><ComparisonList items={report.videos.length ? report.comparisons : []} /></Panel>
      </>
    }}</Data>
  </>
}
