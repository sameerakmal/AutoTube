import { useState } from 'react'
import { Film, RefreshCw, Youtube } from 'lucide-react'
import { Link, useParams } from 'react-router-dom'
import { api, useAction, useData } from './api'
import type { Publication, Video } from './types'
import { Data, date, Empty, Feedback, Heading, human, LinkOut, metric, Pager, Panel, Pill, VideoPreview } from './ui'

function Processing({ id }: { id: string }) {
  const status = useAction(() =>
    api<{ processing: string | null; upload_status: string | null; visibility: string | null }>(
      '/dashboard/media/' + id + '/processing', { method: 'POST' },
    ))
  return <div className="panel-body stack">
    <button className="button" disabled={status.isPending} onClick={() => status.mutate()}>
      <RefreshCw size={16} />{status.isPending ? 'Checking…' : 'Check YouTube processing'}
    </button>
    <Feedback error={status.error} />
    {status.data && <dl className="rows inset">
      <div><dt>Processing</dt><dd>{human(status.data.processing)}</dd></div>
      <div><dt>Upload state</dt><dd>{human(status.data.upload_status)}</dd></div>
      <div><dt>Current visibility</dt><dd>{human(status.data.visibility)}</dd></div>
    </dl>}
  </div>
}

function VideoRecord({ id }: { id: string }) {
  const video = useData<Video>('/dashboard/media/' + id, 5_000)
  const publication = useData<{ publication: Publication | null }>('/videos/' + id, 10_000)
  return <Data query={video}>{(item) => <>
    <Link className="back-link" to="/library">All videos</Link>
    <div className="record-heading split"><h2>{item.title ?? 'Untitled Short'}</h2><Pill value={item.status} /></div>
    <div className="dual-grid">
      <Panel title="Short preview">
        <div className="panel-body"><VideoPreview url={item.preview_url} poster={item.thumbnail_url} /></div>
      </Panel>
      <div className="stack">
        <Panel title="Video details"><dl className="rows">
          <div><dt>Created</dt><dd>{date(item.created_at)}</dd></div>
          <div><dt>Duration</dt><dd>{item.duration == null ? 'Unavailable' : metric(item.duration) + ' s'}</dd></div>
          <div><dt>Production stage</dt><dd>{human(item.stage)}</dd></div>
          <div><dt>Publication</dt><dd>{item.publication_status ? <Pill value={item.publication_status} /> : 'No draft'}</dd></div>
          <div><dt>YouTube video ID</dt><dd className="break-all">{item.youtube_id ?? 'Unavailable'}</dd></div>
          <div><dt>Recorded visibility</dt><dd>{human(item.visibility)}</dd></div>
        </dl><div className="panel-body action-row">
          <Link to={'/studio/' + item.research_id}>Open in Studio</Link>
          <Link to={'/pipeline/' + item.research_id}>Pipeline</Link>
          {item.preview_url && <Link to={'/approvals/' + item.id}>Publishing draft</Link>}
          {item.youtube_id && <LinkOut url={'https://www.youtube.com/shorts/' + encodeURIComponent(item.youtube_id)}>Watch on YouTube</LinkOut>}
        </div></Panel>
        {item.youtube_id && <Panel title="YouTube processing" action={<Youtube size={18} />}><Processing id={item.id} /></Panel>}
        <Data query={publication}>{({ publication }) => publication && publication.history.length > 0 &&
          <Panel title="Upload events"><ul className="detail-list panel-body">{publication.history.map((event, index) =>
            <li key={index}><strong>{human(event.event)}</strong><p className="muted">{date(event.created_at)}</p></li>)}</ul></Panel>}</Data>
      </div>
    </div>
  </>}</Data>
}

export function LibraryPage() {
  const { videoId } = useParams()
  const [page, setPage] = useState(0)
  const [uploaded, setUploaded] = useState(false)
  const query = useData<Video[]>('/dashboard/library?page=' + page + '&uploaded=' + uploaded, 8_000, !videoId)
  return <>
    <Heading title="Video Library" description="Browse generated Shorts, YouTube receipts, and processing status." />
    {videoId ? <VideoRecord key={videoId} id={videoId} /> : <>
      <div className="filter-row" aria-label="Video filters">
        <button className="button" aria-pressed={!uploaded} onClick={() => { setPage(0); setUploaded(false) }}>All productions</button>
        <button className="button" aria-pressed={uploaded} onClick={() => { setPage(0); setUploaded(true) }}>Uploaded</button>
      </div>
      <Data query={query}>{(items) => <>
        {items.length ? <div className="library-grid">{items.map((item) =>
          <Link className="panel video-card" to={'/library/' + item.id} key={item.id}>
            <div className="thumbnail">{item.thumbnail_url ? <img src={item.thumbnail_url} alt="" loading="lazy" /> : <Film size={27} />}
              {item.duration != null && <span>{metric(item.duration)} s</span>}</div>
            <div className="video-card-body"><strong>{item.title ?? 'Untitled Short'}</strong>
              <p>{date(item.created_at, false)}{item.youtube_id ? ' · ' + human(item.visibility) : ''}</p>
              <Pill value={item.publication_status ?? item.status} />
            </div>
          </Link>)}</div>
          : <Panel><Empty title={uploaded ? 'No uploaded Shorts on this page' : 'No videos on this page'} /></Panel>}
        <Pager page={page} count={items.length} size={24} change={setPage} />
      </>}</Data>
    </>}
  </>
}
