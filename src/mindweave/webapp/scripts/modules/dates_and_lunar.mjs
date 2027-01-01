/**
 * MindWeave (心络) Solar / Lunar Calendar & Chinese Temporal Parsing Module (Zero-Build ESM)
 */
import { logDebugError } from './pinyin_and_text.mjs?v=26';

const LUNAR_MONTH_NAMES = [
  '正月', '二月', '三月', '四月', '五月', '六月',
  '七月', '八月', '九月', '十月', '冬月', '腊月',
];
const LUNAR_DAY_NAMES = [
  '初一', '初二', '初三', '初四', '初五', '初六', '初七', '初八', '初九', '初十',
  '十一', '十二', '十三', '十四', '十五', '十六', '十七', '十八', '十九', '二十',
  '廿一', '廿二', '廿三', '廿四', '廿五', '廿六', '廿七', '廿八', '廿九', '三十',
];

function getDefaultFutureSolarDate(daysAhead = 1) {
  const d = new Date();
  d.setDate(d.getDate() + Math.max(1, daysAhead));
  return { year: d.getFullYear(), month: d.getMonth() + 1, day: d.getDate() };
}

function daysInSolarMonth(year, month) {
  return new Date(year, month, 0).getDate();
}

function formatLunarDisplay(month, day, isLeap = false) {
  const mIdx = Math.max(1, Math.min(12, Number(month) || 1)) - 1;
  const dIdx = Math.max(1, Math.min(30, Number(day) || 1)) - 1;
  return `农历${isLeap ? '闰' : ''}${LUNAR_MONTH_NAMES[mIdx]}${LUNAR_DAY_NAMES[dIdx]}`;
}

function formatShortDate(iso) {
  if (!iso) return '今日';
  const s = String(iso);
  if (/^\d{4}-\d{2}-\d{2}/.test(s)) return `${s.slice(5, 7)}·${s.slice(8, 10)}`;
  return s.slice(0, 10);
}

function formatDaysLeft(isoDate) {
  if (!isoDate) return '近期';
  const target = new Date(`${String(isoDate).slice(0, 10)}T00:00:00`);
  if (Number.isNaN(target.getTime())) return '近期';
  const now = new Date();
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const diff = Math.round((target - today) / 86400000);
  if (diff < 0) return '已过';
  if (diff === 0) return '今天';
  if (diff === 1) return '明天';
  return `${diff}天后`;
}

function leadDaysLabel(arr) {
  if (!Array.isArray(arr) || !arr.length) return '当天';
  const maxD = Math.max(...arr.map(Number));
  if (maxD >= 7) return '提前 7 天';
  if (maxD >= 1) return `提前 ${maxD} 天`;
  return '当天';
}

function leadDaysChipLabel(arr) {
  if (!Array.isArray(arr) || !arr.length) return '当天提醒';
  const maxD = Math.max(...arr.map(Number).filter((n) => Number.isFinite(n) && n >= 0), 0);
  if (maxD >= 1) return `提前${maxD}天提醒`;
  return '当天提醒';
}

function formatLocalIsoDate(dObj) {
  if (!dObj) return '';
  if (dObj instanceof Date) {
    const y = dObj.getFullYear();
    const m = String(dObj.getMonth() + 1).padStart(2, '0');
    const d = String(dObj.getDate()).padStart(2, '0');
    return `${y}-${m}-${d}`;
  }
  const y = Number(dObj.year);
  const m = String(Number(dObj.month)).padStart(2, '0');
  const d = String(Number(dObj.day)).padStart(2, '0');
  return `${y}-${m}-${d}`;
}

function isoDateInTimeZone(isoTimestamp, tz = 'Asia/Shanghai') {
  if (!isoTimestamp) return null;
  const dt = new Date(isoTimestamp);
  if (Number.isNaN(dt.getTime())) {
    const s = String(isoTimestamp);
    return /^\d{4}-\d{2}-\d{2}/.test(s) ? s.slice(0, 10) : null;
  }
  try {
    const fmt = new Intl.DateTimeFormat('en-CA', {
      timeZone: tz || 'Asia/Shanghai',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
    });
    const out = fmt.format(dt);
    if (/^\d{4}-\d{2}-\d{2}$/.test(out)) return out;
  } catch (err) {
    logDebugError('isoDateInTimeZone', err);
  }
  return dt.toISOString().slice(0, 10);
}

function addDaysToIsoDate(isoYmd, days) {
  if (!isoYmd || !/^\d{4}-\d{2}-\d{2}$/.test(isoYmd)) return isoYmd;
  const y = Number(isoYmd.slice(0, 4));
  const m = Number(isoYmd.slice(5, 7));
  const d = Number(isoYmd.slice(8, 10));
  const dt = new Date(Date.UTC(y, m - 1, d + Math.trunc(Number(days) || 0)));
  return dt.toISOString().slice(0, 10);
}

/**
 * MW-077: Compute the ACTUAL target event date (never printing a 7-day-early `nextFireAt` push timestamp
 * as the birthday/anniversary date!). Uses server `nextLeadDay` when available, with deterministic fallback.
 */
function resolveReminderEventDate(r, { extraMeta = null, userTz = 'Asia/Shanghai' } = {}) {
  const tz = extraMeta?.timezone || r.timezone || userTz || 'Asia/Shanghai';
  const rule = r.rule || 'once';
  const nextFireIso = extraMeta?.nextFireAt || r.nextFireAt || null;
  const rawLead = typeof extraMeta?.nextLeadDay === 'number'
    ? extraMeta.nextLeadDay
    : (typeof r.nextLeadDay === 'number' ? r.nextLeadDay : null);

  if (rule === 'once' && r.onceDate && /^\d{4}-\d{2}-\d{2}/.test(String(r.onceDate))) {
    return String(r.onceDate).slice(0, 10);
  }

  if (nextFireIso) {
    const fireLocalYmd = isoDateInTimeZone(nextFireIso, tz);
    if (fireLocalYmd) {
      if (rawLead !== null && Number.isFinite(rawLead) && rawLead >= 0) {
        return addDaysToIsoDate(fireLocalYmd, rawLead);
      }
      if (rule === 'yearly' && !r.isLunar && r.targetMonth && r.targetDay) {
        const fireYr = Number(fireLocalYmd.slice(0, 4));
        const leads = Array.isArray(r.leadDays) && r.leadDays.length
          ? r.leadDays.map(Number).filter((n) => Number.isFinite(n) && n >= 0)
          : [0];
        for (const yr of [fireYr, fireYr + 1]) {
          const clampedDay = Math.min(Number(r.targetDay), daysInSolarMonth(yr, Number(r.targetMonth)));
          const cand = `${yr}-${String(r.targetMonth).padStart(2, '0')}-${String(clampedDay).padStart(2, '0')}`;
          for (const ld of leads) {
            if (addDaysToIsoDate(cand, -ld) === fireLocalYmd) return cand;
          }
        }
      }
      const leads = Array.isArray(r.leadDays) && r.leadDays.length
        ? r.leadDays.map(Number).filter((n) => Number.isFinite(n) && n >= 0).sort((a, b) => b - a)
        : [0];
      const maxLead = leads[0] || 0;
      const todayYmd = isoDateInTimeZone(new Date().toISOString(), tz);
      if (maxLead > 0 && (!todayYmd || fireLocalYmd >= todayYmd)) {
        return addDaysToIsoDate(fireLocalYmd, maxLead);
      }
      return fireLocalYmd;
    }
  }

  if (rule === 'yearly' && !r.isLunar && r.targetMonth && r.targetDay) {
    const now = new Date();
    const todayYmd = formatLocalIsoDate(now);
    for (const yr of [now.getFullYear(), now.getFullYear() + 1]) {
      const clampedDay = Math.min(Number(r.targetDay), daysInSolarMonth(yr, Number(r.targetMonth)));
      const cand = `${yr}-${String(r.targetMonth).padStart(2, '0')}-${String(clampedDay).padStart(2, '0')}`;
      if (cand >= todayYmd) return cand;
    }
  }

  return r.onceDate ? String(r.onceDate).slice(0, 10) : null;
}

/**
 * MW-073: Parse Chinese & ISO solar dates from Reminder capture text (e.g. "12月25日", "明天", "下周五", "2026-12-25").
 */
function parseChineseReminderDate(text, _allowCorrection = true) {
  const s = String(text || '').trim();
  if (!s) return null;
  if (_allowCorrection) {
    const markerRe = /(?:哦不对|啊不对|不对|不是|说错了|记错了|改到|改成|换成|推迟到|提前到|应该是|其实是)/g;
    const markers = [...s.matchAll(markerRe)];
    for (let i = markers.length - 1; i >= 0; i -= 1) {
      const mk = markers[i];
      const markerWord = mk[0];
      const afterRaw = s.slice((mk.index || 0) + markerWord.length);
      if (markerWord === '不是') {
        // Distinguish "下周五？不是，是下周六" (pause right after 不是) vs "不是1月15日，是1月16日" (negated X, affirmed Y)
        if (/^[，,、。！？!?\s]+/.test(afterRaw)) {
          const postPause = afterRaw.replace(/^[，,、：:\s。！？!?]+/, '').split(/[。！？!?\n]/, 1)[0].slice(0, 48);
          const corrected = parseChineseReminderDate(postPause, false);
          if (corrected) return corrected;
        } else {
          const clausePair = afterRaw.split(/[。！？!?\n]/, 1)[0];
          const contrastMatch = clausePair.match(/^[^，,；;]{1,24}[，,；;]\s*(?:而是|其实是|应该是|改到|改成|换成|是)\s*(.{1,36})/);
          if (contrastMatch && contrastMatch[1]) {
            const corrected = parseChineseReminderDate(contrastMatch[1], false);
            if (corrected) return corrected;
          }
        }
        continue;
      }
      const tailClause = afterRaw.replace(/^[，,、：:\s。！？!?]+/, '').split(/[。！？!?\n]/, 1)[0].slice(0, 48);
      if (!tailClause) continue;
      const corrected = parseChineseReminderDate(tailClause, false);
      if (corrected) return corrected;
    }
  }
  const now = new Date();
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const todayIso = formatLocalIsoDate(today);

  // 1. Explicit YYYY年M月D日 / YYYY-MM-DD / YYYY/MM/DD
  const ymdMatch = s.match(/(20\d{2})\s*[年\-/.]\s*(1[0-2]|0?[1-9])\s*[月\-/.]\s*([12]\d|3[01]|0?[1-9])\s*[日号]?/);
  if (ymdMatch) {
    const y = Number(ymdMatch[1]);
    const m = Number(ymdMatch[2]);
    const d = Math.min(Number(ymdMatch[3]), daysInSolarMonth(y, m));
    const iso = formatLocalIsoDate({ year: y, month: m, day: d });
    return { iso, matched: ymdMatch[0].trim() };
  }

  // 2. Explicit M月D日 / M月D号
  const mdMatch = s.match(/(?<!\d)(1[0-2]|0?[1-9])\s*月\s*([12]\d|3[01]|0?[1-9])\s*[日号]/);
  if (mdMatch) {
    const m = Number(mdMatch[1]);
    const dRaw = Number(mdMatch[2]);
    for (const yr of [today.getFullYear(), today.getFullYear() + 1]) {
      const d = Math.min(dRaw, daysInSolarMonth(yr, m));
      const iso = formatLocalIsoDate({ year: yr, month: m, day: d });
      if (iso >= todayIso) return { iso, matched: mdMatch[0].trim() };
    }
  }

  // 3. Relative days ("3天后", "大后天", "后天", "明天", "今天")
  const nDaysMatch = s.match(/(\d{1,3})\s*天后/);
  if (nDaysMatch) {
    const delta = Math.max(0, Math.min(365, Number(nDaysMatch[1])));
    const dt = new Date(today.getTime() + delta * 86400000);
    return { iso: formatLocalIsoDate(dt), matched: nDaysMatch[0] };
  }
  if (/大后天/.test(s)) {
    return { iso: formatLocalIsoDate(new Date(today.getTime() + 3 * 86400000)), matched: '大后天' };
  }
  if (/后天/.test(s)) {
    return { iso: formatLocalIsoDate(new Date(today.getTime() + 2 * 86400000)), matched: '后天' };
  }
  if (/明天|明日/.test(s)) {
    return { iso: formatLocalIsoDate(new Date(today.getTime() + 86400000)), matched: '明天' };
  }
  if (/今天|今日/.test(s)) {
    return { iso: todayIso, matched: '今天' };
  }

  // 4. Relative Chinese weekday ("下周五", "本周六", "周六")
  const wdMap = { '一': 1, '二': 2, '三': 3, '四': 4, '五': 5, '六': 6, '日': 0, '天': 0 };
  const wdMatch = s.match(/(这周|本周|下周)?(?:星期|礼拜|周)([一二三四五六日天])/);
  if (wdMatch) {
    const prefix = wdMatch[1] || '';
    const targetJsDay = wdMap[wdMatch[2]];
    const todayJsDay = today.getDay();
    const todayMon0 = (todayJsDay + 6) % 7;
    const targetMon0 = (targetJsDay + 6) % 7;
    let delta = targetMon0 - todayMon0;
    if (prefix === '下周') {
      delta = (7 - todayMon0) + targetMon0;
    } else if (delta <= 0) {
      delta += 7;
    }
    return { iso: formatLocalIsoDate(new Date(today.getTime() + delta * 86400000)), matched: wdMatch[0] };
  }
  return null;
}

/**
 * MW-081, MW-082 & UX-P1-02: Reverse-chronological sorting & Month grouping for Folio and Season views.
 * Checks explicit photoTakenDate, ticketMeta, and explicit card date (`11·15` / `2026-11-15`) BEFORE
 * backend default `rec.happenedOn` (`today()`), preventing November memories from mis-bucketing into December!
 */
function parseRecordIsoDate(rec) {
  if (!rec) return null;
  const meta = rec.cardMeta || {};
  const explicitPhotoTaken = rec.photoTakenDate || meta.photoTakenDate || meta.photo_taken_date || null;
  if (explicitPhotoTaken && /^\d{4}-\d{2}-\d{2}/.test(String(explicitPhotoTaken))) {
    return String(explicitPhotoTaken).slice(0, 10);
  }
  const tm = rec.ticketMeta || meta.ticketMeta || meta.ticket_meta || null;
  if (tm && tm.year && tm.month && tm.day) {
    const yr = Number(tm.year);
    const mo = Number(tm.month);
    const dy = Number(tm.day);
    if (yr >= 1970 && yr <= 2100 && mo >= 1 && mo <= 12 && dy >= 1 && dy <= 31) {
      return `${yr}-${String(mo).padStart(2, '0')}-${String(dy).padStart(2, '0')}`;
    }
  }
  const d = String(rec.date || meta.dateLabel || '').trim();
  if (/^\d{4}-\d{2}-\d{2}/.test(d)) return d.slice(0, 10);
  const mmdd = d.match(/^(\d{1,2})[·\-.\/](\d{1,2})(?:\b|[\s·]|$)/) || d.match(/^(\d{1,2})月(\d{1,2})日?/);
  if (mmdd) {
    const mo = Number(mmdd[1]);
    const dy = Number(mmdd[2]);
    if (mo >= 1 && mo <= 12 && dy >= 1 && dy <= 31) {
      const mmddTail = `${String(mo).padStart(2, '0')}-${String(dy).padStart(2, '0')}`;
      if (rec.happenedOn && /^\d{4}-\d{2}-\d{2}/.test(String(rec.happenedOn))) {
        const hap = String(rec.happenedOn).slice(0, 10);
        if (hap.slice(5, 10) === mmddTail) return hap;
      }
      const now = new Date();
      const yr = mo > now.getMonth() + 2 ? now.getFullYear() - 1 : now.getFullYear();
      return `${yr}-${mmddTail}`;
    }
  }
  if (rec.happenedOn && /^\d{4}-\d{2}-\d{2}/.test(String(rec.happenedOn))) {
    return String(rec.happenedOn).slice(0, 10);
  }
  if (rec.createdAt && /^\d{4}-\d{2}-\d{2}/.test(String(rec.createdAt))) {
    return String(rec.createdAt).slice(0, 10);
  }
  return null;
}

function getRecordSortKey(rec) {
  const iso = parseRecordIsoDate(rec);
  if (iso) {
    const ts = Date.parse(`${iso}T00:00:00Z`);
    if (Number.isFinite(ts)) return ts;
  }
  const now = new Date();
  return Date.UTC(now.getFullYear(), now.getMonth(), now.getDate());
}

function getPersonLatestActivityMs(person) {
  if (!person) return 0;
  let best = 0;
  for (const r of (person.records || [])) {
    const rk = getRecordSortKey(r);
    if (rk > best) best = rk;
    if (r.createdAt) {
      const ct = Date.parse(r.createdAt);
      if (Number.isFinite(ct) && ct > best) best = ct;
    }
  }
  return best;
}

export {
  LUNAR_DAY_NAMES,
  LUNAR_MONTH_NAMES,
  addDaysToIsoDate,
  daysInSolarMonth,
  formatDaysLeft,
  formatLocalIsoDate,
  formatLunarDisplay,
  formatShortDate,
  getDefaultFutureSolarDate,
  getPersonLatestActivityMs,
  getRecordSortKey,
  isoDateInTimeZone,
  leadDaysChipLabel,
  leadDaysLabel,
  parseChineseReminderDate,
  parseRecordIsoDate,
  resolveReminderEventDate,
};
