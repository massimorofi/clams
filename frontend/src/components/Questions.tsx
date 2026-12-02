import { useEffect, useMemo, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { api, fmtServerUtc, serverAge } from '../api';
import { useCommand } from '../commands';
import type { Command, Question } from '../types';
import { Badge, Card, Empty, ErrorNote, Loading, Spinner } from './ui';
import { InfoPanel } from './InfoPanel';

function parseOptions(raw: string | null): string[] {
  if (!raw) return [];
  try {
    const v: unknown = JSON.parse(raw);
    if (Array.isArray(v)) {
      return v.map((x) =>
        typeof x === 'string'
          ? x
          : String(
              (x as Record<string, unknown>)?.['label'] ??
                (x as Record<string, unknown>)?.['value'] ??
                JSON.stringify(x),
            ),
      );
    }
    if (typeof v === 'string') return [v];
  } catch {
    /* fall through to line-splitting */
  }
  return raw
    .split('\n')
    .map((s) => s.trim())
    .filter(Boolean);
}

function describeResult(result: unknown): string {
  if (result === null || result === undefined || result === '') return 'no reason given';
  if (typeof result === 'string') return result;
  try {
    const json = JSON.stringify(result);
    return json.length > 200 ? `${json.slice(0, 197)}…` : json;
  } catch {
    return String(result);
  }
}

type SendState =
  | { kind: 'idle' }
  | { kind: 'sending' }
  | { kind: 'pending'; commandId: string }
  | { kind: 'applied' }
  | { kind: 'error'; message: string };

function QuestionCard({
  q,
  onOpenTask,
}: {
  q: Question;
  onOpenTask: (taskId: string) => void;
}) {
  const { pendingCount } = useCommand();
  const qc = useQueryClient();
  const [answer, setAnswer] = useState('');
  const [state, setState] = useState<SendState>({ kind: 'idle' });
  const options = parseOptions(q.options);

  const expired = q.expires_at ? Date.parse(q.expires_at) < Date.now() : false;
  const busy =
    state.kind === 'sending' || state.kind === 'pending' || pendingCount > 0;

  // The answer is NOT resolved when the POST returns — the command has to be
  // applied by the planner first. Poll the command until it settles.
  const commandId = state.kind === 'pending' ? state.commandId : null;
  const acked = useRef<Set<string>>(new Set());
  const { data: cmd } = useQuery({
    queryKey: ['question-command', commandId],
    queryFn: () => (commandId ? api.command(commandId) : null),
    enabled: !!commandId,
    refetchInterval: 1500,
  });

  useEffect(() => {
    const c = cmd as Command | null | undefined;
    if (!c || c.status === 'new' || !commandId || acked.current.has(commandId)) return;
    acked.current.add(commandId);
    if (c.status === 'applied') {
      setState({ kind: 'applied' });
      setAnswer('');
      void qc.invalidateQueries({ queryKey: ['questions'] });
    } else {
      setState({
        kind: 'error',
        message: `The planner rejected this answer — ${describeResult(c.result)}`,
      });
    }
  }, [cmd, commandId, qc]);

  async function send(text: string) {
    const trimmed = text.trim();
    if (!trimmed || busy) return;
    setState({ kind: 'sending' });
    // One command only. `api.sendCommand` is the same POST /commands channel the
    // shared useCommand helper uses; going through it directly is what lets this
    // card poll the ack and keep the answer unresolved until the planner applies
    // the command (a 202 ack alone means nothing).
    try {
      const ack = await api.sendCommand({
        kind: 'answer',
        target: q.task_id,
        payload: { question_id: q.question_id, answer: trimmed },
        issued_by: 'web-ui',
      });
      setState({ kind: 'pending', commandId: String(ack.command_id) });
    } catch (e) {
      setState({
        kind: 'error',
        message: e instanceof Error ? e.message : String(e),
      });
    }
  }

  return (
    <Card className="p-4">
      <InfoPanel
        title="Question"
        description="A question an executor asked because its task is blocked waiting for input. Answer it here to unblock the task; the planner applies the answer on its next cycle."
      />
      <div className="flex items-start justify-between gap-3 pr-8">
        <p className="text-sm font-medium text-slate-800 dark:text-slate-100">{q.question}</p>
        <Badge status={q.status} />
      </div>
      <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-slate-400">
        {q.workflow_id ? (
          <span className="break-all font-mono text-slate-500 dark:text-slate-400">
            workflow {String(q.workflow_id)}
          </span>
        ) : null}
        <button
          onClick={() => onOpenTask(q.task_id)}
          className="break-all font-mono text-sky-700 hover:underline dark:text-sky-300"
          title="Open the task drawer"
        >
          task {q.task_id}
        </button>
        <span>attempt {q.attempt}</span>
        <span title={fmtServerUtc(q.asked_at)}>Created {fmtServerUtc(q.asked_at)}</span>
        <span>{serverAge(q.asked_at)}</span>
        {q.expires_at ? (
          <span className={expired ? 'text-rose-500' : ''}>
            expires {fmtServerUtc(q.expires_at)}
          </span>
        ) : null}
      </div>

      {options.length > 0 ? (
        <div className="mt-3 flex flex-wrap gap-2">
          {options.map((opt, i) => (
            <button
              key={i}
              onClick={() => setAnswer(opt)}
              disabled={busy}
              className="rounded-full border border-slate-300 px-3 py-1 text-xs text-slate-600 hover:bg-slate-100 disabled:opacity-50 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
            >
              {opt}
            </button>
          ))}
        </div>
      ) : null}

      <form
        className="mt-3 flex gap-2"
        onSubmit={(e) => {
          e.preventDefault();
          void send(answer);
        }}
      >
        <input
          value={answer}
          onChange={(e) => setAnswer(e.target.value)}
          placeholder="Type an answer…"
          disabled={busy}
          className="min-w-0 flex-1 rounded-md border border-slate-300 bg-white px-3 py-1.5 text-sm text-slate-800 placeholder:text-slate-400 disabled:opacity-60 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-100"
        />
        <button
          type="submit"
          disabled={!answer.trim() || busy}
          className="rounded-md bg-emerald-600 px-3 py-1.5 text-sm font-medium text-white hover:bg-emerald-700 disabled:cursor-not-allowed disabled:opacity-50"
        >
          {state.kind === 'sending' ? (
            <span className="inline-flex items-center gap-1">
              <Spinner className="h-3 w-3" /> Sending…
            </span>
          ) : state.kind === 'pending' ? (
            <span className="inline-flex items-center gap-1">
              <Spinner className="h-3 w-3" /> Waiting for ack…
            </span>
          ) : (
            'Answer'
          )}
        </button>
      </form>

      {state.kind === 'pending' ? (
        <p className="mt-2 text-xs text-slate-400">
          Answer queued as command #{state.commandId}. The question stays open until the planner
          applies it.
        </p>
      ) : null}
      {state.kind === 'applied' ? (
        <p className="mt-2 text-xs text-emerald-600 dark:text-emerald-400">
          Answer applied — this question will disappear on the next refresh.
        </p>
      ) : null}
      {state.kind === 'error' ? (
        <p className="mt-2 text-xs text-rose-600 dark:text-rose-400">{state.message}</p>
      ) : null}
    </Card>
  );
}

export function QuestionsView({ onOpenTask }: { onOpenTask: (taskId: string) => void }) {
  const { data, error, isLoading } = useQuery({
    queryKey: ['questions'],
    queryFn: () => api.questions('open'),
  });

  const questions = useMemo(() => data ?? [], [data]);

  if (isLoading) return <Loading label="Loading questions…" />;
  if (error) return <ErrorNote error={error} />;

  if (questions.length === 0) {
    return (
      <Card>
        <Empty>No open questions. The executors have everything they need.</Empty>
      </Card>
    );
  }

  return (
    <div className="space-y-3">
      {questions.map((q) => (
        <QuestionCard key={String(q.question_id)} q={q} onOpenTask={onOpenTask} />
      ))}
    </div>
  );
}
