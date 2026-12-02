import { useCallback, useEffect, useId, useRef, useState, type ReactNode } from 'react';
import { useQuery } from '@tanstack/react-query';
import { api, fmtServerUtc, serverAge } from '../api';
import type { Alert, OutboxDetail, OutboxItem } from '../types';
import {
  Badge,
  Card,
  Empty,
  ErrorNote,
  Icon,
  Loading,
  SectionTitle,
  Spinner,
  statusClass,
} from './ui';
import { InfoPanel } from './InfoPanel';

/**
 * Activity & alerts (UI v2, spec Section 7 "Activity").
 *
 * Two tabs over two different backends:
 *
 *  * Alerts   — `GET /api/v1/overview` -> `alerts` (`repo_alerts.list_open`).
 *  * Outbox   — `GET /api/v1/outbox` (newest-first, server-capped at 20 rows)
 *               and `GET /api/v1/outbox/{id}` for the full payload dialog.
 *
 * Clock rule (same as the rest of the SPA): every stamp shown is the *server*
 * clock, UTC, parsed as UTC by `parseServerTime` so no local-timezone shift is
 * ever applied. Absolute stamps are labelled `UTC`; the relative age is
 * derived from the same UTC-interpreted instant.
 */

/** The outbox panel shows at most this many rows (server clamps to the same). */
const OUTBOX_ROW_LIMIT = 20;

type TabId = 'alerts' | 'outbox';

/** Alert status filter. `acknowledged` = anything the API no longer reports open. */
type AlertStatusFilter = 'all' | 'open' | 'acknowledged';

const ALERT_STATUS_FILTERS: { id: AlertStatusFilter; label: string }[] = [
  { id: 'all', label: 'All' },
  { id: 'open', label: 'Open' },
  { id: 'acknowledged', label: 'Acknowledged' },
];

/** Severity options offered in the dropdown; the list is unioned with whatever
 *  the API actually returns so an unexpected severity is still filterable. */
const BASE_SEVERITIES = ['critical', 'error', 'warning', 'info'];

/** An alert counts as acknowledged when its status is anything but `open`
 *  (`cleared` is what the watchdog writes; `acknowledged` is reserved for a
 *  future persisted ack operation). */
function isAcknowledged(a: Alert): boolean {
  return String(a.status || '').toLowerCase() !== 'open';
}

/** `alerts` has no entity column: `probe` names the probed subject, so it is
 *  also the affected entity. Shown as such instead of a fabricated field. */
function affectedEntity(a: Alert): string {
  return a.probe || '—';
}

function alertType(a: Alert): string {
  return a.probe || 'alert';
}

/* ------------------------------------------------------------------ dialog
 * A modal with the minimum a11y contract: role="dialog", aria-modal, an
 * accessible name, Escape to close, backdrop click to close, focus moved into
 * the dialog on open and returned to the trigger on close.
 */
function Dialog({
  title,
  onClose,
  children,
  footer,
}: {
  title: string;
  onClose: () => void;
  children: ReactNode;
  footer?: ReactNode;
}) {
  const panelRef = useRef<HTMLDivElement>(null);
  const restoreRef = useRef<HTMLElement | null>(null);
  const titleId = useId();

  useEffect(() => {
    // Capture the trigger on mount only: the dialog's own query fetch re-renders
    // (and so re-runs this effect) while it stays open, and re-capturing then
    // would store the panel itself and "restore" focus to nothing on close.
    restoreRef.current = document.activeElement as HTMLElement | null;
    panelRef.current?.focus();
    function onKey(e: KeyboardEvent) {
      if (e.key === 'Escape') {
        e.stopPropagation();
        onClose();
      }
    }
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, []);

  useEffect(() => {
    return () => restoreRef.current?.focus?.();
  }, []);

  return (
    <div className="fixed inset-0 z-50 flex items-start justify-center p-4 sm:p-8">
      <div
        className="absolute inset-0 bg-slate-900/60"
        aria-hidden="true"
        onClick={onClose}
      />
      <div
        ref={panelRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        tabIndex={-1}
        className="relative z-10 flex max-h-full w-full max-w-3xl flex-col overflow-hidden rounded-lg border border-slate-200 bg-white shadow-2xl outline-none dark:border-slate-700 dark:bg-slate-900"
      >
        <div className="flex items-center justify-between gap-3 border-b border-slate-200 px-4 py-3 dark:border-slate-800">
          <h2 id={titleId} className="truncate text-sm font-semibold text-slate-800 dark:text-slate-100">
            {title}
          </h2>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close dialog"
            title="Close dialog"
            className="grid place-items-center rounded-md border border-slate-300 p-1.5 text-slate-500 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
          >
            <Icon name="close" className="h-4 w-4" />
          </button>
        </div>
        <div className="min-h-0 flex-1 overflow-auto">{children}</div>
        {footer ? (
          <div className="border-t border-slate-200 px-4 py-3 text-xs text-slate-500 dark:border-slate-800 dark:text-slate-400">
            {footer}
          </div>
        ) : null}
      </div>
    </div>
  );
}

/* ------------------------------------------------------------ alerts tab */
function AlertsTab({ alerts, loading, error }: { alerts: Alert[]; loading: boolean; error: unknown }) {
  const [statusFilter, setStatusFilter] = useState<AlertStatusFilter>('open');
  const [severity, setSeverity] = useState<string>('all');

  const severities = Array.from(
    new Set([...BASE_SEVERITIES, ...alerts.map((a) => a.severity).filter(Boolean)]),
  ).sort();

  const rows = alerts.filter((a) => {
    if (statusFilter === 'open' && isAcknowledged(a)) return false;
    if (statusFilter === 'acknowledged' && !isAcknowledged(a)) return false;
    if (severity !== 'all' && a.severity !== severity) return false;
    return true;
  });

  const openCount = alerts.filter((a) => !isAcknowledged(a)).length;
  const ackCount = alerts.length - openCount;

  if (loading) return <Loading label="Loading alerts…" />;
  if (error) return <ErrorNote error={error} />;

  return (
    <Card>
      <InfoPanel
        title="Alerts"
        description="Probe alerts with severity and status. Acknowledgement is read-only here: alerts clear themselves when the watchdog probe passes again."
      />
      <SectionTitle
        right={
          <span className="text-xs text-slate-400">
            {openCount} open · {ackCount} acknowledged · {alerts.length} returned
          </span>
        }
      >
        Alerts
      </SectionTitle>

      <div className="flex flex-wrap items-end gap-4 border-b border-slate-200 px-4 py-3 dark:border-slate-800">
        <fieldset className="flex flex-wrap items-center gap-2">
          <legend className="sr-only">Alert status filter</legend>
          {ALERT_STATUS_FILTERS.map((f) => (
            <label
              key={f.id}
              className={`cursor-pointer rounded-md border px-2.5 py-1 text-xs font-medium ${
                statusFilter === f.id
                  ? 'border-primary bg-primary/10 text-primary-strong dark:text-primary'
                  : 'border-slate-300 text-slate-600 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800'
              }`}
            >
              <input
                type="radio"
                name="alert-status-filter"
                className="sr-only"
                value={f.id}
                checked={statusFilter === f.id}
                onChange={() => setStatusFilter(f.id)}
              />
              {f.label}
            </label>
          ))}
        </fieldset>

        <label className="flex items-center gap-2 text-xs text-slate-500 dark:text-slate-400">
          Severity
          <select
            value={severity}
            onChange={(e) => setSeverity(e.target.value)}
            className="rounded-md border border-slate-300 bg-white px-2 py-1 text-sm text-slate-800 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-100"
          >
            <option value="all">all severities</option>
            {severities.map((s) => (
              <option key={s} value={s}>
                {s}
              </option>
            ))}
          </select>
        </label>
      </div>

      {rows.length === 0 ? (
        <Empty>
          {alerts.length === 0
            ? 'No alerts returned by the probe loop. All quiet.'
            : 'No alerts match these filters.'}
        </Empty>
      ) : (
        <table className="w-full text-left text-sm">
          <thead>
            <tr className="border-b border-slate-200 text-xs uppercase tracking-wide text-slate-400 dark:border-slate-800">
              <th className="px-4 py-2 font-medium">Severity</th>
              <th className="px-4 py-2 font-medium">Type</th>
              <th className="px-4 py-2 font-medium">Affected entity</th>
              <th className="px-4 py-2 font-medium">Message</th>
              <th className="px-4 py-2 font-medium">Created (UTC)</th>
              <th className="px-4 py-2 font-medium">Age</th>
              <th className="px-4 py-2 font-medium">Acknowledgement</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((a) => (
              <tr
                key={String(a.alert_id)}
                className="border-b border-slate-100 align-top last:border-0 dark:border-slate-800/60"
              >
                <td className="px-4 py-2">
                  <Badge status={a.severity} />
                </td>
                <td className="px-4 py-2 font-mono text-xs text-slate-600 dark:text-slate-300">
                  {alertType(a)}
                </td>
                <td className="px-4 py-2 text-slate-600 dark:text-slate-300">
                  {affectedEntity(a)}
                  <span className="ml-1 text-xs text-slate-400">(probe)</span>
                </td>
                <td className="max-w-md px-4 py-2 break-words text-slate-700 dark:text-slate-200">
                  {a.message}
                </td>
                <td className="whitespace-nowrap px-4 py-2 font-mono text-xs text-slate-500 dark:text-slate-400">
                  {fmtServerUtc(a.created_at)}
                </td>
                <td className="whitespace-nowrap px-4 py-2 text-slate-500 dark:text-slate-400">
                  {serverAge(a.created_at)}
                </td>
                <td className="whitespace-nowrap px-4 py-2">
                  <span
                    className={`inline-flex rounded-full px-2 py-0.5 text-xs font-medium ${statusClass(
                      isAcknowledged(a) ? 'cleared' : 'open',
                    )}`}
                  >
                    {isAcknowledged(a) ? `acknowledged (${a.status})` : 'not acknowledged'}
                  </span>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      <p className="border-t border-slate-200 px-4 py-3 text-xs text-slate-500 dark:border-slate-800 dark:text-slate-400">
        <strong>Informational:</strong> acknowledgement is read-only here. The API exposes no
        persisted acknowledge operation (<code>alerts</code> has no ack column and no
        <code> POST /api/v1/alerts/&#123;id&#125;/ack</code> route exists), so an acknowledge button
        would be a no-op and is deliberately omitted. Alerts clear themselves when the watchdog
        probe passes again — that transition is what shows up under "Acknowledged".
      </p>
    </Card>
  );
}

/* ------------------------------------------------------------ outbox tab */
/** Workflow / task references are not columns on `outbox`; they live inside the
 *  payload. Pull them out defensively so the dialog can link to them. */
function linksFrom(detail: OutboxDetail | null): { workflowId: string | null; taskId: string | null } {
  const sources: unknown[] = [detail?.payload, detail?.preview];
  let workflowId: string | null = null;
  let taskId: string | null = null;
  for (const src of sources) {
    if (typeof src === 'string') {
      if (!workflowId) {
        const m = /"workflow_id"\s*:\s*"([^"]+)"/.exec(src);
        if (m) workflowId = m[1];
      }
      if (!taskId) {
        const m = /"task_id"\s*:\s*"([^"]+)"/.exec(src);
        if (m) taskId = m[1];
      }
    } else if (src && typeof src === 'object') {
      const o = src as Record<string, unknown>;
      if (!workflowId && typeof o.workflow_id === 'string') workflowId = o.workflow_id;
      if (!taskId && typeof o.task_id === 'string') taskId = o.task_id;
    }
    if (workflowId && taskId) break;
  }
  return { workflowId, taskId };
}

function OutboxRowDialog({
  id,
  onOpenWorkflow,
  onOpenTask,
  onClose,
}: {
  id: number;
  onOpenWorkflow?: (id: string) => void;
  onOpenTask?: (id: string) => void;
  onClose: () => void;
}) {
  const { data, error, isLoading } = useQuery({
    queryKey: ['outbox-item', id],
    queryFn: () => api.outboxItem(id),
  });
  const { workflowId, taskId } = linksFrom(data ?? null);

  return (
    <Dialog
      title={data ? `Outbox message #${data.outbox_id} · ${data.kind}` : `Outbox message #${id}`}
      onClose={onClose}
      footer={
        <span>
          Payload is server-redacted (secret-looking values replaced) and capped at 4000 characters.
          {data?.redacted_values ? ` ${data.redacted_values} value(s) redacted.` : ''}
        </span>
      }
    >
      {isLoading ? <Loading label={`Loading outbox message #${id}…`} /> : null}
      {error ? <div className="p-4"><ErrorNote error={error} /></div> : null}
      {data ? (
        <div className="space-y-4 p-4">
          <dl className="grid grid-cols-1 gap-x-6 gap-y-2 text-sm sm:grid-cols-2">
            <div className="flex justify-between gap-3">
              <dt className="text-slate-500 dark:text-slate-400">Kind</dt>
              <dd className="font-mono text-xs text-slate-800 dark:text-slate-100">{data.kind}</dd>
            </div>
            <div className="flex justify-between gap-3">
              <dt className="text-slate-500 dark:text-slate-400">Delivery status</dt>
              <dd>
                <Badge status={data.status} />
              </dd>
            </div>
            <div className="flex justify-between gap-3">
              <dt className="text-slate-500 dark:text-slate-400">Attempts</dt>
              <dd className="font-medium text-slate-800 dark:text-slate-100">{data.attempts}</dd>
            </div>
            <div className="flex justify-between gap-3">
              <dt className="text-slate-500 dark:text-slate-400">From</dt>
              <dd className="font-mono text-xs text-slate-800 dark:text-slate-100">
                {data.sender ?? '—'}
              </dd>
            </div>
            <div className="flex justify-between gap-3">
              <dt className="text-slate-500 dark:text-slate-400">To</dt>
              <dd className="font-mono text-xs text-slate-800 dark:text-slate-100">
                {data.recipient ?? '—'}
              </dd>
            </div>
            <div className="flex justify-between gap-3">
              <dt className="text-slate-500 dark:text-slate-400">Queued (UTC)</dt>
              <dd className="font-mono text-xs text-slate-800 dark:text-slate-100">
                {fmtServerUtc(data.created_at)}
              </dd>
            </div>
            <div className="flex justify-between gap-3">
              <dt className="text-slate-500 dark:text-slate-400">Next attempt (UTC)</dt>
              <dd className="font-mono text-xs text-slate-800 dark:text-slate-100">
                {data.next_attempt_at ? fmtServerUtc(data.next_attempt_at) : '—'}
              </dd>
            </div>
            <div className="flex justify-between gap-3">
              <dt className="text-slate-500 dark:text-slate-400">Sent (UTC)</dt>
              <dd className="font-mono text-xs text-slate-800 dark:text-slate-100">
                {data.sent_at ? fmtServerUtc(data.sent_at) : 'not sent'}
              </dd>
            </div>
          </dl>

          <div>
            <h3 className="mb-1 text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
              Status / error
            </h3>
            {data.error ? (
              <pre className="max-h-40 overflow-auto whitespace-pre-wrap break-words rounded-md bg-rose-50 p-3 font-mono text-xs text-rose-800 dark:bg-rose-950 dark:text-rose-200">
                {data.error}
              </pre>
            ) : (
              <p className="rounded-md bg-slate-50 p-3 text-xs text-slate-500 dark:bg-slate-800 dark:text-slate-400">
                No error recorded for this message.
              </p>
            )}
          </div>

          <div>
            <h3 className="mb-1 text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
              Full payload
              {data.payload_truncated ? ' (truncated)' : ''}
              {data.payload_chars ? ` · ${data.payload_chars} chars` : ''}
            </h3>
            <pre className="max-h-80 overflow-auto whitespace-pre-wrap break-words rounded-md bg-slate-50 p-3 font-mono text-xs text-slate-700 dark:bg-slate-950 dark:text-slate-300">
              {data.payload_text || '—'}
            </pre>
          </div>

          <div className="flex flex-wrap items-center gap-3">
            <h3 className="text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
              Links
            </h3>
            {workflowId ? (
              <button
                type="button"
                onClick={() => {
                  onOpenWorkflow?.(workflowId);
                  onClose();
                }}
                className="rounded-md border border-slate-300 px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-200 dark:hover:bg-slate-800"
              >
                Workflow {workflowId}
              </button>
            ) : null}
            {taskId ? (
              <button
                type="button"
                onClick={() => {
                  onOpenTask?.(taskId);
                  onClose();
                }}
                className="rounded-md border border-slate-300 px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-200 dark:hover:bg-slate-800"
              >
                Task {taskId}
              </button>
            ) : null}
            {!workflowId && !taskId ? (
              <span className="text-xs text-slate-400">
                No workflow/task reference in this payload.
              </span>
            ) : null}
          </div>
        </div>
      ) : null}
    </Dialog>
  );
}

function OutboxTab({
  onOpenWorkflow,
  onOpenTask,
}: {
  onOpenWorkflow?: (id: string) => void;
  onOpenTask?: (id: string) => void;
}) {
  const [selected, setSelected] = useState<number | null>(null);
  const { data, error, isLoading, refetch, isFetching } = useQuery({
    queryKey: ['outbox', OUTBOX_ROW_LIMIT],
    queryFn: () => api.outbox(OUTBOX_ROW_LIMIT),
    refetchInterval: 30000,
  });

  const rows: OutboxItem[] = (data?.items ?? []).slice(0, OUTBOX_ROW_LIMIT);

  return (
    <>
      <Card>
        <InfoPanel
          title="Outbox messages"
          description="Outbound messages queued for delivery, newest first and capped at 20 rows. Select a row to open the full payload."
        />
        <SectionTitle
          right={
            <span className="flex items-center gap-2 text-xs text-slate-400">
              newest first · bound {OUTBOX_ROW_LIMIT}
              <button
                type="button"
                onClick={() => void refetch()}
                aria-label="Refresh outbox messages"
                className="inline-flex items-center gap-1 rounded-md border border-slate-300 px-2 py-0.5 font-medium text-slate-600 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
              >
                {isFetching ? <Spinner /> : <span aria-hidden="true">↻</span>}
                Refresh
              </button>
            </span>
          }
        >
          Outbox messages
        </SectionTitle>

        {isLoading ? <Loading label="Loading outbox…" /> : null}
        {error ? (
          <div className="p-4">
            <ErrorNote error={error} />
          </div>
        ) : null}

        {!isLoading && !error && rows.length === 0 ? (
          <Empty>Nothing queued for delivery.</Empty>
        ) : null}

        {rows.length > 0 ? (
          <table className="w-full text-left text-sm">
            <caption className="sr-only">
              Latest {rows.length} outbox messages, newest first. Select a row to open the full
              payload dialog.
            </caption>
            <thead>
              <tr className="border-b border-slate-200 text-xs uppercase tracking-wide text-slate-400 dark:border-slate-800">
                <th className="px-4 py-2 font-medium">Queued</th>
                <th className="px-4 py-2 font-medium">From</th>
                <th className="px-4 py-2 font-medium">To</th>
                <th className="px-4 py-2 font-medium">Preview</th>
                <th className="px-4 py-2 font-medium">Delivery status</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <tr
                  key={r.outbox_id}
                  tabIndex={0}
                  role="button"
                  aria-label={`Open outbox message ${r.outbox_id}, ${r.kind}, status ${r.status}`}
                  onClick={() => setSelected(r.outbox_id)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.preventDefault();
                      setSelected(r.outbox_id);
                    }
                  }}
                  className="cursor-pointer border-b border-slate-100 text-left last:border-0 hover:bg-slate-50 focus:bg-slate-50 focus:outline-2 dark:border-slate-800/60 dark:hover:bg-slate-800/50 dark:focus:bg-slate-800/50"
                >
                  <td className="whitespace-nowrap px-4 py-2 align-top">
                    <div className="font-mono text-xs text-slate-600 dark:text-slate-300">
                      {fmtServerUtc(r.created_at)}
                    </div>
                    <div className="text-xs text-slate-400">{serverAge(r.created_at)}</div>
                  </td>
                  <td className="px-4 py-2 align-top font-mono text-xs text-slate-600 dark:text-slate-300">
                    {r.sender ?? '—'}
                  </td>
                  <td className="px-4 py-2 align-top font-mono text-xs text-slate-600 dark:text-slate-300">
                    {r.recipient ?? '—'}
                  </td>
                  <td className="max-w-md px-4 py-2 align-top">
                    <div className="break-words text-slate-700 dark:text-slate-200">{r.preview}</div>
                    <div className="text-xs text-slate-400">
                      #{r.outbox_id} · {r.kind}
                      {r.has_error ? ' · has error' : ''}
                    </div>
                  </td>
                  <td className="whitespace-nowrap px-4 py-2 align-top">
                    <Badge status={r.status} />
                    <div className="mt-1 text-xs text-slate-400">
                      {r.attempts} attempt{r.attempts === 1 ? '' : 's'}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : null}

        <p className="border-t border-slate-200 px-4 py-3 text-xs text-slate-500 dark:border-slate-800 dark:text-slate-400">
          The list is read-only and bounded: the server returns at most{' '}
          {data?.max_limit ?? OUTBOX_ROW_LIMIT} rows ({data?.count ?? 0} returned now, totals{' '}
          {Object.entries(data?.totals ?? {})
            .map(([k, v]) => `${k}=${v}`)
            .join(' ') || '—'}
          ). Select a row to open the full payload.
        </p>
      </Card>

      {selected !== null ? (
        <OutboxRowDialog
          id={selected}
          onOpenWorkflow={onOpenWorkflow}
          onOpenTask={onOpenTask}
          onClose={() => setSelected(null)}
        />
      ) : null}
    </>
  );
}

/* ------------------------------------------------------------- container */
export function ActivityView({
  onOpenWorkflow,
  onOpenTask,
}: {
  onOpenWorkflow?: (id: string) => void;
  onOpenTask?: (id: string) => void;
}) {
  const [tab, setTab] = useState<TabId>('alerts');
  const alertsQuery = useQuery({
    queryKey: ['overview'],
    queryFn: api.overview,
    refetchInterval: 30000,
  });

  const select = useCallback((next: TabId) => setTab(next), []);

  return (
    <div className="space-y-4">
      <div role="tablist" aria-label="Activity sections" className="flex gap-1 border-b border-slate-200 dark:border-slate-800">
        {(
          [
            { id: 'alerts' as TabId, label: 'Alerts' },
            { id: 'outbox' as TabId, label: 'Outbox messages' },
          ]
        ).map((t) => (
          <button
            key={t.id}
            type="button"
            role="tab"
            id={`activity-tab-${t.id}`}
            aria-selected={tab === t.id}
            aria-controls={`activity-panel-${t.id}`}
            onClick={() => select(t.id)}
            className={`-mb-px border-b-2 px-4 py-2 text-sm font-medium ${
              tab === t.id
                ? 'border-primary text-slate-900 dark:text-slate-100'
                : 'border-transparent text-slate-500 hover:text-slate-700 dark:text-slate-400 dark:hover:text-slate-200'
            }`}
          >
            {t.label}
          </button>
        ))}
      </div>

      <div
        role="tabpanel"
        id="activity-panel-alerts"
        aria-labelledby="activity-tab-alerts"
        hidden={tab !== 'alerts'}
      >
        {tab === 'alerts' ? (
          <AlertsTab
            alerts={alertsQuery.data?.alerts ?? []}
            loading={alertsQuery.isLoading}
            error={alertsQuery.error}
          />
        ) : null}
      </div>

      <div
        role="tabpanel"
        id="activity-panel-outbox"
        aria-labelledby="activity-tab-outbox"
        hidden={tab !== 'outbox'}
      >
        {tab === 'outbox' ? (
          <OutboxTab onOpenWorkflow={onOpenWorkflow} onOpenTask={onOpenTask} />
        ) : null}
      </div>
    </div>
  );
}

export default ActivityView;
