/**
 * WP8-live smoke tests (issue #132) against the running Clams stack.
 *
 * Prereqs: `./clamsctl start` healthy, CLAMS_API_TOKEN exported, and
 * (for the question test) docker access to the planner container.
 *
 * Note: the planner drains commands only at the start of a cycle, and a
 * cycle can be busy in a multi-minute planning LLM call — command
 * acknowledgement is therefore polled with a generous timeout.
 */
import { test, expect, request as pwRequest } from '@playwright/test';
import { execFileSync } from 'node:child_process';

const TOKEN = process.env.CLAMS_API_TOKEN ?? '';
const API = process.env.BASE_URL ?? 'http://127.0.0.1:8200';

let ctx: Awaited<ReturnType<typeof pwRequest.newContext>>;

async function api(path: string, init?: Record<string, unknown>) {
  const headers = {
    Authorization: `Bearer ${TOKEN}`,
    ...(init?.headers as Record<string, string> | undefined),
  };
  return ctx.fetch(`${API}/api/v1${path}`, { ...init, headers });
}

async function command(kind: string, target?: string,
                       payload: Record<string, unknown> = {}) {
  const r = await api('/commands', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    data: JSON.stringify({ kind, target, payload }),
  });
  expect(r.ok(), `command ${kind} rejected: ${await r.text()}`).toBeTruthy();
  return r.json();
}

/** Wait until the planner has applied a command (drain can lag behind LLM
 * work and GitHub rate-limit backoff in the same cycle). */
async function waitCommand(commandId: number) {
  await expect
    .poll(async () => (await api(`/commands/${commandId}`)).json().status,
          { timeout: 240_000, message: `command ${commandId} not applied` })
    .toBe('applied');
}

async function setPaused(paused: boolean) {
  const ov = await (await api('/overview')).json();
  if (!!ov.paused === paused) return; // already in the desired state
  const ack = await command(paused ? 'pause' : 'resume');
  await waitCommand(ack.command_id);
}

function sql(statement: string): string {
  return execFileSync('docker', ['exec', 'clams-planner-1', 'sqlite3',
                                 '/data/clams.db', statement],
                      { encoding: 'utf8' }).trim();
}

async function authedPage(page: import('@playwright/test').Page) {
  await page.addInitScript(([token]) => {
    try { localStorage.setItem('clams_api_token', token); } catch { /* */ }
  }, [TOKEN]);
  await page.goto('/');
}

test.beforeAll(async () => {
  if (!TOKEN) throw new Error('CLAMS_API_TOKEN must be set for the e2e suite');
  ctx = await pwRequest.newContext();
  await setPaused(false); // known starting state
});

test.afterAll(async () => {
  try { await setPaused(false); } catch { /* best effort */ }
  await ctx?.dispose();
});

test.describe('Clams v2 SPA smoke', () => {
  test('overview loads with live data', async ({ page }) => {
    await authedPage(page);
    await expect(page.getByRole('button', { name: 'Workflows' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Questions' })).toBeVisible();
    await expect(page.locator('main')).toContainText(/workflow/i,
                                                     { timeout: 15_000 });
  });

  test('improvements page renders learning items without crashing', async ({ page }) => {
    // The listing merges proposals (title/kind) with synced Claudio
    // learnings (text/source). A learning-shaped item used to crash the
    // render (kind undefined) and blank the whole SPA — this stubs the API
    // so the regression is caught regardless of DB contents.
    await page.route('**/api/improvements*', async (route) => {
      const body = [{
        id: 901, source: 'executor', external_id: '901',
        text: 'Synthetic learning for the smoke test',
        status: 'pending', created_at: new Date().toISOString(),
      }];
      await route.fulfill({ contentType: 'application/json',
                            body: JSON.stringify(body) });
    });
    // Load the hash route directly: the SPA reads #/improvements on mount.
    // (A hash-only page.goto after '/' is unreliable — the app's own
    // writeHash effect can race it back to the stored view.)
    await page.addInitScript(([token]) => {
      try { localStorage.setItem('clams_api_token', token); } catch { /* */ }
    }, [TOKEN]);
    await page.goto('/#/improvements');
    await expect(page.getByRole('heading', { name: 'Self-improvement' }))
      .toBeVisible({ timeout: 15_000 });
    await expect(page.getByText('Synthetic learning for the smoke test'))
      .toBeVisible();
    await expect(page.getByRole('button', { name: 'Create skill' }))
      .toBeVisible();
    await expect(page.getByRole('button', { name: 'Create issue' }))
      .toBeVisible();
    // selectable like proposals: header select-all + one checkbox for the row
    await expect(page.locator('input[type=checkbox]'))
      .toHaveCount(2);
  });

  test('pause and resume round-trip', async ({ page }) => {
    await authedPage(page);
    const pauseBtn = page.getByRole('button', { name: 'Pause', exact: true });
    await expect(pauseBtn).toBeVisible({ timeout: 15_000 });
    await pauseBtn.click();
    const resumeBtn = page.getByRole('button', { name: 'Resume', exact: true });
    await expect(resumeBtn).toBeVisible({ timeout: 30_000 }); // SSE refresh
    await expect(page.locator('body')).toContainText(/paused/i);
    await resumeBtn.click();
    await expect(pauseBtn).toBeVisible({ timeout: 30_000 });
    // authoritative check, not just the UI
    const ov = await (await api('/overview')).json();
    expect(ov.paused).toBeFalsy();
  });

  test('ad-hoc modal submits a goal and the workflow appears', async ({ page }) => {
    await authedPage(page);
    await page.getByRole('button', { name: '+ Ad-hoc' }).click();
    const goal = `E2E playwright smoke goal ${Date.now()} (no-op)`;
    await page.getByPlaceholder('What should the orchestrator achieve?')
              .fill(goal);
    await page.getByPlaceholder('owner/name').fill('massimorofi/claudio');
    await page.getByRole('button', { name: 'Start workflow' }).click();
    await expect(page.getByPlaceholder('What should the orchestrator achieve?'))
           .toHaveCount(0, { timeout: 15_000 });
    let wfId = '';
    await expect
      .poll(async () => {
        const wfs = await (await api('/workflows')).json();
        const wf = wfs.find((w: { goal: string }) => w.goal === goal);
        if (wf) wfId = wf.workflow_id;
        return !!wfId;
      }, { timeout: 30_000 })
      .toBeTruthy();
    // Fire-and-forget cancel so the planner does not spend LLM budget on a
    // no-op goal. Waiting for it to apply would queue behind the very
    // planning call it is meant to prevent; issuing it immediately usually
    // lands in the same drain cycle as the adhoc command, before planning.
    await command('cancel', wfId);
  });

  test('question inbox: answering resumes the task', async ({ page }) => {
    test.skip(!process.env.E2E_SEED_QUESTION,
              'set E2E_SEED_QUESTION=1 (needs docker exec on the planner)');
    const stamp = Date.now();
    const QK = `e2e-q-${stamp}`;
    const wfId = `e2e-q-wf-${stamp}`;
    const tId = `e2e-q-task-${stamp}`;
    sql(`INSERT INTO workflows(workflow_id,project_id,source,goal,status)
         VALUES('${wfId}',1,'adhoc','e2e seeded question','running');
         INSERT INTO tasks(task_id,workflow_id,sequence_index,depends_on,
           title,objective,acceptance,brief_json,status,attempt,max_attempts)
         VALUES('${tId}','${wfId}',1,'[]','e2e question task','o','a',
           '{"objective":"o","acceptance":"a","run":["echo x"],
             "writable":["*.py"],"repo":"e2e/nonexistent","max_wall_s":60}',
           'waiting_input',1,3);
         INSERT INTO questions(task_id,attempt,question,options,status,
           idempotency_key)
         VALUES('${tId}',1,'E2E-${stamp}: pick a color','["red","blue"]',
           'open','${QK}');`);
    try {
      await authedPage(page);
      await page.getByRole('button', { name: 'Questions' }).click();
      // scope to OUR card: the deepest div containing both our question text
      // and a form is the Card itself (other open questions may exist)
      const card = page.locator('div')
                       .filter({ hasText: `E2E-${stamp}: pick a color` })
                       .filter({ has: page.locator('form') })
                       .last();
      await expect(card.getByText(`E2E-${stamp}: pick a color`))
             .toBeVisible({ timeout: 15_000 });
      await card.getByPlaceholder('Type an answer…').fill('blue');
      await card.getByRole('button', { name: 'Answer' }).click();
      // poll the DB directly: the answer command's drain can lag behind any
      // planning call still running in the planner cycle
      await expect
        .poll(() => sql(`SELECT status FROM questions WHERE
                           idempotency_key='${QK}';`),
              { timeout: 300_000 })
        .toBe('answered');
      // cancel the seeded workflow so the now-ready task is never dispatched
      await command('cancel', wfId);
      const rows = sql(
        `SELECT status||':'||COALESCE(answer,'') FROM questions
           WHERE idempotency_key='${QK}';
         SELECT status FROM tasks WHERE task_id='${tId}';`)
        .split('\n');
      expect(rows[0]).toBe('answered:blue');
      expect(['ready', 'cancelled', 'dispatched']).toContain(rows[1]);
    } finally {
      sql(`DELETE FROM questions WHERE idempotency_key='${QK}';
           DELETE FROM tasks WHERE task_id='${tId}';
           DELETE FROM workflows WHERE workflow_id='${wfId}';`);
    }
  });

  test('agents page: measured service health separated from executor registry', async ({ page }) => {
    // authoritative measurement straight from the API, so the assertion is
    // about a real probe result and never about a placeholder string
    const body = await (await api('/services')).json();
    const rows = body.services as { name: string; status: string }[];
    expect(rows.length).toBeGreaterThan(0);

    await authedPage(page);
    await page.getByRole('button', { name: 'Agents & health' }).click();

    // the two questions stay in two separate panels
    await expect(page.getByText('Deployment service health')).toBeVisible();
    await expect(page.getByText('Executor registry')).toBeVisible();

    // header reports a measured count, e.g. "5 of 7 services up" (polled so a
    // status flipping between the two reads cannot flake the assertion)
    await expect
      .poll(async () => {
        const fresh = await (await api('/services')).json();
        const header = await page
          .getByText(/\d+ of \d+ services up/).first().textContent();
        const freshUp = fresh.services
          .filter((s: { status: string }) => s.status === 'up').length;
        return header === `${freshUp} of ${fresh.services.length} services up`;
      }, { timeout: 20_000, message: 'header does not report the measured up count' })
      .toBeTruthy();

    // every service row carries the measured status badge the API reported
    // (scoped to the health table so a random executor id can't match a name)
    const LABEL: Record<string, string> = {
      up: 'Up', stale: 'Stale', down: 'Down', unconfigured: 'Not configured',
    };
    const healthRows = page.getByRole('table').first().getByRole('row');
    for (const svc of rows) {
      const row = healthRows.filter({ hasText: svc.name }).first();
      await expect(row).toContainText(LABEL[svc.status] ?? svc.status);
    }

    // the old "we cannot know" placeholder is gone from the page entirely
    await expect(page.locator('body')).not.toContainText('not exposed');

    // registry online/expired uses the API threshold, not a hardcoded 60s
    const ov = await (await api('/overview')).json();
    const threshold = ov.executor_offline_after_s;
    expect(typeof threshold).toBe('number');
    await expect(page.getByText(new RegExp(`online in ${threshold}s`)))
      .toBeVisible();
  });

  test('SSE resumes from Last-Event-ID', async () => {
    // max_events bounds the stream so the request completes
    const r = await fetch(
      `${API}/api/v1/events?token=${encodeURIComponent(TOKEN)}&max_events=3`,
      { headers: { 'Last-Event-ID': '1' } });
    expect(r.status).toBe(200);
    const body = await r.text();
    const ids = [...body.matchAll(/^id: (\d+)$/gm)].map((m) => Number(m[1]));
    expect(ids.length).toBeGreaterThan(0);
    expect(Math.min(...ids)).toBeGreaterThan(1);
  });

  /* ------------------------------------------------------- UI v2 (task 7) */

  test('outbox API: newest-first, bounded to 20, previews only', async () => {
    const body = await (await api('/outbox?limit=50')).json();
    expect(body.order).toBe('newest_first');
    expect(body.items.length).toBeLessThanOrEqual(body.max_limit);
    expect(body.max_limit).toBe(20);
    for (const item of body.items) {
      expect(item).not.toHaveProperty('payload'); // list rows carry `preview`
      expect(typeof item.preview).toBe('string');
    }
    const ids = body.items.map((i: { outbox_id: number }) => i.outbox_id);
    expect(ids).toEqual([...ids].sort((a, b) => b - a));
  });

  test('outbox detail API: full payload, redacted', async () => {
    const list = await (await api('/outbox')).json();
    test.skip(list.items.length === 0, 'no outbox rows to inspect');
    const d = await (await api(`/outbox/${list.items[0].outbox_id}`)).json();
    expect(d).toHaveProperty('payload_text');
    expect(d).toHaveProperty('attempts');
    expect(JSON.stringify(d)).not.toContain('clams_api_token');
  });

  test('ops API: allowlist catalog only', async () => {
    const body = await (await api('/ops')).json();
    expect(Array.isArray(body.operations)).toBeTruthy();
    for (const op of body.operations) {
      expect(typeof op.operation_id).toBe('string');
      expect(Array.isArray(op.allowed_targets)).toBeTruthy();
      expect(op).not.toHaveProperty('argv'); // only the display label is public
    }
    // a free-form command is refused before any process starts
    const bad = await api('/ops/run', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      data: JSON.stringify({ operation_id: 'rm -rf /' }),
    });
    expect(bad.status()).toBe(422);
  });

  test('activity page: alert filters and outbox dialog', async ({ page }) => {
    await authedPage(page);
    await page.getByRole('button', { name: 'Activity & alerts' }).click();

    // Alerts tab is the default and exposes the status + severity filters
    await expect(page.getByRole('tab', { name: 'Alerts' })).toBeVisible();
    await expect(page.getByRole('radio', { name: 'Acknowledged' })).toBeVisible();
    await expect(page.getByLabel('Severity')).toBeVisible();
    await expect(page.getByText(/Informational/)).toBeVisible();

    // Outbox tab: bounded newest-first table with a Queued column
    await page.getByRole('tab', { name: 'Outbox messages' }).click();
    await expect(page.getByRole('columnheader', { name: 'Queued' })).toBeVisible();
    await expect(page.getByRole('columnheader', { name: 'Delivery status' })).toBeVisible();

    const rows = page.getByRole('table').last().getByRole('row');
    expect(await rows.count()).toBeLessThanOrEqual(21); // header + <=20 rows
    if (await page.getByRole('button', { name: /Open outbox message/ }).count()) {
      await page.getByRole('button', { name: /Open outbox message/ }).first().click();
      const dialog = page.getByRole('dialog');
      await expect(dialog).toBeVisible();
      await expect(dialog.getByText('Full payload')).toBeVisible();
      await expect(dialog.getByText(/Status \/ error/)).toBeVisible();
      await page.keyboard.press('Escape');
      await expect(dialog).toHaveCount(0);
    }
  });

  test('claudio frame page: reload + open separately, no token in src', async ({ page }) => {
    await authedPage(page);
    await page.getByRole('button', { name: 'Claudio UI' }).click();
    await expect(page.getByRole('button', { name: 'Reload Claudio UI frame' })).toBeVisible();
    const link = page.getByRole('link', { name: 'Open separately' });
    if (await link.count()) {
      const href = await link.first().getAttribute('href');
      expect(href ?? '').not.toContain('token');
    }
    const frame = page.getByTitle('Claudio UI');
    if (await frame.count()) {
      expect(await frame.first().getAttribute('src')).not.toContain('token');
    }
  });

  test('cli runner: selection only, no free-text command', async ({ page }) => {
    await authedPage(page);
    await page.getByRole('button', { name: 'CLI runner' }).click();
    const opSelect = page.getByLabel('Operation', { exact: true });
    await expect(opSelect).toBeVisible();
    // the page offers no text field at all: commands cannot be typed
    expect(await page.locator('main input[type="text"], main textarea').count()).toBe(0);
    const options = await opSelect.locator('option').allTextContents();
    expect(options.length).toBeGreaterThan(1);
    await opSelect.selectOption({ index: 1 });
    await expect(page.getByRole('button', { name: /^Run/ })).toBeEnabled();
  });
});
