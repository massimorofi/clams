import { useMemo, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { api } from '../api';
import { useCommand } from '../commands';
import { Markdown } from './Markdown';
import { ProjectsView } from './Projects';
import { Card, Empty, ErrorNote, Loading, SectionTitle, Spinner } from './ui';
import { InfoPanel } from './InfoPanel';
import type { PromptInfo } from '../types';

const inputCls =
  'w-full rounded-md border border-slate-300 bg-white px-3 py-2 font-mono text-sm ' +
  'text-slate-800 placeholder:text-slate-400 dark:border-slate-700 dark:bg-slate-800 ' +
  'dark:text-slate-100';

/** Keys whose value must never be rendered in clear text. */
const SECRET_KEY_RE = /(token|secret|password|passwd|api[_-]?key|apikey|auth|credential)/i;

function maskValue(v: string): string {
  if (!v) return '';
  if (v.length <= 8) return '•'.repeat(Math.max(4, v.length));
  return `${v.slice(0, 3)}${'•'.repeat(Math.min(24, v.length - 6))}${v.slice(-3)}`;
}

/* --------------------------------------------------------- line diff (LCS) */

export type DiffRow = { type: 'same' | 'add' | 'del'; text: string };

/** Line-by-line diff used by the "review before you apply" prompt view. */
export function diffLines(before: string, after: string): DiffRow[] {
  const a = before.split('\n');
  const b = after.split('\n');
  // Guard: the DP is O(n*m). Very large templates fall back to a whole-block
  // replace rather than freezing the tab.
  if (a.length * b.length > 4_000_000) {
    return [
      ...a.map((t) => ({ type: 'del', text: t }) as DiffRow),
      ...b.map((t) => ({ type: 'add', text: t }) as DiffRow),
    ];
  }
  const m = a.length;
  const n = b.length;
  const dp: number[][] = Array.from({ length: m + 1 }, () => new Array(n + 1).fill(0));
  for (let i = m - 1; i >= 0; i--) {
    for (let j = n - 1; j >= 0; j--) {
      dp[i][j] = a[i] === b[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
    }
  }
  const rows: DiffRow[] = [];
  let i = 0;
  let j = 0;
  while (i < m && j < n) {
    if (a[i] === b[j]) {
      rows.push({ type: 'same', text: a[i] });
      i++;
      j++;
    } else if (dp[i + 1][j] >= dp[i][j + 1]) {
      rows.push({ type: 'del', text: a[i] });
      i++;
    } else {
      rows.push({ type: 'add', text: b[j] });
      j++;
    }
  }
  while (i < m) rows.push({ type: 'del', text: a[i++] });
  while (j < n) rows.push({ type: 'add', text: b[j++] });
  return rows;
}

function PromptDiff({ before, after }: { before: string; after: string }) {
  const rows = useMemo(() => diffLines(before, after), [before, after]);
  const added = rows.filter((r) => r.type === 'add').length;
  const removed = rows.filter((r) => r.type === 'del').length;
  if (added === 0 && removed === 0) {
    return (
      <p className="rounded-md border border-slate-200 bg-slate-50 px-3 py-2 text-xs text-slate-500 dark:border-slate-700 dark:bg-slate-900/60 dark:text-slate-400">
        No changes yet — the template is identical to the one in effect.
      </p>
    );
  }
  return (
    <div className="overflow-hidden rounded-md border border-slate-200 dark:border-slate-700">
      <div className="flex items-center justify-between bg-slate-100 px-3 py-1.5 text-[11px] font-medium text-slate-600 dark:bg-slate-800 dark:text-slate-300">
        <span>Before / after — review before applying</span>
        <span>
          <span className="text-emerald-600 dark:text-emerald-400">+{added}</span>{' '}
          <span className="text-rose-600 dark:text-rose-400">−{removed}</span>
        </span>
      </div>
      <div className="max-h-80 overflow-auto bg-white font-mono text-[11px] leading-relaxed dark:bg-slate-950">
        {rows.map((r, idx) => (
          <div
            key={idx}
            className={
              r.type === 'add'
                ? 'whitespace-pre-wrap break-words bg-emerald-50 px-3 text-emerald-800 dark:bg-emerald-950/60 dark:text-emerald-300'
                : r.type === 'del'
                  ? 'whitespace-pre-wrap break-words bg-rose-50 px-3 text-rose-800 line-through decoration-rose-400/60 dark:bg-rose-950/60 dark:text-rose-300'
                  : 'whitespace-pre-wrap break-words px-3 text-slate-500 dark:text-slate-400'
            }
          >
            <span className="mr-2 select-none text-slate-400">
              {r.type === 'add' ? '+' : r.type === 'del' ? '−' : ' '}
            </span>
            {r.text || '\u00a0'}
          </div>
        ))}
      </div>
    </div>
  );
}

/* ------------------------------------------------------- tab: runtime */

function RuntimeSettingsTab() {
  const { data, error, isLoading } = useQuery({ queryKey: ['config'], queryFn: api.config });
  const { submit, pendingCount } = useCommand();
  const qc = useQueryClient();
  const [draft, setDraft] = useState<Record<string, string>>({});
  const [revealed, setRevealed] = useState<Record<string, boolean>>({});
  const [feedback, setFeedback] = useState<string | null>(null);

  if (isLoading) return <Loading label="Loading settings…" />;
  if (error) return <ErrorNote error={error} />;
  if (!data) return null;

  const { editable, effective, overrides } = data;
  const uiUrl = data.claudio_ui_url || data.ui?.claudio_ui_url || '';
  const valueOf = (k: string) => draft[k] ?? String(effective[k] ?? '');
  const dirty = Object.keys(editable).filter(
    (k) => draft[k] !== undefined && draft[k] !== String(effective[k]),
  );
  const busy = pendingCount > 0;

  async function save() {
    const patch: Record<string, number | string> = {};
    for (const k of dirty) {
      const spec = editable[k];
      if (spec.type === 'str') {
        patch[k] = draft[k];
        continue;
      }
      const v = spec.type === 'int' ? parseInt(draft[k], 10) : parseFloat(draft[k]);
      if (Number.isNaN(v) || v < spec.min! || v > spec.max!) {
        setFeedback(`${spec.label}: must be between ${spec.min} and ${spec.max}`);
        return;
      }
      patch[k] = v;
    }
    if (Object.keys(patch).length === 0) return;
    setFeedback(null);
    await submit('settings_patch', {
      payload: { settings: patch },
      label: `settings: ${Object.keys(patch).join(', ')}`,
    });
    setFeedback(
      `Applied to the queue as a settings_patch command (${Object.keys(patch).length} setting${
        Object.keys(patch).length === 1 ? '' : 's'
      }). The planner picks them up at the start of the next cycle.`,
    );
    setDraft({});
    void qc.invalidateQueries({ queryKey: ['config'] });
  }

  return (
    <div className="space-y-4">
      <Card>
        <InfoPanel
          title="Console URL"
          description="The agent-console link advertised to operators. Set in the backend environment and never paired with a token, so it is read-only here."
        />
        <SectionTitle right={<span className="text-xs text-slate-400">read-only</span>}>
          Claudio UI URL
        </SectionTitle>
        <div className="space-y-2 px-4 py-3">
          {uiUrl ? (
            <a
              href={uiUrl}
              target="_blank"
              rel="noreferrer"
              className="break-all font-mono text-sm text-sky-700 hover:underline dark:text-sky-300"
            >
              {uiUrl}
            </a>
          ) : (
            <p className="text-sm text-slate-500 dark:text-slate-400">
              <code className="font-mono">claudio_ui_url</code> is not configured, so Clams has no
              agent-console link to advertise.
            </p>
          )}
          <p className="text-xs text-slate-400">
            Set in the backend environment (not editable here — a URL change needs a restart) and
            never paired with a token.
          </p>
        </div>
      </Card>

      <Card>
        <InfoPanel
          title="Runtime settings"
          description="Tunable planner settings. Edits are queued as a settings_patch command and applied by the planner at the start of the next cycle; values marked • differ from defaults."
        />
        <SectionTitle
          right={
            <button
              onClick={() => void save()}
              disabled={dirty.length === 0 || busy}
              className="rounded-md bg-emerald-600 px-3 py-1.5 text-sm font-medium text-white hover:bg-emerald-700 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {busy ? (
                <span className="inline-flex items-center gap-1">
                  <Spinner className="h-3.5 w-3.5" /> Applying…
                </span>
              ) : dirty.length ? (
                `Apply (${dirty.length})`
              ) : (
                'Apply'
              )}
            </button>
          }
        >
          Runtime settings
        </SectionTitle>
        <p className="px-4 pb-3 text-xs text-slate-400">
          Applied by the planner at the start of the next cycle and persisted across restarts. Paths,
          URLs and tokens are env-only (restart required). Values marked{' '}
          <span className="text-emerald-500">•</span> differ from defaults.
        </p>
        <div className="grid grid-cols-1 gap-3 px-4 pb-4 sm:grid-cols-2 lg:grid-cols-3">
          {Object.entries(editable).map(([k, spec]) => {
            const secret = SECRET_KEY_RE.test(k);
            const raw = valueOf(k);
            const shown = secret && !revealed[k] ? maskValue(raw) : raw;
            return (
              <label key={k} className="block text-sm">
                <span className="mb-1 flex items-center gap-1 font-medium text-slate-700 dark:text-slate-200">
                  {spec.label}
                  {k in overrides && (
                    <span className="text-emerald-500" title="overridden at runtime">
                      •
                    </span>
                  )}
                  {secret && (
                    <button
                      type="button"
                      onClick={() => setRevealed((r) => ({ ...r, [k]: !r[k] }))}
                      className="ml-auto text-[10px] uppercase tracking-wide text-slate-400 hover:text-slate-600 dark:hover:text-slate-300"
                    >
                      {revealed[k] ? 'hide' : 'reveal'}
                    </button>
                  )}
                </span>
                <input
                  type={secret && !revealed[k] ? 'password' : spec.type === 'str' ? 'text' : 'number'}
                  readOnly={secret && !revealed[k]}
                  min={spec.type === 'str' ? undefined : spec.min}
                  max={spec.type === 'str' ? undefined : spec.max}
                  step={spec.type === 'float' ? 'any' : '1'}
                  value={shown}
                  onChange={(e) => setDraft((d) => ({ ...d, [k]: e.target.value }))}
                  className={inputCls}
                />
                <span className="mt-0.5 block font-mono text-[10px] text-slate-400">
                  {k}
                  {spec.type !== 'str' && ` · range ${spec.min}–${spec.max}`}
                  {secret && ' · masked'}
                </span>
              </label>
            );
          })}
        </div>
        {feedback ? (
          <p className="border-t border-slate-200 px-4 py-2 text-xs text-emerald-700 dark:border-slate-800 dark:text-emerald-400">
            {feedback}
          </p>
        ) : null}
      </Card>
    </div>
  );
}

/* --------------------------------------------------- tab: prompt templates */

function PromptTemplatesTab() {
  const { data, error, isLoading } = useQuery({ queryKey: ['prompts'], queryFn: api.prompts });
  const { submit, pendingCount } = useCommand();
  const qc = useQueryClient();
  const [selected, setSelected] = useState<string>('');
  const [draft, setDraft] = useState<string | null>(null);
  const [showDiff, setShowDiff] = useState(false);
  const [feedback, setFeedback] = useState<string | null>(null);

  if (isLoading) return <Loading label="Loading prompts…" />;
  if (error) return <ErrorNote error={error} />;

  const prompts = data?.prompts ?? [];
  const current: PromptInfo | undefined =
    prompts.find((p) => p.name === (selected || prompts[0]?.name)) ?? prompts[0];
  const base = current?.effective ?? '';
  const text = draft ?? base;
  const dirty = text !== base;
  const busy = pendingCount > 0;

  function pick(name: string) {
    setSelected(name);
    setDraft(null);
    setShowDiff(false);
    setFeedback(null);
  }

  async function apply(template: string, what: string) {
    if (!current) return;
    setFeedback(null);
    await submit('prompt_patch', {
      payload: { name: current.name, template },
      label: `prompt: ${current.name}`,
    });
    setFeedback(`${what} queued as a prompt_patch command — the planner applies it on the next cycle.`);
    setDraft(null);
    setShowDiff(false);
    void qc.invalidateQueries({ queryKey: ['prompts'] });
  }

  if (prompts.length === 0) {
    return (
      <Card>
        <InfoPanel
          title="Prompt templates"
          description="Planner and executor prompt templates exposed by the backend."
        />
        <SectionTitle>Prompt templates</SectionTitle>
        <Empty>No prompt templates exposed by the backend.</Empty>
      </Card>
    );
  }

  const btn =
    'rounded-md px-3 py-1.5 text-sm font-medium disabled:cursor-not-allowed disabled:opacity-50';

  return (
    <Card>
      <InfoPanel
        title="Prompt templates"
        description="Edit planner and executor prompts, review the before/after diff, then apply. Overrides persist and take effect on the next cycle."
      />
      <SectionTitle>Prompt templates ({prompts.length})</SectionTitle>
      <p className="px-4 pb-3 text-xs text-slate-400">
        Planner and executor prompts. Pick one, edit the Markdown, review the before/after diff and
        only then apply. Overrides persist and are marked{' '}
        <span className="text-emerald-500">•</span>. The JSON schema block in the planner prompt must
        stay valid.
      </p>

      <div className="flex flex-wrap items-end gap-3 px-4 pb-3">
        <label className="block text-sm">
          <span className="mb-1 block font-medium text-slate-700 dark:text-slate-200">Template</span>
          <select
            value={current?.name ?? ''}
            onChange={(e) => pick(e.target.value)}
            className="rounded-md border border-slate-300 bg-white px-2 py-1.5 text-sm dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200"
          >
            {prompts.map((p) => (
              <option key={p.name} value={p.name}>
                {p.label}
                {p.override !== null ? ' •' : ''} ({p.name})
              </option>
            ))}
          </select>
        </label>
        {current?.override !== null && current ? (
          <span className="rounded-full bg-emerald-100 px-2 py-0.5 text-xs text-emerald-800 dark:bg-emerald-950 dark:text-emerald-300">
            customised
          </span>
        ) : (
          <span className="rounded-full bg-slate-100 px-2 py-0.5 text-xs text-slate-500 dark:bg-slate-800 dark:text-slate-400">
            built-in default
          </span>
        )}
      </div>

      {current ? (
        <div className="space-y-3 px-4 pb-4">
          <p className="text-xs text-slate-400">{current.description}</p>
          <div className="grid grid-cols-1 gap-3 lg:grid-cols-2">
            <div>
              <span className="mb-1 block text-xs font-medium text-slate-500">
                Edit (Markdown / plain text)
              </span>
              <textarea
                value={text}
                onChange={(e) => setDraft(e.target.value)}
                spellCheck={false}
                rows={16}
                className={`${inputCls} resize-y leading-relaxed`}
              />
            </div>
            <div>
              <span className="mb-1 block text-xs font-medium text-slate-500">Preview</span>
              <div className="h-full min-h-[24rem] overflow-auto rounded-md border border-slate-200 bg-slate-50 p-3 dark:border-slate-700 dark:bg-slate-900/60">
                <Markdown text={text} />
              </div>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            <span className="text-xs text-slate-400">Placeholders:</span>
            {current.placeholders.map((p) => (
              <button
                key={p}
                type="button"
                title={`Insert {${p}} at the end`}
                onClick={() => setDraft((d) => `${d ?? text}{${p}}`)}
                className="rounded border border-slate-300 px-1.5 py-0.5 font-mono text-[11px] text-slate-600 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
              >
                {`{${p}}`}
              </button>
            ))}
          </div>

          {showDiff ? (
            <PromptDiff before={base} after={text} />
          ) : dirty ? (
            <p className="rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-xs text-amber-800 dark:border-amber-800 dark:bg-amber-950 dark:text-amber-300">
              Unsaved changes — show the before/after diff before applying.
            </p>
          ) : null}

          <div className="flex flex-wrap justify-end gap-2">
            {current.override !== null && (
              <button
                onClick={() => void apply('', 'Revert to the built-in default')}
                disabled={busy}
                className={`${btn} border border-amber-300 text-amber-700 hover:bg-amber-50 dark:border-amber-800 dark:text-amber-400 dark:hover:bg-amber-950`}
              >
                Revert to built-in default
              </button>
            )}
            <button
              onClick={() => setShowDiff((s) => !s)}
              className={`${btn} border border-slate-300 text-slate-600 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800`}
            >
              {showDiff ? 'Hide diff' : 'Show diff'}
            </button>
            <button
              onClick={() => void apply(text, 'New template')}
              disabled={!dirty || busy || !showDiff}
              title={!showDiff ? 'Review the diff first' : undefined}
              className={`${btn} bg-emerald-600 text-white hover:bg-emerald-700`}
            >
              {busy ? 'Submitting…' : 'Apply template'}
            </button>
          </div>
          {feedback ? <p className="text-xs text-emerald-700 dark:text-emerald-400">{feedback}</p> : null}
          <p className="text-xs text-slate-400">
            Saved templates are applied by the planner on the next cycle and take effect from the
            next planning call / task dispatch onward. Tasks already running keep the prompt they
            started with.
          </p>
        </div>
      ) : null}
    </Card>
  );
}

/* ------------------------------------------------------------- tab shell */

type TabId = 'runtime' | 'prompts' | 'projects';

const TABS: { id: TabId; label: string }[] = [
  { id: 'runtime', label: 'Runtime settings' },
  { id: 'prompts', label: 'Prompt templates' },
  { id: 'projects', label: 'Projects' },
];

export function ConfigView() {
  const [tab, setTab] = useState<TabId>('runtime');

  return (
    <div className="space-y-4">
      <div
        role="tablist"
        aria-label="Configuration sections"
        className="flex flex-wrap gap-1 border-b border-slate-200 dark:border-slate-800"
      >
        {TABS.map((t) => {
          const active = tab === t.id;
          return (
            <button
              key={t.id}
              role="tab"
              aria-selected={active}
              onClick={() => setTab(t.id)}
              className={`-mb-px rounded-t-md border-b-2 px-4 py-2 text-sm font-medium ${
                active
                  ? 'border-emerald-500 text-emerald-700 dark:text-emerald-400'
                  : 'border-transparent text-slate-500 hover:text-slate-700 dark:text-slate-400 dark:hover:text-slate-200'
              }`}
            >
              {t.label}
            </button>
          );
        })}
      </div>
      <div role="tabpanel">
        {tab === 'runtime' && <RuntimeSettingsTab />}
        {tab === 'prompts' && <PromptTemplatesTab />}
        {tab === 'projects' && <ProjectsView embedded />}
      </div>
    </div>
  );
}
