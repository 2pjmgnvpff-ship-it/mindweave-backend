/**
 * MindWeave (心络) Safe DOM, Markdown, Error Localization, SSE & Seed-Date Helpers (`dom_safe.mjs`)
 * Build-less native ES module — zero external dependencies, 100% Node `--test` testable.
 */

export const SAFE_HEX_COLOR_RE = /^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$/;
export const SAFE_RGBA_COLOR_RE = /^rgba?\(\s*(?:25[0-5]|2[0-4]\d|1?\d?\d)\s*,\s*(?:25[0-5]|2[0-4]\d|1?\d?\d)\s*,\s*(?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\s*,\s*(?:0|1|0?\.\d+))?\s*\)$/;

export function escapeHtml(str) {
  return String(str ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  }[c]));
}

export function sanitizeCssColor(value, fallback = '#8c7a6b') {
  if (typeof value !== 'string') return fallback;
  const trimmed = value.trim();
  if (SAFE_HEX_COLOR_RE.test(trimmed) || SAFE_RGBA_COLOR_RE.test(trimmed)) {
    return trimmed;
  }
  return fallback;
}

export function sanitizeImageUrl(url) {
  if (typeof url !== 'string') return '';
  const trimmed = url.trim();
  if (!trimmed || /[\s"'<>`]/.test(trimmed)) return '';
  if (trimmed.startsWith('/') && !trimmed.startsWith('//')) return trimmed;
  if (/^(?:https?:|mindweave:|blob:)/i.test(trimmed)) return trimmed;
  if (/^data:image\/(?:png|jpeg|jpg|webp|gif);base64,[A-Za-z0-9+/=]+$/i.test(trimmed)) return trimmed;
  return '';
}

export function sanitizeTelHref(phone) {
  return String(phone || '').replace(/[^0-9+\-]/g, '');
}

/**
 * Strip robotic/machine ingestion prefixes from display text so MindWeave feels like
 * a warm interpersonal journal rather than a log dump.
 */
export function stripMachinePrefixes(rawText) {
  let s = String(rawText ?? '').trim();
  if (!s) return '';
  // Strip mechanical capture/seed prefixes
  s = s.replace(/^(?:日常事件记录|日常随手记|手帐原始记录|系统摘要|自动归档|语音转写记录)[:：]\s*/u, '');
  // Unwrap robotic seed summaries: "已核对和满子相关的 5 条原始手帐（...）。 同时关联了 N 条跨人现场记录。"
  const auditedMatch = s.match(/^已核对和.+?相关的\s*\d+\s*条原始手帐[（(]([^）)]+)[）)]。?(?:\s*同时关联了\s*\d+\s*条跨人现场记录。?)?$/u);
  if (auditedMatch && auditedMatch[1]) {
    s = auditedMatch[1].trim();
  } else {
    s = s.replace(/^已核对和.+?相关的\s*\d+\s*条原始手帐[（(]?/u, '');
    s = s.replace(/\s*同时关联了\s*\d+\s*条跨人现场记录。?$/u, '');
    // Clean dangling right parenthesis if an opening one was stripped
    if (!/[（(]/.test(s) && /[）)]。?$/.test(s)) {
      s = s.replace(/[）)]。?$/, '').trim();
    }
  }
  return s.trim();
}

/**
 * Truncate text without leaving dangling unclosed Chinese/ASCII brackets or quotes.
 */
export function truncateBalancedText(rawText, maxLen = 20) {
  const s = String(rawText ?? '').trim();
  if (!s || s.length <= maxLen) return s;
  let cut = s.slice(0, maxLen).trimEnd();
  // Drop trailing open punctuation or incomplete parenthetical clause
  const pairs = [
    ['（', '）'],
    ['(', ')'],
    ['「', '」'],
    ['《', '》'],
    ['【', '】'],
  ];
  for (const [openCh, closeCh] of pairs) {
    const lastOpen = cut.lastIndexOf(openCh);
    const lastClose = cut.lastIndexOf(closeCh);
    if (lastOpen !== -1 && lastOpen > lastClose) {
      cut = cut.slice(0, lastOpen).trimEnd();
    }
  }
  cut = cut.replace(/[，,、：:；;·\-—（(「《【\s]+$/, '').trimEnd();
  return cut ? `${cut}…` : `${s.slice(0, Math.max(1, maxLen - 1))}…`;
}

/**
 * Safe HTML-escaped Markdown renderer for Cupid companion replies.
 * Escapes all HTML entities first, then emits only whitelisted inline/block tags.
 */
export function renderSafeCupidMarkdown(rawText) {
  const normalized = String(rawText || '').replace(/\r\n?/g, '\n');
  if (!normalized) return '';
  const escaped = escapeHtml(normalized);

  const formatInline = (line) => {
    const codeTokens = [];
    let s = line.replace(/`([^`\n]+)`/g, (_, inner) => {
      const idx = codeTokens.length;
      codeTokens.push(`<code>${inner}</code>`);
      return `\u0000CODE${idx}\u0000`;
    });
    s = s.replace(/\*\*([^*\n]+?)\*\*/g, '<strong>$1</strong>');
    s = s.replace(/(^|[^*])\*([^*\n]+?)\*(?!\*)/g, '$1<em>$2</em>');
    s = s.replace(/\u0000CODE(\d+)\u0000/g, (_, idx) => codeTokens[Number(idx)] || '');
    return s;
  };

  const lines = escaped.split('\n');
  const blocks = [];
  let paraLines = [];
  let listType = null;
  let listItems = [];

  const flushPara = () => {
    if (!paraLines.length) return;
    blocks.push(`<p>${paraLines.map(formatInline).join('<br>')}</p>`);
    paraLines = [];
  };
  const flushList = () => {
    if (!listType || !listItems.length) {
      listType = null;
      listItems = [];
      return;
    }
    blocks.push(`<${listType}>${listItems.map((it) => `<li>${formatInline(it)}</li>`).join('')}</${listType}>`);
    listType = null;
    listItems = [];
  };

  for (const line of lines) {
    const trimmed = line.trim();
    if (!trimmed) {
      flushPara();
      flushList();
      continue;
    }
    const ulMatch = line.match(/^\s*(?:[-*•]|·)\s+(.+)$/);
    if (ulMatch) {
      flushPara();
      if (listType !== 'ul') {
        flushList();
        listType = 'ul';
      }
      listItems.push(ulMatch[1]);
      continue;
    }
    const olMatch = line.match(/^\s*\d+[.)、]\s+(.+)$/);
    if (olMatch) {
      flushPara();
      if (listType !== 'ol') {
        flushList();
        listType = 'ol';
      }
      listItems.push(olMatch[1]);
      continue;
    }
    flushList();
    paraLines.push(line);
  }
  flushPara();
  flushList();

  return blocks.join('');
}

/**
 * Localize backend API error codes & HTTP statuses into warm, human Chinese messages.
 */
export function localizeApiError(rawMessage, statusCode = 0, errorCode = '') {
  const code = String(errorCode || '').trim().toLowerCase();
  const raw = String(rawMessage || '').trim();
  const lower = raw.toLowerCase();

  const byCode = {
    silver_tier_photo_forbidden: '银箭模式严格零照片以守护心理边界',
    otp_delivery_failed: '验证码邮件暂时未能送达，请稍后重试或换用其他登录方式',
    ai_consent_required: 'AI 陪伴与智能整理已暂停，可随时在「设置」中重新开启',
    circle_slug_conflict: '该友圈名称刚刚已被创建，请换个名字或刷新查看',
    slug_conflict: '该名称已存在，请换个名字再试',
    otp_invalid: '验证码不正确，请核对后重新输入',
    otp_expired: '验证码已过期，请重新发送验证码',
    otp_already_consumed: '该验证码已使用，请重新发送验证码',
    otp_locked: '验证尝试次数过多，请稍后再试',
    invalid_verification_code: '验证码不正确或已过期，请核对后重试',
    rate_limit_exceeded: '操作过于频繁，请稍等片刻再试',
    too_many_requests: '操作过于频繁，请稍等片刻再试',
    unauthorized: '登录状态已过期，请重新登录',
    token_expired: '登录凭证已过期，请重新登录',
    reauth_required: '请先完成邮箱二次安全验证后再继续',
    reauth_token_invalid: '安全验证已超时，请重新获取验证码',
    reauth_token_consumed: '该次安全验证已完成，请重新获取验证码',
    payload_too_large: '上传文件体积超出限制（最大 10 MB）',
    invalid_image: '图片文件无效或已损坏，请换一张 JPG/PNG/WebP 图片重试',
    version_mismatch: '内容刚刚在别处更新，请刷新后再试',
    not_found: '未找到对应记录，可能已被删除',
    forbidden: '暂无权限执行此操作',
    undo_window_expired: '5 秒撤销窗口已过，记录已安全记入手帐',
    validation_error: '输入内容格式有误，请检查后重试',
    validation_failed: '输入内容格式有误，请检查后重试',
  };
  if (code && byCode[code]) return byCode[code];

  if (/otp[_\s-]*delivery[_\s-]*failed|failed to send otp|smtp/i.test(raw)) {
    return byCode.otp_delivery_failed;
  }
  if (/ai[_\s-]*consent[_\s-]*required/i.test(raw)) {
    return byCode.ai_consent_required;
  }
  if (/slug.*already exists|circle.*slug.*conflict/i.test(raw)) {
    return byCode.circle_slug_conflict;
  }
  if (/invalid or corrupted image|cannot identify image|unsupported image|corrupted image/i.test(raw)) {
    return '图片文件无效或已损坏，请换一张清晰图片重试';
  }
  if (/invalid verification code|invalid otp|otp.*(invalid|mismatch|incorrect)/i.test(raw)) {
    return '验证码不正确，请核对后重试';
  }
  if (/otp.*expired|challenge.*expired|already consumed/i.test(raw)) {
    return '验证码已过期或已失效，请重新获取';
  }
  if (/invalid email|not a valid email|value is not a valid email/i.test(raw)) {
    return '请输入有效的邮箱地址';
  }
  if (/all reminder fire slots.*past|onceDate.*past|in the past/i.test(raw)) {
    return '所选提醒日期已过，请选择今天之后的日期或切换为每年循环';
  }
  if (/rate limit|too many requests/i.test(raw)) {
    return '操作过于频繁，请稍等片刻再试';
  }
  if (/file too large|payload too large|exceeds maximum|request entity too large/i.test(raw)) {
    return '上传文件体积超出限制（最大 10 MB）';
  }
  if (/session expired|token expired|invalid token|not authenticated|unauthorized|credentials/i.test(raw)) {
    return '登录状态已过期，请重新登录';
  }
  if (/silver.*photo|photo.*silver/i.test(raw)) {
    return '银箭模式严格零照片以守护心理边界';
  }
  if (/one or more request parameters failed validation|validation failed|unprocessable/i.test(raw)) {
    return '提交的信息格式有误，请检查后重试';
  }
  if (/optimistic lock|expected version|version mismatch/i.test(raw)) {
    return '内容刚刚已更新，请刷新后重试';
  }
  if (/timezone.*valid iana/i.test(raw)) {
    return '请选择有效的时区设置';
  }
  if (/not found/i.test(raw)) {
    return '未找到对应记录，可能已被删除';
  }
  if (/forbidden/i.test(raw)) {
    return '暂无权限执行此操作';
  }
  if (/internal server error|bad gateway|service unavailable|gateway timeout/i.test(raw)) {
    return '服务暂时繁忙，请稍后重试';
  }

  // If the server already returned clean Chinese without raw technical wrappers, keep it
  if (raw && /[\u4e00-\u9fff]/.test(raw) && !/^HTTP \d{3}$/i.test(raw)) {
    return raw;
  }

  if (statusCode === 400 || statusCode === 422) return '提交的信息格式有误，请检查后重试';
  if (statusCode === 401) return '登录状态已过期，请重新登录';
  if (statusCode === 403) return '暂无权限执行此操作';
  if (statusCode === 404) return '未找到对应记录，可能已被删除';
  if (statusCode === 408) return '网络连接超时，请稍后重试';
  if (statusCode === 409 || statusCode === 412) return '内容刚刚已更新，请刷新后重试';
  if (statusCode === 413) return '上传文件体积超出限制（最大 10 MB）';
  if (statusCode === 429) return '操作过于频繁，请稍等片刻再试';
  if (statusCode >= 500) return '服务暂时繁忙，请稍后再试';
  if (lower.includes('failed to fetch') || lower.includes('network')) {
    return '网络连接波动，请稍后重试';
  }
  return '操作未能完成，请稍后重试';
}

/**
 * Extract structured error code from both nested `{ error: { code } }` and flat `{ code }` payloads.
 */
export function extractApiErrorCode(payload) {
  if (!payload || typeof payload !== 'object') return '';
  return String(
    payload.error?.code
    || payload.code
    || payload.errorCode
    || payload.error_code
    || '',
  ).trim();
}

/**
 * Pure incremental SSE frame splitter & parser (works across arbitrary UTF-8 chunk boundaries).
 * Call with `{ flush: true }` after appending `decoder.decode()` when the stream ends.
 */
export function parseSseBlocks(rawBuffer, { flush = false } = {}) {
  const text = String(rawBuffer || '');
  const parts = text.split(/\r?\n\r?\n/);
  const remainder = flush ? '' : (parts.pop() || '');
  const events = [];
  for (const blk of parts) {
    if (!blk || !blk.trim()) continue;
    const lines = blk.split(/\r?\n/);
    let event = 'message';
    const dataLines = [];
    for (const ln of lines) {
      if (ln.startsWith('event:')) event = ln.slice(6).trim();
      else if (ln.startsWith('data:')) dataLines.push(ln.slice(5).trim());
    }
    if (!dataLines.length) continue;
    const rawData = dataLines.join('\n');
    let data = null;
    let parseError = null;
    try {
      data = JSON.parse(rawData);
    } catch (err) {
      parseError = err;
    }
    events.push({ event, data, rawData, parseError });
  }
  return { events, remainder };
}

function _parseSeedDateToUtcMs(rawDate, ticketMeta = null, anchorYear = 2026) {
  if (ticketMeta && ticketMeta.year && ticketMeta.month && ticketMeta.day) {
    const y = Number(ticketMeta.year);
    const m = Number(ticketMeta.month);
    const d = Number(ticketMeta.day);
    if (Number.isFinite(y) && Number.isFinite(m) && Number.isFinite(d)) {
      return Date.UTC(y, m - 1, d);
    }
  }
  const s = String(rawDate || '').trim();
  const isoM = s.match(/^(\d{4})[-/.·](\d{1,2})[-/.·](\d{1,2})/);
  if (isoM) return Date.UTC(Number(isoM[1]), Number(isoM[2]) - 1, Number(isoM[3]));
  const mdM = s.match(/^(\d{1,2})[·.\-/](\d{1,2})$/);
  if (mdM) return Date.UTC(anchorYear, Number(mdM[1]) - 1, Number(mdM[2]));
  return null;
}

function _formatUtcMsParts(utcMs) {
  const dt = new Date(utcMs);
  const year = String(dt.getUTCFullYear());
  const month = String(dt.getUTCMonth() + 1).padStart(2, '0');
  const day = String(dt.getUTCDate()).padStart(2, '0');
  return {
    year,
    month,
    day,
    iso: `${year}-${month}-${day}`,
    shortLabel: `${month}·${day}`,
  };
}

/**
 * Clean a seeded care-day reminder title so it never contradicts its dynamically assigned date
 * or breaks inside parentheses when displayed in compact chips.
 */
export function cleanSeedCareReminderTitle(rawTitle) {
  let s = String(rawTitle || '').trim();
  if (!s) return '近期记挂';
  // Remove hardcoded calendar dates like "12 月 14 日" or "（12 月 22 日）"
  s = s.replace(/[（(]\s*\d{1,2}\s*月\s*\d{1,2}\s*[日号]\s*[）)]/g, '');
  s = s.replace(/\s*\d{1,2}\s*月\s*\d{1,2}\s*[日号]\s*/g, '');
  s = s.replace(/\s{2,}/g, ' ').trim();
  return s || '近期记挂';
}

/**
 * Dynamically shift all dates inside a cloned demo seed bundle relative to `today`,
 * so the freshest demo memories land ~1-5 days ago (keeping Sparks alive) and
 * Moments reminders never show stale or contradictory dates.
 */
export function formatRelativeSeedBundleDates(bundle, today = new Date()) {
  if (!bundle || typeof bundle !== 'object' || !Array.isArray(bundle.personas)) {
    return bundle;
  }
  const cloned = typeof structuredClone === 'function'
    ? structuredClone(bundle)
    : JSON.parse(JSON.stringify(bundle));

  const anchorYear = Number(String(cloned.generated_at || '2026').slice(0, 4)) || 2026;
  let maxUtcMs = null;
  const collectDate = (rawDate, tm = null) => {
    const ms = _parseSeedDateToUtcMs(rawDate, tm, anchorYear);
    if (ms !== null && (maxUtcMs === null || ms > maxUtcMs)) {
      maxUtcMs = ms;
    }
  };

  for (const persona of cloned.personas) {
    for (const arr of [persona.voice_memos, persona.chat_records, persona.photo_records, persona.shield_logs]) {
      if (!Array.isArray(arr)) continue;
      for (const item of arr) {
        collectDate(item?.date, item?.ticket_meta || null);
      }
    }
    if (persona.draft_slip) collectDate(persona.draft_slip.date, null);
  }

  const todayUtcMs = Date.UTC(today.getFullYear(), today.getMonth(), today.getDate());
  // Map the newest seed record to yesterday (today - 1d) so recent memories are 1..7 days old
  const targetNewestMs = todayUtcMs - 86400000;
  const deltaMs = maxUtcMs !== null ? (targetNewestMs - maxUtcMs) : 0;

  const shiftItem = (item) => {
    if (!item || typeof item !== 'object') return;
    const origMs = _parseSeedDateToUtcMs(item.date, item.ticket_meta || null, anchorYear);
    if (origMs === null) return;
    const shifted = _formatUtcMsParts(origMs + deltaMs);
    item.date = shifted.shortLabel;
    item._shiftedIso = shifted.iso;
    if (item.ticket_meta && typeof item.ticket_meta === 'object') {
      item.ticket_meta.year = shifted.year;
      item.ticket_meta.month = shifted.month;
      item.ticket_meta.day = shifted.day;
    }
  };

  cloned.personas.forEach((persona, idx) => {
    for (const arr of [persona.voice_memos, persona.chat_records, persona.photo_records, persona.shield_logs]) {
      if (!Array.isArray(arr)) continue;
      arr.forEach(shiftItem);
    }
    if (persona.draft_slip) shiftItem(persona.draft_slip);

    // Humanize robotic summaries on demo load (without mutating seed_bundle.json on disk)
    if (persona.persona_description?.summary) {
      persona.persona_description.summary = stripMachinePrefixes(persona.persona_description.summary);
    }
    if (persona.cupid_context?.summary) {
      persona.cupid_context.summary = stripMachinePrefixes(persona.cupid_context.summary);
    }
    if (Array.isArray(persona.care_days)) {
      persona.care_days.forEach((cd, cIdx) => {
        if (!cd || typeof cd !== 'object') return;
        cd.title = cleanSeedCareReminderTitle(cd.title);
        const soonParts = _formatUtcMsParts(todayUtcMs + (4 + idx + cIdx) * 86400000);
        cd._shiftedOnceDate = soonParts.iso;
      });
    }
  });

  return cloned;
}
