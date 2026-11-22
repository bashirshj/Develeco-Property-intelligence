export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
    this.name = 'ApiError';
  }
}

export async function request(path: string, options: RequestInit = {}): Promise<Response> {
  let response: Response;
  try {
    response = await fetch(path, {
      ...options,
      credentials: 'same-origin',
      headers: { ...(options.body ? { 'Content-Type': 'application/json' } : {}), ...options.headers },
    });
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') throw error;
    throw new ApiError(0, 'Could not reach the server. Check your connection and try again.');
  }
  if (!response.ok) {
    const body = await response.json().catch(() => null) as { detail?: unknown } | null;
    const message = typeof body?.detail === 'string'
      ? body.detail
      : response.status === 422
        ? 'Check your values and try again. Minimum values must not exceed maximum values.'
        : 'The request could not be completed. Please try again.';
    if (response.status === 401 && !['/api/auth/login', '/api/auth/me'].includes(path)) {
      window.dispatchEvent(new Event('session-expired'));
    }
    throw new ApiError(response.status, message);
  }
  return response;
}

export async function api<T>(path: string, options: RequestInit = {}): Promise<T> {
  const response = await request(path, options);
  return response.status === 204 ? undefined as T : response.json() as Promise<T>;
}

export const messageOf = (error: unknown) => error instanceof Error ? error.message : 'Something went wrong. Please try again.';

export function safeSourceUrl(value: string): string | null {
  try {
    const url = new URL(value);
    return ['http:', 'https:'].includes(url.protocol) ? url.href : null;
  } catch {
    return null;
  }
}

export function money(value: number | null | undefined, currency: string | null = 'EUR') {
  if (value == null || !Number.isFinite(value)) return '—';
  if (!currency || !/^[A-Z]{3}$/.test(currency)) return `${number(value)} (currency not reported)`;
  return new Intl.NumberFormat('en-GB', { style: 'currency', currency, maximumFractionDigits: 0 }).format(value);
}

export function number(value: number | null | undefined, digits = 0) {
  return value == null || !Number.isFinite(value) ? '—' : new Intl.NumberFormat('en-GB', { maximumFractionDigits: digits }).format(value);
}

export function date(value: string | null | undefined, withTime = false) {
  if (!value) return '—';
  const parsed = new Date(value.length === 10 ? `${value}T12:00:00Z` : value);
  if (Number.isNaN(parsed.getTime())) return '—';
  return new Intl.DateTimeFormat('en-GB', {
    day: '2-digit', month: 'short', year: 'numeric',
    ...(withTime ? { hour: '2-digit', minute: '2-digit', timeZoneName: 'short' as const } : {}),
  }).format(parsed);
}

export function assetLabel(value: string) {
  return ({ apartment: 'Apartments', house: 'Houses', land: 'Land & plots', commercial: 'Commercial', residential_building: 'Residential buildings', other: 'Other' } as Record<string, string>)[value] ?? value;
}

const SOURCE_LABELS: Record<string, string> = {
  bazaraki: 'Bazaraki',
  dom: 'DOM',
  'home-cy': 'HOME.cy',
  'cyprus-sothebys': "Cyprus Sotheby's",
  altia: 'Altia',
  'index-cy': 'INDEX.cy',
  foxrealty: 'Fox Realty',
  pafilia: 'Pafilia',
};

export const sourceLabel = (value: string) => SOURCE_LABELS[value] ?? value;
