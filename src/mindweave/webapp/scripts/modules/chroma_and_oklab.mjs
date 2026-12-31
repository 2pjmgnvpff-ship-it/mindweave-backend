/**
 * MindWeave (心络) OKLab Ticket-Stub Sampler, WCAG Contrast Guard & Apple Music Artwork Engine (Zero-Build ESM)
 */
import { escapeHtml, sanitizeCssColor, sanitizeImageUrl } from '../dom_safe.mjs?v=26';
import { isSilverPerson, logDebugError, normalizeDedupText } from './pinyin_and_text.mjs?v=26';
import { parseRecordIsoDate } from './dates_and_lunar.mjs?v=26';

/* ============================================================================
   3. TRUE APPLE MUSIC MULTI-COPY RADIAL-TWIST ARTWORK ENGINE
   ============================================================================ */
const amTextureCache = new Map();

function rgbToHsl(r, g, b) {
  r /= 255; g /= 255; b /= 255;
  const max = Math.max(r, g, b), min = Math.min(r, g, b);
  let h = 0, s = 0;
  const l = (max + min) / 2;
  if (max !== min) {
    const d = max - min;
    s = l > 0.5 ? d / (2 - max - min) : d / (max + min);
    if (max === r) h = ((g - b) / d + (g < b ? 6 : 0)) / 6;
    else if (max === g) h = ((b - r) / d + 2) / 6;
    else h = ((r - g) / d + 4) / 6;
  }
  return [h * 360, s * 100, l * 100];
}

function hslToHex(h, s, l) {
  h = ((h % 360) + 360) % 360; s /= 100; l /= 100;
  const c = (1 - Math.abs(2 * l - 1)) * s;
  const x = c * (1 - Math.abs(((h / 60) % 2) - 1));
  const m = l - c / 2;
  let r = 0, g = 0, b = 0;
  if (h < 60) [r, g, b] = [c, x, 0];
  else if (h < 120) [r, g, b] = [x, c, 0];
  else if (h < 180) [r, g, b] = [0, c, x];
  else if (h < 240) [r, g, b] = [0, x, c];
  else if (h < 300) [r, g, b] = [x, 0, c];
  else [r, g, b] = [c, 0, x];
  return '#' + [r, g, b].map((v) => Math.round((v + m) * 255).toString(16).padStart(2, '0')).join('');
}

function analyzeRealPhotoZones(img) {
  const S = 48;
  const cv = document.createElement('canvas');
  cv.width = S; cv.height = S;
  const ctx = cv.getContext('2d', { willReadFrequently: true });
  ctx.drawImage(img, 0, 0, S, S);
  const data = ctx.getImageData(0, 0, S, S).data;
  const tiles = [];
  const G = 4, step = S / G;
  let totalLuma = 0;
  let lumaCount = 0;
  for (let gy = 0; gy < G; gy++) {
    for (let gx = 0; gx < G; gx++) {
      let rSum = 0, gSum = 0, bSum = 0, cnt = 0;
      for (let y = Math.floor(gy * step); y < Math.floor((gy + 1) * step); y++) {
        for (let x = Math.floor(gx * step); x < Math.floor((gx + 1) * step); x++) {
          const idx = (y * S + x) * 4;
          rSum += data[idx]; gSum += data[idx + 1]; bSum += data[idx + 2]; cnt++;
        }
      }
      const r = Math.round(rSum / cnt), g = Math.round(gSum / cnt), b = Math.round(bSum / cnt);
      const [h, s, l] = rgbToHsl(r, g, b);
      const warmth = (r - b) / 255 + (g - b) * 0.25 / 255;
      const vividness = s * (1 - Math.abs(l - 50) / 56);
      const luma = (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255;
      totalLuma += luma;
      lumaCount++;
      tiles.push({ cx: (gx + 0.5) / G, cy: (gy + 0.5) / G, r, g, b, h, s, l, warmth, vividness, luma });
    }
  }
  const avgLuma = lumaCount ? totalLuma / lumaCount : 0.35;
  const byWarm = [...tiles].sort((a, b) => (b.warmth * 0.7 + b.vividness / 140) - (a.warmth * 0.7 + a.vividness / 140));
  const byDeep = [...tiles].sort((a, b) => (a.warmth * 0.6 + a.l / 120) - (b.warmth * 0.6 + b.l / 120));
  const byAiry = [...tiles].sort((a, b) => (b.l - b.s * 0.15) - (a.l - a.s * 0.15));
  const byVivid = [...tiles].sort((a, b) => b.vividness - a.vividness);

  const warmTile = byWarm[0];
  const deepTile = byDeep.find((t) => Math.hypot(t.cx - warmTile.cx, t.cy - warmTile.cy) > 0.28) || byDeep[0];
  const airyTile = byAiry[0];
  const vividTile = byVivid[0];
  const liftRealHex = (tile, targetL, minS = 14) => hslToHex(tile.h, Math.min(72, Math.max(minS, tile.s * 1.05)), targetL);

  return {
    warmTile, deepTile, airyTile, vividTile,
    avgLuma,
    isBright: avgLuma > 0.54,
    realWarm: liftRealHex(warmTile, 72, 22),
    realCool: liftRealHex(deepTile, 70, 14),
    realLight: liftRealHex(airyTile, 84, 12),
    realVivid: liftRealHex(vividTile, 68, 24),
    deepHex: hslToHex(deepTile.h, Math.min(36, deepTile.s * 0.75), 11),
  };
}

/* ============================================================================
   3B. 「在目 / Frame」 LIVE OKLAB TICKET-STUB COLOR SAMPLER & WCAG >= 5.5:1 GUARD
   ============================================================================ */
const ticketOklabCache = new Map();
const TICKET_INK_HEX = '#F9F4EB';
const TICKET_INK_RGB = [249, 244, 235];
const TICKET_INK_MUTED = 'rgba(249, 244, 235, 0.72)';

function srgbChannelToLinear(c255) {
  const c = Math.max(0, Math.min(1, Number(c255 || 0) / 255));
  return c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
}

function linearChannelToSrgb(lin) {
  const c = Math.max(0, Math.min(1, lin));
  const s = c <= 0.0031308 ? 12.92 * c : 1.055 * Math.pow(c, 1 / 2.4) - 0.055;
  return Math.max(0, Math.min(255, Math.round(s * 255)));
}

function rgbToOklab(r, g, b) {
  const lr = srgbChannelToLinear(r);
  const lg = srgbChannelToLinear(g);
  const lb = srgbChannelToLinear(b);
  const l = 0.4122214708 * lr + 0.5363325363 * lg + 0.0514459929 * lb;
  const m = 0.2119034982 * lr + 0.6806995451 * lg + 0.1073969566 * lb;
  const s = 0.0883024619 * lr + 0.2817188376 * lg + 0.6299787005 * lb;
  const l_ = Math.cbrt(Math.max(0, l));
  const m_ = Math.cbrt(Math.max(0, m));
  const s_ = Math.cbrt(Math.max(0, s));
  return [
    0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_,
    1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_,
    0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_,
  ];
}

function oklabToLinearRgbRaw(L, a, b) {
  const l_ = L + 0.3963377774 * a + 0.2158037573 * b;
  const m_ = L - 0.1055613458 * a - 0.0638541728 * b;
  const s_ = L - 0.0894841775 * a - 1.2914855480 * b;
  const l = l_ * l_ * l_;
  const m = m_ * m_ * m_;
  const s = s_ * s_ * s_;
  return [
    4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s,
    -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s,
    -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s,
  ];
}

function oklabToRgb(L, a, b) {
  let lin = oklabToLinearRgbRaw(L, a, b);
  const inGamut = (v) => v[0] >= 0 && v[0] <= 1 && v[1] >= 0 && v[1] <= 1 && v[2] >= 0 && v[2] <= 1;
  if (!inGamut(lin)) {
    let lo = 0;
    let hi = 1;
    for (let i = 0; i < 12; i += 1) {
      const mid = (lo + hi) * 0.5;
      const cand = oklabToLinearRgbRaw(L, a * mid, b * mid);
      if (inGamut(cand)) lo = mid;
      else hi = mid;
    }
    lin = oklabToLinearRgbRaw(L, a * lo, b * lo);
  }
  return [
    linearChannelToSrgb(lin[0]),
    linearChannelToSrgb(lin[1]),
    linearChannelToSrgb(lin[2]),
  ];
}

function rgbToHex(r, g, b) {
  return `#${[r, g, b].map((v) => Math.max(0, Math.min(255, Math.round(v))).toString(16).padStart(2, '0')).join('')}`;
}

function hexToRgb(hex) {
  const s = String(hex || '').trim().replace(/^#/, '');
  if (s.length === 3) {
    return [
      parseInt(s[0] + s[0], 16),
      parseInt(s[1] + s[1], 16),
      parseInt(s[2] + s[2], 16),
    ];
  }
  if (s.length >= 6) {
    const r = parseInt(s.slice(0, 2), 16);
    const g = parseInt(s.slice(2, 4), 16);
    const b = parseInt(s.slice(4, 6), 16);
    if (Number.isFinite(r) && Number.isFinite(g) && Number.isFinite(b)) return [r, g, b];
  }
  return [143, 100, 72];
}

function wcagRelativeLuminance(r, g, b) {
  return (
    0.2126 * srgbChannelToLinear(r)
    + 0.7152 * srgbChannelToLinear(g)
    + 0.0722 * srgbChannelToLinear(b)
  );
}

function wcagContrastRatio(rgbA, rgbB) {
  const l1 = wcagRelativeLuminance(rgbA[0], rgbA[1], rgbA[2]);
  const l2 = wcagRelativeLuminance(rgbB[0], rgbB[1], rgbB[2]);
  const hi = Math.max(l1, l2);
  const lo = Math.min(l1, l2);
  return (hi + 0.05) / (lo + 0.05);
}

function shapeTicketOklabTheme(meanL, meanA, meanB) {
  const hue = Math.atan2(meanB, meanA);
  const rawC = Math.hypot(meanA, meanB);
  let curC = Math.min(0.108, Math.max(rawC * 0.88, rawC > 0.008 ? 0.022 : 0.012));
  let curL = Math.max(0.27, Math.min(0.52, meanL * 0.76 + 0.08));
  let rgb = oklabToRgb(curL, curC * Math.cos(hue), curC * Math.sin(hue));
  let cr = wcagContrastRatio(rgb, TICKET_INK_RGB);

  // Strictly enforce WCAG >= 5.5:1 against warm cream #F9F4EB (targeting >= 5.7 for crisp legibility)
  let guard = 0;
  while (cr < 5.7 && curL > 0.14 && guard < 48) {
    curL = Math.max(0.14, curL - 0.012);
    curC = Math.min(curC, curL * 0.28);
    rgb = oklabToRgb(curL, curC * Math.cos(hue), curC * Math.sin(hue));
    cr = wcagContrastRatio(rgb, TICKET_INK_RGB);
    guard += 1;
  }

  const solidHex = rgbToHex(rgb[0], rgb[1], rgb[2]);
  return {
    washMid: `rgba(${rgb[0]}, ${rgb[1]}, ${rgb[2]}, 0.78)`,
    washSolid: solidHex,
    backBg: solidHex,
    ink: TICKET_INK_HEX,
    inkMuted: TICKET_INK_MUTED,
    contrastRatio: Number(cr.toFixed(2)),
  };
}

function ticketThemeFromPalette(palette) {
  const firstHex = Array.isArray(palette) && palette.length
    ? sanitizeCssColor(palette[0], '#8f6448')
    : '#8f6448';
  const [r, g, b] = hexToRgb(firstHex);
  const [L, a, bCh] = rgbToOklab(r, g, b);
  return shapeTicketOklabTheme(L, a, bCh);
}

function sampleImageOklabTheme(imgEl, cacheKey) {
  if (cacheKey && ticketOklabCache.has(cacheKey)) {
    return ticketOklabCache.get(cacheKey);
  }
  if (!imgEl || !imgEl.naturalWidth || !imgEl.naturalHeight) return null;
  try {
    const S = 48;
    const cv = document.createElement('canvas');
    cv.width = S;
    cv.height = S;
    const ctx = cv.getContext('2d', { willReadFrequently: true });
    ctx.drawImage(imgEl, 0, 0, S, S);
    const data = ctx.getImageData(0, 0, S, S).data;

    let wSum = 0;
    let lSum = 0;
    let aSum = 0;
    let bSum = 0;
    let fallbackW = 0;
    let fallbackL = 0;
    let fallbackA = 0;
    let fallbackB = 0;

    for (let y = 0; y < S; y += 1) {
      // Weight lower half heavier so progressive blur melts seamlessly into ticket stub wash
      const spatialW = y >= Math.floor(S * 0.52) ? 1.65 : 0.55;
      for (let x = 0; x < S; x += 1) {
        const idx = (y * S + x) * 4;
        if (data[idx + 3] < 128) continue;
        const [L, a, b] = rgbToOklab(data[idx], data[idx + 1], data[idx + 2]);
        const chroma = Math.hypot(a, b);
        fallbackW += spatialW;
        fallbackL += L * spatialW;
        fallbackA += a * spatialW;
        fallbackB += b * spatialW;
        if (L > 0.95 || L < 0.07) continue;
        const midToneW = 0.5 + 0.5 * (1 - Math.abs(L - 0.52));
        const w = spatialW * (0.45 + 3.2 * chroma) * midToneW;
        wSum += w;
        lSum += L * w;
        aSum += a * w;
        bSum += b * w;
      }
    }

    const useMain = wSum > 0.01;
    const denom = useMain ? wSum : Math.max(1, fallbackW);
    const meanL = (useMain ? lSum : fallbackL) / denom;
    const meanA = (useMain ? aSum : fallbackA) / denom;
    const meanB = (useMain ? bSum : fallbackB) / denom;
    const theme = shapeTicketOklabTheme(meanL, meanA, meanB);
    if (cacheKey) ticketOklabCache.set(cacheKey, theme);
    return theme;
  } catch (err) {
    logDebugError('sampleImageOklabTheme', err);
    return null;
  }
}

function applyTicketThemeVars(el, theme) {
  if (!el || !theme) return;
  el.style.setProperty('--ticket-wash-mid', theme.washMid);
  el.style.setProperty('--ticket-wash-solid', theme.washSolid);
  el.style.setProperty('--ticket-back-bg', theme.backBg);
  el.style.setProperty('--ticket-ink', theme.ink);
  el.style.setProperty('--ticket-ink-muted', theme.inkMuted);
  if (el.dataset) el.dataset.ticketContrast = String(theme.contrastRatio);
}

function ticketThemeInlineStyle(theme) {
  if (!theme) return '';
  return `--ticket-wash-mid:${theme.washMid};--ticket-wash-solid:${theme.washSolid};--ticket-back-bg:${theme.backBg};--ticket-ink:${theme.ink};--ticket-ink-muted:${theme.inkMuted};`;
}

function normalizeTicketCacheKey(url) {
  return String(url || '').split('?')[0];
}

function hydrateTicketElementOklab(targetEls, imgEl, fallbackPalette) {
  const targets = Array.isArray(targetEls) ? targetEls.filter(Boolean) : [targetEls].filter(Boolean);
  if (!targets.length) return;
  const cacheKey = normalizeTicketCacheKey(imgEl?.getAttribute('src') || imgEl?.src || '');
  const initialTheme = (cacheKey && ticketOklabCache.get(cacheKey)) || ticketThemeFromPalette(fallbackPalette);
  targets.forEach((el) => applyTicketThemeVars(el, initialTheme));
  if (!imgEl || !cacheKey) return;
  if (ticketOklabCache.has(cacheKey)) return;

  const runSample = () => {
    const liveTheme = sampleImageOklabTheme(imgEl, cacheKey);
    if (liveTheme) targets.forEach((el) => applyTicketThemeVars(el, liveTheme));
  };
  if (imgEl.complete && imgEl.naturalWidth > 0) {
    runSample();
  } else {
    imgEl.addEventListener('load', runSample, { once: true });
  }
}

function formatVideoClipDuration(raw) {
  if (!raw) return '00:08';
  const s = String(raw).trim();
  if (/^\d{1,2}:\d{2}$/.test(s)) return s.length === 4 ? `0${s}` : s;
  const num = Number(s);
  if (Number.isFinite(num) && num > 0) {
    const mm = String(Math.floor(num / 60)).padStart(2, '0');
    const ss = String(Math.round(num % 60)).padStart(2, '0');
    return `${mm}:${ss}`;
  }
  return '00:08';
}

function getPhotoTicketData(rec) {
  const meta = rec?.cardMeta || {};
  const tm = rec?.ticketMeta || meta.ticketMeta || meta.ticket_meta || {};
  const iso = parseRecordIsoDate(rec);
  const now = new Date();
  const year = String(tm.year || (iso ? iso.slice(0, 4) : now.getFullYear())).padStart(4, '20');
  const month = String(tm.month || (iso ? iso.slice(5, 7) : now.getMonth() + 1)).padStart(2, '0');
  const day = String(tm.day || (iso ? iso.slice(8, 10) : now.getDate())).padStart(2, '0');
  const dotDate = `${year}.${month}.${day}`;

  const rawTitle = String(rec?.card_title || meta.title || rec?.tag || rec?.scene_label || '生活留影').trim();
  const title = rawTitle || '生活留影';

  let location = String(tm.location || meta.location || '').trim();
  if (!location && rec?.date && String(rec.date).includes('·')) {
    const parts = String(rec.date).split('·').map((s) => s.trim()).filter(Boolean);
    if (parts.length >= 3) {
      const tail = parts.slice(2).join(' · ');
      if (!/^\d{1,2}:\d{2}$/.test(tail)) location = tail;
    }
  }
  if (!location && rec?.scene_label) {
    const sl = String(rec.scene_label).trim();
    if (normalizeDedupText(sl) !== normalizeDedupText(title) && !sl.includes('留影相纸')) {
      location = sl;
    }
  }

  const mediaType = (rec?.mediaType || tm.media_type || tm.mediaType || meta.mediaType || meta.media_type) === 'video_clip'
    ? 'video_clip'
    : 'photo';
  const duration = mediaType === 'video_clip'
    ? formatVideoClipDuration(rec?.mediaDuration || tm.duration || meta.mediaDuration || meta.duration || '00:08')
    : '';
  const backText = String(rec?.backText || '').trim();
  const hasBack = backText.length > 0;
  const backSource = String(
    rec?.backSource || meta.backSource || meta.back_source || (mediaType === 'video_clip' ? '短视频配文' : '随手拍配文'),
  ).trim();

  return {
    title,
    year,
    month,
    day,
    dotDate,
    location,
    mediaType,
    duration,
    backText,
    hasBack,
    backSource,
  };
}

function buildPhotoTicketInnerHtml(rec, { compact = false } = {}) {
  const td = getPhotoTicketData(rec);
  const safeImg = sanitizeImageUrl(rec.img);
  const cacheKey = normalizeTicketCacheKey(safeImg);
  const initTheme = (cacheKey && ticketOklabCache.get(cacheKey)) || ticketThemeFromPalette(rec.palette);
  const ariaLbl = `${td.dotDate} ${td.title}${td.hasBack ? '（背面有字，轻触查看并翻转）' : '（轻触查看相片票根）'}`;

  return `
    <div class="mw-photo-ticket ${compact ? 'is-compact' : ''}" data-open-ticket="${escapeHtml(rec.id)}" data-open-lb="${escapeHtml(rec.id)}" data-has-back="${td.hasBack ? 'true' : 'false'}" data-media-type="${escapeHtml(td.mediaType)}" data-ticket-contrast="${escapeHtml(String(initTheme.contrastRatio))}" style="${ticketThemeInlineStyle(initTheme)}" tabindex="0" role="button" aria-label="${escapeHtml(ariaLbl)}">
      <img class="mw-photo-ticket-img" src="${escapeHtml(safeImg)}" alt="${escapeHtml(td.title)}" crossorigin="anonymous" />
      <img class="mw-photo-ticket-blur" src="${escapeHtml(safeImg)}" alt="" aria-hidden="true" crossorigin="anonymous" />
      <div class="mw-photo-ticket-wash" aria-hidden="true"></div>
      <div class="mw-ticket-top-row">
        ${td.mediaType === 'video_clip' ? `<span class="mw-ticket-video-pill">▶ ${escapeHtml(td.duration)}</span>` : ''}
        ${td.hasBack ? '<span class="mw-ticket-back-pill">背面有字 ↻</span>' : ''}
      </div>
      <div class="mw-ticket-front-head">
        <div class="mw-ticket-front-title">${escapeHtml(td.title)}</div>
      </div>
      <div class="mw-ticket-perf" aria-hidden="true"></div>
      <div class="mw-ticket-stub">
        <div class="mw-ticket-stub-col">
          <span class="mw-ticket-stub-label">YEAR</span>
          <span class="mw-ticket-stub-val">${escapeHtml(td.year)}</span>
        </div>
        <div class="mw-ticket-stub-col">
          <span class="mw-ticket-stub-label">MONTH</span>
          <span class="mw-ticket-stub-val">${escapeHtml(td.month)}</span>
        </div>
        <div class="mw-ticket-stub-col">
          <span class="mw-ticket-stub-label">DAY</span>
          <span class="mw-ticket-stub-val">${escapeHtml(td.day)}</span>
        </div>
      </div>
    </div>
  `;
}

function hydrateTicketCardsInContainer(container, p) {
  if (!container || !p || isSilverPerson(p)) return;
  const recById = new Map((p.records || []).map((r) => [r.id, r]));
  container.querySelectorAll('.mw-photo-ticket[data-open-ticket]').forEach((cardEl) => {
    const rec = recById.get(cardEl.dataset.openTicket);
    const imgEl = cardEl.querySelector('.mw-photo-ticket-img');
    hydrateTicketElementOklab(cardEl, imgEl, rec?.palette);
  });
}

/**
 * Engine-independent pure-JS separable 2-pass box blur + saturation/brightness/contrast pass.
 * Guarantees 100% silky Apple Music liquid glass on Apple WebKit & iOS WKWebView where
 * CanvasRenderingContext2D.filter is unsupported or silently ignored.
 */
function blurAndGradeCanvas(canvas, radius, satVal, brightVal, contrastVal = 1.05) {
  const S = canvas.width;
  const ctx = canvas.getContext('2d', { willReadFrequently: true });
  const img = ctx.getImageData(0, 0, S, S);
  const src = img.data;
  const tmp = new Uint8ClampedArray(src.length);
  const dst = new Uint8ClampedArray(src.length);
  const r = Math.max(2, Math.min(22, Math.round(radius)));
  const span = r * 2 + 1;

  const boxPass = (inArr, outArr) => {
    // Horizontal pass (clamp-to-edge)
    for (let y = 0; y < S; y++) {
      let rAcc = 0, gAcc = 0, bAcc = 0;
      const rowOff = y * S;
      for (let dx = -r; dx <= r; dx++) {
        const ix = Math.max(0, Math.min(S - 1, dx));
        const p = (rowOff + ix) * 4;
        rAcc += inArr[p]; gAcc += inArr[p + 1]; bAcc += inArr[p + 2];
      }
      for (let x = 0; x < S; x++) {
        const op = (rowOff + x) * 4;
        tmp[op] = rAcc / span;
        tmp[op + 1] = gAcc / span;
        tmp[op + 2] = bAcc / span;
        tmp[op + 3] = 255;
        const xRem = Math.max(0, x - r);
        const xAdd = Math.min(S - 1, x + r + 1);
        const pRem = (rowOff + xRem) * 4;
        const pAdd = (rowOff + xAdd) * 4;
        rAcc += inArr[pAdd] - inArr[pRem];
        gAcc += inArr[pAdd + 1] - inArr[pRem + 1];
        bAcc += inArr[pAdd + 2] - inArr[pRem + 2];
      }
    }
    // Vertical pass (clamp-to-edge)
    for (let x = 0; x < S; x++) {
      let rAcc = 0, gAcc = 0, bAcc = 0;
      for (let dy = -r; dy <= r; dy++) {
        const iy = Math.max(0, Math.min(S - 1, dy));
        const p = (iy * S + x) * 4;
        rAcc += tmp[p]; gAcc += tmp[p + 1]; bAcc += tmp[p + 2];
      }
      for (let y = 0; y < S; y++) {
        const op = (y * S + x) * 4;
        outArr[op] = rAcc / span;
        outArr[op + 1] = gAcc / span;
        outArr[op + 2] = bAcc / span;
        outArr[op + 3] = 255;
        const yRem = Math.max(0, y - r);
        const yAdd = Math.min(S - 1, y + r + 1);
        const pRem = (yRem * S + x) * 4;
        const pAdd = (yAdd * S + x) * 4;
        rAcc += tmp[pAdd] - tmp[pRem];
        gAcc += tmp[pAdd + 1] - tmp[pRem + 1];
        bAcc += tmp[pAdd + 2] - tmp[pRem + 2];
      }
    }
  };

  // Two cascaded box passes approximate a smooth Gaussian blur cleanly in ~1.5ms on 128x128!
  boxPass(src, dst);
  boxPass(dst, src);

  // Saturation + brightness + gentle contrast grade
  for (let i = 0; i < src.length; i += 4) {
    let rr = src[i], gg = src[i + 1], bb = src[i + 2];
    const lum = 0.2126 * rr + 0.7152 * gg + 0.0722 * bb;
    rr = lum + (rr - lum) * satVal;
    gg = lum + (gg - lum) * satVal;
    bb = lum + (bb - lum) * satVal;
    rr = ((rr * brightVal - 128) * contrastVal) + 128;
    gg = ((gg * brightVal - 128) * contrastVal) + 128;
    bb = ((bb * brightVal - 128) * contrastVal) + 128;
    src[i] = Math.max(0, Math.min(255, rr));
    src[i + 1] = Math.max(0, Math.min(255, gg));
    src[i + 2] = Math.max(0, Math.min(255, bb));
    src[i + 3] = 255;
  }
  ctx.putImageData(img, 0, 0);
}

function renderTwistedArtworkLayer(srcCanvas, S, focusX, focusY, zoom, twistA, twistB, satVal, brightVal, blurPx) {
  const cropCv = document.createElement('canvas');
  cropCv.width = S; cropCv.height = S;
  const cctx = cropCv.getContext('2d', { willReadFrequently: true });
  const srcW = srcCanvas.width, srcH = srcCanvas.height;
  const cropW = srcW / zoom, cropH = srcH / zoom;
  const sx = Math.max(0, Math.min(srcW - cropW, focusX * srcW - cropW * 0.5));
  const sy = Math.max(0, Math.min(srcH - cropH, focusY * srcH - cropH * 0.5));
  cctx.drawImage(srcCanvas, sx, sy, cropW, cropH, 0, 0, S, S);

  const srcImg = cctx.getImageData(0, 0, S, S);
  const dstImg = cctx.createImageData(S, S);
  const sd = srcImg.data, dd = dstImg.data;
  const cx1 = S * 0.36, cy1 = S * 0.38, r1 = S * 0.72;
  const cx2 = S * 0.68, cy2 = S * 0.66, r2 = S * 0.68;

  for (let y = 0; y < S; y++) {
    for (let x = 0; x < S; x++) {
      let u = x, v = y;
      let dx = u - cx1, dy = v - cy1, dist = Math.hypot(dx, dy);
      if (dist < r1) {
        const rat = (r1 - dist) / r1, th = rat * rat * twistA;
        const co = Math.cos(th), si = Math.sin(th);
        u = cx1 + dx * co - dy * si; v = cy1 + dx * si + dy * co;
      }
      dx = u - cx2; dy = v - cy2; dist = Math.hypot(dx, dy);
      if (dist < r2) {
        const rat = (r2 - dist) / r2, th = rat * rat * twistB;
        const co = Math.cos(th), si = Math.sin(th);
        u = cx2 + dx * co - dy * si; v = cy2 + dx * si + dy * co;
      }
      const ix = Math.max(0, Math.min(S - 1, Math.round(u)));
      const iy = Math.max(0, Math.min(S - 1, Math.round(v)));
      const si4 = (iy * S + ix) * 4, di4 = (y * S + x) * 4;
      dd[di4] = sd[si4]; dd[di4 + 1] = sd[si4 + 1]; dd[di4 + 2] = sd[si4 + 2]; dd[di4 + 3] = 255;
    }
  }
  cctx.putImageData(dstImg, 0, 0);

  const out = document.createElement('canvas');
  out.width = S; out.height = S;
  const octx = out.getContext('2d', { willReadFrequently: true });
  octx.drawImage(cropCv, -S * 0.22, -S * 0.22, S * 1.44, S * 1.44);
  octx.save(); octx.globalAlpha = 0.50; octx.translate(S * 0.52, S * 0.48); octx.rotate(1.95);
  octx.drawImage(cropCv, -S * 0.78, -S * 0.78, S * 1.56, S * 1.56); octx.restore();
  octx.save(); octx.globalAlpha = 0.34; octx.translate(S * 0.46, S * 0.54); octx.rotate(-1.18);
  octx.drawImage(cropCv, -S * 0.76, -S * 0.76, S * 1.52, S * 1.52); octx.restore();

  // Engine-independent Gaussian-like blur + liquid color grading (100% WebKit/iOS native safe!)
  blurAndGradeCanvas(out, blurPx + 3, satVal, brightVal, 1.06);
  return out.toDataURL('image/jpeg', 0.84);
}

const photoCacheGen = Object.create(null);

function bumpPhotoCacheGen(personId) {
  if (!personId) return;
  photoCacheGen[personId] = (photoCacheGen[personId] || 0) + 1;
}

function stablePhotoCacheKey(personId, photoUrl) {
  const base = String(photoUrl || '').split('?')[0];
  return `${base}#g${photoCacheGen[personId] || 0}`;
}

function bakeAppleMusicTextures(img, zones) {
  const S = 96;
  const srcCv = document.createElement('canvas');
  srcCv.width = S; srcCv.height = S;
  const sctx = srcCv.getContext('2d');
  const minDim = Math.min(img.naturalWidth || img.width, img.naturalHeight || img.height);
  const ox = ((img.naturalWidth || img.width) - minDim) * 0.5;
  const oy = ((img.naturalHeight || img.height) - minDim) * 0.5;
  sctx.drawImage(img, ox, oy, minDim, minDim, 0, 0, S, S);
  const adaptiveSat = (tile, targetBoost) => +(targetBoost - Math.min(1, Math.max(0, (tile.s || 30) / 85)) * (targetBoost - 1.12)).toFixed(2);
  const safeZoom = (tile, z) => (tile.s > 55 ? Math.min(z, 1.12) : z);
  return {
    full:  renderTwistedArtworkLayer(srcCv, S, 0.50, 0.50, 1.06,  2.2, -1.9, adaptiveSat(zones.vividTile, 1.50), 0.96, 11),
    warm:  renderTwistedArtworkLayer(srcCv, S, zones.warmTile.cx,  zones.warmTile.cy,  safeZoom(zones.warmTile, 1.24),  2.5, -1.7, adaptiveSat(zones.warmTile, 1.54), 0.99, 10),
    deep:  renderTwistedArtworkLayer(srcCv, S, zones.deepTile.cx,  zones.deepTile.cy,  safeZoom(zones.deepTile, 1.28), -2.3,  2.0, adaptiveSat(zones.deepTile, 1.38), 0.88, 10),
    airy:  renderTwistedArtworkLayer(srcCv, S, zones.airyTile.cx,  zones.airyTile.cy,  safeZoom(zones.airyTile, 1.24),  1.9, -2.2, adaptiveSat(zones.airyTile, 1.36), 1.04, 11),
    vivid: renderTwistedArtworkLayer(srcCv, S, zones.vividTile.cx, zones.vividTile.cy, safeZoom(zones.vividTile, 1.26), -2.6,  1.8, adaptiveSat(zones.vividTile, 1.56), 0.96, 10),
  };
}

export {
  TICKET_INK_HEX,
  TICKET_INK_MUTED,
  TICKET_INK_RGB,
  amTextureCache,
  analyzeRealPhotoZones,
  applyTicketThemeVars,
  bakeAppleMusicTextures,
  blurAndGradeCanvas,
  buildPhotoTicketInnerHtml,
  bumpPhotoCacheGen,
  formatVideoClipDuration,
  getPhotoTicketData,
  hexToRgb,
  hslToHex,
  hydrateTicketCardsInContainer,
  hydrateTicketElementOklab,
  linearChannelToSrgb,
  normalizeTicketCacheKey,
  oklabToLinearRgbRaw,
  oklabToRgb,
  photoCacheGen,
  renderTwistedArtworkLayer,
  rgbToHex,
  rgbToHsl,
  rgbToOklab,
  sampleImageOklabTheme,
  shapeTicketOklabTheme,
  srgbChannelToLinear,
  stablePhotoCacheKey,
  ticketOklabCache,
  ticketThemeFromPalette,
  ticketThemeInlineStyle,
  wcagContrastRatio,
  wcagRelativeLuminance,
};
