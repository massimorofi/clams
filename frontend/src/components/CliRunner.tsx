import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { api } from '../api';
import type { OpsOperation, OpsRunResult } from '../types';
import { Card, Empty, ErrorNote, Icon, Loading, SectionTitle, Spinner, statusClass } from './ui';
import { InfoPanel } from './InfoPanel';

/**
 * CliRunner (UI v2, spec Section 7 "Operator CLI").
 *
 * The only inputs on this page are two `<select>` menus whose options come
 * verbatim from `GET /api/v1/ops`: the operation id and, when the operation
 * declares `requires_target`, a target from that operation's closed
 * `allowed_targets` set. There is no text field anywhere: free-form command
 * text cannot reach the backend, and the backend would reject it anyway
 * (`ops_runner.resolve_operation` only accepts allowlisted ids/targets and
 * never builds a shell line).
 */

const NO_TARGET = '';

export function CliRunnerView() {
  const [operationId, setOperationId] = useState<string>('');
  const [target, setTarget] = useState<string>(NO_TARGET);
  const [running, setRunning] = useState(false);
  const [result, setResult] = useState<OpsRunResult | null>(null);
  const [runError, setRunError] = useState<string | null>(null);

  const { data, error, isLoading } = useQuery({
    queryKey: ['ops'],
    queryFn: api.ops,
    staleTime: 60000,
  });

  const ops: OpsOperation[] = data?.operations ?? [];
  const current = ops.find((o) => o.operation_id === operationId) ?? null;
  const targets = current?.allowed_targets ?? [];
  const effectiveTarget = current?.requires_target ? (target || targets[0] || NO_TARGET) : NO_TARGET;

  async function run() {
    if (!current) return;
    setRunning(true);
    setRunError(null);
    setResult(null);
    try {
      setResult(await api.runOperation(current.operation_id, effectiveTarget || null));
    } catch (e) {
      setRunError(e instanceof Error ? e.message : String(e));
    } finally {
      setRunning(false);
    }
  }

  if (isLoading) return <Loading label="Loading approved operations…" />;
  if (error) return <ErrorNote error={error} />;

  return (
    <div className="space-y-4">
      <Card>
        <InfoPanel
          title="Approved operator commands"
          description="Pick an allowlisted operation and, where required, a target from GET /api/v1/ops. No free text, no shell; destructive operations are not offered."
        />
        <SectionTitle
          right={
            <span className="text-xs text-slate-400">
              {data?.timeout_seconds ?? 30}s timeout ·{' '}
              {Math.round((data?.max_output_bytes ?? 65536) / 1024)} KiB output cap
            </span>
          }
        >
          Approved operator commands
        </SectionTitle>

        <p className="px-4 pt-3 text-sm text-slate-600 dark:text-slate-300">
          Pick an operation and, where one is required, a target. Both lists are fixed: they are the
          backend allowlist, read from <code>GET /api/v1/ops</code>. Nothing here accepts free text,
          nothing is passed through a shell, and output is byte-capped and secret-redacted by the
          server. Destructive operations (down, restart, exec, stop, …) are not offered at all.
        </p>

        {ops.length === 0 ? <Empty>The allowlist came back empty.</Empty> : null}

        <div className="flex flex-wrap items-end gap-4 px-4 py-4">
          <label className="flex flex-col gap-1 text-xs font-medium text-slate-500 dark:text-slate-400">
            Operation
            <select
              value={operationId}
              onChange={(e) => {
                setOperationId(e.target.value);
                setTarget(NO_TARGET);
                setResult(null);
                setRunError(null);
              }}
              className="min-w-56 rounded-md border border-slate-300 bg-white px-2 py-1.5 font-mono text-sm text-slate-800 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-100"
            >
              <option value="">choose an operation…</option>
              {ops.map((op) => (
                <option key={op.operation_id} value={op.operation_id}>
                  {op.operation_id} — {op.argv_label}
                </option>
              ))}
            </select>
          </label>

          {current?.requires_target ? (
            <label className="flex flex-col gap-1 text-xs font-medium text-slate-500 dark:text-slate-400">
              Target
              <select
                value={effectiveTarget}
                onChange={(e) => setTarget(e.target.value)}
                className="min-w-48 rounded-md border border-slate-300 bg-white px-2 py-1.5 font-mono text-sm text-slate-800 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-100"
              >
                {targets.map((t) => (
                  <option key={t} value={t}>
                    {t}
                  </option>
                ))}
              </select>
            </label>
          ) : null}

          <button
            type="button"
            onClick={() => void run()}
            disabled={!current || running}
            aria-label={current ? `Run ${current.argv_label}` : 'Run operation'}
            className="inline-flex items-center gap-1.5 rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-white hover:bg-primary-strong disabled:opacity-50"
          >
            {running ? <Spinner /> : <Icon name="play" className="h-3.5 w-3.5" />}
            Run
          </button>
        </div>

        {current ? (
          <dl className="grid grid-cols-1 gap-x-6 gap-y-1 border-t border-slate-200 px-4 py-3 text-sm sm:grid-cols-3 dark:border-slate-800">
            <div className="flex justify-between gap-3">
              <dt className="text-slate-500 dark:text-slate-400">Operation id</dt>
              <dd className="font-mono text-xs text-slate-800 dark:text-slate-100">
                {current.operation_id}
              </dd>
            </div>
            <div className="flex justify-between gap-3">
              <dt className="text-slate-500 dark:text-slate-400">Runs as</dt>
              <dd className="font-mono text-xs text-slate-800 dark:text-slate-100">
                {current.argv_label}
                {current.requires_target ? ` ${effectiveTarget}` : ''}
              </dd>
            </div>
            <div className="flex justify-between gap-3">
              <dt className="text-slate-500 dark:text-slate-400">Target</dt>
              <dd className="font-mono text-xs text-slate-800 dark:text-slate-100">
                {current.requires_target ? effectiveTarget : 'none accepted'}
              </dd>
            </div>
            <div className="sm:col-span-3 text-xs text-slate-500 dark:text-slate-400">
              {current.description}
            </div>
          </dl>
        ) : null}
      </Card>

      {runError ? <ErrorNote error={runError} /> : null}

      {result ? (
        <Card>
          <InfoPanel
            title="Result"
            description="Captured stdout/stderr, exit code and truncation flag from the run, byte-capped and secret-redacted server-side."
          />
          <SectionTitle
            right={
              <span
                className={`rounded-full px-2 py-0.5 text-xs font-medium ${statusClass(
                  result.exit_code === 0 ? 'done' : 'failed',
                )}`}
              >
                exit {result.exit_code ?? '—'}
                {result.truncated ? ' · truncated' : ''}
              </span>
            }
          >
            Result · {result.argv_label}
          </SectionTitle>

          <dl className="grid grid-cols-1 gap-x-6 gap-y-1 px-4 pt-3 text-sm sm:grid-cols-3">
            <div className="flex justify-between gap-3">
              <dt className="text-slate-500 dark:text-slate-400">Operation id</dt>
              <dd className="font-mono text-xs text-slate-800 dark:text-slate-100">
                {result.operation_id}
              </dd>
            </div>
            <div className="flex justify-between gap-3">
              <dt className="text-slate-500 dark:text-slate-400">Exit status</dt>
              <dd className="font-mono text-xs text-slate-800 dark:text-slate-100">
                {result.exit_code ?? '—'}
              </dd>
            </div>
            <div className="flex justify-between gap-3">
              <dt className="text-slate-500 dark:text-slate-400">Output</dt>
              <dd className="font-mono text-xs text-slate-800 dark:text-slate-100">
                {result.output.length} chars{result.truncated ? ' (capped)' : ''}
              </dd>
            </div>
          </dl>

          {result.error ? (
            <p className="px-4 pt-3 text-sm text-rose-700 dark:text-rose-300">{result.error}</p>
          ) : null}

          <pre className="mx-4 my-3 max-h-96 overflow-auto whitespace-pre-wrap break-words rounded-md bg-slate-50 p-3 font-mono text-xs text-slate-700 dark:bg-slate-950 dark:text-slate-300">
            {result.output || <Empty>No output.</Empty>}
          </pre>
        </Card>
      ) : null}
    </div>
  );
}

export default CliRunnerView;
