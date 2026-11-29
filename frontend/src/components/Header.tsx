import { useState } from 'react';
import { Icon, IconButton, Spinner } from './ui';

export interface HeaderProps {
  /** Label of the active section (mirrors the sidebar entry). */
  section: string;
  /** One-line description of the active section. */
  description?: string;
  connected: boolean;
  pendingCount: number;
  paused: boolean;
  pausedBy?: string | null;
  onTogglePause: () => void;
  onNewWorkflow: () => void;
  theme: 'light' | 'dark';
  onToggleTheme: () => void;
  token: string;
  onTokenSaved: (token: string) => void;
  onOpenDrawer: () => void;
}

const PAUSE_HELP =
  'Pause stops new tasks from being dispatched. Tasks already running continue to completion — this is not an emergency stop.';

function SettingsPopover({
  token,
  onSaved,
  onClose,
}: {
  token: string;
  onSaved: (t: string) => void;
  onClose: () => void;
}) {
  const [draft, setDraft] = useState(token);
  return (
    <>
      <div className="fixed inset-0 z-40" onClick={onClose} aria-hidden="true" />
      <div className="absolute right-0 top-full z-50 mt-2 w-80 rounded-lg border border-slate-200 bg-white p-4 shadow-xl dark:border-slate-700 dark:bg-slate-900">
        <h3 className="mb-1 text-sm font-semibold text-slate-800 dark:text-slate-100">
          API bearer token
        </h3>
        <p className="mb-3 text-xs text-slate-500 dark:text-slate-400">
          Stored in localStorage under <code>clams_api_token</code> and sent as{' '}
          <code>Authorization: Bearer …</code> on every request.
        </p>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            const next = draft.trim();
            onSaved(next);
            onClose();
          }}
          className="space-y-2"
        >
          <input
            type="password"
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            placeholder="paste token…"
            autoFocus
            aria-label="API bearer token"
            className="w-full rounded-md border border-slate-300 bg-white px-3 py-1.5 font-mono text-sm text-slate-800 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-100"
          />
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={onClose}
              className="rounded-md border border-slate-300 px-3 py-1.5 text-sm text-slate-600 dark:border-slate-700 dark:text-slate-300"
            >
              Cancel
            </button>
            <button
              type="submit"
              className="rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-white hover:bg-primary-strong"
            >
              Save
            </button>
          </div>
        </form>
      </div>
    </>
  );
}

export function Header({
  section,
  description,
  connected,
  pendingCount,
  paused,
  pausedBy,
  onTogglePause,
  onNewWorkflow,
  theme,
  onToggleTheme,
  token,
  onTokenSaved,
  onOpenDrawer,
}: HeaderProps) {
  const [settingsOpen, setSettingsOpen] = useState(false);

  return (
    <header className="sticky top-0 z-30 border-b border-slate-200 bg-white/90 backdrop-blur dark:border-slate-800 dark:bg-slate-900/90">
      <div className="flex flex-wrap items-center gap-2 px-4 py-2.5">
        <button
          type="button"
          onClick={onOpenDrawer}
          aria-label="Open navigation"
          title="Open navigation"
          className="grid place-items-center rounded-md border border-slate-300 p-2 text-slate-500 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800 lg:hidden"
        >
          <Icon name="menu" className="h-5 w-5" />
        </button>

        <div className="mr-2 min-w-0">
          <h1 className="truncate text-base font-semibold leading-tight text-slate-900 dark:text-slate-100">
            {section}
          </h1>
          {description ? (
            <p className="truncate text-xs text-slate-500 dark:text-slate-400">{description}</p>
          ) : null}
        </div>

        <div className="ml-auto flex flex-wrap items-center justify-end gap-2">
          <span
            title={connected ? 'Live event stream connected' : 'Live event stream offline'}
            className="inline-flex items-center gap-1.5 rounded-full border border-slate-200 px-2 py-1 text-xs text-slate-500 dark:border-slate-700 dark:text-slate-400"
          >
            <span
              aria-hidden="true"
              className={`h-2.5 w-2.5 rounded-full ${connected ? 'bg-primary' : 'bg-slate-400'}`}
            />
            {connected ? 'SSE live' : 'SSE offline'}
          </span>

          {pendingCount > 0 ? (
            <span className="flex items-center gap-1 text-xs text-slate-500 dark:text-slate-400">
              <Spinner /> {pendingCount} pending
            </span>
          ) : null}

          <button
            type="button"
            onClick={onNewWorkflow}
            aria-label="+ Ad-hoc · New workflow"
            title="Start a new ad-hoc workflow"
            className="rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-white hover:bg-primary-strong"
          >
            + New workflow
          </button>

          <button
            type="button"
            onClick={onTogglePause}
            aria-describedby="dispatch-help"
            title={pausedBy ? `${PAUSE_HELP} Paused by ${pausedBy}.` : PAUSE_HELP}
            className={`rounded-md px-3 py-1.5 text-sm font-medium ${
              paused
                ? 'bg-primary text-white hover:bg-primary-strong'
                : 'border border-amber-400 bg-amber-50 text-amber-800 hover:bg-amber-100 dark:border-amber-700 dark:bg-amber-950 dark:text-amber-200'
            }`}
          >
            {paused ? 'Resume' : 'Pause'}
          </button>

          <IconButton
            icon={theme === 'dark' ? 'sun' : 'moon'}
            label={theme === 'dark' ? 'Switch to light mode' : 'Switch to dark mode'}
            onClick={onToggleTheme}
          />

          <div className="relative">
            <IconButton
              icon="settings"
              label="Settings"
              onClick={() => setSettingsOpen((v) => !v)}
            />
            {settingsOpen ? (
              <SettingsPopover
                token={token}
                onClose={() => setSettingsOpen(false)}
                onSaved={(t) => {
                  onTokenSaved(t);
                }}
              />
            ) : null}
          </div>
        </div>
      </div>

      <p
        id="dispatch-help"
        className="border-t border-slate-100 bg-slate-50 px-4 py-1 text-xs text-slate-500 dark:border-slate-800 dark:bg-slate-900/60 dark:text-slate-400"
      >
        {paused ? (
          <>
            <span className="font-semibold text-amber-700 dark:text-amber-300">Dispatch paused.</span>{' '}
            New tasks are not dispatched
            {pausedBy ? ` (paused by ${pausedBy})` : ''}; already-running tasks continue to
            completion. This is not an emergency stop.
          </>
        ) : (
          <>Dispatch running. {PAUSE_HELP}</>
        )}
      </p>
    </header>
  );
}
