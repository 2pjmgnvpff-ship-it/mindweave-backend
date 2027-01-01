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
} from '../../src/mindweave/webapp/scripts/dom_safe.mjs?v=26';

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
} from '../../src/mindweave/webapp/scripts/state_epoch.mjs?v=26';

import {
  STORAGE_SILVER_PIN_KEY as moduleSilverPinKey,
  assignCollisionFreeMonograms,
  buildPinyinSearchTokens,
  computeBaseMonogram,
  isSilverPerson,
  localizeApiError as moduleLocalizeApiError,
  makeUuid,
  sanitizeCssColor as moduleSanitizeCssColor,
} from '../../src/mindweave/webapp/scripts/modules/pinyin_and_text.mjs?v=26';

import {
  daysInSolarMonth,
  formatLocalIsoDate,
  formatLunarDisplay,
  formatShortDate,
  getDefaultFutureSolarDate,
  parseChineseReminderDate,
  parseRecordIsoDate,
  resolveReminderEventDate,
} from '../../src/mindweave/webapp/scripts/modules/dates_and_lunar.mjs?v=26';

import {
  inferUploadMime,
  serializeFormDataForIos,
  signedUrlCache,
  stabilizeSignedUrl,
} from '../../src/mindweave/webapp/scripts/modules/ios_multipart.mjs?v=26';

import {
  buildPhotoTicketInnerHtml,
  getPhotoTicketData,
  ticketThemeFromPalette,
} from '../../src/mindweave/webapp/scripts/modules/chroma_and_oklab.mjs?v=26';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const WEBAPP_DIR = path.resolve(__dirname, '../../src/mindweave/webapp');

function collectMjsFiles(dir) {
  const results = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      results.push(...collectMjsFiles(full));
    } else if (entry.isFile() && entry.name.endsWith('.mjs')) {
      results.push(full);
    }
  }
  return results.sort();
}

function stripJsStringsAndComments(code) {
  let out = '';
  let i = 0;
  const n = code.length;
  const tplStack = [];
  while (i < n) {
    const ch = code[i];
    const nxt = code[i + 1];
    if (ch === '/' && nxt === '/') {
      while (i < n && code[i] !== '\n') i += 1;
      continue;
    }
    if (ch === '/' && nxt === '*') {
      i += 2;
      while (i < n && !(code[i] === '*' && code[i + 1] === '/')) i += 1;
      i += 2;
      out += ' ';
      continue;
    }
    if (ch === '"' || ch === "'") {
      const q = ch;
      i += 1;
      while (i < n) {
        if (code[i] === '\\') { i += 2; continue; }
        if (code[i] === q) { i += 1; break; }
        i += 1;
      }
      out += ' "" ';
      continue;
    }
    if (ch === '`') {
      i += 1;
      out += ' "" ';
      while (i < n) {
        if (code[i] === '\\') { i += 2; continue; }
        if (code[i] === '`') { i += 1; break; }
        if (code[i] === '$' && code[i + 1] === '{') {
          i += 2;
          tplStack.push(0);
          out += ' ( ';
          break;
        }
        i += 1;
      }
      continue;
    }
    if (ch === '/' && nxt !== '/' && nxt !== '*') {
      const prev = out.trimEnd();
      const last = prev[prev.length - 1] || '';
      if (!prev || '=(:,[!&|?;{}~+-*^%<>'.includes(last) || /\b(?:return|case|throw|in|of|typeof|void|delete)$/.test(prev)) {
        i += 1;
        let inClass = false;
        while (i < n && code[i] !== '\n') {
          if (code[i] === '\\') { i += 2; continue; }
          if (code[i] === '[') inClass = true;
          else if (code[i] === ']') inClass = false;
          else if (code[i] === '/' && !inClass) { i += 1; break; }
          i += 1;
        }
        while (i < n && /[a-z]/i.test(code[i])) i += 1;
        out += ' /r/ ';
        continue;
      }
    }
    if (tplStack.length > 0) {
      if (ch === '{') tplStack[tplStack.length - 1] += 1;
      else if (ch === '}') {
        if (tplStack[tplStack.length - 1] === 0) {
          tplStack.pop();
          i += 1;
          out += ' ) ';
          while (i < n) {
            if (code[i] === '\\') { i += 2; continue; }
            if (code[i] === '`') { i += 1; break; }
            if (code[i] === '$' && code[i + 1] === '{') {
              i += 2;
              tplStack.push(0);
              out += ' ( ';
              break;
            }
            i += 1;
          }
          continue;
        }
        tplStack[tplStack.length - 1] -= 1;
      }
    }
    out += ch;
    i += 1;
  }
  return out;
}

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

  const localSignedCache = new Map([['/media/a', { url: 'x', expSec: 999 }]]);
  const ticketOklabCache = new Map([['k', { bg: '#000' }]]);
  const modalReturnFocusMap = new Map([['dossierSheet', {}]]);
  const count = clearAccountCaches([localSignedCache, ticketOklabCache, modalReturnFocusMap]);
  assert.equal(count, 3);
  assert.equal(localSignedCache.size, 0);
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

test('modules/dates_and_lunar.mjs?v=26: getDefaultFutureSolarDate & solar/lunar formatting work live', () => {
  const tomorrow = getDefaultFutureSolarDate(1);
  assert.ok(Number.isInteger(tomorrow.year) && tomorrow.year >= 2026);
  assert.ok(tomorrow.month >= 1 && tomorrow.month <= 12);
  assert.ok(tomorrow.day >= 1 && tomorrow.day <= 31);

  const isoTomorrow = formatLocalIsoDate(tomorrow);
  assert.match(isoTomorrow, /^\d{4}-\d{2}-\d{2}$/);
  assert.equal(formatShortDate('2026-12-30'), '12·30');
  assert.equal(daysInSolarMonth(2024, 2), 29);
  assert.equal(daysInSolarMonth(2026, 2), 28);
  assert.equal(formatLunarDisplay(11, 14, false), '农历冬月十四');
  assert.equal(formatLunarDisplay(4, 1, true), '农历闰四月初一');
  assert.equal(resolveReminderEventDate({ rule: 'once', onceDate: '2027-01-15' }), '2027-01-15');
  assert.equal(parseRecordIsoDate({ date: '2026-11-15', happenedOn: '2026-12-30' }), '2026-11-15');
  assert.equal(parseChineseReminderDate('2027年2月14日 约满子吃饭')?.iso, '2027-02-14');
});

test('modules/pinyin_and_text.mjs?v=26: Single Source of Truth sanitizers, Pinyin indexing & monograms', () => {
  // Proves Single Source of Truth (no duplicate broken sanitizeCssColor without SAFE_HEX_COLOR_RE)
  assert.equal(moduleSanitizeCssColor, sanitizeCssColor);
  assert.equal(moduleLocalizeApiError, localizeApiError);
  assert.equal(moduleSilverPinKey, STORAGE_SILVER_PIN_KEY);
  assert.equal(moduleSanitizeCssColor('#aabbcc'), '#aabbcc');
  assert.equal(moduleSanitizeCssColor('javascript:alert(1)', '#123456'), '#123456');

  const py = buildPinyinSearchTokens('室友赵凯');
  assert.equal(py.firstLetter, 'Z');
  assert.match(py.initials, /\bzk\b/);
  assert.match(py.full, /zhaokai/);

  assert.equal(computeBaseMonogram('室友赵凯'), '赵');
  assert.equal(computeBaseMonogram('阿K'), 'K');

  const people = [{ name: '满子' }, { name: '室友赵凯' }, { name: '阿K' }];
  assignCollisionFreeMonograms(people);
  assert.deepEqual(people.map((p) => p.initial), ['满', '赵', 'K']);
  assert.equal(isSilverPerson({ tier: 'silver' }), true);
  assert.equal(isSilverPerson({ tier: 'gold' }), false);
  assert.match(makeUuid(), /^[0-9a-f-]{36}$/i);
});

test('modules/chroma_and_oklab.mjs?v=26: OKLab WCAG >= 5.5:1 guard & safe ticket HTML builder', () => {
  const warmTheme = ticketThemeFromPalette(['#8f6448']);
  assert.match(warmTheme.washSolid, /^#[0-9a-f]{6}$/i);
  assert.equal(warmTheme.ink, '#F9F4EB');
  assert.ok(warmTheme.contrastRatio >= 5.5, `Expected WCAG >= 5.5, got ${warmTheme.contrastRatio}`);

  // Even pure white input must be shaped dark enough to satisfy WCAG >= 5.5 against cream ink
  const brightTheme = ticketThemeFromPalette(['#ffffff']);
  assert.ok(brightTheme.contrastRatio >= 5.5, `Bright palette failed WCAG guard: ${brightTheme.contrastRatio}`);

  const rec = {
    id: 'rec_ticket_1',
    img: '/assets/v16/yf_manzi_hero.webp',
    card_title: '安福路糖水 <script>alert(1)</script>',
    date: '2026-11-15',
    backText: '桂花酒酿圆子少冰',
    palette: ['#8f6448'],
  };
  const td = getPhotoTicketData(rec);
  assert.equal(td.year, '2026');
  assert.equal(td.month, '11');
  assert.equal(td.day, '15');
  assert.equal(td.hasBack, true);

  const html = buildPhotoTicketInnerHtml(rec, { compact: true });
  assert.match(html, /class="mw-photo-ticket is-compact"/);
  assert.match(html, /背面有字 ↻/);
  assert.match(html, /2026/);
  assert.doesNotMatch(html, /<script>/i);
  assert.match(html, /&lt;script&gt;alert\(1\)&lt;\/script&gt;/);
});

test('modules/ios_multipart.mjs?v=26: serializeFormDataForIos encodes multipart fields & binary blobs', async () => {
  const fd = new FormData();
  fd.append('source', 'photo');
  const blob = new Blob([new Uint8Array([0x89, 0x50, 0x4e, 0x47])], { type: 'image/png' });
  fd.append('file', blob, 'ticket.png');

  const { body, contentType } = await serializeFormDataForIos(fd);
  assert.ok(body instanceof Uint8Array);
  assert.match(contentType, /^multipart\/form-data; boundary=----MWIOSBoundary/);
  const boundary = contentType.split('boundary=')[1];
  const decoded = new TextDecoder().decode(body);
  assert.ok(decoded.includes(`--${boundary}\r\n`));
  assert.ok(decoded.includes('Content-Disposition: form-data; name="source"\r\n\r\nphoto\r\n'));
  assert.ok(decoded.includes('name="file"; filename="ticket.png"'));
  assert.ok(decoded.includes('Content-Type: image/png\r\n\r\n'));
  assert.ok(decoded.endsWith(`--${boundary}--\r\n`));

  assert.equal(inferUploadMime('clip.m4a', 'application/octet-stream'), 'audio/mp4');
  assert.equal(inferUploadMime('hero.webp', ''), 'image/webp');

  signedUrlCache.clear();
  const u1 = '/v1/media/42?sig=aaa&exp=9999999999';
  const u2 = '/v1/media/42?sig=bbb&exp=9999999999';
  assert.equal(stabilizeSignedUrl(u1), u1);
  assert.equal(stabilizeSignedUrl(u2), u1, 'Cached non-expiring signed URL should stay stable');
  assert.equal(stabilizeSignedUrl(u2, true), u2, 'forceRefresh should replace cached signed URL');
  signedUrlCache.clear();
});

test('app.mjs static undefined-identifier smoke check & ESM ?v=26 import/export integrity', async () => {
  const scriptsDir = path.join(WEBAPP_DIR, 'scripts');
  const mjsFiles = collectMjsFiles(scriptsDir);
  assert.ok(mjsFiles.length >= 8, `Expected >= 8 .mjs files, found ${mjsFiles.length}`);

  // 1. Every relative import in every .mjs file MUST carry ?v=26 AND resolve to real exported bindings
  const importRe = /import\s*\{([^}]+)\}\s*from\s*['"]([^'"]+)['"]\s*;/g;
  for (const filePath of mjsFiles) {
    const src = fs.readFileSync(filePath, 'utf-8');
    for (const m of src.matchAll(importRe)) {
      const spec = m[2];
      assert.match(spec, /\?v=26$/, `${path.relative(WEBAPP_DIR, filePath)} import "${spec}" missing ?v=26`);
      const targetUrl = new URL(spec, `file://${filePath}`);
      const mod = await import(targetUrl.href);
      const names = m[1].split(',').map((s) => s.trim()).filter(Boolean).map((s) => s.split(/\s+as\s+/)[0].trim());
      for (const name of names) {
        assert.ok(name in mod, `${path.relative(WEBAPP_DIR, filePath)} imports missing export "${name}" from ${spec}`);
      }
    }
  }

  // 2. Every standalone function call in app.mjs MUST resolve to a declared/imported binding or standard global
  const appSrc = fs.readFileSync(path.join(scriptsDir, 'app.mjs'), 'utf-8');
  const clean = stripJsStringsAndComments(appSrc);
  const declared = new Set();

  for (const m of clean.matchAll(/import\s*\{([^}]+)\}\s*from/g)) {
    for (const part of m[1].split(',')) {
      const s = part.trim();
      if (!s) continue;
      const asParts = s.split(/\s+as\s+/);
      declared.add((asParts[1] || asParts[0]).trim());
    }
  }
  for (const m of clean.matchAll(/\bfunction\s+([A-Za-z_$][\w$]*)\s*\(/g)) {
    declared.add(m[1]);
  }
  for (const m of clean.matchAll(/\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)/g)) {
    declared.add(m[1]);
  }
  for (const m of clean.matchAll(/\b(?:const|let|var)\s*\{([^}]+)\}/g)) {
    for (const p of m[1].split(',')) {
      const tok = p.trim().split('=')[0].trim();
      const parts = tok.split(':');
      const id = (parts[1] || parts[0]).replace(/^\.\.\./, '').trim();
      if (/^[A-Za-z_$][\w$]*$/.test(id)) declared.add(id);
    }
  }
  for (const m of clean.matchAll(/\b(?:const|let|var)\s*\[([^\]]+)\]/g)) {
    for (const p of m[1].split(',')) {
      const id = p.trim().split('=')[0].replace(/^\.\.\./, '').trim();
      if (/^[A-Za-z_$][\w$]*$/.test(id)) declared.add(id);
    }
  }
  for (const m of clean.matchAll(/(?:function\s*[A-Za-z_$]?[\w$]*\s*|\bcatch\s*)\(([^)]*)\)/g)) {
    for (const idm of m[1].matchAll(/\b([A-Za-z_$][\w$]*)\b/g)) declared.add(idm[1]);
  }
  for (const m of clean.matchAll(/\(([^()]*)\)\s*=>/g)) {
    for (const idm of m[1].matchAll(/\b([A-Za-z_$][\w$]*)\b/g)) declared.add(idm[1]);
  }
  for (const m of clean.matchAll(/\b([A-Za-z_$][\w$]*)\s*=>/g)) {
    declared.add(m[1]);
  }

  const jsAndDomGlobals = new Set([
    'if', 'for', 'while', 'switch', 'catch', 'return', 'typeof', 'void', 'delete', 'new', 'throw', 'await', 'yield',
    'import', 'super', 'function', 'class', 'async', 'else', 'do', 'try', 'finally', 'case', 'default', 'break', 'continue',
    'of', 'in',
    'Array', 'Boolean', 'Date', 'Error', 'Function', 'Intl', 'JSON', 'Map', 'Math', 'Number', 'Object', 'Promise',
    'Proxy', 'Reflect', 'RegExp', 'Set', 'String', 'Symbol', 'TypeError', 'WeakMap', 'WeakSet', 'BigInt',
    'URL', 'URLSearchParams', 'FormData', 'Blob', 'File', 'FileReader', 'Headers', 'Request', 'Response',
    'AbortController', 'TextEncoder', 'TextDecoder', 'Uint8Array', 'Uint8ClampedArray', 'Int32Array', 'Float32Array', 'ArrayBuffer',
    'parseInt', 'parseFloat', 'isNaN', 'isFinite', 'encodeURIComponent', 'decodeURIComponent', 'encodeURI', 'decodeURI',
    'atob', 'btoa', 'setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'requestAnimationFrame', 'cancelAnimationFrame',
    'queueMicrotask', 'structuredClone', 'fetch', 'console', 'window', 'document', 'navigator', 'location', 'history',
    'localStorage', 'sessionStorage', 'crypto', 'performance', 'getComputedStyle', 'matchMedia', 'CustomEvent', 'Event',
    'MutationObserver', 'ResizeObserver', 'IntersectionObserver', 'Audio', 'Image', 'MediaRecorder', 'AudioContext',
    'webkitAudioContext', 'SpeechRecognition', 'webkitSpeechRecognition', 'HTMLElement', 'Element', 'Node', 'NodeFilter',
    'DOMParser', 'XMLSerializer', 'CSS', 'globalThis', 'self', 'undefined', 'NaN', 'Infinity',
  ]);

  const unresolved = [];
  for (const m of clean.matchAll(/(?<![.\w$])([A-Za-z_$][\w$]*)\s*\(/g)) {
    const name = m[1];
    if (declared.has(name) || jsAndDomGlobals.has(name)) continue;
    const before = clean.slice(Math.max(0, m.index - 20), m.index).trimEnd();
    if (before.endsWith('{') || before.endsWith(',') || before.endsWith('async')) {
      let depth = 1;
      let j = m.index + m[0].length;
      while (j < clean.length && depth > 0) {
        if (clean[j] === '(') depth += 1;
        else if (clean[j] === ')') depth -= 1;
        j += 1;
      }
      if (clean.slice(j).trimStart().startsWith('{')) continue;
    }
    unresolved.push(name);
  }
  assert.deepEqual(
    [...new Set(unresolved)],
    [],
    `Unresolved standalone function call(s) in app.mjs: ${[...new Set(unresolved)].join(', ')}`,
  );
});

test('webapp static contracts: zero stray 银盾 across all .mjs, zero dead rings CSS, global [hidden], favicon, v=26, Apple contract, WebKit redlines', () => {
  const html = fs.readFileSync(path.join(WEBAPP_DIR, 'index.html'), 'utf-8');
  const css = fs.readFileSync(path.join(WEBAPP_DIR, 'styles/app.css'), 'utf-8');
  const js = fs.readFileSync(path.join(WEBAPP_DIR, 'scripts/app.mjs'), 'utf-8');
  const seed = fs.readFileSync(path.join(WEBAPP_DIR, 'assets/v16/seed_bundle.json'), 'utf-8');

  // Canonical 金箭 / 银箭 naming — zero stray 银盾 in ANY user-facing webapp file or ESM module
  assert.equal(html.includes('银盾'), false, 'Stray 银盾 in index.html');
  assert.equal(seed.includes('银盾'), false, 'Stray 银盾 in seed_bundle.json');
  for (const mjsPath of collectMjsFiles(path.join(WEBAPP_DIR, 'scripts'))) {
    const content = fs.readFileSync(mjsPath, 'utf-8');
    assert.equal(content.includes('银盾'), false, `Stray 银盾 in ${path.relative(WEBAPP_DIR, mjsPath)}`);
  }

  // Favicon exists and is non-empty; cache-bust version consistently at v=26
  assert.ok(fs.statSync(path.join(WEBAPP_DIR, 'favicon.ico')).size > 100);
  assert.match(html, /favicon\.ico\?v=26/);
  assert.match(html, /app\.css\?v=26/);
  assert.match(html, /app\.mjs\?v=26/);

  // Sign in with Apple contract matches backend AppleAuthRequest (displayEmail, never fullName/email)
  const appleBlock = js.split("apiJson('/auth/apple'", 2)[0].slice(-450);
  assert.match(appleBlock, /nativeRes\.displayEmail/);
  assert.match(appleBlock, /applePayload\.displayEmail\s*=/);
  assert.doesNotMatch(appleBlock, /\bfullName\s*:/);
  assert.doesNotMatch(appleBlock, /\bemail\s*:\s*nativeRes\.email/);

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

test('Launch consumer purity, spoken date self-correction, and 0-friend/iOS voice contracts', () => {
  const html = fs.readFileSync(path.join(WEBAPP_DIR, 'index.html'), 'utf-8');
  const css = fs.readFileSync(path.join(WEBAPP_DIR, 'styles/app.css'), 'utf-8');
  const js = fs.readFileSync(path.join(WEBAPP_DIR, 'scripts/app.mjs'), 'utf-8');

  // 1. Spoken self-correction date resolution ("说是下周五，哦不对是下周六出发" -> next Saturday)
  const friOnly = parseChineseReminderDate('说是下周五出发');
  const satOnly = parseChineseReminderDate('是下周六出发');
  const selfCorrected = parseChineseReminderDate('她打算去大理待一周，说是下周五，哦不对是下周六出发。');
  assert.ok(friOnly && satOnly && selfCorrected);
  assert.equal(selfCorrected.iso, satOnly.iso);
  assert.notEqual(selfCorrected.iso, friOnly.iso);

  // 2. Zero built-in sample chips & hidden demo pack by default in launch mode
  assert.equal(html.includes('capSamplesRow'), false, '#capSamplesRow must be removed');
  assert.equal(html.includes('data-cap-sample'), false, 'built-in capture sample chips must be removed');
  assert.match(html, /id="btnLoadDemoPack"\s+type="button"\s+hidden/);
  assert.equal(html.includes('也可先载入示范手帐体验'), false);
  assert.equal(js.includes('DEMO_SEED_CANONICAL_NAMES'), false, 'real friends named 阿哲/妈妈 must never be falsely flagged as demo seed');
  assert.match(js, /const isDemoSeed = Boolean\(rawVt\.isDemoSeed === true\);/);

  // 3. Zero developer/compliance jargon in consumer UI
  for (const banned of [
    'GB 45438-2025',
    '《个保法》',
    '《个人信息保护法》',
    '（DEK）',
    '独立 DEK',
    'Lumina 实时生效',
    '同名消歧',
    '自动剥离 EXIF',
    '批量剥离 EXIF',
    '已剥离 EXIF',
    '智能 OCR',
    '微信截图 OCR',
    '真原图琉璃色域',
  ]) {
    assert.equal(html.includes(banned), false, `index.html must not expose jargon: ${banned}`);
    assert.equal(js.includes(banned), false, `app.mjs must not expose jargon: ${banned}`);
  }

  // 4. Cupid voice dictation button + CaptureSheet Stop-then-Save .m4a + 0-friend backend-ASR promotion
  assert.match(html, /id="btnCupidVoice"/);
  assert.match(css, /\.cupid-voice-btn\s*\{/);
  assert.match(js, /toggleCupidVoiceDictation/);
  assert.match(js, /cvState\.mode === 'ios_native' && \(cvState\.sessionId \|\| cvState\.nativeAudioUrl\)/);
  assert.match(js, /const resolvedCaptureText = finalRaw \|\| String\(res\?\.transcript \|\| ''\)\.trim\(\);/);
  assert.match(js, /autoPromoteColdStartFirstPerson\(resolvedCaptureText,\s*res\)/);
});

test('52-Defect Remediation Track 6A: exported pure helpers (taxonomy, durations, story dedup, reminder de-stutter, phantom guard)', async () => {
  const appMod = await import('../../src/mindweave/webapp/scripts/app.mjs?v=26');

  // 1. Real audio duration & impossible 0:40 / 0:20 prevention (Part II #13 & #20)
  assert.equal(appMod.parseMmSsToSeconds('0:26'), 26);
  assert.equal(appMod.parseMmSsToSeconds('1:05'), 65);
  assert.equal(appMod.parseMmSsToSeconds(''), 0);

  const mapped = appMod.mapBootstrapPerson({
    id: '11111111-1111-4111-8111-111111111111',
    nameCn: '小鹿',
    tier: 'crystal',
    materials: [
      {
        id: '22222222-2222-4222-8222-222222222222',
        type: 'voice',
        title: '毕业旅行去大理',
        body: '今天跟小鹿在街角一家Bistro聊毕业旅行，她打算去大理待一周。；',
        mediaUrl: '/v1/materials/22222222-2222-4222-8222-222222222222/media',
        audioDurationMs: 41200,
        happenedOn: '2027-01-01',
        createdAt: '2027-01-01T04:19:55Z',
      },
      {
        id: '33333333-3333-4333-8333-333333333333',
        type: 'voice',
        title: '借胶片相机',
        body: '一段很长很长的语音正文，绝不能再用字数除以三伪造二十秒时长！'.repeat(4),
        dur: '0:09',
        happenedOn: '2027-01-01',
        createdAt: '2027-01-01T04:16:30Z',
      },
    ],
    facts: [
      { id: 'f1', type: 'event', polarity: 'negative', content: '前阵子赶论文很焦虑', status: 'confirmed' },
      { id: 'f2', type: 'wish', polarity: 'positive', content: '小鹿打算去大理待一周', triggerDate: '2027-01-09', status: 'confirmed' },
      { id: 'f3', type: 'taboo', polarity: 'negative', content: '一点香菜都不吃', status: 'confirmed' },
      { id: 'f4', type: 'date', polarity: 'neutral', content: '公历生日 1月15日', status: 'confirmed' },
      { id: 'f5', type: 'promise', polarity: 'positive', content: '下周把胶片相机还给阿哲', status: 'confirmed' },
    ],
  });

  // Newer createdAt on same happenedOn sorts first; real duration from audioDurationMs / dur
  assert.equal(mapped.records[0].id, '22222222-2222-4222-8222-222222222222');
  assert.equal(mapped.records[0].duration, 41);
  assert.equal(mapped.records[0].createdAt, '2027-01-01T04:19:55Z');
  assert.equal(mapped.records[0].tag, '语音随记');
  assert.equal(mapped.records[1].duration, 9);
  assert.match(mapped.role, /朋友$/);

  const clamped = appMod.clampVoicePlaybackClock({ recDuration: 20, savedDuration: 20, currentTime: 40, progress: 1 });
  assert.ok(clamped.curSec <= clamped.totalSec, `Numerator ${clamped.curSec} exceeded denominator ${clamped.totalSec}`);
  assert.notEqual(clamped.label, '0:40 / 0:20');

  // 2. Clean journal body punctuation & taxonomy (Part II #19 & #21)
  assert.equal(appMod.cleanJournalBodyText('已发正式邮件抄送项目组留痕。；明确按原定排期走。'), '已发正式邮件抄送项目组留痕。明确按原定排期走。');

  const [evFact, wishFact, tabooFact, dateFact, promiseFact] = mapped.facts;
  assert.equal(evFact.kind, '往事');
  assert.equal(wishFact.kind, '心愿');
  assert.equal(tabooFact.kind, '忌口');
  assert.equal(dateFact.kind, '重要日子');
  assert.equal(promiseFact.kind, '约定');

  // Only genuine preference/taboo count in 喜好忌口 (N); negative event is NEVER styled as red allergy taboo
  assert.equal(appMod.isGenuinePrefOrTabooFact(evFact), false);
  assert.equal(appMod.isGenuinePrefOrTabooFact(wishFact), false);
  assert.equal(appMod.isGenuinePrefOrTabooFact(dateFact), false);
  assert.equal(appMod.isGenuinePrefOrTabooFact(promiseFact), false);
  assert.equal(appMod.isGenuinePrefOrTabooFact(tabooFact), true);
  assert.equal(appMod.isGenuineTabooFact(evFact), false);
  assert.equal(appMod.isGenuineTabooFact(tabooFact), true);

  // Dossier fact edit preserves event / wish / date / promise category & type!
  assert.equal(appMod.factCategoryFromFact({ type: 'event', content: '毕业旅行' }), 'event');
  assert.equal(appMod.factCategoryFromFact({ type: 'wish', content: '去大理待一周' }), 'wish');
  assert.equal(appMod.factCategoryFromFact({ type: 'date', content: '1月15日生日' }), 'date');
  assert.equal(appMod.factCategoryFromFact({ type: 'promise', content: '还相机' }), 'promise');

  // Story-extracted fact deduplication on 纸页 (`all` filter): Dali wish attaches as chip on Dali voice card; standalone manual cilantro taboo stays standalone
  const dedup = appMod.matchStoryExtractedFacts(mapped.records, [wishFact, tabooFact], '小鹿');
  const storyChips = dedup.chipsByRecId.get('22222222-2222-4222-8222-222222222222') || [];
  assert.equal(storyChips.length, 1);
  assert.match(storyChips[0], /01-09/);
  assert.deepEqual(dedup.standaloneFacts.map((f) => f.id), ['f3']);

  // 3. De-stutter reminder copy & Inbox pending heading & Phantom descriptor guard (Part II #3, #23, #24)
  assert.equal(
    appMod.deStutterReminderTitle('阿哲的公历生日是1月15日', '阿哲', '1月15日'),
    '公历生日',
  );
  assert.equal(
    appMod.resolveInboxFactConfirmHeading({ kind: 'fact_confirm' }, [{ type: 'date', content: '1月15日生日' }], false),
    '待确认重要日子',
  );
  assert.equal(
    appMod.resolveInboxFactConfirmHeading({ kind: 'fact_confirm' }, [{ type: 'promise', content: '改天洗胶卷' }], false),
    '待确认约定',
  );
  assert.equal(appMod.isPhantomNonPersonDescriptor('复古胶片相机的主人'), true);
  assert.equal(appMod.isPhantomNonPersonDescriptor('小鹿'), false);
  assert.equal(appMod.isPhantomNonPersonDescriptor('周总监'), false);
});

test('52-Defect Remediation Track 6B: boot frame-0 Auth Gate, speech.ready handshake, iOS orb hold-release, Cupid transcribe, Silver PIN & consumer copy contracts', () => {
  const js = fs.readFileSync(path.join(WEBAPP_DIR, 'scripts/app.mjs'), 'utf-8');

  // 1. Part II #1 & #5/#7: Frame-0 unblocked Auth Gate + 60s OTP resend countdown
  assert.match(js, /startAuthOtpResendCooldown/);
  assert.match(js, /重新发送 \(\$\{/);

  // 2. Part II #2: liveSpeechRecognition: false across all 3 native speech call sites & "正在准备麦克风…" pre-ready state
  const liveSpeechFalseMatches = js.match(/liveSpeechRecognition:\s*false/g) || [];
  assert.ok(liveSpeechFalseMatches.length >= 3, `Expected >= 3 liveSpeechRecognition: false call sites, got ${liveSpeechFalseMatches.length}`);
  assert.match(js, /正在准备麦克风…/);

  // 3. Part II #8: #dockVoiceOrb touchstart/selectstart preventDefault, activeTouchId synthetic pointercancel shield, >= 1200ms auto-submit
  assert.match(js, /activeOrbTouchId/);
  assert.match(js, /1200/);
  assert.match(js, /selectstart/);

  // 4. Part II #9 & #29: Honest recording copy, stopped voice draft duration + ▶ 试听 + 重录, · 语音随记, post-submit "正在转写与整理手帐…"
  assert.equal(js.includes('开始说话后将实时转写'), false, 'False live-ASR promise must be removed');
  assert.equal(js.includes('可暂停续录或结束'), false, 'Non-existent pause copy must be removed');
  assert.match(js, /说完轻点结束，AI 自动转写分拣/);
  assert.match(js, /已录好语音/);
  assert.match(js, /▶ 试听/);
  assert.match(js, /重录/);
  assert.match(js, /正在转写与整理手帐…/);
  assert.equal(js.includes("hasRealVoice ? '语音声囊' : '文字速记'"), false);

  // 5. Part II #10 & #12: #btnCupidVoice live timer + POST /v1/captures/transcribe + scrollTop = scrollHeight + userEditedTranscript
  assert.match(js, /正在聆听你的提问，说完再点一下右侧红钮…/);
  assert.match(js, /正在转写语音…/);
  assert.match(js, /\/captures\/transcribe/);
  assert.match(js, /\.scrollTop\s*=\s*\w+\.scrollHeight/);
  assert.match(js, /captureTranscriptUserEdited/);
  assert.match(js, /userEditedTranscript/);

  // 6. Part II #3 & #4: Inbox inline 改名 & 归入已有好友 + default crystal tier (水晶箭 · 记友) in + 新添好友
  assert.match(js, /data-inbox-toggle-rename/);
  assert.match(js, /data-inbox-toggle-merge/);
  assert.match(js, /水晶箭 · 记友/);
  assert.match(js, /let chosenTier = 'crystal'/);

  // 7. Part II #20, #22 & #28: Zero rawBody.length / 3 duration fabrication, await refreshBootstrap before close/receipt, zero robotic micro-copy
  assert.equal(js.includes('rawBody.length / 3'), false, 'Fabricated rawBody.length / 3 duration must be removed');
  for (const robotic of ['语音声囊', '加密入账', '已入帐', '已入账', '手帐人物', '晨光通透（原图不虚化）', '晨光通透 (原图不虚化)']) {
    assert.equal(js.includes(robotic), false, `Robotic micro-copy must be removed from app.mjs: ${robotic}`);
  }

  // 8. Part II #30, #31, #32 & #37: Silver mandatory first-time PIN, 0 auto-unlock on creation, Global Cupid Silver exclusion & Global MatDrawer, Silver voice player, Silver locked capture & Directory cue
  assert.match(js, /silverPinConfigured/);
  assert.match(js, /设置银箭独立保护密码/);
  assert.match(js, /设密码/);
  assert.equal(/if\s*\(\s*chosenTier\s*===\s*'silver'\s*\)\s*markSilverVaultUnlocked\(\)/.test(js), false);
  assert.match(js, /全局友圈手帐素材 · \$\{/);
  assert.match(js, /银箭 · 边界档案夹/);
});

test('Organ-1 v2 WebApp zero-regex cold-start contract: zero regex person/tier fabrication, suggestedTier/suggestedRoleTag wire-through, saved_as_note safety, and Silver #mwPinModal gate', async () => {
  const js = fs.readFileSync(path.join(WEBAPP_DIR, 'scripts/app.mjs'), 'utf-8');
  const appMod = await import('../../src/mindweave/webapp/scripts/app.mjs?v=26');

  // 1. Static zero-regex guarantees: all client-side cold-start person/tier/fact guessing deleted
  assert.equal(js.includes('inferColdStartFriendNames'), false, 'inferColdStartFriendNames must be deleted');
  assert.equal(js.includes('inferFirstFriendNameFromColdStartText'), false, 'inferFirstFriendNameFromColdStartText must be deleted');
  assert.equal(js.includes('isExplicitSilverAdversary'), false, 'isExplicitSilverAdversary regex must be deleted');
  assert.equal(
    js.includes('/(女朋友|男朋友|老婆|老公|伴侣|对象|喜欢的人|纪念日)/'),
    false,
    'Romantic cold-start tier guessing regex must be deleted',
  );
  assert.equal(
    js.includes("const targetNames = friendNames.length ? friendNames.slice(0, 3) : ['新朋友']"),
    false,
    "'新朋友' cold-start fallback fabrication must be deleted",
  );
  assert.match(js, /it\.suggestedTier\s*\|\|\s*'crystal'/);
  assert.match(js, /it\.suggestedRoleTag/);

  // 2. Bystander / nameless capture with empty openItems & splits NEVER fabricates '新朋友' or POST /persons
  assert.equal(typeof appMod.autoPromoteColdStartFirstPerson, 'function');
  const bystanderCalls = [];
  const bystanderRes = await appMod.autoPromoteColdStartFirstPerson(
    '刚才在楼下烧烤摊让烧烤老板少放孜然和辣椒',
    { captureId: 'cap-bystander-1', status: 'completed', splits: [], inboxItemIds: [], pendingCount: 0 },
    {
      apiJson: async (url, opts = {}) => {
        bystanderCalls.push({ url, method: opts.method || 'GET', body: opts.body });
        if (url.startsWith('/inbox?status=open')) return { items: [] };
        throw new Error(`Unexpected API call on bystander capture: ${opts.method || 'GET'} ${url}`);
      },
      refreshBootstrap: async () => {},
      getPeople: () => [],
      isSilverPinConfigured: () => false,
      openSilverPinSetupModal: async () => false,
    },
  );
  assert.equal(bystanderRes.promoted, false);
  assert.deepEqual(bystanderRes.splits, []);
  assert.equal(
    bystanderCalls.some((c) => c.url === '/persons' && c.method === 'POST'),
    false,
    'Must NEVER call POST /persons on bystander/nameless capture',
  );

  // 3. Invariant I2 `saved_as_note` fallback refreshes bootstrap honestly without fabricating persons
  const fallbackCalls = [];
  let fallbackRefreshed = false;
  const savedNoteRes = await appMod.autoPromoteColdStartFirstPerson(
    '今天随手记一段心情，暂时没有具体好友名字',
    { captureId: 'cap-note-1', status: 'saved_as_note', splits: [], inboxItemIds: [], pendingCount: 0 },
    {
      apiJson: async (url, opts = {}) => {
        fallbackCalls.push({ url, method: opts.method || 'GET' });
        if (url.startsWith('/inbox?status=open')) return { items: [] };
        throw new Error(`Unexpected API call on saved_as_note: ${opts.method || 'GET'} ${url}`);
      },
      refreshBootstrap: async () => { fallbackRefreshed = true; },
      getPeople: () => [],
      isSilverPinConfigured: () => false,
      openSilverPinSetupModal: async () => false,
    },
  );
  assert.equal(savedNoteRes.promoted, false);
  assert.equal(fallbackRefreshed, true, 'saved_as_note must refresh bootstrap honestly');
  assert.equal(fallbackCalls.some((c) => c.url === '/persons'), false);

  // 4. Cold-start Silver (`银箭`) candidate passes suggestedTier + suggestedRoleTag and triggers #mwPinModal setup without auto-unlocking
  const silverCalls = [];
  let pinModalOptions = null;
  const silverPeopleAfterRefresh = [
    {
      id: 'p-zhou-silver',
      name: '周总监',
      tier: 'silver',
      records: [{ id: 'rec-zhou-1', summary: '周五临近下班口头推翻排期，已发邮件留痕。' }],
    },
  ];
  let inboxFetchCount = 0;
  const silverRes = await appMod.autoPromoteColdStartFirstPerson(
    '周五临近下班周总监口头要求推翻既定排期，我已发正式邮件留痕。',
    { captureId: 'cap-silver-1', status: 'needs_review', splits: [], inboxItemIds: ['inb-zhou-1'], pendingCount: 1 },
    {
      apiJson: async (url, opts = {}) => {
        silverCalls.push({ url, method: opts.method || 'GET', body: opts.body });
        if (url.startsWith('/inbox?status=open')) {
          inboxFetchCount += 1;
          if (inboxFetchCount === 1) {
            return {
              items: [
                {
                  id: 'inb-zhou-1',
                  kind: 'new_person_confirm',
                  mention: '周总监',
                  suggestedTier: 'silver',
                  suggestedRoleTag: '部门总监',
                  summary: '周五临近下班口头推翻排期，已发邮件留痕。',
                },
              ],
            };
          }
          return {
            items: [
              { id: 'inb-unassigned-fact', kind: 'fact_confirm', personId: null, summary: '未指定归属的随记' },
              { id: 'inb-assigned-fact', kind: 'fact_confirm', personId: 'p-zhou-silver', summary: '周总监排期变更记录' },
            ],
          };
        }
        if (url === '/inbox/inb-zhou-1:resolve') {
          return { targetPersonId: 'p-zhou-silver' };
        }
        if (url === '/inbox/inb-assigned-fact:resolve') {
          return { targetPersonId: 'p-zhou-silver' };
        }
        throw new Error(`Unexpected API call: ${opts.method || 'GET'} ${url}`);
      },
      refreshBootstrap: async () => {},
      getPeople: () => silverPeopleAfterRefresh,
      isSilverPinConfigured: () => false,
      openSilverPinSetupModal: (opts) => {
        pinModalOptions = opts;
        return Promise.resolve(true);
      },
    },
  );
  assert.equal(silverRes.promoted, true);
  const resolveCall = silverCalls.find((c) => c.url === '/inbox/inb-zhou-1:resolve');
  assert.ok(resolveCall, 'Expected POST /inbox/inb-zhou-1:resolve');
  assert.deepEqual(resolveCall.body, {
    action: 'create_person',
    displayName: '周总监',
    tier: 'silver',
    roleTag: '部门总监',
  });
  assert.equal(
    silverCalls.some((c) => c.url === '/inbox/inb-unassigned-fact:resolve'),
    false,
    'Unassigned fact_confirm (personId: null) must NOT be auto-confirmed without a personId',
  );
  assert.equal(
    silverCalls.some((c) => c.url === '/inbox/inb-assigned-fact:resolve'),
    true,
    'Assigned fact_confirm (Boolean(it.personId)) must be auto-confirmed',
  );
  assert.deepEqual(
    pinModalOptions,
    { unlockAfterSetup: false },
    'Cold-start Silver creation must trigger #mwPinModal setup with unlockAfterSetup: false',
  );
});



