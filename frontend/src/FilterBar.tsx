import { useEffect, useId, useRef, useState } from 'react';
import { ChevronDown, RotateCcw, Search, SlidersHorizontal } from 'lucide-react';
import type { Filters, Options } from './types';
import { assetLabel } from './api';

interface Props {
  filters: Filters;
  options: Options | null;
  update: (patch: Partial<Filters>) => void;
  reset: () => void;
}

function DebouncedInput({ value, commit, label, type = 'text', placeholder, maxLength }: {
  value: string; commit: (value: string) => void; label: string; type?: 'text' | 'number'; placeholder?: string; maxLength?: number;
}) {
  const [draft, setDraft] = useState(value);
  const callback = useRef(commit);
  callback.current = commit;
  useEffect(() => setDraft(value), [value]);
  useEffect(() => {
    if (draft === value) return;
    const timeout = window.setTimeout(() => callback.current(draft), 450);
    return () => window.clearTimeout(timeout);
  }, [draft, value]);
  return <label className="field"><span>{label}</span><input type={type} value={draft} onChange={event => setDraft(event.target.value)} placeholder={placeholder} maxLength={maxLength} min={type === 'number' ? '0' : undefined} step={type === 'number' ? 'any' : undefined} inputMode={type === 'number' ? 'decimal' : undefined} /></label>;
}

function choices(values: string[], selected: string) {
  return selected && !values.includes(selected) ? [selected, ...values] : values;
}

export default function FilterBar({ filters, options, update, reset }: Props) {
  const advancedCount = ['condition', 'bedrooms', 'min_price', 'max_price', 'min_area', 'max_area'].filter(key => filters[key as keyof Filters] !== '').length + (filters.currency !== 'EUR' ? 1 : 0);
  const [expanded, setExpanded] = useState(advancedCount > 0);
  const [resetKey, setResetKey] = useState(0);
  const advancedId = useId();
  const assets = options?.assets ?? ['apartment', 'house', 'land', 'commercial', 'residential_building', 'other'].map(value => ({ value, label: assetLabel(value) }));
  return <section className="filter-panel" aria-label="Global inventory filters">
    <div className="filter-primary" key={resetKey}>
      <label className="field"><span>District</span><select value={filters.district} onChange={event => update({ district: event.target.value })}><option value="">All Cyprus</option>{choices(options?.districts ?? [], filters.district).map(item => <option key={item}>{item}</option>)}</select></label>
      <label className="field"><span>Area</span><select value={filters.area} onChange={event => update({ area: event.target.value })}><option value="">All areas</option>{choices(options?.areas ?? [], filters.area).map(item => <option key={item}>{item}</option>)}</select></label>
      <label className="field"><span>Asset type</span><select value={filters.asset_type} onChange={event => update({ asset_type: event.target.value })}><option value="">All assets</option>{assets.map(item => <option value={item.value} key={item.value}>{item.label}</option>)}</select></label>
      <div className="search-field"><Search size={16} /><DebouncedInput label="Search listings" value={filters.q} commit={q => update({ q })} placeholder="Title, location or source ID" maxLength={200} /></div>
      <button className={`button secondary filter-toggle ${expanded ? 'is-open' : ''}`} aria-expanded={expanded} aria-controls={advancedId} onClick={() => setExpanded(!expanded)}><SlidersHorizontal size={16} />Filters{advancedCount > 0 && <span className="count-dot">{advancedCount}</span>}<ChevronDown size={14} /></button>
      <button className="reset-button" onClick={() => { reset(); setResetKey(key => key + 1); }}><RotateCcw size={15} /><span>Reset</span></button>
    </div>
    {expanded && <div id={advancedId} className="filter-advanced" key={`advanced-${resetKey}`}>
      <label className="field"><span>Condition</span><select value={filters.condition} onChange={event => update({ condition: event.target.value })}><option value="">Any condition</option>{choices(options?.conditions ?? [], filters.condition).map(item => <option key={item}>{item}</option>)}</select></label>
      <label className="field"><span>Bedrooms</span><select value={filters.bedrooms} onChange={event => update({ bedrooms: event.target.value })}><option value="">Any number</option>{choices(Array.from({ length: 11 }, (_, i) => String(i)), filters.bedrooms).map(item => <option value={item} key={item}>{item === '0' ? '0 / studio' : item}</option>)}</select></label>
      <label className="field"><span>Currency</span><select value={filters.currency} onChange={event => update({ currency: event.target.value })}>{choices(options?.currencies.length ? options.currencies : ['EUR'], filters.currency).map(item => <option key={item}>{item}</option>)}</select></label>
      <DebouncedInput label="Min asking price" type="number" value={filters.min_price} commit={min_price => update({ min_price })} placeholder="No minimum" />
      <DebouncedInput label="Max asking price" type="number" value={filters.max_price} commit={max_price => update({ max_price })} placeholder="No maximum" />
      <DebouncedInput label={filters.asset_type === 'land' ? 'Min plot area (m²)' : 'Min advertised area (m²)'} type="number" value={filters.min_area} commit={min_area => update({ min_area })} placeholder="No minimum" />
      <DebouncedInput label={filters.asset_type === 'land' ? 'Max plot area (m²)' : 'Max advertised area (m²)'} type="number" value={filters.max_area} commit={max_area => update({ max_area })} placeholder="No maximum" />
    </div>}
    <div className="filter-context"><span className="context-mark" />Global filters apply across the workspace.<span className="filter-context-right">Current inventory · latest observed listings</span></div>
  </section>;
}
