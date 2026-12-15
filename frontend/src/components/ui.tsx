import { Component, type ReactNode } from 'react';

/**
 * Catches render errors in a view so one broken panel cannot blank the whole
 * app (an uncaught throw in React unmounts the entire tree, and the page is
 * unrecoverable without a code fix). Shows the error with a retry button.
 */
export class ErrorBoundary extends Component<
  { children: ReactNode; label?: string },
  { error: unknown }
> {
  state: { error: unknown } = { error: null };

  static getDerivedStateFromError(error: unknown) {
    return { error };
  }

  componentDidCatch(error: unknown) {
    console.error('clams-ui: view failed to render', error);
  }

  render() {
    if (this.state.error) {
      const message =
        String((this.state.error as Error | null)?.message ?? this.state.error);
      return (
        <Card className="p-6">
          <div className="text-sm font-semibold text-rose-700 dark:text-rose-300">
            {this.props.label ?? 'This view'} failed to render
          </div>
          <p className="mt-1 break-words text-xs text-slate-500 dark:text-slate-400">
            {message}
          </p>
          <button
            className="mt-3 rounded-md bg-slate-700 px-3 py-1.5 text-sm font-medium text-white hover:bg-slate-800"
            onClick={() => this.setState({ error: null })}
          >
            Retry view
          </button>
        </Card>
      );
    }
    return this.props.children;
  }
}

export function Card({
  children,
  className = '',
}: {
  children: ReactNode;
  className?: string;
}) {
  return (
    <div
      className={`relative rounded-lg border border-slate-200 bg-white shadow-sm dark:border-slate-800 dark:bg-slate-900 ${className}`}
    >
      {children}
    </div>
  );
}

export function SectionTitle({
  children,
  right,
}: {
  children: ReactNode;
  right?: ReactNode;
}) {
  return (
    <div className="flex items-center justify-between gap-3 border-b border-slate-200 py-3 pl-4 pr-9 dark:border-slate-800">
      <h2 className="text-sm font-semibold text-slate-700 dark:text-slate-200">{children}</h2>
      {right}
    </div>
  );
}

const STATUS_CLASSES: Record<string, string> = {
  // green
  success: 'bg-emerald-100 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-300',
  done: 'bg-emerald-100 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-300',
  landed: 'bg-emerald-100 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-300',
  applied: 'bg-emerald-100 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-300',
  sent: 'bg-emerald-100 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-300',
  answered: 'bg-emerald-100 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-300',
  cleared: 'bg-emerald-100 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-300',
  online: 'bg-emerald-100 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-300',
  // red
  failed: 'bg-rose-100 text-rose-800 dark:bg-rose-950 dark:text-rose-300',
  rejected: 'bg-rose-100 text-rose-800 dark:bg-rose-950 dark:text-rose-300',
  dead: 'bg-rose-100 text-rose-800 dark:bg-rose-950 dark:text-rose-300',
  critical: 'bg-rose-100 text-rose-800 dark:bg-rose-950 dark:text-rose-300',
  error: 'bg-rose-100 text-rose-800 dark:bg-rose-950 dark:text-rose-300',
  // blue / indigo
  running: 'bg-sky-100 text-sky-800 dark:bg-sky-950 dark:text-sky-300',
  dispatched: 'bg-indigo-100 text-indigo-800 dark:bg-indigo-950 dark:text-indigo-300',
  review: 'bg-violet-100 text-violet-800 dark:bg-violet-950 dark:text-violet-300',
  info: 'bg-sky-100 text-sky-800 dark:bg-sky-950 dark:text-sky-300',
  // amber
  waiting_input: 'bg-amber-100 text-amber-800 dark:bg-amber-950 dark:text-amber-300',
  needs_landing: 'bg-amber-100 text-amber-800 dark:bg-amber-950 dark:text-amber-300',
  blocked: 'bg-amber-100 text-amber-800 dark:bg-amber-950 dark:text-amber-300',
  paused: 'bg-amber-100 text-amber-800 dark:bg-amber-950 dark:text-amber-300',
  warning: 'bg-amber-100 text-amber-800 dark:bg-amber-950 dark:text-amber-300',
  inflight: 'bg-amber-100 text-amber-800 dark:bg-amber-950 dark:text-amber-300',
  planning: 'bg-amber-100 text-amber-800 dark:bg-amber-950 dark:text-amber-300',
  // slate
  pending: 'bg-slate-100 text-slate-700 dark:bg-slate-800 dark:text-slate-300',
  ready: 'bg-slate-100 text-slate-700 dark:bg-slate-800 dark:text-slate-300',
  intake: 'bg-slate-100 text-slate-700 dark:bg-slate-800 dark:text-slate-300',
  new: 'bg-slate-100 text-slate-700 dark:bg-slate-800 dark:text-slate-300',
  open: 'bg-slate-100 text-slate-700 dark:bg-slate-800 dark:text-slate-300',
  cancelled: 'bg-zinc-200 text-zinc-700 dark:bg-zinc-800 dark:text-zinc-400',
  expired: 'bg-zinc-200 text-zinc-700 dark:bg-zinc-800 dark:text-zinc-400',
};

export function statusClass(status: string): string {
  return (
    STATUS_CLASSES[status.toLowerCase()] ??
    'bg-slate-100 text-slate-700 dark:bg-slate-800 dark:text-slate-300'
  );
}

export function Badge({ status }: { status: string }) {
  return (
    <span
      className={`inline-flex items-center whitespace-nowrap rounded-full px-2 py-0.5 text-xs font-medium ${statusClass(status)}`}
    >
      {status}
    </span>
  );
}

export function Spinner({ className = '' }: { className?: string }) {
  return (
    <svg
      className={`inline h-4 w-4 animate-spin ${className}`}
      viewBox="0 0 24 24"
      fill="none"
      aria-hidden="true"
    >
      <circle cx="12" cy="12" r="10" stroke="currentColor" strokeOpacity="0.25" strokeWidth="4" />
      <path
        d="M12 2a10 10 0 0 1 10 10"
        stroke="currentColor"
        strokeWidth="4"
        strokeLinecap="round"
      />
    </svg>
  );
}

export function Loading({ label = 'Loading…' }: { label?: string }) {
  return (
    <div className="flex items-center gap-2 p-6 text-sm text-slate-500 dark:text-slate-400">
      <Spinner /> {label}
    </div>
  );
}

export function ErrorNote({ error }: { error: unknown }) {
  const msg = error instanceof Error ? error.message : String(error);
  return (
    <div className="rounded-lg border border-rose-300 bg-rose-50 px-4 py-3 text-sm text-rose-800 dark:border-rose-800 dark:bg-rose-950 dark:text-rose-200">
      {msg}
    </div>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return (
    <div className="px-4 py-8 text-center text-sm text-slate-400 dark:text-slate-500">
      {children}
    </div>
  );
}

export function KV({ k, v }: { k: string; v: ReactNode }) {
  return (
    <div className="flex items-start justify-between gap-4 py-1 text-sm">
      <span className="shrink-0 text-slate-500 dark:text-slate-400">{k}</span>
      <span className="min-w-0 break-words text-right font-medium text-slate-800 dark:text-slate-100">
        {v}
      </span>
    </div>
  );
}

export function timeAgo(iso: string | null | undefined): string {
  if (!iso) return '—';
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return iso;
  const s = Math.max(0, Math.round((Date.now() - t) / 1000));
  if (s < 60) return `${s}s ago`;
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
}

export function fmtDateTime(iso: string | null | undefined): string {
  if (!iso) return '—';
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return iso;
  return new Date(t).toLocaleString();
}

export function shortId(id: string | number | null | undefined, len = 8): string {
  if (id === null || id === undefined) return '—';
  const s = String(id);
  return s.length > len ? `${s.slice(0, len)}…` : s;
}

/* ------------------------------------------------------------------ icons
 * Single stroke-based icon set (24x24, currentColor) so the sidebar rail and
 * the header stay visually consistent. Every icon is decorative: the accessible
 * name always comes from the button's aria-label / visible label.
 */
const ICON_PATHS: Record<string, ReactNode> = {
  overview: (
    <>
      <rect x="3" y="3" width="7" height="9" rx="1.5" />
      <rect x="14" y="3" width="7" height="5" rx="1.5" />
      <rect x="14" y="12" width="7" height="9" rx="1.5" />
      <rect x="3" y="16" width="7" height="5" rx="1.5" />
    </>
  ),
  projects: (
    <>
      <path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" />
    </>
  ),
  workflows: (
    <>
      <circle cx="6" cy="6" r="2.5" />
      <circle cx="6" cy="18" r="2.5" />
      <circle cx="18" cy="12" r="2.5" />
      <path d="M6 8.5v7M8.5 6h4a3 3 0 0 1 3 3v.6M8.5 18h4a3 3 0 0 0 3-3v-.6" />
    </>
  ),
  questions: (
    <>
      <path d="M21 11.5a8.4 8.4 0 0 1-9 8.4 9 9 0 0 1-3.6-.7L3 21l1.5-4A8.4 8.4 0 1 1 21 11.5z" />
      <path d="M9.8 9.6a2.2 2.2 0 1 1 3.2 2c-.7.4-1 .9-1 1.7" />
      <path d="M12 16.2h.01" />
    </>
  ),
  activity: (
    <>
      <path d="M3 12h4l2.5-6 4 12L16 12h5" />
    </>
  ),
  claudioUi: (
    <>
      <rect x="3" y="4" width="18" height="14" rx="2" />
      <path d="M3 9h18M8 21h8" />
    </>
  ),
  cli: (
    <>
      <rect x="3" y="4" width="18" height="16" rx="2" />
      <path d="M7 9l3 3-3 3M13 15h4" />
    </>
  ),
  config: (
    <>
      <path d="M4 6h10M18 6h2M4 12h4M12 12h8M4 18h9M17 18h3" />
      <circle cx="16" cy="6" r="2" />
      <circle cx="10" cy="12" r="2" />
      <circle cx="15" cy="18" r="2" />
    </>
  ),
  agents: (
    <>
      <rect x="4" y="8" width="16" height="11" rx="2.5" />
      <path d="M12 8V5M9 5h6" />
      <circle cx="9.5" cy="13" r="1" />
      <circle cx="14.5" cy="13" r="1" />
      <path d="M2 13h2M20 13h2" />
    </>
  ),
  improvements: (
    <>
      <path d="M12 3l2.2 6.3L20.5 12l-6.3 2.2L12 21l-2.2-6.8L3.5 12l6.3-2.7z" />
      <path d="M18.5 3.5l.7 2 2 .7-2 .7-.7 2-.7-2-2-.7 2-.7z" />
    </>
  ),
  memory: (
    <>
      <path d="M12 5a3 3 0 0 0-2.8 4.1A3 3 0 0 0 7 12a3 3 0 0 0 2 2.8A3 3 0 0 0 12 19a3 3 0 0 0 3-4.2A3 3 0 0 0 17 12a3 3 0 0 0-2.2-2.9A3 3 0 0 0 12 5z" />
      <path d="M12 5v14" />
    </>
  ),
  menu: <path d="M4 6h16M4 12h16M4 18h16" />,
  close: <path d="M6 6l12 12M18 6L6 18" />,
  chevronLeft: <path d="M15 6l-6 6 6 6" />,
  chevronRight: <path d="M9 6l6 6-6 6" />,
  settings: (
    <>
      <circle cx="12" cy="12" r="3" />
      <path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z" />
    </>
  ),
  sun: (
    <>
      <circle cx="12" cy="12" r="4" />
      <path d="M12 2v2m0 16v2M4.9 4.9l1.4 1.4m11.4 11.4 1.4 1.4M2 12h2m16 0h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4" />
    </>
  ),
  moon: <path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z" />,
  external: (
    <>
      <path d="M14 4h6v6" />
      <path d="M20 4l-9 9" />
      <path d="M18 14v5a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h5" />
    </>
  ),
  play: <path d="M7 4.5l12 7.5-12 7.5z" />,
  copy: (
    <>
      <rect x="9" y="9" width="11" height="11" rx="2" />
      <path d="M5 15V5a2 2 0 0 1 2-2h8" />
    </>
  ),
  check: <path d="M4 12.5l5 5L20 6.5" />,
  alert: (
    <>
      <path d="M10.3 3.9 1.9 18a2 2 0 0 0 1.7 3h16.8a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z" />
      <path d="M12 9v4M12 17h.01" />
    </>
  ),
};

export type IconName =
  | 'overview'
  | 'projects'
  | 'workflows'
  | 'questions'
  | 'activity'
  | 'claudioUi'
  | 'cli'
  | 'config'
  | 'agents'
  | 'improvements'
  | 'memory'
  | 'menu'
  | 'close'
  | 'chevronLeft'
  | 'chevronRight'
  | 'settings'
  | 'sun'
  | 'moon'
  | 'external'
  | 'play'
  | 'copy'
  | 'check'
  | 'alert';

export function Icon({ name, className = 'h-5 w-5' }: { name: IconName; className?: string }) {
  return (
    <svg
      className={className}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.8}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
    >
      {ICON_PATHS[name] ?? null}
    </svg>
  );
}

/**
 * Icon-only button with a guaranteed accessible name (aria-label) plus a
 * visible tooltip label on hover/focus. `title` is set too so the label is
 * discoverable without CSS (and in the collapsed rail).
 */
export function IconButton({
  icon,
  label,
  onClick,
  active = false,
  className = '',
  children,
}: {
  icon: IconName;
  label: string;
  onClick?: () => void;
  active?: boolean;
  className?: string;
  children?: ReactNode;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      aria-label={label}
      title={label}
      className={`grid place-items-center rounded-md border border-slate-300 p-2 text-slate-500 hover:bg-slate-100 hover:text-slate-700 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-ring dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800 ${
        active ? 'bg-slate-100 text-slate-800 dark:bg-slate-800 dark:text-slate-100' : ''
      } ${className}`}
    >
      <Icon name={icon} className="h-4 w-4" />
      {children}
    </button>
  );
}
