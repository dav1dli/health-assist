// Headless smoke over every route for each role (run by tests/web/run_web_test.sh inside the
// Playwright image, in the network namespace of the runner that serves the app on loopback
// ports with HEALTH_DEV_IDENTITY). Synthetic data only.
//
// For every page: no console errors or page errors, no failed API call (status >= 400)
// except the 403s a check provokes on purpose, no screen left loading, and exactly the menu
// items of the role. Every rendered chart has at least two labelled ticks per axis whose labels
// do not overlap; the admin role also opens every chart in every window. SCREENSHOTS=1 writes full-page PNGs (desktop 1366 px and phone 390 px)
// to ./screenshots.

import { chromium } from 'playwright';
import { mkdirSync } from 'node:fs';

const SHOTS = process.env.SCREENSHOTS === '1';
if (SHOTS) mkdirSync('screenshots', { recursive: true });

const day = offset => { const date = new Date(); date.setUTCDate(date.getUTCDate() + offset); return date.toISOString().slice(0, 10); };
const YESTERDAY = day(-1);
const LAST_WEEK = day(-6);
const APP_MENU = ['overview', 'labs', 'documents', 'intake', 'clinical-stats', 'activity', 'sleep', 'body', 'profile'];
const ADMIN_MENU = [...APP_MENU, 'data', 'operations', 'access', 'device-sync'];

const APP_ROUTES = [
  ['overview', '/'],
  ['labs', '/clinical/labs'],
  ['lab-glucose', '/clinical/labs/lab.synthetic.glucose'],
  ['lab-glucose-unverified', '/clinical/labs/lab.synthetic.glucose?unverified=1'],
  ['documents', '/clinical/documents'],
  ['document-pdf', 'DOC:lab-a.pdf', { wait: 'canvas' }],
  ['document-markdown', 'DOC:lab-a.md'],
  ['document-upload', 'DOC:synthetic-upload.pdf', { wait: 'canvas' }],
  ['document-first', 'DOC:*'],
  ['intake', '/clinical/intake'],
  ['clinical-stats', '/clinical/stats'],
  ['clinical-stats-mapping', '/clinical/stats/mapping'],
  ['activity-week', '/wellbeing/activity'],
  ['activity-steps-day', `/wellbeing/activity?metric=steps&window=day&anchor=${YESTERDAY}`],
  ['activity-year', '/wellbeing/activity?window=year'],
  ['activity-workouts-month', '/wellbeing/activity?metric=workouts&window=month'],
  ['activity-workouts-day', `/wellbeing/activity?metric=workouts&window=day&anchor=${YESTERDAY}`],
  ['sleep-week', '/wellbeing/sleep'],
  ['sleep-day', `/wellbeing/sleep?window=day&anchor=${LAST_WEEK}`],
  ['sleep-month', '/wellbeing/sleep?window=month'],
  ['sleep-10y', '/wellbeing/sleep?window=10y'],
  ['body-weight', '/wellbeing/body/weight'],
  ['body-weight-day', `/wellbeing/body/weight?window=day&anchor=${day(-2)}`],
  ['body-composition', '/wellbeing/body/composition'],
  ['body-blood-pressure', '/wellbeing/body/blood-pressure'],
  ['body-heart-rate', '/wellbeing/body/heart-rate'],
  ['body-heart-rate-month', '/wellbeing/body/heart-rate?window=month'],
  ['body-spo2', '/wellbeing/body/spo2'],
  ['profile', '/profile'],
];
// Every chart in every window (web-app.md §8.1 axes): visited by the admin role on desktop and phone.
const CHART_ROUTES = [
  ...['day', 'week', 'month', 'year', '3y', '10y'].flatMap(window => [
    [`chart-activity-${window}`, `/wellbeing/activity?metric=steps&window=${window}&anchor=${YESTERDAY}`],
    [`chart-sleep-${window}`, `/wellbeing/sleep?window=${window}&anchor=${window === 'day' ? LAST_WEEK : YESTERDAY}`],
    [`chart-weight-${window}`, `/wellbeing/body/weight?window=${window}&anchor=${window === 'day' ? day(-2) : YESTERDAY}`],
    [`chart-composition-${window}`, `/wellbeing/body/composition?window=${window}&anchor=${YESTERDAY}`],
    [`chart-heart-rate-${window}`, `/wellbeing/body/heart-rate?window=${window}&anchor=${YESTERDAY}`],
    [`chart-spo2-${window}`, `/wellbeing/body/spo2?window=${window}&anchor=${YESTERDAY}`],
    ...(window === 'day' ? [] : [[`chart-blood-pressure-${window}`, `/wellbeing/body/blood-pressure?window=${window}&anchor=${YESTERDAY}`]]),
  ]),
];

const ADMIN_ROUTES = [
  ['admin-intake-old-address', '/admin/intake'],
  ['admin-intake-detail', 'INTAKE'],
  ['admin-data', '/admin/data'],
  ['admin-operations', '/admin/operations'],
  ['admin-job', 'JOB'],
  ['admin-access', '/admin/access'],
  ['admin-device-sync', '/admin/device-sync'],
  ['admin-subject-alex', '/overview?subject=alex'],
];

const failures = [];
const fail = (where, message) => { failures.push(`${where}: ${message}`); console.log(`  ✗ ${where}: ${message}`); };

async function settle(page, wait) {
  await page.waitForLoadState('networkidle', { timeout: 20000 }).catch(() => {});
  await page.waitForFunction(() => !document.querySelector('.state-loading'), null, { timeout: 15000 }).catch(() => {});
  if (wait) await page.waitForSelector(wait, { timeout: 15000 }).catch(() => {});
  await page.waitForLoadState('networkidle', { timeout: 10000 }).catch(() => {});
}

async function open(browser, port, viewport = { width: 1366, height: 900 }) {
  const context = await browser.newContext({ viewport, baseURL: `http://127.0.0.1:${port}`, timezoneId: 'Europe/Berlin', locale: 'en-GB' });
  const page = await context.newPage();
  const log = { console: [], api: [] };
  page.on('console', message => { if (message.type() === 'error') log.console.push(message.text()); });
  page.on('pageerror', error => log.console.push(`pageerror: ${error.message}`));
  page.on('response', response => {
    const url = new URL(response.url());
    if (url.pathname.startsWith('/api/') && response.status() >= 400) log.api.push(`${response.status()} ${response.request().method()} ${url.pathname}${url.search}`);
  });
  page.on('requestfailed', request => {
    const url = new URL(request.url());
    const error = request.failure()?.errorText ?? '';
    if (url.pathname.startsWith('/api/') && !error.includes('ERR_ABORTED')) log.api.push(`failed ${url.pathname}: ${error}`);
  });
  return { context, page, log };
}

async function visit(session, role, name, path, options = {}, shots = []) {
  const { page, log } = session;
  log.console.length = 0;
  log.api.length = 0;
  const where = `${role} ${name}`;
  try {
    await page.goto(path, { waitUntil: 'domcontentloaded' });
    await settle(page, options.wait);
  } catch (error) {
    fail(where, `navigation: ${error.message}`);
    return;
  }
  const allowed = options.allow ?? [];
  for (const entry of log.api) if (!allowed.some(pattern => entry.startsWith(pattern))) fail(where, `API ${entry}`);
  for (const entry of log.console) {
    if (/Download the React DevTools/.test(entry)) continue;
    if (allowed.length && entry.startsWith('Failed to load resource')) continue;  // the API response is checked above
    fail(where, `console ${entry}`);
  }
  if (await page.locator('.state-loading').count()) fail(where, 'still loading');
  if (options.text && !(await page.getByText(options.text, { exact: false }).count())) fail(where, `missing text "${options.text}"`);
  if (options.menu) {
    const ids = await page.locator('[data-menu]').evaluateAll(nodes => nodes.map(node => node.getAttribute('data-menu')));
    if (JSON.stringify(ids) !== JSON.stringify(options.menu)) fail(where, `menu ${ids.join(',')} != ${options.menu.join(',')}`);
  }
  if (await page.locator('.banner-error').count()) fail(where, `error banner: ${await page.locator('.banner-error').first().innerText()}`);
  await checkCharts(page, where);
  if (SHOTS) for (const suffix of shots) await page.screenshot({ path: `screenshots/${role}--${name}${suffix}.png`, fullPage: true });
  console.log(`  ✓ ${where}`);
}

/** Every rendered chart (web-app.md §8.1) has at least two labelled ticks on each axis, and the labels of
 * one axis do not overlap. Returns the number of charts checked. */
async function checkCharts(page, where) {
  const charts = await page.locator('[data-chart]').evaluateAll(figures => figures.map(figure => {
    const boxes = axis => [...figure.querySelectorAll(`[data-tick="${axis}"]`)].filter(node => node.textContent.trim())
      .map(node => { const box = node.getBoundingClientRect(); return { left: box.left, right: box.right, top: box.top, bottom: box.bottom, text: node.textContent }; });
    const overlaps = (items, start, end) => {
      const sorted = [...items].sort((a, b) => a[start] - b[start]);
      return sorted.slice(1).flatMap((item, index) => item[start] < sorted[index][end] - 0.5 ? [`${sorted[index].text}/${item.text}`] : []);
    };
    const x = boxes('x'), y = boxes('y');
    return { label: figure.getAttribute('aria-label'), x: x.length, y: y.length, overlapX: overlaps(x, 'left', 'right'), overlapY: overlaps(y, 'top', 'bottom') };
  }));
  for (const chart of charts) {
    if (chart.x < 2 || chart.y < 2) fail(where, `chart "${chart.label}" has ${chart.x} x and ${chart.y} y tick labels (needs 2 each)`);
    if (chart.overlapX.length) fail(where, `chart "${chart.label}" x labels overlap: ${chart.overlapX.join(', ')}`);
    if (chart.overlapY.length) fail(where, `chart "${chart.label}" y labels overlap: ${chart.overlapY.join(', ')}`);
  }
  return charts.length;
}

async function ids(page) {
  const intake = await page.evaluate(() => fetch('/api/intake/queue').then(response => response.json()));
  const jobs = await page.evaluate(() => fetch('/api/admin/jobs').then(response => response.json()));
  const done = jobs.items.find(job => job.state === 'succeeded') ?? jobs.items[0];
  return { INTAKE: `/clinical/intake/${intake.items[0].document_id}`, JOB: `/admin/operations/jobs/${done.id}` };
}

async function role(browser, { name, port, menu, admin, mobile, shots = true, charts = false }) {
  console.log(`== ${name} (port ${port})`);
  const session = await open(browser, port);
  const phone = mobile ? await open(browser, port, { width: 390, height: 844 }) : null;
  const routes = [...APP_ROUTES, ...(admin ? ADMIN_ROUTES : ADMIN_ROUTES.filter(([key]) => !['admin-intake-detail', 'admin-job', 'admin-subject-alex'].includes(key))),
    ...(charts ? CHART_ROUTES : [])];
  await session.page.goto('/');
  await settle(session.page);
  const lookup = admin ? await ids(session.page) : {};
  const documents = await session.page.evaluate(() => fetch('/api/clinical/documents').then(response => response.json()));
  for (const item of documents.items) lookup[`DOC:${item.filename}`] = `/clinical/documents/${item.document_id}`;
  if (documents.items.length) lookup['DOC:*'] = `/clinical/documents/${documents.items[documents.items.length - 1].document_id}`;
  for (const [key, rawPath, options = {}] of routes) {
    if (rawPath.startsWith('DOC:') && !lookup[rawPath]) continue;  // not a document of this role's subject
    const path = lookup[rawPath] ?? rawPath;
    const forbidden = !admin && path.startsWith('/admin') && !path.startsWith('/admin/intake');  // former intake address
    const opts = { ...options, menu, ...(forbidden ? { text: 'Not available for your role' } : {}) };
    await visit(session, name, key, path, opts, shots ? [''] : []);
    if (phone) await visit(phone, name, key, path, { ...opts, menu: undefined }, ['--phone']);
  }
  return session;
}

async function interactions(browser) {
  console.log('== interactions');
  // Mobile menu opens, is keyboard closable and lists the role's items.
  const phone = await open(browser, 8603, { width: 390, height: 844 });
  await phone.page.goto('/');
  await settle(phone.page);
  await phone.page.getByRole('button', { name: 'Open menu' }).click();
  await phone.page.waitForTimeout(300);
  if (SHOTS) await phone.page.screenshot({ path: 'screenshots/user--menu-open--phone.png' });
  await phone.page.keyboard.press('Escape');
  if (await phone.page.locator('.sidebar.open').count()) fail('user phone menu', 'Escape did not close the menu');
  else console.log('  ✓ user phone menu');
  await phone.context.close();

  // Reader: no write controls; the backend refuses writes anyway (403).
  const reader = await open(browser, 8604);
  await visit(reader, 'reader', 'profile-readonly', '/profile', { text: 'View only' });
  if (await reader.page.getByRole('button', { name: /^Save/ }).count()) fail('reader profile', 'save buttons visible');
  await visit(reader, 'reader', 'body-readonly', '/wellbeing/body/weight');
  if (await reader.page.locator('summary', { hasText: 'Add a measurement' }).count()) fail('reader body', 'measurement form visible');
  const status = await reader.page.evaluate(() => fetch('/api/wellbeing/body/measurements', { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ measurement: 'body_weight', day: new Date().toISOString().slice(0, 10), value: '70' }) }).then(response => response.status));
  if (status !== 403) fail('reader write', `expected 403, got ${status}`); else console.log('  ✓ reader write refused (403)');
  // pdf.js image decoders (JBIG2 scans, JPEG 2000) are served from the app origin and the CSP
  // lets them compile; without them such PDF pages render blank.
  const decoder = await reader.page.evaluate(() => fetch('/pdfjs/wasm/jbig2.wasm').then(async response =>
    ({ status: response.status, type: response.headers.get('content-type'), csp: response.headers.get('content-security-policy'),
       magic: Array.from(new Uint8Array(await response.arrayBuffer()).slice(0, 4)).join(',') })));
  if (decoder.status !== 200 || decoder.magic !== '0,97,115,109' || !decoder.csp.includes("'wasm-unsafe-eval'"))
    fail('pdf decoders', JSON.stringify({ ...decoder, csp: undefined })); else console.log('  ✓ pdf.js decoders served');
  await visit(reader, 'reader', 'intake-readonly', '/clinical/intake');
  if (await reader.page.getByRole('heading', { name: 'Upload documents' }).count()) fail('reader intake', 'upload box visible');
  const upload = await reader.page.evaluate(() => fetch('/api/intake/uploads?filename=x.md', { method: 'POST',
    headers: { 'Content-Type': 'application/octet-stream' }, body: 'synthetic' }).then(response => response.status));
  if (upload !== 403) fail('reader upload', `expected 403, got ${upload}`); else console.log('  ✓ reader upload refused (403)');
  const admin = await reader.page.evaluate(() => fetch('/api/admin/jobs').then(response => response.status));
  if (admin !== 403) fail('reader admin API', `expected 403, got ${admin}`); else console.log('  ✓ reader admin API refused (403)');
  await reader.context.close();

  // User: an intake upload through the file picker lands in the queue.
  const user = await open(browser, 8603);
  await visit(user, 'user', 'intake-upload', '/clinical/intake');
  await user.page.locator('input[type=file]').setInputFiles({ name: 'smoke-upload.md', mimeType: 'text/markdown',
    buffer: Buffer.from('# Synthetic smoke upload\nMarker 4.2 mmol/L\n') });
  await user.page.getByText('uploaded', { exact: true }).waitFor({ timeout: 10000 }).catch(() => {});
  if (!(await user.page.getByRole('link', { name: 'smoke-upload.md' }).count())) fail('user intake upload', 'no upload result');
  else console.log('  ✓ user intake upload');
  if (SHOTS) await user.page.screenshot({ path: 'screenshots/user--intake-uploaded.png', fullPage: true });

  // User: the revision history of an upload and the answer boxes for its open questions.
  const queue = await user.page.evaluate(() => fetch('/api/intake/queue').then(response => response.json()));
  const revised = queue.items.find(item => item.filename === 'pending-review.pdf');
  if (!revised) fail('user intake revisions', 'seeded upload not in the queue');
  else {
    await visit(user, 'user', 'intake-revisions', `/clinical/intake/${revised.document_id}`, { text: 'Revisions (2)' });
    if (!(await user.page.getByText('You answered:').count())) fail('user intake revisions', 'answered-but-open question not marked');
    if (!(await user.page.getByText('still open', { exact: true }).count())) fail('user intake revisions', 'no answer outcome');
    await user.page.getByRole('button', { name: /Answer the questions/ }).click();
    const boxes = await user.page.locator('dialog[open] fieldset.answers textarea').count();
    if (boxes !== 1) fail('user intake answers', `expected 1 answer box, got ${boxes}`);
    else console.log('  ✓ user intake revisions and answer boxes');
    if (SHOTS) await user.page.screenshot({ path: 'screenshots/user--intake-answers.png', fullPage: true });
    await user.page.keyboard.press('Escape');
  }

  // User: a manual measurement, then a profile conflict (someone else saves first).
  await visit(user, 'user', 'body-composition-form', '/wellbeing/body/composition');
  await user.page.getByText('Add a measurement').click();
  await user.page.getByLabel('Value (%)').fill('20.5');
  await user.page.getByRole('button', { name: 'Save', exact: true }).click();
  await user.page.getByText('Saved 20.5').waitFor({ timeout: 10000 }).catch(() => fail('user measurement', 'no saved notice'));
  await settle(user.page);
  if (SHOTS) await user.page.screenshot({ path: 'screenshots/user--measurement-saved.png', fullPage: true });
  console.log('  ✓ user measurement saved');
  // Workout heart rate: the seed stores the track as [epoch ms, bpm] pairs (as the legacy
  // importer did); opening it must draw a chart, raise no page error and not blank the app.
  await visit(user, 'user', 'activity-workout', `/wellbeing/activity?metric=steps&window=day&anchor=${YESTERDAY}`);
  const heartRate = user.page.getByRole('button', { name: 'Heart rate', exact: true }).first();
  if (!(await heartRate.count())) fail('user workout heart rate', 'no workout "Heart rate" button');
  else {
    await heartRate.click();
    await user.page.locator('figure[aria-label="Workout heart rate"] svg path').first().waitFor({ timeout: 10000 })
      .catch(() => fail('user workout heart rate', 'no heart-rate line drawn'));
    await settle(user.page);
    if (!(await checkCharts(user.page, 'user workout heart rate'))) fail('user workout heart rate', 'no chart');
    const errors = user.log.console.filter(entry => !/Download the React DevTools/.test(entry));
    if (errors.length) fail('user workout heart rate', `console ${errors.join('; ')}`);
    if (user.log.api.length) fail('user workout heart rate', `API ${user.log.api.join('; ')}`);
    if (await user.page.locator('.banner-error').count()) fail('user workout heart rate', 'error banner');
    if (!(await user.page.locator('#sidebar [data-menu]').count()) || !(await user.page.getByRole('heading', { name: 'Activity', level: 1 }).count())) {
      fail('user workout heart rate', 'the app went blank');
    }
    if (SHOTS) await user.page.screenshot({ path: 'screenshots/user--activity-workout-heart-rate.png', fullPage: true });
    console.log('  ✓ user workout heart rate');
  }
  // Sleep timing and stage coverage (wellbeing.md §4.2): the seed gives the night 6 days ago a
  // 2-hour stage gap (low_coverage), so the day view names the reason and its bar is faded.
  await visit(user, 'user', 'sleep-day-timing', `/wellbeing/sleep?window=day&anchor=${LAST_WEEK}`);
  {
    const where = 'user sleep timing and coverage';
    const main = await user.page.locator('main').innerText();
    for (const label of ['In bed', 'Fell asleep', 'Woke up', 'Asleep span', 'Stage coverage', 'Faded in charts and tables: stages cover']) {
      if (!main.includes(label)) fail(where, `missing "${label}"`);
    }
    if (/partial/i.test(main)) fail(where, 'the page still says "partial"');
    if (!/Faded: stage coverage below 80 %/.test(main)) fail(where, 'no faded-bar legend');
    if (!(await user.page.locator('table.data-table tr.faded').count())) fail(where, 'no faded table row');
    const bar = user.page.locator('figure.chart rect[opacity="0.45"]').first();
    const box = await bar.boundingBox().catch(() => null);
    if (!box) fail(where, 'no faded bar');
    else {
      await user.page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
      const readout = await bar.locator('xpath=ancestor::figure[1]').locator('.chart-readout').innerText();
      if (!/faded: stages cover \d+(\.\d)? % of the main session/.test(readout)) fail(where, `hover readout without the reason: ${readout}`);
    }
    await visit(user, 'user', 'overview-sleep', '/');
    const tile = await user.page.locator('.tile', { hasText: 'Last night' }).innerText();
    if (!/asleep \d\d:\d\d–\d\d:\d\d/.test(tile)) fail(where, `overview tile without fell asleep–woke up: ${tile}`);
    if (!failures.some(item => item.startsWith(where))) console.log(`  ✓ ${where}`);
  }
  await visit(user, 'user', 'profile-edit', '/profile');
  await user.page.evaluate(async () => {
    const goals = await fetch('/api/profile/activity-goals').then(response => response.json());
    await fetch('/api/profile/activity-goals', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ move_kcal: 400, steps: 9000, expected_revision: goals.revision }) });
  });
  user.log.api.length = 0;
  await user.page.getByLabel('Steps').fill('12000');
  await user.page.getByRole('button', { name: 'Save goals' }).click();
  await user.page.getByText('Someone else changed this profile').waitFor({ timeout: 10000 })
    .then(() => console.log('  ✓ user profile conflict shown'), () => fail('user profile conflict', 'no conflict notice'));
  if (user.log.api.some(entry => !entry.startsWith('409 POST /api/profile/activity-goals'))) fail('user profile conflict', user.log.api.join('; '));
  if (SHOTS) await user.page.screenshot({ path: 'screenshots/user--profile-conflict.png', fullPage: true });
  await user.page.getByRole('button', { name: 'Reload' }).click();
  await settle(user.page);
  await user.context.close();

  // Admin: deletion dialog (typed filename) and the access editor, without changing data.
  const admin2 = await open(browser, 8602);
  await visit(admin2, 'admin', 'data-delete-dialog', '/admin/data');
  await admin2.page.getByRole('row', { name: /synthetic-upload\.pdf/ }).getByRole('button', { name: /Delete/ }).click();
  await admin2.page.getByText('Type the filename').waitFor({ timeout: 10000 }).catch(() => fail('admin delete dialog', 'no plan'));
  await admin2.page.getByLabel(/Type the filename/).fill('wrong.pdf');
  if (SHOTS) await admin2.page.screenshot({ path: 'screenshots/admin--data-delete-dialog.png' });
  if (await admin2.page.getByRole('button', { name: 'Delete document' }).isEnabled()) fail('admin delete dialog', 'delete enabled with a wrong filename');
  await admin2.page.keyboard.press('Escape');
  console.log('  ✓ admin delete dialog');
  await visit(admin2, 'admin', 'access-edit', '/admin/access');
  await admin2.page.getByRole('row', { name: /reader@example\.com/ }).getByRole('button', { name: 'Edit' }).click();
  await admin2.page.getByRole('dialog').waitFor();
  if (SHOTS) await admin2.page.screenshot({ path: 'screenshots/admin--access-edit-dialog.png' });
  await admin2.page.keyboard.press('Escape');
  console.log('  ✓ admin access dialog');
  // Device sync: save the address, connect a phone, the pairing dialog shows the QR code once.
  await visit(admin2, 'admin', 'device-sync-pair', '/admin/device-sync');
  await admin2.page.getByLabel('Address phones upload to').fill('https://host.example.ts.net:8445');
  await admin2.page.getByRole('button', { name: 'Save' }).click();
  await admin2.page.getByRole('button', { name: 'Create connection' }).click();
  const pairing = admin2.page.getByRole('dialog', { name: 'Pair the phone' });
  await pairing.waitFor({ timeout: 10000 }).catch(() => fail('admin device sync', 'no pairing dialog'));
  const qr = pairing.locator('img.pairing-qr');
  await qr.waitFor({ timeout: 5000 }).catch(() => {});
  if (!(await qr.evaluate(img => img.complete && img.naturalWidth > 0).catch(() => false))) fail('admin device sync', 'QR code not rendered');
  if (!(await pairing.locator('a[href^="puls://pair?"]').count())) fail('admin device sync', 'no pairing link');
  if (SHOTS) await admin2.page.screenshot({ path: 'screenshots/admin--device-sync-pairing.png' });
  await pairing.getByRole('button', { name: 'Done' }).click();
  await admin2.page.getByRole('row', { name: /iPhone/ }).waitFor({ timeout: 10000 }).catch(() => fail('admin device sync', 'phone not listed'));
  console.log('  ✓ admin device sync pairing');
  await admin2.context.close();
}

async function gates(browser) {
  console.log('== gates');
  const none = await open(browser, 8605);
  await visit(none, 'no-role', 'no-access', '/', { text: 'stranger@example.com', menu: [] }, ['']);
  if (!(await none.page.getByRole('heading', { name: 'No access' }).count())) fail('no-role', 'no "No access" page');
  await none.context.close();
  const down = await open(browser, 8606);
  await visit(down, 'db-down', 'unavailable', '/overview', { text: 'Database unavailable', menu: [] }, ['']);
  await down.context.close();
  const empty = await open(browser, 8607);
  for (const [key, path, text] of [['overview', '/', 'schema_empty'], ['labs', '/clinical/labs', 'No lab results yet'], ['sleep', '/wellbeing/sleep', 'No sleep data'],
    ['documents', '/clinical/documents', 'No documents found'], ['operations', '/admin/operations', 'schema has not been initialized'], ['profile', '/profile', 'no subject']]) {
    await visit(empty, 'empty-schema', key, path, { text, menu: ADMIN_MENU, allow: ['409 GET /api/admin/jobs'] }, ['']);
  }
  await empty.context.close();
}

const browser = await chromium.launch();
try {
  await role(browser, { name: 'local-admin', port: 8601, menu: ADMIN_MENU, admin: true, shots: false });
  await role(browser, { name: 'admin', port: 8602, menu: ADMIN_MENU, admin: true, mobile: true, charts: true });
  await role(browser, { name: 'user', port: 8603, menu: APP_MENU, admin: false, mobile: true });
  await role(browser, { name: 'reader', port: 8604, menu: APP_MENU, admin: false });
  await interactions(browser);
  await gates(browser);
} catch (error) {
  fail('smoke', error.stack ?? String(error));
} finally {
  await browser.close();
}
if (failures.length) {
  console.log(`\n${failures.length} failure(s):\n${failures.join('\n')}`);
  process.exit(1);
}
console.log('\nall routes passed');
