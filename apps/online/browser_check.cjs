// Only run from test_integration.py. No network access or personal browser profile.
const {chromium} = require('../../packages/mailhub/ui/node_modules/playwright');
const assert = require('node:assert/strict');
const lines = require('node:readline').createInterface({input: process.stdin});
const input = lines[Symbol.asyncIterator]();
const next = async () => JSON.parse((await input.next()).value);

async function check() {
  const {password, target, extended, invitation} = await next();
  const browser = await chromium.launch({channel: 'chrome', headless: true});
  try {
    const page = await browser.newPage({viewport: {width: 1366, height: 850}});
    const errors = [];
    page.on('pageerror', e => errors.push(e.message));
    page.setDefaultTimeout(6000);
    let queue = Promise.resolve();
    await page.route('**/*', route => {
      const req = route.request();
      const url = new URL(req.url());
      if (url.origin !== 'https://host.test') return route.abort();
      queue = queue.then(async () => {
        const headers = await req.allHeaders();
        process.stdout.write(JSON.stringify({
          method: req.method(), url: url.pathname + url.search, headers, content: req.postData()
        }) + '\n');
        await route.fulfill(await next());
      });
      return queue;
    });
    const capture = async name => {
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
      if (process.env.MAILHUB_CHECK_SCREENSHOTS === '1') {
        await page.screenshot({path: 'work/online-ui/' + name + '.png', fullPage: !name.includes('detail')});
      }
    };
    await page.goto('https://host.test/workspace/');
    await page.locator('#identifier').waitFor();
    await capture('login');
    await page.click('#mode');
    await page.locator('#invitation').waitFor();
    assert.ok(await page.locator('#password').isHidden());
    await page.fill('#invitation', invitation);
    await page.click('#auth .primary');
    await page.locator('#invite-target').getByText(/Check alice/).waitFor();
    await page.fill('#password', password);
    await page.click('#auth .primary');
    await page.locator('#closed').waitFor();
    await page.click('#check-access');
    await page.locator('#closed').waitFor();
    await page.click('#logout');
    await page.locator('#identifier').waitFor();
    await page.fill('#identifier', 'bob@example.com');
    await page.fill('#password', password);
    await page.click('#auth .primary');
    await page.locator('#messages summary').getByText('bob', {exact:true}).waitFor();
    assert.equal(await page.evaluate(() => document.cookie), '');
    await page.reload();
    await page.locator('#messages summary').getByText('bob', {exact:true}).waitFor();
    await page.fill('#search', 'not-in-mail');
    await page.locator('#clear').click();
    await page.selectOption('#tenant', target);
    await page.locator('#messages summary').getByText('team', {exact:true}).click();
    await page.click('#summarize');
    await page.getByText('测试简报 · 仅依据主题').waitFor();
    assert.ok(!(await page.locator('#content').innerText()).includes('bob@example.com'));
    if (extended) {
      page.on('dialog', dialog => dialog.accept());
      await page.click('#compose-open');
      await page.fill('#compose-input', '请写验收确认邮件');
      await page.click('#compose-submit');
      await page.locator('#compose-result').getByText(/请核对验收日期/).waitFor();
      await page.click('#compose-close');
      await page.click('#bind-add');
      await page.fill('#bind-email', 'mailhub-check@163.com');
      await page.fill('#bind-code', 'synthetic-only');
      await page.click('#bind-submit');
      await page.locator('#messages summary').getByText('项目验收安排').waitFor();
      await page.locator('#messages summary').getByText('项目验收安排').click();
      await page.click('#messages details[open] [data-action="open"]');
      await page.locator('#message-body').getByText('请核对下周的项目验收安排。').waitFor();
      await page.click('#message-files summary');
      await page.locator('#message-files').getByText('需准备验收清单。').waitFor();
      await page.click('.recognition button');
      await page.locator('.recognition').getByText('附件测试内容').waitFor();
      await page.fill('#consult-input', '帮我确认收悉');
      await page.click('#consult-reply');
      await page.locator('#consult-result').getByText('已收到验收安排，将核对资料。').waitFor();
      await capture('detail');
      await page.click('#consult-forward');
      await page.locator('#consult-status').getByText(/未转发/).waitFor();
      await page.click('#consult-edit');
      await page.fill('#delivery-to','test@example.com');
      await page.click('#delivery-prepare');
      await page.locator('#delivery-text').getByText(/请核对下周的项目验收安排/).waitFor();
      await page.click('#delivery-edit');
      await page.fill('#delivery-body','请核对第二版');
      await page.click('#delivery-prepare');
      await page.locator('#delivery-text').getByText(/请核对第二版/).waitFor();
      await capture('delivery-detail');
      await page.click('#delivery-send');
      await page.locator('#delivery-status').getByText(/服务器已接受/).waitFor();
      await page.click('#delivery-close');
      const download = page.waitForEvent('download');
      await page.click('#message-original');
      assert.match((await download).suggestedFilename(), /\.eml$/);
      await page.click('#message-close');
      assert.equal(await page.locator('#message-body').textContent(), '');
      await page.click('#outbox-open');
      await page.locator('#outbox-rows').getByText(/服务器已接受/).waitFor();
      await page.click('#outbox-close');
      await page.click('#organizer > summary');
      await page.fill('#organize-input','整理验收邮件');
      await page.click('#organize');
      await page.locator('#groups article').getByText('验收安排待核对').waitFor();
      await page.click('#groups button');
      await page.locator('#message-body').getByText('请核对下周的项目验收安排。').waitFor();
      await page.click('#message-close');
      await page.click('#organizer > summary');
      await page.click('#memory > summary');
      await page.fill('#memory-input', '优先列出需要我确认的事项');
      await page.click('#remember');
      await page.locator('#memories li').waitFor();
      await page.click('#memory > summary');
      await page.fill('#question', '最近的验收项目有进展吗？');
      await page.click('#ask');
      await page.locator('#chat .answer').waitFor();
      await page.click('#project-tab');
      await page.click('#tracking');
      await page.locator('#projects article').waitFor();
      await page.click('#projects [data-action="share"]');
      await page.locator('#share-preview').getByText(/具体时间待确认/).waitFor();
      assert.ok(!(await page.locator('#share-preview').innerText()).includes('sender@example.com'));
      await page.click('#share-confirm');
      await page.locator('#shared-list article').waitFor();
      await page.click('#shared-list [data-action="revoke"]');
      await page.locator('#shared-list article').waitFor({state:'hidden'});
      await page.click('#projects [data-action="review"]');
      await page.locator('#review-result').getByText('日期尚待核对').waitFor();
      await page.click('#project-close');
      await page.click('#projects [data-action="schedule"]');
      await page.fill('#schedule-title','与客户核实验收时间');
      await page.fill('#schedule-due','2026-01-17T10:30');
      await page.click('#schedule-save');
      await page.locator('#reminders li').getByText('与客户核实验收时间').waitFor();
      const reminder = page.waitForEvent('download');
      await page.locator('#reminders li').getByText('导出日历').click();
      const calendar = await (await reminder).createReadStream();
      let data = '';
      calendar.setEncoding('utf8');
      for await (const piece of calendar) data += piece;
      assert.match(data,/SUMMARY:与客户核实验收时间/);
      assert.match(data,/TRIGGER:-PT24H/);
      await capture('projects');
      await page.click('#reminders [data-action="dismiss"]');
      await page.locator('#reminders li').waitFor({state:'hidden'});
      await page.click('#mail-tab');
    }
    await capture('inbox');
    await page.setViewportSize({width:390,height:844});
    await capture('mobile');
    if (extended) {
      await page.click('#chat-tab');
      await page.locator('#chat .answer').waitFor();
      await capture('mobile-chat');
      await page.click('#mail-tab');
      if (!await page.locator('#messages [data-action="open"]').isVisible()) {
        await page.locator('#messages summary').getByText('项目验收安排').click();
      }
      await page.click('#messages [data-action="open"]');
      await page.locator('#message-body').getByText('请核对下周的项目验收安排。').waitFor();
      await capture('mobile-detail');
      await page.click('#message-close');
      if (!(await page.locator('#mailboxes').evaluate(node => node.open))) await page.click('#mailboxes > summary');
      await page.click('#offline-toggle');
      await page.locator('#offline-status').getByText(/已开启/).waitFor();
      await page.click('#offline-toggle');
      await page.locator('#offline-status').getByText(/已关闭/).waitFor();
      await page.click('#connections [data-action="sync"]');
      await page.click('#connections [data-action="disconnect"]');
      await page.locator('#messages summary').getByText('项目验收安排').waitFor({state:'hidden'});
    }
    await page.click('#logout');
    await page.locator('#identifier').waitFor();
    await capture('mobile-login');
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
}
check().catch(e => { console.error(e.message); process.exitCode = 1; }).finally(() => {
  lines.close();
  process.stdin.unref();
});
