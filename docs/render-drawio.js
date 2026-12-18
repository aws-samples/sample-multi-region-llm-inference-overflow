// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
// Render every page of docs/architecture.drawio to PNG with the draw.io viewer in headless Chromium.
// Setup: npm install playwright && npx playwright install chromium (needs internet for the viewer script)
// Usage: node docs/render-drawio.js docs/architecture.drawio docs architecture
const fs = require('fs');
const path = require('path');
const { chromium } = require('playwright');

(async () => {
  const [src, outDir, base] = process.argv.slice(2);
  const xml = fs.readFileSync(src, 'utf8');
  const names = [...xml.matchAll(/<diagram[^>]*name="([^"]*)"/g)].map(m => m[1]);
  const browser = await chromium.launch();
  const page = await browser.newPage({ deviceScaleFactor: 2, viewport: { width: 1800, height: 1300 } });
  for (let i = 0; i < names.length; i++) {
    await page.setContent('<body style="margin:0;background:#fff"><div id="d"></div>' +
      '<script src="https://viewer.diagrams.net/js/viewer-static.min.js"></script></body>', { waitUntil: 'networkidle' });
    await page.evaluate(([x, n]) => {
      const d = document.getElementById('d');
      d.className = 'mxgraph';
      d.setAttribute('data-mxgraph', JSON.stringify({ xml: x, page: n, nav: false, toolbar: '' }));
      GraphViewer.processElements();
    }, [xml, i]);
    await page.waitForFunction(() => { const s = document.querySelector('#d svg');
      return s && s.getBoundingClientRect().width > 100; }, null, { timeout: 60000 });
    await page.waitForTimeout(1500);
    const slug = names[i].replace(/^\d+\.\s*/, '').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/-$/, '');
    const out = path.join(outDir, `${base}-${i + 1}-${slug}.png`);
    await (await page.$("#d svg")).screenshot({ path: out });
    console.log(out);
  }
  await browser.close();
})().catch(e => { console.error(e); process.exit(1); });
