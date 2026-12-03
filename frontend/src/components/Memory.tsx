import { useEffect, useMemo, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { api, getToken, serverAge } from '../api';
import type {
  MemoryCompactEntry,
  MemoryCompactParams,
  MemoryCompactResponse,
  MemoryRow,
  MemoryStatsResponse,
} from '../types';
import { Card, Empty, ErrorNote, Loading, shortId, timeAgo } from './ui';
import { InfoPanel } from './InfoPanel';

/**
 * Memory panel — the operator surface for durable project memory
 * (`project_memories`), exactly as the mockup on issue #231 and the UI design
 * section of todo/memory_management_specs.md. Read-mostly: every mutation
 * goes through the API's dry-run -> confirm flow, and the panel refreshes on
 * `scope="memory"` events from the existing SSE stream.
 */

/** DB share above which the stats card takes a warning tone (5%). */
const DB_SHARE_WARN = 0.05;
/** Search debounce: keystrokes do not hit /memory/list one by one. */
const SEARCH_DEBOUNCE_MS = 300;
/** Value preview length before it collapses behind an expand toggle. */
const VALUE_TRUNCATE = 140;

const KIND_OPTIONS = ['decision', 'convention', 'failure', 'change', 'checkpoint'];

const SORT_OPTIONS = [
  { id: 'confidence', label: 'Sort: confidence' },
  { id: 'size', label: 'Sort: size' },
  { id: 'age', label: 'Sort: age' },
] as const;

type SortId = (typeof SORT_OPTIONS)[number]['id'];

const COMPACT_OPS = ['decay_prune', 'dedupe', 'purge_tombstones'] as const;
type CompactOp = (typeof COMPACT_OPS)[number];

const OP_LABELS: Record<CompactOp, { title: string; hint: string }> = {
  decay_prune: {
    title: 'Decay & prune',
    hint: 'apply 0.9×/30d decay; tombstone below 0.2 (pinned exempt)',
  },
  dedupe: {
    title: 'Dedupe',
    hint: 'tombstone rows with identical normalised values, keep newest',
  },
  purge_tombstones: {
    title: 'Purge tombstones',
    hint: 'hard-delete rows released > N days ago',
  },
};

/** The newest `scope=memory` compact audit event seen since mount. */
interface CompactionInfo {
  ts: string | null;
  ops: string[];
  pruned: number;
}

function fmtBytes(n: number | null | undefined): string {
  if (n === null || n === undefined) return '—';
  if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(n >= 10 * 1024 * 1024 ? 0 : 1)} MB`;
  if (n >= 1024) return `${Math.round(n / 1024)} KB`;
  return `${n} B`;
}

function fmtTokens(n: number): string {
  return n.toLocaleString('en-US');
}

function confidenceTone(c: number): string {
  if (c >= 0.6) return 'bg-emerald-500';
  if (c >= 0.2) return 'bg-amber-500';
  return 'bg-rose-500';
}

function isPinned(row: MemoryRow): boolean {
  return row.pinned === 1 || row.pinned === true;
}

function isReleased(row: MemoryRow): boolean {
  return row.released_at !== null && row.released_at !== undefined;
}

/* ------------------------------------------------------------------ stats */

function StatsStrip({
  stats,
  lastCompaction,
}: {
  stats: MemoryStatsResponse | undefined;
  lastCompaction: CompactionInfo | null;
}) {
  const totals = stats?.totals;
  const space = stats?.space;
  const share = space?.share ?? null;
  const shareWarn = share !== null && share > DB_SHARE_WARN;
  const sharePct = share === null ? '—' : `${(share * 100).toFixed(1)}%`;

  return (
    <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
      <Card className="p-4">
        <div className="text-2xl font-semibold tabular-nums">
          {totals ? fmtTokens(totals.live) : '—'}
        </div>
        <div className="mt-1 text-xs text-slate-500 dark:text-slate-400">
          live memories
          {totals ? (
            <span className="text-slate-400 dark:text-slate-500">
              {' '}
              · {totals.tombstoned} released
            </span>
          ) : null}
        </div>
      </Card>
      <Card className="p-4">
        <div className="text-2xl font-semibold tabular-nums">
          {totals ? `~${fmtTokens(totals.tokens)}` : '—'}
        </div>
        <div className="mt-1 text-xs text-slate-500 dark:text-slate-400">tokens stored</div>
      </Card>
      <Card
        className={`p-4 ${
          shareWarn
            ? 'border-amber-400 bg-amber-50 dark:border-amber-700 dark:bg-amber-950/40'
            : ''
        }`}
      >
        <div
          className={`text-2xl font-semibold tabular-nums ${
            shareWarn ? 'text-amber-700 dark:text-amber-300' : ''
          }`}
        >
          {sharePct}
        </div>
        <div className="mt-1 text-xs text-slate-500 dark:text-slate-400">
          {space
            ? `${fmtBytes(space.memory_bytes)} of ${fmtBytes(space.db_bytes)} DB`
            : 'DB share'}
          {shareWarn ? ' · above 5% warning' : ''}
        </div>
      </Card>
      <Card className="p-4">
        <div className="text-2xl font-semibold">
          {lastCompaction ? serverAge(lastCompaction.ts) : '—'}
        </div>
        <div className="mt-1 text-xs text-slate-500 dark:text-slate-400">
          {lastCompaction
            ? `last compaction (${lastCompaction.pruned} pruned)`
            : 'last compaction: none recorded yet'}
        </div>
      </Card>
    </div>
  );
}

/* ------------------------------------------------------------------ chips */

function ProjectChips({
  project,
  onSelect,
  data,
}: {
  project: string;
  onSelect: (p: string) => void;
  data: { projects: { project_key: string; live: number; tombstoned: number }[]; total: { live: number; tombstoned: number } } | undefined;
}) {
  const chip = (active: boolean) =>
    `rounded-full border px-3 py-1 text-xs font-medium transition-colors ${
      active
        ? 'border-primary bg-primary-soft text-primary-strong dark:bg-emerald-950 dark:text-emerald-300'
        : 'border-slate-300 bg-white text-slate-600 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300 dark:hover:bg-slate-800'
    }`;
  return (
    <div className="flex flex-wrap items-center gap-2" aria-label="Project chips">
      <button type="button" onClick={() => onSelect('*')} className={chip(project === '*')}>
        All
        {data ? (
          <span className="ml-1 tabular-nums opacity-70">
            {data.total.live}
            {data.total.tombstoned > 0 ? ` +${data.total.tombstoned} released` : ''}
          </span>
        ) : null}
      </button>
      {(data?.projects ?? []).map((p) => (
        <button
          key={p.project_key}
          type="button"
          onClick={() => onSelect(p.project_key)}
          className={chip(project === p.project_key)}
        >
          {p.project_key}
          <span className="ml-1 tabular-nums opacity-70">{p.live}</span>
          {p.tombstoned > 0 ? (
            <span className="ml-1 tabular-nums text-slate-400 dark:text-slate-500">
              +{p.tombstoned} released
            </span>
          ) : null}
        </button>
      ))}
    </div>
  );
}

/* ------------------------------------------------------------------- rows */

function ConfidenceBar({ row }: { row: MemoryRow }) {
  if (isReleased(row)) return <span className="text-slate-400 dark:text-slate-500">—</span>;
  const conf = row.confidence ?? 1;
  const decayed = row.decayed_confidence ?? conf;
  const wouldDrop = !!row.would_drop;
  return (
    <div className="flex items-center gap-2">
      <div
        className="relative h-2 w-24 overflow-hidden rounded-full bg-slate-200 dark:bg-slate-700"
        title={`confidence ${conf.toFixed(2)} · after next decay ${decayed.toFixed(2)}`}
      >
        <div
          className={`absolute inset-y-0 left-0 ${confidenceTone(conf)}`}
          style={{ width: `${Math.max(0, Math.min(1, conf)) * 100}%` }}
        />
        {/* Decay ghost: where confidence lands after the next decay period. */}
        {decayed < conf ? (
          <div
            className="absolute inset-y-0 w-0.5 bg-slate-900/40 dark:bg-white/50"
            style={{ left: `${Math.max(0, Math.min(1, decayed)) * 100}%` }}
            aria-hidden="true"
          />
        ) : null}
      </div>
      <span className={`text-xs tabular-nums ${wouldDrop ? 'text-rose-600 dark:text-rose-400' : ''}`}>
        {conf.toFixed(2)}
        {wouldDrop ? <span className="ml-1 font-semibold">will drop</span> : null}
      </span>
    </div>
  );
}

function MemoryRowView({
  row,
  checked,
  expanded,
  onToggleCheck,
  onToggleExpand,
  onTogglePin,
  onRestore,
  busy,
}: {
  row: MemoryRow;
  checked: boolean;
  expanded: boolean;
  onToggleCheck: (id: number, next: boolean) => void;
  onToggleExpand: (id: number) => void;
  onTogglePin: (row: MemoryRow) => void;
  onRestore: (row: MemoryRow) => void;
  busy: boolean;
}) {
  const released = isReleased(row);
  const wouldDrop = !released && !!row.would_drop;
  const longValue = row.value.length > VALUE_TRUNCATE;
  const shownValue =
    longValue && !expanded ? `${row.value.slice(0, VALUE_TRUNCATE)}…` : row.value;

  return (
    <tr
      className={`border-t border-slate-100 align-top dark:border-slate-800 ${
        released ? 'opacity-50' : ''
      }`}
    >
      <td className="py-2 pl-3 pr-1">
        <input
          type="checkbox"
          className="h-4 w-4 accent-emerald-600"
          checked={checked}
          disabled={released}
          onChange={(e) => onToggleCheck(row.id, e.target.checked)}
          aria-label={`Select memory ${row.id}: ${row.key}`}
        />
      </td>
      <td className="py-2 pr-2">
        <span className="inline-flex items-center rounded-full border border-slate-300 bg-slate-50 px-2 py-0.5 text-xs font-medium text-slate-600 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300">
          {row.kind}
        </span>
      </td>
      <td className="max-w-xl py-2 pr-2">
        <span className={`font-semibold ${wouldDrop ? 'line-through' : ''}`}>{row.key}</span>
        {released ? (
          <span className="ml-2 rounded bg-slate-200 px-1.5 py-0.5 text-xs text-slate-600 dark:bg-slate-700 dark:text-slate-300">
            released {timeAgo(row.released_at)}
            {row.released_by ? ` by ${row.released_by}` : ''}
          </span>
        ) : null}
        <div className={`mt-0.5 text-sm text-slate-600 dark:text-slate-300 ${wouldDrop ? 'line-through' : ''}`}>
          {shownValue}
          {longValue ? (
            <button
              type="button"
              onClick={() => onToggleExpand(row.id)}
              className="ml-1 text-xs text-sky-700 hover:underline dark:text-sky-300"
            >
              {expanded ? 'collapse' : 'expand'}
            </button>
          ) : null}
        </div>
        {row.workflow_id ? (
          <div className="mt-0.5 text-xs text-slate-400 dark:text-slate-500">
            wf {shortId(row.workflow_id, 8)}
          </div>
        ) : null}
      </td>
      <td className="py-2 pr-2">
        <ConfidenceBar row={row} />
      </td>
      <td className="py-2 pr-2 text-right text-sm tabular-nums">{fmtTokens(row.tokens)}</td>
      <td className="py-2 pr-2 text-right text-sm tabular-nums">
        {released || row.days_untouched === undefined ? '—' : `${Math.round(row.days_untouched)}d`}
      </td>
      <td className="py-2 pr-3 text-right">
        {released ? (
          <button
            type="button"
            onClick={() => onRestore(row)}
            disabled={busy}
            className="rounded-md border border-slate-300 px-2 py-1 text-xs font-medium hover:bg-slate-100 disabled:opacity-50 dark:border-slate-700 dark:hover:bg-slate-800"
          >
            Restore
          </button>
        ) : (
          <button
            type="button"
            onClick={() => onTogglePin(row)}
            disabled={busy}
            aria-label={isPinned(row) ? `Unpin ${row.key}` : `Pin ${row.key}`}
            title={isPinned(row) ? 'Pinned: exempt from decay' : 'Pin: exempt from decay'}
            className={`text-lg leading-none disabled:opacity-50 ${
              isPinned(row) ? 'text-amber-500' : 'text-slate-400 hover:text-amber-500'
            }`}
          >
            {isPinned(row) ? '★' : '☆'}
          </button>
        )}
      </td>
    </tr>
  );
}

/* ------------------------------------------------------------ compact UI */

interface CompactParamsState {
  factor: string;
  every_days: string;
  drop_below: string;
  older_than_days: string;
}

const DEFAULT_PARAMS: CompactParamsState = {
  factor: '0.9',
  every_days: '30',
  drop_below: '0.2',
  older_than_days: '30',
};

function compactEntries(report: Record<string, unknown> | undefined): MemoryCompactEntry[] {
  return (report?.entries as MemoryCompactEntry[] | undefined) ?? [];
}

function CompactModal({
  project,
  onClose,
  onApplied,
}: {
  project: string;
  onClose: () => void;
  onApplied: (res: MemoryCompactResponse) => void;
}) {
  const [ops, setOps] = useState<Record<CompactOp, boolean>>({
    decay_prune: true,
    dedupe: true,
    purge_tombstones: false,
  });
  const [params, setParams] = useState<CompactParamsState>(DEFAULT_PARAMS);
  const [preview, setPreview] = useState<{ sig: string; res: MemoryCompactResponse } | null>(null);
  const [applied, setApplied] = useState<MemoryCompactResponse | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);

  const selectedOps = useMemo(
    () => COMPACT_OPS.filter((op) => ops[op]),
    [ops],
  );

  const compactParams = useMemo<MemoryCompactParams>(() => {
    const p: MemoryCompactParams = {};
    if (ops.decay_prune) {
      p.factor = Number(params.factor);
      p.every_days = Number(params.every_days);
      p.drop_below = Number(params.drop_below);
    }
    if (ops.purge_tombstones) p.older_than_days = Number(params.older_than_days);
    return p;
  }, [ops, params]);

  // Any param change invalidates the preview: Apply stays gated on a preview
  // taken with the *current* params.
  const sig = useMemo(
    () => JSON.stringify({ ops: selectedOps, project, params: compactParams }),
    [selectedOps, project, compactParams],
  );
  useEffect(() => setPreview(null), [sig]);

  async function runPreview() {
    if (busy || selectedOps.length === 0) return;
    setBusy(true);
    setError(null);
    try {
      const res = await api.memoryCompact({
        ops: [...selectedOps],
        project: project === '*' ? null : project,
        params: compactParams,
        dry_run: true,
      });
      setPreview({ sig, res });
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  }

  async function runApply() {
    if (busy || !preview || preview.sig !== sig || selectedOps.length === 0) return;
    setBusy(true);
    setError(null);
    try {
      const res = await api.memoryCompact({
        ops: [...selectedOps],
        project: project === '*' ? null : project,
        params: compactParams,
        dry_run: false,
      });
      setApplied(res);
      onApplied(res);
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  }

  // Undo restores the tombstoned ids the apply response returned. A run that
  // included purge_tombstones hard-deleted rows: nothing to undo, so disabled.
  const undoIds = useMemo(() => {
    if (!applied) return [];
    const out: number[] = [];
    for (const [op, ids] of Object.entries(applied.ids ?? {})) {
      if (op !== 'purge_tombstones') out.push(...ids);
    }
    return out;
  }, [applied]);
  const undoDisabled = !applied || applied.ops.includes('purge_tombstones') || undoIds.length === 0;

  async function runUndo() {
    if (busy || undoDisabled) return;
    setBusy(true);
    setError(null);
    try {
      for (const id of undoIds) await api.memoryRestore(id);
      setApplied(null);
      setPreview(null);
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  }

  const previewRes = preview?.res;
  const prunePlan = previewRes?.reports?.decay_prune;
  const dedupePlan = previewRes?.reports?.dedupe;
  const purgePlan = previewRes?.reports?.purge_tombstones;
  const tombstonesCreated =
    ((prunePlan?.dropped as number[] | undefined)?.length ?? 0) +
    ((dedupePlan?.released as number[] | undefined)?.length ?? 0);

  const input =
    'w-20 rounded border border-slate-300 px-1.5 py-0.5 text-xs tabular-nums dark:border-slate-600 dark:bg-slate-800';

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
      <div className="absolute inset-0 bg-slate-900/50" onClick={onClose} aria-hidden="true" />
      <Card className="relative z-10 max-h-[85vh] w-full max-w-2xl overflow-y-auto p-5">
        <div className="flex items-start justify-between gap-3">
          <h2 className="text-sm font-semibold">Compact — {project === '*' ? 'all projects' : project}</h2>
          <button type="button" onClick={onClose} aria-label="Close compact modal" className="text-slate-400 hover:text-slate-600">
            ✕
          </button>
        </div>

        <div className="mt-3 space-y-2">
          {COMPACT_OPS.map((op) => (
            <div key={op} className="rounded-md border border-slate-200 p-3 dark:border-slate-700">
              <label className="flex items-start gap-2 text-sm">
                <input
                  type="checkbox"
                  className="mt-0.5 h-4 w-4 accent-emerald-600"
                  checked={ops[op]}
                  onChange={(e) => setOps((prev) => ({ ...prev, [op]: e.target.checked }))}
                />
                <span>
                  <strong>{OP_LABELS[op].title}</strong>
                  <span className="block text-xs text-slate-500 dark:text-slate-400">
                    {OP_LABELS[op].hint}
                  </span>
                </span>
              </label>
              {op === 'decay_prune' && ops.decay_prune ? (
                <div className="mt-2 flex flex-wrap gap-3 pl-6 text-xs text-slate-500 dark:text-slate-400">
                  <label>
                    factor{' '}
                    <input
                      className={input}
                      value={params.factor}
                      onChange={(e) => setParams((p) => ({ ...p, factor: e.target.value }))}
                    />
                  </label>
                  <label>
                    every_days{' '}
                    <input
                      className={input}
                      value={params.every_days}
                      onChange={(e) => setParams((p) => ({ ...p, every_days: e.target.value }))}
                    />
                  </label>
                  <label>
                    drop_below{' '}
                    <input
                      className={input}
                      value={params.drop_below}
                      onChange={(e) => setParams((p) => ({ ...p, drop_below: e.target.value }))}
                    />
                  </label>
                </div>
              ) : null}
              {op === 'purge_tombstones' && ops.purge_tombstones ? (
                <div className="mt-2 flex flex-wrap gap-3 pl-6 text-xs text-slate-500 dark:text-slate-400">
                  <label>
                    older_than_days{' '}
                    <input
                      className={input}
                      value={params.older_than_days}
                      onChange={(e) =>
                        setParams((p) => ({ ...p, older_than_days: e.target.value }))
                      }
                    />
                  </label>
                </div>
              ) : null}
            </div>
          ))}
        </div>

        <div className="mt-3 flex items-center gap-2">
          <button
            type="button"
            onClick={() => void runPreview()}
            disabled={busy || selectedOps.length === 0}
            className="rounded-md border border-slate-300 px-3 py-1.5 text-sm font-medium hover:bg-slate-100 disabled:opacity-50 dark:border-slate-600 dark:hover:bg-slate-800"
          >
            Dry-run preview
          </button>
          <span className="text-xs text-slate-400 dark:text-slate-500">
            POST /memory/compact · dry_run=true
          </span>
        </div>

        {previewRes ? (
          <div className="mt-3 rounded-md border border-slate-200 bg-slate-50 p-3 text-sm dark:border-slate-700 dark:bg-slate-800/60">
            <div className="mb-1 text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
              Dry-run preview
            </div>
            <ul className="list-disc space-y-0.5 pl-5 text-xs">
              {compactEntries(prunePlan).map(
                (e) =>
                  e.dropped ? (
                    <li key={`drop-${e.id}`}>
                      drop — {e.key} ({e.kind}, confidence{' '}
                      {(e.decayed_confidence ?? e.confidence ?? 0).toFixed(2)})
                    </li>
                  ) : null,
              )}
              {compactEntries(dedupePlan).map((e) => (
                <li key={`merge-${e.id}`}>
                  merge — {e.key} ← copy of #{e.kept_id}
                </li>
              ))}
              {compactEntries(purgePlan).map((e) => (
                <li key={`purge-${e.id}`}>
                  purge — {e.key} ({fmtBytes(e.bytes)})
                </li>
              ))}
              {tombstonesCreated === 0 &&
              compactEntries(purgePlan).length === 0 ? (
                <li className="list-none text-slate-400">nothing to do</li>
              ) : null}
            </ul>
            <div className="mt-2 text-xs text-slate-500 dark:text-slate-400">
              Frees ~{fmtTokens(previewRes.freed?.tokens ?? 0)} tokens ·{' '}
              {fmtBytes(previewRes.freed?.bytes ?? 0)} · {tombstonesCreated} tombstones created
            </div>
          </div>
        ) : null}

        {applied ? (
          <div className="mt-3 rounded-md border border-emerald-300 bg-emerald-50 p-3 text-sm dark:border-emerald-800 dark:bg-emerald-950/40">
            Compaction applied · audit event #{String(applied.audit_event_id ?? '—')}
            <button
              type="button"
              onClick={() => void runUndo()}
              disabled={undoDisabled || busy}
              title={
                applied.ops.includes('purge_tombstones')
                  ? 'purge_tombstones hard-deleted rows: nothing to restore'
                  : 'restore the ids this run released'
              }
              className="ml-3 rounded-md border border-slate-300 px-2 py-1 text-xs font-medium hover:bg-slate-100 disabled:cursor-not-allowed disabled:opacity-50 dark:border-slate-600 dark:hover:bg-slate-800"
            >
              Undo
            </button>
          </div>
        ) : null}

        {error ? <ErrorNote error={error} /> : null}

        <div className="mt-4 flex justify-end gap-2">
          <button
            type="button"
            onClick={onClose}
            className="rounded-md border border-slate-300 px-3 py-1.5 text-sm hover:bg-slate-100 dark:border-slate-600 dark:hover:bg-slate-800"
          >
            Cancel
          </button>
          <button
            type="button"
            onClick={() => void runApply()}
            disabled={busy || !preview || preview.sig !== sig || selectedOps.length === 0}
            title={
              !preview || preview.sig !== sig
                ? 'run a dry-run preview with these params first'
                : 're-sends the previewed plan with dry_run=false'
            }
            className="rounded-md bg-emerald-600 px-3 py-1.5 text-sm font-medium text-white hover:bg-emerald-700 disabled:cursor-not-allowed disabled:opacity-50"
          >
            Apply compaction
          </button>
        </div>
      </Card>
    </div>
  );
}

/* ------------------------------------------------------------- empty UI */

function NoMemoriesYet({ onRefresh }: { onRefresh: () => void }) {
  return (
    <Card>
      <Empty>
        <p className="font-medium text-slate-500 dark:text-slate-400">
          No project has memories yet.
        </p>
        <p className="mx-auto mt-2 max-w-md">
          Memories appear when a finished workflow promotes durable facts
          (<code>CLAMS_MEMORY_PROMOTE</code>). Recall feeds every task's
          context capsule from them.
        </p>
        <p className="mt-2 text-xs">
          See{' '}
          <a
            href="/docs/workflow-memory.md"
            className="text-sky-700 hover:underline dark:text-sky-300"
          >
            docs/workflow-memory.md
          </a>
          .
        </p>
        <button
          type="button"
          onClick={onRefresh}
          className="mt-3 rounded-md border border-slate-300 px-3 py-1.5 text-xs font-medium text-slate-600 hover:bg-slate-100 dark:border-slate-600 dark:text-slate-300 dark:hover:bg-slate-800"
        >
          Refresh
        </button>
      </Empty>
    </Card>
  );
}

function AllReleased({
  project,
  onRestored,
}: {
  project: string;
  onRestored: () => void;
}) {
  const [plan, setPlan] = useState<number[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);

  async function previewRestoreAll() {
    setBusy(true);
    setError(null);
    try {
      const res = await api.memoryList({
        project,
        include_released: true,
        limit: 500,
      });
      setPlan(res.memories.filter((m) => isReleased(m)).map((m) => m.id));
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  }

  async function restoreAll() {
    if (!plan || busy) return;
    setBusy(true);
    setError(null);
    try {
      for (const id of plan) await api.memoryRestore(id);
      setPlan(null);
      onRestored();
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card>
      <Empty>
        <p className="font-medium text-slate-500 dark:text-slate-400">
          All memories here are released.
        </p>
        <p className="mx-auto mt-2 max-w-md">
          Released rows are tombstones: hidden from recall but restorable —
          nothing is lost until a compact <code>purge_tombstones</code> run.
        </p>
        {error ? <ErrorNote error={error} /> : null}
        <div className="mt-3 flex items-center justify-center gap-2">
          <button
            type="button"
            onClick={() => void previewRestoreAll()}
            disabled={busy}
            className="rounded-md border border-slate-300 px-3 py-1.5 text-xs font-medium text-slate-600 hover:bg-slate-100 disabled:opacity-50 dark:border-slate-600 dark:text-slate-300 dark:hover:bg-slate-800"
          >
            Preview restore all
          </button>
          {plan !== null ? (
            <>
              <span className="text-xs text-slate-500 dark:text-slate-400">
                {plan.length} released memories will be restored
              </span>
              <button
                type="button"
                onClick={() => void restoreAll()}
                disabled={busy || plan.length === 0}
                className="rounded-md bg-emerald-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-emerald-700 disabled:opacity-50"
              >
                Restore all ({plan.length})
              </button>
            </>
          ) : null}
        </div>
      </Empty>
    </Card>
  );
}

/* ------------------------------------------------------------- main view */

export function MemoryView() {
  const qc = useQueryClient();
  const [project, setProject] = useState<string>('*');
  const [searchInput, setSearchInput] = useState('');
  const [q, setQ] = useState('');
  const [kind, setKind] = useState('');
  const [showReleased, setShowReleased] = useState(false);
  const [sort, setSort] = useState<SortId>('confidence');
  const [selected, setSelected] = useState<Set<number>>(new Set());
  const [expanded, setExpanded] = useState<Set<number>>(new Set());
  const [compactOpen, setCompactOpen] = useState(false);
  const [releasePlan, setReleasePlan] = useState<{ ids: number[]; tokens: number } | null>(null);
  const [lastCompaction, setLastCompaction] = useState<CompactionInfo | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const debounceRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  // Debounced search: the toolbar input never hits the API per keystroke.
  useEffect(() => {
    if (debounceRef.current) clearTimeout(debounceRef.current);
    debounceRef.current = setTimeout(() => setQ(searchInput.trim()), SEARCH_DEBOUNCE_MS);
    return () => {
      if (debounceRef.current) clearTimeout(debounceRef.current);
    };
  }, [searchInput]);

  const statsQ = useQuery({
    queryKey: ['memory', 'stats'],
    queryFn: api.memoryStats,
    refetchInterval: 30000,
  });
  const projectsQ = useQuery({
    queryKey: ['memory', 'projects'],
    queryFn: api.memoryProjects,
  });
  const listQ = useQuery({
    queryKey: ['memory', 'list', project, kind, q, showReleased, sort],
    queryFn: () =>
      api.memoryList({
        project,
        kind: kind || undefined,
        q: q || undefined,
        include_released: showReleased,
        sort,
        limit: 500,
      }),
  });

  // SSE: subscribe to the existing events stream and refresh on scope=memory
  // events, so a CLI-side prune or another operator's compact updates this UI.
  useEffect(() => {
    let es: EventSource | null = null;
    const token = getToken();
    try {
      es = new EventSource(
        token ? `/api/v1/events?token=${encodeURIComponent(token)}` : '/api/v1/events',
      );
    } catch {
      return;
    }
    const onMessage: EventListener = (ev) => {
      let payload: { scope?: string; message?: string; ts?: string; data?: Record<string, unknown> } | null = null;
      try {
        payload = JSON.parse((ev as MessageEvent).data);
      } catch {
        return;
      }
      if (!payload || payload.scope !== 'memory') return;
      if (payload.message === 'memory_compacted') {
        const data = payload.data ?? {};
        const perOp = (data.per_op ?? {}) as Record<string, number>;
        setLastCompaction({
          ts: payload.ts ?? null,
          ops: (data.ops as string[]) ?? [],
          pruned: Object.values(perOp).reduce((a, b) => a + Number(b || 0), 0),
        });
      }
      void qc.invalidateQueries({ queryKey: ['memory'] });
    };
    es.onmessage = onMessage;
    return () => es?.close();
  }, [qc]);

  const rows = useMemo(() => listQ.data?.memories ?? [], [listQ.data]);
  const liveRows = useMemo(() => rows.filter((r) => !isReleased(r)), [rows]);
  const ids = useMemo(() => liveRows.map((r) => r.id), [liveRows]);
  const selectedIds = useMemo(() => ids.filter((id) => selected.has(id)), [ids, selected]);
  const allChecked = ids.length > 0 && selectedIds.length === ids.length;

  const scopeStat = useMemo(() => {
    const data = projectsQ.data;
    if (!data) return null;
    if (project === '*') return data.total;
    return data.projects.find((p) => p.project_key === project) ?? { live: 0, tombstoned: 0 };
  }, [projectsQ.data, project]);

  function toggleCheck(id: number, next: boolean) {
    setSelected((prev) => {
      const copy = new Set(prev);
      if (next) copy.add(id);
      else copy.delete(id);
      return copy;
    });
  }

  function toggleAll(next: boolean) {
    setSelected(next ? new Set(ids) : new Set());
  }

  function toggleExpand(id: number) {
    setExpanded((prev) => {
      const copy = new Set(prev);
      if (copy.has(id)) copy.delete(id);
      else copy.add(id);
      return copy;
    });
  }

  async function refresh() {
    await qc.invalidateQueries({ queryKey: ['memory'] });
  }

  async function togglePin(row: MemoryRow) {
    setBusy(true);
    setError(null);
    try {
      if (isPinned(row)) await api.memoryUnpin(row.id);
      else await api.memoryPin(row.id);
      await refresh();
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  }

  async function restoreRow(row: MemoryRow) {
    setBusy(true);
    setError(null);
    try {
      await api.memoryRestore(row.id);
      await refresh();
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  }

  /** Release is dry-run-first: preview the plan, then confirm the write. */
  async function previewRelease() {
    if (busy || selectedIds.length === 0) return;
    setBusy(true);
    setError(null);
    try {
      const res = await api.memoryRelease({ ids: selectedIds, dry_run: true });
      setReleasePlan({ ids: res.released, tokens: res.tokens ?? 0 });
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  }

  async function confirmRelease() {
    if (busy || !releasePlan) return;
    setBusy(true);
    setError(null);
    try {
      await api.memoryRelease({ ids: releasePlan.ids, dry_run: false });
      setReleasePlan(null);
      setSelected(new Set());
      await refresh();
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  }

  async function pinSelected() {
    if (busy || selectedIds.length === 0) return;
    setBusy(true);
    setError(null);
    try {
      for (const id of selectedIds) await api.memoryPin(id);
      await refresh();
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  }

  function onCompactApplied(res: MemoryCompactResponse) {
    const perOp = Object.values(res.ids ?? {}).reduce((a, ids) => a + ids.length, 0);
    setLastCompaction({ ts: null, ops: res.ops ?? [], pruned: perOp });
    void refresh();
  }

  if (statsQ.isLoading || listQ.isLoading) return <Loading label="Loading memory…" />;
  if (statsQ.error) return <ErrorNote error={statsQ.error} />;
  if (listQ.error) return <ErrorNote error={listQ.error} />;

  const stats = statsQ.data;
  const noMemoriesAtAll = (stats?.totals.rows ?? 0) === 0;
  const allReleased =
    !noMemoriesAtAll &&
    rows.length === 0 &&
    (scopeStat?.tombstoned ?? 0) > 0 &&
    (scopeStat?.live ?? 0) === 0;

  const btn =
    'rounded-md border border-slate-300 px-3 py-1.5 text-sm font-medium hover:bg-slate-100 disabled:cursor-not-allowed disabled:opacity-50 dark:border-slate-600 dark:hover:bg-slate-800';

  return (
    <div className="space-y-3">
      <Card className="p-4">
        <InfoPanel
          title="Memory"
          description="Durable facts promoted across sessions by finished workflows. Recall feeds them into every task's context capsule; released rows are tombstones, restorable until purged."
        />
        <div className="flex flex-wrap items-baseline justify-between gap-2 pr-10">
          <h2 className="text-sm font-semibold text-slate-700 dark:text-slate-200">Memory</h2>
          <span className="text-xs text-slate-500 dark:text-slate-400">
            provider: {stats?.mirror?.provider ?? 'builtin'}
          </span>
        </div>
        <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
          Durable facts promoted across sessions. Recall feeds every task's
          context capsule.
        </p>
      </Card>

      <StatsStrip stats={stats} lastCompaction={lastCompaction} />

      <ProjectChips
        project={project}
        onSelect={(p) => {
          setProject(p);
          setSelected(new Set());
        }}
        data={projectsQ.data}
      />

      <Card className="p-3">
        <div className="flex flex-wrap items-center gap-2">
          <input
            type="search"
            value={searchInput}
            onChange={(e) => setSearchInput(e.target.value)}
            placeholder="Search key / value…"
            aria-label="Search memories"
            className="w-56 rounded-md border border-slate-300 px-2.5 py-1.5 text-sm dark:border-slate-600 dark:bg-slate-800"
          />
          <select
            value={kind}
            onChange={(e) => setKind(e.target.value)}
            aria-label="Filter by kind"
            className="rounded-md border border-slate-300 px-2 py-1.5 text-sm dark:border-slate-600 dark:bg-slate-800"
          >
            <option value="">All kinds</option>
            {KIND_OPTIONS.map((k) => (
              <option key={k} value={k}>
                {k}
              </option>
            ))}
          </select>
          <label className="flex items-center gap-1.5 text-xs text-slate-500 dark:text-slate-400">
            <input
              type="checkbox"
              className="h-4 w-4 accent-emerald-600"
              checked={showReleased}
              onChange={(e) => setShowReleased(e.target.checked)}
            />
            show released
          </label>
          <select
            value={sort}
            onChange={(e) => setSort(e.target.value as SortId)}
            aria-label="Sort memories"
            className="rounded-md border border-slate-300 px-2 py-1.5 text-sm dark:border-slate-600 dark:bg-slate-800"
          >
            {SORT_OPTIONS.map((s) => (
              <option key={s.id} value={s.id}>
                {s.label}
              </option>
            ))}
          </select>
          <label className="ml-auto flex items-center gap-1.5 text-xs text-slate-500 dark:text-slate-400">
            <input
              type="checkbox"
              className="h-4 w-4 accent-emerald-600"
              checked={allChecked}
              onChange={(e) => toggleAll(e.target.checked)}
            />
            Select ({selectedIds.length}/{ids.length})
          </label>
          <button type="button" onClick={() => void pinSelected()} disabled={selectedIds.length === 0 || busy} className={btn}>
            Pin
          </button>
          <button type="button" onClick={() => void previewRelease()} disabled={selectedIds.length === 0 || busy} className={btn}>
            Release
          </button>
          <button type="button" onClick={() => setCompactOpen(true)} className={btn}>
            Compact…
          </button>
        </div>

        {releasePlan ? (
          <div className="mt-2 flex items-center gap-2 rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-sm dark:border-amber-700 dark:bg-amber-950/40">
            Release {releasePlan.ids.length} memories (~{fmtTokens(releasePlan.tokens)} tokens)?
            <button type="button" onClick={() => void confirmRelease()} disabled={busy} className={`${btn} bg-rose-600 text-white hover:bg-rose-700`}>
              Confirm release
            </button>
            <button type="button" onClick={() => setReleasePlan(null)} className={btn}>
              Cancel
            </button>
          </div>
        ) : null}
        {error ? <ErrorNote error={error} /> : null}
      </Card>

      {noMemoriesAtAll ? (
        <NoMemoriesYet onRefresh={() => void refresh()} />
      ) : allReleased ? (
        <AllReleased project={project} onRestored={() => void refresh()} />
      ) : (
        <Card className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="text-left text-xs uppercase tracking-wide text-slate-500 dark:text-slate-400">
                <th className="py-2 pl-3 pr-1" />
                <th className="py-2 pr-2">Kind</th>
                <th className="py-2 pr-2">Memory</th>
                <th className="py-2 pr-2">Confidence</th>
                <th className="py-2 pr-2 text-right">Tokens</th>
                <th className="py-2 pr-2 text-right">Untouched</th>
                <th className="py-2 pr-3 text-right">Pin</th>
              </tr>
            </thead>
            <tbody>
              {rows.length === 0 ? (
                <tr>
                  <td colSpan={7}>
                    <Empty>No memories match the current filters.</Empty>
                  </td>
                </tr>
              ) : (
                rows.map((row) => (
                  <MemoryRowView
                    key={row.id}
                    row={row}
                    checked={selected.has(row.id)}
                    expanded={expanded.has(row.id)}
                    onToggleCheck={toggleCheck}
                    onToggleExpand={toggleExpand}
                    onTogglePin={(r) => void togglePin(r)}
                    onRestore={(r) => void restoreRow(r)}
                    busy={busy}
                  />
                ))
              )}
            </tbody>
          </table>
        </Card>
      )}

      <p className="px-1 text-xs text-slate-400 dark:text-slate-500">
        Released rows are tombstones: hidden from recall, restorable, and a
        re-promotion of the same key revives them. Hard purge happens only via
        compact → purge_tombstones (30d).
      </p>

      {compactOpen ? (
        <CompactModal
          project={project}
          onClose={() => setCompactOpen(false)}
          onApplied={onCompactApplied}
        />
      ) : null}
    </div>
  );
}

export default MemoryView;
