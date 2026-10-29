import { useCallback, useEffect, useRef, useState } from 'react';
import type { FormEvent } from 'react';
import { ArrowRight, Check, ChevronRight, Copy, Database, Download, LayoutDashboard, ListFilter, LoaderCircle, LockKeyhole, LogOut, Menu, RefreshCw, ShieldCheck, TrendingUp, Users, X } from 'lucide-react';
import { api, ApiError, date, messageOf, request } from './api';
import type { Dashboard, Listing, Options, User, View } from './types';
import { defaults, filterError, queryString, useUrlState } from './urlState';
import { Brand, ErrorNotice, Loading } from './ui';
import FilterBar from './FilterBar';
import { AreaComparison, AreaExplorer, AssetBreakdown, CoverageNote, ListingTable, MetricStrip, PriceTrends } from './Market';
import { Collection, Team } from './Workspaces';
import Duplicates from './Duplicates';
import ListingDialog from './ListingDialog';

const navigation = [
  { id: 'overview' as const, label: 'Overview', title: 'Market overview', icon: LayoutDashboard, description: 'Understand the asking-price landscape. Start with the evidence.' },
  { id: 'listings' as const, label: 'Listings', title: 'Property listings', icon: ListFilter, description: 'Explore the latest observed inventory and inspect original source records.' },
  { id: 'trends' as const, label: 'Price trends', title: 'Price trends', icon: TrendingUp, description: 'Follow genuine observations as history builds, one collection at a time.' },
  { id: 'duplicates' as const, label: 'Duplicates', title: 'Duplicate review', icon: Copy, description: 'Confirm which agency ads describe the same property, so counts and medians reflect distinct homes.' },
  { id: 'collection' as const, label: 'Collection', title: 'Data collection', icon: Database, description: 'Monitor source collection, scheduled runs and recent job outcomes.' },
  { id: 'team' as const, label: 'Team', title: 'Team access', icon: Users, description: 'Create individual accounts for your shared property research workspace.' },
];

function Login({ onLogin, sessionNote }: { onLogin: (user: User) => void; sessionNote: string }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const controllerRef = useRef<AbortController | null>(null);
  useEffect(() => () => controllerRef.current?.abort(), []);
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const form = new FormData(event.currentTarget);
    setBusy(true);
    setError('');
    const controller = new AbortController();
    controllerRef.current = controller;
    try {
      const user = await api<User>('/api/auth/login', { method: 'POST', body: JSON.stringify({ email: String(form.get('email') ?? '').trim(), password: form.get('password') }), signal: controller.signal });
      if (!controller.signal.aborted) onLogin(user);
    } catch (failure) {
      if (!controller.signal.aborted) setError(messageOf(failure));
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }
  return <main className="login-page"><section className="login-context"><Brand /><div className="login-context-body"><div className="login-rule" /><h2>Property research.<br />Grounded in evidence.</h2><p>A shared view of Cyprus property listings, source-reported asking prices and real observation history.</p><div className="login-principles"><span><Database size={17} />Original source records</span><span><TrendingUp size={17} />History collected from now</span><span><Users size={17} />Named team access</span></div></div><div className="login-context-footer">CYPRUS PROPERTY INTELLIGENCE<span>Research workspace</span></div></section><section className="login-main"><div className="login-form-wrap"><span className="login-lock"><LockKeyhole size={23} strokeWidth={1.5} /></span><h1>Sign in to your workspace</h1><p>Use the account provided by your team administrator.</p>{sessionNote && <div className="notice neutral-notice" role="status"><p>{sessionNote}</p></div>}<form onSubmit={event => void submit(event)}>{error && <ErrorNotice message={error} />}<fieldset disabled={busy}><label className="field"><span>Email address</span><input name="email" type="email" autoComplete="username" placeholder="name@company.com" maxLength={320} required autoFocus /></label><label className="field"><span>Password</span><input name="password" type="password" autoComplete="current-password" maxLength={128} required /></label><button className="button primary login-submit" type="submit">{busy ? <><LoaderCircle size={17} className="spin" />Signing in…</> : <>Sign in<ArrowRight size={17} /></>}</button></fieldset></form><div className="login-help"><ShieldCheck size={18} /><p>Access is managed by your administrator. Contact them if you need an account or help signing in.</p></div></div><span className="login-bottom-note">Asking prices. Source-reported locations. No invented history.</span></section></main>;
}

function DashboardShell({ user, onLogout }: { user: User; onLogout: () => void }) {
  const { filters, view, updateFilters, navigate } = useUrlState();
  const [data, setData] = useState<Dashboard | null>(null);
  const [options, setOptions] = useState<Options | null>(null);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState('');
  const [revision, setRevision] = useState(0);
  const [mobileNav, setMobileNav] = useState(false);
  const [selected, setSelected] = useState<Listing | null>(null);
  const [exporting, setExporting] = useState(false);
  const [exportNotice, setExportNotice] = useState('');
  const [actionError, setActionError] = useState('');
  const [signingOut, setSigningOut] = useState(false);
  const exportController = useRef<AbortController | null>(null);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const previousView = useRef(view);
  const query = queryString(filters);
  const validationError = filterError(filters);
  const refresh = useCallback(() => setRevision(value => value + 1), []);
  const reset = useCallback(() => updateFilters({ ...defaults }), [updateFilters]);
  const currentView: View = view === 'team' && !user.is_admin ? 'overview' : view;
  const page = navigation.find(item => item.id === currentView)!;
  const inventoryView = ['overview', 'listings', 'trends'].includes(currentView);
  useEffect(() => {
    if (view === 'team' && !user.is_admin) navigate('overview');
  }, [view, user.is_admin, navigate]);
  useEffect(() => {
    document.title = `${page.title} · Develeco · Cyprus Property Intelligence`;
    setMobileNav(false);
    if (previousView.current !== view) headingRef.current?.focus();
    previousView.current = view;
  }, [view, page.title]);
  useEffect(() => {
    const close = (event: KeyboardEvent) => { if (event.key === 'Escape') setMobileNav(false); };
    window.addEventListener('keydown', close);
    return () => window.removeEventListener('keydown', close);
  }, []);
  useEffect(() => () => exportController.current?.abort(), []);
  useEffect(() => {
    const controller = new AbortController();
    setExportNotice('');
    if (validationError) { setBusy(false); setData(null); return () => controller.abort(); }
    setBusy(true);
    setError('');
    setData(null);
    api<Dashboard>(`/api/dashboard?${query}`, { signal: controller.signal })
      .then(result => {
        if (controller.signal.aborted) return;
        setData(result);
        setOptions(result.options);
      })
      .catch(failure => { if (!controller.signal.aborted) setError(messageOf(failure)); })
      .finally(() => { if (!controller.signal.aborted) setBusy(false); });
    return () => controller.abort();
  }, [query, revision, validationError, inventoryView]);
  async function exportCsv() {
    if (exporting) return;
    setExporting(true);
    setActionError('');
    setExportNotice('');
    const controller = new AbortController();
    exportController.current = controller;
    try {
      const response = await request(`/api/export?${query}`, { signal: controller.signal });
      const blob = await response.blob();
      if (controller.signal.aborted) return;
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = 'cyprus-property-listings.csv';
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      setExportNotice('CSV downloaded. Includes every matching property, not just this page.');
    } catch (failure) {
      if (!controller.signal.aborted) setActionError(messageOf(failure));
    } finally {
      if (!controller.signal.aborted) setExporting(false);
    }
  }
  async function signOut() {
    if (signingOut) return;
    setSigningOut(true);
    setActionError('');
    try {
      await api('/api/auth/logout', { method: 'POST' });
      onLogout();
    } catch (failure) {
      setActionError(messageOf(failure));
      setSigningOut(false);
    }
  }
  return <div className="app-shell"><a className="skip-link" href="#main-content" onClick={event => { event.preventDefault(); document.getElementById('main-content')?.focus(); }}>Skip to main content</a><aside className={`sidebar ${mobileNav ? 'nav-open' : ''}`}><div className="sidebar-brand"><Brand /><button className="icon-button mobile-menu" onClick={() => setMobileNav(!mobileNav)} aria-label={mobileNav ? 'Close navigation' : 'Open navigation'} aria-expanded={mobileNav} aria-controls="workspace-navigation">{mobileNav ? <X size={21} /> : <Menu size={21} />}</button></div><div className="sidebar-content" id="workspace-navigation"><div className="workspace-label">Team workspace</div><nav aria-label="Main navigation">{navigation.filter(item => item.id !== 'team' || user.is_admin).map(item => <button key={item.id} className={`nav-link ${currentView === item.id ? 'active' : ''}`} aria-current={currentView === item.id ? 'page' : undefined} onClick={() => { navigate(item.id); setMobileNav(false); }}><item.icon size={18} strokeWidth={1.7} /><span>{item.label}</span>{currentView === item.id && <span className="nav-current-dot" />}</button>)}</nav><div className="sidebar-bottom"><div className="research-note"><ShieldCheck size={20} strokeWidth={1.5} /><strong>Evidence, not estimates.</strong><p>Asking-price research built from source observations.</p></div><div className="user-block"><span className="user-avatar" aria-hidden="true">{user.name.split(/\s+/).slice(0, 2).map(part => part[0]).join('').toUpperCase()}</span><span><strong title={user.name}>{user.name}</strong><small>{user.is_admin ? 'Administrator' : 'Viewer'}</small></span></div><button className="signout-button" onClick={() => void signOut()} disabled={signingOut}><LogOut size={16} />{signingOut ? 'Signing out…' : 'Sign out'}</button></div></div></aside>
    <div className="main-column"><div className="workspace-topbar"><span>Research workspace<ChevronRight size={13} /><strong>Cyprus</strong></span><span className="source-freshness"><ClockStatus />{data?.summary.last_observed_at ? `Latest observation · ${date(data.summary.last_observed_at, true)}` : busy ? 'Checking source observations…' : 'No matching observations'}</span></div><main id="main-content" className="main-content" tabIndex={-1}><header className="page-header"><div><h1 ref={headingRef} tabIndex={-1}>{page.title}</h1><p>{page.description}</p></div><div className="header-actions"><button className="button secondary" onClick={refresh} disabled={busy} aria-label="Refresh data"><RefreshCw size={15} className={busy ? 'spin' : ''} /><span>Refresh</span></button><button className="button primary" onClick={() => void exportCsv()} disabled={exporting || busy || !data || data.summary.count === 0 || !!validationError}>{exporting ? <LoaderCircle size={15} className="spin" /> : <Download size={15} />}<span>{exporting ? 'Exporting…' : 'Export CSV'}</span></button></div></header>
      {actionError && <ErrorNotice message={actionError} />}
      {exportNotice && <div className="notice success-notice" role="status"><Check size={17} /><p>{exportNotice}</p></div>}
      <FilterBar filters={filters} options={options} update={updateFilters} reset={reset} />
      {validationError && <div className="notice error-notice" role="alert"><p>{validationError} Open Filters to correct the range.</p></div>}
      {error && <ErrorNotice message={error} retry={refresh} />}
      {inventoryView && <div className="inventory-content" aria-busy={busy}>{busy ? <Loading /> : data && !validationError && <><MetricStrip data={data} filters={filters} /><CoverageNote data={data} />{currentView === 'overview' && <><div className="analysis-grid"><AreaComparison data={data} filters={filters} update={updateFilters} /><AssetBreakdown data={data} filters={filters} update={updateFilters} /></div><ListingTable data={data} filters={filters} update={updateFilters} onOpen={setSelected} reset={reset} overview showAll={() => navigate('listings')} /></>}{currentView === 'listings' && <><ListingTable data={data} filters={filters} update={updateFilters} onOpen={setSelected} reset={reset} /><AreaExplorer data={data} filters={filters} update={updateFilters} /></>}{currentView === 'trends' && <PriceTrends data={data} filters={filters} update={updateFilters} />}</>}</div>}
      {currentView === 'duplicates' && <Duplicates admin={user.is_admin} onChanged={refresh} revision={revision} />}
      {currentView === 'collection' && <Collection user={user} revision={revision} refreshDashboard={refresh} />}
      {currentView === 'team' && <Team user={user} />}
      <footer className="workspace-footer"><span>Develeco · Cyprus Property Intelligence</span><span>Asking prices, not completed transactions · Source-reported geography</span></footer>
    </main></div>{selected && <ListingDialog listing={selected} onClose={() => setSelected(null)} />}</div>;
}

function ClockStatus() {
  return <span className="freshness-mark" aria-hidden="true" />;
}

export default function App() {
  const [user, setUser] = useState<User | null>(null);
  const [checking, setChecking] = useState(true);
  const [error, setError] = useState('');
  const [sessionNote, setSessionNote] = useState('');
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setChecking(true);
    setError('');
    api<User>('/api/auth/me', { signal: controller.signal })
      .then(result => { if (!controller.signal.aborted) setUser(result); })
      .catch(failure => {
        if (controller.signal.aborted) return;
        if (failure instanceof ApiError && failure.status === 401) setUser(null);
        else setError(messageOf(failure));
      })
      .finally(() => { if (!controller.signal.aborted) setChecking(false); });
    return () => controller.abort();
  }, [revision]);
  useEffect(() => {
    const expired = () => { setUser(null); setSessionNote('Your session has ended. Sign in again to continue.'); };
    window.addEventListener('session-expired', expired);
    return () => window.removeEventListener('session-expired', expired);
  }, []);
  if (checking || error) return <main className="session-screen"><Brand />{checking ? <Loading>Connecting to your workspace…</Loading> : <ErrorNotice message={error} retry={() => setRevision(value => value + 1)} />}</main>;
  if (!user) return <Login onLogin={result => { setSessionNote(''); setUser(result); }} sessionNote={sessionNote} />;
  return <DashboardShell user={user} onLogout={() => { setUser(null); setSessionNote('You have been signed out.'); }} />;
}
