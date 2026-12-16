// Run against an isolated local copy. See PARITY.md for credentials and limits.
'use strict';
const fs = require('node:fs/promises');
const path = require('node:path');
const {chromium} = require('../../packages/mailhub/ui/node_modules/playwright');
const env = process.env;
const snapshot = env.HOSTED_SNAPSHOT ? JSON.parse(require('node:zlib').gunzipSync(
  require('node:fs').readFileSync(env.HOSTED_SNAPSHOT))) : null;
const output = path.resolve(__dirname, '../../work/hosted-parity');
const desktop = {width: 1440, height: 960};
const mobile = {width: 390, height: 844};
const report = {status: 'failed', local: {}, hosted: {}, differences: [], uncovered: []};
const button = (root, name) => root.getByRole('button', {name, exact: true});
let phase = 'configuration';

function check(ok, code) {
  if (!ok) throw Object.assign(new Error(), {check: code});
}

function config() {
  check(env.LOCAL_ORIGIN && env.HOSTED_ORIGIN, 'origins-missing');
  const local = new URL(env.LOCAL_ORIGIN);
  const hosted = new URL(env.HOSTED_ORIGIN);
  check(env.LOCAL_ISOLATED === '1' && local.hostname === '127.0.0.1' &&
    local.protocol === 'http:' && local.port && local.port !== '8090', 'isolated-local-required');
  check(hosted.protocol === 'https:' && ['101.43.1.254', '127.0.0.1'].includes(hosted.hostname), 'hosted-address');
  for (const url of [local, hosted]) check(url.href === url.origin + '/', 'origin-only');
  check(env.LOCAL_COOKIE && (snapshot || env.HOSTED_USER && env.HOSTED_PASSWORD), 'credentials-missing');
  const tunnel = env.HOSTED_TUNNEL_PORT;
  if (tunnel) check(hosted.host === '101.43.1.254:8086' && /^[1-9]\d{0,4}$/.test(tunnel) &&
    Number(tunnel) <= 65535, 'tunnel-address');
  const limit = Number(env.PARITY_SAMPLE_LIMIT || 6);
  check(Number.isInteger(limit) && limit > 0 && limit <= 30, 'sample-limit');
  return {local, hosted, transport: tunnel ? 'https://127.0.0.1:' + tunnel : hosted.origin, limit};
}

// Every browser request is intercepted, including same-origin requests and popups.
// Read-only list/history queries use POST. Never allow refresh or an arbitrary POST.
function permitted(req, url, hosted) {
  if (req.method() === 'GET') {
    return /^\/workspace\/(?:assets\/[\w.-]+)?$/.test(url.pathname) ||
      (hosted && /^\/v1\/(account|offline)$/.test(url.pathname)) ||
      /^\/api\/workspace\/(status|chat|jobs|assistant|projects|outbox|gateway\/profiles|(?:mailbox\/messages|jobs|organize|outbox)\/[\w.-]+)$/.test(url.pathname);
  }
  if (req.method() !== 'POST') return false;
  if (url.pathname === '/api/workspace/chat/history') return req.postDataJSON().query === '';
  if (url.pathname !== '/api/workspace/mailbox/list') return false;
  const q = req.postDataJSON();
  return q.refresh === false && !q.folder && !q.query && !q.selected_only &&
    ['time', 'subject', 'thread', 'sender'].includes(q.group_by);
}

async function open(browser, side, url, transport = url.origin) {
  const hosted = side === 'hosted';
  const stats = report[side];
  Object.assign(stats, {blocked: 0, pageErrors: 0, failures: [], layout: {}, groups: {}, samples: []});
  const ctx = await browser.newContext({
    viewport: desktop, locale: 'zh-CN', timezoneId: 'Asia/Shanghai', acceptDownloads: false,
    serviceWorkers: 'block', ignoreHTTPSErrors: hosted && env.HOSTED_INSECURE_TLS === '1',
  });
  if (hosted && snapshot) {
    stats.transport = 'recorded-responses';
  } else if (hosted) {
    phase = 'hosted-login';
    const login = await ctx.request.post(transport + '/v1/auth/login', {
      maxRedirects: 0, headers: {Host: url.host, Origin: url.origin, 'X-MailHub-Client': 'workspace'},
      data: {identifier: env.HOSTED_USER, password: env.HOSTED_PASSWORD},
    });
    stats.loginStatus = login.status();
    check(login.ok(), 'core-login');
    const cookie = (await ctx.cookies(transport)).find(c => c.name === '__Host-mailhub');
    check(cookie?.secure && cookie.httpOnly, 'core-cookie');
    if (transport !== url.origin) await ctx.addCookies([{...cookie, domain: url.hostname}]);
  } else {
    await ctx.addCookies([{name: 'mailhub_workspace', value: env.LOCAL_COOKIE, httpOnly: true,
      domain: url.hostname, path: '/api/workspace', sameSite: 'Strict'}]);
  }
  const page = await ctx.newPage();
  const state = {page, side, stats};
  page.setDefaultTimeout(15000);
  page.on('pageerror', error => {
    stats.pageErrors++;
    stats.jsFault = [error.name, String(error.message).match(/^(?:Cannot read properties of (?:null|undefined) \(reading '\w+'\)|Minified React error #\d+|\w+ is not a function)/)?.[0],
      String(error.stack).match(/\.js:\d+:\d+/)?.[0]];
  });
  await ctx.routeWebSocket('**/*', socket => { stats.blocked++; return socket.close(); });
  await ctx.route('**/*', async route => {
    const req = route.request();
    const target = new URL(req.url());
    try {
      if (target.origin !== url.origin || !permitted(req, target, hosted)) {
        stats.blocked++;
        return await route.abort();
      }
      // Use the loopback tunnel only as transport. Preserve browser origin, Host,
      // cookies and session headers. Reject redirects before they can leave origin.
      if (hosted && snapshot) {
        const name = target.pathname;
        if (name.startsWith('/workspace/')) {
          const asset = snapshot[name];
          check(asset?.body && asset.headers?.['content-security-policy'], 'stage-asset-missing');
          return await route.fulfill({body:Buffer.from(asset.body,'base64'),headers:asset.headers});
        }
        const mode = name.endsWith('/mailbox/list') ? req.postDataJSON().group_by : '';
        const expanded = mode && req.postDataJSON().expanded;
        const data = snapshot[name + (mode ? ':' + mode : '') + (expanded ? ':' + expanded : '')];
        check(data !== undefined, 'uncaptured');
        if (name.startsWith('/api/') && req.headers()['x-mailhub-session'] !== 'offline-snapshot') {
          throw new Error('missing session');
        }
        if (mode) state.list = {...data, mode};
        if (name === '/api/workspace/status') {
          state.account = data.account?.email_address;
          stats.mailConnected = !!data.account?.connected;
          stats.gatewayReady = data.gateway?.status === 'ready';
        }
        return await route.fulfill({json:data});
      }
      const response = await route.fetch({
        url: transport + target.pathname + target.search, maxRedirects: 0, timeout: 90000,
        headers: {...await req.allHeaders(), host: url.host},
      });
      if (!response.ok()) {
        stats.failures.push(response.status());
        if (response.status() >= 300 && response.status() < 400) return await route.abort();
      } else if (target.pathname === '/api/workspace/mailbox/list') {
        state.list = {...await response.json(), mode: req.postDataJSON().group_by};
      } else if (target.pathname === '/api/workspace/status') {
        const status = await response.json();
        state.account = status.account?.email_address;
        stats.mailConnected = !!status.account?.connected;
        stats.gatewayReady = status.gateway?.status === 'ready';
      }
      await route.fulfill({response});
    } catch {
      if (!page.isClosed()) stats.failures.push('transport');
      await route.abort().catch(() => {});
    }
  });
  phase = side + '-workspace';
  await page.goto(url.origin + '/workspace/', {waitUntil: 'domcontentloaded'});
  if (hosted) {
    phase = 'hosted-account';
    await button(page, '平台账号').click();
    await page.getByRole('switch', {name: '长期授权'}).waitFor();
    await button(page, '关闭账号设置').click();
    stats.accountDialog = true;
  }
  phase = side + '-mail';
  await button(page, '邮件').click();
  await page.locator('.mb-row').first().waitFor({timeout: 90000});
  return state;
}

// Keep geometry and public UI labels. Mask all other text, images and embedded mail.
const privacy = `
  * { -webkit-text-fill-color: transparent !important; text-shadow: none !important; }
  *::placeholder { color: transparent !important; }
  iframe, img, canvas, video { visibility: hidden !important; }
  .resume-screening__brand *, .resume-screening__workspace-title, .resume-screening__view-toggle *,
  .mb-tabs *, .mb-modes *, .thread-tools *, .thread-history__head *, .thread-history__filters *,
  .tracker-tabs *, .project-calendar__nav *, .work-brief-actions *, .org-start *,
  .resume-screening__email-toolbar *, .resume-screening__email-body-toolbar *,
  .resume-screening__email-head a, .resume-screening__email-head button, .workspace-appearance-settings *,
  #resume-screening-mail-settings-heading, #resume-screening-ai-settings-heading {
    -webkit-text-fill-color: currentColor !important;
  }
  .mb-row > span, .mb-description, .resume-screening__email-head h2,
  .resume-screening__email-meta dd, .thread-row__open strong, .resume-screening__chat-message p {
    background: linear-gradient(#dae0e9, #dae0e9) left center/78% 9px no-repeat !important;
  }
`;

async function capture(state, name, focus, narrow = false) {
  const {page, side, stats} = state;
  for (const size of narrow ? [desktop, mobile] : [desktop]) {
    const key = name + '-' + size.width;
    await page.setViewportSize(size);
    await page.locator(focus).first().evaluate(el => el.scrollIntoView({block: 'start'}));
    const layout = await page.evaluate(async selector => {
      await document.fonts.ready;
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      const box = document.querySelector(selector).getBoundingClientRect();
      return {overflow: Math.max(0, document.documentElement.scrollWidth - innerWidth),
        x: Math.round(box.x), width: Math.round(box.width)};
    }, focus);
    stats.layout[key] = layout;
    await page.screenshot({path: path.join(output, side + '-' + key + '.png'),
      animations: 'disabled', style: privacy, caret: 'hide'});
    if (!layout.width || layout.overflow > 1) report.differences.push(side + '-viewport-' + key);
  }
  if (narrow) await page.setViewportSize(desktop);
}

async function listing(state) {
  const {page, stats} = state;
  const deadline = Date.now() + 90000;
  while (state.list?.loading && Date.now() < deadline) await page.waitForTimeout(500);
  const list = state.list;
  check(list?.items.length && !list.failed, 'mail-list');
  stats.list = {total: list.total, shown: list.items.length, folders: list.folders.length, loading: list.loading};
  await capture(state, 'mail', '.mb-list', true);
}

function identity(item) {
  return JSON.stringify([item.address, item.subject, item.date]);
}

async function detail(state, row, sample) {
  const {page, stats} = state;
  const index = state.list.items.findIndex(item => item.id === row.id);
  check(index >= 0, 'mail-list-changed');
  const [response] = await Promise.all([
    page.waitForResponse(r => new URL(r.url()).pathname === '/api/workspace/mailbox/messages/' +
      encodeURIComponent(row.id), {timeout: 90000}),
    page.locator('.mb-row').nth(index).click(),
  ]);
  check(response.ok(), 'mail-detail');
  const data = await response.json();
  const body = page.locator('.resume-screening__email-body');
  await body.waitFor();
  const toolbar = page.locator('.resume-screening__email-toolbar');
  for (const label of ['回复', '转发', '展开阅读']) {
    check(await button(toolbar, label).isVisible(), 'mail-actions');
  }
  const m = {html: !!data.body_html, attachments: data.attachments.filter(a => !a.inline).length,
    embedded: data.attachments.filter(a => a.inline).length, inlineImages: Object.keys(data.inline_images || {}).length,
    textAttachments: await page.locator('.resume-screening__attachment pre').count(),
    truncated: !!data.truncated, quickActions: await page.locator('.mail-quick button').count()};
  stats.samples.push(m);
  check(await page.locator('.resume-screening__attachment').count() === data.attachments.length, 'attachment-count');
  const download = page.locator('.resume-screening__email-head').locator('a[download], button')
    .filter({hasText: '下载原始邮件 (.eml)'});
  check(await download.isVisible() && await download.isEnabled(), 'raw-link');
  let rendered = '';
  if (m.html) {
    const frame = body.locator('iframe[title="邮件原始排版"]');
    check(await frame.getAttribute('sandbox') === 'allow-same-origin', 'mail-sandbox');
    await frame.contentFrame().locator('meta[http-equiv="Content-Security-Policy"]').waitFor({state: 'attached'});
    Object.assign(m, await frame.contentFrame().locator('body').evaluate(async el => {
      const images = [...el.querySelectorAll('img[src]')];
      await Promise.allSettled(images.map(i => i.decode()));
      return {tables: el.querySelectorAll('table').length, styled: el.querySelectorAll('[style]').length,
        renderedImages: images.filter(i => i.naturalWidth > 0).length,
        unsafe: el.querySelectorAll('script,form,iframe,a[href],img[src]:not([src^="data:"])').length};
    }));
    check(!m.unsafe, 'active-mail-content');
    rendered = await frame.contentFrame().locator('body').innerText();
    await capture(state, 'original-' + sample, '.resume-screening__email-toolbar', true);
    await button(body, '纯文字').click();
  }
  const plain = body.locator('pre');
  await plain.waitFor();
  const text = await plain.textContent();
  m.characters = text.length;
  check(text.length && (!data.body_text || text === data.body_text), 'text-render');
  if (sample === 1 || m.html) await capture(state, 'plain-' + sample, '.resume-screening__email-toolbar');
  if (m.html) {
    await button(body, '原始排版').click();
    await body.locator('iframe').waitFor();
  }
  await button(page, '返回邮件列表').click();
  await page.locator('.mb-row').first().waitFor();
  return {text, rendered, html: data.body_html, attachments: data.attachments.map(a =>
    [a.name, a.mime, a.status, a.text, a.engine, a.pages, a.tables, a.inline]),
    inline: data.inline_images, metrics: m};
}

async function samples(local, hosted, limit) {
  // The mailbox IDs are installation-specific. Skip ambiguous header triples.
  const rows = [];
  for (const a of local.list.items) {
    const matches = item => identity(a) === identity(item);
    const candidates = hosted.list.items.filter(matches);
    if (candidates.length === 1 && local.list.items.filter(matches).length === 1) rows.push([a, candidates[0]]);
  }
  report.commonHeaders = rows.length;
  if (!rows.length) report.differences.push('no-common-mail');
  const coverage = report.coverage = {original: false, attachment: false, inline: false};
  for (const [a, b] of rows.slice(0, limit)) {
    const n = local.stats.samples.length + 1;
    phase = 'local-detail-' + n;
    const left = await detail(local, a, n);
    phase = 'hosted-detail-' + n;
    const right = await detail(hosted, b, n);
    if (JSON.stringify(left.attachments) !== JSON.stringify(right.attachments)) {
      const brief = val => val.attachments.map(([,mime,status,text,engine,pages,tables,inline]) =>
        [mime,status,text?.length,engine,pages,tables,inline]);
      (report.attachmentDiffs ||= []).push({n,local:brief(left), hosted:brief(right)});
    }
    for (const key of Object.keys(left)) {
      if (JSON.stringify(left[key]) !== JSON.stringify(right[key])) report.differences.push('sample-' + n + '-' + key);
    }
    coverage.original ||= left.metrics.html && right.metrics.html;
    coverage.attachment ||= !!(left.metrics.attachments && right.metrics.attachments);
    coverage.inline ||= !!(left.metrics.renderedImages && right.metrics.renderedImages);
    if (Object.values(coverage).every(Boolean)) break;
  }
  for (const [key, tested] of Object.entries(coverage)) if (!tested) report.uncovered.push(key);
}

async function workspace(state) {
  const {side, page, stats} = state;
  for (const [mode, label] of [['subject', '按主题'], ['thread', '按会话'], ['sender', '按发件人']]) {
    phase = side + '-' + mode;
    const [res] = await Promise.all([
      page.waitForResponse(r => r.url().endsWith('/mailbox/list') && r.request().postDataJSON().group_by === mode),
      button(page, label).click(),
    ]);
    const list = await res.json();
    check(list.groups?.length && list.group_count > 0, 'no-groups');
    await page.locator('.mb-group').first().click();
    await page.locator('.mb-members .mb-row').first().waitFor();
    stats.groups[mode] = {total: list.group_count, members: await page.locator('.mb-members .mb-row').count()};
    await capture(state, mode, '.mb-list');
  }
  phase = side + '-outbox';
  await button(page, '草稿与发送记录').click();
  await page.locator('.outbox-panel').waitFor();
  stats.outbox = true;

  phase = side + '-history';
  await button(page, '历史对话').click();
  const history = page.locator('.thread-history');
  await history.getByText('正在读取对话…').waitFor({state: 'hidden'});
  await history.getByLabel('搜索历史对话').waitFor();
  check(await history.getByRole('alert').count() === 0, 'history-fetch');
  stats.history = await history.locator('.thread-row').count();
  await button(history, '已归档').click();
  check(await button(history, '已归档').getAttribute('aria-pressed') === 'true', 'archive-view');
  await button(history, '返回对话').click();
  phase = side + '-search';
  await button(page, '搜索').click();
  await page.getByLabel('搜索关键词').waitFor();
  await button(page.locator('.desk-search'), '关闭').click();
  stats.searchDialog = true;

  phase = side + '-assistant';
  await page.getByRole('button', {name: /^我的助理/}).click();
  const assistant = page.locator('.fd nav');
  await button(assistant, '个人画像').click();
  await page.locator('.fd-profile').waitFor();
  stats.assistantTabs = await assistant.locator('button').count();

  phase = side + '-settings';
  await button(page, '设置').click();
  await page.locator('#resume-screening-mail-settings-heading').waitFor();
  await page.locator('.gateway-profiles__item[data-current="true"]').waitFor();
  stats.profiles = await page.locator('.gateway-profiles__item').count();
  stats.colors = await page.locator('.workspace-appearance-settings__preset').count();
  await capture(state, 'settings', '.resume-screening__settings-dialog');
  const accent = () => page.locator('.workspace-appearance').evaluate(el =>
    getComputedStyle(el).getPropertyValue('--mh-accent').trim());
  const previous = await accent();
  await button(page, '鸢尾紫 #7452a3').click();
  check(await accent() === '#7452a3' && previous !== '#7452a3', 'accent-switch');
  await capture(state, 'appearance', '.workspace-appearance-settings');
  await button(page, '明澈蓝 #1b50ed').click();
  check(await accent() === previous, 'accent-restore');
  await button(page, '关闭设置').click();

  phase = side + '-projects';
  await button(page, '项目跟踪').click();
  const tabs = page.locator('.tracker-tabs');
  await button(tabs, '项目汇总').click();
  await page.locator('.discovery').waitFor();
  stats.projectGroups = await page.locator('.discovery__group').count();
  await capture(state, 'projects', '.discovery', true);
  stats.weekly = await button(page, '查看周报').isVisible();
  if (stats.weekly) {
    await button(page, '查看周报').click();
    await page.locator('.weekly-digest').waitFor();
    await capture(state, 'weekly', '.work-brief');
    await button(page, '返回今日').click();
  } else report.uncovered.push(side + '-weekly');
  await button(tabs, '待办').click();
  await button(page, '按到期日').click();
  check(await button(page, '按到期日').getAttribute('aria-pressed') === 'true', 'task-sort');
  await button(tabs, '日历').click();
  const calendar = page.locator('.project-calendar');
  await button(calendar, '月历').click();
  await calendar.locator('.project-calendar__grid').waitFor();
  await capture(state, 'calendar', '.project-calendar', true);
  await button(calendar, '议程').click();
  await calendar.locator('.project-calendar__agenda').waitFor();
  stats.calendar = true;

  phase = side + '-tools';
  await button(page, '更多').click();
  const more = page.locator('.workspace-more__list');
  await button(more, '简历筛选').click();
  await page.locator('.resume-screening__results, .resume-screening__results-empty').first().waitFor();
  stats.screening = true;
  await button(page, '更多').click();
  await button(more, '快速整理').click();
  await page.locator('.org-panel[aria-label="快速整理"]').waitFor();
  await capture(state, 'organize', '.org-panel');
  stats.organize = true;
}

async function run() {
  const {local, hosted, transport, limit} = config();
  await fs.mkdir(output, {recursive: true});
  phase = 'launch';
  process.env.TEMP = process.env.TMP = output;
  // Keep authentication values out of the separate Chrome process environment.
  const chromeEnv = Object.fromEntries(Object.entries(env).filter(([key]) =>
    /^(PATH|SYSTEMROOT|WINDIR|TEMP|TMP|LOCALAPPDATA|APPDATA|PROGRAMFILES.*|USERPROFILE|COMSPEC)$/i.test(key)));
  const browser = await chromium.launch({channel: 'chrome', headless: true, env: chromeEnv,
    args: ['--no-proxy-server', '--disable-background-networking', '--dns-prefetch-disable']});
  try {
    const a = await open(browser, 'local', local);
    const b = await open(browser, 'hosted', hosted, transport);
    check(a.account && a.account === b.account && a.stats.mailConnected && b.stats.mailConnected, 'mailbox-mismatch');
    report.sameAccount = true;
    phase = 'mail-list';
    await Promise.all([listing(a), listing(b)]);
    await samples(a, b, limit);
    await workspace(a);
    await workspace(b);
    phase = 'comparison';
    for (const s of [a, b]) {
      if (s.stats.blocked || s.stats.pageErrors || s.stats.failures.length) report.differences.push(s.side + '-requests');
      if (!s.stats.gatewayReady) report.uncovered.push(s.side + '-gateway');
      if (s.stats.list.loading) report.uncovered.push(s.side + '-list-incomplete');
    }
    if (a.stats.colors !== b.stats.colors) report.differences.push('colors');
    if (a.stats.assistantTabs !== b.stats.assistantTabs) report.differences.push('assistant-tabs');
    for (const [key, box] of Object.entries(a.stats.layout)) {
      const other = b.stats.layout[key];
      if (other && (Math.abs(box.width - other.width) > 1 || Math.abs(box.x - other.x) > 1)) {
        report.differences.push('layout-' + key);
      }
    }
    if (!report.differences.length) report.status = report.uncovered.length ? 'partial' : 'passed';
  } finally {
    await browser.close();
  }
}

run().catch(error => {
  // Playwright errors can include DOM text, request URLs and credentials.
  report.error = {phase, reason: error.check || (error.name === 'TimeoutError' ? 'timeout' : 'unexpected')};
}).finally(async () => {
  const json = JSON.stringify(report, null, 2);
  console.log(json);
  if (phase !== 'configuration') await fs.writeFile(path.join(output, 'report.json'), json);
  if (report.status !== 'passed') process.exitCode = report.status === 'partial' ? 2 : 1;
});
