import type { ReactNode } from 'react'
import type { UseQueryResult } from '@tanstack/react-query'
import { AlertCircle, ChevronLeft, ChevronRight, CircleCheck, CircleDashed, Inbox, LoaderCircle } from 'lucide-react'

export function human(value: string | null | undefined) {
  if (!value) return 'Unavailable'
  return value.replaceAll('_', ' ').replace(/^./, (letter) => letter.toUpperCase())
}

export function date(value: string | null, time = true) {
  return value ? new Intl.DateTimeFormat(undefined, {
    dateStyle: 'medium', ...(time ? { timeStyle: 'short' } : {}),
  }).format(new Date(value)) : 'Unavailable'
}

export function metric(value: number | null | undefined) {
  return value == null ? '—' : value.toLocaleString(undefined, { maximumFractionDigits: 2 })
}

export function Pill({ value }: { value: string }) {
  const good = ['succeeded', 'uploaded', 'ready', 'connected', 'approved', 'available']
  const warning = ['awaiting_approval', 'paused', 'partial', 'delayed', 'blocked_today', 'needs_reconciliation', 'cooling_down', 'checking_recovery']
  const danger = ['failed', 'rejected', 'unavailable', 'disabled', 'disconnected']
  const tone = good.includes(value) ? 'good' : warning.includes(value) ? 'warn' : danger.includes(value) ? 'danger' : ''
  return <span className={'pill ' + tone}><span aria-hidden="true" />{human(value)}</span>
}

export function Panel({ title, action, children, className = '' }: {
  title?: string; action?: ReactNode; children: ReactNode; className?: string
}) {
  return <section className={'panel ' + className}>
    {title && <div className="panel-header"><h2>{title}</h2>{action}</div>}
    {children}
  </section>
}

export function Empty({ title, children }: { title: string; children?: ReactNode }) {
  return <div className="empty"><Inbox size={23} aria-hidden="true" /><strong>{title}</strong>{children && <p>{children}</p>}</div>
}

export function Feedback({ error, success }: { error?: Error | null; success?: string }) {
  return error ? <div className="notice error" role="alert"><AlertCircle size={17} />{error.message}</div>
    : success ? <div className="notice success" role="status"><CircleCheck size={17} />{success}</div> : null
}

export function Loading() {
  return <div className="loading" role="status"><LoaderCircle size={18} />Loading…</div>
}

export function Data<T>({ query, children }: { query: UseQueryResult<T>; children: (data: T) => ReactNode }) {
  if (query.isPending) return <Loading />
  if (query.isError) return <div className="stack">
    <Feedback error={query.error} /><button className="button" onClick={() => void query.refetch()}>Try again</button>
  </div>
  return <>{children(query.data)}</>
}

export function Heading({ title, description, action }: { title: string; description: string; action?: ReactNode }) {
  return <header className="page-heading"><div><h1>{title}</h1><p>{description}</p></div>{action}</header>
}

export function Pager({ page, count, size, change }: {
  page: number; count: number; size: number; change: (page: number) => void
}) {
  if (page === 0 && count < size) return null
  return <nav aria-label="Pagination" className="pager">
    <button className="button" onClick={() => change(page - 1)} disabled={page === 0}><ChevronLeft size={16} />Previous</button>
    <span>Page {page + 1}</span>
    <button className="button" onClick={() => change(page + 1)} disabled={count < size}>Next<ChevronRight size={16} /></button>
  </nav>
}

export function VideoPreview({ url, poster, onReady, onUnavailable }: {
  url: string | null; poster?: string | null; onReady?: () => void; onUnavailable?: () => void
}) {
  const ready = () => onReady?.()
  return <div className="video-preview">
    {url ? <video src={url} poster={poster ?? undefined} controls playsInline preload="auto"
      onLoadedData={ready} onError={onUnavailable} aria-label="Vertical Short preview">
      Your browser cannot play this video.
    </video> : <div className="preview-placeholder"><CircleDashed size={26} /><span>Preview unavailable</span></div>}
  </div>
}

export function LinkOut({ url, children }: { url: string; children: ReactNode }) {
  try {
    if (!['https:', 'http:'].includes(new URL(url).protocol)) return <>{children}</>
  } catch {
    return <>{children}</>
  }
  return <a href={url} target="_blank" rel="noreferrer">{children}</a>
}
