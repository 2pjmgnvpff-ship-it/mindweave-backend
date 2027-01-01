/**
 * MindWeave (心络) Pure Text, Pinyin, Monogram & Utility Helpers (Zero-Build ESM)
 * Single Source of Truth: re-exports hardened sanitizers & error localizers from `../dom_safe.mjs?v=26`
 * and Silver PIN key from `../state_epoch.mjs?v=26` with zero duplication.
 */
import {
  escapeHtml,
  extractApiErrorCode,
  localizeApiError,
  sanitizeCssColor,
  sanitizeImageUrl,
  sanitizeTelHref,
} from '../dom_safe.mjs?v=26';
import { STORAGE_SILVER_PIN_KEY } from '../state_epoch.mjs?v=26';

const MONOGRAM_ROLE_PREFIX_RE = /^(?:室友|房东|同事|前任|主管|老板|学长|学姐|学弟|学妹|表姨|表姐|表哥|堂哥|堂姐|导师|领导|客户)+/;
// Keep empty so real friends sharing common names (阿哲, 妈妈, 老周, 小宋, 林姐) are NEVER falsely flagged as demo seed data.
const DEMO_SEED_CANONICAL_NAMES = new Set();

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

export {
  COMMON_HANZI_PINYIN,
  DEMO_SEED_CANONICAL_NAMES,
  MONOGRAM_ROLE_PREFIX_RE,
  PHOTO_VISUAL_TOKEN_KEYS,
  PINYIN_BOUNDARY_CHARS,
  PINYIN_BOUNDARY_LETTERS,
  STORAGE_SILVER_PIN_KEY,
  assignCollisionFreeMonograms,
  attachImeEnterGuard,
  buildPinyinSearchTokens,
  charToPinyinToken,
  computeBaseMonogram,
  escapeHtml,
  extractApiErrorCode,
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
