import { useEffect } from 'react';

/**
 * State-machine diagram of the workflow lifecycle.
 *
 * The status vocabulary is the one enforced by `WF_STATUSES` in
 * src/clams/db/repo_workflows.py: a workflow is created in `intake`, walks
 * intake → planning → running → review, and ends in one of the green
 * outcomes (done / needs_landing / landed) or a red one (failed / blocked /
 * paused / cancelled). `landed` is the strongest terminal state — the work
 * is proven on the base branch.
 *
 * The node/edge data below mirrors the planner/executor/commands code paths;
 * keep it in sync when transitions change (docs/workflow-statuses.md has the
 * file:line evidence for every edge).
 */

type NodeKind = 'start' | 'active' | 'green' | 'amber' | 'red' | 'terminal';

interface GraphNode {
  id: string;
  x: number; // center
  y: number;
  kind: NodeKind;
  caption: string;
}

interface GraphEdge {
  from: string;
  to: string;
  label: string;
  /** optional bezier bow height, positive bows one way */
  curve?: number;
  /** dashed for operator-initiated transitions */
  dashed?: boolean;
}

const NODE_W = 108;
const NODE_H = 40;

const NODES: GraphNode[] = [
  { id: 'intake', x: 70, y: 230, kind: 'start', caption: 'created' },
  { id: 'planning', x: 230, y: 230, kind: 'active', caption: 'planner working' },
  { id: 'running', x: 390, y: 230, kind: 'active', caption: 'tasks executing' },
  { id: 'review', x: 550, y: 230, kind: 'active', caption: 'gate checking' },
  { id: 'done', x: 720, y: 80, kind: 'green', caption: 'green · nothing produced' },
  { id: 'needs_landing', x: 720, y: 190, kind: 'amber', caption: 'green · not on main' },
  { id: 'landed', x: 890, y: 190, kind: 'green', caption: 'proven on base branch' },
  { id: 'failed', x: 720, y: 330, kind: 'red', caption: 'gate rejected / task failed' },
  { id: 'blocked', x: 550, y: 390, kind: 'red', caption: 'stranded / replans spent' },
  { id: 'cancelled', x: 390, y: 460, kind: 'terminal', caption: 'operator cancelled' },
  { id: 'paused', x: 230, y: 390, kind: 'terminal', caption: 'orchestrator-level flag' },
];

const EDGES: GraphEdge[] = [
  { from: 'intake', to: 'planning', label: 'plan requested' },
  { from: 'planning', to: 'running', label: 'plan accepted' },
  { from: 'running', to: 'review', label: 'all tasks terminal' },
  { from: 'review', to: 'done', label: 'nothing produced' },
  { from: 'review', to: 'needs_landing', label: 'changes, unmerged' },
  { from: 'review', to: 'landed', label: 'clean merge at completion', curve: 70 },
  { from: 'needs_landing', to: 'landed', label: 'landing follow-up ok' },
  { from: 'done', to: 'landed', label: 'operator integrate · legacy repair', dashed: true, curve: -36 },
  { from: 'done', to: 'needs_landing', label: 'operator integrate · conflict', dashed: true, curve: 18 },
  { from: 'review', to: 'failed', label: 'fix gate rejects' },
  { from: 'review', to: 'blocked', label: 'stranded / replans spent' },
  { from: 'review', to: 'cancelled', label: 'all tasks cancelled' },
  { from: 'review', to: 'planning', label: 'replan', dashed: true, curve: -46 },
  { from: 'blocked', to: 'running', label: 'retry / promote', dashed: true, curve: 18 },
  { from: 'blocked', to: 'planning', label: 'recover / replan', dashed: true, curve: -30 },
  { from: 'failed', to: 'planning', label: 'recover / replan', dashed: true, curve: -60 },
  { from: 'running', to: 'cancelled', label: 'cancel', dashed: true, curve: 26 },
  { from: 'needs_landing', to: 'cancelled', label: 'cancel', dashed: true, curve: -36 },
];

const KIND_STYLE: Record<NodeKind, { fill: string; stroke: string; text: string }> = {
  start: { fill: '#f1f5f9', stroke: '#94a3b8', text: '#334155' },
  active: { fill: '#e0f2fe', stroke: '#0284c7', text: '#075985' },
  green: { fill: '#d1fae5', stroke: '#059669', text: '#065f46' },
  amber: { fill: '#fef3c7', stroke: '#d97706', text: '#92400e' },
  red: { fill: '#ffe4e6', stroke: '#e11d48', text: '#9f1239' },
  terminal: { fill: '#e2e8f0', stroke: '#64748b', text: '#334155' },
};

function nodeById(id: string): GraphNode {
  const n = NODES.find((x) => x.id === id);
  if (!n) throw new Error(`unknown node ${id}`);
  return n;
}

/** Anchor point on the node border for a ray from the node center toward (tx, ty). */
function borderPoint(n: GraphNode, tx: number, ty: number) {
  const dx = tx - n.x;
  const dy = ty - n.y;
  const hw = NODE_W / 2;
  const hh = NODE_H / 2;
  if (dx === 0 && dy === 0) return { x: n.x, y: n.y };
  const sx = dx === 0 ? Infinity : hw / Math.abs(dx);
  const sy = dy === 0 ? Infinity : hh / Math.abs(dy);
  const s = Math.min(sx, sy);
  return { x: n.x + dx * s, y: n.y + dy * s };
}

function EdgePath({ edge }: { edge: GraphEdge }) {
  const a = nodeById(edge.from);
  const b = nodeById(edge.to);
  const bow = edge.curve ?? 0;
  const mx = (a.x + b.x) / 2;
  const my = (a.y + b.y) / 2 - bow;
  // aim the anchors at the curve midpoint so arrows meet the border cleanly
  const p1 = borderPoint(a, mx, my);
  const p2 = borderPoint(b, mx, my);
  const d = `M ${p1.x} ${p1.y} Q ${mx} ${my} ${p2.x} ${p2.y}`;
  const lx = (p1.x + 2 * mx + p2.x) / 4;
  const ly = (p1.y + 2 * my + p2.y) / 4;
  return (
    <g>
      <path
        d={d}
        fill="none"
        stroke="currentColor"
        strokeWidth={1.4}
        strokeDasharray={edge.dashed ? '4 3' : undefined}
        markerEnd="url(#wf-arrow)"
        className="text-slate-400 dark:text-slate-500"
      />
      <text
        x={lx}
        y={ly}
        textAnchor="middle"
        className="fill-slate-500 dark:fill-slate-400"
        fontSize={9.5}
      >
        {edge.label}
      </text>
    </g>
  );
}

function NodeBox({ node }: { node: GraphNode }) {
  const s = KIND_STYLE[node.kind];
  return (
    <g>
      <rect
        x={node.x - NODE_W / 2}
        y={node.y - NODE_H / 2}
        width={NODE_W}
        height={NODE_H}
        rx={8}
        fill={s.fill}
        stroke={s.stroke}
        strokeWidth={1.5}
      />
      <text
        x={node.x}
        y={node.y - 3}
        textAnchor="middle"
        fontSize={12}
        fontWeight={600}
        fill={s.text}
      >
        {node.id}
      </text>
      <text x={node.x} y={node.y + 11} textAnchor="middle" fontSize={8.5} fill={s.text} opacity={0.75}>
        {node.caption}
      </text>
    </g>
  );
}

export function StatusGraph() {
  return (
    <svg
      viewBox="0 0 940 540"
      role="img"
      aria-label="Workflow status state machine"
      className="h-auto w-full"
    >
      <defs>
        <marker id="wf-arrow" viewBox="0 0 10 10" refX={9} refY={5} markerWidth={7} markerHeight={7} orient="auto-start-reverse">
          <path d="M 0 0 L 10 5 L 0 10 z" className="fill-slate-400 dark:fill-slate-500" />
        </marker>
      </defs>
      {EDGES.map((e, i) => (
        <EdgePath key={i} edge={e} />
      ))}
      {NODES.map((n) => (
        <NodeBox key={n.id} node={n} />
      ))}
      <text x={720} y={30} textAnchor="middle" fontSize={10} className="fill-slate-400 dark:fill-slate-500">
        green outcomes — all three are successes
      </text>
      <text x={60} y={510} fontSize={10} className="fill-slate-400 dark:fill-slate-500">
        solid = automatic (planner/executor) · dashed = operator command. Terminal states (done, landed, failed, cancelled) have no automatic exit.
      </text>
      <text x={60} y={526} fontSize={10} className="fill-slate-400 dark:fill-slate-500">
        done's dashed edges exist only to repair legacy done workflows whose work was actually on main; new green workflows with changes end in needs_landing/landed, never done.
      </text>
    </svg>
  );
}

/**
 * Full-screen modal wrapper for the status graph, matching the overlay
 * pattern of ActionConfirmDialog/AdhocModal.
 */
export function StatusGraphModal({ onClose }: { onClose: () => void }) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose]);
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
      <div className="absolute inset-0 bg-black/40" onClick={onClose} aria-hidden="true" />
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Workflow status graph"
        className="relative w-full max-w-4xl rounded-xl border border-slate-200 bg-white p-5 shadow-2xl dark:border-slate-800 dark:bg-slate-900"
      >
        <div className="mb-2 flex items-start justify-between gap-3">
          <div>
            <h2 className="text-base font-semibold text-slate-800 dark:text-slate-100">
              Workflow status lifecycle
            </h2>
            <p className="mt-0.5 text-xs text-slate-500 dark:text-slate-400">
              Active states occupy the pipeline; terminal states (done, landed, failed, cancelled) are finished.
              needs_landing is green but still active — its landing follow-up is pending until the work is proven on main.
            </p>
          </div>
          <button
            onClick={onClose}
            aria-label="Close"
            className="rounded-md px-2 py-1 text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-800"
          >
            ✕
          </button>
        </div>
        <StatusGraph />
      </div>
    </div>
  );
}

export default StatusGraph;
