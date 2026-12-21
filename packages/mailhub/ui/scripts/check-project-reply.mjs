// The local-host browser gate starts an isolated loopback server and issues one launch token.
import assert from "node:assert/strict";
import { chromium } from "playwright";

const origin = process.env.MAILHUB_TEST_ORIGIN;
const login = process.env.MAILHUB_TEST_LOGIN;
assert.ok(login && /^http:\/\/127\.0\.0\.1:\d+$/.test(origin));
const browser = await chromium.launch({
  executablePath: process.env.MAILHUB_TEST_CHROME || undefined,
  headless: true,
});
try {
  const page = await browser.newPage({viewport: {width: 1440, height: 960}});
  page.setDefaultTimeout(8000);
  await page.route("**/*", route => new URL(route.request().url()).origin === origin
    ? route.continue() : route.abort());
  const open = async () => {
    await page.getByRole("button", {name:"项目跟踪", exact:true}).click();
    await page.getByText("回复：设备验收报告 · 待核对", {exact:true}).click();
  };
  await page.goto(origin + "/workspace/#login=" + login);
  await open();
  const text = "您好，已核实报告和范围。";
  const body = page.getByRole("textbox", {name:"正文", exact:true});
  await body.fill(text);
  await page.getByRole("button", {name:"保存草稿"}).click();
  await page.getByText("已保存项目回复草稿，未发送。").waitFor();
  await page.reload();
  await open();
  assert.equal(await body.inputValue(), text);
  assert.equal(await page.locator(".project-panel__reply").getByRole("button", {name:/发送/}).count(), 0);
  for (const width of [1440, 390, 320]) {
    await page.setViewportSize({width, height:900});
    await body.scrollIntoViewIfNeeded();
    const extent = await page.evaluate(() => document.documentElement.scrollWidth);
    const rect = await body.boundingBox();
    assert.ok(extent <= width && rect && rect.x >= 0 && rect.x + rect.width <= width);
  }
} finally {
  await browser.close();
}
