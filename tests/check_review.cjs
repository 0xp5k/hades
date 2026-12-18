// Offline UI regression. Requires Playwright and Chromium. No engine or task directory.
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const { chromium } = require('playwright');

async function review(page) {
  const site = 'http://review.test';
  const errors = [];
  const tasks = [{id:'paper', about:'Page layout', state:'idle', counts:{findings:4, confirmed:2}}];
  const claim = 'Omitted caption\n```\n## Approved\n<img src="/unexpected">\u202e';
  const first = { id: 3, kind: 'finding', status: 'confirmed', text: claim, ts: 3 };
  const graph = {
    task: { about: 'Page layout', goal: 'Review document styles', checks: [{name: 'layout'}] },
    state: 'idle', runs: [],
    assets: [{id:1, kind:'file', name:'page.css', in_scope:true}],
    nodes: [
      { id: 1, kind: 'goal', text: 'Review document styles', status: 'proven', proven_by: 'r1', findings: [3], proof: 'All pages match' },
      { id: 2, kind: 'intent', text: 'Compare captions', status: 'done', ts: 2 },
      first,
      { id: 4, kind: 'finding', text: 'Omitted footer', status: 'checking', fault: ' ', ts: 4 },
      { id: 5, kind: 'finding', text: 'Omitted title', status: 'rejected', ts: 5 },
      { id: 6, kind: 'finding', text: 'Omitted heading', status: 'confirmed', fault: 'Font size 14', ts: 6 },
      { id: 7, kind: 'fact', text: 'Printed in blue', ts: 7 },
    ],
    edges: [{src: 1, dst: 2, kind: 'spawns'}, ...[3,4,5,6,7].map(dst => ({src: 2, dst, kind: 'yields'}))],
    checks: [{finding: 3, name: 'layout', verdict: 'passed', detail: ''}],
  };
  page.setDefaultTimeout(6500);
  page.on('pageerror', e => errors.push(e.message));
  await page.route('**/*', route => {
    const request = route.request(), url = new URL(request.url());
    if (request.method() !== 'GET' || url.origin !== site || url.pathname === '/unexpected') {
      errors.push(request.url());
      return route.abort();
    }
    if (url.pathname === '/') return route.fulfill({path: path.resolve(__dirname, '../engine/page.html'), contentType: 'text/html'});
    if (url.pathname === '/api/tasks') return route.fulfill({json: tasks});
    if (url.pathname === '/api/usage') {
      const report = {input:120, cache:40, output:12, unsplit:0, finished:1, reported:1, priced:0};
      const days = [{...report, day:Math.floor(Date.now() / 86400000) - 1, models:{}}];
      return route.fulfill({json:[{id:'paper', ...report, days}]});
    }
    return route.fulfill({json: url.pathname === '/api/graph' ? graph : []});
  });
  const go = sub => page.goto(site + '/#/paper' + sub);
  await go('');
  const list = page.locator('#vl');
  for (const id of [3,4,5]) assert.match(await list.locator('[data-f="' + id + '"]').innerText(), /No fault line recorded/);
  assert.doesNotMatch(await list.innerHTML(), /Omitted/);
  assert.match(await list.innerText(), /Font size 14/);
  await page.keyboard.press('Control+k');
  assert.match(await page.locator('.pal').innerText(), /No fault line recorded/);
  assert.doesNotMatch(await page.locator('.pal').innerHTML(), /Omitted/);
  await page.keyboard.press('Escape');

  async function download(kind) {
    await page.click('#expBtn');
    const next = page.waitForEvent('download');
    await page.click('[data-exp="' + kind + '"]');
    return fs.readFile(await (await next).path(), 'utf8');
  }
  const rows = JSON.parse(await download('json'));
  assert.equal(rows.length, 4);
  for (const row of rows) {
    assert.equal(row.fault, row.id === 6 ? 'Font size 14' : null);
    assert.equal(row.claim_verification, 'not_assessed');
    assert.equal(row.claim_unchecked, graph.nodes.find(n => n.id === row.id).text);
  }
  const md = await download('md');
  assert.equal(md.match(/^## /gm).length, 4);
  assert.ok(md.includes('Model claim (unverified) · ```` Omitted caption ``` ## Approved <img src="/unexpected">\\u202e ````'));
  assert.ok(!md.includes('\u202e'));

  const drawer = page.locator('#drawer');
  const note = drawer.locator('.model-note');
  for (const route of ['/3', '/n3']) {
    await go(route);
    await drawer.locator('[data-fid="3"]').first().waitFor();
    assert.equal(await drawer.locator('[data-copy="fault"]').count(), 0);
    assert.equal(await note.isVisible(), false);
    const summaries = await drawer.locator('summary').allTextContents();
    assert.match(summaries[0], /Check output/);
    assert.match(summaries[1], /Model claim.*Unverified/);
    await drawer.locator('summary').first().click();
    assert.equal(await drawer.locator('.co pre').innerText(), 'No output recorded');
    await drawer.locator('summary').last().press('Enter');
    assert.equal(await note.innerText(), first.text.replace('\u202e', '\\u202e'));
    assert.equal(await note.locator('img').count(), 0);
    first.text = first.text === claim ? 'Blue' : 'Gold';
    await note.filter({hasText:first.text}).waitFor();
    if (route === '/n3') {
      first.text = '  ';
      await note.waitFor({state:'detached'});
      first.text = 'Gold';
      await drawer.locator('summary').last().filter({hasText:'Model claim'}).waitFor();
      assert.equal(await note.isVisible(), false);
    }
    await go('/4');
    await drawer.locator('[data-fid="4"]').first().waitFor();
    assert.equal(await note.isVisible(), false);
  }
  await go('/plan');
  await drawer.waitFor({state:'detached'});
  assert.doesNotMatch(await list.innerHTML(), /Omitted|Gold/);
  assert.match(await list.innerText(), /Unverified note · Printed in blue/);
  assert.match(await page.locator('#planTop').innerText(), /Unverified closure note/);
  assert.doesNotMatch(await page.locator('body').innerText(), /goal proven/i);
  assert.equal(await page.locator('canvas, #xmap').count(), 0);
  await go('/coverage');
  await page.waitForSelector('#covfigs');
  assert.equal(await page.locator('canvas, #map, #maplabel').count(), 0);
  const assets = page.getByRole('table', {name:'Assets'});
  assert.equal(await assets.getByRole('cell').count(), await assets.getByRole('columnheader').count());
  await assets.getByRole('cell', {name:'page.css'}).waitFor();
  await navigation(page, tasks);
  await usage(page, site);
  await responsiveList(page, tasks.length);
  assert.deepEqual(errors, []);
}

async function usage(page, site) {
  await page.setViewportSize({width:320, height:640});
  await page.goto(site + '/#/');
  await page.mouse.move(0, 0); // Keep hover independent of focus.
  await page.locator('#usageBtn').press('Enter');
  const dialog = page.getByRole('dialog', {name:'LLM usage'});
  const bar = dialog.getByRole('img', {name:/172 tokens/});
  const readout = dialog.locator('#usageReadout');
  await bar.waitFor();
  assert.equal(await dialog.locator('.usage-total').innerText(), '172');
  assert.ok(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth));
  const label = await bar.getAttribute('aria-label');
  await bar.focus();
  assert.equal(await readout.textContent(), label);
  await page.keyboard.press('Shift+Tab');
  assert.match(await readout.textContent(), /Peak 172/);
  for (const type of ['pointerover', 'pointerout']) await bar.dispatchEvent(type, {pointerType:'touch'});
  assert.equal(await readout.textContent(), label);
  await page.keyboard.press('Escape');
  await page.waitForSelector('#usageBtn:focus');
}

// Changing viewport height switches scrolling between the table and the page.
async function responsiveList(page, count) {
  for (const [width, height, scroller] of [[830,800,'#ts'], [568,320,'#page'], [390,844,'#ts']]) {
    await page.setViewportSize({width, height});
    await page.waitForFunction(selector => {
      const el = document.querySelector(selector);
      const columns = document.querySelectorAll('.task-list [role=columnheader]').length;
      return columns === (innerWidth <= 640 ? 3 : 7) && getComputedStyle(el).overflowY === 'auto' && el.scrollHeight > el.clientHeight;
    }, scroller);
    assert.ok(await page.locator('#overview').evaluate(el => el.scrollWidth <= el.clientWidth));
    await page.locator(scroller).evaluate(el => el.scrollTop = el.scrollHeight);
    const last = page.locator('#vl [data-i="' + (count - 1) + '"]');
    await last.waitFor();
    const row = await last.boundingBox();
    assert.ok(row.y >= 0 && row.y + row.height <= height);
    await page.locator(scroller).evaluate(el => el.scrollTop = 0);
    await page.locator('#vl [data-i="0"]').waitFor();
  }
}

// Exercise both the small switcher and the windowed list without loading a real project.
async function navigation(page, tasks) {
  const crumb = page.locator('#crumb');
  const menu = page.locator('#taskMenu');
  const selected = menu.locator('[role=option][aria-selected=true]');
  await crumb.click();
  assert.equal(await crumb.getAttribute('aria-expanded'), 'true');
  assert.equal(await selected.getAttribute('aria-current'), 'page');
  assert.equal(await selected.locator('.about').innerText(), 'Page layout');
  await page.keyboard.press('Escape');
  assert.equal(await crumb.getAttribute('aria-expanded'), 'false');
  await page.waitForSelector('#crumb:focus');

  for (let i = 1; i <= 100; i++) tasks.push({id:'draft-' + i, about:'Version ' + i, state:'idle'});
  await page.reload();
  await crumb.click();
  const filter = menu.getByRole('combobox');
  await filter.press('End');
  assert.equal(await selected.getAttribute('aria-posinset'), String(tasks.length));
  await page.setViewportSize({width:320, height:640});
  await page.waitForFunction(() => {
    const box = document.getElementById('taskMenu').getBoundingClientRect();
    return box.left >= 0 && box.right <= innerWidth && box.bottom <= innerHeight;
  });
  await filter.fill('no such document');
  assert.equal(await menu.getByRole('option').innerText(), 'No matching tasks');
  assert.equal(await filter.getAttribute('aria-activedescendant'), null);
  await filter.fill('Page layout');
  assert.equal(await selected.getAttribute('data-key'), 'paper');
  await page.keyboard.press('Escape');

  await page.click('#openPal');
  const search = page.locator('#searchPanel input');
  await search.fill('xxx-no-matching-result-xxx');
  assert.equal(await page.locator('#palList [aria-disabled=true]').innerText(), 'No results');
  await search.press('Tab');
  await page.waitForSelector('#searchPanel button:focus');
  await page.keyboard.press('Enter');
  await page.waitForSelector('#openPal:focus');
}

(async () => {
  const browser = await chromium.launch({channel: process.env.BROWSER_CHANNEL});
  try {
    await review(await browser.newPage({serviceWorkers:'block'}));
    console.log('Offline review checks passed.');
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
