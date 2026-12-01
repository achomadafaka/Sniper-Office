const puppeteer = require('puppeteer-extra');
const StealthPlugin = require('puppeteer-extra-plugin-stealth');
puppeteer.use(StealthPlugin());
const [url, offsetText] = process.argv.slice(2);
const offset = Math.max(0, Number.parseInt(offsetText || '0', 10) || 0);
(async () => {
const browser = await puppeteer.launch({headless: true, executablePath: process.env.OFFICE_CHROMIUM,
  args: ['--proxy-server=http://127.0.0.1:3128', '--ignore-certificate-errors', '--no-sandbox', '--disable-dev-shm-usage', '--disable-quic', '--no-first-run', '--disable-background-networking']});
try {
  const page = await browser.newPage();
  await page.setRequestInterception(true);
  page.on('request', request => ['image', 'media', 'font'].includes(request.resourceType()) ? request.abort() : request.continue());
  const response = await page.goto(url, {waitUntil: 'domcontentloaded', timeout: 30000});
  try { await page.waitForNetworkIdle({idleTime: 500, timeout: 8000}); } catch (_) {}
  const text = await page.$eval('body', body => body.innerText);
  const links = await page.$$eval('a[href]', els => els.slice(0, 40).map(e => e.href));
  const part = text.slice(offset, offset + 12000);
  console.log(JSON.stringify({state: 'known', url: page.url(), status: response?.status() ?? null, response_url: response?.url() ?? null,
    title: await page.title(), links, text: part, offset, text_length: text.length,
    next_offset: offset + part.length < text.length ? offset + part.length : null, truncated: offset + part.length < text.length}));
} finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
