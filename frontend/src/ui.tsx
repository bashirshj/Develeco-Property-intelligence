import { AlertCircle, ArrowRight, LoaderCircle, SearchX } from 'lucide-react';
import type { ReactNode } from 'react';

export function Brand() {
  return <div className="brand" role="img" aria-label="Develeco Property Intelligence"><img className="brand-wordmark brand-wordmark-dark" src="/brand/courtyard-logo-dark.svg" width={586} height={112} alt="" /><img className="brand-wordmark brand-wordmark-light" src="/brand/courtyard-logo-light.svg" width={586} height={112} alt="" /><span className="brand-descriptor" aria-hidden="true">Property intelligence</span></div>;
}

export function Loading({ children = 'Loading the latest observations…' }: { children?: ReactNode }) {
  return <div className="loading-state" role="status"><LoaderCircle size={20} className="spin" /><span>{children}</span></div>;
}

export function ErrorNotice({ message, retry }: { message: string; retry?: () => void }) {
  return <div className="notice error-notice" role="alert"><AlertCircle size={18} /><div><strong>Unable to complete the request</strong><p>{message}</p></div>{retry && <button className="button secondary small" onClick={retry}>Try again</button>}</div>;
}

export function Empty({ title = 'No listings match these filters', children, action }: { title?: string; children: ReactNode; action?: () => void }) {
  return <div className="empty-state"><SearchX size={28} strokeWidth={1.5} /><h3>{title}</h3><p>{children}</p>{action && <button className="button secondary" onClick={action}>Reset filters <ArrowRight size={16} /></button>}</div>;
}

export function LowSample({ count }: { count?: number }) {
  return <span className="sample-tag" title="Fewer than five usable records for this measure. Treat medians with caution.">{count !== undefined ? `${count} · ` : ''}Low sample</span>;
}
