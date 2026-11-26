import { Activity, CircleCheck, Cloud, Gauge, ListChecks, Plus, Video, Youtube } from 'lucide-react'
import { Link } from 'react-router-dom'
import { useData } from './api'
import type { Overview, Settings } from './types'
import { Data, date, Empty, Heading, human, metric, Panel, Pill } from './ui'

export function ProviderHealth({ settings }: { settings: Settings }) {
  const items = [
    { name: 'Database', value: settings.database },
    { name: 'YouTube', value: settings.youtube.connected ? 'connected' : 'disconnected' },
    { name: 'Groq', value: settings.providers.groq },
    { name: 'Gemini', value: settings.providers.gemini },
    { name: 'Cloudflare', value: settings.providers.cloudflare },
  ]
  return <dl className="rows">{items.map(({ name, value }) => <div key={name}><dt>{name}</dt><dd><Pill value={value} /></dd></div>)}</dl>
}

export function Quota({ settings }: { settings: Settings }) {
  const { quota } = settings
  return <div className="panel-body stack">
    <div><div className="split"><strong>Shared external requests</strong><span>{metric(quota.used)} / {quota.limit ?? 'Unset'}</span></div>
      {quota.limit != null && <progress aria-label="Shared external requests" max={Math.max(quota.limit, 1)} value={quota.used} />}
    </div>
    <div><div className="split"><strong>Cloudflare Neurons</strong><span>{metric(quota.neurons)} / {metric(quota.neuron_limit)}</span></div>
      {quota.neurons != null && <progress aria-label="Cloudflare Neurons" max={quota.neuron_limit} value={quota.neurons} />}
    </div>
    <p className="muted">UTC day {quota.day}. YouTube API units are unavailable in the local ledger.</p>
  </div>
}

export function OverviewPage() {
  const overview = useData<Overview>('/dashboard/overview', 5_000)
  const settings = useData<Settings>('/dashboard/settings', 15_000)
  return <>
    <Heading title="Overview" description="Monitor Short production, approvals, and service health."
      action={<Link className="button primary" to="/studio"><Plus size={17} />New Short</Link>} />
    <Data query={overview}>{(data) => <>
      <div className="metric-grid">
        {[
          { label: 'Generated Shorts', value: data.generated, icon: Video, path: '/library' },
          { label: 'Uploaded Shorts', value: data.uploaded, icon: Youtube, path: '/library' },
          { label: 'Pending approvals', value: data.pending, icon: ListChecks, path: '/approvals' },
        ].map(({ label, value, icon: Icon, path }) =>
          <Link className="metric-card" key={label} to={path}><div><Icon size={19} /><span>{label}</span></div><strong>{metric(value)}</strong></Link>)}
        <Data query={settings}>{({ quota }) => <Link className="metric-card" to="/settings">
          <div><Gauge size={19} /><span>API requests today</span></div><strong>{metric(quota.used)}<small>{quota.limit == null ? '' : ' / ' + metric(quota.limit)}</small></strong>
        </Link>}</Data>
      </div>
      <div className="overview-grid">
        <div className="stack">
          <Panel title="Latest workflow" action={<Link to="/pipeline">Open pipeline</Link>}>
            {data.latest ? <div className="panel-body split workflow-summary">
              <div className="summary-details"><span className="summary-icon"><Activity size={21} /></span><div>
                <Link to={'/pipeline/' + (data.latest.research_id ?? data.latest.id)}>{data.latest.topic ?? 'Topic selection'}</Link>
                <p>{human(data.latest.stage)} · {date(data.latest.updated_at)}</p>
              </div></div><Pill value={data.latest.status} />
            </div> : <Empty title="No workflows yet">Start a Short in Content Studio.</Empty>}
          </Panel>
          <Panel title="Recent activity">
            {data.activity.length ? <div className="table-wrap"><table><thead><tr><th>Workflow</th><th>Status</th><th>Updated</th></tr></thead>
              <tbody>{data.activity.map((item) => <tr key={item.kind + item.id}>
                <td><Link to={'/pipeline/' + (item.research_id ?? item.id)}>{item.topic ?? 'Topic selection'}</Link>
                  <div className="muted">{human(item.kind)} · {human(item.stage)}</div></td>
                <td data-label="Status"><Pill value={item.status} /></td><td data-label="Updated">{date(item.updated_at)}</td>
              </tr>)}</tbody></table></div> : <Empty title="No recent activity">Research and production updates will appear here.</Empty>}
          </Panel>
        </div>
        <div className="stack">
          <Panel title="System health" action={<Cloud size={18} className="muted" />}>
            <Data query={settings}>{(data) => <ProviderHealth settings={data} />}</Data>
          </Panel>
          <Panel title="Daily quota"><Data query={settings}>{(data) => <Quota settings={data} />}</Data></Panel>
        </div>
      </div>
    </>}</Data>
  </>
}

export function SettingsPage() {
  const settings = useData<Settings>('/dashboard/settings', 15_000)
  return <>
    <Heading title="Settings" description="Connection status, provider availability, quotas, and publishing controls." />
    <Data query={settings}>{(data) => <div className="dual-grid">
      <Panel title="Workspace" action={<CircleCheck size={18} className="muted" />}>
        <dl className="rows">
          <div><dt>Channel</dt><dd>{data.channel.name}</dd></div>
          <div><dt>Time zone</dt><dd>{data.channel.timezone}</dd></div>
          <div><dt>Daily Short target</dt><dd>{data.channel.daily_video_count}</dd></div>
          <div><dt>Configured daily budget</dt><dd>₹{metric(data.channel.daily_budget_inr)}</dd></div>
        </dl>
      </Panel>
      <Panel title="Provider availability"><ProviderHealth settings={data} />
        <p className="panel-body muted">Configured providers have local credentials and free-tier confirmation. Availability can change during a run.</p>
      </Panel>
      <Panel title="YouTube publishing controls"><dl className="rows">
        <div><dt>Connection</dt><dd><Pill value={data.youtube.connected ? 'connected' : 'disconnected'} /></dd></div>
        <div><dt>Channel ID</dt><dd className="break-all">{data.youtube.channel_id ?? 'Unavailable'}</dd></div>
        <div><dt>Uploads</dt><dd><Pill value={data.youtube.uploads_enabled ? 'enabled' : 'disabled'} /></dd></div>
        <div><dt>Non-private publishing</dt><dd><Pill value={data.youtube.nonprivate_enabled ? 'enabled' : 'disabled'} /></dd></div>
        <div><dt>Default visibility</dt><dd>{human(data.channel.visibility)}</dd></div>
        <div><dt>Upload authorization</dt><dd>Operator confirmation</dd></div>
      </dl>{data.youtube.reauthorization_required && <p className="panel-body">YouTube authorization needs renewal.</p>}</Panel>
      <Panel title="Daily usage and limits"><Quota settings={data} /></Panel>
    </div>}</Data>
  </>
}
