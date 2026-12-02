import { useQuery } from '@tanstack/react-query';
import { api } from '../api';
import type { Executor, ServiceHealth, ServiceStatus } from '../types';
import {
  Badge,
  Card,
  Empty,
  ErrorNote,
  Loading,
  SectionTitle,
  statusClass,
  timeAgo,
} from './ui';
import { InfoPanel } from './InfoPanel';

/**
 * Two questions, two panels, deliberately never merged:
 *
 *   1. "Is the container up?"          -> Deployment service health
 *   2. "Is an executor registered?"    -> Executor registry
 *
 * (1) is measured server-side by GET /api/v1/services: the API probes each
 * compose service with a server-side primitive (DB heartbeat age, redis PING,
 * Claudio /healthz, plain HTTP GET) and reports up | stale | down |
 * unconfigured. Nothing here is guessed in the browser any more.
 *
 * (2) comes from /api/v1/overview and keeps its own threshold, published by the
 * API as `executor_offline_after_s` so the verdict matches `clamsctl status`.
 */

/** Route the health panel reads from; kept literal so the contract is greppable. */
export const SERVICES_ROUTE = '/services';

/** The compose services the health panel is expected to report on. */
export const DEPLOYMENT_SERVICES = [
  'api',
  'planner',
  'executor-runner',
  'redis',
  'claudio-planner',
  'claudio-executor',
  'claudio-ui',
] as const;

/** How often the measured liveness is re-probed. */
const SERVICES_POLL_MS = 15000;
const OVERVIEW_POLL_MS = 30000;

/** Fallback only: the real threshold comes from the API. */
const OFFLINE_FALLBACK_S = 90;

const STATUS_LABEL: Record<ServiceStatus, string> = {
  up: 'Up',
  stale: 'Stale',
  down: 'Down',
  unconfigured: 'Not configured',
};

/** status -> a badge tone from the shared palette. */
const STATUS_TONE: Record<ServiceStatus, string> = {
  up: 'done',
  stale: 'warning',
  down: 'error',
  unconfigured: 'pending',
};

function statusTone(status: string): string {
  return statusClass(STATUS_TONE[status as ServiceStatus] ?? 'pending');
}

export function statusLabel(status: string): string {
  return STATUS_LABEL[status as ServiceStatus] ?? status;
}

/** '4.2s' / '3m' / 'never' from a measured heartbeat age in seconds. */
export function fmtAge(ageS: number | null | undefined): string {
  if (ageS === null || ageS === undefined || Number.isNaN(ageS)) return 'never';
  if (ageS < 1) return '<1s';
  if (ageS < 60) return `${ageS.toFixed(1)}s`;
  if (ageS < 3600) return `${Math.floor(ageS / 60)}m`;
  return `${Math.floor(ageS / 3600)}h`;
}

const shortId = (s: string) => (s.length > 12 ? `${s.slice(0, 12)}…` : s);

/** Order the measured rows by the compose order, unknown names last. */
function orderServices(rows: ServiceHealth[]): ServiceHealth[] {
  const rank = new Map<string, number>(
    DEPLOYMENT_SERVICES.map((n, i) => [n, i] as const)
  );
  return [...rows].sort(
    (a, b) => (rank.get(a.name) ?? 99) - (rank.get(b.name) ?? 99)
  );
}

export function AgentsView() {
  const { data, error, isLoading } = useQuery({
    queryKey: ['overview'],
    queryFn: api.overview,
    refetchInterval: OVERVIEW_POLL_MS,
  });

  // Own query, own poll: service liveness is a different clock from the
  // overview counters and must not be throttled by them.
  const {
    data: serviceData,
    error: serviceError,
    isLoading: servicesLoading,
  } = useQuery({
    queryKey: ['services'],
    queryFn: api.services,
    refetchInterval: SERVICES_POLL_MS,
  });

  if (isLoading) return <Loading label="Loading agents and health…" />;
  if (error) return <ErrorNote error={error} />;
  if (!data) return null;

  const executors: Executor[] = data.executors ?? [];
  // Published by the API (3 x executor_alive_interval_s = 90s by default),
  // so this matches `clamsctl status` instead of a hardcoded SPA guess.
  const offlineAfterS =
    data.executor_offline_after_s ?? OFFLINE_FALLBACK_S;
  const isLive = (iso: string | null | undefined): boolean => {
    if (!iso) return false;
    const t = Date.parse(iso);
    return !Number.isNaN(t) && Date.now() - t < offlineAfterS * 1000;
  };
  const live = executors.filter((e) => isLive(e.last_seen));

  const services = orderServices(serviceData?.services ?? []);
  const upCount = services.filter((s) => s.status === 'up').length;

  return (
    <div className="space-y-4">
      {/* ---------------------------------------------- deployment services */}
      <Card>
        <InfoPanel
          title="Deployment service health"
          description="Whether each container in the compose deployment is up, measured server-side by the API on GET /api/v1/services. Separate from executor registration."
        />
        <SectionTitle
          right={
            <span className="text-xs text-slate-400">
              {`${upCount} of ${services.length || DEPLOYMENT_SERVICES.length} services up`}
            </span>
          }
        >
          Deployment service health
        </SectionTitle>
        <p className="px-4 pt-3 text-sm text-slate-600 dark:text-slate-300">
          Whether each container in the compose deployment is up, measured by the API on{' '}
          <code className="rounded bg-slate-100 px-1 py-0.5 text-xs dark:bg-slate-800">
            GET /api/v1{SERVICES_ROUTE}
          </code>
          . This is a different question from &quot;is an executor registered&quot;, and the
          two panels below stay separate on purpose: a container can be up with no executor
          registered, and a registered executor says nothing about redis.
        </p>
        {serviceError ? (
          <div className="p-4">
            <ErrorNote error={serviceError} />
          </div>
        ) : servicesLoading ? (
          <Loading label="Probing services…" />
        ) : services.length === 0 ? (
          <Empty>No service probe rows returned.</Empty>
        ) : (
          <table className="mt-3 w-full text-left text-sm">
            <thead>
              <tr className="border-b border-slate-200 text-xs uppercase tracking-wide text-slate-400 dark:border-slate-800">
                <th className="px-4 py-2 font-medium">Service</th>
                <th className="px-4 py-2 font-medium">Health</th>
                <th className="px-4 py-2 font-medium">Probe target</th>
                <th className="px-4 py-2 font-medium text-right">Age</th>
              </tr>
            </thead>
            <tbody>
              {services.map((svc) => (
                <tr
                  key={svc.name}
                  className="border-b border-slate-100 last:border-0 dark:border-slate-800/60"
                >
                  <td className="px-4 py-2 font-mono text-xs text-slate-800 dark:text-slate-100">
                    {svc.name}
                  </td>
                  <td className="px-4 py-2">
                    <span
                      className={`inline-flex rounded-full px-2 py-0.5 text-xs font-medium ${statusTone(
                        svc.status,
                      )}`}
                    >
                      {statusLabel(svc.status)}
                    </span>
                  </td>
                  <td className="px-4 py-2 font-mono text-xs text-slate-500 dark:text-slate-400">
                    {svc.probe || '—'}
                    {svc.detail ? (
                      <span className="block text-rose-600 dark:text-rose-400">
                        {svc.detail}
                      </span>
                    ) : null}
                  </td>
                  <td className="px-4 py-2 text-right font-mono text-xs text-slate-500 dark:text-slate-400">
                    {fmtAge(svc.age_s)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        <p className="px-4 pb-4 pt-3 text-xs text-slate-400">
          Statuses are measured server-side on every poll
          {serviceData?.probed_at ? ` (last probe ${timeAgo(serviceData.probed_at)})` : ''}
          : heartbeat age against the planner/executor thresholds, a redis PING, and an
          authenticated health call to each configured Claudio endpoint. An unconfigured
          Claudio URL reports &quot;Not configured&quot; rather than being guessed at.
        </p>
      </Card>

      {/* ------------------------------------------------- executor registry */}
      <Card>
        <InfoPanel
          title="Executor registry"
          description="Executors that have registered with the Clams API via a heartbeat row. Online/expired uses the API's executor_offline_after_s threshold."
        />
        <SectionTitle
          right={
            <span className="text-xs text-slate-400">
              {`${live.length} of ${executors.length} online in ${offlineAfterS}s`}
            </span>
          }
        >
          Executor registry
        </SectionTitle>
        <p className="px-4 pt-3 text-sm text-slate-600 dark:text-slate-300">
          Executors that have registered themselves with the Clams API. Registration is a
          DB row with a heartbeat; it says nothing about whether the container hosting the
          executor is healthy &mdash; see the service panel above.
        </p>
        {executors.length === 0 ? (
          <Empty>No executors have registered yet.</Empty>
        ) : (
          <table className="mt-3 w-full text-left text-sm">
            <thead>
              <tr className="border-b border-slate-200 text-xs uppercase tracking-wide text-slate-400 dark:border-slate-800">
                <th className="px-4 py-2 font-medium">Executor</th>
                <th className="px-4 py-2 font-medium">Status</th>
                <th className="px-4 py-2 font-medium">Version</th>
                <th className="px-4 py-2 font-medium text-right">Capacity</th>
                <th className="px-4 py-2 font-medium text-right">Last seen</th>
              </tr>
            </thead>
            <tbody>
              {executors.map((e) => (
                <tr
                  key={e.executor_id}
                  className="border-b border-slate-100 last:border-0 dark:border-slate-800/60"
                >
                  <td className="px-4 py-2 font-mono text-xs text-slate-800 dark:text-slate-100">
                    {shortId(e.executor_id)}
                  </td>
                  <td className="px-4 py-2">
                    <Badge status={isLive(e.last_seen) ? 'online' : 'expired'} />
                  </td>
                  <td className="px-4 py-2 text-slate-600 dark:text-slate-300">
                    {e.version ?? '—'}
                  </td>
                  <td className="px-4 py-2 text-right text-slate-600 dark:text-slate-300">
                    {e.capacity ?? '—'}
                  </td>
                  <td className="px-4 py-2 text-right text-slate-500 dark:text-slate-400">
                    {timeAgo(e.last_seen)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        <p className="px-4 pb-4 pt-3 text-xs text-slate-400">
          Online / expired uses the API&apos;s own <code>executor_offline_after_s</code> (
          {offlineAfterS}s = 3 &times; executor_alive_interval_s), the same rule{' '}
          <code>clamsctl status</code> prints.
        </p>
      </Card>
    </div>
  );
}
