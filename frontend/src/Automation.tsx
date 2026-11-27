import { useEffect, useState, type FormEvent } from 'react'
import { Link } from 'react-router-dom'
import { api, useAction, useData } from './api'
import { Quota } from './Overview'
import type { Settings } from './types'
import { Data, Empty, Feedback, Heading, human, metric, Panel, Pill } from './ui'

type Mode = 'manual' | 'semi_autonomous' | 'fully_autonomous'
type Schedule = {
  enabled: boolean; local_time: string; timezone: string; mode: Mode
  publish_time: string | null; public_enabled: boolean; authorize_public?: boolean
}
type Safety = { passed: boolean; checks: Record<string, boolean>; issues: string[]; audience?: string }

type Execution = {
  id: string; day: string; timezone: string; trigger: string; status: string; stage: string
  attempts: number; scheduled_for: string; attempted_at: string | null; finished_at: string | null
  retry_at: string | null; research_id: string | null; eligible_recovery: boolean
  generation_status?: string; publishing_status?: string; safety?: Safety | null; youtube_url?: string | null; reconciliation_available?: boolean
  video_id?: string | null; dashboard_public?: boolean; disclosure_readback_missing?: boolean
  error: { code: string; message: string } | null
  resources: { active_seconds: number; cpu_seconds: number; app_peak_rss_bytes: number
    child_peak_rss_bytes: number; artifact_bytes: number; elapsed_seconds: number } | null
}
type Automation = Schedule & {
  next_execution: string | null; last_execution: Execution | null; active: boolean
  next_generation?: string | null; pending_approvals?: number; daily_public_review_enabled?: boolean
  generation_paused: boolean; max_attempts: number; history: Execution[]
  authorized: boolean; emergency_stop: boolean; suspended: boolean
  daily_public_used: number; daily_public_limit: number; estimated_paid_cost_inr: number
  today: Execution | null
  audit: { action: string; created_at: string; run_id: string | null }[]
}

function inZone(value: string | null, timezone: string) {
  if (!value) return '—'
  try {
    return new Intl.DateTimeFormat(undefined, {
      timeZone: timezone, month: 'short', day: 'numeric', year: 'numeric',
      hour: 'numeric', minute: '2-digit', timeZoneName: 'short',
    }).format(new Date(value))
  } catch {
    return new Date(value).toUTCString()
  }
}

const stages: Record<string, string> = {
  analytics: 'Collecting analytics', strategy: 'Selecting strategy', research: 'Researching',
  research_topics: 'Researching', select_topic: 'Selecting a topic', collect_evidence: 'Verifying evidence',
  generate_script: 'Generating Script', evaluate_script: 'Validating', select_media: 'Generating Media',
  production: 'Generating Media', generate_narration: 'Generating Media', generate_subtitles: 'Generating Media',
  render_video: 'Rendering', check_quality: 'Validating', publishing_safety_gate: 'Validating',
  approval_queue: 'Awaiting human approval', awaiting_public_approval: 'Awaiting exact Short approval',
  uploading_publicly: 'Uploading publicly', verifying_public_release: 'Verifying on YouTube', release_wait: 'Waiting for YouTube',
  authorization_required: 'Reconnect EpochByte to resume',
}

function Countdown({ value }: { value: string }) {
  const [now, setNow] = useState(Date.now)
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1_000)
    return () => window.clearInterval(timer)
  }, [])
  const seconds = Math.max(0, Math.ceil((Date.parse(value) - now) / 1_000))
  if (!seconds) return <span className="muted">Due now</span>
  return <span className="muted">{Math.floor(seconds / 3_600)}h {Math.floor(seconds / 60) % 60}m {seconds % 60}s</span>
}

function Controls({ data, youtube }: { data: Automation; youtube?: Settings["youtube"] }) {
  const [mode, setMode] = useState<Mode>(data.mode)
  const [publishes, setPublishes] = useState(data.public_enabled)
  const [acceptedTerms, setAcceptedTerms] = useState(false)
  const connect = useAction(async (analytics: boolean) => {
    const reply = await api<{ authorization_url: string }>('/dashboard/automation/youtube/connect', {
      method: 'POST', body: { accept_youtube_terms: true, analytics },
    })
    window.location.assign(reply.authorization_url)
  })
  const save = useAction((body: Schedule) => api('/dashboard/automation', { method: 'PUT', body }))
  const trigger = useAction(() => api<{ id: string }>('/dashboard/automation/run', { method: 'POST' }))
  const emergency = useAction((stop: boolean) => api('/dashboard/automation/emergency', { method: 'PUT', body: { stop } }))
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const values = new FormData(event.currentTarget)
    save.mutate({
      enabled: mode !== 'manual' && values.has('enabled'),
      local_time: String(values.get('local_time')),
      timezone: String(values.get('timezone')).trim(),
      mode,
      publish_time: String(values.get('publish_time') || '') || null,
      public_enabled: mode === 'fully_autonomous' && publishes,
      ...(values.has('authorize_public') ? { authorize_public: true } : {}),
    })
  }
  return <div className="panel-body stack">
    <form className="stack" onSubmit={submit}>
      <label>Operating mode<select value={mode} onChange={(event) => setMode(event.target.value as Mode)}>
        <option value="manual">Manual</option>
        <option value="semi_autonomous">Semi-autonomous</option>
        {!data.daily_public_review_enabled && <option value="fully_autonomous">Scheduled public publishing</option>}
      </select></label>
      <label><span>Daily automation</span><span><input type="checkbox" name="enabled" defaultChecked={data.enabled}
        disabled={mode === 'manual'} /> Enabled</span></label>
      <label>Execution time<input type="time" name="local_time" defaultValue={data.local_time} required /></label>
      <label>IANA time zone<input name="timezone" defaultValue={data.timezone} maxLength={64} required /></label>
      {mode === 'fully_autonomous' && <>
        <label><span>Direct public uploads</span><span><input type="checkbox" checked={publishes}
          onChange={(event) => setPublishes(event.target.checked)} /> Enabled</span></label>
        <label>Earliest public release time (optional)<input type="time" name="publish_time"
          defaultValue={data.publish_time ?? ''} /></label>
        {publishes && !data.authorized && <label className="inline-check">
          <input type="checkbox" name="authorize_public" required />
          I authorize AutoTube to use the daily slot for direct public uploads of individually approved Shorts to EpochByte
          (UCYLdAOSTXvjj22zrpT6sWxA). I agree to the YouTube Terms of Service and Community Guidelines.
        </label>}
      </>}
      <div className="actions">
        <button className="button primary" disabled={save.isPending}>Save schedule</button>
        <button className="button" type="button" onClick={() => trigger.mutate()}
          disabled={data.active || data.generation_paused || trigger.isPending ||
            (data.mode === 'fully_autonomous' && !data.public_enabled)}>Run now</button>
      </div>
    </form>
    {(mode === 'fully_autonomous' || (mode === 'semi_autonomous' && data.daily_public_review_enabled)) && youtube && <div className="stack">
      <ul className="compact">
        <li>EpochByte connection · {youtube.channel_id === 'UCYLdAOSTXvjj22zrpT6sWxA' && youtube.connected ? 'Connected' : 'Required'}</li>
        <li>Direct uploads · {youtube.direct_upload_scopes ? 'Granted' : 'Permission required'}</li>
        <li>Audience analytics · {youtube.analytics_scope ? 'Granted' : 'Optional'}</li>
      </ul>
      {(!youtube.direct_upload_scopes || (mode === 'fully_autonomous' && !youtube.analytics_scope)) && <>
        <label className="inline-check"><input type="checkbox" checked={acceptedTerms}
          onChange={(event) => setAcceptedTerms(event.target.checked)} />
          I accept the YouTube API terms described in the privacy notice.
        </label>
        <a href="/api/v1/youtube/privacy" target="_blank" rel="noreferrer">YouTube privacy notice</a>
        {!youtube.direct_upload_scopes && <button className="button" type="button" disabled={!acceptedTerms || connect.isPending}
          onClick={() => connect.mutate(false)}>Connect EpochByte to YouTube</button>}
        {mode === 'fully_autonomous' && !youtube.analytics_scope && <button className="button" type="button" disabled={!acceptedTerms || connect.isPending}
          onClick={() => connect.mutate(true)}>Authorize optional analytics</button>}
      </>}
    </div>}
    <button className="button" type="button" disabled={emergency.isPending}
      onClick={() => emergency.mutate(!(data.emergency_stop || data.suspended))}>
      {data.emergency_stop || data.suspended ? 'Reset publishing controls' : 'Emergency stop'}
    </button>
    <Feedback error={save.error || trigger.error || emergency.error || connect.error}
      success={trigger.isSuccess ? 'Today’s workflow is in execution history.' : save.isSuccess ? 'Schedule saved.' : undefined} />
  </div>
}

function History({ data }: { data: Automation }) {
  const recover = useAction((id: string) => api('/dashboard/automation/' + id + '/recover', { method: 'POST' }))
  const reconcile = useAction((id: string) => api('/dashboard/automation/' + id + '/reconcile', { method: 'POST' }))
  return <Panel title="Execution history">
    {data.history.length ? <div className="table-wrap">
      <table><thead><tr><th>Slot</th><th>Result</th><th>Attempts</th><th>Resources and recovery</th></tr></thead>
        <tbody>{data.history.map((run) => <tr key={run.id}>
          <td>{inZone(run.scheduled_for, run.timezone)}<div className="muted">{human(run.trigger)}</div></td>
          <td data-label="Result"><Pill value={run.dashboard_public && run.publishing_status ? run.publishing_status : run.status} /><div>{stages[run.stage] ?? human(run.stage)}</div>
            {run.error && <div className="muted">{run.error.message}</div>}
            {run.youtube_url && <div><a href={run.youtube_url} target="_blank" rel="noreferrer">View published Short</a></div>}
            {run.disclosure_readback_missing && <p className="muted">Disclosure readback incomplete. Check YouTube Studio.</p>}
            {run.safety && <details><summary>Safety gate {run.safety.passed ? 'passed' : 'failed'}</summary>
              <ul>{Object.entries(run.safety.checks).map(([name, pass]) =>
                <li key={name}>{human(name)} · {pass ? 'passed' : 'failed'}</li>)}</ul>
              {run.safety.issues.map((issue, index) => <div key={index}>{issue}</div>)}
            </details>}
            {run.research_id && <Link to={'/pipeline/' + run.research_id}>View workflow</Link>}
          </td>
          <td data-label="Attempts">{run.attempts} / {data.max_attempts}</td>
          <td data-label="Resources and recovery">
            {run.resources && <div className="muted">
              {metric(run.resources.active_seconds)} s active · {metric(run.resources.cpu_seconds)} CPU s
              <br />{metric(Math.max(run.resources.app_peak_rss_bytes, run.resources.child_peak_rss_bytes) / 2 ** 20)} MiB peak process RSS
              {' · '}{metric(run.resources.artifact_bytes / 2 ** 20)} MiB files
            </div>}
            {run.retry_at && <div>{data.enabled ? 'Retry' : 'Recovery opens'} {inZone(run.retry_at, run.timezone)}</div>}
            {run.dashboard_public && run.video_id && ['awaiting_approval', 'approved', 'uploading', 'published', 'rejected'].includes(run.publishing_status ?? '') &&
              <Link to={'/approvals/' + run.video_id}>Open Approval Queue record</Link>}
            {!run.dashboard_public && run.status === 'awaiting_approval' && <div className="muted">
              Review the exact upload with <code>youtube-public-draft {run.id}</code>.
            </div>}
            {run.eligible_recovery && <button className="button" disabled={recover.isPending}
              onClick={() => recover.mutate(run.id)}>Recover workflow</button>}
            {run.reconciliation_available && <button className="button" disabled={reconcile.isPending}
              onClick={() => reconcile.mutate(run.id)}>Check YouTube receipt</button>}
          </td>
        </tr>)}</tbody></table>
    </div> : <Empty title="No scheduled workflows yet">Enable the schedule or use Run now to start today’s workflow.</Empty>}
    <Feedback error={recover.error || reconcile.error}
      success={recover.isSuccess ? 'Recovery queued.' : reconcile.isSuccess ? 'YouTube receipt check finished.' : undefined} />
  </Panel>
}

export function AutomationPage() {
  const automation = useData<Automation>('/dashboard/automation', 5_000)
  const settings = useData<Settings>('/dashboard/settings', 15_000)
  return <>
    <Heading title="Automation" description="Manage daily Shorts generation and publishing for EpochByte." />
    <Data query={automation}>{(data) => <div className="stack">
      <div className="dual-grid">
        <Panel title="Daily schedule">
          <Controls key={`${data.mode}:${data.enabled}:${data.timezone}:${data.local_time}:${data.publish_time}:${data.public_enabled}`} data={data} youtube={settings.data?.youtube} />
        </Panel>
        <Panel title="Execution status">
          <dl className="rows">
            <div><dt>Operating mode</dt><dd>{human(data.mode)}</dd></div>
            <div><dt>Next scheduled generation</dt><dd>{data.generation_paused ? 'Paused'
              : inZone(data.next_generation ?? data.next_execution, data.timezone)}
              {(data.next_generation ?? data.next_execution) &&
                <div><Countdown value={(data.next_generation ?? data.next_execution)!} /></div>}</dd></div>
            {data.daily_public_review_enabled && <div><dt>Pending approvals</dt>
              <dd><Link to="/approvals">{data.pending_approvals ?? 0}</Link></dd></div>}
            <div><dt>Today’s generation</dt><dd>{data.today?.generation_status
              ? stages[data.today.generation_status] ?? human(data.today.generation_status)
              : data.next_execution ? 'Scheduled' : '—'}</dd></div>
            <div><dt>Today’s publishing</dt><dd>{data.today?.youtube_url
              ? <a href={data.today.youtube_url} target="_blank" rel="noreferrer">Published on YouTube</a>
              : data.today?.publishing_status ? stages[data.today.publishing_status] ?? human(data.today.publishing_status) : '—'}</dd></div>
            <div><dt>Last execution</dt><dd>{data.last_execution ? <Pill value={data.last_execution.status} /> : '—'}</dd></div>
            {data.last_execution && <div><dt>Last attempt</dt><dd>{inZone(data.last_execution.attempted_at, data.timezone)}</dd></div>}
          </dl>
        </Panel>
      </div>
      <History data={data} />
      <Panel title="Daily quota">
        <dl className="rows">
          <div><dt>Public release slots used or reserved</dt><dd>{data.daily_public_used} / {data.daily_public_limit}</dd></div>
          <div><dt>Estimated paid API cost</dt><dd>₹{data.estimated_paid_cost_inr}</dd></div>
        </dl>
        <Data query={settings}>{(value) => <Quota settings={value} />}</Data>
      </Panel>
      {data.audit?.length > 0 && <Panel title="Audit log"><ul className="panel-body">
        {data.audit.map((event, index) => <li key={index}>{inZone(event.created_at, data.timezone)} · {human(event.action)}</li>)}
      </ul></Panel>}
    </div>}</Data>
  </>
}
