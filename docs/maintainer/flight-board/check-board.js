// Open a built board at two widths: count what is drawn, report errors, and save pictures to look at.
// Usage, from the repository root after `npm ci`:
//   NODE_PATH=$PWD/node_modules node docs/maintainer/flight-board/check-board.js <absolute path of the page> <prefix for the pictures>
const { chromium } = require('playwright');

(async () => {
  const [page, prefix] = process.argv.slice(2);
  const browser = await chromium.launch();
  let bad = 0;
  for (const [width, name] of [[1240, 'wide'], [400, 'phone']]) {
    const tab = await browser.newPage({ viewport: { width, height: 1000 } });
    const errors = [];
    tab.on('pageerror', (e) => errors.push(e.message));
    tab.on('console', (m) => { if (m.type() === 'error') errors.push(m.text()); });
    await tab.goto('file://' + page);
    await tab.waitForSelector('#scope text');
    const seen = await tab.evaluate(() => {
      const box = document.getElementById('scope').getBoundingClientRect();
      const planes = [...document.querySelectorAll('#scope .ac')];
      const outside = planes.filter((p) => {
        const r = p.getBoundingClientRect();
        return r.left < box.left - 1 || r.right > box.right + 1 || r.top < box.top - 1 || r.bottom > box.bottom + 1;
      });
      return {
        planes: planes.length,
        outside: outside.length,
        entries: document.querySelectorAll('.strip, .chip').length,
        overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
      };
    });
    if (seen.planes) await tab.hover('#scope .ac');
    const ok = !errors.length && !seen.outside && seen.overflow <= 0 && seen.planes === seen.entries;
    if (!ok) bad = 1;
    console.log(name, ok ? 'ok' : 'NOT OK', JSON.stringify(seen), errors.join(' | '));
    await tab.locator('header').first().screenshot({ path: `${prefix}-${name}-header.png` });
    await tab.screenshot({ path: `${prefix}-${name}-page.png`, fullPage: true });
  }
  await browser.close();
  process.exit(bad);
})();
