import { useEffect, useRef, useState } from 'react';
import { ArrowRight, Check, Copy, ExternalLink, Info, LoaderCircle, ShieldCheck, Undo2 } from 'lucide-react';
import { api, assetLabel, date, messageOf, money, number, safeSourceUrl, sourceLabel } from './api';
import type { DuplicateCandidate, DuplicatesResponse, Listing } from './types';
import { Empty, ErrorNotice, Loading } from './ui';

function AdCard({ ad, side }: { ad: Listing; side: 'A' | 'B' }) {
  const url = safeSourceUrl(ad.url);
  return <article className="duplicate-ad" aria-label={`Ad ${side}: ${ad.title}`}>
    <header><span className="ad-side" aria-hidden="true">{side}</span><div><span className="cell-secondary">{sourceLabel(ad.source)} · {ad.source_listing_id}</span></div></header>
    <h4>{ad.title}</h4>
    <p className="duplicate-price">{money(ad.price, ad.currency)}</p>
    <dl className="duplicate-facts">
      <div><dt>Location</dt><dd>{ad.area || ad.district || 'Not reported'}</dd></div>
      <div><dt>{ad.area_basis === 'plot' ? 'Plot area' : 'Area'}</dt><dd>{ad.size_sqm == null ? '—' : `${number(ad.size_sqm, 1)} m²`}</dd></div>
      <div><dt>Bedrooms</dt><dd>{number(ad.bedrooms)}</dd></div>
      <div><dt>Observed</dt><dd>{date(ad.observed_at, true)}</dd></div>
    </dl>
    {url ? <a className="text-button duplicate-link" href={url} target="_blank" rel="noopener noreferrer">Open original ad<ExternalLink size={13} /><span className="sr-only"> (opens in a new tab)</span></a> : <span className="muted small">No valid source link</span>}
  </article>;
}

function Candidate({ candidate, admin, pending, confirming, onConfirm, onCancel, onDecide }: {
  candidate: DuplicateCandidate;
  admin: boolean;
  pending: boolean;
  confirming: boolean;
  onConfirm: () => void;
  onCancel: () => void;
  onDecide: (decision: 'same_property' | 'different_property') => void;
}) {
  return <section className="panel duplicate-panel" aria-label={`Possible duplicate: ${candidate.left.title} and ${candidate.right.title}`}>
    <div className="panel-heading duplicate-heading"><div><span className={`confidence-tag ${candidate.confidence}`}>{candidate.confidence === 'strong' ? 'Strong evidence' : 'Possible match'}</span><h2>{candidate.left.area || candidate.left.district || 'Location not reported'}<span className="heading-sep" aria-hidden="true">·</span>{assetLabel(candidate.left.asset_type)}</h2><p>{candidate.left.size_sqm == null ? 'Advertised area not reported' : `${number(candidate.left.size_sqm, 1)} m² advertised`} · {number(candidate.left.bedrooms)} bedrooms · two separate agency ads</p></div></div>
    <div className="duplicate-pair">
      <AdCard ad={candidate.left} side="A" />
      <AdCard ad={candidate.right} side="B" />
    </div>
    <div className="duplicate-evidence"><h3>Why these ads were suggested</h3><ul>{candidate.evidence.map(item => <li key={item}>{item}</li>)}</ul><p className="muted small">Evidence is not proof. Confirm only when you are satisfied these are the same property.</p></div>
    {admin ? <div className="duplicate-actions">
      {confirming ? <><span className="duplicate-confirm-note"><ShieldCheck size={15} />Confirm both ads describe one property. Counts and medians will use only the most recently observed ad.</span><button className="button primary" disabled={pending} onClick={() => onDecide('same_property')}>{pending ? <LoaderCircle size={15} className="spin" /> : <Check size={15} />}{pending ? 'Saving…' : 'Confirm same property'}</button><button className="button secondary" disabled={pending} onClick={onCancel}>Cancel</button></> : <><button className="button primary" onClick={onConfirm}>Same property</button><button className="button secondary" disabled={pending} onClick={() => onDecide('different_property')}>{pending ? <LoaderCircle size={15} className="spin" /> : <Copy size={15} />}{pending ? 'Saving…' : 'Different properties'}</button></>}
    </div> : <div className="panel-footnote"><Info size={14} /><span>Only administrators can confirm or reject matches. Unreviewed ads remain separate.</span></div>}
  </section>;
}

export default function Duplicates({ admin, onChanged, revision }: { admin: boolean; onChanged: () => void; revision: number }) {
  const [data, setData] = useState<DuplicatesResponse | null>(null);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [pending, setPending] = useState('');
  const [confirming, setConfirming] = useState('');
  const [localRevision, setLocalRevision] = useState(0);
  const controllerRef = useRef<AbortController | null>(null);
  const postController = useRef<AbortController | null>(null);
  useEffect(() => () => { controllerRef.current?.abort(); postController.current?.abort(); }, []);
  useEffect(() => {
    const controller = new AbortController();
    controllerRef.current = controller;
    setBusy(true);
    setError('');
    api<DuplicatesResponse>('/api/duplicates', { signal: controller.signal })
      .then(result => { if (!controller.signal.aborted) setData(result); })
      .catch(failure => { if (!controller.signal.aborted) setError(messageOf(failure)); })
      .finally(() => { if (!controller.signal.aborted) setBusy(false); });
    return () => controller.abort();
  }, [revision, localRevision]);
  async function decide(left: Listing, right: Listing, decision: 'same_property' | 'different_property' | 'unreviewed', message: string) {
    if (pending) return;
    setPending(left.id);
    const controller = new AbortController();
    postController.current = controller;
    setError('');
    setNotice('');
    try {
      await api('/api/duplicates', {
        method: 'POST',
        signal: controller.signal,
        body: JSON.stringify({ left_id: left.id, right_id: right.id, decision }),
      });
      if (controller.signal.aborted) return;
      setConfirming('');
      setNotice(message);
      setLocalRevision(value => value + 1);
      onChanged();
    } catch (failure) {
      if (!controller.signal.aborted) setError(messageOf(failure));
    } finally {
      if (!controller.signal.aborted) setPending('');
    }
  }
  return <div className="workspace-stack duplicates-view">
    <div className="section-intro"><Copy size={20} /><p>The same property is often advertised by several agencies with different IDs. Review suggested pairs and confirm only the ones you recognise as one property. Confirmed groups are counted once in inventory, medians and trends; ambiguous pairs stay separate.</p></div>
    {error && <ErrorNotice message={error} retry={() => setLocalRevision(value => value + 1)} />}
    {notice && <div className="notice success-notice" role="status"><Check size={18} /><p>{notice}</p></div>}
    {!admin && <div className="notice neutral-notice"><ShieldCheck size={17} /><p><strong>Review only.</strong> An administrator confirms matches. Nothing is merged without a decision.</p></div>}
    {busy && !data && <Loading>Reviewing candidate pairs…</Loading>}
    {data && <>
      <section className="panel review-summary"><div className="panel-heading"><div><h2>Suggested pairs <span className="heading-count">{number(data.candidate_count)}</span></h2><p>{data.candidate_count > data.candidates.length ? `Showing the first ${number(data.candidates.length)} of ${number(data.candidate_count)} pairs, strongest evidence first.` : 'Ranked by evidence strength. Confirmed pairs leave this list.'}</p></div></div></section>
      {data.candidates.length === 0 ? <section className="panel"><Empty title="No duplicate candidates right now">Pairs appear when two ads share locality, property type and near-equal advertised area, backed by shared images, an identical description or an explicit address. Confirmed groups are counted once.</Empty></section> : <div className="candidate-list">{data.candidates.map(candidate => {
        const key = `${candidate.left.id}:${candidate.right.id}`;
        return <Candidate key={key} candidate={candidate} admin={admin} pending={pending === candidate.left.id} confirming={confirming === key} onConfirm={() => setConfirming(key)} onCancel={() => setConfirming('')} onDecide={decision => void decide(candidate.left, candidate.right, decision, decision === 'same_property' ? 'Marked as one property. Counts now use the most recently observed ad.' : 'Marked as different properties. They stay separate.')} />;
      })}</div>}
      <section className="panel reviews-panel"><div className="panel-heading"><div><h2>Review history <span className="heading-count">{number(data.reviews.length)}</span></h2><p>Decisions are reversible. Undo returns a pair to the separate, unreviewed state.</p></div></div>
        {data.reviews.length ? <div className="table-scroll" tabIndex={0} role="region" aria-label="Duplicate review history"><table><thead><tr><th scope="col">Pair</th><th scope="col">Decision</th><th scope="col">Reviewed</th><th scope="col"><span className="sr-only">Actions</span></th></tr></thead><tbody>{data.reviews.map(review => {
          const key = `${review.left.id}:${review.right.id}`;
          return <tr key={key}><th scope="row"><span className="review-pair">{review.left.title}<ArrowRight size={12} />{review.right.title}</span><span className="cell-secondary">{sourceLabel(review.left.source)} · {review.left.source_listing_id} ↔ {sourceLabel(review.right.source)} · {review.right.source_listing_id}</span></th><td><span className={`status-badge ${review.decision === 'same_property' ? 'complete' : ''}`}>{review.decision === 'same_property' ? 'One property' : 'Different properties'}</span></td><td className="timestamp-cell">{date(review.reviewed_at, true)}</td><td className="numeric">{admin ? <button className="text-button" disabled={pending === review.left.id} onClick={() => void decide(review.left, review.right, 'unreviewed', 'Review removed. These ads now count separately.')}><Undo2 size={13} />Undo</button> : <span className="muted">—</span>}</td></tr>;
        })}</tbody></table></div> : <Empty title="No reviews yet">Confirmed and rejected pairs are recorded here with who reviewed them and when.</Empty>}
      </section>
      <div className="panel-footnote duplicate-basis"><Info size={14} /><span>{data.basis} Asking prices are not completed transaction prices.</span></div>
    </>}
  </div>;
}
