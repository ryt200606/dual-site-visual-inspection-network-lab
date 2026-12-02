/* Test the operator's workflow against a completed industrial batch on the local lab. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require(process.env.MVQ_PLAYWRIGHT || 'playwright');

async function main() {
  const [batch, output] = process.argv.slice(2);
  const origin = process.env.MVQ_DASHBOARD_ORIGIN || 'http://127.0.0.1:8765';
  const deepKeys = JSON.parse(process.env.MVQ_UI_DEEP_KEYS || '[]');
  if (!/^[A-Za-z0-9_-]{1,48}$/.test(batch || '') || !output) throw Error('Pass a completed industrial batch and an output directory.');
  fs.mkdirSync(output, {recursive: true});
  const manifest = JSON.parse(fs.readFileSync(path.join(__dirname, 'data/kolektorsdd/manifest.json')));
  const browser = await chromium.launch({headless: true, executablePath: process.env.MVQ_CHROMIUM});
  const errors = [];
  try {
    for (const [width, height] of [[1440,900],[390,844]]) {
      const page = await browser.newPage({viewport: {width,height}});
      page.on('pageerror', error => errors.push(error.message));
      await page.goto(origin + '/?batch=' + encodeURIComponent(batch));
      await page.locator('#inspect-photo').waitFor({timeout: 25000});
      const hasOverflow = () => page.evaluate(() => document.documentElement.scrollWidth > innerWidth);
      assert.equal(await hasOverflow(), false);
      const sha = await page.locator('#sha').textContent();
      const key = await page.locator('#record-key').textContent();
      const label = await page.locator('#sample-source').textContent();
      const item = manifest.items.find(row => row.sha256 === sha && label.includes(row.id));
      assert.equal(item?.verdict, 'NG');
      const returned = await page.evaluate(async key => {
        const res = await fetch('/api/image?' + new URLSearchParams({id:key}));
        if (!res.ok) throw Error('Archived image read failed.');
        const digest = await crypto.subtle.digest('SHA-256', await res.arrayBuffer());
        return [res.headers.get('content-type'), [...new Uint8Array(digest)].map(b=>b.toString(16).padStart(2,'0')).join('')];
      }, key);
      assert.deepEqual(returned, ['image/jpeg',sha]);
      await page.screenshot({path:path.join(output, 'dashboard-' + width + '.png'), fullPage:true});
      await page.locator('#inspect-photo').click();
      assert.equal(await page.locator('#sample-canvas').evaluate(c=>c.width), item.width);
      await page.locator('#view-defect').click();
      assert.equal(await page.locator('#view-defect').getAttribute('aria-pressed'), 'true');
      await page.screenshot({path:path.join(output, 'defect-' + width + '.png')});
      await page.keyboard.press('Escape');
      assert.equal(await page.locator('#inspector').isVisible(), false);
      await page.locator('#route-details summary').click();
      assert.equal(await page.locator('#route-table tr').count(), 3);
      assert.equal(await hasOverflow(), false);
      await page.locator('#batch-input').fill(key);
      await page.locator('#batch-input').press('Enter');
      await page.waitForFunction(k=>document.querySelector('#record-key').textContent===k,key);
      assert.equal(new URL(page.url()).searchParams.get('record'),key);
      await page.locator('#batch-input').fill('有空 格');
      await page.locator('#batch-input').press('Enter');
      assert.equal(await page.locator('#batch-input').getAttribute('aria-invalid'), 'true');
      assert.equal(await page.locator('#record-key').textContent(), key);
      await page.locator('#batch-input').fill('UI-No-Such-Industrial-Batch');
      await page.locator('#batch-input').press('Enter');
      await page.waitForFunction(()=>document.querySelector('#filter-status').textContent.includes('尚无'));
      assert.equal(await page.locator('#complete').textContent(), '0');
      await page.locator('#batch-input').fill(batch);
      await page.locator('#batch-input').press('Enter');
      await page.locator('#inspect-photo').waitFor();
      await page.route('**/api/state?**', route=>route.abort());
      await page.waitForFunction(()=>document.querySelector('#mode').textContent.includes('重连'));
      assert.equal(await page.locator('#record-key').textContent(), key);
      await page.unroute('**/api/state?**');
      await page.waitForFunction(()=>document.querySelector('#mode').textContent==='实时监测');
      for (const old of deepKeys) {
        await page.locator('#batch-input').fill(old.key);
        await page.locator('#batch-input').press('Enter');
        await page.waitForFunction(k=>document.querySelector('#record-key').textContent === k, old.key);
        await page.locator('#inspect-photo').click();
        assert.ok((await page.locator('#inspector-sub').textContent()).endsWith(old.source));
        await page.locator('#view-defect').click();
        assert.deepEqual(await page.locator('#sample-canvas').evaluate(c=>[c.width,c.height]),old.crop);
        await page.keyboard.press('Escape');
      }
      await page.close();
      console.log(JSON.stringify({width,height,batch,key,source:item.id,sha256:sha,deepKeys:deepKeys.length}));
    }
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
}
main().catch(error=>{ console.error(error); process.exitCode=1; });
