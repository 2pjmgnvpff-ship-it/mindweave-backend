/**
 * MindWeave (心络) Pure Text, Pinyin, Sanitization & Error Localization Module (Zero-Build ESM)
 */
export const STORAGE_SILVER_PIN_KEY = 'mw_v17_silver_pin';

const MONOGRAM_ROLE_PREFIX_RE = /^(?:室友|房东|同事|前任|主管|老板|学长|学姐|学弟|学妹|表姨|表姐|表哥|堂哥|堂姐|导师|领导|客户)+/;
const DEMO_SEED_CANONICAL_NAMES = new Set([
  '满子', '老周', '阿宁', '大壮', '陈屿', '室友赵凯', '妈妈', '阿K', '阿哲', '林姐', '小宋',
]);

// Compact offline GB2312 / Intl Pinyin initial + common-character syllable resolver (zero network!)
const PINYIN_BOUNDARY_CHARS = '阿八嚓搭妸发旮哈讥咔垃妈拿哦啪期然撒塌挖昔压匝';
const PINYIN_BOUNDARY_LETTERS = 'ABCDEFGHJKLMNOPQRSTWXYZ';
const COMMON_HANZI_PINYIN = {
  '满': 'man', '子': 'zi', '老': 'lao', '周': 'zhou', '阿': 'a', '宁': 'ning',
  '大': 'da', '壮': 'zhuang', '陈': 'chen', '屿': 'yu', '烁': 'shuo', '室': 'shi',
  '友': 'you', '赵': 'zhao', '凯': 'kai', '妈': 'ma', '哲': 'zhe', '林': 'lin',
  '姐': 'jie', '小': 'xiao', '宋': 'song', '张': 'zhang', '王': 'wang', '李': 'li',
  '刘': 'liu', '杨': 'yang', '黄': 'huang', '吴': 'wu', '徐': 'xu', '孙': 'sun',
  '胡': 'hu', '朱': 'zhu', '高': 'gao', '何': 'he', '郭': 'guo', '马': 'ma',
  '罗': 'luo', '梁': 'liang', '郑': 'zheng', '谢': 'xie', '韩': 'han', '唐': 'tang',
  '冯': 'feng', '于': 'yu', '董': 'dong', '萧': 'xiao', '程': 'cheng', '曹': 'cao',
  '袁': 'yuan', '邓': 'deng', '许': 'xu', '傅': 'fu', '沈': 'shen', '曾': 'zeng',
  '彭': 'peng', '吕': 'lv', '苏': 'su', '卢': 'lu', '蒋': 'jiang', '蔡': 'cai',
  '贾': 'jia', '丁': 'ding', '魏': 'wei', '薛': 'xue', '叶': 'ye', '阎': 'yan',
  '余': 'yu', '潘': 'pan', '杜': 'du', '戴': 'dai', '夏': 'xia', '钟': 'zhong',
  '汪': 'wang', '田': 'tian', '任': 'ren', '姜': 'jiang', '范': 'fan', '方': 'fang',
  '石': 'shi', '姚': 'yao', '谭': 'tan', '廖': 'liao', '邹': 'zou', '熊': 'xiong',
  '金': 'jin', '陆': 'lu', '郝': 'hao', '孔': 'kong', '白': 'bai', '崔': 'cui',
  '康': 'kang', '毛': 'mao', '邱': 'qiu', '秦': 'qin', '江': 'jiang', '史': 'shi',
  '顾': 'gu', '侯': 'hou', '邵': 'shao', '孟': 'meng', '龙': 'long', '万': 'wan',
  '段': 'duan', '雷': 'lei', '钱': 'qian', '汤': 'tang', '尹': 'yin', '黎': 'li',
  '易': 'yi', '常': 'chang', '武': 'wu', '乔': 'qiao', '贺': 'he', '赖': 'lai',
  '龚': 'gong', '文': 'wen', '哥': 'ge', '弟': 'di', '妹': 'mei', '叔': 'shu',
  '姨': 'yi', '爸': 'ba', '父': 'fu', '母': 'mu',
};
let _zhPinyinCollator = null;
function getZhPinyinCollator() {
  if (_zhPinyinCollator) return _zhPinyinCollator;
  try {
    _zhPinyinCollator = new Intl.Collator('zh-Hans-u-co-pinyin');
  } catch (_) {
    try { _zhPinyinCollator = new Intl.Collator('zh-CN'); } catch (_2) { _zhPinyinCollator = null; }
  }
  return _zhPinyinCollator;
}

function charToPinyinToken(ch) {
  if (!ch) return { initial: '', full: '' };
  if (/^[A-Za-z0-9]$/.test(ch)) {
    const lo = ch.toLowerCase();
    return { initial: lo, full: lo };
  }
  if (COMMON_HANZI_PINYIN[ch]) {
    const py = COMMON_HANZI_PINYIN[ch];
    return { initial: py[0], full: py };
  }
  if (/[\u4e00-\u9fff]/.test(ch)) {
    const col = getZhPinyinCollator();
    if (col) {
      let idx = -1;
      for (let i = PINYIN_BOUNDARY_CHARS.length - 1; i >= 0; i -= 1) {
        if (col.compare(ch, PINYIN_BOUNDARY_CHARS[i]) >= 0) {
          idx = i;
          break;
        }
      }
      if (idx >= 0) {
        const letter = PINYIN_BOUNDARY_LETTERS[idx].toLowerCase();
        return { initial: letter, full: letter };
      }
    }
  }
  return { initial: '', full: '' };
}

function buildPinyinSearchTokens(text) {
  const s = String(text || '').trim();
  if (!s) return { initials: '', full: '', firstLetter: '#' };
  let initials = '';
  let full = '';
  for (const ch of s) {
    const tok = charToPinyinToken(ch);
    if (tok.initial) {
      initials += tok.initial;
      full += tok.full;
    }
  }
  const stripped = s.replace(MONOGRAM_ROLE_PREFIX_RE, '').trim() || s;
  let strippedInitials = '';
  let strippedFull = '';
  for (const ch of stripped) {
    const tok = charToPinyinToken(ch);
    if (tok.initial) {
      strippedInitials += tok.initial;
      strippedFull += tok.full;
    }
  }
  const firstCand = (strippedInitials[0] || initials[0] || '').toUpperCase();
  const firstLetter = /^[A-Z]$/.test(firstCand) ? firstCand : '#';
  return {
    initials: `${initials} ${strippedInitials}`.trim(),
    full: `${full} ${strippedFull}`.trim(),
    firstLetter,
  };
}

function computeBaseMonogram(rawName, serverMonogram = '') {
  const name = String(rawName || '').trim();
  if (!name) return serverMonogram || '络';
  // Strip relationship prefix first: "室友赵凯" -> "赵凯" -> "赵"
  const core = name.replace(MONOGRAM_ROLE_PREFIX_RE, '').trim() || name;
  // Handle "阿K" / "小A" -> "K" / "A"
  const asciiTail = core.match(/^[阿老小]([A-Za-z0-9]{1,2})$/);
  if (asciiTail) return asciiTail[1].toUpperCase();
  // Handle "阿宁" / "老周" / "小满" -> still keep meaningful char if 2-char nickname:
  // Note: for "室友赵凯", core is "赵凯" -> core[0] is "赵"!
  return core.slice(0, 1).toUpperCase();
}

function assignCollisionFreeMonograms(peopleList) {
  if (!Array.isArray(peopleList)) return;
  const counts = new Map();
  peopleList.forEach((p) => {
    const base = computeBaseMonogram(p.name, p.serverInitial || '');
    p._baseMono = base;
    counts.set(base, (counts.get(base) || 0) + 1);
  });
  peopleList.forEach((p) => {
    const base = p._baseMono || '络';
    if ((counts.get(base) || 0) <= 1) {
      p.initial = base;
    } else {
      const core = String(p.name || '').trim().replace(MONOGRAM_ROLE_PREFIX_RE, '').trim() || String(p.name || '').trim();
      p.initial = core.length >= 2 ? core.slice(-2) : base;
    }
    const py = buildPinyinSearchTokens(p.name);
    p.pinyinInitials = py.initials;
    p.pinyinFull = py.full;
    p.azBucket = py.firstLetter;
  });
}

function loadSilverPin() {
  try {
    const saved = localStorage.getItem(STORAGE_SILVER_PIN_KEY);
    if (saved && /^\d{4,6}$/.test(saved)) return saved;
  } catch (err) {
    logDebugError('loadSilverPin', err);
  }
  return '0000';
}

function saveSilverPin(pin) {
  try {
    localStorage.setItem(STORAGE_SILVER_PIN_KEY, String(pin || '0000'));
  } catch (err) {
    logDebugError('saveSilverPin', err);
  }
}

const PHOTO_VISUAL_TOKEN_KEYS = new Set([
  'realWarm',
  'realCool',
  'realLight',
  'realVivid',
  'faceZone',
  'deskFocus',
  'phoneFocus',
  'activeHeroMaterialId',
]);

function logDebugError(context, err) {
  if (typeof console !== 'undefined' && typeof console.debug === 'function') {
    const info = err && typeof err === 'object' ? (err.status || err.name || err.message || '') : String(err || '');
    console.debug('[MindWeave]', context, info);
  }
}

function isImeComposing(e) {
  return Boolean(e && (e.isComposing || e.keyCode === 229 || e.which === 229));
}

function attachImeEnterGuard(el, onPlainEnter = null) {
  if (!el || el.dataset?.mwImeGuarded === '1') return;
  if (el.dataset) el.dataset.mwImeGuarded = '1';
  let composing = false;
  el.addEventListener('compositionstart', () => { composing = true; });
  el.addEventListener('compositionend', () => { composing = false; });
  el.addEventListener('keydown', (e) => {
    if (e.isComposing || e.keyCode === 229 || composing) return;
    if (typeof onPlainEnter === 'function' && e.key === 'Enter' && !e.shiftKey) {
      onPlainEnter(e);
    }
  });
}

function normalizeDedupText(str) {
  return String(str || '')
    .toLowerCase()
    .replace(/[\s，。！？、；：""''（）()【】\[\]·,.!?;:'"\-—…]+/g, '')
    .trim();
}

function localizeApiError(rawMessage, statusCode = 0, errorCode = '') {
  const code = String(errorCode || '').trim().toLowerCase();
  const raw = String(rawMessage || '').trim();
  const lower = raw.toLowerCase();

  const byCode = {
    silver_tier_photo_forbidden: '银盾模式严格零照片以守护心理边界',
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
    reauth_token_invalid: '二次验证令牌已失效，请重新获取验证码',
    reauth_token_consumed: '二次验证令牌已使用，请重新获取验证码',
    payload_too_large: '上传文件体积超出限制（最大 10 MB）',
    invalid_image: '图片文件无效或已损坏，请换一张 JPG/PNG/WebP 图片重试',
    version_mismatch: '内容刚刚在别处更新，请刷新后再试',
    not_found: '未找到对应记录，可能已被删除',
    forbidden: '暂无权限执行此操作',
    undo_window_expired: '5 秒撤销窗口已过，记录已安全入账',
    validation_error: '输入内容格式有误，请检查后重试',
    validation_failed: '输入内容格式有误，请检查后重试',
  };
  if (code && byCode[code]) return byCode[code];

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
    return '银盾模式严格零照片以守护心理边界';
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

function sanitizeCssColor(value, fallback = '#8c7a6b') {
  if (typeof value !== 'string') return fallback;
  const trimmed = value.trim();
  if (SAFE_HEX_COLOR_RE.test(trimmed) || SAFE_RGBA_COLOR_RE.test(trimmed)) {
    return trimmed;
  }
  return fallback;
}

function sanitizeImageUrl(url) {
  if (typeof url !== 'string') return '';
  const trimmed = url.trim();
  if (!trimmed || /[\s"'<>`]/.test(trimmed)) return '';
  if (trimmed.startsWith('/') && !trimmed.startsWith('//')) return trimmed;
  if (/^(?:https?:|mindweave:|blob:)/i.test(trimmed)) return trimmed;
  if (/^data:image\/(?:png|jpeg|jpg|webp|gif);base64,[A-Za-z0-9+/=]+$/i.test(trimmed)) return trimmed;
  return '';
}

function sanitizeTelHref(phone) {
  return String(phone || '').replace(/[^0-9+\-]/g, '');
}

function isSilverPerson(p) {
  return Boolean(p && (p.tier === 'silver' || p.arrow === 'silver' || p.shield));
}

function makeUuid() {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0;
    return (c === 'x' ? r : (r & 0x3) | 0x8).toString(16);
  });
}

function escapeHtml(str) {
  return String(str || '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  }[c]));
}

export {
  COMMON_HANZI_PINYIN,
  DEMO_SEED_CANONICAL_NAMES,
  MONOGRAM_ROLE_PREFIX_RE,
  PHOTO_VISUAL_TOKEN_KEYS,
  PINYIN_BOUNDARY_CHARS,
  PINYIN_BOUNDARY_LETTERS,
  assignCollisionFreeMonograms,
  attachImeEnterGuard,
  buildPinyinSearchTokens,
  charToPinyinToken,
  computeBaseMonogram,
  escapeHtml,
  getZhPinyinCollator,
  isImeComposing,
  isSilverPerson,
  loadSilverPin,
  localizeApiError,
  logDebugError,
  makeUuid,
  normalizeDedupText,
  sanitizeCssColor,
  sanitizeImageUrl,
  sanitizeTelHref,
  saveSilverPin,
};
