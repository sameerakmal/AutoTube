import { lazy, Suspense, useState } from 'react'
import type { FormEvent } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { BarChart3, Clapperboard, Film, GitBranch, LayoutDashboard, ListChecks, LogOut, Menu,
  Play, Timer, Settings as SettingsIcon, Sparkles, X } from 'lucide-react'
import { NavLink, Route, Routes, useLocation } from 'react-router-dom'
import { api, sessionPath, useData } from './api'
import type { Session } from './api'
import { Data, Feedback, Heading, Loading } from './ui'
import { OverviewPage, SettingsPage } from './Overview'
import { PipelinePage } from './Pipeline'
import { StudioPage } from './Studio'
import { ApprovalsPage } from './Approvals'
import { LibraryPage } from './Library'
import { StrategyPage } from './Strategy'
import { AutomationPage } from './Automation'

const Analytics = lazy(() => import('./Analytics'))
const navigation = [
  { path: '/', name: 'Overview', icon: LayoutDashboard },
  { path: '/pipeline', name: 'Agent Pipeline', icon: GitBranch },
  { path: '/studio', name: 'Content Studio', icon: Clapperboard },
  { path: '/approvals', name: 'Approval Queue', icon: ListChecks },
  { path: '/library', name: 'Video Library', icon: Film },
  { path: '/analytics', name: 'Analytics', icon: BarChart3 },
  { path: '/strategy', name: 'AI Strategy', icon: Sparkles },
  { path: '/automation', name: 'Automation', icon: Timer },
  { path: '/settings', name: 'Settings', icon: SettingsIcon },
]

function Brand() {
  return <div className="brand"><span className="brand-icon"><Play size={17} fill="currentColor" /></span><span>AutoTube <b>AI</b></span></div>
}

function SignIn({ configured }: { configured: boolean }) {
  const client = useQueryClient()
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<Error | null>(null)
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = event.currentTarget
    const password = new FormData(form).get('password')
    form.reset()
    if (typeof password !== 'string') return
    setError(null)
    setPending(true)
    try {
      const session = await api<Session>(sessionPath, { method: 'POST', body: { password } })
      client.setQueryData([sessionPath], session)
    } catch (failure) {
      setError(failure instanceof Error ? failure : new Error('Sign-in failed.'))
    } finally {
      setPending(false)
    }
  }
  return <main className="login">
    <section className="login-card">
      <Brand />
      <h1>Operator sign-in</h1>
      <p>Access your Short production workspace.</p>
      {configured ? <form className="stack" onSubmit={submit}>
        <label>Dashboard password<input name="password" type="password" autoComplete="current-password" required maxLength={512} /></label>
        <Feedback error={error} />
        <button className="button primary" disabled={pending}>{pending ? 'Signing in…' : 'Sign in'}</button>
      </form> : <div className="notice" role="status">Set AUTOTUBE_DASHBOARD_PASSWORD on the server to enable dashboard sign-in.</div>}
    </section>
  </main>
}

function Workspace() {
  const client = useQueryClient()
  const location = useLocation()
  const [menuPath, setMenuPath] = useState<string | null>(null)
  const menu = menuPath === location.pathname
  const current = navigation.find(({ path }) => location.pathname === path ||
    (path !== '/' && location.pathname.startsWith(path + '/')))
  const logout = useMutation({
    mutationFn: () => api(sessionPath, { method: 'DELETE' }),
    onSuccess: async () => {
      client.setQueryData([sessionPath], { authenticated: false, configured: true })
      await client.cancelQueries({ predicate: (query) => query.queryKey[0] !== sessionPath })
      client.removeQueries({ predicate: (query) => query.queryKey[0] !== sessionPath })
    },
  })
  return <div className="workspace">
    <a className="skip" href="#content">Skip to content</a>
    {menu && <button className="scrim" aria-label="Close navigation" onClick={() => setMenuPath(null)} />}
    <aside className={'sidebar' + (menu ? ' open' : '')}>
      <div className="sidebar-brand"><Brand /><button className="icon-button mobile-toggle" aria-label="Close navigation" onClick={() => setMenuPath(null)}><X size={20} /></button></div>
      <nav aria-label="Main navigation">
        {navigation.map(({ path, name, icon: Icon }) => <NavLink key={path} to={path} end={path === '/'} onClick={() => setMenuPath(null)}>
          <Icon size={18} />{name}
        </NavLink>)}
      </nav>
      <div className="sidebar-footer">
        <button className="sign-out" onClick={() => logout.mutate()} disabled={logout.isPending}><LogOut size={17} />Sign out</button>
        <Feedback error={logout.error} />
      </div>
    </aside>
    <div className="main-shell">
      <div className="topbar">
        <button className="icon-button mobile-toggle" aria-label="Open navigation" aria-expanded={menu}
          onClick={() => setMenuPath(menu ? null : location.pathname)}><Menu size={21} /></button>
        <span>Workspace</span><span aria-hidden="true">/</span><strong>{current?.name ?? 'Page'}</strong>
      </div>
      <main id="content" className="content">
        <Suspense fallback={<Loading />}><Routes>
          <Route index element={<OverviewPage />} />
          <Route path="pipeline/:runId?" element={<PipelinePage />} />
          <Route path="studio/:runId?" element={<StudioPage />} />
          <Route path="approvals/:videoId?" element={<ApprovalsPage />} />
          <Route path="library/:videoId?" element={<LibraryPage />} />
          <Route path="analytics" element={<Analytics />} />
          <Route path="strategy" element={<StrategyPage />} />
          <Route path="automation" element={<AutomationPage />} />
          <Route path="settings" element={<SettingsPage />} />
          <Route path="*" element={<Heading title="Page unavailable" description="Choose a page from the workspace navigation." />} />
        </Routes></Suspense>
      </main>
    </div>
  </div>
}

export function App() {
  const session = useData<Session>(sessionPath, 60_000)
  return <Data query={session}>{(result) => result.authenticated ? <Workspace /> : <SignIn configured={result.configured} />}</Data>
}
