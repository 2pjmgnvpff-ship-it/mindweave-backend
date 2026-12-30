import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import {
  cleanSeedCareReminderTitle,
  escapeHtml,
  extractApiErrorCode,
  formatRelativeSeedBundleDates,
  localizeApiError,
  parseSseBlocks,
  renderSafeCupidMarkdown,
  sanitizeCssColor,
  sanitizeImageUrl,
  sanitizeTelHref,
  stripMachinePrefixes,
  truncateBalancedText,
} from '../../src/mindweave/webapp/scripts/dom_safe.mjs';

import {
  ACCOUNT_STORAGE_KEYS,
  STORAGE_FACEID_KEY,
  STORAGE_GUEST_EMAIL_KEY,
  STORAGE_LIGHTING_KEY,
  STORAGE_SESSION_KEY,
  STORAGE_SILVER_PIN_KEY,
  clearAccountCaches,
  clearAccountStorage,
  createSessionEpochController,
} from '../../src/mindweave/webapp/scripts/state_epoch.mjs';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const WEBAPP_DIR = path.resolve(__dirname, '../../src/mindweave/webapp');

test('escapeHtml & renderSafeCupidMarkdown block XSS while preserving Markdown', () => {
  assert.equal(
    escapeHtml(`<img src=x onerror="alert('xss')">&`),
    '&lt;img src=x onerror=&quot;alert(&#39;xss&#39;)&quot;&gt;&amp;',
  );

  const rendered = renderSafeCupidMarkdown(
    '你好 **满子**\n\n- 第一条 *重点* `code`\n- <script>alert(1)</script>',
  );
  assert.match(rendered, /<strong>满子<\/strong>/);
  assert.match(rendered, /<em>重点<\/em>/);
  assert.match(rendered, /<code>code<\/code>/);
  assert.doesNotMatch(rendered, /<script>/i);
  assert.match(rendered, /&lt;script&gt;alert\(1\)&lt;\/script&gt;/);
});

test('sanitizeImageUrl, sanitizeCssColor, and sanitizeTelHref reject unsafe schemes/values', () => {
  assert.equal(sanitizeImageUrl('javascript:alert(1)'), '');
  assert.equal(sanitizeImageUrl('//evil.example/a.png'), '');
  assert.equal(sanitizeImageUrl('https://cdn.example/photo.webp'), 'https://cdn.example/photo.webp');
  assert.equal(sanitizeImageUrl('/assets/v16/hero.webp'), '/assets/v16/hero.webp');
  assert.equal(sanitizeImageUrl('data:image/svg+xml;base64,PHN2Zz4='), '');

  assert.equal(sanitizeCssColor('#FAF6F0'), '#FAF6F0');
  assert.equal(sanitizeCssColor('rgba(24, 36, 50, 0.85)'), 'rgba(24, 36, 50, 0.85)');
  assert.equal(sanitizeCssColor('expression(alert(1))', '#111111'), '#111111');

  assert.equal(sanitizeTelHref('tel:+86-400-161-9995 (免费)'), '+86-400-161-9995');
});

test('stripMachinePrefixes & truncateBalancedText remove robotic copy and unclosed brackets', () => {
  assert.equal(stripMachinePrefixes('日常事件记录：和满子去安福路吃糖水'), '和满子去安福路吃糖水');
  assert.equal(stripMachinePrefixes('日常随手记：阿宁对芒果过敏'), '阿宁对芒果过敏');
  assert.equal(
    stripMachinePrefixes('已核对和阿宁相关的 4 条原始手帐（吃芒果喉咙会痒；胶片机抓拍）。 同时关联了 2 条跨人现场记录。'),
    '吃芒果喉咙会痒；胶片机抓拍',
  );

  // Never slice inside Chinese parentheses leaving an unclosed `（`
  const cut = truncateBalancedText('妈妈农历冬月十四（12 月 22 日）生日', 12);
  assert.ok(!cut.includes('（') || cut.includes('）'), `Unbalanced parens in: ${cut}`);
  assert.equal(cleanSeedCareReminderTitle('大壮 12 月 14 日要搬家去浦东新租房'), '大壮要搬家去浦东新租房');
  assert.equal(cleanSeedCareReminderTitle('妈妈农历冬月十四（12 月 22 日）生日'), '妈妈农历冬月十四生日');
});

test('localizeApiError & extractApiErrorCode cover otp_delivery_failed, ai_consent_required, circle_slug_conflict', () => {
  assert.equal(extractApiErrorCode({ error: { code: 'ai_consent_required' } }), 'ai_consent_required');
  assert.equal(extractApiErrorCode({ code: 'otp_delivery_failed' }), 'otp_delivery_failed');

  assert.match(localizeApiError('SMTP error', 503, 'otp_delivery_failed'), /验证码邮件/);
  assert.match(localizeApiError('AI disabled', 403, 'ai_consent_required'), /AI 陪伴与智能整理已暂停/);
  assert.match(localizeApiError('slug already exists', 409, 'circle_slug_conflict'), /友圈名称/);
  assert.match(localizeApiError('Silver forbidden', 400, 'silver_tier_photo_forbidden'), /银箭模式/);
  assert.doesNotMatch(localizeApiError('Silver forbidden', 400, 'silver_tier_photo_forbidden'), /银盾/);
});

test('sessionEpoch race protection rejects stale refresh/loader callbacks after logout bump', async () => {
  const ctrl = createSessionEpochController(0);
  const startEpoch = ctrl.current();
  let committedSession = null;

  let resolveFetch;
  const inflightRefresh = ctrl.runGuarded(
    () => new Promise((r) => { resolveFetch = r; }),
    (token) => { committedSession = token; },
  );

  // Simulate user clicking Logout while refresh is in-flight
  const nextEpoch = ctrl.bump();
  assert.equal(nextEpoch, startEpoch + 1);
  assert.equal(ctrl.isCurrent(startEpoch), false);
  assert.equal(ctrl.isCurrent(nextEpoch), true);

  // Old refresh resolves AFTER logout — MUST NOT resurrect session
  resolveFetch({ accessToken: 'stale-token-from-account-A' });
  const outcome = await inflightRefresh;
  assert.equal(outcome.stale, true);
  assert.equal(committedSession, null);
});

test('account reset manifest wipes STORAGE_SILVER_PIN_KEY, all account keys, and in-memory caches', () => {
  const store = new Map([
    [STORAGE_SESSION_KEY, '{"userId":"a"}'],
    [STORAGE_GUEST_EMAIL_KEY, 'a@mindweave.app'],
    [STORAGE_LIGHTING_KEY, 'evening'],
    [STORAGE_FACEID_KEY, '1'],
    [STORAGE_SILVER_PIN_KEY, '9876'],
    ['unrelated_key', 'keep'],
  ]);
  const fakeStorage = {
    removeItem(k) { store.delete(k); },
    getItem(k) { return store.get(k) ?? null; },
  };

  assert.ok(ACCOUNT_STORAGE_KEYS.includes(STORAGE_SILVER_PIN_KEY));
  const cleared = clearAccountStorage(fakeStorage);
  assert.equal(cleared.length, ACCOUNT_STORAGE_KEYS.length);
  for (const k of ACCOUNT_STORAGE_KEYS) {
    assert.equal(fakeStorage.getItem(k), null, `${k} must be wiped on account reset`);
  }
  assert.equal(fakeStorage.getItem('unrelated_key'), 'keep');

  const signedUrlCache = new Map([['/media/a', { url: 'x', expSec: 999 }]]);
  const ticketOklabCache = new Map([['k', { bg: '#000' }]]);
  const modalReturnFocusMap = new Map([['dossierSheet', {}]]);
  const count = clearAccountCaches([signedUrlCache, ticketOklabCache, modalReturnFocusMap]);
  assert.equal(count, 3);
  assert.equal(signedUrlCache.size, 0);
  assert.equal(ticketOklabCache.size, 0);
  assert.equal(modalReturnFocusMap.size, 0);
});

test('parseSseBlocks handles split multi-byte UTF-8 chunks and final decoder flush', () => {
  const encoder = new TextEncoder();
  const decoder = new TextDecoder('utf-8');
  const fullStream = [
    'event: delta\ndata: {"text":"你好，满子"}\n\n',
    'event: done\ndata: {"whisperNote":"记得少冰去糖"}',
  ].join('');
  const rawBytes = encoder.encode(fullStream);

  // Split right inside a 3-byte Chinese UTF-8 character (`满`)
  const splitIdx = 26;
  const chunk1 = rawBytes.subarray(0, splitIdx);
  const chunk2 = rawBytes.subarray(splitIdx);

  let buf = '';
  const allEvents = [];

  buf += decoder.decode(chunk1, { stream: true });
  let step = parseSseBlocks(buf, { flush: false });
  buf = step.remainder;
  allEvents.push(...step.events);

  buf += decoder.decode(chunk2, { stream: true });
  step = parseSseBlocks(buf, { flush: false });
  buf = step.remainder;
  allEvents.push(...step.events);

  // Final flush without trailing blank line (mirrors stream `done: true`)
  buf += decoder.decode();
  step = parseSseBlocks(buf, { flush: true });
  allEvents.push(...step.events);

  assert.equal(allEvents.length, 2);
  assert.equal(allEvents[0].event, 'delta');
  assert.equal(allEvents[0].data.text, '你好，满子');
  assert.equal(allEvents[1].event, 'done');
  assert.equal(allEvents[1].data.whisperNote, '记得少冰去糖');
});

test('formatRelativeSeedBundleDates shifts committed seed_bundle.json relative to today without mutating source', () => {
  const bundlePath = path.join(WEBAPP_DIR, 'assets/v16/seed_bundle.json');
  const rawBundle = JSON.parse(fs.readFileSync(bundlePath, 'utf-8'));
  const fixedToday = new Date(2026, 11, 29); // 2026-12-29 local

  const shifted = formatRelativeSeedBundleDates(rawBundle, fixedToday);
  const allIso = [];
  for (const p of shifted.personas) {
    for (const arr of [p.voice_memos, p.chat_records, p.photo_records, p.shield_logs]) {
      for (const item of (arr || [])) {
        if (item._shiftedIso) allIso.push(item._shiftedIso);
      }
    }
    for (const cd of (p.care_days || [])) {
      assert.doesNotMatch(cd.title, /12\s*月\s*\d+\s*日/, `Stale date left in reminder title: ${cd.title}`);
      assert.match(cd._shiftedOnceDate, /^\d{4}-\d{2}-\d{2}$/);
    }
  }
  allIso.sort();
  assert.equal(allIso[allIso.length - 1], '2026-12-28', 'Newest demo record should shift to yesterday (today - 1d)');
  // Source object was not mutated
  assert.equal(rawBundle.personas[0].voice_memos[0].date, '11·18');
});

test('webapp static contracts: zero stray 银盾, zero dead rings CSS, global [hidden], favicon, v=25, WebKit redlines', () => {
  const html = fs.readFileSync(path.join(WEBAPP_DIR, 'index.html'), 'utf-8');
  const css = fs.readFileSync(path.join(WEBAPP_DIR, 'styles/app.css'), 'utf-8');
  const js = fs.readFileSync(path.join(WEBAPP_DIR, 'scripts/app.mjs'), 'utf-8');
  const seed = fs.readFileSync(path.join(WEBAPP_DIR, 'assets/v16/seed_bundle.json'), 'utf-8');

  // Canonical 金箭 / 银箭 naming — zero stray 银盾 in user-facing webapp files
  assert.equal(html.includes('银盾'), false, 'Stray 银盾 in index.html');
  assert.equal(js.includes('银盾'), false, 'Stray 银盾 in app.mjs');
  assert.equal(seed.includes('银盾'), false, 'Stray 银盾 in seed_bundle.json');

  // Favicon exists and is non-empty
  assert.ok(fs.statSync(path.join(WEBAPP_DIR, 'favicon.ico')).size > 100);
  assert.match(html, /favicon\.ico\?v=25/);
  assert.match(html, /app\.css\?v=25/);
  assert.match(html, /app\.mjs\?v=25/);

  // Global [hidden] guard & P0-09 voice-seg transition fix
  assert.match(css, /\[hidden\]\s*\{\s*display:\s*none\s*!important;\s*\}/);
  assert.doesNotMatch(css, /\.voice-seg\s*\{[^}]*transition:[^;]*\bcolor\b/);
  assert.doesNotMatch(css, /\.rings-|kind-rings|data-scale="rings"/);

  // Zero default 0000 leak in wrong-PIN errors
  assert.doesNotMatch(js, /密码不正确，请核对后重试（/);
  assert.match(js, /onNativeEvent\('biometrics\.passcodeFallback'/);

  // Zero dead symbols
  assert.equal(js.includes('STORAGE_DEMO_NAMES_KEY'), false);
  assert.equal(js.includes('function renderRingsFeed('), false);
  assert.equal(js.includes('function openLightboxById('), false);
});

test('Round 2 P1/P2 UX craft regressions stay permanently locked in CSS & JS', () => {
  const css = fs.readFileSync(path.join(WEBAPP_DIR, 'styles/app.css'), 'utf-8');
  const js = fs.readFileSync(path.join(WEBAPP_DIR, 'scripts/app.mjs'), 'utf-8');

  // P1-1: Settings timezone stacks vertically on narrow screens
  assert.match(css, /@media\s*\(max-width:\s*520px\)\s*\{[\s\S]*?\.settings-pref-row\.is-tz-row/);
  assert.match(js, /settings-pref-row is-tz-row/);

  // P1-2: Bright-photo collapsed hero uses light porcelain + dark ink; dark collapsed uses #FAF6F0
  assert.match(css, /html\.is-hero-collapsed\[data-photo-luma="bright"\]\[data-has-photo="true"\]:not\(\[data-tier="silver"\]\):not\(\[data-lighting="evening"\]\)\s+\.portrait-window/);
  assert.match(css, /\.portrait-window\.is-hero-collapsed\s+\.person-name-h1\s*\{[\s\S]*?color:\s*#FAF6F0/);

  // P1-3: Global Cupid short 1-line placeholder & non-wrapping spark badge
  assert.match(js, /'问问友圈里的事…'/);
  assert.match(css, /\.cupid-spark-badge\s*\{[\s\S]*?white-space:\s*nowrap;[\s\S]*?flex-shrink:\s*0;/);

  // P1-5: Dossier role deduplication
  assert.match(js, /roleStr\.includes\(tierLbl\)/);

  // P2 craft: warm bronze expand link, 1-line season headers, moments countdown pill, sticky search mask, clean Silver copy
  assert.match(css, /\.transcript-expand-btn\s*\{[\s\S]*?text-decoration:\s*none;/);
  assert.match(css, /\.transcript-expand-btn\s*\{\s*color:\s*#6E4E2E;\s*\}/);
  assert.match(css, /\.season-tile-toggle\s*\{[\s\S]*?white-space:\s*nowrap;[\s\S]*?flex-shrink:\s*0;/);
  assert.match(css, /\.mw-moments-care-days\s*\{[\s\S]*?flex-shrink:\s*0;/);
  assert.match(css, /\.dir-search-sticky-dock\s*\{[\s\S]*?position:\s*sticky;/);
  assert.equal(js.includes('不卑不亢'), false, 'Slop phrase 不卑不亢 must stay removed');
  assert.match(js, /清晰克制/);
  assert.match(js, /syncAuthOtpRequestBtnUi\(true\)/);
  assert.match(js, /const userIdx = threadList\.indexOf\(userMsg\);/);
});

test('Organ-1 Edge native bridge exports degrade safely outside iOS WKWebView and wire into app.mjs', async () => {
  const bridge = await import('../../src/mindweave/webapp/scripts/native_bridge.mjs');
  const compact = await import('../../src/mindweave/webapp/scripts/edge_prompt_compact.mjs');
  assert.equal(typeof bridge.getEdgePrearchiveStatus, 'function');
  assert.equal(typeof bridge.runEdgePrearchive, 'function');
  assert.equal(typeof bridge.unloadEdgePrearchive, 'function');
  assert.equal(typeof bridge.downloadEdgePrearchiveModel, 'function');
  assert.equal(typeof bridge.cancelEdgePrearchiveDownload, 'function');
  assert.equal(typeof bridge.deleteEdgePrearchiveModel, 'function');
  assert.equal(typeof compact.buildCompactEdgeExtractPrompt, 'function');
  assert.equal(typeof compact.buildCompactEdgeScreenshotPrompt, 'function');

  const status = await bridge.getEdgePrearchiveStatus();
  assert.equal(status.ok, false);
  assert.equal(status.ready, false);
  assert.equal(status.unavailable, true);

  const runRes = await bridge.runEdgePrearchive({ task: 'extract_record', text: '测试' });
  assert.equal(runRes.ok, false);
  assert.equal(runRes.fallbackToCloud, true);

  const dlRes = await bridge.downloadEdgePrearchiveModel({ url: 'https://example.com/m.gguf' });
  assert.equal(dlRes.ok, false);
  assert.equal(dlRes.unavailable, true);

  const unloadRes = await bridge.unloadEdgePrearchive();
  assert.equal(unloadRes.ok, true);
  assert.equal(unloadRes.skipped, true);

  const prompt = compact.buildCompactEdgeExtractPrompt({
    userInput: '满子对花生过敏',
    currentDate: '2026-12-30',
    routeMode: 'current',
    inputSource: 'voice',
    scopedPersonId: '11111111-1111-1111-1111-111111111111',
    scopedPersonTier: 'gold',
    knownPersons: [{ id: '11111111-1111-1111-1111-111111111111', name: '满子', tier: 'gold', aliases: ['小满'] }],
  });
  assert.match(prompt, /current_date=2026-12-30/);
  assert.match(prompt, /scoped_person_id=11111111-1111-1111-1111-111111111111/);
  assert.match(prompt, /满子对花生过敏/);
  assert.match(prompt, /"safety_flag":"normal\|crisis\|/);
  assert.ok(prompt.length < 2400, `Compact prompt too long: ${prompt.length}`);

  const js = fs.readFileSync(path.join(WEBAPP_DIR, 'scripts/app.mjs'), 'utf-8');
  assert.match(js, /hasNativeChannel\('mwEdgePrearchive'\)/);
  assert.match(js, /buildCompactEdgeExtractPrompt/);
  assert.match(js, /edgeExtraction/);
  assert.match(js, /edgeScreenshotParse/);
  assert.match(js, /edgeModelProfile/);
});


