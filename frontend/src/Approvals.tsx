import { useState } from 'react'
import type { FormEvent } from 'react'
import { RefreshCw, ShieldCheck } from 'lucide-react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { api, useAction, useData } from './api'
import type { Draft, Metadata, Publication, Settings, Video, VideoDetail } from './types'
import { Data, date, Empty, Feedback, Heading, human, LinkOut, Pager, Panel, Pill, VideoPreview } from './ui'

export function MetadataForm({ id, publication, daily = false, disableSave = false, onDirty }: {
  id: string; publication: Publication; daily?: boolean; disableSave?: boolean; onDirty?: (dirty: boolean) => void
}) {
  const metadata = publication.metadata
  const save = useAction((body: Partial<Metadata> & { revision: number }) =>
    api(daily ? '/dashboard/approvals/' + id + '/daily/metadata' : '/videos/' + id + '/metadata', { method: 'PATCH', body }))
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const fields = new FormData(event.currentTarget)
    const answer = (name: string) => ({ yes: true, no: false }[String(fields.get(name))] ?? null)
    save.mutate({
      revision: publication.revision,
      title: String(fields.get('title')),
      description: String(fields.get('description')),
      hashtags: String(fields.get('hashtags')).split(',').map((tag) => tag.trim()).filter(Boolean),
      category_id: String(fields.get('category_id')),
      ...(!daily && { made_for_kids: answer('made_for_kids'), contains_synthetic_media: answer('contains_synthetic_media') }),
    }, { onSuccess: () => onDirty?.(false) })
  }

  return <form className="stack panel-body" onSubmit={submit} onChange={() => onDirty?.(true)}>
    <fieldset className="stack" disabled={save.isPending || disableSave}>
    <label>Title<input name="title" maxLength={100} required defaultValue={metadata.title} /></label>
    <label>Description<textarea name="description" maxLength={5000} required rows={5} defaultValue={metadata.description} /></label>
    <label>Hashtags<input name="hashtags" defaultValue={metadata.hashtags.join(', ')} placeholder="Separate tags with commas" /></label>
    <label>YouTube category ID<input name="category_id" defaultValue={metadata.category_id} required pattern="[1-9][0-9]{0,2}" inputMode="numeric" /></label>
    {!daily && <div className="form-grid">
      {([
        ['made_for_kids', 'Made for kids'],
        ['contains_synthetic_media', 'Contains synthetic media'],
      ] as const).map(([name, label]) => <label key={name}>{label}
        <select name={name} defaultValue={metadata[name] == null ? '' : metadata[name] ? 'yes' : 'no'}>
          <option value="">Choose an answer</option><option value="yes">Yes</option><option value="no">No</option>
        </select></label>)}
    </div>}
    <div className="notice"><ShieldCheck size={17} /><span>Visibility · {human(metadata.visibility)}{metadata.publish_at ? ' · Scheduled ' + date(metadata.publish_at) : ''}</span></div>
    <Feedback error={save.error} success={save.isSuccess ? 'Metadata saved.' : undefined} />
    <button className="button" disabled={save.isPending}>{save.isPending ? 'Saving…' : 'Save metadata'}</button>
    </fieldset>
  </form>
}

function UploadConfirmation({ draft, id }: { draft: Publication; id: string }) {
  const settings = useData<Settings>('/dashboard/settings', 5_000)
  const [open, setOpen] = useState(false)
  const [confirm, setConfirm] = useState(false)
  const [certify, setCertify] = useState(false)
  const upload = useAction((channel: string) => api('/videos/' + id + '/publish', { method: 'POST', body: {
    revision: draft.revision, channel_id: channel, confirm_upload: true, certify_community_guidelines: true, confirm_public: false,
  } }))
  return <Panel title="YouTube upload"><div className="panel-body stack">
    <Data query={settings}>{({ youtube }) => {
      const permitted = Boolean(youtube.uploads_enabled && youtube.connected && youtube.channel_id &&
        draft.metadata.visibility === 'private' && !draft.metadata.publish_at &&
        ['approved', 'paused', 'needs_reconciliation', 'queued'].includes(draft.status))
      return <>
        {!youtube.uploads_enabled && <div className="notice"><ShieldCheck size={17} />YouTube uploads are disabled on the server.</div>}
        {permitted && (!open ? <button className="button" onClick={() => setOpen(true)}>Review private upload</button>
          : <fieldset className="stack">
            <legend>Confirm private upload</legend>
            <p>Revision {draft.revision} will be sent to channel {youtube.channel_id}.</p>
            <label className="inline-check"><input type="checkbox" checked={confirm} onChange={(event) => setConfirm(event.target.checked)} />I authorize this private upload.</label>
            <label className="inline-check"><input type="checkbox" checked={certify} onChange={(event) => setCertify(event.target.checked)} />
              <span>This video follows the <LinkOut url="https://www.youtube.com/howyoutubeworks/policies/community-guidelines/">YouTube Community Guidelines</LinkOut>.</span></label>
            <div className="action-row"><button className="button primary" disabled={!confirm || !certify || upload.isPending}
              onClick={() => upload.mutate(youtube.channel_id!, { onSuccess: () => { setOpen(false); setConfirm(false); setCertify(false) } })}>Confirm private upload</button>
              <button className="button" onClick={() => { setOpen(false); setConfirm(false); setCertify(false) }}>Cancel</button></div>
          </fieldset>)}
      </>
    }}</Data>
    <Feedback error={upload.error} success={upload.isSuccess ? 'Upload request accepted.' : undefined} />
  </div></Panel>
}

function DraftReview({ id, draft, poster }: { id: string; draft: Publication; poster: string | null }) {
  const navigate = useNavigate()
  const revisions = useData<{ revision: number; note: string; created_at: string }[]>(
    '/dashboard/approvals/' + id + '/revisions', 5_000,
  )
  const [ready, setReady] = useState(false)
  const [previewError, setPreviewError] = useState(false)
  const [requesting, setRequesting] = useState(false)
  const [note, setNote] = useState('')
  const [replacement, setReplacement] = useState<string>()
  const [result, setResult] = useState('')
  const action = useAction((operation: { endpoint: string; body: object }) =>
    api(operation.endpoint, { method: 'POST', body: operation.body }))
  const render = useAction(() => api<{ id: string }>('/dashboard/approvals/' + id + '/rerender', { method: 'POST', body: { revision: draft.revision } }))
  const candidate = useData<VideoDetail>('/dashboard/media/' + replacement, 4_000, Boolean(replacement))
  const pending = draft.status === 'awaiting_approval'
  const superseded = draft.status === 'superseded'
  const editable = ['awaiting_approval', 'approved', 'rejected', 'failed'].includes(draft.status)
  const revise = ['awaiting_approval', 'approved', 'rejected'].includes(draft.status)
  const previewsRequired = draft.metadata.made_for_kids == null || draft.metadata.contains_synthetic_media == null
  function review(operation: 'approve' | 'reject' | 'revision') {
    const endpoint = operation === 'revision' ? '/dashboard/approvals/' + id + '/revision' : '/videos/' + id + '/' + operation
    action.mutate({ endpoint, body: { revision: draft.revision, ...(operation === 'revision' ? { note: note.trim() } : {}) } },
      { onSuccess: () => { setResult(operation === 'revision' ? 'Revision requested.' : operation === 'approve' ? 'Revision approved.' : 'Draft rejected.'); setRequesting(false) } })
  }
  return <div className="overview-grid">
    <div className="stack">
      <Panel title={'Revision ' + draft.revision} action={<Pill value={draft.status} />}>
        <div className="panel-body stack">
          {superseded ? <Empty title="This draft was superseded">Select the replacement draft to review its video.</Empty>
            : <VideoPreview url={'/api/v1/dashboard/approvals/' + id + '/preview/' + draft.revision} poster={poster}
              onReady={() => { setReady(true); setPreviewError(false) }} onUnavailable={() => { setReady(false); setPreviewError(true) }} />}
          {previewError && <div className="notice error" role="alert">The exact revision could not be loaded. Refresh the draft before reviewing.</div>}
          {pending && <>
            {previewsRequired && <p className="muted">Complete both disclosure fields before approving.</p>}
            <div className="action-row">
              <button className="button primary" disabled={!ready || previewsRequired || action.isPending} onClick={() => review('approve')}>Approve revision</button>
              <button className="button" disabled={action.isPending} onClick={() => review('reject')}>Reject</button>
              <button className="button" aria-expanded={requesting} onClick={() => setRequesting(!requesting)}>Request revision</button>
            </div>
            {requesting && <form className="stack" onSubmit={(event) => { event.preventDefault(); if (note.trim()) review('revision') }}>
              <label>Revision feedback<textarea value={note} onChange={(event) => setNote(event.target.value)} required maxLength={400} rows={3} /></label>
              <button className="button" disabled={action.isPending}>Send revision request</button>
            </form>}
          </>}
          <Feedback error={action.error} success={result || undefined} />
        </div>
      </Panel>
      <Data query={revisions}>{(items) => items.length > 0 && <Panel title="Revision requests">
        <ul className="detail-list panel-body">{items.map((item) => <li key={item.revision}>
          <strong>Revision {item.revision}</strong><p>{item.note}</p><p className="muted">{date(item.created_at)}</p>
        </li>)}</ul>
      </Panel>}</Data>
      {revise && <Panel title="Visual revision"><div className="panel-body stack">
        <p>Rerender the visuals using the reviewed script, narration, and captions. Stage a distinct export to replace this draft.</p>
        <button className="button" disabled={render.isPending}
          onClick={() => render.mutate(undefined, { onSuccess: ({ id }) => setReplacement(id) })}><RefreshCw size={16} />Start or find rerender</button>
        <Feedback error={render.error} />
        {replacement && <Data query={candidate}>{(video) => <>
          <div className="split"><Link to={'/library/' + video.id}>Open replacement video</Link><Pill value={video.status} /></div>
          {video.status === 'succeeded' && <button className="button primary" disabled={action.isPending || !video.preview_url}
            onClick={() => action.mutate({ endpoint: '/dashboard/approvals/' + id + '/replace',
              body: { revision: draft.revision, replacement_id: video.id } },
            { onSuccess: () => navigate('/approvals/' + video.id) })}>Stage replacement revision</button>}
        </>}</Data>}
      </div></Panel>}
    </div>
    <div className="stack">
      {editable && <Panel title="Publishing metadata"><MetadataForm key={draft.revision} id={id} publication={draft} /></Panel>}
      <Panel title="YouTube description preview"><p className="panel-body pre-line">{draft.description_preview}</p></Panel>
      {!superseded && <UploadConfirmation key={draft.revision} draft={draft} id={id} />}
    </div>
  </div>
}

type DailyPackage = {
  revision: number; approval_sha256: string; channel_id: string; day: string; status: string
  reviewable: boolean; editable: boolean; can_regenerate: boolean; replacement_id: string | null
  error: { message: string } | null; youtube_url: string | null; verification: string | null
  sources: { title: string; url: string }[]
  factual: { passed: boolean; score: number; issues: string[] } | null
  quality: { passed: boolean; duration_seconds: number } | null
  safety: { passed: boolean; checks: Record<string, boolean>; issues: string[] } | null
  usage: { model_requests: number; model_tokens: number; cloudflare_neurons: number | null; estimated_paid_cost_inr: number }
  youtube_metadata: { snippet: { description: string; title: string; tags: string[]; categoryId: string } }
}

function DailyReview({ id, draft, poster }: { id: string; draft: Publication; poster: string | null }) {
  const endpoint = '/dashboard/approvals/' + id + '/daily'
  const detail = useData<DailyPackage>(endpoint, 5_000)
  const [ready, setReady] = useState(false)
  const [previewError, setPreviewError] = useState(false)
  const [confirm, setConfirm] = useState(false)
  const [certify, setCertify] = useState(false)
  const [dirty, setDirty] = useState(false)
  const action = useAction(({ name, body }: { name: string; body: object }) =>
    api(endpoint + '/' + name, { method: 'POST', body }))
  return <Data query={detail}>{(review) => {
    const metadata = draft.metadata
    const current = draft.revision === review.revision
    return <div className="overview-grid">
      <div className="stack">
        <Panel title={'Revision ' + draft.revision} action={<Pill value={review.status} />}>
          <div className="panel-body stack">
            {review.status === 'superseded' ? <div className="notice">
              {review.replacement_id ? <Link to={'/approvals/' + review.replacement_id}>Review the regenerated Short</Link>
                : 'Visual regeneration requested. Check Automation for progress.'}
            </div> : <VideoPreview url={'/api/v1/dashboard/approvals/' + id + '/preview/' + draft.revision} poster={poster}
              onReady={() => { setReady(true); setPreviewError(false) }}
              onUnavailable={() => { setReady(false); setPreviewError(true) }} />}
            {previewError && <div className="notice error" role="alert">The preview could not be loaded. Refresh and try again.</div>}
            {review.youtube_url && <LinkOut url={review.youtube_url}>{review.status === 'published' ? 'Watch published Short' : 'Open YouTube receipt'}</LinkOut>}
            {review.verification?.endsWith('_readback_missing') && <div className="notice">
              Public visibility, processing and text metadata verified. YouTube omitted the
              {review.verification.includes('audience') ? ' audience' : ''}
              {review.verification.includes('audience') && review.verification.includes('synthetic') ? ' and' : ''}
              {review.verification.includes('synthetic') ? ' synthetic media' : ''} disclosure readback. Check the disclosure in YouTube Studio.
            </div>}
            {review.error && <div className="notice error">{review.error.message}</div>}
            {current && review.reviewable && <fieldset className="stack" disabled={action.isPending}>
              <legend>Confirm public upload</legend>
              <label className="inline-check"><input type="checkbox" checked={confirm}
                onChange={(event) => setConfirm(event.target.checked)} />I approve this exact video and metadata for public upload to EpochByte.</label>
              <label className="inline-check"><input type="checkbox" checked={certify}
                onChange={(event) => setCertify(event.target.checked)} />
                <span>I certify that this video follows the <LinkOut url="https://www.youtube.com/howyoutubeworks/policies/community-guidelines/">YouTube Community Guidelines</LinkOut>.</span>
              </label>
              {dirty && <p className="muted">Save and review your metadata edits before approving.</p>}
              <div className="action-row">
                <button className="button primary" disabled={!ready || !confirm || !certify || dirty}
                  onClick={() => action.mutate({ name: 'approve', body: {
                    approval_sha256: review.approval_sha256, confirm_public: true, certify_community_guidelines: true,
                  } })}>Approve &amp; Publish</button>
                {review.can_regenerate && <button className="button" onClick={() =>
                  action.mutate({ name: 'regenerate', body: { revision: draft.revision } })}>Request Regeneration</button>}
                <button className="button" onClick={() =>
                  action.mutate({ name: 'reject', body: { revision: draft.revision } })}>Reject Video</button>
              </div>
              {review.can_regenerate && <p className="muted">Regeneration replaces the visuals once and reuses the verified script and narration.</p>}
            </fieldset>}
            <Feedback error={action.error} />
          </div>
        </Panel>
        <Panel title="Research and validation"><div className="panel-body stack">
          <div><strong>Factual verification</strong> · {review.factual ? (review.factual.passed ? 'Passed' : 'Failed') : 'Unavailable'}
            {review.factual?.issues.map((issue) => <p key={issue}>{issue}</p>)}</div>
          <div><strong>Video quality</strong> · {review.quality ? (review.quality.passed ? 'Passed' : 'Failed') : 'Unavailable'}</div>
          {review.safety && <details><summary>Publishing safety · {review.safety.passed ? 'Passed' : 'Failed'}</summary>
            <ul>{Object.entries(review.safety.checks).map(([check, passed]) =>
              <li key={check}>{human(check)} · {passed ? 'Passed' : 'Failed'}</li>)}</ul>
            {review.safety.issues.map((issue) => <p key={issue}>{issue}</p>)}
          </details>}
          <ul>{review.sources.map((source, index) => <li key={index}><LinkOut url={source.url}>{source.title}</LinkOut></li>)}</ul>
        </div></Panel>
      </div>
      <div className="stack">
        <Panel title="Publishing details"><dl className="rows">
          <div><dt>Channel</dt><dd>EpochByte · {review.channel_id}</dd></div>
          <div><dt>Visibility</dt><dd>Public</dd></div>
          <div><dt>Duration</dt><dd>{review.quality ? review.quality.duration_seconds.toFixed(1) + ' seconds' : '—'}</dd></div>
          <div><dt>Made for kids</dt><dd>{metadata.made_for_kids ? 'Yes' : 'No'}</dd></div>
          <div><dt>Synthetic media</dt><dd>{metadata.contains_synthetic_media ? 'Yes' : 'No'}</dd></div>
          <div><dt>Approval window</dt><dd>{review.day} until midnight IST</dd></div>
          <div><dt>API usage</dt><dd>{review.usage.model_requests} model requests · {review.usage.model_tokens} reported tokens
            {review.usage.cloudflare_neurons !== null && <><br />{review.usage.cloudflare_neurons.toFixed(1)} Cloudflare Neurons</>}
            <br />One YouTube upload plus verification calls</dd></div>
          <div><dt>Estimated paid API cost</dt><dd>₹{review.usage.estimated_paid_cost_inr}</dd></div>
        </dl></Panel>
        {current && review.editable && <Panel title="Edit metadata"><MetadataForm id={id} publication={draft} daily
          disableSave={action.isPending} onDirty={(value) => { setDirty(value); setConfirm(false); setCertify(false) }} /></Panel>}
        <Panel title="Exact YouTube metadata"><div className="panel-body stack">
          <strong>{review.youtube_metadata.snippet.title}</strong>
          <p className="pre-line">{review.youtube_metadata.snippet.description}</p>
          <p>{metadata.hashtags.map((tag) => '#' + tag).join(' ')}</p>
          <details><summary>Category and upload tags</summary>
            <p>Category {review.youtube_metadata.snippet.categoryId}</p>
            <p>{review.youtube_metadata.snippet.tags.join(', ')}</p>
            <p>Paid promotion disclosure · No</p>
          </details>
        </div></Panel>
      </div>
    </div>
  }}</Data>
}

function DraftDetail({ id }: { id: string }) {
  const video = useData<{ id: string; title: string | null; publication: Publication | null }>('/videos/' + id, 5_000)
  const media = useData<Video & { daily_public?: boolean }>('/dashboard/media/' + id)
  const prepare = useAction(() => api('/videos/' + id + '/metadata', { method: 'POST' }))
  return <Data query={video}>{(record) => <>
    <Link className="back-link" to="/approvals">All drafts</Link>
    <div className="record-heading"><h2>{record.publication?.metadata.title ?? record.title ?? 'Untitled Short'}</h2></div>
    {record.publication ? (record.publication.metadata.visibility === 'public' && !media.isSuccess
      ? <Panel title="Publishing draft"><div className="panel-body">
          {media.isError ? <Feedback error={media.error} /> : <p>Loading the review package…</p>}
        </div></Panel>
      : media.data?.daily_public
      ? <DailyReview key={record.publication.revision} id={id} draft={record.publication} poster={media.data.thumbnail_url} />
      : <DraftReview key={record.publication.revision} id={id} draft={record.publication} poster={media.data?.thumbnail_url ?? null} />)
      : <Panel title="Publishing draft"><div className="panel-body stack">
        <p>Prepare metadata and bind the finished video to a review revision.</p>
        <Feedback error={prepare.error} />
        <button className="button primary" disabled={prepare.isPending || !media.data?.preview_url} onClick={() => prepare.mutate()}>Prepare draft</button>
      </div></Panel>}
  </>}</Data>
}

export function ApprovalsPage() {
  const { videoId } = useParams()
  const [page, setPage] = useState(0)
  const query = useData<Draft[]>('/dashboard/approvals?page=' + page, 5_000, !videoId)
  return <>
    <Heading title="Approval Queue" description="Review the exact revision of each Short before authorizing an upload." />
    {videoId ? <DraftDetail key={videoId} id={videoId} /> : <Data query={query}>{(items) => {
      const pending = items.filter((item) => item.status === 'awaiting_approval')
      const history = items.filter((item) => item.status !== 'awaiting_approval')
      const list = (drafts: Draft[]) => <div className="item-list">{drafts.map((draft) =>
        <Link to={'/approvals/' + draft.video_id} key={draft.video_id}>
          <div><strong>{draft.title}</strong><p>Revision {draft.revision} · {date(draft.updated_at)}</p>
            {draft.revision_note && <p>Revision requested · {draft.revision_note}</p>}</div><Pill value={draft.status} />
        </Link>)}</div>
      return <div className="stack">
        <Panel title="Pending review">{pending.length ? list(pending) : <Empty title="No pending drafts on this page" />}</Panel>
        <Panel title="Review and upload history">{history.length ? list(history) : <Empty title="No review history on this page" />}</Panel>
        <Pager page={page} count={items.length} size={30} change={setPage} />
      </div>
    }}</Data>}
  </>
}
