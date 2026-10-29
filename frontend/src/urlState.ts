import { useCallback, useEffect, useState } from 'react';
import type { Filters, Sort, View } from './types';

export const defaults: Filters = {
  district: '', area: '', asset_type: 'apartment', condition: '', bedrooms: '',
  min_price: '', max_price: '', min_area: '', max_area: '', q: '', currency: 'EUR',
  days: '90', group_by: 'district', sort: 'recent', page: '1', page_size: '12',
};

const views: View[] = ['overview', 'listings', 'trends', 'duplicates', 'collection', 'team'];
const numeric = ['min_price', 'max_price', 'min_area', 'max_area'] as const;

function readState(): { filters: Filters; view: View } {
  const params = new URLSearchParams(window.location.search);
  const filters = { ...defaults };
  for (const key of Object.keys(defaults) as (keyof Filters)[]) {
    const value = params.get(key);
    if (value !== null) Object.assign(filters, { [key]: value });
  }
  for (const key of numeric) {
    if (filters[key] && (!Number.isFinite(Number(filters[key])) || Number(filters[key]) < 0)) filters[key] = '';
  }
  for (const [key, min, max] of [['days', 1, 3650], ['page', 1, 100000], ['page_size', 1, 100], ['bedrooms', 0, 100]] as const) {
    const value = Number(filters[key]);
    if ((filters[key] === '' && key !== 'bedrooms') || !Number.isInteger(value) || value < min || value > max) filters[key] = defaults[key];
  }
  if (!['apartment', 'house', 'land', 'commercial', 'residential_building', 'other', ''].includes(filters.asset_type)) filters.asset_type = 'apartment';
  if (!['recent', 'price_asc', 'price_desc', 'sqm_asc'].includes(filters.sort)) filters.sort = 'recent';
  if (!/^[A-Z]{3}$/.test(filters.currency)) filters.currency = 'EUR';
  filters.district = filters.district.slice(0, 120);
  filters.area = filters.area.slice(0, 200);
  filters.q = filters.q.slice(0, 200);
  filters.condition = filters.condition.slice(0, 100);
  filters.group_by = filters.district ? 'area' : 'district';
  const hash = window.location.hash.slice(1) as View;
  return { filters, view: views.includes(hash) ? hash : 'overview' };
}

export function queryString(filters: Filters) {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(filters)) {
    // An explicit empty asset_type means all assets, rather than the UI default.
    if (value !== '' || key === 'asset_type') params.set(key, value);
  }
  return params.toString();
}

export function filterError(filters: Filters): string | null {
  for (const key of ['bedrooms', ...numeric]) {
    const value = filters[key as keyof Filters];
    if (value && (!Number.isFinite(Number(value)) || Number(value) < 0)) return 'Enter non-negative numbers for price, area and bedrooms.';
  }
  if (filters.min_price && filters.max_price && Number(filters.min_price) > Number(filters.max_price)) return 'Minimum asking price must not exceed maximum asking price.';
  if (filters.min_area && filters.max_area && Number(filters.min_area) > Number(filters.max_area)) return 'Minimum advertised area must not exceed maximum advertised area.';
  return null;
}

export function useUrlState() {
  const [state, setState] = useState(readState);
  useEffect(() => {
    const sync = () => setState(readState());
    window.addEventListener('popstate', sync);
    window.addEventListener('hashchange', sync);
    return () => {
      window.removeEventListener('popstate', sync);
      window.removeEventListener('hashchange', sync);
    };
  }, []);
  const updateFilters = useCallback((patch: Partial<Filters>, resetPage = true) => {
    setState(current => {
      const filters = { ...current.filters, ...patch };
      if (patch.district !== undefined && patch.district !== current.filters.district) filters.area = '';
      if (resetPage) filters.page = '1';
      filters.group_by = filters.district ? 'area' : 'district';
      return { ...current, filters };
    });
  }, []);
  const navigate = useCallback((view: View) => setState(current => ({ ...current, view })), []);
  useEffect(() => {
    const url = `${window.location.pathname}?${queryString(state.filters)}#${state.view}`;
    if (`${window.location.pathname}${window.location.search}${window.location.hash}` !== url) window.history.pushState(null, '', url);
  }, [state]);
  return { ...state, updateFilters, navigate };
}

export const sorts: { value: Sort; label: string }[] = [
  { value: 'recent', label: 'Recently observed' },
  { value: 'price_asc', label: 'Asking price: low to high' },
  { value: 'price_desc', label: 'Asking price: high to low' },
  { value: 'sqm_asc', label: 'Price / m²: low to high' },
];
