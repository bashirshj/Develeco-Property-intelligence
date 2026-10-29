import { useEffect, useRef, useState } from 'react';
import { ExternalLink, Info, X } from 'lucide-react';
import { api, assetLabel, date, messageOf, money, number, safeSourceUrl, sourceLabel } from './api';
import type { Listing, ListingDetail } from './types';
import { Empty, ErrorNotice, Loading } from './ui';

export default function ListingDialog({ listing, onClose }: { listing: Listing; onClose: () => void }) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const [data, setData] = useState<ListingDetail | null>(null);
  const [error, setError] = useState('');
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    const dialog = dialogRef.current;
    const focusBefore = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const previousOverflow = document.body.style.overflow;
    dialog?.showModal();
    document.body.style.overflow = 'hidden';
    return () => {
      dialog?.close();
      document.body.style.overflow = previousOverflow;
      focusBefore?.focus();
    };
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    setError('');
    setData(null);
    api<ListingDetail>(`/api/listings/${encodeURIComponent(listing.id)}`, { signal: controller.signal })
      .then(result => { if (!controller.signal.aborted) setData(result); })
      .catch(failure => { if (!controller.signal.aborted) setError(messageOf(failure)); });
    return () => controller.abort();
  }, [listing.id, revision]);
  const row = data?.listing ?? listing;
  const sourceUrl = safeSourceUrl(row.url);
  return <dialog className="listing-dialog" ref={dialogRef} aria-labelledby="listing-dialog-title" onCancel={event => { event.preventDefault(); onClose(); }} onClick={event => { if (event.target === event.currentTarget) onClose(); }}><div className="dialog-inner"><header className="dialog-header"><span className="quiet-badge">Source record · {sourceLabel(row.source)}</span><button className="icon-button" onClick={onClose} aria-label="Close property details" autoFocus><X size={21} /></button></header><div className="dialog-title"><h2 id="listing-dialog-title">{row.title}</h2><p>{row.location}</p><span className="cell-secondary">{sourceLabel(row.source)} · {row.source_listing_id}</span></div>
    {!data && !error && <Loading>Loading property observations…</Loading>}
    {error && <ErrorNotice message={error} retry={() => setRevision(value => value + 1)} />}
    {data && <><div className="property-price"><span>Asking price</span><strong>{money(row.price, row.currency)}</strong><span>{money(row.price_per_sqm, row.currency)} / {row.area_basis === 'plot' ? 'plot' : 'advertised'} m²</span></div><dl className="property-facts"><div><dt>Asset type</dt><dd>{assetLabel(row.asset_type)}</dd></div><div><dt>Condition</dt><dd>{row.condition || '—'}</dd></div><div><dt>{row.area_basis === 'plot' ? 'Plot area used for rate' : 'Advertised property area'}</dt><dd>{row.size_sqm == null ? '—' : `${number(row.size_sqm, 1)} m²`}</dd></div><div><dt>Reported plot area</dt><dd>{row.plot_sqm == null ? '—' : `${number(row.plot_sqm, 1)} m²`}</dd></div><div><dt>Bedrooms</dt><dd>{number(row.bedrooms)}</dd></div><div><dt>Bathrooms</dt><dd>{number(row.bathrooms)}{row.bathrooms_as_listed && <small>As listed: {row.bathrooms_as_listed}</small>}</dd></div><div><dt>District</dt><dd>{row.district || '—'}</dd></div><div><dt>Source-reported area</dt><dd>{row.area || '—'}</dd></div><div><dt>Latest observation</dt><dd>{date(row.observed_at, true)}</dd></div><div><dt>Source category</dt><dd>{row.source_category || '—'}</dd></div></dl>
      {row.agency_listings.length > 1 && <section className="property-agencies"><h3>Agency listings for this property <span className="heading-count">{number(row.agency_listings.length)}</span></h3><p>An administrator confirmed these ads describe one property. The price above follows the most recently observed ad; each agency keeps its own asking price below.</p><ul>{row.agency_listings.map(ad => {
        const link = safeSourceUrl(ad.url);
        return <li key={ad.id}><span className="agency-name">{sourceLabel(ad.source)}<span className="cell-secondary">{ad.source_listing_id} · observed {date(ad.observed_at)}</span></span><span className="agency-price">{money(ad.price, ad.currency)}</span>{link ? <a className="icon-button" href={link} target="_blank" rel="noopener noreferrer" aria-label={`Open ${sourceLabel(ad.source)} ad in a new tab`}><ExternalLink size={15} /></a> : <span className="muted small">No link</span>}</li>;
      })}</ul></section>}
      <div className="notice neutral-notice"><Info size={16} /><p>Asking prices are not transaction prices. Locations and areas are source-reported, not verified boundaries or internal measurements.</p></div>
      <section className="property-history"><h3>Observation history <span className="heading-count">{number(data.observations.length)}</span></h3><p>Actual recorded observations, ordered from earliest to latest.</p>{data.observations.length ? <div className="table-scroll" tabIndex={0} role="region" aria-label="Property observation history"><table><thead><tr><th scope="col">Observed at</th><th scope="col" className="numeric">Asking price</th><th scope="col" className="numeric">Price / m²</th></tr></thead><tbody>{data.observations.map((item, index) => <tr key={`${item.observed_at}-${index}`}><th scope="row">{date(item.observed_at, true)}</th><td className="numeric">{money(item.price, item.currency)}</td><td className="numeric">{money(item.price_per_sqm, item.currency)}<span className="cell-secondary">{item.area_basis === 'plot' ? 'plot area' : 'advertised area'}</span></td></tr>)}</tbody></table></div> : <Empty title="No stored history yet">This source record has no saved observations. Future collections can begin its history.</Empty>}</section></>}
    <footer className="dialog-footer">{sourceUrl ? <a className="button primary" href={sourceUrl} target="_blank" rel="noopener noreferrer">Open original source<ExternalLink size={15} /><span className="sr-only"> (opens in a new tab)</span></a> : <span className="muted">A valid source link is not available.</span>}<button className="button secondary" onClick={onClose}>Close details</button></footer></div></dialog>;
}
