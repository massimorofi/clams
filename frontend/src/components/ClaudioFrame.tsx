import { useEffect, useMemo, useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { api } from '../api';
import { Card, ErrorNote, Icon, Loading, SectionTitle, Spinner } from './ui';
import { InfoPanel } from './InfoPanel';

/**
 * ClaudioFrame (UI v2, spec Section 7 "Claudio console").
 *
 * Embeds the configured Claudio UI (`claudio_ui_url`, served by the backend
 * from `GET /api/v1/config`) in a full-height iframe.
 *
 * SECURITY — the Clams bearer token is never forwarded into this frame:
 *  * nothing here imports `getToken` / `TOKEN_KEY` from `../api`,
 *  * the frame `src` is the configured URL with any query string dropped, so a
 *    `?token=` can never ride along,
 *  * `referrerPolicy="no-referrer"` keeps the Clams origin out of the request,
 *  * the token lives in this SPA's `localStorage` under our own origin and an
 *    iframe from another origin cannot read it.
 * The framed app authenticates itself to Claudio; Clams hands over nothing.
 */

/** How long to wait for the frame to fire `load` before calling it blocked.
 *  A cross-origin frame that is refused by X-Frame-Options / CSP
 *  `frame-ancestors` never reports an error to the parent, so a timeout plus a
 *  manual "still blocked?" affordance is the honest signal we can give. */
const LOAD_BUDGET_MS = 12000;

type FrameState = 'loading' | 'ready' | 'unavailable' | 'blocked';

/** Origin-only URL: scheme + host + path, query and hash removed. This is what
 *  guarantees no credential is smuggled into the frame src. */
function sanitize(raw: string): string {
  const trimmed = raw.trim();
  if (!trimmed) return '';
  try {
    // No base URL on purpose: resolving an empty or relative value against
    // window.location.origin would silently turn it into the Clams origin and
    // embed Clams inside its own frame instead of showing "not configured".
    const u = new URL(trimmed);
    if (u.protocol !== 'http:' && u.protocol !== 'https:') return '';
    u.search = '';
    u.hash = '';
    return u.toString();
  } catch {
    return '';
  }
}

export function ClaudioFrameView() {
  const { data, error, isLoading } = useQuery({
    queryKey: ['config'],
    queryFn: api.config,
    staleTime: 300000,
  });

  const configured = (data?.claudio_ui_url || data?.ui?.claudio_ui_url || '').trim();
  const src = useMemo(() => sanitize(configured), [configured]);

  const [state, setState] = useState<FrameState>(src ? 'loading' : 'unavailable');
  const [attempt, setAttempt] = useState(0);
  const timer = useRef<number | null>(null);

  useEffect(() => {
    if (timer.current) window.clearTimeout(timer.current);
    if (!src) {
      setState('unavailable');
      return;
    }
    setState('loading');
    timer.current = window.setTimeout(() => {
      // `load` never fired: either the network refused it or the browser
      // declined to render a frame that was blocked by headers.
      setState((s) => (s === 'loading' ? 'blocked' : s));
    }, LOAD_BUDGET_MS);
    return () => {
      if (timer.current) window.clearTimeout(timer.current);
    };
  }, [src, attempt]);

  function reload() {
    setAttempt((n) => n + 1);
  }

  if (isLoading) return <Loading label="Loading Claudio UI integration…" />;
  if (error) return <ErrorNote error={error} />;

  return (
    <div className="flex h-full flex-col space-y-4">
      <Card className="flex min-h-0 flex-1 flex-col overflow-hidden">
        <InfoPanel
          title="Agent console"
          description="Embeds the configured agent console in an iframe. The Clams bearer token is never forwarded into the frame; the framed app authenticates itself."
        />
        <SectionTitle
          right={
            <span className="flex items-center gap-2 text-xs text-slate-400">
              {state === 'loading' ? (
                <span className="inline-flex items-center gap-1">
                  <Spinner /> loading
                </span>
              ) : null}
              <button
                type="button"
                onClick={reload}
                aria-label="Reload Claudio UI frame"
                title="Reload Claudio UI frame"
                className="inline-flex items-center gap-1 rounded-md border border-slate-300 px-2 py-1 font-medium text-slate-600 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
              >
                <span aria-hidden="true" className="text-sm leading-none">
                  ↻
                </span>
                Reload
              </button>
              {src ? (
                <a
                  href={src}
                  target="_blank"
                  rel="noreferrer noopener"
                  className="inline-flex items-center gap-1 rounded-md border border-slate-300 px-2 py-1 font-medium text-slate-600 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
                >
                  <Icon name="external" className="h-3.5 w-3.5" />
                  Open separately
                </a>
              ) : null}
            </span>
          }
        >
          <span className="flex items-center gap-2">
            <img src="/claudio-logo.svg" alt="Claudio logo" className="h-4 w-4 shrink-0" />
            Claudio UI
          </span>
        </SectionTitle>

        <div className="px-4 pt-3 text-sm text-slate-600 dark:text-slate-300">
          <p>
            The agent console runs as a separate service. Its address comes from the backend
            setting <code>claudio_ui_url</code> and is not editable here. The frame is embedded
            without any Clams credentials: the Clams bearer token stays in this app and is never
            passed to the framed page.
          </p>
        </div>

        <div className="min-h-0 flex-1 p-4">
          {state === 'unavailable' ? (
            <div className="flex h-full min-h-[24rem] items-center justify-center rounded-md border border-dashed border-slate-300 p-6 text-center dark:border-slate-700">
              <div className="max-w-md space-y-2">
                <h3 className="text-sm font-semibold text-slate-700 dark:text-slate-200">
                  Claudio UI is not configured
                </h3>
                <p className="text-sm text-slate-500 dark:text-slate-400">
                  <code>claudio_ui_url</code> is empty, so there is nothing to embed. Set it in the
                  Clams backend environment (see <code>docs/deployment.md</code>) and reload.
                </p>
              </div>
            </div>
          ) : null}

          {state === 'blocked' ? (
            <div className="flex h-full min-h-[24rem] items-center justify-center rounded-md border border-amber-300 bg-amber-50 p-6 text-center dark:border-amber-800 dark:bg-amber-950">
              <div className="max-w-md space-y-2">
                <h3 className="text-sm font-semibold text-amber-900 dark:text-amber-200">
                  The frame was blocked
                </h3>
                <p className="text-sm text-amber-800 dark:text-amber-200">
                  <code>{src}</code> did not finish loading within {Math.round(LOAD_BUDGET_MS / 1000)}s.
                  A service that refuses framing (X-Frame-Options / CSP <code>frame-ancestors</code>),
                  a different origin without CORS framing rights, or an unreachable container all
                  look like this from the parent page.
                </p>
                <p className="text-sm text-amber-800 dark:text-amber-200">
                  Use <strong>Open separately</strong> to open the console in its own tab, or{' '}
                  <button
                    type="button"
                    onClick={reload}
                    className="font-semibold underline decoration-dotted"
                    aria-label="Retry loading the Claudio UI frame"
                  >
                    retry
                  </button>
                  .
                </p>
              </div>
            </div>
          ) : null}

          {src ? (
            <iframe
              key={`${src}#${attempt}`}
              title="Claudio UI"
              src={src}
              onLoad={() => setState('ready')}
              onError={() => setState('blocked')}
              referrerPolicy="no-referrer"
              className={`h-[calc(100vh-16rem)] min-h-[24rem] w-full rounded-md border border-slate-200 bg-white dark:border-slate-800 ${
                state === 'ready' ? '' : 'hidden'
              }`}
            />
          ) : null}
        </div>
      </Card>
    </div>
  );
}

export default ClaudioFrameView;
