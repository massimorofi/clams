import { useQuery } from '@tanstack/react-query';
import { api, fmtServerUtc, serverAge } from '../api';
import type { Executor } from '../types';
import { Badge, Card, Empty, ErrorNote, Loading, SectionTitle, statusClass } from './ui';

/**
 * Agents & health (UI v2, spec Section 7 "Agents").
 *
 * Two things that are easy to conflate and are therefore rendered as separate
 * panels with separate vocabulary:
 *
 *  1. **Deployment service health** — is the *container/process* up? The Clams
 *     API exposes no per-service liveness probe (no `/services`, no docker
 *     health passthrough), so every row prints `Unknown / not exposed` rather
 *     than implying a status the backend never measured.
 *  2. **Executor registry status** — has an executor *registered and
 *     heartbeated* recently? That data really does exist
 *     (`GET /api/v1/overview` -> `executors`, from the `executors` table).
 *
 * A heartbeat proves the executor process is alive and can reach the database;
 * it says nothing about the health of the Claudio backend it drives, and vice
 * versa.
 */

// The compose services the deployment panel lists. Mirrors the service names
// the operator can already name elsewhere (`clamsctl logs <service>`), so the
// panel is not inventing a topology.
const DEPLOYMENT_SERVICES = [
  'api',
  'planner',
  'executor-runner',
  'redis',
  'claudio-planner',
  'claudio-executor',
  'claudio-ui',
];

// service -> probe that would answer "is it up?". Empty on purpose: no such
// endpoint exists today. Adding one is a one-line change here plus the route.
const SERVICE_PROBES: Record<string, string> = {};

const UNKNOWN = 'Unknown / not exposed';

/** Heartbeat window used elsewhere in the SPA: seen < 60s ago counts as live. */
const LIVE_WITHIN_S = 60;

function isLive(iso: string | null | undefined): boolean {
  if (!iso) return false;
  const t = Date.parse(iso);
  return !Number.isNaN(t) && Date.now() - t < LIVE_WITHIN_S * 1000;
}

export function AgentsView() {
  const { data, error, isLoading } = useQuery({
    queryKey: ['overview'],
    queryFn: api.overview,
    refetchInterval: 30000,
  });

  if (isLoading) return <Loading label="Loading agents and health…" />;
  if (error) return <ErrorNote error={error} />;
  if (!data) return null;

  const executors: Executor[] = data.executors ?? [];
  const live = executors.filter((e) => isLive(e.last_seen));

  return (
    <div className="space-y-4">
      {/* ---------------------------------------------- deployment services */}
      <Card>
        <SectionTitle
          right={
            <span className="text-xs text-slate-400">
              {Object.keys(SERVICE_PROBES).length} probe endpoint(s) exposed
            </span>
          }
        >
          Deployment service health
        </SectionTitle>
        <p className="px-4 pt-3 text-sm text-slate-600 dark:text-slate-300">
          Whether each container in the compose deployment is up. This is a different question from
          "is an executor registered", and the Clams API currently answers neither with a per-service
          probe — so nothing here is guessed.
        </p>
        <table className="mt-3 w-full text-left text-sm">
          <thead>
            <tr className="border-b border-slate-200 text-xs uppercase tracking-wide text-slate-400 dark:border-slate-800">
              <th className="px-4 py-2 font-medium">Service</th>
              <th className="px-4 py-2 font-medium">Health</th>
              <th className="px-4 py-2 font-medium">Probe</th>
            </tr>
          </thead>
          <tbody>
            {DEPLOYMENT_SERVICES.map((svc) => (
              <tr
                key={svc}
                className="border-b border-slate-100 last:border-0 dark:border-slate-800/60"
              >
                <td className="px-4 py-2 font-mono text-xs text-slate-800 dark:text-slate-100">
                  {svc}
                </td>
                <td className="px-4 py-2">
                  <span
                    className={`inline-flex rounded-full px-2 py-0.5 text-xs font-medium ${statusClass(
                      'pending',
                    )}`}
                  >
                    {SERVICE_PROBES[svc] ? 'probe available' : UNKNOWN}
                  </span>
                </td>
                <td className="px-4 py-2 font-mono text-xs text-slate-500 dark:text-slate-400">
                  {SERVICE_PROBES[svc] ?? '—'}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        <p className="border-t border-slate-200 px-4 py-3 text-xs text-slate-500 dark:border-slate-800 dark:text-slate-400">
          <strong>{UNKNOWN}</strong> means the backend publishes no liveness endpoint for that
          service, so the UI has no measurement to show. <code>/healthz</code> and{' '}
          <code>/readyz</code> describe the API process serving this page, not the other containers.
          For a live look, run the allowlisted <code>monitor</code> or <code>healthcheck</code>{' '}
          operations from the CLI runner.
        </p>
      </Card>

      {/* ------------------------------------------------ executor registry */}
      <Card>
        <SectionTitle
          right={
            <span className="text-xs text-slate-400">
              {live.length} of {executors.length} heartbeating (&lt; {LIVE_WITHIN_S}s)
            </span>
          }
        >
          Executor registry
        </SectionTitle>
        <p className="px-4 pt-3 text-sm text-slate-600 dark:text-slate-300">
          Executors register themselves in the <code>executors</code> table and refresh a heartbeat.
          All of them drive the <strong>shared Claudio Executor backend</strong>: one executor
          process per runner, one Claudio execution service behind them, so a registry entry proves
          the runner is reporting in — it does not prove the Claudio backend, its model provider or
          the runner container is healthy.
        </p>
        {executors.length === 0 ? (
          <Empty>No executors registered.</Empty>
        ) : (
          <table className="mt-3 w-full text-left text-sm">
            <thead>
              <tr className="border-b border-slate-200 text-xs uppercase tracking-wide text-slate-400 dark:border-slate-800">
                <th className="px-4 py-2 font-medium">Agent</th>
                <th className="px-4 py-2 font-medium">Executor id</th>
                <th className="px-4 py-2 font-medium">Version</th>
                <th className="px-4 py-2 font-medium">Capacity</th>
                <th className="px-4 py-2 font-medium">Last seen (UTC)</th>
                <th className="px-4 py-2 font-medium">Age</th>
                <th className="px-4 py-2 font-medium">Registry status</th>
              </tr>
            </thead>
            <tbody>
              {executors.map((ex) => (
                <tr
                  key={ex.executor_id}
                  className="border-b border-slate-100 last:border-0 dark:border-slate-800/60"
                >
                  <td className="px-4 py-2 text-slate-800 dark:text-slate-100">
                    {ex.agent_label ?? ex.executor_id}
                  </td>
                  <td className="px-4 py-2 font-mono text-xs text-slate-500 dark:text-slate-400">
                    {ex.executor_id}
                  </td>
                  <td className="px-4 py-2">{ex.version ?? '—'}</td>
                  <td className="px-4 py-2">{ex.capacity ?? '—'}</td>
                  <td className="whitespace-nowrap px-4 py-2 font-mono text-xs text-slate-500 dark:text-slate-400">
                    {fmtServerUtc(ex.last_seen)}
                  </td>
                  <td className="whitespace-nowrap px-4 py-2 text-slate-500 dark:text-slate-400">
                    {serverAge(ex.last_seen)}
                  </td>
                  <td className="px-4 py-2">
                    <Badge status={isLive(ex.last_seen) ? 'done' : 'expired'} />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        <p className="border-t border-slate-200 px-4 py-3 text-xs text-slate-500 dark:border-slate-800 dark:text-slate-400">
          Registry status is real data from <code>/api/v1/overview</code>. It is deliberately not
          merged with the deployment panel above: a stale heartbeat and a dead container are
          different failures with different fixes.
        </p>
      </Card>
    </div>
  );
}

export default AgentsView;
