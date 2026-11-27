// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { App } from './App'
import { date, metric } from './ui'
import type { Analytics, Publication } from './types'

const settings = {
  database: 'ready',
  providers: { groq: 'unavailable', gemini: 'unavailable', cloudflare: 'unavailable' },
  youtube: { connected: false, uploads_enabled: false, nonprivate_enabled: false },
  quota: { day: '2026-11-26', used: 0, limit: 10, neurons: null, neuron_limit: 9000 },
  channel: { name: 'AutoTube', timezone: 'Asia/Kolkata', daily_video_count: 1, daily_budget_inr: 0, visibility: 'private' },
}
const time = '2026-11-26T07:00:00Z'

function response(data: unknown, status = 200) {
  return new Response(JSON.stringify(data), { status, headers: { 'Content-Type': 'application/json' } })
}

function mount(path: string, handle: (url: string, init?: RequestInit) => Response | Promise<Response>) {
  const fetchMock = vi.fn((url: string, init?: RequestInit) => Promise.resolve(handle(url.replace('/api/v1', ''), init)))
  vi.stubGlobal('fetch', fetchMock)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={[path]}><App /></MemoryRouter></QueryClientProvider>)
  return fetchMock
}

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  localStorage.clear()
  sessionStorage.clear()
})

describe('operator dashboard', () => {
  it('signs in with a same-origin request and renders actual service state', async () => {
    const fetch = mount('/settings', (path, init) => {
      if (path === '/dashboard/session') return response({ authenticated: init?.method === 'POST', configured: true })
      if (path === '/dashboard/settings') return response(settings)
      return response({}, 404)
    })
    const password = await screen.findByLabelText('Dashboard password')
    fireEvent.change(password, { target: { value: 'fixture-dashboard-password' } })
    fireEvent.click(screen.getByRole('button', { name: 'Sign in' }))
    expect(await screen.findByRole('heading', { name: 'Settings' })).toBeTruthy()
    expect(await screen.findAllByText('Unavailable')).toHaveLength(4)
    expect(screen.getAllByText('Disabled')).toHaveLength(2)
    expect(fetch).toHaveBeenCalledWith('/api/v1/dashboard/session', expect.objectContaining({
      credentials: 'same-origin', method: 'POST', headers: {
        'Content-Type': 'application/json', 'X-AutoTube-Dashboard': '1',
      },
    }))
    expect(localStorage.length).toBe(0)
    expect(sessionStorage.length).toBe(0)
  })

  it('shows recovery for an eligible paused checkpoint and sends a resume action', async () => {
    const fetch = mount('/pipeline/example', (path) => {
      if (path === '/dashboard/session') return response({ authenticated: true })
      if (path === '/dashboard/runs/example/resume') return response({ id: 'example' }, 202)
      if (path === '/dashboard/runs/example') return response({
        id: 'example', topic: 'Lunar phases', status: 'paused', stage: 'evaluate_script', mode: 'live',
        created_at: time, updated_at: time, busy: false, resumable: true, unavailable: null,
        checkpoints: [{ id: '123', stage: 'generate_script', timestamp: time, next: ['evaluate_script'], step: 3 }],
        retries: { generate_script: 1 }, errors: [{
          stage: 'evaluate_script', code: 'provider_unavailable', retryable: true, message: 'The provider is unavailable.',
        }],
        decision: null, notes: [
          'Approved feed returned HTTP 503.', 'Switched to Lunar phases after evidence recovery.',
        ], scripts: [], sources: [], strategy: null, videos: [],
      })
      return response({}, 404)
    })
    expect(await screen.findByText('The provider is unavailable.')).toBeTruthy()
    expect(screen.getByText('Routed to Evaluate script')).toBeTruthy()
    expect(screen.getByRole('region', { name: 'Research activity' })).toBeTruthy()
    expect(screen.getByText('Approved feed returned HTTP 503.')).toBeTruthy()
    expect(screen.getByText('Switched to Lunar phases after evidence recovery.')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Resume workflow' }))
    await waitFor(() => expect(fetch).toHaveBeenCalledWith('/api/v1/dashboard/runs/example/resume', expect.objectContaining({ method: 'POST' })))
    expect(await screen.findByText('Workflow recovery requested.')).toBeTruthy()
  })

  it('requires the exact media to load for approval and handles superseded drafts', async () => {
    const draft: Publication = {
      revision: 4, status: 'awaiting_approval', description_preview: 'Description', disclosure: '', history: [],
      metadata: { title: 'Moon', description: 'Description', hashtags: [], category_id: '27',
        made_for_kids: false, contains_synthetic_media: true, visibility: 'private', publish_at: null },
    }
    let superseded = false
    const fetch = mount('/approvals/test-video', (path) => {
      if (path === '/dashboard/session') return response({ authenticated: true })
      if (path === '/dashboard/settings') return response(settings)
      if (path === '/dashboard/media/test-video') return response({ thumbnail_url: null })
      if (path === '/dashboard/approvals/test-video/revisions') return response([])
      if (path === '/videos/test-video/approve') {
        superseded = true
        return response({ detail: { message: 'This video has no pending review.' } }, 409)
      }
      if (path === '/videos/test-video') {
        return response({ id: 'test-video', publication: { ...draft, status: superseded ? 'superseded' : draft.status } })
      }
      return response({}, 404)
    })
    const approve = await screen.findByRole<HTMLButtonElement>('button', { name: 'Approve revision' })
    expect(approve.disabled).toBe(true)
    const video = screen.getByLabelText('Vertical Short preview')
    expect(video.getAttribute('src')).toBe('/api/v1/dashboard/approvals/test-video/preview/4')
    fireEvent.loadedData(video)
    expect(approve.disabled).toBe(false)
    expect(await screen.findByText('YouTube uploads are disabled on the server.')).toBeTruthy()
    fireEvent.click(approve)
    expect(await screen.findByText('This draft was superseded')).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Approve revision' })).toBeNull()
    expect(fetch).toHaveBeenCalledWith('/api/v1/videos/test-video/approve', expect.objectContaining({ body: '{"revision":4}' }))
    expect(fetch.mock.calls.some(([url]) => url.endsWith('/publish'))).toBe(false)
  })

  it('keeps missing metrics distinct from zero and suppresses synthetic analytics', async () => {
    expect(metric(0)).toBe('0')
    expect(metric(null)).toBe('—')
    expect(date(null)).toBe('Unavailable')
    const synthetic: Analytics = {
      report: {
        source: 'synthetic', reason: null, comparisons: [], videos: [{
          eligible: true, limitations: [], topic: 'Synthetic sample should be hidden',
          snapshot: { id: 'x', video_id: 'y', status: 'available', collected_at: time, start_date: null,
            end_date: null, metrics: { views: 9 }, missing_metrics: [], reason: null },
        }],
      },
      history: [],
    }
    mount('/analytics', (path) => {
      if (path === '/dashboard/session') return response({ authenticated: true })
      if (path === '/dashboard/analytics/videos') return response([])
      return response(synthetic)
    })
    expect(await screen.findByText('YouTube analytics unavailable')).toBeTruthy()
    expect(screen.queryByText('Synthetic sample should be hidden')).toBeNull()
  })
})

describe('daily automation', () => {
  it('saves a schedule, displays real retry state and requests recovery', async () => {
    let schedule = { enabled: false, local_time: '17:00', timezone: 'Asia/Kolkata', mode: 'semi_autonomous' }
    const execution = {
      id: 'daily-run', day: '2026-11-26', timezone: 'Asia/Kolkata', trigger: 'scheduled',
      status: 'retry_wait', stage: 'collect_evidence', attempts: 1, scheduled_for: time, attempted_at: time,
      retry_at: time, research_id: 'daily-run', eligible_recovery: true,
      error: { code: 'provider_quota', message: 'The provider is cooling down.' },
    }
    const fetch = mount('/automation', (path, init) => {
      if (path === '/dashboard/session') return response({ authenticated: true })
      if (path === '/dashboard/settings') return response(settings)
      if (path === '/dashboard/automation/run' || path.endsWith('/daily-run/recover')) return response({ id: 'daily-run' }, 202)
      if (path === '/dashboard/automation') {
        if (init?.method === 'PUT') {
          schedule = JSON.parse(String(init.body))
          return new Response(null, { status: 204 })
        }
        return response({
          ...schedule, next_execution: schedule.enabled ? time : null, last_execution: execution,
          max_attempts: 3, active: false, history: [execution],
        })
      }
      return response({}, 404)
    })
    expect(await screen.findByText('The provider is cooling down.')).toBeTruthy()
    const enabled = screen.getByRole<HTMLInputElement>('checkbox', { name: /Daily automation/ })
    expect(enabled.checked).toBe(false)
    fireEvent.click(enabled)
    fireEvent.change(screen.getByLabelText('Execution time'), { target: { value: '21:15' } })
    fireEvent.change(screen.getByLabelText('IANA time zone'), { target: { value: 'Europe/London' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save schedule' }))
    await waitFor(() => expect(fetch).toHaveBeenCalledWith('/api/v1/dashboard/automation', expect.objectContaining({
      method: 'PUT', body: '{"enabled":true,"local_time":"21:15","timezone":"Europe/London","mode":"semi_autonomous","publish_time":null,"public_enabled":false}',
    })))
    fireEvent.click(screen.getByRole('button', { name: 'Run now' }))
    await waitFor(() => expect(fetch).toHaveBeenCalledWith('/api/v1/dashboard/automation/run', expect.objectContaining({ method: 'POST' })))
    fireEvent.click(screen.getByRole('button', { name: 'Recover workflow' }))
    await waitFor(() => expect(fetch).toHaveBeenCalledWith('/api/v1/dashboard/automation/daily-run/recover',
      expect.objectContaining({ method: 'POST' })))
    expect(await screen.findByText('Recovery queued.')).toBeTruthy()
    expect(screen.getByRole('link', { name: 'View workflow' }).getAttribute('href')).toBe('/pipeline/daily-run')
    expect(screen.getByText('Shared external requests')).toBeTruthy()
  })
})
