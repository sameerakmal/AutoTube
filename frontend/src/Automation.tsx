import type { FormEvent } from 'react'
import { Link } from 'react-router-dom'
import { api, useAction, useData } from './api'
import { Quota } from './Overview'
import type { Settings } from './types'
import { Data, Empty, Feedback, Heading, human, metric, Panel, Pill } from './ui'

type Schedule = { enabled: boolean; local_time: string; timezone: string }
type Execution = {
  id: string; day: string; timezone: string; trigger: string; status: string; stage: string
  attempts: number; scheduled_for: string; attempted_at: string | null; finished_at: string | null
  retry_at: string | null; research_id: string | null; eligible_recovery: boolean
  error: { code: string; message: string } | null
  resources: { active_seconds: number; cpu_seconds: number; app_peak_rss_bytes: number
    child_peak_rss_bytes: number; artifact_bytes: number; elapsed_seconds: number } | null
}
type Automation = Schedule & {
  next_execution: string | null; last_execution: Execution | null; active: boolean
  generation_paused: boolean; max_attempts: number; history: Execution[]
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

function Controls({ data }: { data: Automation }) {
  const save = useAction((body: Schedule) => api('/dashboard/automation', { method: 'PUT', body }))
  const trigger = useAction(() => api<{ id: string }>('/dashboard/automation/run', { method: 'POST' }))
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const values = new FormData(event.currentTarget)
    save.mutate({
      enabled: values.has('enabled'),
      local_time: String(values.get('local_time')),
      timezone: String(values.get('timezone')).trim(),
    })
  }
  return <div className="panel-body stack">
    <form className="stack" onSubmit={submit}>
      <label><span>Daily automation</span><span><input type="checkbox" name="enabled" defaultChecked={data.enabled} /> Enabled</span></label>
      <label>Execution time<input type="time" name="local_time" defaultValue={data.local_time} required /></label>
      <label>IANA time zone<input name="timezone" defaultValue={data.timezone} maxLength={64} required /></label>
      <div className="actions">
        <button className="button primary" disabled={save.isPending}>Save schedule</button>
        <button className="button" type="button" onClick={() => trigger.mutate()}
          disabled={data.active || data.generation_paused || trigger.isPending}>Run now</button>
      </div>
    </form>
    <Feedback error={save.error || trigger.error}
      success={trigger.isSuccess ? 'Today’s workflow is in execution history.' : save.isSuccess ? 'Schedule saved.' : undefined} />
  </div>
}

function History({ data }: { data: Automation }) {
  const recover = useAction((id: string) => api('/dashboard/automation/' + id + '/recover', { method: 'POST' }))
  return <Panel title="Execution history">
    {data.history.length ? <div className="table-wrap">
      <table><thead><tr><th>Slot</th><th>Result</th><th>Attempts</th><th>Resources and recovery</th></tr></thead>
        <tbody>{data.history.map((run) => <tr key={run.id}>
          <td>{inZone(run.scheduled_for, run.timezone)}<div className="muted">{human(run.trigger)}</div></td>
          <td data-label="Result"><Pill value={run.status} /><div>{human(run.stage)}</div>
            {run.error && <div className="muted">{run.error.message}</div>}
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
            {run.eligible_recovery && <button className="button" disabled={recover.isPending}
              onClick={() => recover.mutate(run.id)}>Recover workflow</button>}
          </td>
        </tr>)}</tbody></table>
    </div> : <Empty title="No scheduled workflows yet">Enable the schedule or use Run now to start today’s workflow.</Empty>}
    <Feedback error={recover.error} success={recover.isSuccess ? 'Recovery queued.' : undefined} />
  </Panel>
}

export function AutomationPage() {
  const automation = useData<Automation>('/dashboard/automation', 5_000)
  const settings = useData<Settings>('/dashboard/settings', 15_000)
  return <>
    <Heading title="Automation" description="Schedule one Short per day for human review." />
    <Data query={automation}>{(data) => <div className="stack">
      <div className="dual-grid">
        <Panel title="Daily schedule">
          <Controls key={`${data.enabled}:${data.timezone}:${data.local_time}`} data={data} />
        </Panel>
        <Panel title="Execution status">
          <dl className="rows">
            <div><dt>Next execution</dt><dd>{data.active ? 'Workflow in progress'
              : data.generation_paused ? 'Daily Short target is zero' : inZone(data.next_execution, data.timezone)}</dd></div>
            <div><dt>Last execution</dt><dd>{data.last_execution ? <Pill value={data.last_execution.status} /> : '—'}</dd></div>
            {data.last_execution && <div><dt>Last attempt</dt><dd>{inZone(data.last_execution.attempted_at, data.timezone)}</dd></div>}
          </dl>
        </Panel>
      </div>
      <History data={data} />
      <Panel title="Daily quota"><Data query={settings}>{(value) => <Quota settings={value} />}</Data></Panel>
    </div>}</Data>
  </>
}
