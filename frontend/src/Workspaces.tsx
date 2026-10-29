import { useEffect, useRef, useState } from 'react';
import type { FormEvent } from 'react';
import { AlertTriangle, Check, Clock3, Database, LoaderCircle, Play, RefreshCw, ShieldCheck, UserPlus } from 'lucide-react';
import { api, ApiError, date, messageOf, number, sourceLabel } from './api';
import type { CrawlStatus, QualityField, SourceQuality, SourceQualityResponse, User } from './types';
import { Empty, ErrorNotice, Loading } from './ui';

export function Collection({ user, revision, refreshDashboard }: { user: User; revision: number; refreshDashboard: () => void }) {
  const [data, setData] = useState<CrawlStatus | null>(null);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [pending, setPending] = useState<string | null>(null);
  const [localRevision, setLocalRevision] = useState(0);
  const [checkedAt, setCheckedAt] = useState<string | null>(null);
  const previous = useRef<CrawlStatus | null>(null);
  const mounted = useRef(true);
  const postController = useRef<AbortController | null>(null);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; postController.current?.abort(); };
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    let timer: number | undefined;
    async function load() {
      try {
        const result = await api<CrawlStatus>('/api/crawls', { signal: controller.signal });
        if (controller.signal.aborted) return;
        const finished = previous.current?.sources.some(source => source.running && result.sources.some(item => item.id === source.id && !item.running));
        const newCompletion = previous.current && result.jobs.some(job => job.finished_at && !previous.current?.jobs.some(item => item.id === job.id && item.finished_at === job.finished_at));
        previous.current = result;
        setData(result);
        setError('');
        setCheckedAt(new Date().toISOString());
        if (finished || newCompletion) refreshDashboard();
      } catch (failure) {
        if (!controller.signal.aborted) setError(messageOf(failure));
      } finally {
        if (!controller.signal.aborted) timer = window.setTimeout(load, 5000);
      }
    }
    void load();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [revision, localRevision, refreshDashboard]);

  async function collect(source: string) {
    if (pending) return;
    setPending(source);
    setError('');
    setNotice('');
    const controller = new AbortController();
    postController.current = controller;
    try {
      await api('/api/crawls', { method: 'POST', body: JSON.stringify({ source }), signal: controller.signal });
      if (!mounted.current) return;
      setNotice(`${sourceLabel(source)} collection request accepted. The source status below will confirm progress.`);
      setLocalRevision(value => value + 1);
      refreshDashboard();
    } catch (failure) {
      if (!mounted.current || controller.signal.aborted) return;
      setError(messageOf(failure));
      if (failure instanceof ApiError && failure.status === 409) setLocalRevision(value => value + 1);
    } finally {
      if (mounted.current) setPending(null);
    }
  }
  return <div className="workspace-stack">
    <div className="section-intro"><Database size={20} /><p>Collect source listings and preserve genuine observations from this point forward. Collection runs across the source; inventory filters do not limit a collection job.</p></div>
    {error && <ErrorNotice message={error} retry={() => setLocalRevision(value => value + 1)} />}
    {notice && <div className="notice success-notice" role="status"><Check size={18} /><p>{notice}</p></div>}
    {!data && !error && <Loading>Loading source and collection status…</Loading>}
    {data && <>
      <section className="panel"><div className="panel-heading"><div><h2>Collection sources</h2><p>Schedule {data.scheduled ? 'enabled' : 'disabled'} · status refreshes every 5 seconds while this view is open</p></div><span className="quiet-badge"><Clock3 size={13} />{data.scheduled ? 'Scheduled' : 'Manual collection'}</span></div>
        {data.sources.length ? <div className="source-list">{data.sources.map(source => <div className="source-row" key={source.id}><div className="source-name"><span className="source-monogram" aria-hidden="true">{sourceLabel(source.id).slice(0, 1).toUpperCase()}</span><div><h3>{sourceLabel(source.id)}</h3><span>{source.enabled ? 'Source enabled' : 'Source disabled'} · {data.scheduled && source.enabled ? (source.interval_minutes === 1440 ? 'Daily (every 24 hours)' : `Every ${number(source.interval_minutes)} minutes`) : `Configured interval: ${source.interval_minutes === 1440 ? 'daily (every 24 hours)' : `${number(source.interval_minutes)} minutes`}`}</span></div></div><div className="source-actions"><span className={`status-badge ${source.running ? 'running' : ''}`}>{source.running && <LoaderCircle size={13} className="spin" />}{source.running ? 'Collecting' : source.enabled ? 'Idle' : 'Disabled'}</span>{user.is_admin && <button className="button primary" disabled={pending !== null || source.running || !source.enabled} onClick={() => void collect(source.id)}>{pending === source.id ? <LoaderCircle size={15} className="spin" /> : <Play size={14} />}{pending === source.id ? 'Requesting…' : 'Collect now'}</button>}</div></div>)}</div> : <Empty title="No collection sources configured">An administrator needs to configure a source before collection can begin.</Empty>}
        <div className="panel-footnote">{data.scheduled && 'Automatic collection requires the server to stay running; this page can be closed. The interval starts from the latest collection, including manual runs. '}{!user.is_admin && 'Only administrators can start collections manually. '}Status checked: {date(checkedAt, true)}. A completed run adds only the observations actually collected.</div>
      </section>
      <section className="panel"><div className="panel-heading"><div><h2>Recent collection jobs</h2><p>Reported job outcomes and record counts</p></div></div>{data.jobs.length ? <div className="table-scroll" tabIndex={0} role="region" aria-label="Recent collection job results"><table><thead><tr><th scope="col">Source / job</th><th scope="col">Status</th><th scope="col">Started</th><th scope="col">Finished</th><th scope="col" className="numeric">Discovered</th><th scope="col" className="numeric">Completed</th><th scope="col" className="numeric">Failed</th></tr></thead><tbody>{data.jobs.map(job => <tr key={job.id}><th scope="row">{sourceLabel(job.source)}<span className="cell-secondary job-id" title={job.id}>{job.id}</span></th><td><span className={`status-badge ${['failed', 'error'].includes(job.status) ? 'failed' : ['succeeded', 'completed', 'success'].includes(job.status) ? 'complete' : ''}`}>{job.status.replace(/_/g, ' ')}</span></td><td className="timestamp-cell">{date(job.started_at, true)}</td><td className="timestamp-cell">{date(job.finished_at, true)}</td><td className="numeric">{number(job.discovered)}</td><td className="numeric">{number(job.completed)}</td><td className="numeric">{number(job.failed)}</td></tr>)}</tbody></table></div> : <Empty title="No collection jobs yet">{user.is_admin ? 'Use Collect now to start a source collection. Its actual result will appear here.' : 'An administrator can start the first source collection.'}</Empty>}</section>
    </>}
    <SourceQualityPanel revision={revision} />
  </div>;
}

const qualityFieldLabels: Record<string, string> = {
  price: 'Asking price',
  area: 'Area',
  bedrooms: 'Bedrooms',
  bathrooms: 'Bathrooms',
  location: 'Location',
  coordinates: 'Coordinates',
  identity: 'Source identity',
};

const qualityStatusLabels: Record<SourceQuality['status'], string> = {
  healthy: 'Healthy',
  warning: 'Needs attention',
  stale: 'Stale',
  no_data: 'No data',
  collecting_baseline: 'Building baseline',
  disabled: 'Disabled',
};

function fieldStatus(field: QualityField) {
  if (field.status === 'drop') return 'Drop';
  if (field.status === 'insufficient_sample') return 'Low sample';
  if (field.status === 'no_data') return 'No data';
  return 'Stable';
}

const percent = (value: number | null) => value == null ? '—' : `${Math.round(value)}%`;

function QualitySourceRow({ source }: { source: SourceQuality }) {
  const cohorts = source.cohorts.filter(cohort => cohort.samples > 0 || cohort.baseline_samples > 0);
  const parse = source.parse;
  return <details className={`quality-source ${source.status}`} open={source.status === 'warning' || source.status === 'stale'}>
    <summary>
      <span className="source-monogram" aria-hidden="true">{sourceLabel(source.source_id).slice(0, 1).toUpperCase()}</span>
      <span className="quality-source-name"><strong>{sourceLabel(source.source_id)}</strong><span>{source.enabled ? `Last successful crawl ${source.last_success_at ? date(source.last_success_at, true) : 'not recorded yet'}` : 'Source disabled'}</span></span>
      <span className={`status-badge quality-status ${source.status}`}>{qualityStatusLabels[source.status]}</span>
      <span className="quality-alarm-count">{source.alarms.length ? `${number(source.alarms.length)} alarm${source.alarms.length === 1 ? '' : 's'}` : 'No alarms'}</span>
    </summary>
    <div className="quality-body">
      {source.alarms.length > 0 && <ul className="quality-alarms">{source.alarms.map(alarm => <li key={`${alarm.code}-${alarm.field ?? ''}-${alarm.property_type ?? ''}`}><AlertTriangle size={14} /><span>{alarm.message}</span></li>)}</ul>}
      <p className="quality-parse">{number(parse.samples)} recorded parses in the last 24 hours: <strong>{number(parse.accepted)}</strong> accepted · <strong>{number(parse.rejected)}</strong> rejected · <strong>{number(parse.excluded)}</strong> excluded by rule · <strong>{number(parse.error)}</strong> parser errors{parse.failure_rate == null ? '' : ` · ${percent(parse.failure_rate)} failure rate`}</p>
      {cohorts.length === 0 ? <p className="muted small">No accepted parses in either window yet. Field rates appear after the first collection.</p> : <div className="table-scroll" tabIndex={0} role="region" aria-label={`Field fill rates for ${sourceLabel(source.source_id)}`}><table className="quality-table"><thead><tr><th scope="col">Property type</th><th scope="col">Field</th><th scope="col" className="numeric">Last 24h</th><th scope="col" className="numeric">Baseline</th><th scope="col" className="numeric">Change</th><th scope="col">Assessment</th></tr></thead><tbody>{cohorts.map(cohort => cohort.fields.map((field, index) => <tr key={`${cohort.property_type}-${field.name}`} className={field.status === 'drop' ? 'quality-drop' : ''}>{index === 0 && <th scope="row" rowSpan={cohort.fields.length}>{cohort.property_type}<span className="cell-secondary">{number(cohort.samples)} recent · {number(cohort.baseline_samples)} baseline</span></th>}<td>{qualityFieldLabels[field.name] ?? field.name}</td><td className="numeric">{percent(field.rate)}<span className="cell-secondary">{field.eligible ? `${number(field.filled)} / ${number(field.eligible)}` : 'No usable parses'}</span></td><td className="numeric">{percent(field.baseline_rate)}<span className="cell-secondary">{field.baseline_eligible ? `${number(field.baseline_filled)} / ${number(field.baseline_eligible)}` : 'No baseline'}</span></td><td className="numeric">{field.drop_pp == null ? '—' : `${field.drop_pp > 0 ? '−' : '+'}${Math.abs(field.drop_pp).toFixed(0)} pp`}</td><td><span className={`quality-field-status ${field.status}`}>{fieldStatus(field)}</span></td></tr>))}</tbody></table></div>}
    </div>
  </details>;
}

export function SourceQualityPanel({ revision }: { revision: number }) {
  const [data, setData] = useState<SourceQualityResponse | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(true);
  const [local, setLocal] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setBusy(true);
    setError('');
    api<SourceQualityResponse>('/api/source-quality', { signal: controller.signal })
      .then(result => { if (!controller.signal.aborted) setData(result); })
      .catch(failure => { if (!controller.signal.aborted) setError(messageOf(failure)); })
      .finally(() => { if (!controller.signal.aborted) setBusy(false); });
    return () => controller.abort();
  }, [revision, local]);
  return <section className="panel quality-panel">
    <div className="panel-heading"><div><h2>Source field quality</h2><p>{data ? `Latest actual parse per source URL · last ${data.recent_hours} hours against the preceding ${data.baseline_days} days · ${data.minimum_samples} usable parses required in both windows` : 'Checking recorded parse outcomes…'}</p></div><button className="text-button" onClick={() => setLocal(value => value + 1)} disabled={busy}>{busy ? <LoaderCircle size={14} className="spin" /> : <RefreshCw size={14} />}Refresh</button></div>
    {error && <div className="quality-body"><ErrorNotice message={error} retry={() => setLocal(value => value + 1)} /></div>}
    {!data && !error && busy && <Loading>Reading parse outcomes…</Loading>}
    {data && data.sources.length === 0 && <Empty title="No collection sources configured">Field quality appears once a source parses listings.</Empty>}
    {data && data.sources.length > 0 && <div className="quality-list">{data.sources.map(source => <QualitySourceRow key={source.source_id} source={source} />)}</div>}
    {data && <div className="panel-footnote"><AlertTriangle size={14} /><span>Alarms are based on recorded parses only. Deliberate exclusions never count as failures, and fewer than {data.minimum_samples} usable parses in either window is not enough to alarm. Drops of {data.drop_threshold_pp} percentage points or more are flagged; no external messages are sent.</span></div>}
  </section>;
}

export function Team({ user }: { user: User }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [created, setCreated] = useState<User | null>(null);
  const [role, setRole] = useState('viewer');
  const controllerRef = useRef<AbortController | null>(null);
  useEffect(() => () => controllerRef.current?.abort(), []);
  async function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const form = event.currentTarget;
    const fields = new FormData(form);
    const name = String(fields.get('name') ?? '').trim();
    if (!name) { setError('Enter a name for the team member.'); return; }
    setBusy(true);
    setError('');
    setCreated(null);
    const controller = new AbortController();
    controllerRef.current = controller;
    try {
      const result = await api<User>('/api/auth/users', {
        method: 'POST', signal: controller.signal,
        body: JSON.stringify({ name, email: String(fields.get('email') ?? '').trim(), password: fields.get('password'), is_admin: fields.get('role') === 'admin' }),
      });
      if (controller.signal.aborted) return;
      setCreated(result);
      form.reset();
      setRole('viewer');
    } catch (failure) {
      if (!controller.signal.aborted) setError(messageOf(failure));
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }
  if (!user.is_admin) return null;
  return <div className="team-layout"><section className="panel team-form-panel"><div className="panel-heading"><div><h2>Add a team member</h2><p>Create named access to the shared research workspace.</p></div><UserPlus size={21} /></div><form className="team-form" onSubmit={event => void create(event)}>
    {error && <ErrorNotice message={error} />}
    {created && <div className="notice success-notice" role="status"><Check size={18} /><p><strong>{created.name} has been added.</strong><br />{created.email} can now sign in as {created.is_admin ? 'an administrator' : 'a viewer'}. Share the password securely; no invitation email is sent.</p></div>}
    <fieldset disabled={busy}><label className="field"><span>Full name</span><input name="name" autoComplete="name" required maxLength={120} placeholder="Team member’s full name" /></label><label className="field"><span>Email address</span><input name="email" type="email" autoComplete="email" required maxLength={320} placeholder="name@company.com" /></label><label className="field"><span>Password</span><input name="password" type="password" autoComplete="new-password" minLength={12} maxLength={128} required aria-describedby="team-password-help" /><small id="team-password-help">12–128 characters. Share securely with the team member.</small></label><label className="field"><span>Workspace role</span><select name="role" value={role} onChange={event => setRole(event.target.value)} aria-describedby="role-help"><option value="viewer">Viewer</option><option value="admin">Administrator</option></select><small id="role-help">{role === 'admin' ? 'Can research, export, start collections and create team accounts.' : 'Can research listings, view history and export data. Cannot manage collections or users.'}</small></label><button type="submit" className="button primary">{busy ? <LoaderCircle size={16} className="spin" /> : <UserPlus size={16} />}{busy ? 'Creating account…' : 'Create team account'}</button></fieldset>
  </form></section><aside className="team-aside"><ShieldCheck size={26} strokeWidth={1.5} /><h2>Named access. Shared evidence.</h2><p>Accounts are created by an administrator. There is no public registration.</p><dl className="account-details"><dt>Signed in as</dt><dd>{user.name}</dd><dt>Email</dt><dd>{user.email}</dd><dt>Your role</dt><dd>Administrator</dd></dl><p className="muted">This page creates accounts. An existing-member directory and account editing are not available here.</p></aside></div>;
}
