// Renders the real frontend WorkflowsView (React 19 + react-query) inside
// jsdom, drives the per-project collapse toggles and reports named checks as
// JSON on stdout. Exit 0 only when every check passes. Invoked by
// tests/test_workflows_collapse.py.
import { build } from 'esbuild';
import { JSDOM } from 'jsdom';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
// Default build dir is ./.build; the pytest wrapper overrides it via
// WORKFLOWS_COLLAPSE_BUILD_DIR when a previous run (as another user) left an
// unwritable .build behind.
const BUILD_DIR = process.env.WORKFLOWS_COLLAPSE_BUILD_DIR
  ? path.resolve(process.env.WORKFLOWS_COLLAPSE_BUILD_DIR)
  : path.join(HERE, '.build');

const PROJECTS = [
  { name: 'alpha/repo', rows: 2 },
  { name: 'beta/repo', rows: 1 },
  { name: 'gamma/repo', rows: 2 },
];

function workflow(id, repo, n) {
  return {
    workflow_id: `wf-${id}-${n}`,
    project_id: 1,
    source: 'github',
    gh_issue_number: n,
    goal: `Goal for ${id} workflow ${n}`,
    status: 'running',
    replans: 0,
    created_at: '2026-12-01 10:00:00',
    updated_at: `2026-12-0${n} 11:00:00`,
    repository: repo,
  };
}

const WORKFLOWS = PROJECTS.flatMap((p) =>
  Array.from({ length: p.rows }, (_, i) => workflow(p.name.split('/')[0], p.name, i + 1)),
);

const collapseKey = (name) => name.replace(/[^a-zA-Z0-9_-]/g, '-');
const panelId = (name) => `workflows-list-${collapseKey(name)}`;

async function main() {
  fs.mkdirSync(BUILD_DIR, { recursive: true });
  await build({
    entryPoints: [path.join(HERE, 'entry.mjs')],
    bundle: true,
    format: 'esm',
    platform: 'browser',
    outfile: path.join(BUILD_DIR, 'app.mjs'),
    nodePaths: [path.join(HERE, 'node_modules')],
    jsx: 'automatic',
    define: { 'process.env.NODE_ENV': '"development"' },
    logLevel: 'silent',
  });

  const dom = new JSDOM('<!doctype html><html><body><div id="root"></div></body></html>', {
    url: 'http://localhost/',
    pretendToBeVisual: true,
  });
  const { window } = dom;
  const define = (key, value) =>
    Object.defineProperty(globalThis, key, { value, configurable: true, writable: true });
  define('window', window);
  define('document', window.document);
  for (const key of [
    'navigator',
    'HTMLElement',
    'Element',
    'Node',
    'Event',
    'MouseEvent',
    'KeyboardEvent',
    'CustomEvent',
    'EventTarget',
    'getComputedStyle',
    'localStorage',
    'requestAnimationFrame',
    'cancelAnimationFrame',
    'MutationObserver',
  ]) {
    define(key, window[key]);
  }
  define('self', window);
  define('IS_REACT_ACT_ENVIRONMENT', true);
  define('fetch', async () => ({
    ok: true,
    status: 200,
    statusText: 'OK',
    text: async () => JSON.stringify(WORKFLOWS),
  }));

  const app = await import(pathToFileURL(path.join(BUILD_DIR, 'app.mjs')).href);
  const { React, act, createRoot, QueryClient, QueryClientProvider, CommandProvider, WorkflowsView } = app;

  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const root = createRoot(document.getElementById('root'));
  await act(async () => {
    root.render(
      React.createElement(
        QueryClientProvider,
        { client },
        React.createElement(
          CommandProvider,
          null,
          React.createElement(WorkflowsView, { onOpen: () => {} }),
        ),
      ),
    );
  });

  const sections = () => [...document.querySelectorAll('section.collapsible-project')];
  for (let i = 0; i < 200 && sections().length === 0; i++) {
    await act(async () => {
      await new Promise((r) => setTimeout(r, 10));
    });
  }

  const results = [];
  const check = (name, ok, detail = '') => results.push({ name, ok: Boolean(ok), detail });
  const panel = (name) => document.getElementById(panelId(name));
  const rowCount = (name) => (panel(name) ? panel(name).querySelectorAll('tbody tr').length : -1);
  const sectionFor = (name) =>
    sections().find((s) => s.querySelector('button')?.textContent.includes(name));
  const buttonFor = (name) => sectionFor(name)?.querySelector('button[aria-controls]');

  check(
    'collaps_all_projects_rendered',
    sections().length === PROJECTS.length,
    `expected ${PROJECTS.length} project sections, got ${sections().length}`,
  );

  check(
    'collaps_initial_lists_visible',
    PROJECTS.every((p) => panel(p.name) && rowCount(p.name) === p.rows),
    PROJECTS.map((p) => `${p.name}:${rowCount(p.name)}`).join(' '),
  );

  check(
    'collaps_header_exposes_toggle',
    PROJECTS.every((p) => {
      const btn = buttonFor(p.name);
      return (
        btn &&
        btn.getAttribute('aria-controls') === panelId(p.name) &&
        btn.getAttribute('aria-expanded') === 'true'
      );
    }),
    'every project header must expose an aria-expanded toggle bound to its list',
  );

  const alphaBtn = buttonFor('alpha/repo');
  await act(async () => {
    alphaBtn.click();
  });
  check(
    'collaps_toggled_project_list_hidden',
    panel('alpha/repo') === null && alphaBtn.getAttribute('aria-expanded') === 'false',
    'collapsing alpha/repo must remove its workflow list and flip aria-expanded',
  );
  check(
    'collaps_other_projects_remain_visible',
    rowCount('beta/repo') === 1 && rowCount('gamma/repo') === 2,
    `beta:${rowCount('beta/repo')} gamma:${rowCount('gamma/repo')}`,
  );

  const betaBtn = buttonFor('beta/repo');
  await act(async () => {
    betaBtn.click();
  });
  check(
    'collaps_two_projects_collapsed_third_visible',
    panel('alpha/repo') === null &&
      panel('beta/repo') === null &&
      rowCount('gamma/repo') === 2 &&
      buttonFor('gamma/repo').getAttribute('aria-expanded') === 'true',
    'collapsing a second project must leave only the untouched project expanded',
  );

  await act(async () => {
    alphaBtn.click();
  });
  check(
    'collaps_reexpand_restores_list',
    rowCount('alpha/repo') === 2 &&
      alphaBtn.getAttribute('aria-expanded') === 'true' &&
      panel('beta/repo') === null,
    're-expanding alpha/repo must restore its rows while beta stays collapsed',
  );

  process.stdout.write(JSON.stringify({ checks: results }) + '\n');
  const failed = results.filter((r) => !r.ok);
  if (failed.length) {
    process.stderr.write(`failed checks: ${failed.map((f) => `${f.name} (${f.detail})`).join('; ')}\n`);
  }
  window.close();
  process.exit(failed.length ? 1 : 0);
}

main().catch((err) => {
  process.stderr.write(`harness error: ${err?.stack ?? err}\n`);
  process.exit(2);
});
