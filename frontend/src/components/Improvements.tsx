import { useMemo, useState } from 'react';
import { useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query';
import { api, ApiError } from '../api';
import type {
  ImprovementAction,
  ImprovementAnalysis,
  ImprovementDecision,
  ImprovementItem,
  ImprovementLearning,
  ImprovementProject,
  ImprovementProposal,
} from '../types';
import { Badge, Card, Empty, ErrorNote, Loading, shortId, timeAgo } from './ui';
import { InfoPanel } from './InfoPanel';

/** Proposal target -> the human name the section shows. */
const TARGET_LABEL: Record<string, string> = { clams: 'Clams', claudio: 'Claudio' };

/** The projects a learning action can target, spelled as the API expects. */
const PROJECTS: ImprovementProject[] = ['Claudio', 'Clams'];

function targetLabel(target: string | undefined): string {
  if (!target) return '—';
  return TARGET_LABEL[target.toLowerCase()] ?? target;
}

/** enhancement / bugfix -> a badge-ish class (Bugfix reads as a defect). */
function kindClass(kind: string | undefined): string {
  return String(kind ?? '')
    .toLowerCase()
    .includes('bug')
    ? 'border-rose-300 bg-rose-50 text-rose-700 dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-300'
    : 'border-sky-300 bg-sky-50 text-sky-700 dark:border-sky-800 dark:bg-sky-950/40 dark:text-sky-300';
}

/**
 * The listing merges two item shapes: queued proposals (``title``/``kind``)
 * and synced Claudio learnings (``text``/``source``). Discriminate on the
 * learning's ``text`` field — never assume proposal fields exist on every
 * item: reading ``kind.toLowerCase()`` on a learning crashed the render and
 * blanked the whole page.
 */
function isLearning(item: ImprovementItem): item is ImprovementLearning {
  return (
    typeof (item as ImprovementLearning).text === 'string' &&
    (item as ImprovementProposal).title === undefined
  );
}

function isProposal(item: ImprovementItem): item is ImprovementProposal {
  return !isLearning(item);
}

/**
 * A 409 is the server's authoritative "an analysis pass holds the queue"
 * refusal: refresh the status query immediately so the lock banner and the
 * disabled controls appear at once, instead of letting the operator click
 * into repeated 409s until the next poll lands.
 */
function refreshLockOn409(qc: QueryClient, e: unknown): void {
  if (e instanceof ApiError && e.status === 409) {
    void qc.invalidateQueries({ queryKey: ['improvement-analysis-status'] });
  }
}

function ProposalRow({
  proposal,
  checked,
  onToggle,
  onOpenWorkflow,
  locked,
}: {
  proposal: ImprovementProposal;
  checked: boolean;
  onToggle: (id: number, next: boolean) => void;
  onOpenWorkflow?: (workflowId: string) => void;
  /** An analysis pass is running: the queue is locked for editing. */
  locked: boolean;
}) {
  const id = Number(proposal.id);
  const workflowId = proposal.workflow_id ?? '';

  return (
    <Card className="p-4">
      <InfoPanel
        title="Proposal"
        description="One self-improvement proposal. Select it and use Accept or Refuse in the header: accepting files a GitHub backlog issue, refusing deletes it."
      />
      <label className={`flex items-start gap-3 pr-8${locked ? '' : ' cursor-pointer'}`}>
        <input
          type="checkbox"
          className="mt-1 h-4 w-4 shrink-0 accent-emerald-600 disabled:cursor-not-allowed"
          checked={checked}
          disabled={locked}
          onChange={(e) => onToggle(id, e.target.checked)}
          aria-label={`Select proposal ${id}: ${proposal.title}`}
        />
        <span className="min-w-0 flex-1">
          <span className="flex flex-wrap items-center gap-2">
            <span className="text-sm font-semibold text-slate-800 dark:text-slate-100">
              {proposal.title}
            </span>
            <span
              className={`rounded-full border px-2 py-0.5 text-xs font-medium ${kindClass(
                proposal.kind,
              )}`}
            >
              {proposal.kind || 'unknown'}
            </span>
            <Badge status={proposal.status} />
          </span>

          <span className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-slate-500 dark:text-slate-400">
            <span>
              target{' '}
              <strong className="text-slate-700 dark:text-slate-200">{targetLabel(proposal.target)}</strong>
            </span>
            <span>
              source{' '}
              <span className="font-mono">{proposal.source || '—'}</span>
            </span>
            {workflowId ? (
              onOpenWorkflow ? (
                <button
                  onClick={(e) => {
                    e.preventDefault();
                    onOpenWorkflow(workflowId);
                  }}
                  className="font-mono text-sky-700 hover:underline dark:text-sky-300"
                >
                  workflow {shortId(workflowId, 10)}
                </button>
              ) : (
                <span className="font-mono">workflow {shortId(workflowId, 10)}</span>
              )
            ) : null}
            <span>proposed {timeAgo(proposal.created_at)}</span>
          </span>

          {proposal.detail ? (
            <span className="mt-2 block whitespace-pre-wrap text-sm text-slate-600 dark:text-slate-300">
              {proposal.detail}
            </span>
          ) : null}
        </span>
      </label>
    </Card>
  );
}

/**
 * One synced Claudio learning with its two actions: create a skill or create
 * an issue in the selected project. The server only flips the learning to
 * done once the artifact exists, so a success removes the row from the
 * pending listing (we invalidate the query); a failure keeps it pending and
 * shows the error inline.
 */
function LearningRow({
  learning,
  checked,
  onToggle,
  locked,
}: {
  learning: ImprovementLearning;
  checked: boolean;
  onToggle: (id: number, next: boolean) => void;
  /** An analysis pass is running: the queue is locked for editing. */
  locked: boolean;
}) {
  const qc = useQueryClient();
  const [project, setProject] = useState<ImprovementProject>('Claudio');
  const [busy, setBusy] = useState<ImprovementAction | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [done, setDone] = useState(false);

  const id = Number(learning.id);

  async function act(action: ImprovementAction) {
    if (busy || locked) return;
    setBusy(action);
    setError(null);
    try {
      await api.improvementAction(id, action, project);
      setDone(true);
      await qc.invalidateQueries({ queryKey: ['improvements'] });
    } catch (e) {
      refreshLockOn409(qc, e);
      setError(e);
    } finally {
      setBusy(null);
    }
  }

  const btn =
    'rounded-md px-3 py-1.5 text-sm font-medium text-white disabled:cursor-not-allowed disabled:opacity-50';

  return (
    <Card className="p-4">
      <InfoPanel
        title="Claudio learning"
        description="A learning recorded by the Claudio Executor or Planner. Create a skill from it, or file it as an issue in the target project; the learning is marked done only once the artifact exists."
      />
      <div className="flex flex-wrap items-start justify-between gap-3 pr-8">
        <input
          type="checkbox"
          className="mt-1 h-4 w-4 shrink-0 accent-emerald-600 disabled:cursor-not-allowed"
          checked={checked}
          disabled={locked}
          onChange={(e) => onToggle(id, e.target.checked)}
          aria-label={`Select learning ${id}`}
        />
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="rounded-full border border-slate-300 bg-slate-100 px-2 py-0.5 text-xs font-medium text-slate-700 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-200">
              {learning.source || 'claudio'}
            </span>
            {done ? <Badge status="done" /> : <Badge status={learning.status || 'pending'} />}
            <span className="text-xs text-slate-500 dark:text-slate-400">
              learned {timeAgo(learning.created_at)}
            </span>
          </div>
          <p className="mt-2 whitespace-pre-wrap text-sm text-slate-700 dark:text-slate-200">
            {learning.text}
          </p>
        </div>

        {!done && (
          <div className="flex shrink-0 flex-wrap items-center gap-2">
            <label className="flex items-center gap-1.5 text-xs text-slate-500 dark:text-slate-400">
              project{' '}
              <select
                value={project}
                disabled={locked}
                onChange={(e) => setProject(e.target.value as ImprovementProject)}
                className="rounded-md border border-slate-300 bg-white px-2 py-1 text-xs text-slate-700 disabled:cursor-not-allowed disabled:opacity-50 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-200"
              >
                {PROJECTS.map((p) => (
                  <option key={p} value={p}>
                    {p}
                  </option>
                ))}
              </select>
            </label>
            <button
              onClick={() => void act('create_skill')}
              disabled={busy !== null || locked}
              title={locked ? 'Locked while an analysis pass is running' : undefined}
              className={`${btn} bg-emerald-600 hover:bg-emerald-700`}
            >
              {busy === 'create_skill' ? 'Creating…' : 'Create skill'}
            </button>
            <button
              onClick={() => void act('create_issue')}
              disabled={busy !== null || locked}
              title={locked ? 'Locked while an analysis pass is running' : undefined}
              className={`${btn} bg-sky-600 hover:bg-sky-700`}
            >
              {busy === 'create_issue' ? 'Creating…' : 'Create issue'}
            </button>
          </div>
        )}
      </div>
      {error ? <ErrorNote error={error} /> : null}
    </Card>
  );
}

export function ImprovementsView({
  onOpenWorkflow,
}: {
  onOpenWorkflow?: (workflowId: string) => void;
}) {
  const qc = useQueryClient();
  const [checkedIds, setCheckedIds] = useState<Set<number>>(new Set());
  const [checkedLearningIds, setCheckedLearningIds] = useState<Set<number>>(new Set());
  const [bulkProject, setBulkProject] = useState<ImprovementProject>('Claudio');
  const [busy, setBusy] = useState<ImprovementDecision | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [analyzing, setAnalyzing] = useState(false);
  const [analysis, setAnalysis] = useState<ImprovementAnalysis | null>(null);
  const [analysisError, setAnalysisError] = useState<unknown>(null);

  const { data, error: listError, isLoading } = useQuery({
    queryKey: ['improvements'],
    queryFn: () => api.improvements('pending'),
    refetchInterval: 30000,
  });

  // The server holds an exclusive lock while an analysis pass rewrites the
  // queue; decisions and actions are refused with 409 until it finishes.
  // Polling the status (instead of only tracking the local click) keeps the
  // edit lock honest across page reloads and a second browser tab.
  const { data: statusData } = useQuery({
    queryKey: ['improvement-analysis-status'],
    queryFn: () => api.improvementAnalysisStatus(),
    refetchInterval: 5000,
  });
  const locked = analyzing || Boolean(statusData?.running);

  const items = useMemo<ImprovementItem[]>(() => data ?? [], [data]);
  const proposals = useMemo(() => items.filter(isProposal), [items]);
  const learnings = useMemo(() => items.filter(isLearning), [items]);

  // Selection spans both kinds. Accept/refuse mean: proposals -> the decision
  // queue (file an issue / delete); learnings -> create an issue in the
  // chosen project (accept) or dismiss without an artifact (refuse).
  const ids = useMemo(() => proposals.map((p) => Number(p.id)), [proposals]);
  const learningIds = useMemo(() => learnings.map((l) => Number(l.id)), [learnings]);
  const selected = ids.filter((id) => checkedIds.has(id));
  const selectedLearnings = learningIds.filter((id) => checkedLearningIds.has(id));
  const selectedCount = selected.length + selectedLearnings.length;
  const totalCount = ids.length + learningIds.length;
  const allChecked = totalCount > 0 && selectedCount === totalCount;

  function toggle(id: number, next: boolean) {
    setCheckedIds((prev) => {
      const copy = new Set(prev);
      if (next) copy.add(id);
      else copy.delete(id);
      return copy;
    });
  }

  function toggleLearning(id: number, next: boolean) {
    setCheckedLearningIds((prev) => {
      const copy = new Set(prev);
      if (next) copy.add(id);
      else copy.delete(id);
      return copy;
    });
  }

  function toggleAll(next: boolean) {
    setCheckedIds(next ? new Set(ids) : new Set());
    setCheckedLearningIds(next ? new Set(learningIds) : new Set());
  }

  /** Send the checked ids to POST /api/improvements/decisions, then refresh. */
  /**
   * Bulk accept/refuse over the selection. Proposals go through the decision
   * queue (accept files a GitHub issue, refuse deletes). Learnings map onto
   * the action endpoint: accept creates an issue in ``bulkProject``, refuse
   * dismisses without an artifact. Per-item failures are collected so one bad
   * id never blocks the rest; successes always leave the selection.
   */
  async function decide(decision: ImprovementDecision) {
    if (busy || locked || selectedCount === 0) return;
    setBusy(decision);
    setError(null);
    const failures: string[] = [];
    try {
      if (selected.length > 0) {
        try {
          await api.improvementDecisions(selected, decision);
        } catch (e) {
          refreshLockOn409(qc, e);
          failures.push(`proposals: ${String((e as Error)?.message ?? e)}`);
        }
      }
      for (const id of selectedLearnings) {
        try {
          await api.improvementAction(
            id,
            decision === 'accept' ? 'create_issue' : 'dismiss',
            decision === 'accept' ? bulkProject : undefined,
          );
        } catch (e) {
          failures.push(`learning ${id}: ${String((e as Error)?.message ?? e)}`);
        }
      }
      setCheckedIds(new Set());
      setCheckedLearningIds(new Set());
      await qc.invalidateQueries({ queryKey: ['improvements'] });
      if (failures.length > 0) {
        setError(new Error(
          `${decision}: ${selectedCount - failures.length}/${selectedCount} ok — ` +
          failures.join('; ')));
      }
    } finally {
      setBusy(null);
    }
  }

  /**
   * Run one incremental analysis pass over the queue (the Analysis button the
   * server-rendered /improvements/ui page exposes): consolidates exact
   * duplicates and related improvements, then refreshes the listing so the
   * compacted view shows through. The pass is idempotent — an unchanged
   * queue yields zero new consolidations.
   */
  async function analyze() {
    if (locked) return;
    setAnalyzing(true);
    setAnalysisError(null);
    try {
      const result = await api.improvementAnalyze();
      setAnalysis(result);
      await qc.invalidateQueries({ queryKey: ['improvements'] });
    } catch (e) {
      setAnalysisError(e);
    } finally {
      setAnalyzing(false);
      // reflect the released lock immediately instead of after the next poll
      void qc.invalidateQueries({ queryKey: ['improvement-analysis-status'] });
    }
  }

  if (isLoading) return <Loading label="Loading improvements…" />;
  if (listError) return <ErrorNote error={listError} />;

  const btn =
    'rounded-md px-3 py-1.5 text-sm font-medium text-white disabled:cursor-not-allowed disabled:opacity-50';

  return (
    <div className="space-y-3">
      <Card className="p-4">
        <InfoPanel
          title="Self-improvement"
          description="Proposals from the postmortem loop and learnings synced from the Claudio agents. Select any of them: Accept files a GitHub issue (proposals in their target, learnings in the chosen project); Refuse deletes a proposal or dismisses a learning. Analyze runs the consolidation passes over the queue: duplicates and related rows fold into successors, then the planner agent understands each surviving proposal and relates them — similar rows merge, a subsuming row absorbs what it already covers, and conflicting rows are flagged for you instead of merged. The queue is locked for editing while an analysis runs, so decisions cannot race the passes. Absorbed rows leave the pending list; their merge lineage stays auditable."
        />
        <div className="flex flex-wrap items-center justify-between gap-3 pr-10">
          <div>
            <h2 className="text-sm font-semibold text-slate-700 dark:text-slate-200">
              Self-improvement
            </h2>
            <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
              Proposals from the postmortem + feedback loop and learnings
              synced from the Claudio agents. Accept files a GitHub issue;
              refuse deletes the proposal or dismisses the learning.
            </p>
          </div>

          <div className="flex items-center gap-2">
            <label className="mr-1 flex items-center gap-1.5 text-xs text-slate-500 dark:text-slate-400">
              <input
                type="checkbox"
                className="h-4 w-4 accent-emerald-600 disabled:cursor-not-allowed"
                checked={allChecked}
                disabled={locked}
                onChange={(e) => toggleAll(e.target.checked)}
              />
              select all ({selectedCount}/{totalCount})
            </label>
            {selectedLearnings.length > 0 && (
              <label className="flex items-center gap-1.5 text-xs text-slate-500 dark:text-slate-400">
                accept into{' '}
                <select
                  value={bulkProject}
                  disabled={locked}
                  onChange={(e) => setBulkProject(e.target.value as ImprovementProject)}
                  className="rounded-md border border-slate-300 bg-white px-2 py-1 text-xs text-slate-700 disabled:cursor-not-allowed disabled:opacity-50 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-200"
                >
                  {PROJECTS.map((p) => (
                    <option key={p} value={p}>
                      {p}
                    </option>
                  ))}
                </select>
              </label>
            )}
            <button
              onClick={() => void decide('accept')}
              disabled={selectedCount === 0 || busy !== null || locked}
              title={locked ? 'Locked while an analysis pass is running' : undefined}
              className={`${btn} bg-emerald-600 hover:bg-emerald-700`}
            >
              {busy === 'accept' ? 'Accepting…' : `Accept (${selectedCount})`}
            </button>
            <button
              onClick={() => void decide('refuse')}
              disabled={selectedCount === 0 || busy !== null || locked}
              title={locked ? 'Locked while an analysis pass is running' : undefined}
              className={`${btn} bg-rose-600 hover:bg-rose-700`}
            >
              {busy === 'refuse' ? 'Refusing…' : `Refuse (${selectedCount})`}
            </button>
            <button
              onClick={() => void analyze()}
              disabled={locked}
              title="Run the analysis passes: deterministic compaction of duplicates/related rows, then planner-driven semantic consolidation of the survivors"
              className={`${btn} bg-violet-600 hover:bg-violet-700`}
            >
              {analyzing ? 'Analyzing…' : 'Analyze'}
            </button>
          </div>
        </div>
        {locked ? (
          <>
            <style>{`@keyframes analyze-gif-spin { to { transform: rotate(360deg); } } .analyze-gif-spin { animation: analyze-gif-spin 1s linear infinite; }`}</style>
            <p className="mt-3 flex items-center gap-2 rounded-md border border-violet-300 bg-violet-50 px-3 py-2 text-xs text-violet-800 dark:border-violet-800 dark:bg-violet-950/40 dark:text-violet-300">
              <img
                src="/spinner.gif"
                alt=""
                aria-hidden="true"
                className="analyze-gif-spin h-4 w-4 shrink-0"
              />
              <span>
                Analysis in progress — the queue is locked for editing until it
                completes, so decisions cannot race the consolidation passes.
              </span>
            </p>
          </>
        ) : null}
        {error ? <ErrorNote error={error} /> : null}
      </Card>

      {analysis ? (
        <Card className="p-4">
          <div className="flex items-start justify-between gap-3">
            <p className="text-sm text-slate-700 dark:text-slate-200">
              <span className="font-semibold">Analysis complete.</span>{' '}
              {analysis.selected.length} of {analysis.scanned} scanned
              improvement(s) analyzed this pass ({analysis.skipped} unchanged
              since the last one): {analysis.merges} related row(s) merged,{' '}
              {analysis.duplicates} duplicate row(s) absorbed — the queue now
              holds {analysis.improvements.length} consolidated improvement(s).
              {analysis.queue_compaction
                ? ` Queue compaction: ${analysis.queue_compaction.compacted} group(s) folded into successors, ${analysis.queue_compaction.absorbed} row(s) absorbed.`
                : ''}
              {analysis.consolidation
                ? ` Planner consolidation: ${analysis.consolidation.applied.length} semantic group(s) merged${
                    analysis.consolidation.subsumptions
                      ? `, ${analysis.consolidation.subsumptions} by subsumption`
                      : ''
                  }, ${analysis.consolidation.absorbed} proposal(s) absorbed.`
                : ''}
            </p>
            <button
              onClick={() => setAnalysis(null)}
              aria-label="Dismiss analysis summary"
              className="shrink-0 rounded-md px-2 py-0.5 text-xs text-slate-400 hover:bg-slate-100 hover:text-slate-600 dark:hover:bg-slate-800 dark:hover:text-slate-300"
            >
              Dismiss
            </button>
          </div>
          {analysis.consolidation?.conflicts && analysis.consolidation.conflicts.length > 0 ? (
            <div className="mt-2 rounded-md border border-amber-300 bg-amber-50 px-3 py-2 dark:border-amber-800 dark:bg-amber-950/40">
              <p className="text-xs font-semibold text-amber-800 dark:text-amber-300">
                {analysis.consolidation.conflicts.length} conflicting proposal
                group(s) — these were NOT merged; one excludes the other, so
                decide between them:
              </p>
              <ul className="mt-1 list-disc space-y-0.5 pl-5 text-xs text-amber-800 dark:text-amber-300">
                {analysis.consolidation.conflicts.map((c, i) => (
                  <li key={i}>
                    <span className="font-mono">#{c.member_ids.join(', #')}</span>
                    {c.why ? ` — ${c.why}` : ''}
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
          {analysis.consolidation?.understanding &&
          analysis.consolidation.understanding.length > 0 ? (
            <details className="mt-2">
              <summary className="cursor-pointer text-xs font-medium text-slate-500 dark:text-slate-400">
                What each proposal asks for ({analysis.consolidation.understanding.length})
              </summary>
              <ul className="mt-1 space-y-0.5 pl-1 text-xs text-slate-600 dark:text-slate-300">
                {analysis.consolidation.understanding.map((u) => (
                  <li key={u.id}>
                    <span className="font-mono">#{u.id}</span> {u.asks}
                  </li>
                ))}
              </ul>
            </details>
          ) : null}
          {analysis.warnings.length > 0 ? (
            <ul className="mt-2 list-disc space-y-0.5 pl-5 text-xs text-amber-700 dark:text-amber-300">
              {analysis.warnings.map((w, i) => (
                <li key={i}>{w}</li>
              ))}
            </ul>
          ) : null}
        </Card>
      ) : null}
      {analysisError ? <ErrorNote error={analysisError} /> : null}

      {proposals.length === 0 && learnings.length === 0 ? (
        <Card>
          <Empty>
            No pending improvements. Neither the self-improvement loop nor the
            Claudio agents have anything queued for review.
          </Empty>
        </Card>
      ) : null}

      {proposals.map((p) => (
        <ProposalRow
          key={`proposal-${String(p.id)}`}
          proposal={p}
          checked={checkedIds.has(Number(p.id))}
          onToggle={toggle}
          onOpenWorkflow={onOpenWorkflow}
          locked={locked}
        />
      ))}

      {learnings.length > 0 && (
        <div className="pt-1 text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
          Claudio learnings ({learnings.length})
        </div>
      )}
      {learnings.map((l) => (
        <LearningRow
          key={`learning-${String(l.id)}`}
          learning={l}
          checked={checkedLearningIds.has(Number(l.id))}
          onToggle={toggleLearning}
          locked={locked}
        />
      ))}
    </div>
  );
}

export default ImprovementsView;
