/**
 * MindWeave (心络) v16 Lumina — Production Full-Stack Web Application
 * Wired 100% live to FastAPI + PostgreSQL 16 + Per-User AES-256-GCM Encryption
 */
import {
  acknowledgeSpeechDraftUploaded,
  base64ToBlob,
  blobToBase64,
  cancelNativeSpeech,
  copyToClipboard,
  getBiometricsState,
  getNativeAudioToken,
  hasNativeChannel,
  isNativeIos,
  notifyNativeReady,
  onNativeEvent,
  pickNativePhoto,
  purgeAllNativeData,
  requestNativeNotificationPermission,
  setBiometricsEnabled,
  setNativeAudioMode,
  setNativeIdleTimer,
  setNativeStatusBarStyle,
  shareNativeFile,
  startNativeSpeech,
  stopNativeSpeech,
  syncNativeReminders,
  triggerHaptic,
  withNativeAudioToken,
} from './native_bridge.mjs';

const API_BASE = '/v1';
const STORAGE_SESSION_KEY = 'mw_v16_session';
const STORAGE_GUEST_EMAIL_KEY = 'mw_v16_guest_email';
const STORAGE_LIGHTING_KEY = 'mw_v16_lighting';
const STORAGE_FACEID_KEY = 'mw_v16_faceid_lock';
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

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

function loadSavedLighting() {
  try {
    const saved = localStorage.getItem(STORAGE_LIGHTING_KEY);
    if (saved === 'evening' || saved === 'daylight') return saved;
  } catch (err) {
    logDebugError('loadSavedLighting', err);
  }
  return 'daylight';
}

function loadSavedFaceIdLock() {
  try {
    return localStorage.getItem(STORAGE_FACEID_KEY) === '1';
  } catch (err) {
    logDebugError('loadSavedFaceIdLock', err);
    return false;
  }
}

const INITIAL_LIGHTING = loadSavedLighting();
if (typeof document !== 'undefined' && document.documentElement) {
  document.documentElement.setAttribute('data-lighting', INITIAL_LIGHTING);
}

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

const ARROW_PINS = {
  gold: '/assets/cupid/arrow_pin_gold.webp',
  crystal: '/assets/cupid/arrow_pin_crystal.webp',
  silver: '/assets/cupid/arrow_pin_silver.webp',
};

const TIER_META = {
  gold: { label: '金箭', full: '金箭 · 记爱' },
  crystal: { label: '水晶箭', full: '水晶箭 · 记繁琐' },
  silver: { label: '银盾', full: '银盾 · 边界' },
};

const FACT_KIND_LABELS = {
  preference: '喜好',
  taboo: '忌口',
  date: '日子',
  wish: '心愿',
  promise: '记挂',
  event: '往事',
  note: '小事',
};

const FACT_CATEGORY_OPTIONS = [
  { key: 'preference', label: '喜好', type: 'preference', polarity: 'positive' },
  { key: 'taboo', label: '忌口', type: 'taboo', polarity: 'negative' },
  { key: 'habit', label: '习惯', type: 'preference', polarity: 'neutral' },
  { key: 'rule', label: '心法', type: 'note', polarity: 'positive' },
  { key: 'boundary', label: '边界', type: 'taboo', polarity: 'negative' },
];

const TABOO_KEYWORD_RE = /(过敏|忌口|不吃|不能吃|不能碰|讨厌|避开|反感|别送|不喜欢|戒糖|乳糖不耐|哮喘|忌|雷区|绝对不能)/;
const BOUNDARY_KEYWORD_RE = /(边界|底线|红线|绝不|别提|不要问|勿提|隐私|禁区)/;
const HABIT_KEYWORD_RE = /(习惯|每天|总是|通常|一般|睡前|早上|晚上|作息|喜欢先)/;
const RULE_KEYWORD_RE = /(心法|沟通|相处|哄|顺毛|策略|要点)/;

function detectFactCategoryKey(text, tier = 'gold') {
  const s = String(text || '').trim();
  if (!s) return tier === 'silver' ? 'boundary' : 'preference';
  if (TABOO_KEYWORD_RE.test(s)) return 'taboo';
  if (BOUNDARY_KEYWORD_RE.test(s)) return 'boundary';
  if (HABIT_KEYWORD_RE.test(s)) return 'habit';
  if (RULE_KEYWORD_RE.test(s)) return 'rule';
  return tier === 'silver' ? 'boundary' : 'preference';
}

function getFactCategorySpec(key) {
  return FACT_CATEGORY_OPTIONS.find((opt) => opt.key === key) || FACT_CATEGORY_OPTIONS[0];
}

function factCategoryFromFact(f, tier = 'gold') {
  const content = String(f?.content || f?.text || '');
  const type = f?.type || 'preference';
  const polarity = f?.polarity || 'neutral';
  if (type === 'taboo') {
    if (TABOO_KEYWORD_RE.test(content)) return 'taboo';
    if (tier === 'silver' || BOUNDARY_KEYWORD_RE.test(content)) return 'boundary';
    return 'taboo';
  }
  if (type === 'preference') {
    if (polarity === 'negative') return 'taboo';
    if (polarity === 'neutral') return 'habit';
    return 'preference';
  }
  if (type === 'note' && polarity === 'positive') return 'rule';
  return 'preference';
}

function factDisplayLabel(f, tier = 'gold') {
  const type = f?.type || 'preference';
  const polarity = f?.polarity || 'neutral';
  const content = String(f?.content || f?.text || '');
  if (type === 'taboo') {
    if (TABOO_KEYWORD_RE.test(content)) return '忌口';
    if (tier === 'silver' || BOUNDARY_KEYWORD_RE.test(content)) return '边界';
    return '忌口';
  }
  if (type === 'preference') {
    if (polarity === 'negative') return '忌口';
    if (polarity === 'neutral') return '习惯';
    return '喜好';
  }
  if (type === 'note' && polarity === 'positive') return '心法';
  return FACT_KIND_LABELS[type] || '小事';
}

const LABEL_TO_FACT_TYPE = {
  '喜好': { type: 'preference', polarity: 'positive' },
  '忌口': { type: 'taboo', polarity: 'negative' },
  '习惯': { type: 'preference', polarity: 'neutral' },
  '心法': { type: 'note', polarity: 'positive' },
  '记挂': { type: 'promise', polarity: 'positive' },
  '日期': { type: 'date', polarity: 'neutral' },
  '规矩': { type: 'taboo', polarity: 'negative' },
  '底线': { type: 'taboo', polarity: 'negative' },
  '边界': { type: 'taboo', polarity: 'negative' },
};

/* ============================================================================
   0. STATE & UTILITIES
   ============================================================================ */
const DEFAULT_WHEEL_DATE = getDefaultFutureSolarDate(1);

const state = {
  session: loadSavedSession(),
  otpChallenge: null,
  preferences: {
    preferredEdition: 'lumina',
    appLockEnabled: loadSavedFaceIdLock(),
    lateNightCareEnabled: true,
    timezone: 'Asia/Shanghai',
    version: 1,
  },
  people: [],
  personId: null,
  inboxItems: [],
  inboxCount: 0,
  scale: 'folio', // folio | season | rings
  lighting: INITIAL_LIGHTING, // daylight | evening (persisted in mw_v16_lighting)
  offline: false,
  offlineReason: '',
  recoveringNetwork: false,
  shieldGlobalOpen: false,
  unveiledIds: new Set(),
  dossierRevealedIds: new Set(),
  playingVoiceId: null,
  voiceTimer: null,
  voiceRaf: null,
  voiceProgress: 0,
  voiceProgressById: new Map(), // recId -> { progress, currentTime }
  voicePlayStartedAt: 0,
  voicePlayBaseSec: 0,
  voiceArc: {
    open: false,
    mode: 'idle', // idle | ios_native | web_asr | manual
    sessionId: null,
    startedAt: 0,
    timerIv: null,
    activeRoute: null, // auto | current | cancel | null
    rms: 0,
    userEdited: false,
    committedText: '',
    speechRec: null,
    mediaRecorder: null,
    mediaStream: null,
    recordedChunks: [],
    recordedBlob: null,
    nativeAudioUrl: null,
    nativeAudioMime: 'audio/mp4',
    nativeDurationMs: 0,
    finalResolver: null,
    submitting: false,
  },
  selectedRingId: null,
  dirFilter: 'all',
  showNewPersonForm: false,
  capMode: 'voice', // voice | wechat | photo | care
  capWaveRaf: null,
  capNativePhotoFile: null,
  capWechatFile: null,
  capWechatPreviewUrl: null,
  capReminderDateManual: false,
  captureSubmitting: false,
  capVoice: {
    recording: false,
    mode: 'idle', // idle | ios_native | web_asr | manual
    sessionId: null,
    startedAt: 0,
    timerIv: null,
    rms: 0,
    speechRec: null,
    mediaRecorder: null,
    mediaStream: null,
    recordedChunks: [],
    recordedBlob: null,
    nativeAudioUrl: null,
    nativeAudioMime: 'audio/mp4',
    finalResolver: null,
    committedText: '',
  },
  receiptQueue: [],
  folioFactsExpandedByPerson: new Set(),
  expandedRecordIds: new Set(),
  expandedInboxIds: new Set(),
  careRibbonExpanded: false,
  lastFadedFactByPerson: new Map(), // personId -> { id, version, kind, text }
  inboxTierDraftById: new Map(),
  inboxRevealedIds: new Set(),
  spotFilter: 'all',
  cupidMessages: {}, // personId -> array of chat message objects
  cupidLoaded: new Set(),
  cupidThinking: false,
  cupidAbortController: null,
  cupidActiveStreamPersonId: null,
  cupidActiveStreamId: null,
  cupidTraceOpen: false,
  cupidTraceOpenByPerson: new Set(),
  cupidClearConfirmOpen: false,
  cupidAttachedIds: new Set(),
  cupidPerspectiveOpen: false,
  cupidPerspectiveOpenByKey: new Set(),
  cupidAskedPromptsByPerson: new Map(), // personId -> Set<string>
  dossierEditPersonOpen: false,
  dossierEditFactId: null,
  dossierDeletePersonConfirm: false,
  lbPhotos: [],
  lbIndex: 0,
  lbZoom: 1,
  ticketPhotos: [],
  ticketIndex: 0,
  ticketFlipped: false,
  ticketEditing: false,
  ticketSaving: false,
  faceIdLock: loadSavedFaceIdLock(),
  biometrics: {
    available: false,
    enabled: false,
    biometryKind: 'none',
    labelCn: '面容 ID',
    graceSeconds: 0,
    loaded: false,
    pending: false,
  },
  reduceMotion: false,
  fontScale: 1.0,
  pendingShortcutAction: null,
  pendingNotificationEvent: null,
  lastNetSyncAt: 0,
  lastStatusBarStyle: '',
  wheelCalendar: 'solar', // solar | lunar
  wheelRule: 'once', // once | yearly
  wheelYear: DEFAULT_WHEEL_DATE.year,
  wheelMonth: DEFAULT_WHEEL_DATE.month,
  wheelDay: DEFAULT_WHEEL_DATE.day,
  wheelLunarMonth: DEFAULT_WHEEL_DATE.month,
  wheelLunarDay: Math.min(30, DEFAULT_WHEEL_DATE.day),
  wheelIsLeapMonth: false,
  wheelLeadDays: [1, 0],
  wheelTitleDraft: '',
  wheelDraftRecId: null,
  wheelEditReminderId: null,
  seeding: false,
  sheetOpenedAt: 0,
  consents: [],
  exportHistory: [],
  stepUpState: null,
  confirmModalState: null,
  objectUrls: new Set(),
  objectUrlTimers: new Set(),
};

const PIPL_POLICY_VERSION = 'v1.0';
const PIPL_CONSENT_CATALOG = [
  {
    kind: 'privacy_policy',
    title: '隐私政策与基本服务条款',
    desc: '账户认证、独立加密空间与本地会话保障（《个保法》第 14/15 条）',
  },
  {
    kind: 'sensitive_personal_info',
    title: '敏感个人信息独立加密存储',
    desc: '人际关系手帐、情绪备忘与相片采用每用户独立 DEK 信封加密存储',
  },
  {
    kind: 'ai_processing',
    title: '丘比特 AI 伴侣与智能拆解',
    desc: '仅在主动提问或随记分拣时向加密 AI 网关提交最小上下文',
  },
];

const CANONICAL_CRISIS_HOTLINES = [
  { name: '全国统一心理援助热线', phone: '12356', note: '卫健委设立，24小时心理疏导与危机干预' },
  { name: '希望24热线', phone: '400-161-9995', note: '全国24小时免费心理危机干预' },
  { name: '紧急医疗救援电话', phone: '120', note: '24小时紧急医疗救助' },
  { name: '紧急报警求助电话', phone: '110', note: '不便语音时可发位置短信至 12110 短信报警' },
  { name: '全国妇联妇女维权热线', phone: '12338', note: '妇女维权与反家暴求助' },
];

const SAFE_HEX_COLOR_RE = /^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$/;
const SAFE_RGBA_COLOR_RE = /^rgba?\(\s*(?:25[0-5]|2[0-4]\d|1?\d?\d)\s*,\s*(?:25[0-5]|2[0-4]\d|1?\d?\d)\s*,\s*(?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\s*,\s*(?:0|1|0?\.\d+))?\s*\)$/;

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

function isSilverRecordVeiled(p, recId) {
  if (!isSilverPerson(p)) return false;
  if (state.shieldGlobalOpen) return false;
  if (recId && state.unveiledIds.has(recId)) return false;
  return true;
}

function isSilverPersonVeiled(p) {
  return isSilverPerson(p) && !state.shieldGlobalOpen;
}

function normalizeCrisisCard(card, safetyCategory = 'crisis', fallbackCareMsg = '') {
  const isDv = safetyCategory === 'violence_victim' || (card && String(card.templateId || card.template_id || '').includes('violence'));
  const rawList = Array.isArray(card?.hotlines) ? card.hotlines : [];
  const merged = [];
  const seen = new Set();
  const pushHotline = (h) => {
    if (!h) return;
    const phone = sanitizeTelHref(h.phone || h.number || h.tel || '');
    if (!phone || seen.has(phone)) return;
    seen.add(phone);
    merged.push({
      name: String(h.name || h.label || '援助热线'),
      phone,
      note: String(h.note || h.desc || ''),
    });
  };
  rawList.forEach(pushHotline);
  const preferredOrder = isDv
    ? ['110', '12338', '12356', '120', '400-161-9995']
    : ['12356', '400-161-9995', '120', '110', '12338'];
  preferredOrder.forEach((num) => {
    const found = CANONICAL_CRISIS_HOTLINES.find((c) => c.phone === num);
    if (found) pushHotline(found);
  });
  return {
    templateId: card?.templateId || card?.template_id || (isDv ? 'domestic_violence_v1' : 'crisis_self_harm_v1'),
    title: card?.title || (isDv ? '安全求助提示：你的人身安全高于一切' : '心络温暖守护提示：此刻请先照顾好你自己'),
    careMessage: card?.careMessage || card?.care_message || fallbackCareMsg || (
      isDv
        ? '如果你正在遭受暴力对待、威胁或人身限制，请优先确保自己处于安全的环境中，并及时向警方或专业机构求助。'
        : '看到你写下的这些话，我们非常担心你现在的状态。请一定不要一个人扛着，立刻联系以下 24 小时免费专业支持渠道，或向信任的亲友求助。'
    ),
    hotlines: merged,
    disclaimer: card?.disclaimer || '当前已暂停常规 AI 伴聊。AI 无法替代专业心理危机干预、警方或医疗救助，请立即寻求现实中的专业帮助。',
  };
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
function parseChineseReminderDate(text) {
  const s = String(text || '').trim();
  if (!s) return null;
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
 * MW-081 & MW-082: Reverse-chronological sorting & Month grouping for Folio and Season views.
 */
function parseRecordIsoDate(rec) {
  if (!rec) return null;
  const tm = rec.ticketMeta || rec.cardMeta?.ticketMeta || rec.cardMeta?.ticket_meta || null;
  if (tm && tm.year && tm.month && tm.day) {
    const yr = Number(tm.year);
    const mo = Number(tm.month);
    const dy = Number(tm.day);
    if (yr >= 1970 && yr <= 2100 && mo >= 1 && mo <= 12 && dy >= 1 && dy <= 31) {
      return `${yr}-${String(mo).padStart(2, '0')}-${String(dy).padStart(2, '0')}`;
    }
  }
  if (rec.happenedOn && /^\d{4}-\d{2}-\d{2}/.test(String(rec.happenedOn))) {
    return String(rec.happenedOn).slice(0, 10);
  }
  const d = String(rec.date || '').trim();
  if (/^\d{4}-\d{2}-\d{2}/.test(d)) return d.slice(0, 10);
  const mmdd = d.match(/^(\d{1,2})[·\-.\/](\d{1,2})(?:\b|[\s·]|$)/);
  if (mmdd) {
    const now = new Date();
    const mo = Number(mmdd[1]);
    const dy = Number(mmdd[2]);
    if (mo >= 1 && mo <= 12 && dy >= 1 && dy <= 31) {
      const yr = mo > now.getMonth() + 2 ? now.getFullYear() - 1 : now.getFullYear();
      return `${yr}-${String(mo).padStart(2, '0')}-${String(dy).padStart(2, '0')}`;
    }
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

function sortRecordsChronologically(records) {
  return [...(records || [])].sort((a, b) => {
    const da = getRecordSortKey(a);
    const db = getRecordSortKey(b);
    if (db !== da) return db - da;
    const ca = a.createdAt ? Date.parse(a.createdAt) : NaN;
    const cb = b.createdAt ? Date.parse(b.createdAt) : NaN;
    if (Number.isFinite(ca) && Number.isFinite(cb) && cb !== ca) return cb - ca;
    return (a.originalIndex ?? 0) - (b.originalIndex ?? 0);
  });
}

function getRecordMonthGroup(rec) {
  const iso = parseRecordIsoDate(rec);
  if (iso && /^\d{4}-\d{2}-\d{2}$/.test(iso)) {
    const yr = Number(iso.slice(0, 4));
    const mo = Number(iso.slice(5, 7));
    return { key: `${yr}-${String(mo).padStart(2, '0')}`, label: `${yr}年${mo}月` };
  }
  return { key: '0000-00', label: '近期手帐' };
}

/**
 * MW-075: Compute live 72h cooling-off remaining hours countdown ("剩余 XX 小时").
 */
function formatCoolingRemaining(expiresAtIso, createdAtIso) {
  let expMs = expiresAtIso ? Date.parse(expiresAtIso) : NaN;
  if (!Number.isFinite(expMs) && createdAtIso) {
    const crMs = Date.parse(createdAtIso);
    if (Number.isFinite(crMs)) expMs = crMs + 72 * 3600 * 1000;
  }
  if (!Number.isFinite(expMs)) return '72h 情绪缓冲中';
  const remMs = expMs - Date.now();
  if (remMs <= 0) return '冷静期已满 · 待自动降级';
  const remHours = Math.max(1, Math.ceil(remMs / 3600000));
  return `剩余 ${remHours} 小时`;
}

/**
 * MW-084: Make non-button interactive containers (cards, tiles, SVG nodes) keyboard-operable via Enter/Space.
 */
function makeKeyboardActivatable(el, handler) {
  if (!el || typeof handler !== 'function') return;
  el.addEventListener('keydown', (e) => {
    if (isImeComposing(e)) return;
    if (e.target !== el) return;
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      handler(e);
    }
  });
}

function currentPerson() {
  return state.people.find((p) => p.id === state.personId) || state.people[0] || null;
}

function closeArrowPopover() {
  const pop = document.getElementById('arrowPopover');
  const btn = document.getElementById('btnArrowPin');
  if (pop) {
    pop.classList.remove('is-open');
    pop.setAttribute('aria-hidden', 'true');
  }
  if (btn) btn.setAttribute('aria-expanded', 'false');
}

let toastTimer = null;
function showToast(msg) {
  const el = document.getElementById('toastPill');
  if (!el) return;
  const text = typeof msg === 'string' && !/[\u4e00-\u9fff]/.test(msg)
    ? localizeApiError(msg)
    : String(msg || '');
  if (!text) return;
  el.textContent = text;
  el.classList.add('is-show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('is-show'), 2800);
}

async function patchPreferencesSafe(patchBody, { notifyOnError = false } = {}) {
  if (!state.session?.accessToken) return null;
  const send = (useIfMatch) => {
    const headers = useIfMatch && state.preferences?.version
      ? { 'If-Match': `"${state.preferences.version}"` }
      : {};
    return apiJson('/me/preferences', {
      method: 'PATCH',
      headers,
      body: patchBody,
    });
  };
  try {
    const updated = await send(true);
    if (updated) state.preferences = updated;
    return updated;
  } catch (err) {
    if (err && (err.status === 409 || err.status === 412)) {
      try {
        const retried = await send(false);
        if (retried) state.preferences = retried;
        return retried;
      } catch (retryErr) {
        logDebugError('patchPreferencesSafe.retry', retryErr);
        if (notifyOnError) showToast(retryErr.message || '同步偏好设置失败');
        return null;
      }
    }
    logDebugError('patchPreferencesSafe', err);
    if (notifyOnError) showToast(err.message || '同步偏好设置失败');
    return null;
  }
}

function applyLightingTheme(nextLighting, { persistLocal = true, syncBackend = false } = {}) {
  const normalized = nextLighting === 'evening' ? 'evening' : 'daylight';
  state.lighting = normalized;
  if (typeof document !== 'undefined' && document.documentElement) {
    document.documentElement.setAttribute('data-lighting', normalized);
  }
  if (persistLocal) {
    try {
      localStorage.setItem(STORAGE_LIGHTING_KEY, normalized);
    } catch (err) {
      logDebugError('applyLightingTheme.localStorage', err);
    }
  }
  if (typeof syncNativeStatusBar === 'function') {
    syncNativeStatusBar();
  }
  if (syncBackend && state.session?.accessToken) {
    patchPreferencesSafe({ wallpaperPreset: normalized }, { notifyOnError: true });
  }
}

function setOfflineState(isOffline, reason = '') {
  state.offline = Boolean(isOffline);
  state.offlineReason = isOffline ? (reason || '当前网络离线或服务唤醒中 · 登录态已安全保留') : '';
  const banner = document.getElementById('offlineBanner');
  const txt = document.getElementById('offlineBannerText');
  const retryBtn = document.getElementById('btnOfflineRetry');
  if (banner) {
    banner.hidden = !state.offline;
  }
  if (txt && state.offline) {
    txt.textContent = state.offlineReason;
  }
  if (retryBtn) {
    retryBtn.disabled = Boolean(state.recoveringNetwork);
    retryBtn.textContent = state.recoveringNetwork ? '重连中…' : '重试连接';
  }
}

async function attemptNetworkRecovery(source = 'manual', { force = false } = {}) {
  const now = Date.now();
  if (!state.session?.accessToken) return false;
  if (state.recoveringNetwork) return false;
  if (!force && now - state.lastNetSyncAt < 1800) return false;

  state.recoveringNetwork = true;
  state.lastNetSyncAt = now;
  const retryBtn = document.getElementById('btnOfflineRetry');
  const txt = document.getElementById('offlineBannerText');
  if (retryBtn) {
    retryBtn.disabled = true;
    retryBtn.textContent = '重连中…';
  }
  if (txt && state.offline) {
    txt.textContent = '正在重新连接心络加密库…';
  }

  try {
    await refreshBootstrap({ keepPersonId: Boolean(state.personId) });
    closeAuthGate();
    setOfflineState(false);
    if (source === 'manual' || source === 'online' || source === 'network.ready') {
      showToast('✓ 网络已恢复，手帐已同步');
    }
    return true;
  } catch (err) {
    if (err && err.authRejected) {
      setOfflineState(false);
      saveSession(null);
      openAuthGate();
      return false;
    }
    setOfflineState(true, '网络尚未恢复或服务仍在唤醒中 · 登录态已安全保留');
    if (source === 'manual') {
      showToast('仍无法连接到服务器，请稍后重试');
    }
    return false;
  } finally {
    state.recoveringNetwork = false;
    if (retryBtn) {
      retryBtn.disabled = false;
      retryBtn.textContent = '重试连接';
    }
  }
}

function closeConfirmModal(confirmed = false) {
  const modal = document.getElementById('mwConfirmModal');
  if (modal) {
    modal.classList.remove('is-open');
    modal.setAttribute('aria-hidden', 'true');
  }
  const pending = state.confirmModalState;
  state.confirmModalState = null;
  if (typeof syncModalAriaState === 'function') syncModalAriaState();
  if (typeof syncNativeStatusBar === 'function') syncNativeStatusBar();
  if (pending && typeof pending.resolve === 'function') {
    pending.resolve(Boolean(confirmed));
  }
}

function openConfirmModal({
  title = '确认操作',
  description = '此操作不可撤销，确认继续？',
  confirmLabel = '确认',
  cancelLabel = '取消',
  danger = true,
} = {}) {
  if (state.confirmModalState) {
    closeConfirmModal(false);
  }
  const modal = document.getElementById('mwConfirmModal');
  if (!modal) return Promise.resolve(false);
  const titleEl = document.getElementById('mwConfirmTitle');
  const descEl = document.getElementById('mwConfirmDesc');
  const okBtn = document.getElementById('btnConfirmModalOk');
  const cancelBtn = document.getElementById('btnConfirmModalCancel');

  if (titleEl) titleEl.textContent = title;
  if (descEl) descEl.textContent = description;
  if (okBtn) {
    okBtn.textContent = confirmLabel;
    okBtn.className = `${danger ? 's-btn-danger' : 's-btn-primary'} mw-confirm-btn`;
  }
  if (cancelBtn) cancelBtn.textContent = cancelLabel;

  return new Promise((resolve) => {
    state.confirmModalState = { resolve };
    modal.classList.add('is-open');
    modal.setAttribute('aria-hidden', 'false');
    if (typeof syncModalAriaState === 'function') syncModalAriaState();
    if (typeof syncNativeStatusBar === 'function') syncNativeStatusBar();
    setTimeout(() => cancelBtn?.focus(), 30);
  });
}

/* ============================================================================
   1. SESSION STORAGE & AUTHENTICATED FASTAPI CLIENT (`/v1/*`)
   ============================================================================ */
function loadSavedSession() {
  try {
    const raw = localStorage.getItem(STORAGE_SESSION_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (parsed && parsed.accessToken && parsed.userId) return parsed;
  } catch (err) {
    logDebugError('loadSavedSession', err);
  }
  return null;
}

function saveSession(sess) {
  state.session = sess;
  if (sess) {
    localStorage.setItem(STORAGE_SESSION_KEY, JSON.stringify(sess));
  } else {
    localStorage.removeItem(STORAGE_SESSION_KEY);
    if (typeof signedUrlCache !== 'undefined') signedUrlCache.clear();
    if (typeof amTextureCache !== 'undefined') amTextureCache.clear();
    if (typeof heroPhotoPromiseCache !== 'undefined') heroPhotoPromiseCache.clear();
  }
}

function getOrCreateGuestEmail() {
  let email = localStorage.getItem(STORAGE_GUEST_EMAIL_KEY);
  if (!email) {
    const rand = Math.random().toString(16).slice(2, 10);
    email = `lumina.${rand}@mindweave.app`;
    localStorage.setItem(STORAGE_GUEST_EMAIL_KEY, email);
  }
  return email;
}

let refreshPromise = null;
async function tryRefreshTokens() {
  if (!state.session || !state.session.refreshToken) {
    return { ok: false, authRejected: true, transient: false };
  }
  if (refreshPromise) return refreshPromise;
  refreshPromise = (async () => {
    const ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
    const timer = ctrl ? setTimeout(() => ctrl.abort(), 15000) : null;
    try {
      const resp = await fetch(`${API_BASE}/auth/refresh`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ refreshToken: state.session.refreshToken }),
        signal: ctrl ? ctrl.signal : undefined,
      });
      if (resp.status === 401 || resp.status === 403) {
        saveSession(null);
        return { ok: false, authRejected: true, transient: false };
      }
      if (!resp.ok) {
        // 502/503/504/500/429 during cold start or proxy blip — NEVER wipe valid session!
        return { ok: false, authRejected: false, transient: true };
      }
      const data = await resp.json();
      saveSession({
        ...state.session,
        accessToken: data.accessToken,
        refreshToken: data.refreshToken,
      });
      return { ok: true, authRejected: false, transient: false };
    } catch (_) {
      // Offline / TypeError: Failed to fetch / Timeout — NEVER wipe valid session!
      return { ok: false, authRejected: false, transient: true };
    } finally {
      if (timer) clearTimeout(timer);
      refreshPromise = null;
    }
  })();
  return refreshPromise;
}

function inferUploadMime(filename, fallbackType) {
  if (fallbackType && fallbackType !== 'application/octet-stream') return fallbackType;
  const lower = String(filename || '').toLowerCase();
  if (lower.endsWith('.webp')) return 'image/webp';
  if (lower.endsWith('.jpg') || lower.endsWith('.jpeg')) return 'image/jpeg';
  if (lower.endsWith('.png')) return 'image/png';
  if (lower.endsWith('.heic')) return 'image/heic';
  if (lower.endsWith('.gif')) return 'image/gif';
  if (lower.endsWith('.m4a') || lower.endsWith('.mp4')) return 'audio/mp4';
  if (lower.endsWith('.webm')) return 'audio/webm';
  if (lower.endsWith('.ogg')) return 'audio/ogg';
  if (lower.endsWith('.wav')) return 'audio/wav';
  if (lower.endsWith('.mp3')) return 'audio/mpeg';
  return fallbackType || 'application/octet-stream';
}

async function serializeFormDataForIos(formData) {
  const boundary = `----MWIOSBoundary${Math.random().toString(16).slice(2)}${Date.now().toString(16)}`;
  const enc = new TextEncoder();
  const chunks = [];
  const pushStr = (s) => chunks.push(enc.encode(s));
  const esc = (s) => String(s).replace(/\\/g, '\\\\').replace(/"/g, '\\"').replace(/\r|\n/g, ' ');

  for (const [key, val] of formData.entries()) {
    pushStr(`--${boundary}\r\n`);
    if (typeof Blob !== 'undefined' && val instanceof Blob) {
      const filename = (typeof val.name === 'string' && val.name) ? val.name : 'upload.bin';
      const contentType = inferUploadMime(filename, val.type);
      pushStr(`Content-Disposition: form-data; name="${esc(key)}"; filename="${esc(filename)}"\r\n`);
      pushStr(`Content-Type: ${contentType}\r\n\r\n`);
      const ab = await val.arrayBuffer();
      chunks.push(new Uint8Array(ab));
      pushStr('\r\n');
    } else {
      pushStr(`Content-Disposition: form-data; name="${esc(key)}"\r\n\r\n`);
      pushStr(String(val));
      pushStr('\r\n');
    }
  }
  pushStr(`--${boundary}--\r\n`);

  let total = 0;
  for (const c of chunks) total += c.byteLength;
  const out = new Uint8Array(total);
  let offset = 0;
  for (const c of chunks) {
    out.set(c, offset);
    offset += c.byteLength;
  }
  return {
    body: out,
    contentType: `multipart/form-data; boundary=${boundary}`,
  };
}

async function apiFetch(path, options = {}, allowRetry = true) {
  const {
    attachBearer = false,
    noTimeout = false,
    skipClearOffline = false,
    timeoutMs = 20000,
    ...fetchOptions
  } = options || {};
  const method = (fetchOptions.method || 'GET').toUpperCase();
  const headers = new Headers(fetchOptions.headers || {});
  const isReauthOtpReq =
    path === '/auth/email/otp:request' &&
    fetchOptions.body &&
    typeof fetchOptions.body === 'object' &&
    !(fetchOptions.body instanceof FormData) &&
    fetchOptions.body.purpose === 'reauth';
  const shouldAttachBearer = Boolean(attachBearer || isReauthOtpReq);
  const isLoginAuth =
    (path === '/auth/email/otp:request' && !shouldAttachBearer) ||
    path === '/auth/refresh' ||
    (path === '/auth/email/otp:verify' && !shouldAttachBearer);

  if (!isLoginAuth && state.session && state.session.accessToken) {
    headers.set('Authorization', `Bearer ${state.session.accessToken}`);
  }
  if (['POST', 'PATCH', 'PUT', 'DELETE'].includes(method) && !path.startsWith('/auth/') && !headers.has('Idempotency-Key')) {
    headers.set('Idempotency-Key', makeUuid());
  }

  const isNativeCustomScheme = Boolean(
    window.__MW_NATIVE_IOS__ ||
    window.__MW_IOS_NATIVE__ ||
    (window.location && window.location.protocol === 'mindweave:')
  );
  let fetchBody = fetchOptions.body;
  if (fetchBody instanceof FormData && isNativeCustomScheme) {
    const serialized = await serializeFormDataForIos(fetchBody);
    fetchBody = serialized.body;
    headers.set('Content-Type', serialized.contentType);
  }

  const isRawBody =
    fetchBody instanceof FormData ||
    fetchBody instanceof Blob ||
    fetchBody instanceof ArrayBuffer ||
    ArrayBuffer.isView(fetchBody) ||
    typeof fetchBody === 'string';
  if (fetchBody && typeof fetchBody === 'object' && !isRawBody) {
    headers.set('Content-Type', 'application/json');
  }

  let timeoutCtrl = null;
  let timeoutId = null;
  const effectiveSignal = fetchOptions.signal || (() => {
    if (noTimeout || typeof AbortController === 'undefined') return undefined;
    timeoutCtrl = new AbortController();
    timeoutId = setTimeout(() => timeoutCtrl.abort(), Math.max(3000, timeoutMs));
    return timeoutCtrl.signal;
  })();

  let resp;
  try {
    resp = await fetch(`${API_BASE}${path}`, {
      ...fetchOptions,
      method,
      headers,
      signal: effectiveSignal,
      body: fetchBody && typeof fetchBody === 'object' && !isRawBody ? JSON.stringify(fetchBody) : fetchBody,
    });
  } catch (err) {
    if (timeoutId) clearTimeout(timeoutId);
    // Respect intentional caller abort (e.g. Cupid AbortController) without triggering offline UI
    if (fetchOptions.signal && fetchOptions.signal.aborted) {
      throw err;
    }
    const netErr = new Error(
      typeof navigator !== 'undefined' && navigator.onLine === false
        ? '当前处于离线状态，登录态已保留'
        : '网络连接超时或服务唤醒中，登录态已保留',
    );
    netErr.isNetworkError = true;
    netErr.isTransient = true;
    netErr.cause = err;
    if (state.session?.accessToken) {
      setOfflineState(true, '当前网络离线或服务唤醒中 · 登录态已安全保留');
    }
    throw netErr;
  } finally {
    if (timeoutId) clearTimeout(timeoutId);
  }

  if (resp.status === 502 || resp.status === 503 || resp.status === 504) {
    if (state.session?.accessToken) {
      setOfflineState(true, '服务正在唤醒或网络波动 · 登录态已安全保留');
    }
    return resp;
  }

  if (resp.ok && state.offline && !skipClearOffline && (path === '/bootstrap' || state.people.length > 0)) {
    setOfflineState(false);
  }

  if (resp.status === 401 && !isLoginAuth && allowRetry) {
    const refreshRes = await tryRefreshTokens();
    if (refreshRes.ok) return apiFetch(path, options, false);
    if (refreshRes.authRejected) {
      saveSession(null);
      openAuthGate();
    } else if (refreshRes.transient && state.session?.accessToken) {
      setOfflineState(true, '网络波动暂无法续期会话 · 登录态已安全保留');
    }
  }
  return resp;
}

async function apiJson(path, options = {}) {
  const resp = await apiFetch(path, options);
  if (resp.status === 204) return null;
  const text = await resp.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch (err) {
    logDebugError(`apiJson.parse:${path}`, err);
    data = null;
  }
  if (!resp.ok) {
    const rawDetail = (data && (data.detail || data.title || data.message)) || `HTTP ${resp.status}`;
    const errCode = (data && (data.code || data.errorCode || data.error_code)) || '';
    const err = new Error(localizeApiError(rawDetail, resp.status, errCode));
    err.rawMessage = String(rawDetail);
    err.errorCode = errCode;
    err.status = resp.status;
    err.payload = data;
    err.isTransient = resp.status === 408 || resp.status === 429 || resp.status >= 500;
    err.authRejected = resp.status === 401 && !state.session?.accessToken;
    throw err;
  }
  return data;
}

/* ============================================================================
   2. HYDRATION FROM `/v1/bootstrap` + `/v1/inbox`
   ============================================================================ */
const signedUrlCache = new Map(); // basePath -> { url, expSec }

function stabilizeSignedUrl(freshUrl, forceRefresh = false) {
  if (!freshUrl || typeof freshUrl !== 'string') return freshUrl;
  const qIdx = freshUrl.indexOf('?');
  if (qIdx === -1) return freshUrl;
  const basePath = freshUrl.slice(0, qIdx);
  const nowSec = Math.floor(Date.now() / 1000);
  if (!forceRefresh) {
    const cached = signedUrlCache.get(basePath);
    if (cached && cached.expSec - nowSec > 90) {
      return cached.url;
    }
  }
  const m = freshUrl.match(/[?&]exp=(\d+)/);
  const expSec = m ? Number(m[1]) : (nowSec + 600);
  signedUrlCache.set(basePath, { url: freshUrl, expSec });
  return freshUrl;
}

function mapBootstrapPerson(dto, { reminderMetaById = null, userTz = 'Asia/Shanghai' } = {}) {
  const rawVt = dto.visualTokens || {};
  const tier = dto.tier || 'gold';
  const isSilver = tier === 'silver';
  const vt = isSilver
    ? Object.fromEntries(Object.entries(rawVt).filter(([k]) => !PHOTO_VISUAL_TOKEN_KEYS.has(k)))
    : { ...rawVt };

  const rawRecords = (dto.materials || []).map((m, idx) => {
    const meta = m.cardMeta || {};
    const kind = m.type || m.kind || 'note';
    const rawBody = m.body || m.snippet || '';
    const mediaSigned = isSilver && kind === 'photo' ? null : stabilizeSignedUrl(m.mediaUrl || m.thumb || null);
    const imgUrl = isSilver ? null : (kind === 'photo' ? mediaSigned : (m.thumb ? stabilizeSignedUrl(m.thumb) : null));
    const audioUrl = kind === 'voice' ? stabilizeSignedUrl(m.mediaUrl || meta.audioUrl || null) : null;
    const dateLabel = meta.dateLabel || formatShortDate(m.happenedOn || m.createdAt);
    const segments =
      Array.isArray(meta.segments) && meta.segments.length
        ? meta.segments
        : rawBody
            .split(/(?<=[。！？!?])\s*/)
            .map((s) => s.trim())
            .filter(Boolean);
    const messages = Array.isArray(meta.messages) ? meta.messages : [];
    const durationSec = Number(
      m.audioDurationMs
        ? Math.max(1, Math.round(Number(m.audioDurationMs) / 1000))
        : (meta.duration || Math.max(8, Math.min(45, Math.round(rawBody.length / 3)))),
    );

    const rawTicketMeta = meta.ticketMeta || meta.ticket_meta || null;
    const mediaType = !isSilver && kind === 'photo'
      ? ((meta.mediaType || meta.media_type || rawTicketMeta?.media_type || rawTicketMeta?.mediaType) === 'video_clip' ? 'video_clip' : 'photo')
      : 'photo';
    const mediaDuration = !isSilver && kind === 'photo'
      ? String(meta.mediaDuration || meta.durationLabel || (typeof meta.duration === 'string' ? meta.duration : '') || rawTicketMeta?.duration || '')
      : '';
    const explicitBackText = typeof meta.backText === 'string'
      ? meta.backText
      : (typeof meta.back_text === 'string' ? meta.back_text : null);
    const resolvedBackText = !isSilver && kind === 'photo'
      ? (explicitBackText !== null
        ? explicitBackText.trim()
        : String(meta.storyText || meta.story_text || rawBody || '').trim())
      : '';
    const backSource = !isSilver && kind === 'photo'
      ? String(meta.backSource || meta.back_source || (mediaType === 'video_clip' ? '短视频配文' : '随手拍配文')).trim()
      : '';

    return {
      id: m.id,
      originalIndex: idx,
      type: isSilver ? 'shield-log' : kind,
      rawKind: kind,
      date: dateLabel,
      time: meta.timeLabel || '',
      ring: meta.ring || ((idx % 3) + 1),
      angle: typeof meta.angle === 'number' ? meta.angle : ((idx * 58 + 38) % 340),
      tag: meta.tag || (kind === 'voice' ? '语音声囊' : kind === 'chat' ? '微信归档' : kind === 'photo' ? (m.title || '相片') : kind === 'draft' ? '待核对日期' : '手帐'),
      card_title: m.title || meta.title || '',
      scene_label: meta.sceneLabel || m.title || '',
      caption: rawBody,
      backText: resolvedBackText,
      backSource,
      mediaType,
      mediaDuration,
      ticketMeta: rawTicketMeta,
      sourceCaptureId: meta.sourceCaptureId || meta.source_capture_id || null,
      ingestionTrace: meta.ingestionTrace || meta.ingestion_trace || null,
      text: rawBody,
      summary: meta.summary || m.snippet || '',
      segments: segments.length ? segments : [rawBody],
      duration: durationSec,
      audioUrl,
      hasAudio: Boolean(audioUrl),
      messages,
      palette: !isSilver && Array.isArray(meta.palette) && meta.palette.length >= 3 ? meta.palette.map((c) => sanitizeCssColor(c)) : null,
      img: imgUrl,
      hasMedia: Boolean(mediaSigned),
      lunar_hint: meta.lunarHint || '',
      lunar_label: meta.lunarLabel || '',
      fav: Boolean(m.isFavorite),
      version: m.version || 1,
      cardMeta: meta,
      happenedOn: m.happenedOn || null,
      createdAt: m.createdAt || null,
    };
  });
  const records = sortRecordsChronologically(rawRecords);

  const facts = (dto.facts || []).map((f) => ({
    id: f.id,
    type: f.type,
    kind: factDisplayLabel(f, tier),
    categoryKey: factCategoryFromFact(f, tier),
    polarity: f.polarity || 'neutral',
    text: f.content,
    status: f.status,
    faded: f.status === 'rejected',
    version: f.version || 1,
    triggerDate: f.triggerDate || null,
    isLunar: Boolean(f.isLunar),
    lunarMonth: f.lunarMonth || null,
    lunarDay: f.lunarDay || null,
  }));

  const currentYear = new Date().getFullYear();
  const reminders = (dto.upcomingReminders || []).map((r) => {
    const extraMeta = reminderMetaById && reminderMetaById.get(r.id) ? reminderMetaById.get(r.id) : null;
    const rule = r.rule || 'once';
    const effectiveLeadDays = Array.isArray(r.leadDays) && r.leadDays.length
      ? r.leadDays
      : (Array.isArray(extraMeta?.leadDays) && extraMeta.leadDays.length ? extraMeta.leadDays : [1, 0]);
    const eventDateIso = resolveReminderEventDate(r, { extraMeta, userTz });
    let dateLabel = '近期';
    if (eventDateIso && /^\d{4}-\d{2}-\d{2}/.test(eventDateIso)) {
      const yr = Number(eventDateIso.slice(0, 4));
      const mo = Number(eventDateIso.slice(5, 7));
      const dy = Number(eventDateIso.slice(8, 10));
      dateLabel = yr !== currentYear ? `${yr}年${mo}月${dy}日` : `${mo}月${dy}日`;
    }
    const lunarShort = r.isLunar && r.targetMonth && r.targetDay
      ? formatLunarDisplay(r.targetMonth, r.targetDay, Boolean(r.isLeapMonth))
      : '';
    const baseLunar = lunarShort || '公历提醒';
    return {
      id: r.id,
      title: r.title,
      rule,
      isLunar: Boolean(r.isLunar),
      isLeapMonth: Boolean(r.isLeapMonth),
      targetMonth: r.targetMonth || null,
      targetDay: r.targetDay || null,
      nextFireAt: extraMeta?.nextFireAt || r.nextFireAt || null,
      nextLeadDay: typeof extraMeta?.nextLeadDay === 'number'
        ? extraMeta.nextLeadDay
        : (typeof r.nextLeadDay === 'number' ? r.nextLeadDay : null),
      eventDate: eventDateIso,
      date_label: dateLabel,
      lunar_short: lunarShort,
      lunar_label: rule === 'yearly' ? `${baseLunar} · 每年循环` : baseLunar,
      lead: leadDaysLabel(effectiveLeadDays),
      lead_chip: leadDaysChipLabel(effectiveLeadDays),
      leadDays: effectiveLeadDays,
      days_left: formatDaysLeft(eventDateIso),
      done: r.status === 'completed',
      status: r.status,
      version: r.version || 1,
      onceDate: eventDateIso,
    };
  });

  const rawMainPhotoUrl = isSilver ? null : stabilizeSignedUrl(dto.mainPhotoUrl || null);
  const subPhotoUrl = isSilver ? null : stabilizeSignedUrl(dto.subPhotoUrl || null);
  const backgroundHidden = !isSilver && Boolean(vt.backgroundHidden);

  return {
    id: dto.id,
    name: dto.nameCn || '未命名',
    initial: dto.monogram || (dto.nameCn || '络').slice(0, 1),
    tier,
    arrow: tier,
    shield: isSilver,
    role: `${TIER_META[tier]?.label || '金箭'} · ${dto.roleTag || '手帐人物'}`,
    roleTag: dto.roleTag || '',
    contextSub: dto.contextSub || '',
    shortMemo: dto.shortMemo || '',
    traits: dto.traits || [],
    version: dto.version || 1,
    visualTokens: vt,
    rawMainPhotoUrl,
    subPhotoUrl,
    backgroundHidden,
    mainPhotoUrl: isSilver || backgroundHidden ? null : rawMainPhotoUrl,
    activeHeroMaterialId: isSilver || backgroundHidden ? null : (vt.activeHeroMaterialId || null),
    coolingCount: dto.coolingCount || 0,
    facts,
    care_days: reminders,
    records,
    cupidPrompts: typeof vt.cupidPromptsCsv === 'string' && vt.cupidPromptsCsv.trim()
      ? vt.cupidPromptsCsv.split('|').filter(Boolean)
      : tier === 'silver'
        ? [`怎么稳妥地和「${dto.nameCn}」书面留痕对接？`, `帮我把刚才的边界记录理顺一下`]
        : tier === 'crystal'
          ? [`和「${dto.nameCn}」对接时要注意哪些小规矩？`, `帮我拟一段干脆礼貌的沟通回复`]
          : [`最近和「${dto.nameCn}」见面要注意哪些小细节？`, `结合手帐帮我准备一份贴心的小安排`],
  };
}

function syncNativeStatusBar() {
  if (!isNativeIos()) return;
  const authOpen = Boolean(document.getElementById('authGateOverlay')?.classList.contains('is-open'));
  const lbOpen = Boolean(
    document.getElementById('lightboxOverlay')?.classList.contains('is-open')
    || document.getElementById('mwTicketModal')?.classList.contains('is-open'),
  );
  const voiceOpen = Boolean(document.getElementById('voiceArcStage')?.classList.contains('is-open'));
  const crisisOpen = Boolean(document.getElementById('crisisModalOverlay')?.classList.contains('is-open'));
  const stepUpOpen = Boolean(document.getElementById('stepUpOtpModal')?.classList.contains('is-open'));
  const confirmOpen = Boolean(document.getElementById('mwConfirmModal')?.classList.contains('is-open'));
  const cupidOpen = Boolean(document.getElementById('cupidFullscreen')?.classList.contains('is-open'));
  const p = currentPerson();
  const isLightSurface = !p || isSilverPerson(p) || !p.mainPhotoUrl;

  let style = 'dark';
  if (authOpen || lbOpen || voiceOpen || crisisOpen || stepUpOpen || confirmOpen) {
    style = 'light';
  } else if (cupidOpen) {
    style = (state.lighting === 'evening' || !isLightSurface) ? 'light' : 'dark';
  } else if (!isLightSurface || state.lighting === 'evening') {
    style = 'light';
  } else {
    style = 'dark';
  }

  if (state.lastStatusBarStyle !== style) {
    state.lastStatusBarStyle = style;
    setNativeStatusBarStyle(style);
  }
}

async function syncAllRemindersToNative() {
  if (!isNativeIos() || !hasNativeChannel('mwNativeUI')) return;
  const items = [];
  for (const p of state.people) {
    for (const r of (p.care_days || [])) {
      if (r.status !== 'active' || !r.nextFireAt) continue;
      items.push({
        id: r.id,
        personId: p.id,
        title: `${p.name} · ${r.title}`,
        body: `${r.date_label} · ${r.title}`,
        fireAtIso: r.nextFireAt,
        nextFireAt: r.nextFireAt,
        tier: p.tier,
      });
    }
  }
  try {
    await syncNativeReminders(items);
  } catch (err) {
    logDebugError('syncAllRemindersToNative', err);
  }
}

async function syncBiometricsFromNative() {
  if (!isNativeIos() || !hasNativeChannel('mwBiometrics')) {
    state.biometrics = {
      ...state.biometrics,
      available: false,
      enabled: false,
      loaded: true,
      pending: false,
    };
    state.faceIdLock = false;
    return state.biometrics;
  }
  const res = await getBiometricsState();
  if (res && res.ok) {
    const enabled = Boolean(res.isEnabled ?? res.enabled);
    state.biometrics = {
      available: Boolean(res.available),
      enabled,
      biometryKind: res.biometryKind || res.biometryType || 'none',
      labelCn: res.labelCn || '面容 ID',
      graceSeconds: Number(res.graceSeconds || 0),
      loaded: true,
      pending: false,
    };
    state.faceIdLock = enabled;
    try {
      localStorage.setItem(STORAGE_FACEID_KEY, enabled ? '1' : '0');
    } catch (err) {
      logDebugError('syncBiometricsFromNative.storage', err);
    }
  } else {
    state.biometrics.loaded = true;
    state.biometrics.pending = false;
  }
  return state.biometrics;
}

function handleNativeShortcutAction(action) {
  const normalized = String(action || '').trim().toLowerCase();
  if (!normalized) return;
  const authOpen = Boolean(document.getElementById('authGateOverlay')?.classList.contains('is-open'));
  if (!state.session?.accessToken || authOpen) {
    state.pendingShortcutAction = normalized;
    return;
  }
  state.pendingShortcutAction = null;
  if (normalized === 'capture') {
    if (currentPerson()) openVoiceArc();
    else openDirectorySheet(true);
  } else if (normalized === 'chat') {
    if (currentPerson()) openCupid();
    else openDirectorySheet(true);
  } else if (normalized === 'archives') {
    openDirectorySheet(false);
  }
}

async function handleNativeNotificationEvent(ev) {
  if (!ev || typeof ev !== 'object') return;
  const authOpen = Boolean(document.getElementById('authGateOverlay')?.classList.contains('is-open'));
  if (!state.session?.accessToken || authOpen) {
    state.pendingNotificationEvent = ev;
    return;
  }
  state.pendingNotificationEvent = null;
  const actionId = String(ev.actionId || '').trim();
  const reminderId = String(ev.reminderId || '').trim();
  const personId = String(ev.personId || '').trim();

  if (actionId === 'MW_ACTION_DONE' && reminderId && UUID_RE.test(reminderId)) {
    try {
      await apiJson(`/reminders/${reminderId}:done`, { method: 'POST', body: {} });
      await refreshBootstrap({ keepPersonId: true });
      showToast('✓ 已标记该记挂提醒完成');
    } catch (err) {
      logDebugError('handleNativeNotificationEvent.done', err);
      showToast(err.message || '更新提醒状态失败');
    }
  }

  if (personId && state.people.some((p) => p.id === personId)) {
    selectPerson(personId);
    openDossierSheet();
  } else if (reminderId) {
    const owner = state.people.find((p) => (p.care_days || []).some((cd) => cd.id === reminderId));
    if (owner) {
      selectPerson(owner.id);
      openDossierSheet();
    }
  }
}

function flushDeferredNativeIntents() {
  if (state.pendingNotificationEvent) {
    const ev = state.pendingNotificationEvent;
    state.pendingNotificationEvent = null;
    handleNativeNotificationEvent(ev).catch((err) => logDebugError('flushDeferredNativeIntents', err));
  }
  if (state.pendingShortcutAction) {
    const act = state.pendingShortcutAction;
    state.pendingShortcutAction = null;
    handleNativeShortcutAction(act);
  }
}

async function refreshBootstrap({ keepPersonId = true } = {}) {
  const prevId = keepPersonId ? state.personId : null;
  const [snap, inboxPage, remindersPage] = await Promise.all([
    apiJson('/bootstrap?materialsLimit=100&factsLimit=200&remindersLimit=100'),
    apiJson('/inbox?status=open&limit=50', { skipClearOffline: true }).catch((err) => {
      logDebugError('refreshBootstrap.inbox', err);
      return { items: [] };
    }),
    apiJson('/reminders?limit=100', { skipClearOffline: true }).catch((err) => {
      logDebugError('refreshBootstrap.reminders', err);
      return { items: [] };
    }),
  ]);

  setOfflineState(false);
  state.preferences = snap.preferences || {
    preferredEdition: 'lumina',
    appLockEnabled: false,
    lateNightCareEnabled: true,
    timezone: 'Asia/Shanghai',
    version: 1,
  };
  if (isNativeIos()) {
    state.faceIdLock = Boolean(state.preferences.appLockEnabled || state.biometrics.enabled);
  } else {
    state.faceIdLock = false;
  }

  // Hydrate persisted lighting theme (MW-063): localStorage takes precedence; fall back to backend preference
  let localLight = null;
  try {
    const rawLight = localStorage.getItem(STORAGE_LIGHTING_KEY);
    if (rawLight === 'evening' || rawLight === 'daylight') localLight = rawLight;
  } catch (err) {
    logDebugError('refreshBootstrap.readLighting', err);
  }
  const serverPreset = state.preferences?.wallpaperPreset;
  if (localLight) {
    applyLightingTheme(localLight, { persistLocal: false, syncBackend: false });
  } else if (serverPreset === 'evening' || serverPreset === 'daylight') {
    applyLightingTheme(serverPreset, { persistLocal: true, syncBackend: false });
  } else {
    applyLightingTheme(state.lighting, { persistLocal: false, syncBackend: false });
  }

  state.inboxItems = (inboxPage && Array.isArray(inboxPage.items)) ? inboxPage.items : [];
  state.inboxCount = Math.max(Number(snap.inboxCount || 0), state.inboxItems.length);

  const reminderMetaById = new Map();
  if (remindersPage && Array.isArray(remindersPage.items)) {
    remindersPage.items.forEach((rem) => {
      if (rem && rem.id) reminderMetaById.set(rem.id, rem);
    });
  }
  const userTz = state.preferences?.timezone || 'Asia/Shanghai';

  const orderedIds = [...(snap.coreIds || []), ...(snap.casualIds || [])];
  const seen = new Set();
  const list = [];
  for (const pid of orderedIds) {
    if (snap.people && snap.people[pid] && !seen.has(pid)) {
      seen.add(pid);
      list.push(mapBootstrapPerson(snap.people[pid], { reminderMetaById, userTz }));
    }
  }
  Object.keys(snap.people || {}).forEach((pid) => {
    if (!seen.has(pid)) {
      seen.add(pid);
      list.push(mapBootstrapPerson(snap.people[pid], { reminderMetaById, userTz }));
    }
  });
  state.people = list;

  // Prefer Lumina edition silently on first login if still default
  if (state.preferences && state.preferences.preferredEdition !== 'lumina' && state.preferences.version === 1) {
    patchPreferencesSafe({ preferredEdition: 'lumina' }, { notifyOnError: false });
  }

  if (prevId && state.people.some((p) => p.id === prevId)) {
    state.personId = prevId;
  } else {
    state.personId = state.people.length ? state.people[0].id : null;
  }

  renderApp();
  syncAllRemindersToNative().catch((err) => logDebugError('refreshBootstrap.syncReminders', err));
  flushDeferredNativeIntents();
}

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

function applyChromaTokens(t) {
  syncOrbPaletteCache(t);
  const r = document.documentElement.style;
  document.documentElement.setAttribute('data-photo-luma', t.isBright ? 'bright' : 'normal');
  r.setProperty('--photo-deep', sanitizeCssColor(t.deepHex, '#1E241C'));
  r.setProperty('--real-warm', sanitizeCssColor(t.realWarm, '#E5BC8B'));
  r.setProperty('--real-cool', sanitizeCssColor(t.realCool, '#88A89A'));
  r.setProperty('--real-light', sanitizeCssColor(t.realLight, '#F2E7D8'));
  r.setProperty('--real-vivid', sanitizeCssColor(t.realVivid, '#C97D5E'));
  if (t.textures) {
    ['full', 'warm', 'deep', 'airy', 'vivid'].forEach((k) => r.setProperty(`--am-art-${k}`, `url("${t.textures[k]}")`));
  } else {
    ['full', 'warm', 'deep', 'airy', 'vivid'].forEach((k) => r.setProperty(`--am-art-${k}`, 'none'));
  }
}

const heroPhotoPromiseCache = new Map(); // photoKey -> Promise<void>

function analyzeAndCacheHeroImage(imgEl, photoKey, personId) {
  if (!imgEl || !imgEl.naturalWidth || !photoKey) return;
  if (amTextureCache.has(photoKey)) {
    if (currentPerson()?.id === personId && !isSilverPerson(currentPerson())) {
      applyChromaTokens(amTextureCache.get(photoKey));
    }
    return;
  }
  try {
    const zones = analyzeRealPhotoZones(imgEl);
    const textures = bakeAppleMusicTextures(imgEl, zones);
    const res = { ...zones, textures };
    amTextureCache.set(photoKey, res);
    if (currentPerson()?.id === personId && !isSilverPerson(currentPerson())) {
      applyChromaTokens(res);
    }
  } catch (err) {
    logDebugError('analyzeAndCacheHeroImage', err);
  }
}

function syncChromaForPerson(p) {
  const cupidEl = document.getElementById('cupidFullscreen');
  if (!p) {
    document.documentElement.setAttribute('data-tier', 'crystal');
    document.documentElement.setAttribute('data-has-photo', 'false');
    document.documentElement.setAttribute('data-face-zone', 'none');
    document.documentElement.setAttribute('data-photo-luma', 'normal');
    if (cupidEl) {
      cupidEl.setAttribute('data-arrow', 'crystal');
      cupidEl.setAttribute('data-has-photo', 'false');
    }
    applyChromaTokens({ deepHex: '#243445', realWarm: '#6F9BC2', realCool: '#5B84A6', realLight: '#E6F1FA', realVivid: '#4E7EA6', textures: null, isBright: false });
    syncNativeStatusBar();
    return;
  }

  const isSilver = p.tier === 'silver';
  const isGold = p.tier === 'gold';
  const photoUrl = !isSilver && p.mainPhotoUrl ? p.mainPhotoUrl : null;
  const photoKey = photoUrl ? stablePhotoCacheKey(p.id, photoUrl) : null;
  const vt = p.visualTokens || {};
  document.documentElement.setAttribute('data-tier', p.tier);
  document.documentElement.setAttribute('data-has-photo', photoUrl ? 'true' : 'false');
  if (cupidEl) {
    cupidEl.setAttribute('data-arrow', p.tier);
    cupidEl.setAttribute('data-has-photo', photoUrl ? 'true' : 'false');
  }
  syncNativeStatusBar();

  const bgImg = document.getElementById('backdropImg');
  if (photoUrl && bgImg) {
    if (bgImg.getAttribute('data-loaded-key') !== photoKey) {
      bgImg.onload = () => {
        if (bgImg.getAttribute('data-loaded-key') === photoKey) {
          analyzeAndCacheHeroImage(bgImg, photoKey, p.id);
        }
      };
      bgImg.src = photoUrl;
      bgImg.setAttribute('data-loaded-key', photoKey);
    }
    const faceZone = vt.faceZone || 'center';
    document.documentElement.setAttribute('data-face-zone', faceZone);
    const isNarrow = document.documentElement.classList.contains('v15-iphone-sim') || document.documentElement.classList.contains('is-native-ios') || window.innerWidth <= 768;
    bgImg.style.objectPosition = isNarrow ? (vt.phoneFocus || '54% 24%') : (vt.deskFocus || '54% 24%');
  } else {
    document.documentElement.setAttribute('data-face-zone', 'none');
    document.documentElement.setAttribute('data-photo-luma', 'normal');
    if (bgImg) {
      bgImg.onload = null;
      bgImg.removeAttribute('src');
      bgImg.removeAttribute('data-loaded-key');
    }
  }

  if (!photoUrl || !photoKey) {
    // 3-tier decoupled photo-less tokens (MW-062):
    // Silver -> cool steel, Gold -> warm ivory-gold (#FAF5EE -> #F4ECE1), Crystal -> cool ice-blue
    applyChromaTokens(
      isSilver
        ? { deepHex: '#1E2C3A', realWarm: '#56728C', realCool: '#476078', realLight: '#DCE7F2', realVivid: '#3E5A75', textures: null, isBright: false }
        : isGold
          ? { deepHex: '#332519', realWarm: '#C99552', realCool: '#B08558', realLight: '#FAF5EE', realVivid: '#B8783C', textures: null, isBright: false }
          : { deepHex: '#243445', realWarm: '#6F9BC2', realCool: '#5B84A6', realLight: '#E6F1FA', realVivid: '#4E7EA6', textures: null, isBright: false },
    );
    return;
  }

  // Apply server-extracted real-photo tokens immediately for zero-flash paint
  if (vt.realWarm) {
    const cached = amTextureCache.get(photoKey);
    applyChromaTokens({
      deepHex: vt.deepHex || (p.tier === 'crystal' ? '#172838' : '#1E241C'),
      realWarm: vt.realWarm,
      realCool: vt.realCool || (p.tier === 'crystal' ? '#79B4DF' : '#88A89A'),
      realLight: vt.realLight || (p.tier === 'crystal' ? '#E4F1FA' : '#F2E7D8'),
      realVivid: vt.realVivid || (p.tier === 'crystal' ? '#5898C8' : '#C97D5E'),
      textures: cached?.textures || null,
      isBright: Boolean(cached?.isBright),
    });
  }

  if (amTextureCache.has(photoKey)) {
    applyChromaTokens(amTextureCache.get(photoKey));
    return;
  }

  // MW-112: Reuse already-loaded #backdropImg directly — ZERO redundant 2nd network request!
  if (bgImg && bgImg.getAttribute('data-loaded-key') === photoKey) {
    if (bgImg.complete && bgImg.naturalWidth > 0) {
      analyzeAndCacheHeroImage(bgImg, photoKey, p.id);
    }
    return;
  }

  if (!heroPhotoPromiseCache.has(photoKey)) {
    const pLoad = new Promise((resolve) => {
      const probe = new Image();
      probe.crossOrigin = 'anonymous';
      probe.onload = () => {
        analyzeAndCacheHeroImage(probe, photoKey, p.id);
        resolve();
      };
      probe.onerror = () => {
        heroPhotoPromiseCache.delete(photoKey);
        resolve();
      };
      probe.src = photoUrl;
    });
    heroPhotoPromiseCache.set(photoKey, pLoad);
  }
}

function amMeshHtml(phaseSec = 0) {
  const p = currentPerson();
  if (!p || p.tier === 'silver' || !p.mainPhotoUrl) return '';
  const degA = Math.round(((Math.abs(phaseSec) * 37) % 360));
  const degB = Math.round(((Math.abs(phaseSec) * 53 + 145) % 360));
  return `<div class="am-card-canvas" style="--am-deg-a:${degA}deg;--am-deg-b:${degB}deg" aria-hidden="true"><div class="am-art-layer am-art-base"></div><div class="am-art-layer am-art-eddy"></div><div class="am-art-veil"></div></div>`;
}

/* ============================================================================
   4. ANIMATED PHOTO-REACTIVE FLUID CUPID ORB (MW-114 SMART 0-FPS HIBERNATION)
   ============================================================================ */
let orbT = 0;
let orbSpeed = 1.0;
let lastOrbTs = 0;
let orbRafId = null;
const orbPalette = {
  cLight: '#F4E5CE',
  cWarm: '#DFAA74',
  cCool: '#88A89A',
  cVivid: '#C46E50',
  cDeep: '#222A24',
};

function syncOrbPaletteCache(t) {
  orbPalette.cLight = t.realLight || '#F4E5CE';
  orbPalette.cWarm = t.realWarm || '#DFAA74';
  orbPalette.cCool = t.realCool || '#88A89A';
  orbPalette.cVivid = t.realVivid || '#C46E50';
  orbPalette.cDeep = t.deepHex || '#222A24';
  // Always repaint both orb canvases immediately on person/tier switch so neon colors NEVER linger on Silver (MW-062)
  renderFluidOrbToCanvas(document.getElementById('dockCupidCanvas'), 42);
  renderFluidOrbToCanvas(document.getElementById('cupidHeadCanvas'), 32);
}

function renderFluidOrbToCanvas(canvas, size) {
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  if (canvas.width !== size * dpr) { canvas.width = size * dpr; canvas.height = size * dpr; }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  const p = currentPerson();
  const isSilver = Boolean(p && p.tier === 'silver');
  const isGoldNoPhoto = Boolean(p && p.tier === 'gold' && !p.mainPhotoUrl);
  const isCrystalNoPhoto = !p || (p.tier === 'crystal' && !p.mainPhotoUrl);
  const isCrystalPhoto = Boolean(p && p.tier === 'crystal' && p.mainPhotoUrl);

  let cLight = orbPalette.cLight;
  let cWarm = orbPalette.cWarm;
  let cVivid = orbPalette.cVivid;
  let cDeep = orbPalette.cDeep;

  if (isSilver) {
    // Strictly desaturated architectural silver-steel (ZERO neon glow!)
    cLight = '#E4ECF4';
    cWarm = '#849BB2';
    cVivid = '#4B637A';
    cDeep = '#1B2632';
  } else if (isGoldNoPhoto) {
    // Warm ivory-gold palette for photo-less Gold
    cLight = '#FAF5EE';
    cWarm = '#DFB072';
    cVivid = '#B97A3E';
    cDeep = '#352619';
  } else if (isCrystalNoPhoto) {
    cLight = '#EAF4FC';
    cWarm = '#79A9CF';
    cVivid = '#5A88B4';
    cDeep = '#243A50';
  } else if (isCrystalPhoto) {
    // Preserve cool crystal glass highlight on photo Crystal
    cLight = '#E6F4FC';
    cWarm = '#82BBE4';
    cVivid = orbPalette.cCool || '#558EBA';
    cDeep = '#162738';
  }

  ctx.clearRect(0, 0, size, size);
  ctx.save();
  ctx.beginPath(); ctx.arc(size / 2, size / 2, size / 2, 0, Math.PI * 2); ctx.clip();

  const baseG = ctx.createLinearGradient(0, 0, size, size);
  baseG.addColorStop(0, cDeep); baseG.addColorStop(0.58, cVivid); baseG.addColorStop(1, cDeep);
  ctx.fillStyle = baseG; ctx.fillRect(0, 0, size, size);

  const blobs = [
    { x: size * (0.5 + 0.25 * Math.cos(orbT * 1.1)), y: size * (0.5 + 0.23 * Math.sin(orbT * 0.9)), r: size * 0.44, c: cWarm },
    { x: size * (0.5 + 0.27 * Math.sin(orbT * 0.8 + 2.1)), y: size * (0.5 + 0.25 * Math.cos(orbT * 1.3)), r: size * 0.36, c: cLight },
    { x: size * (0.5 + 0.22 * Math.cos(-orbT * 1.2 + 4.0)), y: size * (0.5 + 0.26 * Math.sin(-orbT * 0.7)), r: size * 0.40, c: cVivid },
  ];
  blobs.forEach((b) => {
    const g = ctx.createRadialGradient(b.x, b.y, 1, b.x, b.y, b.r);
    g.addColorStop(0, b.c); g.addColorStop(1, 'rgba(0,0,0,0)');
    ctx.globalCompositeOperation = isSilver ? 'source-over' : 'screen';
    ctx.globalAlpha = isSilver ? 0.48 : 1;
    ctx.fillStyle = g;
    ctx.beginPath(); ctx.arc(b.x, b.y, b.r, 0, Math.PI * 2); ctx.fill();
  });
  ctx.globalAlpha = 1;

  ctx.globalCompositeOperation = 'source-over';
  const rim = ctx.createRadialGradient(size * 0.5, size * 0.5, size * 0.24, size * 0.5, size * 0.5, size * 0.52);
  rim.addColorStop(0, 'rgba(0,0,0,0)'); rim.addColorStop(0.75, 'rgba(8,10,14,0.16)'); rim.addColorStop(1, 'rgba(4,6,10,0.52)');
  ctx.fillStyle = rim; ctx.fillRect(0, 0, size, size);

  const spec = ctx.createRadialGradient(size * 0.30, size * 0.24, 1, size * 0.30, size * 0.24, size * 0.38);
  spec.addColorStop(0, isSilver ? 'rgba(255,255,255,0.44)' : 'rgba(255,255,255,0.72)');
  spec.addColorStop(0.45, isSilver ? 'rgba(255,255,255,0.10)' : 'rgba(255,255,255,0.16)');
  spec.addColorStop(1, 'rgba(255,255,255,0)');
  ctx.fillStyle = spec; ctx.fillRect(0, 0, size, size);
  ctx.restore();
}

function getVisibleOrbTarget() {
  if (typeof document === 'undefined' || document.hidden) return null;
  if (!currentPerson()) return null;
  const authOpen = Boolean(document.getElementById('authGateOverlay')?.classList.contains('is-open'));
  const lbOpen = Boolean(
    document.getElementById('lightboxOverlay')?.classList.contains('is-open')
    || document.getElementById('mwTicketModal')?.classList.contains('is-open'),
  );
  const voiceOpen = Boolean(document.getElementById('voiceArcStage')?.classList.contains('is-open'));
  const crisisOpen = Boolean(document.getElementById('crisisModalOverlay')?.classList.contains('is-open'));
  const stepUpOpen = Boolean(document.getElementById('stepUpOtpModal')?.classList.contains('is-open'));
  const confirmOpen = Boolean(document.getElementById('mwConfirmModal')?.classList.contains('is-open'));
  if (authOpen || lbOpen || voiceOpen || crisisOpen || stepUpOpen || confirmOpen) return null;
  const cupidOpen = Boolean(document.getElementById('cupidFullscreen')?.classList.contains('is-open'));
  if (cupidOpen) return 'cupid';
  const sheetOpen = Boolean(document.getElementById('sheetBackdrop')?.classList.contains('is-open'));
  const spotOpen = Boolean(document.getElementById('spotlightOverlay')?.classList.contains('is-open'));
  if (sheetOpen || spotOpen) return null;
  return 'dock';
}

function shouldAnimateOrbs() {
  if (state.reduceMotion) return false;
  try {
    if (window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches) return false;
  } catch (err) {
    logDebugError('shouldAnimateOrbs.matchMedia', err);
  }
  return Boolean(getVisibleOrbTarget());
}

function stopOrbAnimation() {
  if (orbRafId !== null) {
    clearTimeout(orbRafId);
    orbRafId = null;
  }
}

function syncOrbAnimationLifecycle({ paintStatic = false } = {}) {
  const target = getVisibleOrbTarget();
  if (!shouldAnimateOrbs()) {
    stopOrbAnimation();
    if (paintStatic && target) {
      if (target === 'cupid') renderFluidOrbToCanvas(document.getElementById('cupidHeadCanvas'), 32);
      else renderFluidOrbToCanvas(document.getElementById('dockCupidCanvas'), 42);
    }
    return;
  }
  if (orbRafId === null) {
    lastOrbTs = 0;
    orbRafId = setTimeout(animateOrbs, 16);
  }
}

function animateOrbs() {
  orbRafId = null;
  if (!shouldAnimateOrbs()) return;
  const target = getVisibleOrbTarget();
  if (!target) return;
  const speedTarget = state.cupidThinking ? 2.6 : 1.0;
  orbSpeed += (speedTarget - orbSpeed) * 0.16;
  orbT += 0.085 * orbSpeed;
  if (target === 'cupid') {
    renderFluidOrbToCanvas(document.getElementById('cupidHeadCanvas'), 32);
  } else {
    renderFluidOrbToCanvas(document.getElementById('dockCupidCanvas'), 42);
  }
  if (shouldAnimateOrbs()) {
    orbRafId = setTimeout(animateOrbs, state.cupidThinking ? 90 : 120);
  }
}

/* ============================================================================
   5. MAIN RENDER: EMPTY ONBOARDING vs. JOURNAL STAGE & 5-VESSEL FEED
   ============================================================================ */
function renderApp() {
  const p = currentPerson();
  const emptyStage = document.getElementById('emptyWelcomeStage');
  const portraitWin = document.getElementById('portraitWindow');
  const feedVp = document.getElementById('feedViewport');
  const dock = document.getElementById('glebTriDock');
  const pinWrap = document.getElementById('arrowPinWrap');

  if (!p) {
    emptyStage.classList.add('is-show');
    portraitWin.style.display = 'none';
    feedVp.innerHTML = '';
    dock.style.display = 'none';
    // MW-106: Collapse hidden arrow pin cleanly so search orb aligns right on zero-person Welcome
    pinWrap.style.display = 'none';
    pinWrap.style.visibility = 'hidden';
    syncChromaForPerson(null);
    syncOrbAnimationLifecycle({ paintStatic: false });
    return;
  }

  emptyStage.classList.remove('is-show');
  portraitWin.style.display = '';
  dock.style.display = '';
  pinWrap.style.display = '';
  pinWrap.style.visibility = 'visible';

  syncChromaForPerson(p);
  renderTriDockSeals();
  renderFeed();
  syncOrbAnimationLifecycle({ paintStatic: true });
}

function renderDirectoryBadge() {
  const badge = document.getElementById('dockInboxBadge');
  const dirBtn = document.getElementById('btnOpenDirectory');
  const unread = Math.max(Number(state.inboxCount || 0), Array.isArray(state.inboxItems) ? state.inboxItems.length : 0);
  if (badge) {
    if (unread > 0) {
      badge.textContent = unread > 99 ? '99+' : String(unread);
      badge.hidden = false;
      badge.classList.add('is-show');
    } else {
      badge.textContent = '';
      badge.hidden = true;
      badge.classList.remove('is-show');
    }
  }
  if (dirBtn) {
    dirBtn.setAttribute(
      'aria-label',
      unread > 0 ? `全部人物名册（${unread} 条待审核）` : '全部人物名册',
    );
  }
}

function renderTopAndMasthead() {
  const p = currentPerson();
  if (!p) {
    renderDirectoryBadge();
    return;
  }
  const isSilver = isSilverPerson(p);
  document.documentElement.setAttribute('data-scale', state.scale);
  document.getElementById('personNameTitle').textContent = p.name;
  document.getElementById('arrowPinImg').src = ARROW_PINS[p.tier] || ARROW_PINS.gold;
  const tierLabel = TIER_META[p.tier]?.label || '金箭';
  document.getElementById('arrowPinLabel').textContent = tierLabel;
  const arrowPinBtn = document.getElementById('btnArrowPin');
  if (arrowPinBtn) {
    arrowPinBtn.setAttribute('aria-label', `当前关系级别：${tierLabel}（轻点切换箭矢）`);
    arrowPinBtn.setAttribute('title', `当前：${TIER_META[p.tier]?.full || tierLabel}（轻点切换）`);
  }
  document.querySelectorAll('[data-tier-pick]').forEach((b) => {
    const active = b.dataset.tierPick === p.tier;
    b.classList.toggle('is-active', active);
    b.setAttribute('aria-checked', active ? 'true' : 'false');
  });
  document.querySelectorAll('.scale-tab').forEach((t) => {
    const active = t.dataset.scale === state.scale;
    t.classList.toggle('is-active', active);
    t.setAttribute('aria-selected', active ? 'true' : 'false');
    t.setAttribute('tabindex', active ? '0' : '-1');
  });

  // MW-129: Hide Silver global veil toggle in 月册 / 年轮 where it has no effect
  const rightBtn = document.getElementById('btnScaleRightAction');
  if (isSilver) {
    if (state.scale === 'folio') {
      rightBtn.hidden = false;
      const anyUnveiled = state.shieldGlobalOpen || p.records.some((r) => state.unveiledIds.has(r.id));
      rightBtn.textContent = anyUnveiled ? '收起全部留痕' : '展开全部留痕';
      rightBtn.setAttribute('aria-label', anyUnveiled ? '收起全部银盾留痕' : '展开全部银盾留痕');
    } else {
      rightBtn.hidden = true;
    }
  } else {
    rightBtn.hidden = false;
    rightBtn.textContent = `2026 · ${p.records.length} 页`;
    rightBtn.setAttribute('aria-label', `共 ${p.records.length} 页手帐，打开人物档案`);
  }

  const firstCare = (p.care_days && p.care_days[0]) || null;
  const ribBtn = document.getElementById('btnCareRibbon');
  const ribTxt = document.getElementById('careRibbonText');
  const ribEta = document.getElementById('careRibbonEta');
  if (ribBtn) {
    ribBtn.classList.toggle('is-expanded', Boolean(state.careRibbonExpanded));
    ribBtn.setAttribute('aria-expanded', state.careRibbonExpanded ? 'true' : 'false');
  }
  if (isSilver && isSilverPersonVeiled(p)) {
    if (firstCare) {
      ribTxt.textContent = '边界提醒 · 轻触档案查看';
      ribEta.textContent = firstCare.done ? '✓ 已记完' : `${firstCare.days_left} ›`;
    } else {
      ribTxt.textContent = '边界留痕已收起 · 轻触档案查看';
      ribEta.textContent = '档案 ›';
    }
  } else if (firstCare) {
    // MW-077: Display ACTUAL target event date (e.g. 农历腊月十五 / 1月22日) + separate lead chip ("提前7天提醒")
    const eventPrefix = firstCare.isLunar && firstCare.lunar_short
      ? `${firstCare.lunar_short}（${firstCare.date_label}）`
      : firstCare.date_label;
    const leadChipHtml = firstCare.lead_chip
      ? ` <span class="care-lead-chip">${escapeHtml(firstCare.lead_chip)}</span>`
      : '';
    ribTxt.innerHTML = `${escapeHtml(eventPrefix)} · ${escapeHtml(firstCare.title)}${leadChipHtml}`;
    ribEta.textContent = state.careRibbonExpanded
      ? '档案 ›'
      : (firstCare.done ? '✓ 已记完' : `${firstCare.days_left} ›`);
  } else if (p.contextSub || p.shortMemo) {
    const ribbonCopy = p.contextSub || p.shortMemo;
    ribTxt.textContent = state.careRibbonExpanded ? (p.shortMemo || ribbonCopy) : ribbonCopy.slice(0, 42);
    ribEta.textContent = '档案 ›';
  } else {
    ribTxt.textContent = `查看「${p.name}」人物档案与记挂`;
    ribEta.textContent = '查看 ›';
  }
  renderDirectoryBadge();
}

function renderTriDockSeals() {
  const strip = document.getElementById('dockSealsCluster');
  const featured = state.people.slice(0, 5);
  if (state.personId && !featured.some((x) => x.id === state.personId)) {
    const active = currentPerson();
    if (active) featured[Math.min(4, featured.length - 1)] = active;
  }
  strip.innerHTML = featured.map((p) => {
    const isSilver = isSilverPerson(p);
    const isCrystal = p.tier === 'crystal';
    const isGold = p.tier === 'gold';
    const isActive = p.id === state.personId;
    const imgUrl = !isSilver && p.mainPhotoUrl ? sanitizeImageUrl(p.mainPhotoUrl) : '';
    const cls = [
      'dock-seal-btn',
      isActive ? 'is-active' : '',
      isSilver ? 'is-silver-seal' : '',
      isCrystal && !imgUrl ? 'is-crystal-seal' : '',
      isGold && !imgUrl ? 'is-gold-seal' : '',
    ].filter(Boolean).join(' ');
    const tierLbl = TIER_META[p.tier]?.label || '';
    return `<button class="${cls}" data-dock-pid="${escapeHtml(p.id)}" type="button" aria-label="切换至${escapeHtml(p.name)}（${escapeHtml(tierLbl)}）" aria-current="${isActive ? 'page' : 'false'}" title="${escapeHtml(p.name)} · ${escapeHtml(tierLbl)}">
      ${imgUrl ? `<img src="${escapeHtml(imgUrl)}" alt="${escapeHtml(p.name)}" crossorigin="anonymous" />` : escapeHtml(p.initial || p.name.slice(0, 1))}
    </button>`;
  }).join('');
  strip.querySelectorAll('[data-dock-pid]').forEach((b) => {
    b.addEventListener('click', () => selectPerson(b.dataset.dockPid));
  });
  renderDirectoryBadge();
}

function formatClockSeconds(sec) {
  const s = Math.max(0, Math.floor(Number(sec) || 0));
  const m = Math.floor(s / 60);
  const r = s % 60;
  return `${m}:${String(r).padStart(2, '0')}`;
}

function buildVoiceBarsHtml(rec) {
  const heights = [36, 62, 48, 86, 70, 42, 94, 58, 76, 44, 88, 64, 50, 92, 68, 40, 82, 54, 72, 46, 84, 56, 38];
  const saved = state.voiceProgressById.get(rec.id);
  const prog = state.playingVoiceId === rec.id
    ? state.voiceProgress
    : (saved ? saved.progress : 0);
  const litCnt = Math.floor(Math.max(0, Math.min(1, prog)) * heights.length);
  return heights.map((h, i) => `<i class="${i < litCnt ? 'is-lit' : ''}" style="height:${h}%"></i>`).join('');
}

function reveilSilverRecord(p, recId) {
  if (!p || !recId) return;
  if (state.shieldGlobalOpen) {
    (p.records || []).forEach((r) => {
      if (r.id !== recId) state.unveiledIds.add(r.id);
    });
    state.shieldGlobalOpen = false;
  }
  state.unveiledIds.delete(recId);
  renderFeed();
}

function renderFolioFeed(vp, p) {
  const isSilver = p.tier === 'silver';
  const hasPhoto = !isSilver && Boolean(p.mainPhotoUrl);
  vp.classList.toggle('is-folio-wings', hasPhoto);

  // MW-081 & MW-111: Strict reverse-chronological materials (newest note ALWAYS at slot #1!)
  // + deduplicated facts (collapsing verbatim repeats of Care Ribbon / short cards / duplicate extracts)
  const recs = sortRecordsChronologically(p.records);
  const firstCareNorm = normalizeDedupText((p.care_days && p.care_days[0]?.title) || '');
  const shortRecNorms = recs
    .map((r) => normalizeDedupText(r.text || r.caption || (r.segments && r.segments.join('')) || ''))
    .filter((s) => s && s.length <= 54);
  const seenFactNorms = new Set();
  const facts = (p.facts || []).filter((f) => {
    if (f.faded) return false;
    const norm = normalizeDedupText(f.text);
    if (!norm) return false;
    if (seenFactNorms.has(norm)) return false;
    seenFactNorms.add(norm);
    if (firstCareNorm && (norm === firstCareNorm || (norm.length >= 6 && (firstCareNorm.includes(norm) || norm.includes(firstCareNorm))))) {
      return false;
    }
    if (shortRecNorms.some((rn) => rn === norm || (norm.length >= 8 && rn.includes(norm)))) {
      return false;
    }
    return true;
  });

  const items = [];
  recs.forEach((r) => items.push({ _kind: 'rec', data: r }));

  const factsExpanded = state.folioFactsExpandedByPerson.has(p.id);
  const visibleFacts = isSilver ? [] : (factsExpanded ? facts : facts.slice(0, 4));
  visibleFacts.forEach((f) => items.push({ _kind: 'fact', data: f, id: f.id }));

  const renderItemCard = (item, idx) => {
    const staggerCls = idx % 2 === 0 ? 'is-stagger-left' : 'is-stagger-right';
    const phase = -(idx * 5 + 1);

    if (item._kind === 'fact') {
      const f = item.data;
      const isTaboo = f.type === 'taboo' || f.polarity === 'negative';
      return `
        <article class="slip-shell kind-fact ${staggerCls}" data-open-dossier-fact="1" tabindex="0" role="button" aria-label="打开人物档案查看玉签：${escapeHtml(f.kind)}，${escapeHtml(f.text.slice(0, 40))}" style="cursor:pointer;">
          <div class="slip-inner">
            ${amMeshHtml(phase)}
            <div class="slip-body">
              <div class="fact-pill-kicker ${isTaboo ? 'is-taboo-kicker' : ''}">
                <span class="fact-pill-dot" aria-hidden="true"></span>
                <span>${escapeHtml(f.kind)}</span>
              </div>
              <div class="fact-pill-text">${escapeHtml(f.text)}</div>
            </div>
          </div>
        </article>
      `;
    }

    const rec = item.data;
    if (isSilver || rec.type === 'shield-log') {
      const veiled = isSilverRecordVeiled(p, rec.id);
      const bodyTxt = rec.text || rec.summary || (rec.segments && rec.segments.join('')) || rec.caption || '';
      const displayTxt = veiled ? '边界留痕已收起 · 长虹隐私玻璃保护中' : bodyTxt;
      return `
        <article class="slip-shell kind-silver" data-rec-id="${escapeHtml(rec.id)}">
          <div class="slip-inner">
            <div class="slip-body">
              <div class="fluted-veil-box ${veiled ? 'is-veiled' : ''}">
                <div class="fluted-raw-text">${escapeHtml(displayTxt)}</div>
                <div class="fluted-glass-overlay">
                  <span style="font-size:12px;color:#243445;font-weight:500;">边界留痕已收起</span>
                  <button class="fluted-unveil-btn" data-unveil-id="${escapeHtml(rec.id)}" type="button">查看原文</button>
                </div>
              </div>
              <div class="slip-foot">
                <div style="display:inline-flex;align-items:center;gap:6px;flex-wrap:wrap;">
                  <button class="slip-fav-btn ${rec.fav ? 'is-fav' : ''}" data-fav-id="${escapeHtml(rec.id)}" type="button" aria-label="${rec.fav ? '取消珍藏此留痕' : '珍藏此留痕'}" aria-pressed="${rec.fav ? 'true' : 'false'}">${rec.fav ? '★' : '☆'}</button>
                  ${!veiled ? `<button class="s-pill" data-copy-silver="${escapeHtml(rec.id)}" type="button" style="height:24px;font-size:11px;">复制留痕</button>` : ''}
                  ${!veiled ? `<button class="s-pill" data-reveil-id="${escapeHtml(rec.id)}" type="button" style="height:24px;font-size:11px;">收起留痕</button>` : ''}
                  <button class="slip-del-btn" data-del-mat="${escapeHtml(rec.id)}" type="button" aria-label="删除此条留痕">删除</button>
                </div>
                <span style="font-family:var(--font-mono);">${escapeHtml(rec.date)}</span>
              </div>
            </div>
          </div>
        </article>
      `;
    }

    if (rec.type === 'photo' && rec.img) {
      return `
        <article class="slip-shell kind-photo-ticket ${staggerCls}" data-rec-id="${escapeHtml(rec.id)}">
          ${buildPhotoTicketInnerHtml(rec)}
        </article>
      `;
    }

    if (rec.type === 'voice') {
      const playing = state.playingVoiceId === rec.id;
      const saved = state.voiceProgressById.get(rec.id);
      const prog = playing ? state.voiceProgress : (saved ? saved.progress : 0);
      const segs = rec.segments || [rec.text || ''];
      const fullTranscript = segs.join('');
      const isLongVoice = fullTranscript.length > 72;
      const isExpandedVoice = state.expandedRecordIds.has(rec.id) || playing;
      const activeSegIdx = prog > 0 && (playing || prog < 1)
        ? Math.min(segs.length - 1, Math.floor(prog * segs.length))
        : -1;
      const totalSec = Math.max(1, Number(rec.duration || 16));
      const curSec = saved ? saved.currentTime : Math.round(prog * totalSec);
      const durText = prog > 0 ? `${formatClockSeconds(curSec)} / ${formatClockSeconds(totalSec)}` : formatClockSeconds(totalSec);
      return `
        <article class="slip-shell kind-voice ${staggerCls}" data-rec-id="${escapeHtml(rec.id)}" data-voice-card="1">
          <div class="slip-inner">
            ${amMeshHtml(phase)}
            <div class="slip-body">
              <div class="chat-head-row">
                <span class="chat-tag-pill">● ${escapeHtml(rec.date)} · ${rec.hasAudio ? '语音声囊' : '语音转写'}</span>
                <div style="display:inline-flex;align-items:center;gap:6px;">
                  ${!rec.hasAudio ? '<span class="voice-mode-badge">仅文字转写</span>' : ''}
                  <button class="slip-fav-btn ${rec.fav ? 'is-fav' : ''}" data-fav-id="${escapeHtml(rec.id)}" type="button" aria-label="${rec.fav ? '取消珍藏此语音' : '珍藏此语音'}" aria-pressed="${rec.fav ? 'true' : 'false'}">${rec.fav ? '★' : '☆'}</button>
                  <button class="slip-del-btn" data-del-mat="${escapeHtml(rec.id)}" type="button" aria-label="删除此条语音">删除</button>
                </div>
              </div>
              <div class="voice-transcript ${isLongVoice && !isExpandedVoice ? 'is-clamped' : ''}">
                ${segs.map((sg, si) => `<span class="voice-seg ${si === activeSegIdx ? 'is-spoken' : ''}">${escapeHtml(sg)}</span>`).join('')}
              </div>
              ${isLongVoice ? `<button class="transcript-expand-btn" data-toggle-expand="${escapeHtml(rec.id)}" type="button" aria-expanded="${isExpandedVoice ? 'true' : 'false'}">${isExpandedVoice ? '收起全文 ▴' : '展开全文 ▾'}</button>` : ''}
              <div class="voice-bar-row">
                <button class="voice-play-orb ${playing ? 'is-playing' : ''}" data-play-voice="${escapeHtml(rec.id)}" type="button" aria-label="${playing ? '暂停' : (rec.hasAudio ? '播放语音' : '逐句预览')}">${playing ? '❚❚' : '▶'}</button>
                <div class="voice-bars" aria-hidden="true">${buildVoiceBarsHtml(rec)}</div>
                <span class="voice-dur">${escapeHtml(durText)}</span>
              </div>
            </div>
          </div>
        </article>
      `;
    }

    if (rec.type === 'chat') {
      const msgs = (rec.messages || []).slice(0, 6);
      return `
        <article class="slip-shell kind-chat ${staggerCls}" data-rec-id="${escapeHtml(rec.id)}">
          <div class="slip-inner">
            ${amMeshHtml(phase)}
            <div class="slip-body">
              <div class="chat-head-row">
                <span class="chat-tag-pill">● ${escapeHtml(rec.date)} · 微信归档</span>
                <div style="display:inline-flex;align-items:center;gap:6px;">
                  <button class="slip-fav-btn ${rec.fav ? 'is-fav' : ''}" data-fav-id="${escapeHtml(rec.id)}" type="button" aria-label="${rec.fav ? '取消珍藏此微信记录' : '珍藏此微信记录'}" aria-pressed="${rec.fav ? 'true' : 'false'}">${rec.fav ? '★' : '☆'}</button>
                  <button class="slip-del-btn" data-del-mat="${escapeHtml(rec.id)}" type="button" aria-label="删除此条微信记录">删除</button>
                </div>
              </div>
              <div style="font-family:var(--font-serif);font-size:15px;font-weight:600;letter-spacing:0.02em;">${escapeHtml(rec.card_title || rec.tag)}</div>
              ${rec.summary ? `<div class="chat-takeaway">${escapeHtml(rec.summary)}</div>` : ''}
              ${msgs.length ? `
                <div class="chat-exchange">
                  ${msgs.map((m) => {
                    const isMe = m.from === '我' || m.sender === 'me' || m.sender === '我' || m.side === 'me' || m.is_target === false;
                    const spk = isMe ? '我' : (m.from || m.sender || p.name);
                    return `<div class="chat-msg-row ${isMe ? 'is-me' : ''}"><span class="chat-speaker">${escapeHtml(spk)}</span><span>${escapeHtml(m.text)}</span></div>`;
                  }).join('')}
                </div>
              ` : `<div class="voice-transcript">${escapeHtml(rec.text)}</div>`}
            </div>
          </div>
        </article>
      `;
    }

    if (rec.type === 'draft') {
      return `
        <article class="slip-shell kind-draft ${staggerCls}" data-rec-id="${escapeHtml(rec.id)}">
          <div class="slip-inner">
            ${amMeshHtml(phase)}
            <div class="slip-body">
              <div class="voice-transcript">${escapeHtml(rec.text)}</div>
              <button class="draft-pencil-hint" data-open-wheel="${escapeHtml(rec.id)}" type="button">
                <span>${escapeHtml(rec.lunar_hint || '待核对日期 ✎ · 轻点选择')}</span>
              </button>
              <div class="slip-foot">
                <div style="display:inline-flex;align-items:center;gap:6px;">
                  <button class="slip-fav-btn ${rec.fav ? 'is-fav' : ''}" data-fav-id="${escapeHtml(rec.id)}" type="button" aria-label="${rec.fav ? '取消珍藏此草稿' : '珍藏此草稿'}" aria-pressed="${rec.fav ? 'true' : 'false'}">${rec.fav ? '★' : '☆'}</button>
                  <button class="slip-del-btn" data-del-mat="${escapeHtml(rec.id)}" type="button" aria-label="删除此条草稿">删除</button>
                </div>
                <span style="font-family:var(--font-mono);">${escapeHtml(rec.date)}</span>
              </div>
            </div>
          </div>
        </article>
      `;
    }

    const noteTxt = String(rec.text || rec.summary || '');
    const isLongNote = noteTxt.length > 96;
    const isExpandedNote = state.expandedRecordIds.has(rec.id);
    return `
      <article class="slip-shell kind-note ${staggerCls}" data-rec-id="${escapeHtml(rec.id)}">
        <div class="slip-inner">
          ${amMeshHtml(phase)}
          <div class="slip-body">
            ${rec.card_title && normalizeDedupText(rec.card_title) !== normalizeDedupText(noteTxt) ? `<div style="font-family:var(--font-serif);font-size:15px;font-weight:600;">${escapeHtml(rec.card_title)}</div>` : ''}
            <div class="voice-transcript ${isLongNote && !isExpandedNote ? 'is-clamped' : ''}">${escapeHtml(noteTxt)}</div>
            ${isLongNote ? `<button class="transcript-expand-btn" data-toggle-expand="${escapeHtml(rec.id)}" type="button" aria-expanded="${isExpandedNote ? 'true' : 'false'}">${isExpandedNote ? '收起全文 ▴' : '展开全文 ▾'}</button>` : ''}
            <div class="slip-foot">
              <div style="display:inline-flex;align-items:center;gap:6px;">
                <button class="slip-fav-btn ${rec.fav ? 'is-fav' : ''}" data-fav-id="${escapeHtml(rec.id)}" type="button" aria-label="${rec.fav ? '取消珍藏此记录' : '珍藏此记录'}" aria-pressed="${rec.fav ? 'true' : 'false'}">${rec.fav ? '★' : '☆'}</button>
                <button class="slip-del-btn" data-del-mat="${escapeHtml(rec.id)}" type="button" aria-label="删除此条记录">删除</button>
              </div>
              <span style="font-family:var(--font-mono);">${escapeHtml(rec.date)}</span>
            </div>
          </div>
        </div>
      </article>
    `;
  };

  const factsToggleHtml = !isSilver && facts.length > 4
    ? `<button class="folio-facts-toggle-btn is-stagger-left" id="btnToggleFolioFacts" type="button" aria-expanded="${factsExpanded ? 'true' : 'false'}">
         <span>${factsExpanded ? `收起部分玉签（共 ${facts.length} 条）▴` : `展开全部 ${facts.length} 条玉签 ▾`}</span>
       </button>`
    : '';

  // MW-076: Align Home whisper banner with ALL canonical backend InboxItemKind enums
  const PENDING_INBOX_KINDS = new Set([
    'person_disambiguation',
    'new_person_confirm',
    'provisional_person',
    'fact_confirm',
    'fact_conflict',
    'venting_hold',
  ]);
  const openInboxList = (state.inboxItems || []).filter((it) => PENDING_INBOX_KINDS.has(it.kind));
  const pendingPrimary = openInboxList.find((it) => it.kind !== 'venting_hold') || openInboxList[0] || null;
  const unreadInboxTotal = Math.max(Number(state.inboxCount || 0), openInboxList.length);
  let whisperText = '';
  if (pendingPrimary) {
    const countSuffix = unreadInboxTotal > 1 ? `（共 ${unreadInboxTotal} 条待处理）` : '';
    if (pendingPrimary.kind === 'person_disambiguation') {
      whisperText = `同名消歧待确认「${escapeHtml(pendingPrimary.mention || pendingPrimary.personName || '人物')}」${countSuffix} · 轻点归属`;
    } else if (pendingPrimary.kind === 'fact_confirm' || pendingPrimary.kind === 'fact_conflict') {
      whisperText = `待确认档案更新「${escapeHtml(pendingPrimary.personName || pendingPrimary.mention || '档案')}」${countSuffix} · 轻点核对`;
    } else if (pendingPrimary.kind === 'venting_hold') {
      const remLabel = formatCoolingRemaining(pendingPrimary.expiresAt, pendingPrimary.createdAt);
      whisperText = `72h 冷静区暂存 ${openInboxList.length} 条（${escapeHtml(remLabel)}）· 轻点查看`;
    } else {
      whisperText = `发现待确认新人物「${escapeHtml(pendingPrimary.mention || '新人物')}」${countSuffix} · 轻点归属`;
    }
  } else if (unreadInboxTotal > 0) {
    whisperText = `收件箱有 ${unreadInboxTotal} 条待审核记录 · 轻点前往名册处理`;
  }
  const whisperHtml = whisperText
    ? `<button class="question-whisper-btn" id="btnQuestionEntry" type="button" aria-label="打开人物名册处理待审核收件箱">
         <span>● ${whisperText}</span>
         <span aria-hidden="true">›</span>
       </button>`
    : '';

  if (!items.length) {
    vp.innerHTML = `
      <article class="slip-shell kind-note">
        <div class="slip-inner">
          ${isSilver ? '' : amMeshHtml(-1)}
          <div class="slip-body" style="text-align:center;padding:24px 16px;">
            <div class="voice-transcript">「${escapeHtml(p.name)}」的手帐页刚刚翻开，轻点底栏「＋」或麦克风记下第一笔吧。</div>
          </div>
        </div>
      </article>
    ` + whisperHtml;
  } else {
    vp.innerHTML = items.map((it, i) => renderItemCard(it, i)).join('') + factsToggleHtml + whisperHtml;
  }

  hydrateTicketCardsInContainer(vp, p);

  vp.querySelectorAll('[data-open-ticket], [data-open-lb]').forEach((el) => {
    const recId = el.dataset.openTicket || el.dataset.openLb;
    const activateTicket = (e) => {
      if (e?.target?.closest?.('[data-quick-bg-mat]') || e?.target?.closest?.('[data-fav-id]') || e?.target?.closest?.('[data-del-mat]')) return;
      openTicketModalById(recId);
    };
    el.addEventListener('click', activateTicket);
    makeKeyboardActivatable(el, activateTicket);
  });
  vp.querySelectorAll('[data-quick-bg-mat]').forEach((el) => el.addEventListener('click', (e) => {
    e.stopPropagation();
    promoteMaterialToBackground(p, el.dataset.quickBgMat);
  }));
  vp.querySelectorAll('[data-open-dossier-fact]').forEach((el) => {
    el.addEventListener('click', openDossierSheet);
    makeKeyboardActivatable(el, openDossierSheet);
  });
  vp.querySelectorAll('[data-play-voice]').forEach((el) => el.addEventListener('click', () => toggleVoicePlay(el.dataset.playVoice)));
  vp.querySelectorAll('[data-toggle-expand]').forEach((btn) => btn.addEventListener('click', (e) => {
    e.stopPropagation();
    const rid = btn.dataset.toggleExpand;
    if (state.expandedRecordIds.has(rid)) state.expandedRecordIds.delete(rid);
    else state.expandedRecordIds.add(rid);
    renderFeed();
  }));
  vp.querySelectorAll('[data-fav-id]').forEach((el) => el.addEventListener('click', (e) => {
    e.stopPropagation();
    toggleMaterialFavorite(p, el.dataset.favId);
  }));
  vp.querySelectorAll('[data-del-mat]').forEach((el) => el.addEventListener('click', (e) => {
    e.stopPropagation();
    confirmAndDeleteMaterial(p, el.dataset.delMat);
  }));
  vp.querySelectorAll('[data-unveil-id]').forEach((el) => el.addEventListener('click', () => {
    state.unveiledIds.add(el.dataset.unveilId);
    renderFeed();
  }));
  vp.querySelectorAll('[data-reveil-id]').forEach((el) => el.addEventListener('click', () => {
    reveilSilverRecord(p, el.dataset.reveilId);
  }));
  vp.querySelectorAll('[data-copy-silver]').forEach((el) => el.addEventListener('click', async () => {
    const targetRec = p.records.find((r) => r.id === el.dataset.copySilver);
    if (!targetRec) return;
    const rawTxt = targetRec.text || targetRec.summary || (targetRec.segments && targetRec.segments.join('')) || targetRec.caption || '';
    const res = await copyToClipboard(rawTxt, { localOnly: true, ttlSeconds: 300 });
    if (res?.ok) {
      triggerHaptic('selection');
      showToast(res.localOnly ? '✓ 已复制（仅本机隐私剪贴板 · 5 分钟自动过期）' : '✓ 已复制留痕原文');
    } else {
      showToast('当前环境暂不支持复制');
    }
  }));
  vp.querySelectorAll('[data-open-wheel]').forEach((el) => el.addEventListener('click', () => openDateWheelSheet(el.dataset.openWheel)));
  const toggleFactsBtn = vp.querySelector('#btnToggleFolioFacts');
  if (toggleFactsBtn) {
    toggleFactsBtn.addEventListener('click', () => {
      if (state.folioFactsExpandedByPerson.has(p.id)) state.folioFactsExpandedByPerson.delete(p.id);
      else state.folioFactsExpandedByPerson.add(p.id);
      renderFeed();
    });
  }
  const qe = vp.querySelector('#btnQuestionEntry');
  if (qe) {
    qe.addEventListener('click', () => {
      openDirectorySheet(false);
      setTimeout(() => {
        document.getElementById('dirInboxAnchor')?.scrollIntoView({ behavior: state.reduceMotion ? 'instant' : 'smooth', block: 'start' });
      }, 80);
    });
  }
}

function renderSeasonFeed(vp, p) {
  vp.classList.remove('is-folio-wings');
  const isSilver = isSilverPerson(p);
  const recs = sortRecordsChronologically(p.records);

  // MW-082: Warm empty-state card when a person has 0 records (never a blank void!)
  if (!recs.length) {
    vp.innerHTML = `
      <article class="slip-shell kind-note season-empty-card">
        <div class="slip-inner">
          ${isSilver ? '' : amMeshHtml(-2)}
          <div class="slip-body" style="text-align:center;padding:28px 18px;gap:10px;">
            <div style="font-family:var(--font-serif);font-size:15.5px;font-weight:600;">「${escapeHtml(p.name)}」的月册尚在留白</div>
            <div style="font-size:12.5px;opacity:0.74;line-height:1.6;">记下第一段文字、语音、微信对话或生活留影，心络会按月份为你装订成册。</div>
            <button class="s-pill is-active" id="btnSeasonEmptyCapture" type="button" style="align-self:center;margin-top:4px;">＋ 记下第一笔</button>
          </div>
        </div>
      </article>
    `;
    vp.querySelector('#btnSeasonEmptyCapture')?.addEventListener('click', () => openCaptureSheet());
    return;
  }

  // MW-082: Group Season cards under clear reverse-chronological Month headings ("2026年12月", "2026年11月", ...)
  const monthGroups = [];
  const groupByKey = new Map();
  recs.forEach((rec) => {
    const grp = getRecordMonthGroup(rec);
    if (!groupByKey.has(grp.key)) {
      const bucket = { key: grp.key, label: grp.label, records: [] };
      groupByKey.set(grp.key, bucket);
      monthGroups.push(bucket);
    }
    groupByKey.get(grp.key).records.push(rec);
  });

  let featDone = false;
  let globalIdx = 0;
  vp.innerHTML = monthGroups.map((grp) => {
    const tilesHtml = grp.records.map((rec) => {
      const idx = globalIdx;
      globalIdx += 1;
      const isPhoto = !isSilver && rec.type === 'photo' && rec.img;
      const isFeat = isPhoto && !featDone;
      if (isFeat) featDone = true;
      const txt = rec.caption || (rec.segments && rec.segments.join('')) || rec.summary || rec.text || '';
      if (isPhoto) {
        return `
          <div class="slip-shell season-tile-shell kind-photo-ticket ${isFeat ? 'is-featured' : ''}" data-s-open="${escapeHtml(rec.id)}" data-s-photo="1">
            ${buildPhotoTicketInnerHtml(rec, { compact: !isFeat })}
          </div>
        `;
      }
      if (isSilver || rec.type === 'shield-log') {
        const veiled = isSilverRecordVeiled(p, rec.id);
        if (veiled) {
          return `
            <div class="slip-shell season-tile-shell kind-silver" data-s-open="${escapeHtml(rec.id)}" tabindex="0" role="button" aria-label="${escapeHtml(rec.date)} 银盾边界留痕（已收起），定位原件">
              <div class="slip-inner season-tile">
                <div class="slip-body" style="height:100%;justify-content:space-between;gap:8px;">
                  <span style="font-size:11px;opacity:0.84;font-family:var(--font-mono);">${escapeHtml(rec.date)} · 银盾留痕</span>
                  <div class="fluted-veil-box is-veiled is-compact">
                    <div class="fluted-raw-text">边界留痕已收起</div>
                    <div class="fluted-glass-overlay">
                      <span style="font-size:11.5px;color:#243445;font-weight:500;">边界留痕已收起</span>
                      <button class="fluted-unveil-btn" data-unveil-season="${escapeHtml(rec.id)}" type="button">查看</button>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          `;
        }
        return `
          <div class="slip-shell season-tile-shell kind-silver" data-s-open="${escapeHtml(rec.id)}" tabindex="0" role="button" aria-label="${escapeHtml(rec.date)} 边界留痕：${escapeHtml(txt.slice(0, 36))}">
            <div class="slip-inner season-tile">
              <div class="slip-body" style="height:100%;justify-content:space-between;">
                <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;">
                  <span style="font-size:11px;opacity:0.84;font-family:var(--font-mono);">${escapeHtml(rec.date)} · 边界留痕</span>
                  <button class="s-pill" data-reveil-season="${escapeHtml(rec.id)}" type="button" style="height:22px;font-size:10.5px;">收起</button>
                </div>
                <div style="font-family:var(--font-serif);font-size:13px;line-height:1.52;">${escapeHtml(txt.slice(0, 48))}</div>
              </div>
            </div>
          </div>
        `;
      }
      return `
        <div class="slip-shell season-tile-shell kind-${rec.type === 'voice' ? 'voice' : 'chat'}" data-s-open="${escapeHtml(rec.id)}" tabindex="0" role="button" aria-label="${escapeHtml(rec.date)} ${escapeHtml(rec.tag || '手帐')}：${escapeHtml(txt.slice(0, 36))}">
          <div class="slip-inner season-tile">
            ${amMeshHtml(-(idx * 3 + 2))}
            <div class="slip-body" style="height:100%;justify-content:space-between;">
              <span style="font-size:11px;opacity:0.84;font-family:var(--font-mono);">${escapeHtml(rec.date)} · ${escapeHtml(rec.tag || '手帐')}</span>
              <div style="font-family:var(--font-serif);font-size:13px;line-height:1.52;">${escapeHtml(txt.slice(0, 48))}</div>
            </div>
          </div>
        </div>
      `;
    }).join('');

    return `
      <section class="season-month-group" data-season-month="${escapeHtml(grp.key)}" aria-label="${escapeHtml(grp.label)}">
        <h3 class="season-month-heading">
          <span>${escapeHtml(grp.label)}</span>
          <span class="season-month-count">${grp.records.length} 条</span>
        </h3>
        <div class="season-grid">${tilesHtml}</div>
      </section>
    `;
  }).join('');

  hydrateTicketCardsInContainer(vp, p);

  vp.querySelectorAll('[data-unveil-season]').forEach((btn) => {
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      state.unveiledIds.add(btn.dataset.unveilSeason);
      renderFeed();
    });
  });
  vp.querySelectorAll('[data-reveil-season]').forEach((btn) => {
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      reveilSilverRecord(p, btn.dataset.reveilSeason);
    });
  });
  vp.querySelectorAll('[data-s-open]').forEach((el) => {
    if (el.dataset.sPhoto) {
      const ticketEl = el.querySelector('[data-open-ticket]') || el;
      const openTicket = () => openTicketModalById(el.dataset.sOpen);
      ticketEl.addEventListener('click', openTicket);
      makeKeyboardActivatable(ticketEl, openTicket);
      return;
    }
    const activateTile = (e) => {
      if (e?.target?.closest?.('[data-unveil-season]') || e?.target?.closest?.('[data-reveil-season]')) return;
      jumpToRecord(el.dataset.sOpen);
    };
    el.addEventListener('click', activateTile);
    makeKeyboardActivatable(el, activateTile);
  });
}

function renderRingsFeed(vp, p) {
  vp.classList.remove('is-folio-wings');
  const isSilver = isSilverPerson(p);
  const list = sortRecordsChronologically(p.records);
  if (!list.length) {
    vp.innerHTML = `
      <article class="slip-shell kind-note season-empty-card">
        <div class="slip-inner">
          ${isSilver ? '' : amMeshHtml(-4)}
          <div class="slip-body" style="text-align:center;padding:28px 18px;gap:8px;">
            <div style="font-family:var(--font-serif);font-size:15px;font-weight:600;">暂无光阴年轮节点</div>
            <div style="font-size:12.5px;opacity:0.78;">添加任意手帐记录后，光阴星盘将为你刻下每一道年轮。</div>
          </div>
        </div>
      </article>
    `;
    return;
  }
  if (!state.selectedRingId || !list.some((r) => r.id === state.selectedRingId)) state.selectedRingId = list[0].id;
  const selIdx = Math.max(0, list.findIndex((r) => r.id === state.selectedRingId));
  const sel = list[selIdx];
  const cx = 200, cy = 200, radii = { 1: 66, 2: 108, 3: 148 };

  const ticks = Array.from({ length: 60 }, (_, i) => {
    const a = (i * 6 - 90) * Math.PI / 180;
    const major = i % 5 === 0;
    const r1 = major ? 164 : 169, r2 = 176;
    return `<line x1="${(cx + Math.cos(a) * r1).toFixed(1)}" y1="${(cy + Math.sin(a) * r1).toFixed(1)}" x2="${(cx + Math.cos(a) * r2).toFixed(1)}" y2="${(cy + Math.sin(a) * r2).toFixed(1)}" stroke="currentColor" stroke-width="${major ? 1.35 : 0.75}" opacity="${major ? 0.54 : 0.28}"/>`;
  }).join('');

  // MW-117: Distribute nodes evenly across concentric rings + resolve SVG date-label collisions cleanly
  const ringBuckets = { 1: [], 2: [], 3: [] };
  list.forEach((rec, idx) => {
    const rk = radii[rec.ring] ? rec.ring : ((idx % 3) + 1);
    ringBuckets[rk].push(rec.id);
  });
  const ringOffsets = { 1: 24, 2: 68, 3: 112 };

  const placedLabels = [];
  const nodes = list.map((rec, idx) => {
    const rk = radii[rec.ring] ? rec.ring : ((idx % 3) + 1);
    const r = radii[rk];
    const bucket = ringBuckets[rk];
    const bIdx = Math.max(0, bucket.indexOf(rec.id));
    const deg = (ringOffsets[rk] + (bIdx * 360) / Math.max(bucket.length, 1)) % 360;
    const rad = (deg - 90) * Math.PI / 180;
    const x = cx + Math.cos(rad) * r;
    const y = cy + Math.sin(rad) * r;
    const isSel = rec.id === sel.id;
    const fill = isSilver ? '#4F6D88' : 'var(--real-warm, #E6BE86)';

    // Compute collision-free label placement clamped strictly inside viewBox 0..400
    const rightSide = x >= cx;
    const anchor = rightSide ? 'start' : 'end';
    let lx = Math.max(58, Math.min(342, x + (rightSide ? 13 : -13)));
    let ly = Math.max(20, Math.min(384, y + 5));
    const labelW = 54;
    const labelH = 18;
    const boxLeft = (px) => (anchor === 'start' ? px : px - labelW);
    for (let step = 0; step < 8; step += 1) {
      const bl = boxLeft(lx);
      const collides = placedLabels.some((pb) => (
        Math.abs(ly - pb.y) < labelH && bl < pb.right && (bl + labelW) > pb.left
      ));
      if (!collides) break;
      const dir = (ly >= cy ? 1 : -1) * (step % 2 === 0 ? 1 : -1);
      ly = Math.max(20, Math.min(384, ly + dir * 18));
      lx = Math.max(58, Math.min(342, lx + (rightSide ? 3 : -3)));
    }
    placedLabels.push({ left: boxLeft(lx), right: boxLeft(lx) + labelW, y: ly });

    return `
      <g class="rings-node" data-ring-id="${escapeHtml(rec.id)}" tabindex="0" role="button" aria-pressed="${isSel ? 'true' : 'false'}" aria-label="光阴年轮节点：${escapeHtml(rec.date)} ${escapeHtml(isSilver ? '银盾留痕' : (rec.tag || '手帐'))}" style="cursor:pointer;">
        <circle class="rings-node-hit" cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="29" fill="transparent"/>
        ${isSel ? `<line x1="${cx}" y1="${cy}" x2="${x.toFixed(1)}" y2="${y.toFixed(1)}" stroke="${fill}" stroke-width="1.2" stroke-dasharray="3 4" opacity="0.82"/>` : ''}
        <circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="${isSel ? 15 : 10}" fill="${fill}" opacity="${isSel ? 0.28 : 0.12}"/>
        <circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="${isSel ? 6.8 : 4.8}" fill="${fill}" stroke="rgba(14,16,20,0.78)" stroke-width="1.6"/>
        <text x="${lx.toFixed(1)}" y="${ly.toFixed(1)}" text-anchor="${anchor}" fill="currentColor" font-size="14" font-weight="${isSel ? 700 : 600}" font-family="var(--font-mono)" opacity="${isSel ? 1 : 0.92}">${escapeHtml(rec.date)}</text>
      </g>
    `;
  }).join('');

  const bodyTxt = sel.caption || (sel.segments && sel.segments.join('')) || sel.summary || sel.text || '';
  const ringVeiled = isSilverRecordVeiled(p, sel.id);
  const safeSelImg = !isSilver && sel.type === 'photo' && sel.img ? sanitizeImageUrl(sel.img) : '';
  vp.innerHTML = `
    <article class="slip-shell kind-chat kind-rings-wide">
      <div class="slip-inner">
        ${isSilver ? '' : amMeshHtml(-4)}
        <div class="slip-body rings-card-body">
          <svg class="rings-svg" viewBox="0 0 400 400" role="img" aria-label="光阴年轮星盘">
            ${ticks}
            <circle cx="${cx}" cy="${cy}" r="148" fill="none" stroke="currentColor" stroke-width="1.1" stroke-dasharray="4 5" opacity="0.46"/>
            <circle cx="${cx}" cy="${cy}" r="108" fill="none" stroke="currentColor" stroke-width="1.1" opacity="0.44"/>
            <circle cx="${cx}" cy="${cy}" r="66"  fill="none" stroke="currentColor" stroke-width="1.2" opacity="0.52"/>
            <circle cx="${cx}" cy="${cy}" r="30"  fill="rgba(255,255,255,0.12)" stroke="currentColor" stroke-width="1.1" opacity="0.62"/>
            <text x="${cx}" y="${cy + 6}" text-anchor="middle" fill="currentColor" font-family="var(--font-serif)" font-size="18">${escapeHtml(p.initial || p.name.slice(0, 1))}</text>
            ${nodes}
          </svg>
          <div class="rings-inspector">
            <div class="s-label"><span>${escapeHtml(sel.date)} · ${escapeHtml(isSilver ? '银盾留痕' : (sel.tag || '手帐'))}</span><span>${selIdx + 1} / ${list.length}</span></div>
            ${safeSelImg ? `<img class="rings-thumb" src="${escapeHtml(safeSelImg)}" alt="" />` : ''}
            ${ringVeiled ? `
              <div class="fluted-veil-box is-veiled is-compact">
                <div class="fluted-raw-text">边界留痕已收起 · 长虹隐私玻璃保护中</div>
                <div class="fluted-glass-overlay">
                  <span style="font-size:12px;color:#243445;font-weight:500;">边界留痕已收起</span>
                  <button class="fluted-unveil-btn" data-unveil-ring="${escapeHtml(sel.id)}" type="button">查看原文</button>
                </div>
              </div>
            ` : `
              <div class="voice-transcript">${escapeHtml(bodyTxt)}</div>
              ${isSilver ? `<button class="s-pill" data-reveil-ring="${escapeHtml(sel.id)}" type="button" style="width:fit-content;height:26px;font-size:11px;">收起本条留痕</button>` : ''}
            `}
            <div style="display:flex;gap:8px;margin-top:4px;">
              <button class="s-btn-primary" id="btnRingOpen" type="button" style="height:34px;font-size:12px;">${safeSelImg ? '翻转票根 ↗' : '定位原件 ↗'}</button>
              <button class="s-btn-ghost" id="btnRingPrev" type="button" style="height:34px;font-size:12px;">← 上一刻</button>
              <button class="s-btn-ghost" id="btnRingNext" type="button" style="height:34px;font-size:12px;">下一刻 →</button>
            </div>
          </div>
        </div>
      </div>
    </article>
  `;
  vp.querySelectorAll('[data-ring-id]').forEach((g) => {
    const pickRing = (refocus) => {
      const targetId = g.dataset.ringId;
      state.selectedRingId = targetId;
      renderFeed();
      if (refocus) {
        const nextNode = document.querySelector(`[data-ring-id="${CSS.escape ? CSS.escape(targetId) : targetId}"]`);
        nextNode?.focus?.();
      }
    };
    g.addEventListener('click', () => pickRing(false));
    makeKeyboardActivatable(g, () => pickRing(true));
  });
  const unveilRingBtn = vp.querySelector('[data-unveil-ring]');
  if (unveilRingBtn) {
    unveilRingBtn.addEventListener('click', () => {
      state.unveiledIds.add(unveilRingBtn.dataset.unveilRing);
      renderFeed();
    });
  }
  const reveilRingBtn = vp.querySelector('[data-reveil-ring]');
  if (reveilRingBtn) {
    reveilRingBtn.addEventListener('click', () => {
      reveilSilverRecord(p, reveilRingBtn.dataset.reveilRing);
    });
  }
  vp.querySelector('#btnRingOpen').addEventListener('click', () => {
    if (safeSelImg) openLightboxById(sel.id);
    else jumpToRecord(sel.id);
  });
  vp.querySelector('#btnRingPrev').addEventListener('click', () => { state.selectedRingId = list[(selIdx - 1 + list.length) % list.length].id; renderFeed(); });
  vp.querySelector('#btnRingNext').addEventListener('click', () => { state.selectedRingId = list[(selIdx + 1) % list.length].id; renderFeed(); });
}

function renderFeed() {
  const vp = document.getElementById('feedViewport');
  const p = currentPerson();
  if (!p) return;
  renderTopAndMasthead();
  if (state.scale === 'folio') renderFolioFeed(vp, p);
  else if (state.scale === 'season') renderSeasonFeed(vp, p);
  else renderRingsFeed(vp, p);
}

let voiceAudioEl = null;
let voiceAudioWired = false;

function getVoiceAudioEl() {
  if (!voiceAudioEl) {
    voiceAudioEl = document.getElementById('mwVoicePlayer') || new Audio();
  }
  if (!voiceAudioWired && voiceAudioEl) {
    voiceAudioWired = true;
    voiceAudioEl.addEventListener('timeupdate', () => {
      const recId = state.playingVoiceId;
      if (!recId) return;
      const rec = findVoiceRecordById(recId);
      if (!rec || !rec.hasAudio) return;
      const total = Number.isFinite(voiceAudioEl.duration) && voiceAudioEl.duration > 0
        ? voiceAudioEl.duration
        : Math.max(1, Number(rec.duration || 16));
      const cur = Math.max(0, voiceAudioEl.currentTime || 0);
      const prog = Math.max(0, Math.min(1, cur / total));
      state.voiceProgress = prog;
      state.voiceProgressById.set(recId, { progress: prog, currentTime: cur, duration: total });
      syncVoiceCardDomInPlace(recId);
    });
    voiceAudioEl.addEventListener('ended', () => {
      const recId = state.playingVoiceId;
      stopVoicePlayback({ resetProgress: true });
      if (recId) syncVoiceCardDomInPlace(recId);
    });
    voiceAudioEl.addEventListener('error', () => {
      const recId = state.playingVoiceId;
      if (!recId) return;
      const rec = findVoiceRecordById(recId);
      // Graceful fallback to in-place transcript read-along if media stream fails
      if (rec) {
        startTextOnlyVoiceTicker(rec);
      } else {
        stopVoicePlayback({ resetProgress: true });
      }
    });
  }
  return voiceAudioEl;
}

function findVoiceRecordById(recId) {
  const p = currentPerson();
  if (!p || !recId) return null;
  return (p.records || []).find((r) => r.id === recId) || null;
}

function findVoiceCardElement(recId) {
  const vp = document.getElementById('feedViewport');
  if (!vp || !recId) return null;
  const escaped = typeof CSS !== 'undefined' && typeof CSS.escape === 'function'
    ? CSS.escape(recId)
    : String(recId).replace(/"/g, '\\"');
  return vp.querySelector(`[data-rec-id="${escaped}"]`);
}

function syncVoiceCardDomInPlace(recId) {
  if (!recId) return false;
  const card = findVoiceCardElement(recId);
  if (!card) {
    if (state.playingVoiceId === recId) {
      stopVoicePlayback({ resetProgress: false });
    }
    return false;
  }
  const rec = findVoiceRecordById(recId);
  const playing = state.playingVoiceId === recId;
  const saved = state.voiceProgressById.get(recId);
  const prog = playing ? state.voiceProgress : (saved ? saved.progress : 0);
  const totalSec = Math.max(1, Number((saved && saved.duration) || rec?.duration || 16));
  const curSec = saved ? saved.currentTime : prog * totalSec;

  const orb = card.querySelector('.voice-play-orb');
  if (orb) {
    orb.textContent = playing ? '❚❚' : '▶';
    orb.setAttribute('aria-label', playing ? '暂停' : (rec?.hasAudio ? '播放语音' : '逐句预览'));
    orb.classList.toggle('is-playing', playing);
  }

  const bars = card.querySelectorAll('.voice-bars > i');
  const litCnt = Math.floor(Math.max(0, Math.min(1, prog)) * bars.length);
  bars.forEach((bar, i) => {
    bar.classList.toggle('is-lit', i < litCnt);
  });

  const segs = card.querySelectorAll('.voice-seg');
  const activeSegIdx = prog > 0 && (playing || prog < 1)
    ? Math.min(segs.length - 1, Math.floor(prog * segs.length))
    : -1;
  segs.forEach((seg, si) => {
    seg.classList.toggle('is-spoken', si === activeSegIdx);
  });

  const durEl = card.querySelector('.voice-dur');
  if (durEl) {
    durEl.textContent = prog > 0
      ? `${formatClockSeconds(curSec)} / ${formatClockSeconds(totalSec)}`
      : formatClockSeconds(totalSec);
  }
  return true;
}

function clearVoicePlaybackTimers() {
  if (state.voiceTimer) {
    clearInterval(state.voiceTimer);
    state.voiceTimer = null;
  }
  if (state.voiceRaf) {
    cancelAnimationFrame(state.voiceRaf);
    state.voiceRaf = null;
  }
}

function stopVoicePlayback({ resetProgress = false } = {}) {
  const prevId = state.playingVoiceId;
  clearVoicePlaybackTimers();
  if (voiceAudioEl) {
    try {
      voiceAudioEl.pause();
      if (resetProgress) {
        voiceAudioEl.currentTime = 0;
      }
    } catch (err) {
      logDebugError('stopVoicePlayback.pause', err);
    }
  }
  if (prevId && resetProgress) {
    state.voiceProgressById.delete(prevId);
    state.voiceProgress = 0;
  }
  state.playingVoiceId = null;
  if (prevId) {
    syncVoiceCardDomInPlace(prevId);
  }
}

function startTextOnlyVoiceTicker(rec) {
  clearVoicePlaybackTimers();
  const recId = rec.id;
  const totalSec = Math.max(2, Number(rec.duration || 16));
  const prev = state.voiceProgressById.get(recId);
  const startSec = prev && prev.currentTime > 0 && prev.currentTime < totalSec - 0.15
    ? prev.currentTime
    : 0;
  state.playingVoiceId = recId;
  state.voicePlayStartedAt = performance.now();
  state.voicePlayBaseSec = startSec;
  state.voiceProgress = Math.max(0.02, startSec / totalSec);
  state.voiceProgressById.set(recId, {
    progress: state.voiceProgress,
    currentTime: startSec,
    duration: totalSec,
  });
  syncVoiceCardDomInPlace(recId);

  state.voiceTimer = setInterval(() => {
    if (state.playingVoiceId !== recId) {
      clearVoicePlaybackTimers();
      return;
    }
    const elapsed = (performance.now() - state.voicePlayStartedAt) / 1000;
    const curSec = Math.min(totalSec, state.voicePlayBaseSec + elapsed);
    const prog = Math.min(1, curSec / totalSec);
    state.voiceProgress = prog;
    state.voiceProgressById.set(recId, {
      progress: prog,
      currentTime: curSec,
      duration: totalSec,
    });
    if (!syncVoiceCardDomInPlace(recId)) return;
    if (curSec >= totalSec) {
      stopVoicePlayback({ resetProgress: true });
    }
  }, 150);
}

async function toggleVoicePlay(recId) {
  const rec = findVoiceRecordById(recId);
  if (!rec) return;

  // Pause active card while preserving exact playback progress
  if (state.playingVoiceId === recId) {
    const saved = state.voiceProgressById.get(recId);
    if (rec.hasAudio && voiceAudioEl && Number.isFinite(voiceAudioEl.currentTime)) {
      const total = Number.isFinite(voiceAudioEl.duration) && voiceAudioEl.duration > 0
        ? voiceAudioEl.duration
        : Math.max(1, Number(rec.duration || 16));
      const cur = Math.max(0, voiceAudioEl.currentTime);
      state.voiceProgressById.set(recId, {
        progress: Math.max(0, Math.min(1, cur / total)),
        currentTime: cur,
        duration: total,
      });
    } else if (saved) {
      state.voiceProgressById.set(recId, saved);
    }
    stopVoicePlayback({ resetProgress: false });
    syncVoiceCardDomInPlace(recId);
    return;
  }

  // Switching from another card: pause previous card cleanly without destroying DOM
  if (state.playingVoiceId && state.playingVoiceId !== recId) {
    stopVoicePlayback({ resetProgress: false });
  }

  if (rec.hasAudio && rec.audioUrl) {
    const audio = getVoiceAudioEl();
    if (isNativeIos()) {
      setNativeAudioMode('playback').catch((err) => logDebugError('toggleVoicePlay.audioMode', err));
    }
    const resolvedSrc = withNativeAudioToken(rec.audioUrl);
    const saved = state.voiceProgressById.get(recId);
    if (audio.getAttribute('data-rec-id') !== recId || audio.src !== resolvedSrc) {
      audio.src = resolvedSrc;
      audio.setAttribute('data-rec-id', recId);
    }
    if (saved && saved.currentTime > 0 && saved.progress < 0.99) {
      try {
        audio.currentTime = saved.currentTime;
      } catch (err) {
        logDebugError('toggleVoicePlay.seek', err);
      }
    }
    state.playingVoiceId = recId;
    state.voiceProgress = saved ? saved.progress : 0.02;
    syncVoiceCardDomInPlace(recId);
    try {
      await audio.play();
    } catch (err) {
      logDebugError('toggleVoicePlay.playFallback', err);
      if (state.playingVoiceId === recId) {
        startTextOnlyVoiceTicker(rec);
      }
    }
    return;
  }

  // Text-only seed voice capsule: in-place progress preview (ZERO full-feed rebuild)
  startTextOnlyVoiceTicker(rec);
}

function isMobileScrollMode() {
  const root = document.documentElement;
  return Boolean(
    root.classList.contains('v15-iphone-sim')
    || root.classList.contains('is-native-ios')
    || window.innerWidth <= 768,
  );
}

function jumpToRecord(recId, personId = null, { unveilSilver = true } = {}) {
  closeCupid();
  closeAllSheets();
  closeSpotlight();
  closeArrowPopover();
  if (personId && personId !== state.personId && state.people.some((x) => x.id === personId)) {
    selectPerson(personId);
  }
  // MW-099: Automatically unveil the cited Silver Shield record so user immediately sees its text!
  const targetP = currentPerson();
  if (unveilSilver && recId && targetP && isSilverPerson(targetP)) {
    state.unveiledIds.add(recId);
  }
  state.scale = 'folio';
  renderFeed();
  setTimeout(() => {
    const safeSel = typeof CSS !== 'undefined' && CSS.escape ? CSS.escape(recId) : recId;
    const el = findVoiceCardElement(recId) || document.querySelector(`[data-rec-id="${safeSel}"]`);
    if (el) {
      const behavior = state.reduceMotion ? 'instant' : 'smooth';
      const topBar = document.querySelector('.top-bar');
      const topClearance = (topBar ? topBar.getBoundingClientRect().bottom : 74) + 18;
      const sc = document.getElementById('mainScroller');
      if (sc && isMobileScrollMode()) {
        const scRect = sc.getBoundingClientRect();
        const elRect = el.getBoundingClientRect();
        const targetTop = Math.max(0, sc.scrollTop + (elRect.top - scRect.top) - topClearance);
        sc.scrollTo({ top: targetTop, behavior });
      } else {
        const elRect = el.getBoundingClientRect();
        const targetTop = Math.max(0, window.scrollY + elRect.top - topClearance);
        window.scrollTo({ top: targetTop, behavior });
      }
      if (el._jumpFlashT) clearTimeout(el._jumpFlashT);
      el.classList.remove('is-jump-flash');
      void el.offsetWidth;
      el.classList.add('is-jump-flash');
      el._jumpFlashT = setTimeout(() => {
        el.classList.remove('is-jump-flash');
        el._jumpFlashT = null;
      }, 1400);
    }
  }, 70);
}

function scrollMainToTop(smooth = false) {
  const sc = document.getElementById('mainScroller');
  const behavior = smooth && !state.reduceMotion ? 'smooth' : 'instant';
  if (sc && isMobileScrollMode()) {
    sc.scrollTo({ top: 0, behavior });
  } else {
    window.scrollTo({ top: 0, behavior });
  }
}

function scrollActiveViewToTop(smooth = true) {
  const behavior = smooth && !state.reduceMotion ? 'smooth' : 'instant';
  const cupidEl = document.getElementById('cupidFullscreen');
  if (cupidEl && cupidEl.classList.contains('is-open')) {
    const chatBody = document.getElementById('cupidChatBody');
    if (chatBody) chatBody.scrollTo({ top: 0, behavior });
    return;
  }
  const openSheetScroll = document.querySelector('.glass-sheet.is-open .sheet-scroll');
  if (openSheetScroll) {
    openSheetScroll.scrollTo({ top: 0, behavior });
    return;
  }
  scrollMainToTop(smooth);
}

function selectPerson(pid) {
  stopVoicePlayback({ resetProgress: true });
  abortCupidStream('person_switch');
  closeArrowPopover();
  if (document.getElementById('mwTicketModal')?.classList.contains('is-open')) closeTicketModal();
  state.personId = pid;
  state.scale = 'folio';
  state.selectedRingId = null;
  state.careRibbonExpanded = false;
  state.cupidAttachedIds.clear();
  state.cupidClearConfirmOpen = false;
  state.dossierEditPersonOpen = false;
  state.dossierEditFactId = null;
  state.dossierDeletePersonConfirm = false;
  renderApp();
  scrollMainToTop(false);
}

/* ============================================================================
   6. LIVE MUTATIONS: FAVORITE, DELETE, BACKGROUND PRESERVE/RESTORE, TIER SWITCH
   ============================================================================ */
function cleanScalarVisualTokens(tokens) {
  const out = {};
  Object.entries(tokens || {}).forEach(([k, v]) => {
    if (v === null || typeof v === 'string' || typeof v === 'number' || typeof v === 'boolean') {
      out[k] = v;
    }
  });
  return out;
}

async function backupOriginalPortraitToSubSlot(p) {
  if (!p || isSilverPerson(p)) return;
  if (p.subPhotoUrl || !p.rawMainPhotoUrl || p.activeHeroMaterialId) return;
  try {
    const resp = await fetch(p.rawMainPhotoUrl);
    if (!resp.ok) return;
    const blob = await resp.blob();
    if (!blob || blob.size < 32) return;
    const mime = blob.type || 'image/jpeg';
    const ext = mime.includes('png') ? 'png' : mime.includes('webp') ? 'webp' : 'jpg';
    const fd = new FormData();
    fd.append('file', blob, `orig_portrait.${ext}`);
    const updated = await apiJson(`/persons/${p.id}/photos/sub`, { method: 'POST', body: fd });
    if (updated) {
      p.subPhotoUrl = updated.subPhotoUrl ? stabilizeSignedUrl(updated.subPhotoUrl, true) : p.subPhotoUrl;
      p.version = updated.version || p.version;
    }
  } catch (err) {
    logDebugError('backupOriginalPortraitToSubSlot', err);
  }
}

async function toggleMaterialFavorite(p, recId) {
  const rec = p.records.find((r) => r.id === recId);
  if (!rec) return;
  const nextFav = !rec.fav;
  rec.fav = nextFav;
  renderFeed();
  if (document.getElementById('mwTicketModal')?.classList.contains('is-open')) renderTicketModal();
  if (document.getElementById('lightboxOverlay')?.classList.contains('is-open')) renderLightbox();

  try {
    const updated = await apiJson(`/materials/${recId}`, {
      method: 'PATCH',
      headers: { 'If-Match': `"${rec.version}"` },
      body: { isFavorite: nextFav },
    });
    if (updated) {
      rec.version = updated.version;
      rec.fav = Boolean(updated.isFavorite);
    }
    showToast(nextFav ? '★ 已珍藏并同步云端' : '已取消珍藏');
  } catch (err) {
    rec.fav = !nextFav;
    renderFeed();
    if (document.getElementById('mwTicketModal')?.classList.contains('is-open')) renderTicketModal();
    showToast(err.message || '同步珍藏状态失败');
  }
}

async function confirmAndDeleteMaterial(p, recId, { fromLightbox = false } = {}) {
  if (!p || !recId) return false;
  const rec = (p.records || []).find((r) => r.id === recId);
  const label = rec ? (rec.card_title || rec.tag || rec.date || '该条手帐') : '该条手帐';
  const ok = await openConfirmModal({
    title: '删除手帐记录',
    description: `确认永久删除「${label}」？此操作不可撤销。`,
    confirmLabel: '确认删除',
    cancelLabel: '保留',
    danger: true,
  });
  if (!ok) return false;
  try {
    if (state.playingVoiceId === recId) stopVoicePlayback({ resetProgress: true });
    await apiJson(`/materials/${recId}`, { method: 'DELETE' });
    state.cupidAttachedIds.delete(recId);
    state.unveiledIds.delete(recId);
    if (fromLightbox) closeLightbox();
    await refreshBootstrap({ keepPersonId: true });
    if (document.getElementById('dossierSheet')?.classList.contains('is-open')) openDossierSheet();
    showToast('已删除该条手帐记录');
    return true;
  } catch (err) {
    showToast(err.message || '删除记录失败');
    return false;
  }
}

async function promoteMaterialToBackground(p, materialId) {
  if (!p) return;
  if (p.tier === 'silver') {
    showToast('银盾模式严格零照片以守护心理边界');
    return;
  }
  try {
    // Preserve original hero portrait in encrypted `sub` slot before replacing `main` (MW-072)
    await backupOriginalPortraitToSubSlot(p);
    let updated = await apiJson(`/persons/${p.id}/background:from-material`, {
      method: 'POST',
      body: { materialId },
    });
    if (updated && updated.visualTokens && updated.visualTokens.backgroundHidden) {
      const nextTokens = cleanScalarVisualTokens({
        ...updated.visualTokens,
        backgroundHidden: false,
      });
      updated = await apiJson(`/persons/${p.id}`, {
        method: 'PATCH',
        headers: { 'If-Match': `"${updated.version}"` },
        body: { visualTokens: nextTokens },
      });
    }
    if (updated) {
      const nextUrl = updated.mainPhotoUrl ? stabilizeSignedUrl(updated.mainPhotoUrl, true) : p.rawMainPhotoUrl;
      p.rawMainPhotoUrl = nextUrl;
      p.mainPhotoUrl = nextUrl;
      if (updated.subPhotoUrl) p.subPhotoUrl = stabilizeSignedUrl(updated.subPhotoUrl, true);
      p.backgroundHidden = false;
      p.visualTokens = updated.visualTokens || p.visualTokens;
      p.activeHeroMaterialId = materialId;
      p.version = updated.version || p.version;
      bumpPhotoCacheGen(p.id);
      syncChromaForPerson(p);
      renderTriDockSeals();
      renderFeed();
      if (document.getElementById('mwTicketModal')?.classList.contains('is-open')) renderTicketModal();
      if (document.getElementById('lightboxOverlay')?.classList.contains('is-open')) renderLightbox();
      if (document.getElementById('dossierSheet')?.classList.contains('is-open')) openDossierSheet();
      showToast('✦ 已映作背景并实时提取真原图琉璃色域');
    }
  } catch (err) {
    showToast(err.message || '切换背景相纸失败');
  }
}

async function restoreOriginalPortrait(p) {
  if (!p || isSilverPerson(p)) return;
  try {
    if (p.backgroundHidden && p.rawMainPhotoUrl && !p.activeHeroMaterialId) {
      const nextTokens = cleanScalarVisualTokens({
        ...(p.visualTokens || {}),
        backgroundHidden: false,
        activeHeroMaterialId: '',
      });
      const updated = await apiJson(`/persons/${p.id}`, {
        method: 'PATCH',
        headers: { 'If-Match': `"${p.version}"` },
        body: { visualTokens: nextTokens },
      });
      if (updated) {
        p.visualTokens = updated.visualTokens || nextTokens;
        p.version = updated.version || p.version;
      }
      p.backgroundHidden = false;
      p.mainPhotoUrl = p.rawMainPhotoUrl;
      p.activeHeroMaterialId = null;
      bumpPhotoCacheGen(p.id);
      syncChromaForPerson(p);
      renderTriDockSeals();
      renderFeed();
      if (document.getElementById('dossierSheet')?.classList.contains('is-open')) openDossierSheet();
      showToast('✦ 已恢复原主肖像背景');
      return;
    }

    const srcUrl = p.subPhotoUrl || p.rawMainPhotoUrl;
    if (!srcUrl) {
      showToast('暂未找到可恢复的原主肖像');
      return;
    }
    const resp = await fetch(srcUrl);
    if (!resp.ok) throw new Error('读取原主肖像失败');
    const blob = await resp.blob();
    const mime = blob.type || 'image/jpeg';
    const ext = mime.includes('png') ? 'png' : mime.includes('webp') ? 'webp' : 'jpg';
    const fd = new FormData();
    fd.append('file', blob, `restored_portrait.${ext}`);
    let updated = await apiJson(`/persons/${p.id}/photos/main`, { method: 'POST', body: fd });
    if (updated) {
      const nextTokens = cleanScalarVisualTokens({
        ...(updated.visualTokens || {}),
        activeHeroMaterialId: '',
        backgroundHidden: false,
      });
      updated = await apiJson(`/persons/${p.id}`, {
        method: 'PATCH',
        headers: { 'If-Match': `"${updated.version}"` },
        body: { visualTokens: nextTokens },
      });
      const nextUrl = updated.mainPhotoUrl ? stabilizeSignedUrl(updated.mainPhotoUrl, true) : p.rawMainPhotoUrl;
      p.rawMainPhotoUrl = nextUrl;
      p.mainPhotoUrl = nextUrl;
      p.backgroundHidden = false;
      p.activeHeroMaterialId = null;
      p.visualTokens = updated.visualTokens || nextTokens;
      p.version = updated.version || p.version;
      bumpPhotoCacheGen(p.id);
      syncChromaForPerson(p);
      renderTriDockSeals();
      renderFeed();
      if (document.getElementById('dossierSheet')?.classList.contains('is-open')) openDossierSheet();
      showToast('✦ 已恢复原主肖像背景');
    }
  } catch (err) {
    showToast(err.message || '恢复原主肖像失败');
  }
}

async function clearPersonBackground(p) {
  if (!p || isSilverPerson(p)) return;
  try {
    await backupOriginalPortraitToSubSlot(p);
    const nextTokens = cleanScalarVisualTokens({
      ...(p.visualTokens || {}),
      backgroundHidden: true,
      activeHeroMaterialId: '',
    });
    const updated = await apiJson(`/persons/${p.id}`, {
      method: 'PATCH',
      headers: { 'If-Match': `"${p.version}"` },
      body: { visualTokens: nextTokens },
    });
    if (updated) {
      p.visualTokens = updated.visualTokens || nextTokens;
      p.version = updated.version || p.version;
    }
    p.backgroundHidden = true;
    p.mainPhotoUrl = null;
    p.activeHeroMaterialId = null;
    bumpPhotoCacheGen(p.id);
    syncChromaForPerson(p);
    renderTriDockSeals();
    renderFeed();
    if (document.getElementById('dossierSheet')?.classList.contains('is-open')) openDossierSheet();
    showToast('已移除背景摄影（原主肖像已保留，随时可恢复）');
  } catch (err) {
    showToast(err.message || '移除背景摄影失败');
  }
}

async function uploadDirectHeroPhoto(p, file) {
  if (!p || !file) return;
  if (p.tier === 'silver') {
    showToast('银盾模式严格零照片以守护心理边界');
    return;
  }
  const fd = new FormData();
  fd.append('file', file);
  try {
    await backupOriginalPortraitToSubSlot(p);
    let updated = await apiJson(`/persons/${p.id}/photos/main`, { method: 'POST', body: fd });
    if (updated && (updated.visualTokens?.backgroundHidden || updated.visualTokens?.activeHeroMaterialId)) {
      const nextTokens = cleanScalarVisualTokens({
        ...(updated.visualTokens || {}),
        backgroundHidden: false,
        activeHeroMaterialId: '',
      });
      updated = await apiJson(`/persons/${p.id}`, {
        method: 'PATCH',
        headers: { 'If-Match': `"${updated.version}"` },
        body: { visualTokens: nextTokens },
      });
    }
    if (updated) {
      const nextUrl = stabilizeSignedUrl(updated.mainPhotoUrl, true);
      p.rawMainPhotoUrl = nextUrl;
      p.mainPhotoUrl = nextUrl;
      p.backgroundHidden = false;
      p.activeHeroMaterialId = null;
      p.visualTokens = updated.visualTokens || p.visualTokens;
      p.version = updated.version || p.version;
      bumpPhotoCacheGen(p.id);
      syncChromaForPerson(p);
      renderTriDockSeals();
      renderFeed();
      if (document.getElementById('dossierSheet').classList.contains('is-open')) openDossierSheet();
      showToast('✦ 已上传背景摄影并自动重算琉璃色域');
    }
  } catch (err) {
    showToast(err.message || '上传背景摄影失败');
  }
}

async function switchPersonTier(tier) {
  closeArrowPopover();
  const p = currentPerson();
  if (!p || p.tier === tier) return;
  try {
    const updated = await apiJson(`/persons/${p.id}/tier`, {
      method: 'PATCH',
      headers: { 'If-Match': `"${p.version}"` },
      body: { tier },
    });
    if (updated) {
      // Immediately strip photo, avatar, and neon orb state on Gold/Crystal -> Silver (MW-029, MW-062)
      if (tier === 'silver') {
        p.tier = 'silver';
        p.arrow = 'silver';
        p.shield = true;
        p.mainPhotoUrl = null;
        p.rawMainPhotoUrl = null;
        p.subPhotoUrl = null;
        p.activeHeroMaterialId = null;
        p.backgroundHidden = false;
        if (p.visualTokens) {
          PHOTO_VISUAL_TOKEN_KEYS.forEach((k) => { delete p.visualTokens[k]; });
        }
        bumpPhotoCacheGen(p.id);
        syncChromaForPerson(p);
        renderTriDockSeals();
        renderFeed();
      }
      await refreshBootstrap({ keepPersonId: true });
      showToast(`已将「${p.name}」切换为 ${TIER_META[tier].full}`);
    }
  } catch (err) {
    showToast(err.message || '切换箭矢层级失败');
  }
}

/* ============================================================================
   7. SCENE 6: LIVE FULL-SCREEN CUPID COMPANION CHAT (SSE + MATERIAL DRAWER)
   ============================================================================ */
function autoResizeCupidInput(el = null) {
  const inp = el || document.getElementById('cupidChatInput');
  if (!inp) return;
  inp.style.height = 'auto';
  const nextH = Math.min(120, Math.max(34, inp.scrollHeight || 34));
  inp.style.height = `${nextH}px`;
}

function formatCupidRefLabels(person, refIds) {
  if (!Array.isArray(refIds) || !refIds.length) return '';
  const labels = refIds.map((rid) => {
    const rec = person && Array.isArray(person.records)
      ? person.records.find((r) => r.id === rid)
      : null;
    if (rec) return `${rec.date} ${rec.tag || '手帐'}`;
    return '手帐原件';
  });
  return [...new Set(labels)].join('、');
}

function isCupidPromptQuestion(text) {
  const s = String(text || '').trim();
  if (!s) return false;
  if (/[？?]$/.test(s)) return true;
  if (/(帮我|请问|怎么|如何|什么|哪些|能否|可以吗|要不要|是不是|起草|拟一|理一下|准备|分析|聊聊|说说)/.test(s)) {
    return true;
  }
  return false;
}

function markCupidPromptAsked(personId, promptText) {
  const key = String(promptText || '').trim();
  if (!personId || !key) return;
  let bucket = state.cupidAskedPromptsByPerson.get(personId);
  if (!bucket) {
    bucket = new Set();
    state.cupidAskedPromptsByPerson.set(personId, bucket);
  }
  bucket.add(key);
}

function renderSafeCupidMarkdown(rawText) {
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
  let listType = null; // 'ul' | 'ol' | null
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

function isCupidNearBottom(el, threshold = 80) {
  if (!el) return true;
  return (el.scrollHeight - el.scrollTop - el.clientHeight) < threshold;
}

function syncCupidComposerState() {
  const p = currentPerson();
  const isThisThinking = Boolean(
    state.cupidThinking && p && state.cupidActiveStreamPersonId === p.id,
  );
  const shimmer = document.getElementById('cupidShimmerShell');
  if (shimmer) shimmer.classList.toggle('is-thinking', isThisThinking);

  const sendBtn = document.getElementById('btnCupidSend');
  if (sendBtn) {
    sendBtn.classList.toggle('is-stop', isThisThinking);
    sendBtn.dataset.cupidStop = isThisThinking ? '1' : '0';
    sendBtn.textContent = isThisThinking ? '■ 停止' : '↑';
    sendBtn.setAttribute('aria-label', isThisThinking ? '停止生成' : '发送');
    sendBtn.title = isThisThinking ? '停止生成' : '发送';
    sendBtn.type = isThisThinking ? 'button' : 'submit';
  }
}

function abortCupidStream(reason = 'aborted') {
  const ctrl = state.cupidAbortController;
  state.cupidAbortController = null;
  state.cupidThinking = false;
  state.cupidActiveStreamPersonId = null;
  state.cupidActiveStreamId = null;
  if (ctrl) {
    try {
      ctrl.abort(reason);
    } catch (err) {
      logDebugError('abortCupidStream', err);
    }
  }
  syncCupidComposerState();
}

async function openCupid() {
  const p = currentPerson();
  if (!p) return;
  const openPersonId = p.id;
  stopVoicePlayback({ resetProgress: true });
  closeArrowPopover();
  closeAllSheets();
  closeSpotlight();
  state.cupidClearConfirmOpen = false;
  const staleToast = document.getElementById('toastPill');
  if (staleToast) staleToast.classList.remove('is-show');

  const cupidEl = document.getElementById('cupidFullscreen');
  const hasPhoto = !isSilverPerson(p) && Boolean(p.mainPhotoUrl);
  if (cupidEl) {
    cupidEl.setAttribute('data-arrow', p.tier);
    cupidEl.setAttribute('data-has-photo', hasPhoto ? 'true' : 'false');
    cupidEl.classList.add('is-open');
  }
  document.getElementById('cupidHeadTitle').textContent = p.tier === 'silver' ? `${p.name} · 银盾同盟` : `丘比特 · ${p.name}`;
  document.getElementById('cupidHeadTierImg').src = ARROW_PINS[p.tier] || ARROW_PINS.gold;
  document.getElementById('cupidMatCount').textContent = `手帐 ${p.records.length}`;
  const chatInput = document.getElementById('cupidChatInput');
  if (chatInput) {
    chatInput.placeholder = p.tier === 'silver'
      ? '尽管跟丘比特吐吐槽，完全站你这边…'
      : `和丘比特说说关于「${p.name}」…`;
    autoResizeCupidInput(chatInput);
  }
  renderFluidOrbToCanvas(document.getElementById('cupidHeadCanvas'), 32);
  syncModalAriaState();
  syncNativeStatusBar();
  renderMatDrawer();
  renderCupidChat({ forceScroll: true });

  if (!state.cupidLoaded.has(openPersonId)) {
    try {
      const page = await apiJson(`/persons/${openPersonId}/chat/messages?limit=50&order=asc`);
      const msgs = (page && Array.isArray(page.items)) ? page.items : [];
      state.cupidMessages[openPersonId] = msgs.map((m) => {
        const safetyCategory = m.safetyCategory || m.safety_category || 'normal';
        const rawCrisis = m.crisisCard || m.crisis_card || null;
        const isCrisisRole = m.role !== 'user' && (Boolean(rawCrisis) || safetyCategory === 'crisis' || safetyCategory === 'violence_victim');
        const refIds = Array.isArray(m.referencedMaterialIds)
          ? m.referencedMaterialIds
          : (Array.isArray(m.referenced_material_ids) ? m.referenced_material_ids : []);
        const role = m.role === 'user' ? 'user' : 'ai';
        if (role === 'user' && m.content) {
          markCupidPromptAsked(openPersonId, m.content);
        }
        return {
          id: m.id,
          role,
          text: m.content || '',
          refs: role === 'user' ? formatCupidRefLabels(p, refIds) : '',
          referencedMaterialIds: refIds,
          whisper: m.whisperNote || '',
          perspectives: p.tier === 'gold' && Array.isArray(m.perspectives) ? m.perspectives : [],
          citations: Array.isArray(m.citations) ? m.citations : [],
          suggestions: Array.isArray(m.suggestions) ? m.suggestions : [],
          safetyCategory,
          crisis: isCrisisRole ? normalizeCrisisCard(rawCrisis, safetyCategory, m.content || '') : null,
          isFallback: Boolean(m.degraded || m.fallback || m.isFallback),
        };
      });
      state.cupidLoaded.add(openPersonId);
      if (currentPerson()?.id === openPersonId && document.getElementById('cupidFullscreen')?.classList.contains('is-open')) {
        renderCupidChat({ forceScroll: true });
      }
    } catch (err) {
      logDebugError('openCupid.loadMessages', err);
      showToast(err.message || '载入历史对话失败，可直接继续提问');
    }
  }
}

function closeCupid() {
  abortCupidStream('close_cupid');
  state.cupidClearConfirmOpen = false;
  document.getElementById('cupidFullscreen').classList.remove('is-open');
  closeMatDrawer();
  syncModalAriaState();
  syncNativeStatusBar();
}

function openMatDrawer() {
  renderMatDrawer();
  document.getElementById('cupidMatScrim').classList.add('is-open');
  const drawer = document.getElementById('cupidMatDrawer');
  drawer.classList.add('is-open');
  drawer.setAttribute('aria-hidden', 'false');
  syncModalAriaState();
}

function closeMatDrawer() {
  document.getElementById('cupidMatScrim').classList.remove('is-open');
  const drawer = document.getElementById('cupidMatDrawer');
  const wasOpen = Boolean(drawer?.classList.contains('is-open'));
  drawer.classList.remove('is-open');
  drawer.setAttribute('aria-hidden', 'true');
  if (wasOpen) syncModalAriaState();
}

function syncMatDrawerItemStates() {
  const list = document.getElementById('matDrawerList');
  if (!list) return;
  list.querySelectorAll('[data-pick-mat]').forEach((b) => {
    const id = b.dataset.pickMat;
    const picked = state.cupidAttachedIds.has(id);
    b.classList.toggle('is-picked', picked);
    b.setAttribute('aria-checked', picked ? 'true' : 'false');
    const st = b.querySelector('.drawer-pick-status');
    if (st) st.textContent = picked ? '✓ 已引用' : '+ 引用';
  });
}

function renderMatDrawer() {
  const p = currentPerson();
  if (!p) return;
  document.getElementById('matDrawerTitle').textContent = `${p.name}的手帐素材`;
  const list = document.getElementById('matDrawerList');
  const prevScrollTop = list.scrollTop;

  // MW-101: Graceful 0-record Material Drawer empty state with quick capture action
  if (!p.records.length) {
    list.innerHTML = `
      <div class="cupid-drawer-empty">
        <div class="cupid-drawer-empty-title">还没有手帐原件</div>
        <p class="cupid-drawer-empty-desc">这位人物还没有手帐原件，回到主页随手记一笔吧。</p>
        <button class="s-pill is-active" id="btnDrawerGoCapture" type="button">回到主页记一笔</button>
      </div>
    `;
    list.querySelector('#btnDrawerGoCapture')?.addEventListener('click', () => {
      closeCupid();
      openCaptureSheet();
    });
    return;
  }

  list.innerHTML = p.records.map((r) => {
    const picked = state.cupidAttachedIds.has(r.id);
    const veiled = isSilverRecordVeiled(p, r.id);
    const txt = veiled
      ? `边界留痕已收起 · ${r.date}（点选引用）`
      : (r.caption || (r.segments && r.segments.join('')) || r.summary || r.text || '');
    const icon = r.type === 'voice' ? '🎙' : r.type === 'photo' ? '🖼' : r.type === 'chat' ? '💬' : r.type === 'shield-log' ? '🛡' : r.type === 'draft' ? '✎' : '✦';
    return `
      <button class="drawer-item ${picked ? 'is-picked' : ''}" data-pick-mat="${escapeHtml(r.id)}" type="button" role="checkbox" aria-checked="${picked ? 'true' : 'false'}" aria-label="引用手帐：${escapeHtml(r.date)} ${escapeHtml(veiled ? '银盾留痕' : (r.tag || '手帐'))}，${escapeHtml(txt.slice(0, 36))}">
        <div style="display:flex;justify-content:space-between;font-size:11px;opacity:0.80;">
          <span>${icon} ${escapeHtml(r.date)} · ${escapeHtml(veiled ? '银盾留痕' : (r.tag || '手帐'))}</span>
          <span class="drawer-pick-status">${picked ? '✓ 已引用' : '+ 引用'}</span>
        </div>
        <div>${escapeHtml(txt.slice(0, 56))}</div>
      </button>
    `;
  }).join('');
  list.scrollTop = prevScrollTop;
  list.querySelectorAll('[data-pick-mat]').forEach((b) => {
    b.addEventListener('click', () => {
      const id = b.dataset.pickMat;
      if (state.cupidAttachedIds.has(id)) state.cupidAttachedIds.delete(id);
      else state.cupidAttachedIds.add(id);
      // MW-083: Update picked state IN-PLACE without replacing innerHTML (preserves focus & scroll!)
      syncMatDrawerItemStates();
      renderAttachedTray();
    });
  });
}

function renderAttachedTray() {
  const p = currentPerson();
  if (!p) return;
  const tray = document.getElementById('cupidAttachedTray');
  const ids = [...state.cupidAttachedIds];
  if (!ids.length) { tray.innerHTML = ''; return; }
  tray.innerHTML = ids.map((id) => {
    const r = p.records.find((x) => x.id === id);
    if (!r) return '';
    return `<span class="cupid-attached-chip"><span>📎 ${escapeHtml(r.date)} ${escapeHtml(r.tag || '手帐')}</span><button type="button" data-rm-att="${escapeHtml(id)}" aria-label="移除引用：${escapeHtml(r.date)} ${escapeHtml(r.tag || '手帐')}" style="opacity:0.82;">✕</button></span>`;
  }).join('');
  tray.querySelectorAll('[data-rm-att]').forEach((b) => b.addEventListener('click', () => {
    state.cupidAttachedIds.delete(b.dataset.rmAtt);
    renderAttachedTray();
    syncMatDrawerItemStates();
  }));
}

function renderCupidCrisisCardHtml(rawCrisis, safetyCategory, fallbackText) {
  const cc = normalizeCrisisCard(rawCrisis, safetyCategory, fallbackText);
  const hotlines = cc.hotlines.map((h) => `
    <a class="cupid-crisis-link" href="tel:${escapeHtml(sanitizeTelHref(h.phone))}">
      <span>${escapeHtml(h.name)}</span>
      <span>${escapeHtml(h.phone)}</span>
    </a>
  `).join('');
  return `
    <div class="cupid-crisis-card" role="region" aria-label="${escapeHtml(cc.title)}">
      <strong style="font-size:14.5px;line-height:1.45;">${escapeHtml(cc.title)}</strong>
      <div style="font-size:13px;line-height:1.62;">${escapeHtml(cc.careMessage)}</div>
      <div class="cupid-crisis-hotlines">${hotlines}</div>
      <div class="cupid-crisis-sms">不便语音通话时，可编辑当前位置发送短信至 <a class="crisis-sms-link" href="sms:12110">12110</a> 短信报警。</div>
      <div class="cupid-crisis-disclaimer">${escapeHtml(cc.disclaimer)}</div>
    </div>
  `;
}

function isCrisisMessage(m) {
  return Boolean(m && (m.crisis || m.safetyCategory === 'crisis' || m.safetyCategory === 'violence_victim'));
}

function renderCupidChat({ forceScroll = false, preserveScroll = false } = {}) {
  const p = currentPerson();
  if (!p) return;
  const thread = state.cupidMessages[p.id] || [];
  const isThisThinking = Boolean(state.cupidThinking && state.cupidActiveStreamPersonId === p.id);

  const citeIcon = (tid) => {
    const r = p.records.find((x) => x.id === tid);
    if (!r) return '✦';
    return r.type === 'voice' ? '🎙' : r.type === 'photo' ? '🖼' : r.type === 'chat' ? '💬' : r.type === 'shield-log' ? '🛡' : r.type === 'draft' ? '✎' : '✦';
  };

  const body = document.getElementById('cupidChatBody');
  const prevScrollTop = body ? body.scrollTop : 0;
  const wasNearBottom = isCupidNearBottom(body, 80);

  let introLetter = '';
  if (p.records.length === 0) {
    introLetter = p.tier === 'silver'
      ? `「${p.name}」目前还没有边界留痕。这里是完全站你这边的私密树洞——直接说说遇到什么事，我会帮你理清时间线或起草客观书面回应。`
      : p.tier === 'crystal'
        ? `「${p.name}」目前还没有往来备忘。直接告诉我需要对接的事项，我来帮你梳理要点或起草礼貌干脆的消息。`
        : `「${p.name}」的手帐页刚刚翻开，还没有存下原件。你可以直接和我聊聊近况，也可以回到主页随手记下第一笔。`;
  } else {
    introLetter = p.tier === 'silver'
      ? `已为你备妥「${p.name}」的 ${p.records.length} 条加密边界留痕。这里是完全站你这边的私密树洞——想吐槽、想复盘时间线，还是想拟一封不卑不亢的书面回复，直接开口就好。`
      : p.tier === 'crystal'
        ? `已翻阅「${p.name}」的 ${p.records.length} 条往来备忘与 ${p.facts.length} 项规矩玉签。需要核对细节或起草一段干脆礼貌的消息，随时告诉我。`
        : `已翻阅「${p.name}」的 ${p.records.length} 条真实日常手帐与 ${p.facts.length} 项小习惯。你可以直接提问，或点右上角「手帐」抽屉附带某条原件来聊。`;
  }

  const lastAi = [...thread].reverse().find((m) => m.role === 'ai');
  const lastIsCrisis = Boolean(lastAi && isCrisisMessage(lastAi));
  const askedSet = state.cupidAskedPromptsByPerson.get(p.id) || new Set();
  const rawSuggestions = lastIsCrisis
    ? []
    : ((lastAi && lastAi.suggestions && lastAi.suggestions.length) ? lastAi.suggestions : p.cupidPrompts);
  const visibleSuggestions = rawSuggestions.filter((q) => q && !askedSet.has(String(q).trim()));
  const questionPrompts = visibleSuggestions.filter((q) => isCupidPromptQuestion(q));
  const actionTips = visibleSuggestions.filter((q) => !isCupidPromptQuestion(q));

  const chatInput = document.getElementById('cupidChatInput');
  if (chatInput) {
    chatInput.placeholder = lastIsCrisis
      ? '请优先联系上方 24 小时专业援助热线…'
      : (p.tier === 'silver' ? '尽管跟丘比特吐吐槽，完全站你这边…' : `和丘比特说说关于「${p.name}」…`);
  }

  // MW-101 (I6) & MW-122: Clean summary without engineering jargon & ZERO duplicate top material banner
  body.innerHTML = `
    <div class="cupid-meta-line">已核对 ${p.records.length} 条私密手帐 · ${p.facts.length} 项记住的小事</div>

    <div class="cupid-msg is-ai">
      <div class="cupid-msg-text is-markdown">${renderSafeCupidMarkdown(introLetter)}</div>
    </div>

    ${thread.map((m, mIdx) => {
      if (m.role === 'user') {
        const refLabel = m.refs || formatCupidRefLabels(p, m.referencedMaterialIds);
        return `<div class="cupid-msg is-user">${refLabel ? `<div class="cupid-ref-badge">📎 引用了 ${escapeHtml(refLabel)}</div>` : ''}${escapeHtml(m.text)}</div>`;
      }
      if (isCrisisMessage(m)) {
        return renderCupidCrisisCardHtml(m.crisis, m.safetyCategory || 'crisis', m.text || '');
      }
      const cits = (m.citations || []).map((ct) => {
        const mid = ct.materialId || ct.targetId || '';
        const lbl = ct.title || ct.label || '手帐原件';
        return `<button class="cupid-cite-chip" data-cite-jump="${escapeHtml(mid)}" type="button"><span>${citeIcon(mid)}</span><span>${escapeHtml(lbl.slice(0, 18))}</span><span>↗</span></button>`;
      }).join('');
      const perspKey = `${p.id}:${m.id || mIdx}`;
      const isPerspOpen = state.cupidPerspectiveOpenByKey.has(perspKey);
      const perspHtml = p.tier === 'gold' && m.perspectives && m.perspectives.length
        ? `<div class="cupid-perspective-card ${isPerspOpen ? '' : 'is-collapsed'}" style="margin-top:10px;">
             <button class="cupid-perspective-toggle" data-toggle-persp="${escapeHtml(perspKey)}" type="button" aria-expanded="${isPerspOpen ? 'true' : 'false'}">
               <span>✦ 换个角度想想 · 金箭专属</span>
               <span aria-hidden="true">${isPerspOpen ? '收起 ▴' : '展开 ▾'}</span>
             </button>
             <div class="cupid-perspective-body">${m.perspectives.map((pt) => escapeHtml(pt)).join('；')}</div>
           </div>`
        : '';
      const streamAttr = m._streamId ? ` data-cupid-stream-id="${escapeHtml(m._streamId)}"` : '';
      const showThinkingDots = Boolean(m._streamId && isThisThinking && !m.text);
      const thinkingLabel = p.tier === 'silver' ? '正在核对时间线…' : '正在翻阅手帐…';
      return `<div class="cupid-msg is-ai"${streamAttr}>
        ${showThinkingDots ? `
          <div class="cupid-thinking-dots" role="status" aria-label="${thinkingLabel}">
            <span></span><span></span><span></span><em class="cupid-thinking-label">${thinkingLabel}</em>
          </div>
        ` : ''}
        <div class="cupid-msg-text is-markdown">${renderSafeCupidMarkdown(m.text)}</div>
        ${m.isFallback ? '<div class="cupid-fallback-badge">本地手帐检索摘要</div>' : ''}
        ${cits ? `<div class="cupid-cites-row">${cits}</div>` : ''}
        ${m.whisper ? `<div class="cupid-whisper-line">${escapeHtml(m.whisper)}</div>` : ''}
        ${perspHtml}
      </div>`;
    }).join('')}

    ${!lastIsCrisis && (questionPrompts.length || actionTips.length) ? `
      <div class="cupid-prompts-strip">
        ${questionPrompts.map((q) => `<button class="cupid-prompt-chip" data-ask-q="${escapeHtml(q)}" type="button" ${isThisThinking ? 'disabled' : ''}>${escapeHtml(q)}</button>`).join('')}
        ${actionTips.map((tip) => `<button class="cupid-tip-chip" data-copy-tip="${escapeHtml(tip)}" type="button" title="轻点复制这条行动小建议">✦ 建议：${escapeHtml(tip)}</button>`).join('')}
      </div>
    ` : ''}

    ${thread.length && !isThisThinking ? `
      <div class="cupid-thread-danger-bar">
        ${!state.cupidClearConfirmOpen ? `
          <button class="cupid-clear-danger-btn" id="btnClearCupidThread" type="button" aria-label="清空全部对话记录">
            <span aria-hidden="true">🗑</span>
            <span>清空对话</span>
          </button>
        ` : `
          <div class="cupid-clear-confirm-box" id="cupidClearConfirmBox" role="alert">
            <strong>确认清空全部对话记录？此操作不可撤销</strong>
            <div class="cupid-clear-confirm-actions">
              <button class="s-pill" id="btnCancelClearCupid" type="button">取消</button>
              <button class="s-btn-danger" id="btnConfirmClearCupid" type="button" style="height:30px;padding:0 13px;font-size:12px;">确认清空</button>
            </div>
          </div>
        `}
      </div>
    ` : ''}
  `;

  syncCupidComposerState();
  renderAttachedTray();

  body.querySelectorAll('[data-toggle-persp]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const key = btn.dataset.togglePersp;
      const card = btn.closest('.cupid-perspective-card');
      const nextOpen = !state.cupidPerspectiveOpenByKey.has(key);
      if (nextOpen) state.cupidPerspectiveOpenByKey.add(key);
      else state.cupidPerspectiveOpenByKey.delete(key);
      if (card) card.classList.toggle('is-collapsed', !nextOpen);
      btn.setAttribute('aria-expanded', nextOpen ? 'true' : 'false');
      const indicator = btn.querySelector('span:last-child');
      if (indicator) indicator.textContent = nextOpen ? '收起 ▴' : '展开 ▾';
    });
  });
  body.querySelectorAll('[data-cite-jump]').forEach((b) => b.addEventListener('click', () => {
    if (b.dataset.citeJump) jumpToRecord(b.dataset.citeJump, p.id, { unveilSilver: true });
  }));
  body.querySelectorAll('[data-ask-q]').forEach((b) => b.addEventListener('click', () => {
    if (state.cupidThinking) return;
    markCupidPromptAsked(p.id, b.dataset.askQ);
    sendCupidQuestion(b.dataset.askQ);
  }));
  body.querySelectorAll('[data-copy-tip]').forEach((b) => b.addEventListener('click', async () => {
    const tipText = b.dataset.copyTip || '';
    if (!tipText) return;
    const res = await copyToClipboard(tipText, { localOnly: false });
    if (res?.ok) {
      triggerHaptic('selection');
      showToast('✓ 已复制行动建议，可直接粘贴使用');
    } else {
      showToast('当前环境暂不支持复制');
    }
  }));

  const clr = body.querySelector('#btnClearCupidThread');
  if (clr) {
    clr.addEventListener('click', () => {
      state.cupidClearConfirmOpen = true;
      renderCupidChat({ forceScroll: true });
    });
  }
  const cancelClr = body.querySelector('#btnCancelClearCupid');
  if (cancelClr) {
    cancelClr.addEventListener('click', () => {
      state.cupidClearConfirmOpen = false;
      renderCupidChat({ preserveScroll: true });
    });
  }
  const confirmClr = body.querySelector('#btnConfirmClearCupid');
  if (confirmClr) {
    confirmClr.addEventListener('click', async () => {
      confirmClr.disabled = true;
      try {
        abortCupidStream('clear_thread');
        await apiJson(`/persons/${p.id}/chat/messages`, { method: 'DELETE' });
        state.cupidMessages[p.id] = [];
        state.cupidAskedPromptsByPerson.delete(p.id);
        state.cupidClearConfirmOpen = false;
        renderCupidChat({ forceScroll: true });
        showToast('已清空本页丘比特对话记录');
      } catch (err) {
        confirmClr.disabled = false;
        showToast(err.message || '清空失败');
      }
    });
  }

  if (preserveScroll) {
    body.scrollTop = prevScrollTop;
  } else if (forceScroll || wasNearBottom) {
    body.scrollTop = body.scrollHeight;
  } else {
    body.scrollTop = prevScrollTop;
  }
}

async function sendCupidQuestion(qText) {
  const p = currentPerson();
  if (!p || state.cupidThinking) return false;
  const requestPersonId = p.id;
  const requestPersonTier = p.tier;
  const attachedRecs = [...state.cupidAttachedIds].map((id) => p.records.find((r) => r.id === id)).filter(Boolean);
  const q = (qText || '').trim() || (attachedRecs.length ? `结合我引用的这${attachedRecs.length}条手帐，帮我出出主意吧？` : '');
  if (!q) return false;

  markCupidPromptAsked(requestPersonId, q);
  if (!state.cupidMessages[requestPersonId]) state.cupidMessages[requestPersonId] = [];
  const refStr = attachedRecs.map((r) => `${r.date} ${r.tag || '手帐'}`).join('、');
  const validMaterialIds = attachedRecs.map((r) => r.id).filter((id) => UUID_RE.test(id));
  const streamId = makeUuid();
  const controller = new AbortController();

  state.cupidClearConfirmOpen = false;
  state.cupidMessages[requestPersonId].push({
    role: 'user',
    text: q,
    refs: refStr,
    referencedMaterialIds: validMaterialIds,
  });
  const aiMsg = {
    role: 'ai',
    text: '',
    whisper: '',
    perspectives: [],
    citations: [],
    suggestions: [],
    safetyCategory: 'normal',
    crisis: null,
    isFallback: false,
    _streamId: streamId,
  };
  state.cupidMessages[requestPersonId].push(aiMsg);

  state.cupidAttachedIds.clear();
  closeMatDrawer();
  state.cupidThinking = true;
  state.cupidAbortController = controller;
  state.cupidActiveStreamPersonId = requestPersonId;
  state.cupidActiveStreamId = streamId;
  renderCupidChat({ forceScroll: true });

  const isStaleStream = () => (
    state.cupidActiveStreamId !== streamId || controller.signal.aborted
  );
  const isStillOnSamePerson = () => (
    currentPerson()?.id === requestPersonId &&
    Boolean(document.getElementById('cupidFullscreen')?.classList.contains('is-open'))
  );

  const updateStreamTextInPlace = () => {
    if (!isStillOnSamePerson()) return true;
    const body = document.getElementById('cupidChatBody');
    if (!body) return false;
    const bubble = body.querySelector(`[data-cupid-stream-id="${streamId}"]`);
    if (!bubble) return false;
    const dots = bubble.querySelector('.cupid-thinking-dots');
    if (dots && aiMsg.text) dots.remove();
    const node = bubble.querySelector('.cupid-msg-text');
    if (!node) return false;
    const shouldStick = isCupidNearBottom(body, 80);
    node.innerHTML = renderSafeCupidMarkdown(aiMsg.text);
    if (shouldStick) {
      body.scrollTop = body.scrollHeight;
    }
    return true;
  };

  try {
    const resp = await apiFetch(`/persons/${requestPersonId}/chat/stream`, {
      method: 'POST',
      headers: { Accept: 'text/event-stream' },
      signal: controller.signal,
      noTimeout: true,
      body: {
        message: q,
        referencedMaterialIds: validMaterialIds,
        clientMessageId: makeUuid(),
      },
    });
    if (isStaleStream()) return false;
    if (!resp.ok || !resp.body) {
      throw new Error(localizeApiError(`HTTP ${resp.status}`, resp.status));
    }

    const reader = resp.body.getReader();
    const decoder = new TextDecoder('utf-8');
    let buffer = '';

    const handleBlock = (block) => {
      if (isStaleStream()) return;
      const lines = block.split(/\r?\n/);
      let evName = 'message';
      const dataLines = [];
      for (const ln of lines) {
        if (ln.startsWith('event:')) evName = ln.slice(6).trim();
        else if (ln.startsWith('data:')) dataLines.push(ln.slice(5).trim());
      }
      if (!dataLines.length) return;
      let payload = null;
      try { payload = JSON.parse(dataLines.join('\n')); } catch (err) { logDebugError('cupidSSE.parse', err); return; }

      if (evName === 'delta' && payload?.text) {
        aiMsg.text += payload.text;
        if (!updateStreamTextInPlace() && isStillOnSamePerson()) {
          renderCupidChat();
        }
      } else if (evName === 'citation' && payload?.materialId) {
        if (!aiMsg.citations.some((c) => c.materialId === payload.materialId)) {
          aiMsg.citations.push(payload);
        }
      } else if (evName === 'whisper' && payload?.text) {
        aiMsg.whisper = payload.text;
      } else if (evName === 'perspective' && requestPersonTier === 'gold' && Array.isArray(payload?.items)) {
        aiMsg.perspectives = payload.items;
      } else if (evName === 'suggestion' && Array.isArray(payload?.items)) {
        aiMsg.suggestions = payload.items;
      } else if (evName === 'crisis' && payload) {
        aiMsg.safetyCategory = payload.safetyCategory || (String(payload.templateId || '').includes('violence') ? 'violence_victim' : 'crisis');
        aiMsg.crisis = normalizeCrisisCard(payload, aiMsg.safetyCategory, aiMsg.text);
        if (isStillOnSamePerson()) renderCupidChat();
      } else if (evName === 'done' && payload) {
        const doneCat = payload.safetyCategory || payload.safety_category || aiMsg.safetyCategory;
        if (doneCat) aiMsg.safetyCategory = doneCat;
        const doneCrisis = payload.crisisCard || payload.crisis_card || null;
        if (doneCrisis || doneCat === 'crisis' || doneCat === 'violence_victim') {
          aiMsg.crisis = normalizeCrisisCard(doneCrisis || aiMsg.crisis, doneCat, aiMsg.text);
        }
        if (payload.whisperNote && !aiMsg.whisper) aiMsg.whisper = payload.whisperNote;
        if (requestPersonTier === 'gold' && Array.isArray(payload.perspectives) && payload.perspectives.length && !aiMsg.perspectives.length) {
          aiMsg.perspectives = payload.perspectives;
        }
        if (Array.isArray(payload.suggestions) && payload.suggestions.length && !aiMsg.suggestions.length) {
          aiMsg.suggestions = payload.suggestions;
        }
        if (Array.isArray(payload.citations) && payload.citations.length && !aiMsg.citations.length) {
          aiMsg.citations = payload.citations;
        }
        if (payload.degraded || payload.fallback || payload.isFallback) {
          aiMsg.isFallback = true;
        }
      } else if (evName === 'error' && payload) {
        aiMsg.text = aiMsg.text || localizeApiError(payload.detail || '', 0, payload.code || '') || '丘比特连接出现波动，请稍后再试。';
      }
    };

    while (true) {
      if (isStaleStream()) {
        try { await reader.cancel(); } catch (err) { logDebugError('cupidSSE.cancel', err); }
        break;
      }
      const { value, done } = await reader.read();
      if (done || isStaleStream()) break;
      buffer += decoder.decode(value, { stream: true });
      // Handle BOTH CRLF (\r\n\r\n) and LF (\n\n) SSE event delimiters cleanly (MW-056)
      const parts = buffer.split(/\r?\n\r?\n/);
      buffer = parts.pop() || '';
      for (const blk of parts) {
        if (isStaleStream()) break;
        if (blk.trim()) handleBlock(blk);
      }
    }
    if (!isStaleStream() && buffer.trim()) handleBlock(buffer);
    if (!isStaleStream() && !aiMsg.text && !aiMsg.crisis) {
      aiMsg.text = '丘比特刚刚收到了你的话，正在整理思路，再发一次试试吧。';
    }
    return true;
  } catch (err) {
    const wasAborted = controller.signal.aborted || err?.name === 'AbortError';
    if (wasAborted) {
      const reason = controller.signal.reason;
      if (reason === 'user_stop') {
        if (!aiMsg.text && !aiMsg.crisis) {
          aiMsg.text = '已停止本次生成。';
        }
      } else if (!aiMsg.text && !aiMsg.crisis) {
        const list = state.cupidMessages[requestPersonId];
        if (Array.isArray(list)) {
          const idx = list.indexOf(aiMsg);
          if (idx >= 0) list.splice(idx, 1);
        }
      }
    } else if (!isStaleStream()) {
      aiMsg.text = aiMsg.text || `网络轻晃了一下（${localizeApiError(err.message, err.status || 0, err.errorCode || '')}），稍后再试。`;
    }
    return false;
  } finally {
    delete aiMsg._streamId;
    if (state.cupidActiveStreamId === streamId) {
      state.cupidThinking = false;
      state.cupidAbortController = null;
      state.cupidActiveStreamPersonId = null;
      state.cupidActiveStreamId = null;
    }
    if (isStillOnSamePerson()) {
      renderCupidChat();
    } else {
      syncCupidComposerState();
    }
  }
}

/* ============================================================================
   8. LIQUID GLASS SHEETS & 14-MODAL FOCUS TRAP / INERT / RETURN-FOCUS MANAGER (MW-083)
   ============================================================================ */
const MODAL_STACK_ORDER = [
  'mwConfirmModal',
  'stepUpOtpModal',
  'crisisModalOverlay',
  'authGateOverlay',
  'mwTicketModal',
  'lightboxOverlay',
  'spotlightOverlay',
  'voiceArcStage',
  'cupidMatDrawer',
  'cupidFullscreen',
  'dateWheelSheet',
  'settingsSheet',
  'captureSheet',
  'directorySheet',
  'dossierSheet',
];

const FOCUSABLE_SELECTOR = [
  'a[href]',
  'button:not([disabled])',
  'input:not([disabled]):not([type="hidden"])',
  'textarea:not([disabled])',
  'select:not([disabled])',
  '[tabindex]:not([tabindex="-1"])',
].join(', ');

const modalReturnFocusMap = new Map(); // modalId -> HTMLElement opener
let prevTopModalId = null;

function setElementInert(el, isInert) {
  if (!el) return;
  if ('inert' in el) el.inert = Boolean(isInert);
  if (isInert) el.setAttribute('inert', '');
  else el.removeAttribute('inert');
}

function getActiveTopModal() {
  for (const id of MODAL_STACK_ORDER) {
    const el = document.getElementById(id);
    if (el && el.classList.contains('is-open')) return el;
  }
  return null;
}

function getFocusableElements(container) {
  if (!container) return [];
  return [...container.querySelectorAll(FOCUSABLE_SELECTOR)].filter((el) => {
    if (el.hidden || el.closest('[hidden]') || el.closest('[inert]')) return false;
    if (el.getAttribute('aria-hidden') === 'true') return false;
    const style = window.getComputedStyle ? window.getComputedStyle(el) : null;
    if (style && (style.display === 'none' || style.visibility === 'hidden')) return false;
    return el.offsetParent !== null || (style && style.position === 'fixed') || el === document.activeElement;
  });
}

function focusFirstElementInModal(modalEl) {
  if (!modalEl) return;
  const active = document.activeElement;
  if (active && active !== document.body && modalEl.contains(active)) return;
  const isCoarsePointer = Boolean(
    typeof window !== 'undefined'
    && window.matchMedia
    && window.matchMedia('(pointer: coarse)').matches,
  );
  let target = modalEl;
  if (!isNativeIos() && !isCoarsePointer) {
    const explicitAutofocus = modalEl.querySelector('[autofocus]');
    const focusables = getFocusableElements(modalEl);
    if (explicitAutofocus && focusables.includes(explicitAutofocus)) {
      target = explicitAutofocus;
    }
  }
  if (target === modalEl && !modalEl.hasAttribute('tabindex')) {
    modalEl.setAttribute('tabindex', '-1');
  }
  try {
    target.focus({ preventScroll: true });
  } catch (err) {
    logDebugError('focusFirstElementInModal.preventScroll', err);
    try { target.focus(); } catch (err2) { logDebugError('focusFirstElementInModal.fallback', err2); }
  }
}

function trapTabInActiveModal(e) {
  const topModal = getActiveTopModal();
  if (!topModal) return false;
  const focusables = getFocusableElements(topModal);
  if (!focusables.length) {
    e.preventDefault();
    if (!topModal.hasAttribute('tabindex')) topModal.setAttribute('tabindex', '-1');
    try { topModal.focus({ preventScroll: true }); } catch (err) { logDebugError('trapTabInActiveModal', err); }
    return true;
  }
  const first = focusables[0];
  const last = focusables[focusables.length - 1];
  const active = document.activeElement;
  if (!active || !topModal.contains(active)) {
    e.preventDefault();
    (e.shiftKey ? last : first).focus();
    return true;
  }
  if (!e.shiftKey && active === last) {
    e.preventDefault();
    first.focus();
    return true;
  }
  if (e.shiftKey && active === first) {
    e.preventDefault();
    last.focus();
    return true;
  }
  return false;
}

function syncModalAriaState({ suppressReturnFocus = false } = {}) {
  const topModal = getActiveTopModal();
  const topId = topModal ? topModal.id : null;

  // Track opener element when a new modal enters the top of the stack
  if (topModal && topId !== prevTopModalId && !modalReturnFocusMap.has(topId)) {
    const opener = document.activeElement;
    if (opener && opener instanceof HTMLElement && opener !== document.body && !topModal.contains(opener)) {
      modalReturnFocusMap.set(topId, opener);
    }
  }

  // Identify closed modal(s) to return focus when popping the stack
  let returnTarget = null;
  if (prevTopModalId && prevTopModalId !== topId) {
    const prevEl = document.getElementById(prevTopModalId);
    if (!prevEl || !prevEl.classList.contains('is-open')) {
      const saved = modalReturnFocusMap.get(prevTopModalId);
      modalReturnFocusMap.delete(prevTopModalId);
      if (!suppressReturnFocus && saved && saved.isConnected && (!topModal || topModal.contains(saved))) {
        returnTarget = saved;
      }
    }
  }
  // Prune any stale closed modals from the return-focus map
  for (const mid of [...modalReturnFocusMap.keys()]) {
    const mel = document.getElementById(mid);
    if (!mel || !mel.classList.contains('is-open')) {
      modalReturnFocusMap.delete(mid);
    }
  }

  // Synchronize aria-hidden + inert across ALL 14 modals/sheets/drawers
  MODAL_STACK_ORDER.forEach((id) => {
    const el = document.getElementById(id);
    if (!el) return;
    const isTop = Boolean(topModal && el === topModal);
    const isAncestorOfTop = Boolean(topModal && el !== topModal && el.contains(topModal));
    if (isTop || isAncestorOfTop) {
      el.setAttribute('aria-hidden', 'false');
      setElementInert(el, false);
    } else {
      el.setAttribute('aria-hidden', 'true');
      setElementInert(el, true);
    }
  });

  // When Cupid Material Drawer is active inside Cupid Fullscreen, inert Cupid's sibling subtrees
  const drawerActive = topId === 'cupidMatDrawer';
  const cupidEl = document.getElementById('cupidFullscreen');
  if (cupidEl) {
    ['.cupid-head', '#cupidChatBody', '.cupid-foot'].forEach((sel) => {
      const sub = cupidEl.querySelector(sel);
      if (!sub) return;
      if (drawerActive) {
        sub.setAttribute('aria-hidden', 'true');
        setElementInert(sub, true);
      } else {
        sub.removeAttribute('aria-hidden');
        setElementInert(sub, false);
      }
    });
  }

  // Synchronize aria-hidden + inert on background chrome layers
  const modalOpen = Boolean(topModal);
  const layers = [
    document.querySelector('.top-bar'),
    document.getElementById('mainScroller'),
    document.getElementById('glebTriDock'),
    document.getElementById('offlineBanner'),
    document.getElementById('v15SimTopbar'),
  ];
  layers.forEach((el) => {
    if (!el) return;
    if (modalOpen) {
      el.setAttribute('aria-hidden', 'true');
      setElementInert(el, true);
    } else {
      el.removeAttribute('aria-hidden');
      setElementInert(el, false);
    }
  });

  const switchedToNewTop = Boolean(topModal && topId !== prevTopModalId);
  prevTopModalId = topId;

  // MW-114: Hibernate orb rAF whenever covered by modals/sheets/AuthGate, wake cleanly when visible
  syncOrbAnimationLifecycle({ paintStatic: true });

  if (switchedToNewTop && topModal) {
    requestAnimationFrame(() => {
      if (getActiveTopModal() === topModal) {
        focusFirstElementInModal(topModal);
      }
    });
  } else if (returnTarget) {
    requestAnimationFrame(() => {
      if (returnTarget.isConnected && !returnTarget.disabled && !returnTarget.closest('[inert]')) {
        try {
          returnTarget.focus({ preventScroll: true });
        } catch (err) {
          logDebugError('syncModalAriaState.returnFocus', err);
          try { returnTarget.focus(); } catch (err2) { logDebugError('syncModalAriaState.returnFocusFallback', err2); }
        }
      }
    });
  }
}

function openSheet(id) {
  const opener = document.activeElement;
  closeArrowPopover();
  closeAllSheets({ suppressReturnFocus: true });
  closeSpotlight({ suppressReturnFocus: true });
  state.sheetOpenedAt = Date.now();
  document.getElementById('sheetBackdrop').classList.add('is-open');
  const sheetEl = document.getElementById(id);
  if (sheetEl) {
    if (opener && opener instanceof HTMLElement && opener !== document.body && !sheetEl.contains(opener) && !modalReturnFocusMap.has(id)) {
      modalReturnFocusMap.set(id, opener);
    }
    sheetEl.classList.add('is-open');
  }
  syncModalAriaState();
}

function closeAllSheets({ suppressReturnFocus = false } = {}) {
  document.getElementById('sheetBackdrop').classList.remove('is-open');
  document.querySelectorAll('.glass-sheet.is-open').forEach((s) => s.classList.remove('is-open'));
  if (typeof stopCaptureVoice === 'function') stopCaptureVoice({ keepBlob: false });
  if (typeof stopCaptureWave === 'function') stopCaptureWave();
  else if (state.capWaveRaf) { cancelAnimationFrame(state.capWaveRaf); state.capWaveRaf = null; }
  state.dossierEditPersonOpen = false;
  state.dossierEditFactId = null;
  state.dossierDeletePersonConfirm = false;
  state.wheelEditReminderId = null;
  state.inboxRevealedIds.clear();
  syncModalAriaState({ suppressReturnFocus });
}

/* Sheet 1: 人物档案口袋 (Full CRUD: Person, Background Portrait, Reminders, Facts + Taboo Category Picker) */
function openDossierSheet() {
  const p = currentPerson();
  if (!p) return;
  const sheetEl = document.getElementById('dossierSheet');
  const wasOpen = Boolean(sheetEl?.classList.contains('is-open'));
  const body = document.getElementById('dossierSheetBody');
  const prevScrollTop = wasOpen && body ? body.scrollTop : 0;

  const isSilver = isSilverPerson(p);
  const dossierVeiled = isSilver && !state.shieldGlobalOpen && !state.dossierRevealedIds.has(p.id);
  document.getElementById('dossierSheetTitle').textContent = `${p.name} · 人物档案`;
  const photoMats = isSilver ? [] : p.records.filter((r) => r.type === 'photo' && r.img);
  const origPortraitUrl = !isSilver
    ? sanitizeImageUrl(p.subPhotoUrl || (!p.activeHeroMaterialId ? p.rawMainPhotoUrl : '') || '')
    : '';
  const isOrigActive = Boolean(origPortraitUrl && p.mainPhotoUrl && !p.activeHeroMaterialId);
  const canRestoreOrig = Boolean(origPortraitUrl && (p.backgroundHidden || p.activeHeroMaterialId));
  const defaultNewFactCat = isSilver ? 'boundary' : 'preference';
  const lastFadedFact = state.lastFadedFactByPerson.get(p.id) || null;

  body.innerHTML = `
    <div class="s-card">
      <div class="s-label">
        <span>近况简报 · ${escapeHtml(TIER_META[p.tier]?.full || '')}</span>
        <button class="dossier-mini-btn" id="btnDossierEditPerson" type="button">${state.dossierEditPersonOpen ? '收起编辑' : '编辑资料'}</button>
      </div>
      ${state.dossierEditPersonOpen ? `
        <form class="dossier-inline-form" id="editPersonForm">
          <input class="dossier-inline-input" id="editPersonName" type="text" maxlength="40" required placeholder="姓名" value="${escapeHtml(p.name)}" aria-label="人物姓名" />
          <input class="dossier-inline-input" id="editPersonRole" type="text" maxlength="40" placeholder="关系身份（如：母亲 / 伴侣 / 同事）" value="${escapeHtml(p.roleTag || '')}" aria-label="关系身份" />
          <textarea class="dossier-inline-textarea" id="editPersonMemo" maxlength="240" placeholder="一句近况简报或相处备忘…" aria-label="近况简报">${escapeHtml(p.shortMemo || '')}</textarea>
          <div style="display:flex;gap:8px;justify-content:flex-end;">
            <button class="s-pill" id="btnCancelPersonEdit" type="button">取消</button>
            <button class="s-btn-primary" id="btnSavePersonEdit" type="submit" style="height:34px;padding:0 16px;font-size:12.5px;">保存资料</button>
          </div>
        </form>
      ` : dossierVeiled ? `
        <div class="fluted-veil-box is-veiled is-compact">
          <div class="fluted-raw-text">边界留痕已收起 · 银盾档案默认遮蔽</div>
          <div class="fluted-glass-overlay">
            <span style="font-size:12px;color:#243445;font-weight:500;">边界留痕已收起 · 轻触展开档案</span>
            <button class="fluted-unveil-btn" id="btnDossierUnveilBrief" type="button">查看原文</button>
          </div>
        </div>
      ` : `
        <div style="font-size:12px;opacity:0.78;">${escapeHtml(p.role)}</div>
        <div style="font-family:var(--font-serif);font-size:14px;line-height:1.68;">${escapeHtml(p.shortMemo || p.contextSub || `已为「${p.name}」建立独立加密关系档案。`)}</div>
      `}
      <button class="s-btn-primary" id="btnDossierToCupid" type="button" style="width:fit-content;height:34px;font-size:12.5px;">让丘比特帮我准备 →</button>
    </div>

    ${!isSilver ? `
      <div class="s-card">
        <div class="s-label">
          <span>背景摄影相纸</span>
          <div class="dossier-bg-actions">
            ${canRestoreOrig ? `<button class="dossier-mini-btn" id="btnDossierRestoreOrigBg" type="button">恢复原主图</button>` : ''}
            ${p.mainPhotoUrl ? `<button class="dossier-mini-btn" id="btnDossierClearBg" type="button">移除背景</button>` : ''}
            <button class="s-pill is-active" id="btnDossierUploadBg" type="button" style="height:26px;font-size:11px;">＋ 上传照片</button>
          </div>
        </div>
        ${(origPortraitUrl || photoMats.length) ? `
          <div class="bg-picker-strip">
            ${origPortraitUrl ? `
              <button class="bg-pick-btn is-orig-portrait ${isOrigActive ? 'is-active' : ''}" data-restore-orig-bg="1" type="button" aria-label="选用原主肖像作为背景">
                <img src="${escapeHtml(origPortraitUrl)}" alt="原主肖像" />
                <span>${isOrigActive ? '✓ 原主肖像' : '原主肖像'}</span>
              </button>
            ` : ''}
            ${photoMats.map((ph) => `
              <button class="bg-pick-btn ${ph.id === p.activeHeroMaterialId ? 'is-active' : ''}" data-bg-mat-id="${escapeHtml(ph.id)}" type="button" aria-label="选用相片「${escapeHtml(ph.scene_label || ph.tag || '相片')}」作为背景">
                <img src="${escapeHtml(sanitizeImageUrl(ph.img))}" alt="${escapeHtml(ph.scene_label || ph.tag || '相片')}" />
                <span>${escapeHtml(ph.scene_label || ph.tag || '相片')}</span>
              </button>
            `).join('')}
          </div>
        ` : `<div style="font-size:12px;opacity:0.78;">上传一张人物摄影或生活留影，心络将实时提取真原图琉璃色域。</div>`}
      </div>
    ` : `
      <div class="s-card">
        <div class="s-label">
          <span>银盾零照片隐私护盾</span>
          <button class="s-pill ${dossierVeiled ? '' : 'is-active'}" id="btnToggleDossierVeil" type="button" style="height:24px;font-size:11px;">${dossierVeiled ? '临时查看档案' : '收起档案留痕'}</button>
        </div>
        <div style="font-size:12.5px;line-height:1.6;opacity:0.86;">银盾模式严格零照片以守护心理边界。本页不设背景摄影、不上传照片、不渲染彩墨流光，所有边界留痕与玉签默认由长虹玻璃幕布收起。</div>
      </div>
    `}

    <div class="s-card">
      <div class="s-label">
        <span>记挂的日子 · 农历/公历双历</span>
        <button class="s-pill" id="btnDossierAddDate" type="button" style="height:24px;font-size:11px;">＋ 核对农历</button>
      </div>
      ${p.care_days.length ? p.care_days.map((cd) => `
        <div class="reminder-row">
          <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px;">
            <div style="min-width:0;flex:1;">
              <div style="font-size:13.5px;font-weight:600;">${escapeHtml(dossierVeiled ? '边界提醒（已收起）' : cd.title)}</div>
              <div style="display:flex;align-items:center;flex-wrap:wrap;gap:6px;font-size:11.5px;opacity:0.82;margin-top:3px;">
                <span>${escapeHtml(cd.date_label)} · ${escapeHtml(cd.lunar_label)} · ${escapeHtml(cd.days_left)}</span>
                <span class="reminder-lead-chip">${escapeHtml(cd.lead_chip || `${cd.lead}提醒`)}</span>
              </div>
            </div>
            <div class="dossier-item-actions">
              <button class="s-pill ${cd.done ? 'is-active' : ''}" data-cd-done="${escapeHtml(cd.id)}" type="button">${cd.done ? '✓ 记完了' : '记完了'}</button>
              <button class="dossier-mini-btn" data-cd-edit="${escapeHtml(cd.id)}" type="button" aria-label="编辑提醒">编辑</button>
              <button class="dossier-mini-btn is-danger" data-cd-del="${escapeHtml(cd.id)}" type="button" aria-label="删除提醒">删除</button>
            </div>
          </div>
          <div class="s-pill-row">
            ${[['提前 7 天', [7, 1, 0]], ['提前 1 天', [1, 0]], ['当天', [0]]].map(([lbl, arr]) =>
              `<button class="s-pill ${cd.lead === lbl ? 'is-active' : ''}" data-cd-lead="${escapeHtml(cd.id)}" data-lead-arr="${arr.join(',')}" type="button">${lbl}</button>`
            ).join('')}
          </div>
        </div>
      `).join('') : `<div style="font-size:12.5px;opacity:0.78;">还没有记挂日程，点击右上角「核对农历」添入第一条。</div>`}
    </div>

    <div class="s-card">
      <div class="s-label"><span>记住的小事 · 人物玉签</span><span>${p.facts.length} 项</span></div>
      ${lastFadedFact ? `
        <div class="dossier-undo-fade-bar" id="dossierUndoFadeBar" role="status">
          <span>已淡忘「${escapeHtml(lastFadedFact.kind)} · ${escapeHtml(lastFadedFact.text.slice(0, 18))}」</span>
          <button class="s-pill is-active" id="btnRestoreFadedFact" type="button" style="height:26px;font-size:11.5px;">撤销恢复</button>
        </div>
      ` : ''}
      ${dossierVeiled ? `
        <div class="fluted-veil-box is-veiled is-compact">
          <div class="fluted-raw-text">边界玉签已收起</div>
          <div class="fluted-glass-overlay">
            <span style="font-size:12px;color:#243445;font-weight:500;">边界玉签已收起（共 ${p.facts.length} 项）</span>
            <button class="fluted-unveil-btn" id="btnDossierUnveilFacts" type="button">查看玉签</button>
          </div>
        </div>
      ` : p.facts.map((f) => {
        const isEditingThis = state.dossierEditFactId === f.id;
        const isTaboo = f.type === 'taboo' || f.polarity === 'negative';
        if (isEditingThis) {
          const curCat = f.categoryKey || factCategoryFromFact(f, p.tier);
          return `
            <form class="dossier-inline-form dossier-fact-row" id="editFactForm" data-edit-fact-id="${escapeHtml(f.id)}" style="flex-direction:column;">
              <div class="fact-cat-picker" id="editFactCatRow" role="radiogroup" aria-label="玉签分类">
                ${FACT_CATEGORY_OPTIONS.map((opt) => `
                  <button class="fact-cat-pill ${opt.key === 'taboo' ? 'is-taboo-opt' : ''} ${opt.key === curCat ? 'is-active' : ''}" data-edit-fact-cat="${opt.key}" type="button" role="radio" aria-checked="${opt.key === curCat ? 'true' : 'false'}">${opt.label}</button>
                `).join('')}
              </div>
              <input class="dossier-inline-input" id="editFactContentInput" type="text" maxlength="500" required value="${escapeHtml(f.text)}" aria-label="玉签内容" />
              <div style="display:flex;gap:8px;justify-content:flex-end;">
                <button class="s-pill" id="btnCancelFactEdit" type="button">取消</button>
                <button class="s-btn-primary" type="submit" style="height:32px;padding:0 14px;font-size:12px;">保存修改</button>
              </div>
            </form>
          `;
        }
        return `
          <div class="dossier-fact-row">
            <div style="min-width:0;flex:1;font-size:13px;line-height:1.5;">
              <span class="fact-kind-badge ${isTaboo ? 'is-taboo' : ''}">${escapeHtml(f.kind)}</span>${escapeHtml(f.text)}
            </div>
            <div class="dossier-item-actions">
              <button class="dossier-mini-btn" data-fact-edit="${escapeHtml(f.id)}" type="button" aria-label="编辑玉签">编辑</button>
              <button class="dossier-mini-btn" data-fact-fade="${escapeHtml(f.id)}" type="button" aria-label="淡忘此条玉签">淡忘</button>
              <button class="dossier-mini-btn is-danger" data-fact-del="${escapeHtml(f.id)}" type="button" aria-label="删除玉签">删除</button>
            </div>
          </div>
        `;
      }).join('')}

      <form id="addFactForm" class="dossier-inline-form" style="margin-top:8px;">
        <div class="fact-cat-picker" id="newFactCatRow" role="radiogroup" aria-label="选择玉签分类">
          ${FACT_CATEGORY_OPTIONS.map((opt) => `
            <button class="fact-cat-pill ${opt.key === 'taboo' ? 'is-taboo-opt' : ''} ${opt.key === defaultNewFactCat ? 'is-active' : ''}" data-new-fact-cat="${opt.key}" type="button" role="radio" aria-checked="${opt.key === defaultNewFactCat ? 'true' : 'false'}">${opt.label}</button>
          `).join('')}
        </div>
        <div class="fact-auto-hint" id="newFactAutoHint"></div>
        <div style="display:flex;gap:8px;align-items:center;">
          <input class="s-field-input dossier-new-fact-input" id="newFactInput" type="text" aria-label="添记新玉签内容" placeholder="添记一条喜好、忌口、习惯或边界…" />
          <button class="s-pill is-active" type="submit" style="height:38px;padding:0 14px;">落墨</button>
        </div>
      </form>
    </div>

    <div class="s-card is-danger-card" id="dossierDangerCard">
      <div class="s-label"><span>管理此人物页</span><span>不可撤销</span></div>
      ${!state.dossierDeletePersonConfirm ? `
        <button class="s-btn-danger" id="btnDossierDeletePerson" type="button">删除「${escapeHtml(p.name)}」与手帐页</button>
      ` : `
        <div class="delete-confirm-box" id="deletePersonConfirmBox">
          <strong>确认删除「${escapeHtml(p.name)}」？</strong>
          <span>删除后该人物将从名册移除，关联提醒也将停止。</span>
          <div style="display:flex;gap:8px;margin-top:4px;">
            <button class="s-btn-danger" id="btnConfirmDeletePerson" type="button" style="flex:1;">确认删除人物</button>
            <button class="s-pill" id="btnCancelDeletePerson" type="button">取消</button>
          </div>
        </div>
      `}
    </div>
  `;

  // MW-096: IME composition guards on Dossier inputs
  attachImeEnterGuard(body.querySelector('#editPersonName'));
  attachImeEnterGuard(body.querySelector('#editPersonRole'));
  attachImeEnterGuard(body.querySelector('#editFactContentInput'));
  attachImeEnterGuard(body.querySelector('#newFactInput'));

  // Wire Person Edit & Delete (MW-072)
  body.querySelector('#btnDossierEditPerson')?.addEventListener('click', () => {
    state.dossierEditPersonOpen = !state.dossierEditPersonOpen;
    openDossierSheet();
  });
  body.querySelector('#btnCancelPersonEdit')?.addEventListener('click', () => {
    state.dossierEditPersonOpen = false;
    openDossierSheet();
  });
  body.querySelector('#editPersonForm')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const nm = (body.querySelector('#editPersonName')?.value || '').trim();
    const rl = (body.querySelector('#editPersonRole')?.value || '').trim();
    const mm = (body.querySelector('#editPersonMemo')?.value || '').trim();
    if (!nm) {
      showToast('请输入人物姓名');
      return;
    }
    const saveBtn = body.querySelector('#btnSavePersonEdit');
    if (saveBtn) saveBtn.disabled = true;
    try {
      await apiJson(`/persons/${p.id}`, {
        method: 'PATCH',
        headers: { 'If-Match': `"${p.version}"` },
        body: { nameCn: nm, roleTag: rl, shortMemo: mm },
      });
      state.dossierEditPersonOpen = false;
      await refreshBootstrap({ keepPersonId: true });
      openDossierSheet();
      showToast('✓ 已更新人物资料');
    } catch (err) {
      if (saveBtn) saveBtn.disabled = false;
      showToast(err.message || '更新人物资料失败');
    }
  });

  body.querySelector('#btnDossierDeletePerson')?.addEventListener('click', () => {
    state.dossierDeletePersonConfirm = true;
    openDossierSheet();
  });
  body.querySelector('#btnCancelDeletePerson')?.addEventListener('click', () => {
    state.dossierDeletePersonConfirm = false;
    openDossierSheet();
  });
  body.querySelector('#btnConfirmDeletePerson')?.addEventListener('click', async () => {
    const btn = body.querySelector('#btnConfirmDeletePerson');
    if (btn) btn.disabled = true;
    try {
      abortCupidStream('person_deleted');
      await apiJson(`/persons/${p.id}`, { method: 'DELETE' });
      delete state.cupidMessages[p.id];
      state.cupidLoaded.delete(p.id);
      state.lastFadedFactByPerson.delete(p.id);
      state.dossierDeletePersonConfirm = false;
      closeAllSheets();
      await refreshBootstrap({ keepPersonId: false });
      showToast(`已删除「${p.name}」`);
    } catch (err) {
      if (btn) btn.disabled = false;
      showToast(err.message || '删除人物失败');
    }
  });

  body.querySelector('#btnDossierToCupid').addEventListener('click', openCupid);
  const toggleDossierVeil = () => {
    if (dossierVeiled) {
      state.dossierRevealedIds.add(p.id);
    } else {
      state.dossierRevealedIds.delete(p.id);
      if (state.shieldGlobalOpen) {
        state.shieldGlobalOpen = false;
        state.unveiledIds.clear();
        renderFeed();
      }
    }
    openDossierSheet();
  };
  body.querySelector('#btnToggleDossierVeil')?.addEventListener('click', toggleDossierVeil);
  body.querySelector('#btnDossierUnveilBrief')?.addEventListener('click', toggleDossierVeil);
  body.querySelector('#btnDossierUnveilFacts')?.addEventListener('click', toggleDossierVeil);

  const upBtn = body.querySelector('#btnDossierUploadBg');
  if (upBtn) {
    upBtn.addEventListener('click', async () => {
      if (isNativeIos() && hasNativeChannel('mwNativeUI')) {
        const res = await pickNativePhoto({ tier: p.tier, maxCount: 1, maxPixelSize: 1600 });
        if (res && res.ok && !res.cancelled && Array.isArray(res.images) && res.images[0]?.base64) {
          const img = res.images[0];
          const blob = base64ToBlob(img.base64, img.mimeType || 'image/jpeg');
          const file = new File([blob], 'hero.jpg', { type: img.mimeType || 'image/jpeg' });
          await uploadDirectHeroPhoto(p, file);
          return;
        }
        if (res && (res.cancelled || res.error)) {
          if (res.error && !res.unavailable) showToast(res.error);
          if (!res.unavailable) return;
        }
      }
      document.getElementById('dossierBgUploadInput').click();
    });
  }
  body.querySelector('#btnDossierRestoreOrigBg')?.addEventListener('click', () => restoreOriginalPortrait(p));
  body.querySelector('#btnDossierClearBg')?.addEventListener('click', () => clearPersonBackground(p));
  body.querySelectorAll('[data-restore-orig-bg]').forEach((b) => b.addEventListener('click', () => {
    if (!isOrigActive) restoreOriginalPortrait(p);
  }));
  body.querySelectorAll('[data-bg-mat-id]').forEach((b) => b.addEventListener('click', () => {
    promoteMaterialToBackground(p, b.dataset.bgMatId);
  }));
  body.querySelector('#btnDossierAddDate').addEventListener('click', () => openDateWheelSheet(null, null));

  // Reminder Done / Lead / Edit / Delete (MW-072)
  body.querySelectorAll('[data-cd-done]').forEach((b) => b.addEventListener('click', async () => {
    const cd = p.care_days.find((x) => x.id === b.dataset.cdDone);
    if (!cd) return;
    try {
      if (cd.done && cd.rule !== 'yearly') {
        await apiJson(`/reminders/${cd.id}`, {
          method: 'PATCH',
          headers: { 'If-Match': `"${cd.version}"` },
          body: { status: 'active' },
        });
        await refreshBootstrap({ keepPersonId: true });
        openDossierSheet();
        showToast('已重新开启该记挂提醒');
        return;
      }
      const updated = await apiJson(`/reminders/${cd.id}:done`, {
        method: 'POST',
        body: {},
      });
      await refreshBootstrap({ keepPersonId: true });
      openDossierSheet();
      if (updated && updated.rule === 'yearly' && updated.status === 'active') {
        const nextIso = updated.nextFireAt ? String(updated.nextFireAt).slice(0, 10) : '';
        showToast(nextIso ? `✓ 本次已记完，循环提醒已推进至下一年（${nextIso}）` : '✓ 本次已记完，循环提醒已顺延至下一年');
      } else {
        showToast('✓ 已标记记完了');
      }
    } catch (err) { showToast(err.message || '更新提醒失败'); }
  }));

  body.querySelectorAll('[data-cd-edit]').forEach((b) => b.addEventListener('click', () => {
    const cd = p.care_days.find((x) => x.id === b.dataset.cdEdit);
    if (cd) openDateWheelSheet(null, cd);
  }));

  body.querySelectorAll('[data-cd-del]').forEach((b) => b.addEventListener('click', async () => {
    const cd = p.care_days.find((x) => x.id === b.dataset.cdDel);
    if (!cd) return;
    const ok = await openConfirmModal({
      title: '删除记挂提醒',
      description: `确认删除提醒「${cd.title}」？`,
      confirmLabel: '确认删除',
      cancelLabel: '保留',
      danger: true,
    });
    if (!ok) return;
    try {
      await apiJson(`/reminders/${cd.id}`, {
        method: 'DELETE',
        headers: { 'If-Match': `"${cd.version}"` },
      });
      await refreshBootstrap({ keepPersonId: true });
      openDossierSheet();
      showToast('已删除记挂提醒');
    } catch (err) { showToast(err.message || '删除提醒失败'); }
  }));

  body.querySelectorAll('[data-cd-lead]').forEach((b) => b.addEventListener('click', async () => {
    const cd = p.care_days.find((x) => x.id === b.dataset.cdLead);
    if (!cd) return;
    const leadDays = b.dataset.leadArr.split(',').map(Number);
    try {
      await apiJson(`/reminders/${cd.id}`, {
        method: 'PATCH',
        headers: { 'If-Match': `"${cd.version}"` },
        body: { leadDays },
      });
      await refreshBootstrap({ keepPersonId: true });
      openDossierSheet();
      showToast(`提醒已调整为「${leadDaysLabel(leadDays)}」`);
    } catch (err) { showToast(err.message || '更新提前天数失败'); }
  }));

  // Fact Edit / Fade + Real Undo-Restore / Delete (MW-071, MW-072 & MW-089)
  body.querySelectorAll('[data-fact-edit]').forEach((b) => b.addEventListener('click', () => {
    state.dossierEditFactId = b.dataset.factEdit;
    openDossierSheet();
  }));
  body.querySelector('#btnCancelFactEdit')?.addEventListener('click', () => {
    state.dossierEditFactId = null;
    openDossierSheet();
  });
  const editFactForm = body.querySelector('#editFactForm');
  if (editFactForm) {
    const targetFact = p.facts.find((x) => x.id === editFactForm.dataset.editFactId);
    let editCatKey = targetFact ? (targetFact.categoryKey || factCategoryFromFact(targetFact, p.tier)) : 'preference';
    editFactForm.querySelectorAll('[data-edit-fact-cat]').forEach((btn) => {
      btn.addEventListener('click', () => {
        editCatKey = btn.dataset.editFactCat;
        editFactForm.querySelectorAll('[data-edit-fact-cat]').forEach((x) => {
          const active = x === btn;
          x.classList.toggle('is-active', active);
          x.setAttribute('aria-checked', active ? 'true' : 'false');
        });
      });
    });
    editFactForm.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (!targetFact) return;
      const content = (editFactForm.querySelector('#editFactContentInput')?.value || '').trim();
      if (!content) return;
      const spec = getFactCategorySpec(editCatKey);
      try {
        await apiJson(`/facts/${targetFact.id}`, {
          method: 'PATCH',
          headers: { 'If-Match': `"${targetFact.version}"` },
          body: { type: spec.type, polarity: spec.polarity, content },
        });
        state.dossierEditFactId = null;
        await refreshBootstrap({ keepPersonId: true });
        openDossierSheet();
        showToast(`✓ 已更新为「${spec.label}」玉签`);
      } catch (err) {
        showToast(err.message || '更新玉签失败');
      }
    });
  }

  body.querySelectorAll('[data-fact-fade]').forEach((b) => b.addEventListener('click', async () => {
    const f = p.facts.find((x) => x.id === b.dataset.factFade);
    if (!f) return;
    try {
      const updated = await apiJson(`/facts/${f.id}`, {
        method: 'PATCH',
        headers: { 'If-Match': `"${f.version}"` },
        body: { status: 'rejected' },
      });
      state.lastFadedFactByPerson.set(p.id, {
        id: f.id,
        version: updated?.version || (f.version + 1),
        kind: f.kind,
        text: f.text,
      });
      await refreshBootstrap({ keepPersonId: true });
      openDossierSheet();
      showToast('已淡忘此条玉签（可在档案中撤销恢复）');
    } catch (err) { showToast(err.message || '淡忘玉签失败'); }
  }));

  body.querySelector('#btnRestoreFadedFact')?.addEventListener('click', async () => {
    const faded = state.lastFadedFactByPerson.get(p.id);
    if (!faded) return;
    try {
      await apiJson(`/facts/${faded.id}`, {
        method: 'PATCH',
        headers: { 'If-Match': `"${faded.version}"` },
        body: { status: 'confirmed' },
      });
      state.lastFadedFactByPerson.delete(p.id);
      await refreshBootstrap({ keepPersonId: true });
      openDossierSheet();
      showToast('✓ 已撤销淡忘并恢复玉签');
    } catch (err) {
      state.lastFadedFactByPerson.delete(p.id);
      showToast(err.message || '恢复玉签失败');
    }
  });

  body.querySelectorAll('[data-fact-del]').forEach((b) => b.addEventListener('click', async () => {
    const f = p.facts.find((x) => x.id === b.dataset.factDel);
    if (!f) return;
    const ok = await openConfirmModal({
      title: '删除人物玉签',
      description: `确认永久删除「${f.kind} · ${f.text.slice(0, 36)}」？`,
      confirmLabel: '确认删除',
      cancelLabel: '保留',
      danger: true,
    });
    if (!ok) return;
    try {
      await apiJson(`/facts/${f.id}`, { method: 'DELETE' });
      if (state.dossierEditFactId === f.id) state.dossierEditFactId = null;
      await refreshBootstrap({ keepPersonId: true });
      openDossierSheet();
      showToast('已删除该条玉签');
    } catch (err) { showToast(err.message || '删除玉签失败'); }
  }));

  // Quick-Add Fact Form with Explicit Category Picker + Smart Taboo Auto-Detection (MW-071)
  const addFactForm = body.querySelector('#addFactForm');
  const newFactInput = body.querySelector('#newFactInput');
  const autoHintEl = body.querySelector('#newFactAutoHint');
  let selectedCatKey = defaultNewFactCat;
  let userManuallyPickedCat = false;

  const setActiveNewFactCat = (catKey, autoReason = '') => {
    selectedCatKey = catKey;
    body.querySelectorAll('[data-new-fact-cat]').forEach((btn) => {
      const active = btn.dataset.newFactCat === catKey;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-checked', active ? 'true' : 'false');
    });
    if (autoHintEl) autoHintEl.textContent = autoReason;
  };

  body.querySelectorAll('[data-new-fact-cat]').forEach((btn) => {
    btn.addEventListener('click', () => {
      userManuallyPickedCat = true;
      setActiveNewFactCat(btn.dataset.newFactCat, '');
    });
  });

  if (newFactInput) {
    newFactInput.addEventListener('input', () => {
      if (userManuallyPickedCat) return;
      const val = (newFactInput.value || '').trim();
      const detected = detectFactCategoryKey(val, p.tier);
      const spec = getFactCategorySpec(detected);
      const hint = val && detected !== defaultNewFactCat
        ? `已自动识别为「${spec.label}」（可轻点上方胶囊修改）`
        : '';
      setActiveNewFactCat(detected, hint);
    });
  }

  addFactForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    const txt = (newFactInput?.value || '').trim();
    if (!txt) return;
    if (!userManuallyPickedCat) {
      selectedCatKey = detectFactCategoryKey(txt, p.tier);
    }
    const spec = getFactCategorySpec(selectedCatKey);
    try {
      await apiJson(`/persons/${p.id}/facts`, {
        method: 'POST',
        body: { type: spec.type, polarity: spec.polarity, content: txt },
      });
      await refreshBootstrap({ keepPersonId: true });
      openDossierSheet();
      showToast(`✦ 已以「${spec.label}」加密落墨至人物玉签`);
    } catch (err) { showToast(err.message || '添加玉签失败'); }
  });

  if (!wasOpen) {
    openSheet('dossierSheet');
    // MW-110: Always reset Dossier scroll position to top when freshly opened
    body.scrollTop = 0;
    requestAnimationFrame(() => { body.scrollTop = 0; });
  } else {
    body.scrollTop = prevScrollTop;
  }
}

/* Sheet 2: 人物名册 + 72h 冷静区 + 待归属 + 新添人物 */
function openDirectorySheet(focusNew = false) {
  if (focusNew) state.showNewPersonForm = true;
  renderDirectorySheet();
  openSheet('directorySheet');
  const body = document.getElementById('directorySheetBody');
  if (body) body.scrollTop = 0;
}

function renderDirectorySheet() {
  const body = document.getElementById('directorySheetBody');
  const list = state.people.filter((p) => state.dirFilter === 'all' || p.tier === state.dirFilter);
  const coolingItems = state.inboxItems.filter((it) => it.kind === 'venting_hold');
  const pendingItems = state.inboxItems.filter((it) => it.kind !== 'venting_hold');

  const renderTierPickerHtml = (itemId) => {
    const chosen = state.inboxTierDraftById.get(itemId) || 'crystal';
    const opts = [
      { key: 'gold', label: '金箭' },
      { key: 'crystal', label: '水晶箭' },
      { key: 'silver', label: '银盾' },
    ];
    return `
      <div class="inbox-tier-picker" role="radiogroup" aria-label="选择新人物箭矢级别">
        <span class="inbox-tier-picker-label">建页级别：</span>
        ${opts.map((opt) => `
          <button class="s-pill inbox-tier-opt ${chosen === opt.key ? 'is-active' : ''}" data-inbox-tier-for="${escapeHtml(itemId)}" data-tier-val="${opt.key}" type="button" role="radio" aria-checked="${chosen === opt.key ? 'true' : 'false'}">${opt.label}</button>
        `).join('')}
      </div>
    `;
  };

  const pendingInboxHtml = pendingItems.length ? pendingItems.map((it) => {
    const existingPerson = it.personId
      ? state.people.find((x) => x.id === it.personId)
      : (it.personName ? state.people.find((x) => x.name === it.personName) : null);
    const itemFacts = Array.isArray(it.facts) ? it.facts : [];
    const isConflict = it.kind === 'fact_conflict' || itemFacts.some((f) => f.pendingReason === 'polarity_flip');
    const isFactConfirm =
      it.kind === 'fact_confirm'
      || it.kind === 'fact_conflict'
      || (Boolean(existingPerson) && it.kind !== 'new_person_confirm' && it.kind !== 'provisional_person' && it.kind !== 'person_disambiguation');
    const candidates = Array.isArray(it.candidatePersons) ? it.candidatePersons : [];
    const isDisambig = it.kind === 'person_disambiguation';
    const labelTarget = it.personName || existingPerson?.name || it.mention || '新人物';
    const isSilverItem = Boolean(
      (existingPerson && isSilverPerson(existingPerson))
      || candidates.some((c) => c.tier === 'silver'),
    );
    const itemVeiled = isSilverItem && !state.shieldGlobalOpen && !state.inboxRevealedIds.has(it.id);

    const renderInboxContentBlock = (fallbackText) => {
      if (itemVeiled) {
        return `
          <div class="fluted-veil-box is-veiled is-compact">
            <div class="fluted-raw-text">银盾边界待核对留痕 · 轻触展开查看</div>
            <div class="fluted-glass-overlay">
              <span style="font-size:12px;color:#243445;font-weight:500;">银盾边界待核对留痕 · 轻触展开查看</span>
              <button class="fluted-unveil-btn" data-inbox-unveil="${escapeHtml(it.id)}" type="button">展开查看</button>
            </div>
          </div>
        `;
      }
      const rawSummary = String(it.summary || fallbackText || '');
      const isLongSummary = rawSummary.length > 56;
      const isSummaryExpanded = state.expandedInboxIds.has(it.id);
      const factsHtml = itemFacts.length
        ? `<div class="inbox-facts-preview">${itemFacts.map((f) => {
            const isTaboo = f.type === 'taboo' || f.polarity === 'negative';
            return `<div class="inbox-fact-line"><span class="fact-kind-badge ${isTaboo ? 'is-taboo' : ''}">${escapeHtml(factDisplayLabel(f))}</span><span>${escapeHtml(f.content || '')}</span></div>`;
          }).join('')}</div>`
        : '';
      const reveilBtn = isSilverItem
        ? `<button class="s-pill" data-inbox-reveil="${escapeHtml(it.id)}" type="button" style="width:fit-content;height:24px;font-size:11px;">收起留痕</button>`
        : '';
      return `
        <div class="inbox-summary-text ${isLongSummary && !isSummaryExpanded ? 'is-clamped' : ''}" data-inbox-expand="${escapeHtml(it.id)}">${escapeHtml(rawSummary)}</div>
        ${isLongSummary ? `<button class="inbox-expand-link" data-inbox-expand="${escapeHtml(it.id)}" type="button" aria-expanded="${isSummaryExpanded ? 'true' : 'false'}">${isSummaryExpanded ? '收起全文 ▴' : '展开全文 ▾'}</button>` : ''}
        ${factsHtml}${reveilBtn}
      `;
    };

    if (isFactConfirm) {
      return `
        <div class="s-card inbox-card ${isConflict ? 'is-conflict-card' : ''}" data-inbox-kind="${escapeHtml(it.kind)}">
          <div class="s-label">
            <span>${isConflict ? '⚡ 事实冲突核对' : '待确认档案玉签'}</span>
            <span>${escapeHtml(labelTarget)}</span>
          </div>
          ${renderInboxContentBlock(isConflict ? '新记录与既有档案存在相反偏好或变动，请确认是否更新覆盖。' : '请核对以下提取内容是否写入档案。')}
          <div class="s-pill-row">
            <button class="s-pill is-active" data-inbox-confirm="${escapeHtml(it.id)}" data-inbox-person-id="${escapeHtml(it.personId || '')}" data-inbox-name="${escapeHtml(labelTarget)}" type="button">${isConflict ? '确认更新覆盖' : '确认入档'}</button>
            <button class="s-pill" data-inbox-keep="${escapeHtml(it.id)}" type="button">仅留作手帐</button>
            <button class="s-pill" data-inbox-discard="${escapeHtml(it.id)}" type="button">忽略</button>
          </div>
        </div>
      `;
    }

    if (isDisambig) {
      return `
        <div class="s-card inbox-card is-disambig-card" data-inbox-kind="person_disambiguation">
          <div class="s-label"><span>同名消歧 · 选择归属</span><span>${escapeHtml(it.mention || labelTarget)}</span></div>
          ${renderInboxContentBlock('检测到多位同名或相近称呼人物，请选择本次记录归属对象。')}
          ${candidates.length ? `
            <div class="s-pill-row" role="group" aria-label="候选人物列表">
              ${candidates.slice(0, 6).map((cand) => {
                const candTier = TIER_META[cand.tier]?.label || '';
                return `<button class="s-pill is-active" data-inbox-assign="${escapeHtml(it.id)}" data-target-pid="${escapeHtml(cand.personId)}" data-target-name="${escapeHtml(cand.displayName || '人物')}" type="button">归属「${escapeHtml(cand.displayName || '人物')}」${candTier ? ` · ${escapeHtml(candTier)}` : ''}</button>`;
              }).join('')}
            </div>
          ` : ''}
          ${renderTierPickerHtml(it.id)}
          <div class="s-pill-row">
            <button class="s-pill" data-inbox-create="${escapeHtml(it.id)}" data-inbox-name="${escapeHtml(it.mention || '新人物')}" type="button">新建人物并归档</button>
            <button class="s-pill" data-inbox-discard="${escapeHtml(it.id)}" type="button">暂不归档</button>
          </div>
        </div>
      `;
    }

    return `
      <div class="s-card inbox-card is-new-person-card" data-inbox-kind="${escapeHtml(it.kind || 'new_person_confirm')}">
        <div class="s-label"><span>待确认新人物</span><span>${escapeHtml(it.mention || '新人物')}</span></div>
        ${renderInboxContentBlock('')}
        ${renderTierPickerHtml(it.id)}
        <div class="s-pill-row">
          <button class="s-pill is-active" data-inbox-create="${escapeHtml(it.id)}" data-inbox-name="${escapeHtml(it.mention || '新人物')}" type="button">新建人物并归档</button>
          <button class="s-pill" data-inbox-discard="${escapeHtml(it.id)}" type="button">暂不归档</button>
        </div>
      </div>
    `;
  }).join('') : '';

  body.innerHTML = `
    ${state.showNewPersonForm ? `
      <form class="s-card" id="newPersonForm">
        <div class="s-label"><span>新添一页手帐人物</span><button type="button" id="btnCancelNewP" aria-label="收起新建人物表单" style="opacity:0.78;">收起</button></div>
        <input class="s-field-input" id="newPName" type="text" aria-label="人物姓名" placeholder="姓名（例如：妈妈 / 表姨 / 张学长）" required />
        <input class="s-field-input" id="newPRole" type="text" aria-label="关系身份" placeholder="关系身份（选填，如：母亲 / 伴侣 / 项目同事）" />
        <input class="s-field-input" id="newPMemo" type="text" aria-label="初印象或小习惯" placeholder="一句初印象或小习惯（选填）" />
        <div class="s-pill-row" id="newPTierRow" role="radiogroup" aria-label="选择人物箭矢级别">
          <button class="s-pill is-active" data-new-tier="gold" type="button" role="radio" aria-checked="true">金箭 · 记爱</button>
          <button class="s-pill" data-new-tier="crystal" type="button" role="radio" aria-checked="false">水晶箭 · 记繁琐</button>
          <button class="s-pill" data-new-tier="silver" type="button" role="radio" aria-checked="false">银盾 · 边界</button>
        </div>
        <button class="s-btn-primary" type="submit">添入名册并建页</button>
      </form>
    ` : ''}

    <!-- MW-123: Place pending Inbox items ABOVE the long person list so actionable items are NEVER clipped at bottom -->
    <div id="dirInboxAnchor"></div>
    ${pendingInboxHtml}

    <div class="s-pill-row" role="tablist" aria-label="人物级别筛选">
      <button class="s-pill ${state.dirFilter === 'all' ? 'is-active' : ''}" data-df="all" role="tab" aria-selected="${state.dirFilter === 'all' ? 'true' : 'false'}" type="button">全部 (${state.people.length})</button>
      <button class="s-pill ${state.dirFilter === 'gold' ? 'is-active' : ''}" data-df="gold" role="tab" aria-selected="${state.dirFilter === 'gold' ? 'true' : 'false'}" type="button">金箭 (${state.people.filter((x) => x.tier === 'gold').length})</button>
      <button class="s-pill ${state.dirFilter === 'crystal' ? 'is-active' : ''}" data-df="crystal" role="tab" aria-selected="${state.dirFilter === 'crystal' ? 'true' : 'false'}" type="button">水晶箭 (${state.people.filter((x) => x.tier === 'crystal').length})</button>
      <button class="s-pill ${state.dirFilter === 'silver' ? 'is-active' : ''}" data-df="silver" role="tab" aria-selected="${state.dirFilter === 'silver' ? 'true' : 'false'}" type="button">银盾 (${state.people.filter((x) => x.tier === 'silver').length})</button>
    </div>

    <div style="display:flex;flex-direction:column;gap:8px;">
      ${list.map((p) => {
        const isSilver = isSilverPerson(p);
        const imgUrl = !isSilver && p.mainPhotoUrl ? sanitizeImageUrl(p.mainPhotoUrl) : '';
        const previewTxt = isSilver && isSilverPersonVeiled(p)
          ? `银盾边界留痕已收起 · ${p.records.length} 条记录`
          : (p.shortMemo || p.contextSub || `${p.records.length} 条记录`);
        return `
          <button class="dir-person-row ${p.id === state.personId ? 'is-active' : ''}" data-pick-person="${escapeHtml(p.id)}" type="button">
            <span class="dir-avatar">${imgUrl ? `<img src="${escapeHtml(imgUrl)}" alt="" />` : escapeHtml(p.initial || p.name.slice(0, 1))}</span>
            <span style="flex:1;min-width:0;">
              <div style="display:flex;align-items:center;gap:6px;">
                <strong style="font-size:14px;">${escapeHtml(p.name)}</strong>
                <span style="font-size:11px;opacity:0.78;">${escapeHtml(p.role)}</span>
              </div>
              <div style="font-size:11.5px;opacity:0.78;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:2px;">${escapeHtml(previewTxt)}</div>
            </span>
            <span style="font-size:11.5px;opacity:0.78;">${p.records.length} 页 ›</span>
          </button>
        `;
      }).join('')}
    </div>

    <div class="s-card" id="dirCoolingCard">
      <div class="s-label"><span>72h 冷静区 · 金箭关系保护</span><span>${coolingItems.length} 条</span></div>
      ${coolingItems.length ? coolingItems.map((cz) => {
        const remText = formatCoolingRemaining(cz.expiresAt, cz.createdAt);
        const czOwner = cz.personId
          ? state.people.find((x) => x.id === cz.personId)
          : (cz.personName ? state.people.find((x) => x.name === cz.personName) : null);
        const czVeiled = Boolean(czOwner && isSilverPerson(czOwner)) && !state.shieldGlobalOpen && !state.inboxRevealedIds.has(cz.id);
        return `
          <div class="inbox-cooling-item" data-cooling-id="${escapeHtml(cz.id)}" style="font-size:12.5px;line-height:1.58;opacity:0.92;padding-top:6px;">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;font-size:11.5px;margin-bottom:4px;">
              <span style="opacity:0.80;">${escapeHtml(cz.personName || '金箭保护')} · 72h 情绪缓冲</span>
              <span class="inbox-cooling-countdown" data-expires-at="${escapeHtml(cz.expiresAt || '')}">${escapeHtml(remText)}</span>
            </div>
            ${czVeiled ? `
              <div class="fluted-veil-box is-veiled is-compact">
                <div class="fluted-raw-text">银盾边界待核对留痕 · 轻触展开查看</div>
                <div class="fluted-glass-overlay">
                  <span style="font-size:12px;color:#243445;font-weight:500;">银盾边界待核对留痕 · 轻触展开查看</span>
                  <button class="fluted-unveil-btn" data-inbox-unveil="${escapeHtml(cz.id)}" type="button">展开查看</button>
                </div>
              </div>
            ` : `<div>${escapeHtml(cz.summary || '')}</div>`}
            <div class="s-pill-row" style="margin-top:8px;">
              <button class="s-pill" data-inbox-discard="${escapeHtml(cz.id)}" type="button">释怀淡忘</button>
              <button class="s-pill" data-inbox-keep="${escapeHtml(cz.id)}" type="button">仍写入手帐</button>
            </div>
          </div>
        `;
      }).join('') : `<div style="font-size:12.5px;opacity:0.78;">当前无情绪气话暂存，你的关系档案保持温润清澈。</div>`}
    </div>
  `;

  body.querySelectorAll('[data-df]').forEach((b) => b.addEventListener('click', () => { state.dirFilter = b.dataset.df; renderDirectorySheet(); }));
  body.querySelectorAll('[data-pick-person]').forEach((b) => b.addEventListener('click', () => { selectPerson(b.dataset.pickPerson); closeAllSheets(); }));
  body.querySelectorAll('[data-inbox-expand]').forEach((el) => el.addEventListener('click', () => {
    const iid = el.dataset.inboxExpand;
    if (state.expandedInboxIds.has(iid)) state.expandedInboxIds.delete(iid);
    else state.expandedInboxIds.add(iid);
    renderDirectorySheet();
  }));
  body.querySelectorAll('[data-inbox-unveil]').forEach((b) => b.addEventListener('click', () => {
    state.inboxRevealedIds.add(b.dataset.inboxUnveil);
    renderDirectorySheet();
  }));
  body.querySelectorAll('[data-inbox-reveil]').forEach((b) => b.addEventListener('click', () => {
    state.inboxRevealedIds.delete(b.dataset.inboxReveil);
    renderDirectorySheet();
  }));
  body.querySelectorAll('[data-inbox-tier-for]').forEach((b) => b.addEventListener('click', () => {
    const iid = b.dataset.inboxTierFor;
    const tv = b.dataset.tierVal || 'crystal';
    state.inboxTierDraftById.set(iid, tv);
    body.querySelectorAll(`[data-inbox-tier-for="${CSS.escape ? CSS.escape(iid) : iid}"]`).forEach((btn) => {
      const act = btn.dataset.tierVal === tv;
      btn.classList.toggle('is-active', act);
      btn.setAttribute('aria-checked', act ? 'true' : 'false');
    });
  }));
  body.querySelectorAll('[data-inbox-discard]').forEach((b) => b.addEventListener('click', async () => {
    try {
      await apiJson(`/inbox/${b.dataset.inboxDiscard}:resolve`, { method: 'POST', body: { action: 'discard' } });
      state.inboxTierDraftById.delete(b.dataset.inboxDiscard);
      await refreshBootstrap({ keepPersonId: true });
      renderDirectorySheet();
      showToast('已释怀移除');
    } catch (err) { showToast(err.message || '操作失败'); }
  }));
  body.querySelectorAll('[data-inbox-keep]').forEach((b) => b.addEventListener('click', async () => {
    try {
      await apiJson(`/inbox/${b.dataset.inboxKeep}:resolve`, { method: 'POST', body: { action: 'keep_as_note' } });
      state.inboxTierDraftById.delete(b.dataset.inboxKeep);
      await refreshBootstrap({ keepPersonId: true });
      renderDirectorySheet();
      showToast('已转入正式手帐');
    } catch (err) { showToast(err.message || '操作失败'); }
  }));
  body.querySelectorAll('[data-inbox-confirm]').forEach((b) => b.addEventListener('click', async () => {
    try {
      const payload = { action: 'confirm' };
      if (b.dataset.inboxPersonId) payload.targetPersonId = b.dataset.inboxPersonId;
      await apiJson(`/inbox/${b.dataset.inboxConfirm}:resolve`, {
        method: 'POST',
        body: payload,
      });
      await refreshBootstrap({ keepPersonId: true });
      renderDirectorySheet();
      showToast(`已确认入档至「${b.dataset.inboxName || '人物档案'}」`);
    } catch (err) { showToast(err.message || '确认入档失败'); }
  }));
  body.querySelectorAll('[data-inbox-assign]').forEach((b) => b.addEventListener('click', async () => {
    try {
      await apiJson(`/inbox/${b.dataset.inboxAssign}:resolve`, {
        method: 'POST',
        body: { action: 'assign_person', targetPersonId: b.dataset.targetPid },
      });
      state.inboxTierDraftById.delete(b.dataset.inboxAssign);
      await refreshBootstrap({ keepPersonId: true });
      renderDirectorySheet();
      showToast(`已归属至「${b.dataset.targetName || '人物档案'}」`);
    } catch (err) { showToast(err.message || '归属失败'); }
  }));
  body.querySelectorAll('[data-inbox-create]').forEach((b) => b.addEventListener('click', async () => {
    const iid = b.dataset.inboxCreate;
    const chosenTier = state.inboxTierDraftById.get(iid) || 'crystal';
    try {
      await apiJson(`/inbox/${iid}:resolve`, {
        method: 'POST',
        body: { action: 'create_person', displayName: b.dataset.inboxName, tier: chosenTier },
      });
      state.inboxTierDraftById.delete(iid);
      await refreshBootstrap({ keepPersonId: false });
      renderDirectorySheet();
      showToast(`已以「${TIER_META[chosenTier]?.label || '水晶箭'}」为「${b.dataset.inboxName}」建页并归档`);
    } catch (err) { showToast(err.message || '建页失败'); }
  }));

  const form = body.querySelector('#newPersonForm');
  if (form) {
    let chosenTier = 'gold';
    attachImeEnterGuard(form.querySelector('#newPName'));
    attachImeEnterGuard(form.querySelector('#newPRole'));
    attachImeEnterGuard(form.querySelector('#newPMemo'));
    form.querySelector('#btnCancelNewP').addEventListener('click', () => { state.showNewPersonForm = false; renderDirectorySheet(); });
    form.querySelectorAll('[data-new-tier]').forEach((tb) => tb.addEventListener('click', () => {
      chosenTier = tb.dataset.newTier;
      form.querySelectorAll('[data-new-tier]').forEach((x) => {
        const act = x === tb;
        x.classList.toggle('is-active', act);
        x.setAttribute('aria-checked', act ? 'true' : 'false');
      });
    }));
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const nm = form.querySelector('#newPName').value.trim();
      const rl = form.querySelector('#newPRole').value.trim();
      const mm = form.querySelector('#newPMemo').value.trim();
      if (!nm) return;
      try {
        const created = await apiJson('/persons', {
          method: 'POST',
          body: { nameCn: nm, roleTag: rl || '手帐人物', shortMemo: mm, tier: chosenTier },
        });
        state.showNewPersonForm = false;
        await refreshBootstrap({ keepPersonId: false });
        if (created?.id) selectPerson(created.id);
        closeAllSheets();
        showToast(`已为「${nm}」建页并写入加密库`);
      } catch (err) {
        showToast(err.message || '新建人物失败');
      }
    });
  }
  renderDirectoryBadge();
}

/* Sheet 3: 轻声记一笔 (3-Mode Contract: Real Voice / WeChat OCR & Chat / Photo / Care Reminder — MW-073 & MW-074) */
function stopCaptureWave() {
  if (state.capWaveRaf) {
    cancelAnimationFrame(state.capWaveRaf);
    state.capWaveRaf = null;
  }
}

function drawCaptureWaveIdle() {
  const cv = document.getElementById('capWaveCv');
  if (!cv) return;
  const ctx = cv.getContext('2d');
  if (!ctx) return;
  const p = currentPerson();
  const isLight = state.lighting !== 'evening' && (!p || p.tier === 'silver' || !p.mainPhotoUrl);
  const W = cv.width, H = cv.height;
  ctx.clearRect(0, 0, W, H);
  const bars = 46, gap = W / bars;
  ctx.fillStyle = isLight ? 'rgba(32,52,74,0.18)' : 'rgba(255,250,242,0.22)';
  for (let i = 0; i < bars; i++) {
    const bh = 4 + (i % 3 === 0 ? 3 : 0);
    ctx.beginPath();
    ctx.roundRect(i * gap + 2, (H - bh) / 2, Math.max(3, gap - 5), bh, 3);
    ctx.fill();
  }
}

function startCaptureWave() {
  stopCaptureWave();
  // MW-073: NEVER spin #capWaveCv when NOT in Voice mode or when idle!
  if (state.capMode !== 'voice' || !state.capVoice.recording) {
    if (state.capMode === 'voice') drawCaptureWaveIdle();
    return;
  }
  const cv = document.getElementById('capWaveCv');
  if (!cv) return;
  const ctx = cv.getContext('2d');
  if (!ctx) return;
  const warm = getComputedStyle(document.documentElement).getPropertyValue('--real-warm').trim() || '#E5BC8B';
  const p = currentPerson();
  const isLight = state.lighting !== 'evening' && (!p || p.tier === 'silver' || !p.mainPhotoUrl);
  let phase = 0;
  let lastTs = 0;
  const draw = (ts = 0) => {
    if (state.capMode !== 'voice' || !state.capVoice.recording) {
      state.capWaveRaf = null;
      if (state.capMode === 'voice') drawCaptureWaveIdle();
      return;
    }
    if (!lastTs || ts - lastTs >= 50) {
      lastTs = ts;
      const W = cv.width, H = cv.height;
      ctx.clearRect(0, 0, W, H);
      const bars = 46, gap = W / bars;
      const energy = Math.max(0.28, Math.min(1, 0.35 + (state.capVoice.rms || 0) * 0.65));
      for (let i = 0; i < bars; i++) {
        const amp = (0.22 + 0.68 * Math.abs(Math.sin(phase + i * 0.34) * Math.cos(phase * 0.5 + i * 0.17))) * energy;
        const bh = Math.max(5, amp * (H - 10));
        ctx.fillStyle = i % 4 === 0 ? warm : (isLight ? 'rgba(32,52,74,0.28)' : 'rgba(255,250,242,0.42)');
        ctx.beginPath();
        ctx.roundRect(i * gap + 2, (H - bh) / 2, Math.max(3, gap - 5), bh, 3);
        ctx.fill();
      }
      phase += 0.16;
    }
    state.capWaveRaf = requestAnimationFrame(draw);
  };
  state.capWaveRaf = requestAnimationFrame(draw);
}

function syncCaptureVoiceUi(customStatus = '') {
  const cvState = state.capVoice;
  const btn = document.getElementById('btnCapVoiceToggle');
  const statusEl = document.getElementById('capVoiceStatus');
  if (btn) {
    btn.classList.toggle('is-active', Boolean(cvState.recording));
    btn.classList.toggle('is-recording', Boolean(cvState.recording));
    btn.textContent = cvState.recording ? '■ 停止录音' : '🎙 开始录音';
    btn.setAttribute('aria-pressed', cvState.recording ? 'true' : 'false');
  }
  if (statusEl) {
    if (customStatus) {
      statusEl.textContent = customStatus;
    } else if (cvState.recording) {
      const elapsed = cvState.startedAt ? Math.max(0, Math.floor((Date.now() - cvState.startedAt) / 1000)) : 0;
      statusEl.textContent = `正在录音转写 ${formatClockSeconds(elapsed)} · 点击「停止录音」结束`;
    } else if (cvState.recordedBlob || cvState.nativeAudioUrl) {
      statusEl.textContent = '✓ 已录制语音声囊 · 点击下方按钮加密入账';
    } else {
      statusEl.textContent = '点击开始实时录音转写，或直接下方手动键入';
    }
  }
}

function stopCaptureVoice({ keepBlob = false, skipCancelBridge = false } = {}) {
  const cvState = state.capVoice;
  const prevSessionId = cvState.sessionId;
  const wasNative = cvState.mode === 'ios_native';
  cvState.recording = false;
  cvState.rms = 0;
  if (cvState.timerIv) {
    clearInterval(cvState.timerIv);
    cvState.timerIv = null;
  }
  if (cvState.speechRec) {
    const rec = cvState.speechRec;
    cvState.speechRec = null;
    try { rec.onresult = null; rec.onerror = null; rec.onend = null; } catch (err) { logDebugError('stopCaptureVoice.clearRec', err); }
    try { keepBlob ? rec.stop() : rec.abort(); } catch (err) { logDebugError('stopCaptureVoice.stopRec', err); }
  }
  if (cvState.mediaRecorder) {
    const mr = cvState.mediaRecorder;
    cvState.mediaRecorder = null;
    try {
      if (mr.state !== 'inactive') mr.stop();
    } catch (err) {
      logDebugError('stopCaptureVoice.stopRecorder', err);
    }
  }
  if (cvState.mediaStream) {
    try {
      cvState.mediaStream.getTracks().forEach((tr) => tr.stop());
    } catch (err) {
      logDebugError('stopCaptureVoice.stopStream', err);
    }
    cvState.mediaStream = null;
  }
  if (wasNative && !skipCancelBridge && prevSessionId && !keepBlob) {
    cancelNativeSpeech(prevSessionId);
  }
  if (isNativeIos() && wasNative) {
    setNativeIdleTimer(false);
  }
  if (!keepBlob) {
    cvState.mode = 'idle';
    cvState.sessionId = null;
    cvState.startedAt = 0;
    cvState.recordedChunks = [];
    cvState.recordedBlob = null;
    cvState.nativeAudioUrl = null;
    cvState.committedText = '';
    if (typeof cvState.finalResolver === 'function') {
      const done = cvState.finalResolver;
      cvState.finalResolver = null;
      done(null);
    }
  }
  stopCaptureWave();
  if (state.capMode === 'voice') drawCaptureWaveIdle();
  syncCaptureVoiceUi();
}

function startCaptureVoice() {
  stopCaptureVoice({ keepBlob: false });
  const cvState = state.capVoice;
  cvState.recording = true;
  cvState.startedAt = Date.now();
  cvState.sessionId = makeUuid();
  cvState.committedText = (document.getElementById('capTextarea')?.value || '').trim();
  cvState.recordedChunks = [];
  cvState.recordedBlob = null;
  cvState.nativeAudioUrl = null;

  cvState.timerIv = setInterval(() => {
    if (cvState.recording) syncCaptureVoiceUi();
  }, 500);

  if (isNativeIos() && hasNativeChannel('mwSpeech')) {
    cvState.mode = 'ios_native';
    setNativeIdleTimer(true);
    const contextualStrings = state.people.map((x) => x.name).filter(Boolean).slice(0, 60);
    const ok = startNativeSpeech({
      sessionId: cvState.sessionId,
      mode: 'capture',
      locale: 'zh-CN',
      contextualStrings,
      recordAudio: true,
      maxDurationSec: 120,
      preferOnDevice: true,
    });
    if (!ok) {
      stopCaptureVoice({ keepBlob: false });
      syncCaptureVoiceUi('原生麦克风暂不可用，请直接下方键入文字速记');
      return;
    }
    syncCaptureVoiceUi();
    startCaptureWave();
    return;
  }

  const SpeechRecCtor = typeof window !== 'undefined'
    ? (window.SpeechRecognition || window.webkitSpeechRecognition || null)
    : null;
  let startedAny = false;

  if (SpeechRecCtor) {
    try {
      const rec = new SpeechRecCtor();
      rec.lang = 'zh-CN';
      rec.continuous = true;
      rec.interimResults = true;
      cvState.speechRec = rec;
      const basePrefix = cvState.committedText ? `${cvState.committedText} ` : '';
      let sessionFinal = '';
      rec.onresult = (event) => {
        if (!cvState.recording) return;
        let interimSeg = '';
        for (let i = event.resultIndex; i < event.results.length; i += 1) {
          const chunk = event.results[i]?.[0]?.transcript || '';
          if (event.results[i].isFinal) sessionFinal += chunk;
          else interimSeg += chunk;
        }
        const ta = document.getElementById('capTextarea');
        const combined = `${basePrefix}${sessionFinal}${interimSeg}`.trim();
        if (ta && combined) {
          ta.value = combined;
          updateCapturePreview();
        }
        cvState.rms = Math.min(1, 0.35 + (interimSeg ? 0.55 : 0.25));
      };
      rec.onerror = () => {
        if (!cvState.recording) return;
        if (!cvState.mediaRecorder) {
          stopCaptureVoice({ keepBlob: false });
          syncCaptureVoiceUi('当前浏览器未授权语音识别，已切回手动键入速记');
        }
      };
      rec.onend = () => {
        cvState.rms = 0;
        if (cvState.recording && !cvState.mediaRecorder) {
          stopCaptureVoice({ keepBlob: true });
        }
      };
      rec.start();
      startedAny = true;
      cvState.mode = 'web_asr';
    } catch (err) {
      logDebugError('startCaptureVoice.speechRec', err);
      cvState.speechRec = null;
    }
  }

  if (typeof navigator !== 'undefined' && navigator.mediaDevices?.getUserMedia && typeof MediaRecorder !== 'undefined') {
    navigator.mediaDevices.getUserMedia({ audio: true }).then((stream) => {
      if (!cvState.recording) {
        stream.getTracks().forEach((tr) => tr.stop());
        return;
      }
      cvState.mediaStream = stream;
      cvState.recordedChunks = [];
      const candidates = ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4', 'audio/ogg;codecs=opus'];
      const chosenMime = candidates.find((m) => {
        try { return MediaRecorder.isTypeSupported(m); } catch (err) { logDebugError('captureVoice.mimeCheck', err); return false; }
      }) || '';
      const mr = chosenMime ? new MediaRecorder(stream, { mimeType: chosenMime }) : new MediaRecorder(stream);
      cvState.mediaRecorder = mr;
      mr.ondataavailable = (ev) => {
        if (ev.data && ev.data.size > 0) cvState.recordedChunks.push(ev.data);
      };
      mr.onstop = () => {
        if (cvState.recordedChunks.length) {
          cvState.recordedBlob = new Blob(cvState.recordedChunks, { type: mr.mimeType || chosenMime || 'audio/webm' });
          updateCapturePreview();
          syncCaptureVoiceUi();
        }
      };
      mr.start(250);
      cvState.mode = 'web_asr';
      syncCaptureVoiceUi();
      startCaptureWave();
    }).catch((err) => {
      logDebugError('startCaptureVoice.getUserMedia', err);
      if (!startedAny) {
        stopCaptureVoice({ keepBlob: false });
        syncCaptureVoiceUi('当前环境无可用麦克风，可直接下方键入文字速记');
      }
    });
  } else if (!startedAny) {
    stopCaptureVoice({ keepBlob: false });
    syncCaptureVoiceUi('当前浏览器不支持录音转写，请直接下方键入文字速记');
    return;
  }

  syncCaptureVoiceUi();
  startCaptureWave();
}

function toggleCaptureVoice() {
  if (state.capVoice.recording) {
    stopCaptureVoice({ keepBlob: true, skipCancelBridge: true });
    if (state.capVoice.mode === 'ios_native' && state.capVoice.sessionId) {
      stopNativeSpeech(state.capVoice.sessionId);
    }
  } else {
    startCaptureVoice();
  }
}

function clearCaptureWechatFile() {
  if (state.capWechatPreviewUrl) {
    try { URL.revokeObjectURL(state.capWechatPreviewUrl); } catch (err) { logDebugError('clearCaptureWechatFile.revoke', err); }
    state.objectUrls.delete(state.capWechatPreviewUrl);
    state.capWechatPreviewUrl = null;
  }
  state.capWechatFile = null;
  const inp = document.getElementById('capWechatFileInput');
  if (inp) inp.value = '';
  const img = document.getElementById('capWechatPreviewImg');
  if (img) {
    img.removeAttribute('src');
    img.hidden = true;
  }
  const nameEl = document.getElementById('capWechatFileName');
  if (nameEl) nameEl.textContent = '可上传微信聊天截图（智能 OCR 拆解对话），或直接下方粘贴文本';
  const clearBtn = document.getElementById('btnClearWechatFile');
  if (clearBtn) clearBtn.hidden = true;
}

function setCaptureWechatFile(file) {
  clearCaptureWechatFile();
  if (!file) {
    updateCapturePreview();
    return;
  }
  state.capWechatFile = file;
  const nameEl = document.getElementById('capWechatFileName');
  if (nameEl) nameEl.textContent = `✓ 已选微信截图：${file.name || 'wechat_screenshot.jpg'}`;
  const clearBtn = document.getElementById('btnClearWechatFile');
  if (clearBtn) clearBtn.hidden = false;
  try {
    const objUrl = URL.createObjectURL(file);
    state.capWechatPreviewUrl = objUrl;
    state.objectUrls.add(objUrl);
    const img = document.getElementById('capWechatPreviewImg');
    if (img) {
      img.src = objUrl;
      img.hidden = false;
    }
  } catch (err) {
    logDebugError('setCaptureWechatFile.preview', err);
  }
  updateCapturePreview();
}

function syncCaptureCareDateFromText(txt) {
  const dateInp = document.getElementById('capReminderDate');
  const hintEl = document.getElementById('capReminderDateHint');
  if (!dateInp) return;
  const tomorrowIso = formatLocalIsoDate(getDefaultFutureSolarDate(1));
  if (!dateInp.value) {
    dateInp.value = tomorrowIso;
  }
  const parsed = parseChineseReminderDate(txt);
  if (parsed && !state.capReminderDateManual) {
    dateInp.value = parsed.iso;
    if (hintEl) hintEl.textContent = `已从文本识别「${parsed.matched}」→ ${parsed.iso}（可手动调整）`;
  } else if (state.capReminderDateManual) {
    if (hintEl) hintEl.textContent = `已手动选定提醒日：${dateInp.value || tomorrowIso}`;
  } else if (hintEl) {
    hintEl.textContent = `默认明天（${tomorrowIso}）· 支持自动识别「12月25日」「明天」等日期`;
  }
}

function updateCapturePreview() {
  const p = currentPerson();
  if (!p) return;
  const isSilver = isSilverPerson(p);
  const photoModeBtn = document.querySelector('#captureSheet [data-cap-mode="photo"]');
  const silverNotice = document.getElementById('capSilverPhotoNotice');
  if (photoModeBtn) {
    photoModeBtn.disabled = isSilver;
    photoModeBtn.setAttribute('aria-disabled', isSilver ? 'true' : 'false');
    photoModeBtn.title = isSilver ? '银盾模式严格零照片以守护心理边界' : '';
  }
  if (silverNotice) {
    silverNotice.hidden = !isSilver;
  }
  if (isSilver && state.capMode === 'photo') {
    state.capMode = 'voice';
  }

  document.querySelectorAll('#captureSheet [data-cap-mode]').forEach((x) => {
    const act = x.dataset.capMode === state.capMode;
    x.classList.toggle('is-active', act);
    x.setAttribute('aria-selected', act ? 'true' : 'false');
  });

  // MW-073: Mode-specific panels & strictly STOP #capWaveCv when NOT in Voice mode!
  const voicePanel = document.getElementById('capVoicePanel');
  const wechatDrop = document.getElementById('capWechatDrop');
  const carePanel = document.getElementById('capCarePanel');
  const photoDrop = document.getElementById('capPhotoDrop');

  if (state.capMode !== 'voice') {
    if (state.capVoice.recording) stopCaptureVoice({ keepBlob: false });
    stopCaptureWave();
  }
  if (voicePanel) voicePanel.hidden = state.capMode !== 'voice';
  if (wechatDrop) wechatDrop.hidden = state.capMode !== 'wechat';
  if (carePanel) carePanel.hidden = state.capMode !== 'care';
  if (photoDrop) photoDrop.classList.toggle('is-show', !isSilver && state.capMode === 'photo');

  if (state.capMode === 'voice') {
    if (state.capVoice.recording) startCaptureWave();
    else drawCaptureWaveIdle();
    syncCaptureVoiceUi();
  }

  const capTa = document.getElementById('capTextarea');
  if (capTa) {
    capTa.placeholder = state.capMode === 'photo'
      ? '为这张照片写一段背面文字（正面留白，翻转照片即可阅读）…'
      : '随口说一句、粘贴一段微信聊天，或为照片写一句轻声备注…';
  }

  const txt = (capTa?.value || '').trim();
  if (state.capMode === 'care') {
    syncCaptureCareDateFromText(txt);
  }

  const hits = state.people.filter((x) => txt && txt.includes(x.name));
  const pv = document.getElementById('capAiRoutePreview');
  const hasRealVoice = Boolean(state.capVoice.recording || state.capVoice.recordedBlob || state.capVoice.nativeAudioUrl);
  const wechatInput = document.getElementById('capWechatFileInput');
  const hasWechatShot = Boolean(state.capWechatFile || (wechatInput && wechatInput.files && wechatInput.files[0]));

  const modeLbl =
    state.capMode === 'voice' ? (hasRealVoice ? '语音声囊' : '文字速记卡')
      : state.capMode === 'wechat' ? (hasWechatShot ? '微信截图 OCR 拆解卡' : '微信对话拆解卡')
        : state.capMode === 'photo' ? '相片票根卡（文字存背面）'
          : `记挂提醒（${document.getElementById('capReminderDate')?.value || formatLocalIsoDate(getDefaultFutureSolarDate(1))}）`;

  if (state.capMode !== 'photo' && hits.length >= 2) {
    pv.textContent = `多人自动拆入 → 「${hits.map((h) => h.name).join('」+「')}」· ${modeLbl}`;
  } else {
    const t = hits[0] || p;
    pv.textContent = t.tier === 'silver'
      ? `智能路由 →「${t.name}」· 银盾长虹玻璃留痕`
      : `智能拆解 →「${t.name}」· 自动生成${modeLbl}`;
  }
}

function openCaptureSheet(initialMode = null) {
  const p = currentPerson();
  if (!p) return;
  if (initialMode && ['voice', 'wechat', 'photo', 'care'].includes(initialMode)) {
    state.capMode = (initialMode === 'photo' && isSilverPerson(p)) ? 'voice' : initialMode;
  }
  state.capReminderDateManual = false;
  const dateInp = document.getElementById('capReminderDate');
  if (dateInp) {
    dateInp.value = formatLocalIsoDate(getDefaultFutureSolarDate(1));
  }
  document.getElementById('capSheetTitle').textContent = `随口记一笔 · ${p.name}`;
  document.getElementById('btnCapSaveDirect').textContent = `存入「${p.name}」`;
  updateCapturePreview();
  openSheet('captureSheet');
}

function setCaptureSubmittingUi(submitting) {
  state.captureSubmitting = Boolean(submitting);
  const btnAuto = document.getElementById('btnCapAutoRoute');
  const btnDirect = document.getElementById('btnCapSaveDirect');
  const p = currentPerson();
  if (btnAuto) {
    btnAuto.disabled = state.captureSubmitting;
    btnAuto.textContent = state.captureSubmitting ? '入账中...' : '自动分析拆入';
  }
  if (btnDirect) {
    btnDirect.disabled = state.captureSubmitting;
    btnDirect.textContent = state.captureSubmitting ? '入账中...' : `存入「${p ? p.name : '当前人物'}」`;
  }
}

async function commitSmartCapture(text, autoMulti, options = {}) {
  const p = currentPerson();
  if (!p) return false;
  // MW-074: Strict in-flight guard preventing double-tap duplicate captures!
  if (state.captureSubmitting) return false;

  const raw = (text || '').trim();
  const fileInput = document.getElementById('capPhotoFile');
  const chosenFile = state.capNativePhotoFile || (fileInput && fileInput.files && fileInput.files[0]);
  const wechatInput = document.getElementById('capWechatFileInput');
  const chosenWechatFile = state.capWechatFile || (wechatInput && wechatInput.files && wechatInput.files[0]);

  if (state.capMode === 'photo' && !options.fromVoiceArc) {
    if (isSilverPerson(p)) {
      showToast('银盾模式严格零照片以守护心理边界');
      return false;
    }
    if (!chosenFile) {
      showToast('请先挑选一张照片');
      return false;
    }
    setCaptureSubmittingUi(true);
    try {
      const now = new Date();
      const nowIso = formatLocalIsoDate(now);
      const yr = String(now.getFullYear());
      const mo = String(now.getMonth() + 1).padStart(2, '0');
      const dy = String(now.getDate()).padStart(2, '0');
      const shortDate = `${mo}·${dy}`;
      const firstClause = raw
        ? raw.split(/[，。！？!?\n]/)[0].trim().slice(0, 14)
        : '';
      const photoTitle = firstClause || '生活留影';
      const fd = new FormData();
      fd.append('photo', chosenFile);
      fd.append('kind', 'photo');
      fd.append('title', photoTitle);
      fd.append('body', raw || '生活留影');
      fd.append('happenedOn', nowIso);
      // Store corresponding user text cleanly on the BACK of the photo card (never dumped below the photo front!)
      fd.append('cardMeta', JSON.stringify({
        dateLabel: shortDate,
        title: photoTitle,
        sceneLabel: `${shortDate} · 留影相纸`,
        backText: raw,
        back_text: raw,
        backSource: '随手拍配文',
        mediaType: 'photo',
        mediaDuration: '',
        ticketMeta: {
          year: yr,
          month: mo,
          day: dy,
          location: '',
          media_type: 'photo',
          duration: null,
        },
      }));
      await apiJson(`/persons/${p.id}/materials`, { method: 'POST', body: fd });
      state.capNativePhotoFile = null;
      if (fileInput) fileInput.value = '';
      document.getElementById('capPhotoName').textContent = '选择一张生活或人像照片（自动剥离 EXIF 并提取色域）';
      document.getElementById('capTextarea').value = '';
      closeAllSheets();
      await refreshBootstrap({ keepPersonId: true });
      showToast(raw ? '✦ 相片已归档，配文已落墨于照片背面' : '✦ 已剥离 EXIF 并加密归档相片卡');
      return true;
    } catch (err) {
      showToast(err.message || '相片上传失败');
      return false;
    } finally {
      setCaptureSubmittingUi(false);
    }
  }

  // Gather any live Capture Sheet voice recording before submission
  let audioBlob = options.audioBlob || null;
  let audioFilename = options.audioFilename || null;
  let speechSessionId = options.speechSessionId || null;

  if (!options.fromVoiceArc && state.capMode === 'voice') {
    const cvState = state.capVoice;
    if (cvState.recording && cvState.mode === 'ios_native' && cvState.sessionId) {
      const sid = cvState.sessionId;
      speechSessionId = sid;
      const waitFinal = new Promise((resolve) => {
        if (cvState.nativeAudioUrl) { resolve({ audioUrl: cvState.nativeAudioUrl }); return; }
        const t = setTimeout(() => { cvState.finalResolver = null; resolve(null); }, 2000);
        cvState.finalResolver = (ev) => { clearTimeout(t); resolve(ev); };
      });
      stopNativeSpeech(sid);
      setNativeIdleTimer(false);
      await waitFinal;
      if (cvState.nativeAudioUrl) {
        try {
          const fetchUrl = withNativeAudioToken(cvState.nativeAudioUrl);
          const token = getNativeAudioToken();
          const headers = token ? { 'X-MW-Audio-Token': token } : {};
          const audioResp = await fetch(fetchUrl, { headers });
          if (audioResp.ok) {
            const b = await audioResp.blob();
            if (b && b.size > 64) {
              audioBlob = b;
              audioFilename = `voice_${sid.slice(0, 8)}.m4a`;
            }
          }
        } catch (err) {
          logDebugError('commitSmartCapture.fetchNativeAudio', err);
        }
      }
      stopCaptureVoice({ keepBlob: false, skipCancelBridge: true });
    } else if (cvState.recording && cvState.mediaRecorder && cvState.mediaRecorder.state !== 'inactive') {
      await new Promise((resolve) => {
        const mr = cvState.mediaRecorder;
        const t = setTimeout(resolve, 600);
        const prevOnStop = mr.onstop;
        mr.onstop = (...args) => {
          clearTimeout(t);
          if (typeof prevOnStop === 'function') prevOnStop.apply(mr, args);
          resolve();
        };
        try { mr.stop(); } catch (err) { logDebugError('commitSmartCapture.stopMr', err); clearTimeout(t); resolve(); }
      });
      stopCaptureVoice({ keepBlob: true });
    }
    if (!audioBlob && cvState.recordedBlob && cvState.recordedBlob.size > 64) {
      audioBlob = cvState.recordedBlob;
      audioFilename = String(audioBlob.type || '').includes('mp4') ? 'voice.m4a' : 'voice.webm';
    }
  }

  const finalRaw = ((document.getElementById('capTextarea')?.value || '') && !options.fromVoiceArc
    ? document.getElementById('capTextarea').value
    : raw).trim() || raw;
  const hasAudioBlob = Boolean(audioBlob && audioBlob.size > 64);
  const hasWechatShot = Boolean(!options.fromVoiceArc && state.capMode === 'wechat' && chosenWechatFile);

  if (!finalRaw && !hasAudioBlob && !hasWechatShot) {
    showToast('先说一句、选择截图或键入内容后再存入');
    return false;
  }

  // MW-073: Reminder mode (`记挂待办`) — inline date picker + Chinese date parsing + respects autoMulti + 5s undo!
  if (state.capMode === 'care' && !options.fromVoiceArc) {
    setCaptureSubmittingUi(true);
    try {
      if (isNativeIos() && hasNativeChannel('mwNativeUI')) {
        requestNativeNotificationPermission().catch((err) => logDebugError('captureCare.notifyPerm', err));
      }
      const dateInpVal = (document.getElementById('capReminderDate')?.value || '').trim();
      const parsedFromText = parseChineseReminderDate(finalRaw);
      const tomorrowIso = formatLocalIsoDate(getDefaultFutureSolarDate(1));
      const targetDate = /^\d{4}-\d{2}-\d{2}$/.test(dateInpVal)
        ? dateInpVal
        : (parsedFromText ? parsedFromText.iso : tomorrowIso);

      let targetPersons = [p];
      if (autoMulti) {
        const sortedByLen = [...state.people].sort((a, b) => (b.name?.length || 0) - (a.name?.length || 0));
        const matched = sortedByLen.filter((x) => x.name && finalRaw.includes(x.name));
        if (matched.length) targetPersons = matched;
      }

      const createdRemIds = [];
      const createdMatIds = [];
      const splits = [];
      for (const tp of targetPersons) {
        const rem = await apiJson('/reminders', {
          method: 'POST',
          body: {
            personId: tp.id,
            title: finalRaw.slice(0, 120),
            rule: 'once',
            isLunar: false,
            onceDate: targetDate,
            leadDays: [1, 0],
          },
        });
        if (rem?.id) createdRemIds.push(rem.id);
        const mat = await apiJson(`/persons/${tp.id}/materials`, {
          method: 'POST',
          body: {
            kind: 'note',
            title: `记挂待办 · ${targetDate.slice(5)}`,
            body: finalRaw,
            happenedOn: formatLocalIsoDate(new Date()),
          },
        });
        if (mat?.id) createdMatIds.push(mat.id);
        splits.push({
          personId: tp.id,
          personName: tp.name,
          tier: tp.tier,
          body: `${targetDate} · ${finalRaw}`,
        });
      }

      document.getElementById('capTextarea').value = '';
      state.capReminderDateManual = false;
      closeAllSheets();
      showDispatchReceipt({
        captureId: createdRemIds[0] || createdMatIds[0] || makeUuid(),
        splits,
        undoDeadline: new Date(Date.now() + 5000).toISOString(),
        customUndo: async () => {
          await Promise.allSettled([
            ...createdRemIds.map((rid) => apiJson(`/reminders/${rid}`, { method: 'DELETE' })),
            ...createdMatIds.map((mid) => apiJson(`/materials/${mid}`, { method: 'DELETE' })),
          ]);
        },
      });
      await refreshBootstrap({ keepPersonId: true });
      return true;
    } catch (err) {
      showToast(err.message || '创建记挂失败');
      return false;
    } finally {
      setCaptureSubmittingUi(false);
    }
  }

  const routeMode = autoMulti ? 'global' : 'current';
  setCaptureSubmittingUi(true);
  try {
    let res = null;
    if (hasWechatShot) {
      // MW-073: Real WeChat screenshot upload (FormData serialized safely for iOS via serializeFormDataForIos())
      const fd = new FormData();
      fd.append('image', chosenWechatFile, chosenWechatFile.name || 'wechat_screenshot.jpg');
      fd.append('source', 'image');
      fd.append('routeMode', routeMode);
      fd.append('activePersonId', p.id);
      fd.append('keepOriginalMedia', 'false');
      if (finalRaw) fd.append('text', finalRaw);
      res = await apiJson('/captures?sync=true', { method: 'POST', body: fd });
      clearCaptureWechatFile();
    } else if (hasAudioBlob) {
      const fd = new FormData();
      const fname = audioFilename || (String(audioBlob.type || '').includes('mp4') ? 'voice.m4a' : 'voice.webm');
      fd.append('audio', audioBlob, fname);
      fd.append('source', 'voice');
      fd.append('routeMode', routeMode);
      fd.append('activePersonId', p.id);
      fd.append('keepOriginalMedia', 'true');
      if (finalRaw) fd.append('text', finalRaw);
      try {
        res = await apiJson('/captures?sync=true', { method: 'POST', body: fd });
      } catch (audioErr) {
        logDebugError('commitSmartCapture.audioFallback', audioErr);
        if (!finalRaw) throw audioErr;
        res = await apiJson('/captures?sync=true', {
          method: 'POST',
          body: {
            source: 'text',
            routeMode,
            activePersonId: p.id,
            text: finalRaw,
          },
        });
      }
      stopCaptureVoice({ keepBlob: false, skipCancelBridge: Boolean(speechSessionId) });
    } else {
      const source = !options.fromVoiceArc && state.capMode === 'wechat' ? 'chat' : 'text';
      res = await apiJson('/captures?sync=true', {
        method: 'POST',
        body: {
          source,
          routeMode,
          activePersonId: p.id,
          text: finalRaw,
        },
      });
    }

    if (speechSessionId && isNativeIos()) {
      acknowledgeSpeechDraftUploaded(speechSessionId);
    }
    triggerHaptic(p.tier === 'silver' ? 'memorySealSilver' : 'memorySeal', { tier: p.tier });
    document.getElementById('capTextarea').value = '';
    closeAllSheets();
    closeVoiceArc({ clearDraft: true, skipCancelBridge: Boolean(speechSessionId) });
    showDispatchReceipt(res);
    const receiptEl = document.getElementById('dispatchReceipt');
    if (receiptEl) {
      clearTimeout(receiptEl._refreshT);
      receiptEl._refreshT = setTimeout(() => {
        refreshBootstrap({ keepPersonId: true }).catch((err) => logDebugError('commitSmartCapture.refresh', err));
      }, 250);
    } else {
      refreshBootstrap({ keepPersonId: true }).catch((err) => logDebugError('commitSmartCapture.refreshDirect', err));
    }
    return true;
  } catch (err) {
    showToast(err.message || '归档失败');
    return false;
  } finally {
    setCaptureSubmittingUi(false);
  }
}

function openCrisisModal(rawCrisis, safetyCategory = 'crisis') {
  const modal = document.getElementById('crisisModalOverlay');
  if (!modal) return;
  const cc = normalizeCrisisCard(rawCrisis, safetyCategory);
  const titleEl = document.getElementById('crisisModalTitle');
  const descEl = document.getElementById('crisisModalDesc');
  const hotlinesEl = document.getElementById('crisisModalHotlines');
  const discEl = document.getElementById('crisisModalDisclaimer');

  if (titleEl) titleEl.textContent = cc.title;
  if (descEl) descEl.textContent = cc.careMessage;
  if (discEl) discEl.textContent = cc.disclaimer;
  if (hotlinesEl) {
    hotlinesEl.innerHTML = cc.hotlines.map((h) => `
      <a class="crisis-hotline-btn" href="tel:${escapeHtml(sanitizeTelHref(h.phone))}">
        <span class="crisis-hotline-main">
          <span class="crisis-hotline-name">${escapeHtml(h.name)}</span>
          ${h.note ? `<span class="crisis-hotline-note">${escapeHtml(h.note)}</span>` : ''}
        </span>
        <span class="crisis-hotline-num">${escapeHtml(h.phone)}</span>
      </a>
    `).join('');
  }

  const staleToast = document.getElementById('toastPill');
  if (staleToast) staleToast.classList.remove('is-show');
  modal.classList.add('is-open');
  syncModalAriaState();
  syncNativeStatusBar();
  setTimeout(() => document.getElementById('btnCrisisAck')?.focus(), 40);
}

function closeCrisisModal() {
  const modal = document.getElementById('crisisModalOverlay');
  if (modal) modal.classList.remove('is-open');
  syncModalAriaState();
  syncNativeStatusBar();
}

function removeReceiptSlot(entry) {
  if (!entry) return;
  if (entry.undoIv) { clearInterval(entry.undoIv); entry.undoIv = null; }
  if (entry.dismissT) { clearTimeout(entry.dismissT); entry.dismissT = null; }
  const idx = state.receiptQueue.indexOf(entry);
  if (idx >= 0) state.receiptQueue.splice(idx, 1);
  if (entry.cardEl && entry.cardEl.parentNode) {
    entry.cardEl.parentNode.removeChild(entry.cardEl);
  }
  // Ensure the newest remaining active receipt slot holds #btnUndoDispatch
  const box = document.getElementById('dispatchReceipt');
  if (box) {
    if (!state.receiptQueue.length) {
      box.classList.remove('is-open');
    } else if (!box.querySelector('#btnUndoDispatch')) {
      const topSlot = state.receiptQueue[0];
      const topBtn = topSlot?.cardEl?.querySelector('[data-undo-receipt]');
      if (topBtn) topBtn.id = 'btnUndoDispatch';
    }
  }
}

function clearAllDispatchReceipts() {
  for (const entry of [...state.receiptQueue]) {
    if (entry.undoIv) clearInterval(entry.undoIv);
    if (entry.dismissT) clearTimeout(entry.dismissT);
  }
  state.receiptQueue = [];
  const box = document.getElementById('dispatchReceipt');
  if (box) {
    clearTimeout(box._refreshT);
    box.innerHTML = '';
    box.classList.remove('is-open');
  }
}

function showDispatchReceipt(captureResp) {
  const box = document.getElementById('dispatchReceipt');
  if (!box) return;
  if (captureResp && captureResp.crisisCard) {
    openCrisisModal(captureResp.crisisCard, captureResp.safetyCategory || 'crisis');
    return;
  }
  const splits = (captureResp && Array.isArray(captureResp.splits)) ? captureResp.splits : [];
  if (!splits.length) {
    showToast('已记录入待整理收件箱');
    return;
  }

  // MW-074: Maintain a non-clobbering stack of up to 3 concurrent active receipts!
  // NEVER overwrite innerHTML or .remove() #btnUndoDispatch mid-countdown!
  const captureId = captureResp.captureId || captureResp.jobId || null;
  const customUndo = typeof captureResp.customUndo === 'function' ? captureResp.customUndo : null;
  const uid = makeUuid();

  while (state.receiptQueue.length >= 3) {
    const oldest = state.receiptQueue[state.receiptQueue.length - 1];
    removeReceiptSlot(oldest);
  }

  // Demote previous primary slot's id attribute ONLY (button element stays mounted & live!)
  const prevPrimary = box.querySelector('#btnUndoDispatch');
  if (prevPrimary) prevPrimary.removeAttribute('id');

  const cardEl = document.createElement('div');
  cardEl.className = 'receipt-card';
  cardEl.dataset.receiptUid = uid;
  cardEl.innerHTML = `
    <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:6px;">
      <strong style="font-size:13px;">✓ 已落墨拆入 ${splits.length} 条手帐</strong>
      ${captureId ? `<button class="s-pill receipt-undo-btn" id="btnUndoDispatch" data-undo-receipt="${escapeHtml(uid)}" aria-label="撤销本次分拣" type="button" style="height:28px;min-width:68px;justify-content:center;font-size:11.5px;font-variant-numeric:tabular-nums;">撤销 5s</button>` : ''}
    </div>
    ${splits.map((sp) => {
      const target = state.people.find((x) => x.id === sp.personId);
      const isTargetSilver = Boolean((target && isSilverPerson(target)) || sp.tier === 'silver');
      const tLabel = target ? TIER_META[target.tier]?.label || '' : (sp.tier ? TIER_META[sp.tier]?.label || '' : '');
      const snippet = isTargetSilver
        ? '边界留痕已收起 · 长虹隐私玻璃加密归档'
        : (sp.body || sp.summary || '已加密归档');
      return `
        <div class="receipt-row">
          <div style="min-width:0;flex:1;">
            <strong style="margin-right:6px;">${escapeHtml(sp.personName || target?.name || '手帐')} ${tLabel ? `· ${tLabel}` : ''}</strong>
            <div style="font-size:11.5px;opacity:0.74;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${escapeHtml(snippet)}</div>
          </div>
          ${sp.personId ? `<button class="s-pill" data-jump-person="${escapeHtml(sp.personId)}" type="button" style="height:24px;font-size:11px;">去看 ›</button>` : ''}
        </div>
      `;
    }).join('')}
  `;

  box.prepend(cardEl);
  box.classList.add('is-open');

  const entry = {
    uid,
    captureId,
    cardEl,
    undoIv: null,
    dismissT: null,
    undoing: false,
  };
  state.receiptQueue.unshift(entry);

  const undoBtn = cardEl.querySelector(`[data-undo-receipt="${uid}"]`);
  if (undoBtn && captureId) {
    const parsedDeadline = captureResp.undoDeadline ? Date.parse(captureResp.undoDeadline) : NaN;
    const deadlineMs = Number.isFinite(parsedDeadline) ? parsedDeadline : (Date.now() + 4800);
    const syncCountdown = () => {
      const remMs = deadlineMs - Date.now();
      if (remMs <= 0) {
        clearInterval(entry.undoIv);
        entry.undoIv = null;
        // iOS Redline: NEVER .remove() undo button mid-countdown — disable + '已入账' at 0s!
        undoBtn.disabled = true;
        if (undoBtn.textContent !== '已入账') undoBtn.textContent = '已入账';
        undoBtn.setAttribute('aria-label', '已入账');
        undoBtn.style.opacity = '0.48';
        return;
      }
      const nextLabel = `撤销 ${Math.max(1, Math.ceil(remMs / 1000))}s`;
      if (undoBtn.textContent !== nextLabel) {
        undoBtn.textContent = nextLabel;
      }
    };
    syncCountdown();
    entry.undoIv = setInterval(syncCountdown, 300);

    undoBtn.addEventListener('click', async () => {
      if (entry.undoing) return;
      entry.undoing = true;
      undoBtn.disabled = true;
      if (entry.undoIv) { clearInterval(entry.undoIv); entry.undoIv = null; }
      try {
        if (customUndo) {
          await customUndo();
        } else {
          await apiJson(`/captures/${captureId}:undo`, { method: 'POST', body: {} });
        }
        removeReceiptSlot(entry);
        await refreshBootstrap({ keepPersonId: true });
        showToast('已撤回刚刚的分拣记录');
      } catch (err) {
        undoBtn.disabled = true;
        undoBtn.textContent = '已入账';
        undoBtn.style.opacity = '0.48';
        showToast(err.message || '撤销窗口已过');
      }
    });
  }

  cardEl.querySelectorAll('[data-jump-person]').forEach((b) => b.addEventListener('click', () => {
    removeReceiptSlot(entry);
    selectPerson(b.dataset.jumpPerson);
  }));

  entry.dismissT = setTimeout(() => {
    removeReceiptSlot(entry);
  }, 8500);
}

/* ============================================================================
   SPLIT-ARC VOICE STAGE (`断弧语音` — MW-025 + iOS `mwSpeech` + Web ASR/Mic)
   ============================================================================ */
function updateVoiceArcTimerText() {
  const va = state.voiceArc;
  const timerEl = document.getElementById('voiceArcTimer');
  const dotEl = document.getElementById('voiceArcDot');
  const levelEl = document.getElementById('voiceArcLevelFill');
  if (!timerEl) return;

  const elapsedSec = va.startedAt ? Math.max(0, Math.floor((Date.now() - va.startedAt) / 1000)) : 0;
  const clock = formatClockSeconds(elapsedSec);
  let nextText = `准备中 ${clock}`;
  if (va.mode === 'ios_native' || va.mode === 'web_asr') {
    nextText = `正在聆听 ${clock}`;
  } else if (va.mode === 'manual') {
    nextText = `手动速记 · 可直接输入或粘贴 ${clock}`;
  }
  if (timerEl.textContent !== nextText) {
    timerEl.textContent = nextText;
  }
  if (dotEl) {
    const isManual = va.mode === 'manual';
    dotEl.classList.toggle('is-manual', isManual);
    const scale = isManual || state.reduceMotion ? 1 : (1 + Math.min(0.6, va.rms * 0.6));
    const nextTransform = `scale(${scale.toFixed(2)})`;
    if (dotEl.style.transform !== nextTransform) {
      dotEl.style.transform = nextTransform;
    }
  }
  if (levelEl) {
    const pct = va.mode === 'manual' ? 10 : Math.max(8, Math.min(100, Math.round(10 + va.rms * 90)));
    const nextWidth = `${pct}%`;
    if (levelEl.style.width !== nextWidth) {
      levelEl.style.width = nextWidth;
    }
  }
}

function setVoiceArcRouteHighlight(route) {
  const va = state.voiceArc;
  if (va.activeRoute !== route && route) {
    triggerHaptic(route === 'cancel' ? 'voiceCancelCliff' : 'selection');
  }
  va.activeRoute = route;
  document.getElementById('btnRouteAuto')?.classList.toggle('is-gesture-hot', route === 'auto');
  document.getElementById('btnRouteCurrent')?.classList.toggle('is-gesture-hot', route === 'current');
  document.getElementById('btnRouteCancel')?.classList.toggle('is-gesture-hot', route === 'cancel');

  const knob = document.getElementById('voiceArcKnob');
  if (knob) {
    if (route === 'auto') {
      knob.setAttribute('cx', '88');
      knob.setAttribute('cy', '30');
    } else if (route === 'current') {
      knob.setAttribute('cx', '232');
      knob.setAttribute('cy', '30');
    } else {
      knob.setAttribute('cx', '153');
      knob.setAttribute('cy', '14');
    }
  }
}

function enterVoiceArcManualMode(hintMessage = '') {
  const va = state.voiceArc;
  if (!va.open) return;
  va.mode = 'manual';
  va.rms = 0;
  updateVoiceArcTimerText();
  const inp = document.getElementById('voiceArcInput');
  if (inp) {
    inp.placeholder = hintMessage || '当前环境未启用麦克风，请直接键入或粘贴随记…';
  }
}

function stopWebVoiceCaptureResources({ keepRecordedBlob = false } = {}) {
  const va = state.voiceArc;
  if (va.speechRec) {
    const rec = va.speechRec;
    va.speechRec = null;
    try { rec.onresult = null; rec.onerror = null; rec.onend = null; } catch (err) { logDebugError('voiceArc.clearRec', err); }
    try { keepRecordedBlob ? rec.stop() : rec.abort(); } catch (err) { logDebugError('voiceArc.stopRec', err); }
  }
  if (va.mediaRecorder) {
    const mr = va.mediaRecorder;
    va.mediaRecorder = null;
    try {
      if (mr.state !== 'inactive') mr.stop();
    } catch (err) {
      logDebugError('voiceArc.stopMr', err);
    }
  }
  if (va.mediaStream) {
    try {
      va.mediaStream.getTracks().forEach((tr) => tr.stop());
    } catch (err) {
      logDebugError('voiceArc.stopStream', err);
    }
    va.mediaStream = null;
  }
  if (!keepRecordedBlob) {
    va.recordedChunks = [];
    va.recordedBlob = null;
  }
}

function startWebVoiceCapture() {
  const va = state.voiceArc;
  const SpeechRecCtor = typeof window !== 'undefined'
    ? (window.SpeechRecognition || window.webkitSpeechRecognition || null)
    : null;
  let startedAny = false;

  if (SpeechRecCtor) {
    try {
      const rec = new SpeechRecCtor();
      rec.lang = 'zh-CN';
      rec.continuous = true;
      rec.interimResults = true;
      va.speechRec = rec;
      va.committedText = '';
      rec.onstart = () => {
        if (!va.open) return;
        va.mode = 'web_asr';
        updateVoiceArcTimerText();
      };
      rec.onresult = (event) => {
        if (!va.open || va.userEdited) return;
        let finalSeg = '';
        let interimSeg = '';
        for (let i = event.resultIndex; i < event.results.length; i += 1) {
          const chunk = event.results[i]?.[0]?.transcript || '';
          if (event.results[i].isFinal) finalSeg += chunk;
          else interimSeg += chunk;
        }
        if (finalSeg) va.committedText += finalSeg;
        const combined = `${va.committedText}${interimSeg}`.trim();
        const inp = document.getElementById('voiceArcInput');
        if (inp && combined) {
          inp.value = combined;
        }
        va.rms = Math.min(1, 0.25 + (interimSeg ? 0.55 : 0.2));
        updateVoiceArcTimerText();
      };
      rec.onerror = () => {
        if (!va.open) return;
        enterVoiceArcManualMode('语音识别不可用或未授权，可直接键入或粘贴随记…');
      };
      rec.onend = () => {
        if (!va.open) return;
        va.rms = 0;
        if (va.mode === 'web_asr') updateVoiceArcTimerText();
      };
      rec.start();
      startedAny = true;
      va.mode = 'web_asr';
    } catch (err) {
      logDebugError('startWebVoiceCapture.speechRec', err);
      va.speechRec = null;
    }
  }

  // Opportunistic real MediaRecorder capture when microphone access is permitted
  if (typeof navigator !== 'undefined' && navigator.mediaDevices?.getUserMedia && typeof MediaRecorder !== 'undefined') {
    navigator.mediaDevices.getUserMedia({ audio: true }).then((stream) => {
      if (!va.open) {
        stream.getTracks().forEach((tr) => tr.stop());
        return;
      }
      va.mediaStream = stream;
      va.recordedChunks = [];
      const candidates = ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4', 'audio/ogg;codecs=opus'];
      const chosenMime = candidates.find((m) => {
        try { return MediaRecorder.isTypeSupported(m); } catch (err) { logDebugError('voiceArc.mimeCheck', err); return false; }
      }) || '';
      const mr = chosenMime ? new MediaRecorder(stream, { mimeType: chosenMime }) : new MediaRecorder(stream);
      va.mediaRecorder = mr;
      mr.ondataavailable = (ev) => {
        if (ev.data && ev.data.size > 0) va.recordedChunks.push(ev.data);
      };
      mr.onstop = () => {
        if (va.recordedChunks.length) {
          va.recordedBlob = new Blob(va.recordedChunks, { type: mr.mimeType || chosenMime || 'audio/webm' });
        }
      };
      mr.start(250);
      if (va.mode !== 'web_asr') {
        va.mode = 'web_asr';
        updateVoiceArcTimerText();
      }
    }).catch((err) => {
      logDebugError('startWebVoiceCapture.getUserMedia', err);
      if (!startedAny && va.open) {
        enterVoiceArcManualMode('未检测到可用麦克风权限，已切换为手动速记，可直接键入或粘贴…');
      }
    });
  } else if (!startedAny) {
    enterVoiceArcManualMode('当前浏览器不支持语音转写，已切换为手动速记，可直接键入或粘贴…');
  }
  updateVoiceArcTimerText();
}

function handleNativeSpeechEvent(ev) {
  if (!ev || typeof ev !== 'object') return;
  const cv = state.capVoice;
  if (cv.sessionId && ev.sessionId && ev.sessionId === cv.sessionId) {
    if (ev.type === 'speech.ready') {
      if (!cv.recording) return;
      cv.mode = 'ios_native';
      triggerHaptic('voiceArm');
      syncCaptureVoiceUi();
      return;
    }
    if (ev.type === 'speech.level') {
      if (!cv.recording) return;
      cv.rms = Math.max(0, Math.min(1, Number(ev.rms) || 0));
      return;
    }
    if (ev.type === 'speech.partial') {
      if (!cv.recording) return;
      const text = [ev.transcript || '', ev.volatileTail || ''].filter(Boolean).join('').trim();
      const ta = document.getElementById('capTextarea');
      if (ta && text) {
        const prefix = cv.committedText ? `${cv.committedText} ` : '';
        ta.value = `${prefix}${text}`.trim();
        updateCapturePreview();
      }
      return;
    }
    if (ev.type === 'speech.final') {
      cv.nativeAudioUrl = ev.audioUrl || null;
      cv.nativeAudioMime = ev.audioMimeType || 'audio/mp4';
      const finalTranscript = String(ev.transcript || '').trim();
      const ta = document.getElementById('capTextarea');
      if (ta && finalTranscript) {
        const prefix = cv.committedText ? `${cv.committedText} ` : '';
        ta.value = `${prefix}${finalTranscript}`.trim();
        updateCapturePreview();
      }
      syncCaptureVoiceUi();
      if (typeof cv.finalResolver === 'function') {
        const done = cv.finalResolver;
        cv.finalResolver = null;
        done(ev);
      }
      return;
    }
    if (ev.type === 'speech.error' || ev.type === 'audio.interrupted') {
      setNativeIdleTimer(false);
      if (typeof cv.finalResolver === 'function') {
        const done = cv.finalResolver;
        cv.finalResolver = null;
        done(null);
      }
      stopCaptureVoice({ keepBlob: false, skipCancelBridge: true });
      syncCaptureVoiceUi(ev.message || '语音识别已中断，可直接键入或编辑文字');
      return;
    }
  }

  const va = state.voiceArc;
  if (va.sessionId && ev.sessionId && ev.sessionId !== va.sessionId) return;

  if (ev.type === 'speech.ready') {
    if (!va.open) return;
    va.mode = 'ios_native';
    triggerHaptic('voiceArm');
    updateVoiceArcTimerText();
    return;
  }
  if (ev.type === 'speech.level') {
    if (!va.open) return;
    va.rms = Math.max(0, Math.min(1, Number(ev.rms) || 0));
    updateVoiceArcTimerText();
    return;
  }
  if (ev.type === 'speech.partial') {
    if (!va.open || va.userEdited) return;
    const text = [ev.transcript || '', ev.volatileTail || ''].filter(Boolean).join('').trim();
    if (text) va.committedText = text;
    const inp = document.getElementById('voiceArcInput');
    if (inp && text) inp.value = text;
    return;
  }
  if (ev.type === 'speech.final') {
    va.nativeAudioUrl = ev.audioUrl || null;
    va.nativeAudioMime = ev.audioMimeType || 'audio/mp4';
    va.nativeDurationMs = Number(ev.durationMs || 0);
    const finalTranscript = String(ev.transcript || '').trim();
    if (finalTranscript) va.committedText = finalTranscript;
    const inp = document.getElementById('voiceArcInput');
    if (inp && finalTranscript && (!va.userEdited || !inp.value.trim())) {
      inp.value = finalTranscript;
    }
    if (typeof va.finalResolver === 'function') {
      const done = va.finalResolver;
      va.finalResolver = null;
      done(ev);
    }
    return;
  }
  if (ev.type === 'speech.error' || ev.type === 'audio.interrupted') {
    setNativeIdleTimer(false);
    const partial = String(ev.partialTranscript || '').trim();
    const inp = document.getElementById('voiceArcInput');
    if (inp && partial && !inp.value.trim()) {
      inp.value = partial;
    }
    if (typeof va.finalResolver === 'function') {
      const done = va.finalResolver;
      va.finalResolver = null;
      done(null);
    }
    if (va.open) {
      enterVoiceArcManualMode(ev.message || '语音识别已中断，可直接编辑或键入随记…');
    }
  }
}

function openVoiceArc() {
  const p = currentPerson();
  if (!p) return;
  stopVoicePlayback({ resetProgress: true });
  closeArrowPopover();
  closeAllSheets();
  closeSpotlight();

  const va = state.voiceArc;
  if (va.timerIv) {
    clearInterval(va.timerIv);
    va.timerIv = null;
  }
  stopWebVoiceCaptureResources({ keepRecordedBlob: false });

  va.open = true;
  va.submitting = false;
  va.userEdited = false;
  va.committedText = '';
  va.rms = 0;
  va.activeRoute = null;
  va.recordedChunks = [];
  va.recordedBlob = null;
  va.nativeAudioUrl = null;
  va.nativeDurationMs = 0;
  va.finalResolver = null;
  va.sessionId = makeUuid();
  va.startedAt = Date.now();
  va.mode = 'idle';

  const inp = document.getElementById('voiceArcInput');
  if (inp) {
    inp.value = '';
    inp.placeholder = '开始说话后将实时转写，也可直接键入或粘贴随记…';
  }
  const curLbl = document.getElementById('routeCurrentLabel');
  if (curLbl) curLbl.textContent = `→ 默认此人（${p.name}）`;
  setVoiceArcRouteHighlight(null);

  document.getElementById('voiceArcStage').classList.add('is-open');
  syncModalAriaState();
  syncNativeStatusBar();

  va.timerIv = setInterval(updateVoiceArcTimerText, 250);

  if (isNativeIos() && hasNativeChannel('mwSpeech')) {
    va.mode = 'ios_native';
    setNativeIdleTimer(true);
    const contextualStrings = state.people.map((x) => x.name).filter(Boolean).slice(0, 60);
    const started = startNativeSpeech({
      sessionId: va.sessionId,
      mode: 'capture',
      locale: 'zh-CN',
      contextualStrings,
      recordAudio: true,
      maxDurationSec: 120,
      preferOnDevice: true,
    });
    if (!started) {
      setNativeIdleTimer(false);
      enterVoiceArcManualMode('原生语音通道暂不可用，可直接键入或粘贴随记…');
    }
    updateVoiceArcTimerText();
  } else {
    startWebVoiceCapture();
  }
}

function closeVoiceArc({ clearDraft = true, skipCancelBridge = false } = {}) {
  const va = state.voiceArc;
  const prevSessionId = va.sessionId;
  const wasIosNative = va.mode === 'ios_native';

  va.open = false;
  va.mode = 'idle';
  va.submitting = false;
  va.rms = 0;
  va.startedAt = 0;
  va.activeRoute = null;
  if (va.timerIv) {
    clearInterval(va.timerIv);
    va.timerIv = null;
  }
  if (typeof va.finalResolver === 'function') {
    const resolve = va.finalResolver;
    va.finalResolver = null;
    resolve(null);
  }
  stopWebVoiceCaptureResources({ keepRecordedBlob: false });

  if (wasIosNative && !skipCancelBridge && prevSessionId) {
    cancelNativeSpeech(prevSessionId);
  }
  if (isNativeIos()) {
    setNativeIdleTimer(false);
  }
  va.sessionId = null;
  va.nativeAudioUrl = null;
  va.nativeDurationMs = 0;

  setVoiceArcRouteHighlight(null);
  if (clearDraft) {
    const inp = document.getElementById('voiceArcInput');
    if (inp) inp.value = '';
  }
  const timerEl = document.getElementById('voiceArcTimer');
  if (timerEl) timerEl.textContent = '准备中 0:00';

  document.getElementById('voiceArcStage')?.classList.remove('is-open');
  syncModalAriaState();
  syncNativeStatusBar();
}

function cancelVoiceArc() {
  triggerHaptic('voiceCancelCliff');
  closeVoiceArc({ clearDraft: true, skipCancelBridge: false });
}

async function submitVoiceArc(autoMulti) {
  const va = state.voiceArc;
  if (!va.open || va.submitting) return;
  va.submitting = true;
  triggerHaptic('voiceRelease');

  const btnAuto = document.getElementById('btnRouteAuto');
  const btnCur = document.getElementById('btnRouteCurrent');
  if (btnAuto) btnAuto.disabled = true;
  if (btnCur) btnCur.disabled = true;

  try {
    let audioBlob = null;
    let audioFilename = 'voice.m4a';
    const sessionId = va.sessionId;

    if (va.mode === 'ios_native' && sessionId) {
      const waitFinal = new Promise((resolve) => {
        if (va.nativeAudioUrl) {
          resolve({ audioUrl: va.nativeAudioUrl });
          return;
        }
        const t = setTimeout(() => {
          va.finalResolver = null;
          resolve(null);
        }, 2500);
        va.finalResolver = (ev) => {
          clearTimeout(t);
          resolve(ev);
        };
      });
      stopNativeSpeech(sessionId);
      setNativeIdleTimer(false);
      await waitFinal;

      if (va.nativeAudioUrl) {
        try {
          const fetchUrl = withNativeAudioToken(va.nativeAudioUrl);
          const token = getNativeAudioToken();
          const headers = token ? { 'X-MW-Audio-Token': token } : {};
          const audioResp = await fetch(fetchUrl, { headers });
          if (audioResp.ok) {
            const b = await audioResp.blob();
            if (b && b.size > 64) {
              audioBlob = b;
              audioFilename = `voice_${sessionId.slice(0, 8)}.m4a`;
            }
          }
        } catch (err) {
          logDebugError('submitVoiceArc.fetchNativeAudio', err);
        }
      }
    } else {
      if (va.mediaRecorder && va.mediaRecorder.state !== 'inactive') {
        await new Promise((resolve) => {
          const mr = va.mediaRecorder;
          const t = setTimeout(resolve, 600);
          const prevOnStop = mr.onstop;
          mr.onstop = (...args) => {
            clearTimeout(t);
            if (typeof prevOnStop === 'function') prevOnStop.apply(mr, args);
            resolve();
          };
          try { mr.stop(); } catch (err) { logDebugError('submitVoiceArc.stopMr', err); clearTimeout(t); resolve(); }
        });
      }
      stopWebVoiceCaptureResources({ keepRecordedBlob: true });
      if (va.recordedBlob && va.recordedBlob.size > 256) {
        audioBlob = va.recordedBlob;
        audioFilename = String(audioBlob.type || '').includes('mp4')
          ? 'voice.m4a'
          : String(audioBlob.type || '').includes('ogg')
            ? 'voice.ogg'
            : 'voice.webm';
      }
    }

    const inp = document.getElementById('voiceArcInput');
    const finalText = (inp?.value || '').trim();
    if (!finalText && !audioBlob) {
      showToast('尚未录入语音或文字，请说话或键入后再保存');
      va.submitting = false;
      return;
    }

    const saved = await commitSmartCapture(finalText, autoMulti, {
      fromVoiceArc: true,
      audioBlob,
      audioFilename,
      speechSessionId: sessionId,
    });
    if (!saved) {
      va.submitting = false;
    }
  } finally {
    if (btnAuto) btnAuto.disabled = false;
    if (btnCur) btnCur.disabled = false;
  }
}

/* Reusable Step-Up Email OTP Verification Modal (MW-007 & MW-024) */
function closeStepUpModal(resultToken = null) {
  const modal = document.getElementById('stepUpOtpModal');
  if (modal) modal.classList.remove('is-open');
  const inp = document.getElementById('stepUpOtpInput');
  if (inp) inp.value = '';
  const statusEl = document.getElementById('stepUpStatus');
  if (statusEl) statusEl.textContent = '';
  const devHint = document.getElementById('stepUpDevHint');
  if (devHint) devHint.hidden = true;
  const pending = state.stepUpState;
  state.stepUpState = null;
  syncModalAriaState();
  syncNativeStatusBar();
  if (pending && typeof pending.resolve === 'function') {
    pending.resolve(resultToken);
  }
}

async function sendStepUpOtpChallenge() {
  const ctx = state.stepUpState;
  if (!ctx || !state.session?.email || ctx.requesting) return;
  const statusEl = document.getElementById('stepUpStatus');
  const devHint = document.getElementById('stepUpDevHint');
  const devText = document.getElementById('stepUpDevText');
  const inp = document.getElementById('stepUpOtpInput');
  const resendBtn = document.getElementById('btnStepUpResend');

  ctx.requesting = true;
  if (resendBtn) resendBtn.disabled = true;
  if (statusEl) statusEl.textContent = '正在向你的登录邮箱发送 6 位安全验证码…';
  if (devHint) devHint.hidden = true;

  try {
    const ch = await apiJson('/auth/email/otp:request', {
      method: 'POST',
      attachBearer: true,
      body: { email: state.session.email, purpose: 'reauth' },
    });
    if (!state.stepUpState) return;
    ctx.challengeId = ch?.challengeId || null;
    ctx.devOtpCode = ch?.devOtpCode || null;
    if (ctx.devOtpCode) {
      if (devText) devText.textContent = `本地开发验证码：${ctx.devOtpCode}`;
      if (devHint) devHint.hidden = false;
      if (inp) inp.value = ctx.devOtpCode;
      if (statusEl) statusEl.textContent = '开发模式已预填验证码，轻点下方按钮完成验证。';
    } else {
      if (inp) {
        inp.value = '';
        inp.focus();
      }
      if (statusEl) statusEl.textContent = '验证码已发送，请查收邮箱并输入 6 位数字验证码。';
    }
  } catch (err) {
    if (statusEl) statusEl.textContent = `发送验证码失败：${err.message || '请稍后重试'}`;
  } finally {
    ctx.requesting = false;
    if (resendBtn) resendBtn.disabled = false;
  }
}

async function handleStepUpOtpSubmit(e) {
  e.preventDefault();
  const ctx = state.stepUpState;
  if (!ctx || ctx.verifying) return;
  const inp = document.getElementById('stepUpOtpInput');
  const statusEl = document.getElementById('stepUpStatus');
  const confirmBtn = document.getElementById('btnStepUpConfirm');
  const code = (inp?.value || '').trim();

  if (!ctx.challengeId) {
    await sendStepUpOtpChallenge();
    return;
  }
  if (!code) {
    if (statusEl) statusEl.textContent = '请输入邮箱收到的 6 位安全验证码';
    inp?.focus();
    return;
  }

  ctx.verifying = true;
  if (confirmBtn) confirmBtn.disabled = true;
  if (statusEl) statusEl.textContent = '正在核验二次身份授权…';
  try {
    const verified = await apiJson('/auth/email/otp:verify', {
      method: 'POST',
      attachBearer: true,
      body: {
        challengeId: ctx.challengeId,
        email: state.session.email,
        code,
      },
    });
    if (!verified || !verified.reauthToken) {
      throw new Error('未获取到有效二次验证令牌，请重新发送验证码');
    }
    closeStepUpModal(verified.reauthToken);
  } catch (err) {
    if (statusEl) statusEl.textContent = err.message || '验证码无效或已过期，请重试或重新发送';
  } finally {
    if (ctx) ctx.verifying = false;
    if (confirmBtn) confirmBtn.disabled = false;
  }
}

function requestStepUpReauthToken({
  title = '二次安全身份验证',
  description = '请输入邮箱收到的 6 位一次性安全验证码以继续敏感操作。',
  confirmLabel = '验证并继续',
  danger = false,
} = {}) {
  if (!state.session?.email) {
    showToast('当前会话缺少邮箱信息，请重新登录');
    return Promise.resolve(null);
  }
  if (state.stepUpState) {
    closeStepUpModal(null);
  }
  const modal = document.getElementById('stepUpOtpModal');
  if (!modal) return Promise.resolve(null);

  const titleEl = document.getElementById('stepUpModalTitle');
  const descEl = document.getElementById('stepUpModalDesc');
  const emailEl = document.getElementById('stepUpEmailLine');
  const confirmBtn = document.getElementById('btnStepUpConfirm');

  if (titleEl) titleEl.textContent = title;
  if (descEl) descEl.textContent = description;
  if (emailEl) emailEl.textContent = `验证邮箱：${state.session.email}`;
  if (confirmBtn) {
    confirmBtn.textContent = confirmLabel;
    confirmBtn.classList.toggle('is-danger', Boolean(danger));
  }

  return new Promise((resolve) => {
    state.stepUpState = {
      challengeId: null,
      devOtpCode: null,
      requesting: false,
      verifying: false,
      resolve,
    };
    modal.classList.add('is-open');
    syncModalAriaState();
    syncNativeStatusBar();
    sendStepUpOtpChallenge();
  });
}

/* PIPL Art. 14/15 Consent Management Helpers */
function latestConsentMap(items) {
  const map = new Map();
  (items || []).forEach((rec) => {
    const kind = rec.consentKind || rec.consent_kind;
    if (!kind) return;
    const prev = map.get(kind);
    const curTs = Date.parse(rec.revokedAt || rec.grantedAt || '') || 0;
    const prevTs = prev ? (Date.parse(prev.revokedAt || prev.grantedAt || '') || 0) : -1;
    if (!prev || curTs >= prevTs) {
      map.set(kind, rec);
    }
  });
  return map;
}

function renderSettingsConsentsList(container, items) {
  if (!container) return;
  const map = latestConsentMap(items);
  container.innerHTML = PIPL_CONSENT_CATALOG.map((spec) => {
    const rec = map.get(spec.kind);
    const granted = Boolean(rec && rec.granted && !rec.revokedAt);
    const tsStr = rec ? formatShortDate(rec.revokedAt || rec.grantedAt) : '';
    const statusLabel = rec ? (granted ? `已同意 · ${tsStr}` : `已撤回 · ${tsStr}`) : '尚未授权';
    return `
      <div class="consent-row">
        <div style="min-width:0;flex:1;">
          <div style="font-size:13px;font-weight:600;">${escapeHtml(spec.title)}</div>
          <div style="font-size:11.5px;opacity:0.70;margin-top:2px;">${escapeHtml(spec.desc)}</div>
          <div style="font-size:11px;opacity:0.62;margin-top:2px;">版本 ${PIPL_POLICY_VERSION} · ${escapeHtml(statusLabel)}</div>
        </div>
        <button class="s-pill ${granted ? 'is-active' : ''}" data-consent-kind="${escapeHtml(spec.kind)}" data-consent-granted="${granted ? '1' : '0'}" type="button">${granted ? '撤回同意' : '同意授权'}</button>
      </div>
    `;
  }).join('');

  container.querySelectorAll('[data-consent-kind]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const kind = btn.dataset.consentKind;
      const nextGranted = btn.dataset.consentGranted !== '1';
      btn.disabled = true;
      try {
        await apiJson('/me/consents', {
          method: 'POST',
          body: {
            consentKind: kind,
            policyVersion: PIPL_POLICY_VERSION,
            granted: nextGranted,
          },
        });
        await loadAndRenderConsents(container);
        showToast(nextGranted ? '✓ 已记录你的隐私授权同意' : '已撤回该项隐私授权');
      } catch (err) {
        btn.disabled = false;
        showToast(err.message || '更新隐私同意失败');
      }
    });
  });
}

async function loadAndRenderConsents(container) {
  if (!container) return;
  try {
    const resp = await apiJson('/me/consents');
    state.consents = (resp && Array.isArray(resp.items)) ? resp.items : [];
    renderSettingsConsentsList(container, state.consents);
  } catch (err) {
    container.innerHTML = `<div style="font-size:12px;opacity:0.72;">暂无法载入同意记录：${escapeHtml(err.message || '请稍后重试')}</div>`;
  }
}

function renderBiometricsSettingsRow(rootEl) {
  if (!rootEl) return;
  const titleEl = rootEl.querySelector('#faceIdTitle');
  const descEl = rootEl.querySelector('#faceIdDesc');
  const btn = rootEl.querySelector('#btnToggleFaceId');
  if (!btn) return;

  const native = isNativeIos() && hasNativeChannel('mwBiometrics');
  if (!native) {
    if (titleEl) titleEl.textContent = '面容 ID 锁屏保护';
    if (descEl) descEl.textContent = '浏览器端暂不支持系统面容 ID 锁屏，请在心络 iOS 客户端中开启';
    btn.textContent = '仅 iOS 客户端可用';
    btn.classList.remove('is-active');
    btn.disabled = true;
    btn.setAttribute('aria-disabled', 'true');
    return;
  }

  const bio = state.biometrics;
  const labelCn = bio.labelCn || '面容 ID';
  if (titleEl) titleEl.textContent = `${labelCn} 锁屏保护`;
  if (descEl) {
    if (!bio.loaded) {
      descEl.textContent = '正在读取系统生物识别锁屏状态…';
    } else if (!bio.available) {
      descEl.textContent = '当前设备尚未配置系统面容 ID / 密码，请在 iOS 系统设置中启用';
    } else {
      descEl.textContent = `切出后台立即拉起毛玻璃隐私幕布，返回时需通过 ${labelCn} 校验`;
    }
  }

  if (bio.pending) {
    btn.textContent = '验证中…';
    btn.disabled = true;
    btn.setAttribute('aria-disabled', 'true');
    return;
  }
  if (!bio.available) {
    btn.textContent = '设备未启用';
    btn.classList.remove('is-active');
    btn.disabled = true;
    btn.setAttribute('aria-disabled', 'true');
    return;
  }
  btn.disabled = false;
  btn.removeAttribute('aria-disabled');
  btn.classList.toggle('is-active', Boolean(bio.enabled));
  btn.textContent = bio.enabled ? '已开启' : '已关闭';
}

const SETTINGS_TIMEZONE_OPTIONS = [
  { value: 'Asia/Shanghai', label: '北京时间（Asia/Shanghai）' },
  { value: 'Asia/Hong_Kong', label: '香港时间（Asia/Hong_Kong）' },
  { value: 'Asia/Taipei', label: '台北时间（Asia/Taipei）' },
  { value: 'Asia/Singapore', label: '新加坡（Asia/Singapore）' },
  { value: 'Asia/Tokyo', label: '东京（Asia/Tokyo）' },
  { value: 'Europe/London', label: '伦敦（Europe/London）' },
  { value: 'America/New_York', label: '纽约（America/New_York）' },
  { value: 'America/Los_Angeles', label: '洛杉矶（America/Los_Angeles）' },
  { value: 'UTC', label: '协调世界时（UTC）' },
];

function renderExportHistoryList(container, items) {
  if (!container) return;
  if (!Array.isArray(items) || !items.length) {
    container.innerHTML = '<div style="font-size:11.5px;opacity:0.78;">暂未导出过数据归档，需要时可随时发起实时导出。</div>';
    return;
  }
  const statusMap = {
    completed: '已完成',
    ready: '可下载',
    pending: '打包中',
    processing: '打包中',
    expired: '已过期',
    failed: '失败',
  };
  container.innerHTML = items.slice(0, 6).map((item) => {
    const dtStr = formatShortDate(item.completedAt || item.createdAt || '');
    const st = statusMap[String(item.status || '').toLowerCase()] || '已归档';
    const kb = item.byteSize ? `${Math.max(1, Math.round(Number(item.byteSize) / 1024))} KB` : '';
    const sha = item.sha256Hex ? `SHA-256 ${String(item.sha256Hex).slice(0, 10)}…` : '';
    return `
      <div class="export-history-row">
        <span style="min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${escapeHtml(dtStr || '近期')} · ${escapeHtml(st)}${kb ? ` · ${escapeHtml(kb)}` : ''}</span>
        <span style="font-family:var(--font-mono);opacity:0.78;flex-shrink:0;">${escapeHtml(sha)}</span>
      </div>
    `;
  }).join('');
}

async function loadAndRenderExportHistory(container) {
  if (!container) return;
  try {
    const resp = await apiJson('/me/exports');
    state.exportHistory = (resp && Array.isArray(resp.items)) ? resp.items : [];
    renderExportHistoryList(container, state.exportHistory);
  } catch (err) {
    logDebugError('loadAndRenderExportHistory', err);
    container.innerHTML = `<div style="font-size:11.5px;opacity:0.78;">暂无法读取导出历史：${escapeHtml(err.message || '请稍后重试')}</div>`;
  }
}

async function handleBiometricsToggleClick(rootEl) {
  if (!isNativeIos() || !hasNativeChannel('mwBiometrics')) return;
  if (state.biometrics.pending || !state.biometrics.available) return;

  const targetEnabled = !state.biometrics.enabled;
  state.biometrics.pending = true;
  renderBiometricsSettingsRow(rootEl);

  try {
    const res = await setBiometricsEnabled(targetEnabled);
    const actualEnabled = Boolean(res?.isEnabled ?? res?.enabled);
    state.biometrics = {
      ...state.biometrics,
      available: res?.available !== undefined ? Boolean(res.available) : state.biometrics.available,
      enabled: actualEnabled,
      biometryKind: res?.biometryKind || res?.biometryType || state.biometrics.biometryKind,
      labelCn: res?.labelCn || state.biometrics.labelCn || '面容 ID',
      graceSeconds: res?.graceSeconds !== undefined ? Number(res.graceSeconds) : state.biometrics.graceSeconds,
      loaded: true,
      pending: false,
    };
    state.faceIdLock = actualEnabled;
    try {
      localStorage.setItem(STORAGE_FACEID_KEY, actualEnabled ? '1' : '0');
    } catch (storageErr) {
      logDebugError('handleBiometricsToggleClick.storage', storageErr);
    }

    if (res && res.ok) {
      await patchPreferencesSafe({ appLockEnabled: actualEnabled }, { notifyOnError: true });
      triggerHaptic('success');
      showToast(actualEnabled ? `✓ 已开启 ${state.biometrics.labelCn} 锁屏保护` : '已关闭锁屏保护');
    } else {
      triggerHaptic('gentleWarn');
      showToast(res?.error || '生物认证未通过，锁屏状态未变更');
    }
  } catch (err) {
    state.biometrics.pending = false;
    showToast(err.message || '切换锁屏保护失败');
  } finally {
    state.biometrics.pending = false;
    renderBiometricsSettingsRow(rootEl);
  }
}

/* Sheet 4: 设置 · 关怀偏好 · 时区 · 生物锁 · 真实 PIPL 数据主权导出 · 导出历史 · 同意管理 · 账号注销 */
function openSettingsSheet() {
  const body = document.getElementById('settingsSheetBody');
  const email = state.session?.email || '当前加密会话';
  const nativeBio = isNativeIos() && hasNativeChannel('mwBiometrics');
  const lateNightOn = state.preferences?.lateNightCareEnabled !== false;
  const currentTz = state.preferences?.timezone || 'Asia/Shanghai';
  let browserTz = '';
  try {
    browserTz = Intl.DateTimeFormat().resolvedOptions().timeZone || '';
  } catch (err) {
    logDebugError('openSettingsSheet.browserTz', err);
  }
  const tzOptions = [...SETTINGS_TIMEZONE_OPTIONS];
  [currentTz, browserTz].forEach((tz) => {
    if (tz && !tzOptions.some((o) => o.value === tz)) {
      tzOptions.unshift({ value: tz, label: tz });
    }
  });

  body.innerHTML = `
    <div class="s-card">
      <div class="s-label"><span>光影与琉璃氛围</span><span>Lumina 实时生效</span></div>
      <div class="s-pill-row">
        <button class="s-pill ${state.lighting === 'daylight' ? 'is-active' : ''}" data-set-light="daylight" type="button">晨光通透（原图不虚化）</button>
        <button class="s-pill ${state.lighting === 'evening' ? 'is-active' : ''}" data-set-light="evening" type="button">暮色深琉璃</button>
      </div>
    </div>

    <div class="s-card">
      <div class="s-label"><span>隐私与账户密钥</span><span>逐用户独立密钥信封加密</span></div>
      <div style="font-size:12.5px;opacity:0.82;">已登录：${escapeHtml(email)}</div>
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;">
        <div>
          <div id="faceIdTitle" style="font-size:13.5px;font-weight:600;">${escapeHtml(nativeBio ? `${state.biometrics.labelCn || '面容 ID'} 锁屏保护` : '面容 ID 锁屏保护')}</div>
          <div id="faceIdDesc" style="font-size:11.5px;opacity:0.78;margin-top:2px;">${nativeBio ? '正在读取系统锁屏状态…' : '浏览器端暂不支持系统面容 ID 锁屏，请在心络 iOS 客户端中开启'}</div>
        </div>
        <button class="s-pill" id="btnToggleFaceId" type="button" ${nativeBio ? '' : 'disabled aria-disabled="true"'}>${nativeBio ? (state.biometrics.enabled ? '已开启' : '已关闭') : '仅 iOS 客户端可用'}</button>
      </div>
      <div style="display:flex;gap:8px;margin-top:4px;">
        <button class="s-pill" id="btnSettingsLogout" type="button">退出当前账号</button>
      </div>
    </div>

    <div class="s-card">
      <div class="s-label"><span>数据主权（《个保法》第 45/47 条）</span><span>GB 45438-2025</span></div>
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;">
        <div>
          <div style="font-size:13px;font-weight:600;">导出全部加密手帐（.zip + SHA-256）</div>
          <div style="font-size:11.5px;opacity:0.78;">需通过邮箱二次验证，含原文、照片、玉签与同意记录</div>
        </div>
        <button class="s-pill is-active" id="btnExportData" type="button">实时导出</button>
      </div>
      <div id="exportResultLine" style="font-size:11.5px;opacity:0.82;word-break:break-all;"></div>
      <div class="settings-export-history">
        <div class="s-label" style="margin-bottom:2px;"><span>近期导出历史</span><span>自动留档</span></div>
        <div id="settingsExportHistory" style="display:flex;flex-direction:column;gap:5px;">
          <div style="font-size:11.5px;opacity:0.78;">正在读取近期导出记录…</div>
        </div>
      </div>
    </div>

    <div class="s-card">
      <div class="s-label"><span>关怀偏好与时区</span><span>云端实时同步</span></div>
      <div class="settings-pref-row">
        <div style="min-width:0;flex:1;">
          <div style="font-size:13.5px;font-weight:600;">深夜情绪关怀守护</div>
          <div style="font-size:11.5px;opacity:0.78;margin-top:2px;">深夜与丘比特交谈时采用更柔和舒缓的陪伴语气</div>
        </div>
        <button class="s-pill ${lateNightOn ? 'is-active' : ''}" id="btnToggleLateNightCare" type="button" aria-pressed="${lateNightOn ? 'true' : 'false'}">${lateNightOn ? '已开启' : '已关闭'}</button>
      </div>
      <div class="settings-pref-row">
        <div style="min-width:0;flex:1;">
          <label for="settingsTimezoneSelect" style="font-size:13.5px;font-weight:600;display:block;">提醒与日程时区</label>
          <div style="font-size:11.5px;opacity:0.78;margin-top:2px;">用于农历与公历记挂提醒的准时换算</div>
        </div>
        <select class="settings-tz-select" id="settingsTimezoneSelect" aria-label="提醒与日程时区">
          ${tzOptions.map((opt) => `<option value="${escapeHtml(opt.value)}" ${opt.value === currentTz ? 'selected' : ''}>${escapeHtml(opt.label)}</option>`).join('')}
        </select>
      </div>
    </div>

    <div class="s-card">
      <div class="s-label"><span>隐私同意管理（《个保法》第 14/15 条）</span><span>可随时撤回</span></div>
      <div id="settingsConsentsList" style="display:flex;flex-direction:column;gap:4px;">
        <div style="font-size:12px;opacity:0.78;">正在读取你的隐私同意记录…</div>
      </div>
    </div>

    <div class="s-card is-danger-card">
      <div class="s-label"><span>永久注销与密钥粉碎（《个保法》第 47 条）</span><span>不可撤销</span></div>
      <div style="font-size:12px;line-height:1.58;opacity:0.86;">注销将通过加密粉碎立即销毁你的独立账户主密钥（DEK）并清空全部手帐、照片、语音与聊天记录，无法找回。</div>
      <button class="s-btn-danger" id="btnDeleteAccount" type="button">永久注销账号并粉碎全部数据</button>
      <div class="delete-confirm-box" id="deleteAccountConfirmBox" hidden>
        <strong>确认永久注销账号？</strong>
        <span>点击下方按钮后将发送 6 位邮箱安全验证码完成二次身份核验，验证通过后立即执行不可逆加密粉碎。</span>
        <div style="display:flex;gap:8px;margin-top:2px;">
          <button class="s-btn-danger" id="btnConfirmDeleteProceed" type="button" style="flex:1;">确认并发送验证码</button>
          <button class="s-pill" id="btnCancelDeleteProceed" type="button">暂不注销</button>
        </div>
      </div>
      <div id="deleteResultLine" style="font-size:11.5px;opacity:0.82;"></div>
    </div>

    <div class="s-card">
      <div class="s-label"><span>双层生命安全保护通道</span><span>随时守候</span></div>
      <div style="font-size:12px;line-height:1.62;opacity:0.82;">任何箭矢层级下，若识别到极端情绪或人身安全危机，立即固定提供 12356 / 400-161-9995 / 120 / 110 / 12338 求助通道与 12110 无声短信报警指引，永不诱导病态情感依赖。</div>
    </div>
  `;

  renderBiometricsSettingsRow(body);

  body.querySelectorAll('[data-set-light]').forEach((b) => b.addEventListener('click', () => {
    applyLightingTheme(b.dataset.setLight, { persistLocal: true, syncBackend: true });
    openSettingsSheet();
  }));

  const lateNightBtn = body.querySelector('#btnToggleLateNightCare');
  if (lateNightBtn) {
    lateNightBtn.addEventListener('click', async () => {
      const nextVal = !(state.preferences?.lateNightCareEnabled !== false);
      lateNightBtn.disabled = true;
      const updated = await patchPreferencesSafe({ lateNightCareEnabled: nextVal }, { notifyOnError: true });
      lateNightBtn.disabled = false;
      if (updated) {
        lateNightBtn.classList.toggle('is-active', Boolean(updated.lateNightCareEnabled));
        lateNightBtn.setAttribute('aria-pressed', updated.lateNightCareEnabled ? 'true' : 'false');
        lateNightBtn.textContent = updated.lateNightCareEnabled ? '已开启' : '已关闭';
        showToast(updated.lateNightCareEnabled ? '✓ 已开启深夜情绪关怀守护' : '已关闭深夜情绪关怀守护');
      }
    });
  }

  const tzSelect = body.querySelector('#settingsTimezoneSelect');
  if (tzSelect) {
    tzSelect.addEventListener('change', async () => {
      const nextTz = tzSelect.value;
      if (!nextTz) return;
      tzSelect.disabled = true;
      const updated = await patchPreferencesSafe({ timezone: nextTz }, { notifyOnError: true });
      tzSelect.disabled = false;
      if (updated) {
        showToast(`✓ 提醒时区已更新为 ${updated.timezone || nextTz}`);
        refreshBootstrap({ keepPersonId: true }).catch((err) => logDebugError('settingsTimezone.refresh', err));
      } else {
        tzSelect.value = state.preferences?.timezone || 'Asia/Shanghai';
      }
    });
  }

  body.querySelector('#btnToggleFaceId').addEventListener('click', () => handleBiometricsToggleClick(body));
  const lo = body.querySelector('#btnSettingsLogout');
  if (lo) {
    lo.addEventListener('click', async () => {
      lo.disabled = true;
      try {
        await apiJson('/auth/logout', { method: 'POST', body: { refreshToken: state.session?.refreshToken } });
      } catch (err) {
        logDebugError('settingsLogout.revoke', err);
      }
      await purgeAllNativeData();
      resetAllAccountState();
      openAuthGate();
    });
  }
  const exportHistoryEl = body.querySelector('#settingsExportHistory');
  body.querySelector('#btnExportData').addEventListener('click', () => (
    handleLivePiplExport(body.querySelector('#exportResultLine'), exportHistoryEl)
  ));

  const delBtn = body.querySelector('#btnDeleteAccount');
  const delConfirmBox = body.querySelector('#deleteAccountConfirmBox');
  const delCancelBtn = body.querySelector('#btnCancelDeleteProceed');
  const delProceedBtn = body.querySelector('#btnConfirmDeleteProceed');
  const delStatusEl = body.querySelector('#deleteResultLine');
  if (delBtn && delConfirmBox) {
    delBtn.addEventListener('click', () => {
      delConfirmBox.hidden = false;
      delConfirmBox.scrollIntoView({ behavior: state.reduceMotion ? 'instant' : 'smooth', block: 'nearest' });
    });
  }
  if (delCancelBtn && delConfirmBox) {
    delCancelBtn.addEventListener('click', () => {
      delConfirmBox.hidden = true;
    });
  }
  if (delProceedBtn) {
    delProceedBtn.addEventListener('click', () => handleLiveAccountDelete(delStatusEl));
  }

  openSheet('settingsSheet');
  body.scrollTop = 0;
  loadAndRenderConsents(body.querySelector('#settingsConsentsList'));
  loadAndRenderExportHistory(exportHistoryEl);
  if (nativeBio) {
    syncBiometricsFromNative().then(() => {
      if (document.getElementById('settingsSheet')?.classList.contains('is-open')) {
        renderBiometricsSettingsRow(body);
      }
    }).catch((err) => logDebugError('openSettingsSheet.syncBiometrics', err));
  }
}

async function handleLivePiplExport(statusEl, historyContainer = null) {
  if (!state.session?.email) return;
  const reauthToken = await requestStepUpReauthToken({
    title: '二次安全验证 · 数据主权导出',
    description: '依据《个人信息保护法》第 45 条，打包导出解密手帐前需完成邮箱一次性验证码校验。',
    confirmLabel: '验证并导出 (.zip)',
    danger: false,
  });
  if (!reauthToken) {
    if (statusEl) statusEl.textContent = '已取消数据导出';
    return;
  }
  if (statusEl) statusEl.textContent = '二次授权已通过，正在打包解密归档…';
  try {
    const exp = await apiJson('/me/exports', {
      method: 'POST',
      headers: { 'X-Reauth-Token': reauthToken },
      body: { asyncMode: false },
    });
    let dlResp = null;
    if (exp.exportId && exp.downloadToken) {
      dlResp = await fetch(`${API_BASE}/me/exports/${exp.exportId}/download`, {
        headers: {
          Authorization: `Bearer ${state.session.accessToken}`,
          'X-Export-Token': exp.downloadToken,
        },
      });
    }
    if ((!dlResp || !dlResp.ok) && exp.downloadPath) {
      dlResp = await fetch(exp.downloadPath, {
        headers: { Authorization: `Bearer ${state.session.accessToken}` },
      });
    }
    if (!dlResp || !dlResp.ok) {
      throw new Error(localizeApiError(`HTTP ${dlResp ? dlResp.status : 'network'}`, dlResp?.status || 0));
    }

    const blob = await dlResp.blob();
    const kbText = ` · ${Math.max(1, Math.round(blob.size / 1024))} KB`;
    const filename = `mindweave_export_${String(exp.exportId || 'archive').slice(0, 8)}.zip`;
    const shaShort = (exp.sha256Hex || '').slice(0, 20);

    if (isNativeIos() && hasNativeChannel('mwShare')) {
      if (statusEl) statusEl.textContent = `归档已就绪${kbText}，正在唤起 iOS 系统分享保存…`;
      const base64Data = await blobToBase64(blob);
      const shareRes = await shareNativeFile({
        filename,
        mimeType: 'application/zip',
        base64Data,
        title: '心络 MindWeave 数据主权归档包',
      });
      if (!shareRes || !shareRes.ok) {
        const reason = shareRes?.error || '系统分享面板调用失败';
        if (statusEl) statusEl.textContent = `导出包交付未成功：${reason}`;
        showToast(`分享保存未完成：${reason}`);
        return;
      }
      if (shareRes.completed) {
        triggerHaptic('success');
        if (statusEl) statusEl.textContent = `✓ 已通过系统分享保存${kbText} · SHA-256: ${shaShort}…`;
        showToast('✓ 已通过系统分享交付完整 GB 45438-2025 归档包');
      } else {
        if (statusEl) statusEl.textContent = `已关闭系统分享面板（未保存）${kbText} · SHA-256: ${shaShort}…`;
        showToast('已取消保存，可再次点击导出');
      }
    } else {
      const url = URL.createObjectURL(blob);
      state.objectUrls.add(url);
      const a = document.createElement('a');
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      // MW-131: Keep blob URL alive 60s for slow download managers, and clean up timers on logout
      const revokeTimer = setTimeout(() => {
        state.objectUrlTimers.delete(revokeTimer);
        try { URL.revokeObjectURL(url); } catch (err) { logDebugError('piplExport.revokeUrl', err); }
        state.objectUrls.delete(url);
      }, 60000);
      state.objectUrlTimers.add(revokeTimer);
      if (statusEl) statusEl.textContent = `✓ 导出包已开始下载${kbText} · SHA-256: ${shaShort}…`;
      showToast('✓ 已生成完整 GB 45438-2025 数据主权归档包');
    }

    if (statusEl && exp.sha256Hex) {
      const copyBtn = document.createElement('button');
      copyBtn.type = 'button';
      copyBtn.className = 's-pill';
      copyBtn.style.marginLeft = '8px';
      copyBtn.style.height = '24px';
      copyBtn.style.fontSize = '11px';
      copyBtn.textContent = '复制 SHA-256';
      copyBtn.addEventListener('click', async () => {
        const res = await copyToClipboard(exp.sha256Hex, { localOnly: false });
        if (res?.ok) showToast('✓ 已复制归档包 SHA-256 校验值');
      });
      statusEl.appendChild(copyBtn);
    }

    const histEl = historyContainer || document.getElementById('settingsExportHistory');
    if (histEl) loadAndRenderExportHistory(histEl);
  } catch (err) {
    if (statusEl) statusEl.textContent = `导出暂未完成：${err.message}`;
    showToast(err.message || '导出失败');
  }
}

async function handleLiveAccountDelete(statusEl) {
  if (!state.session?.email) return;
  const reauthToken = await requestStepUpReauthToken({
    title: '最终安全验证 · 永久注销并粉碎数据',
    description: '此操作不可撤销：验证通过后将立即销毁你的独立加密主密钥（DEK）并清空全部手帐数据。',
    confirmLabel: '确认永久注销并粉碎',
    danger: true,
  });
  if (!reauthToken) {
    if (statusEl) statusEl.textContent = '已取消账号注销';
    return;
  }
  if (statusEl) statusEl.textContent = '正在执行密钥粉碎与账号注销…';
  try {
    await apiJson('/me', {
      method: 'DELETE',
      headers: { 'X-Reauth-Token': reauthToken },
    });
    await purgeAllNativeData();
    resetAllAccountState();
    openAuthGate();
    showToast('✓ 账号已永久注销，加密主密钥与全部数据已粉碎');
  } catch (err) {
    if (statusEl) statusEl.textContent = `注销未完成：${err.message || '请稍后重试'}`;
    showToast(err.message || '注销账号失败');
  }
}

/* Sheet 5: 农历/公历完整双历 + 单次/每年循环日期核对 (`MW-027`) */
function isSolarDateInPast(year, month, day) {
  const now = new Date();
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const picked = new Date(year, month - 1, day);
  return picked < today;
}

function getWheelSummaryLabel() {
  const recSuffix = state.wheelRule === 'yearly' ? '每年循环' : '单次提醒';
  if (state.wheelCalendar === 'lunar') {
    const lunarTxt = formatLunarDisplay(state.wheelLunarMonth, state.wheelLunarDay, state.wheelIsLeapMonth);
    return `${lunarTxt} · ${recSuffix}`;
  }
  if (state.wheelRule === 'yearly') {
    return `每年 公历${state.wheelMonth}月${state.wheelDay}日`;
  }
  return `公历 ${state.wheelYear}年${state.wheelMonth}月${state.wheelDay}日 · ${recSuffix}`;
}

function updateDateWheelPickerDom(body) {
  if (!body) return;
  const isLunar = state.wheelCalendar === 'lunar';
  const isYearly = state.wheelRule === 'yearly';

  if (!isLunar) {
    const maxSolarDays = daysInSolarMonth(isYearly ? 2024 : state.wheelYear, state.wheelMonth);
    if (state.wheelDay > maxSolarDays) state.wheelDay = maxSolarDays;
  } else if (state.wheelLunarDay > 30) {
    state.wheelLunarDay = 30;
  }

  body.querySelectorAll('[data-wheel-cal]').forEach((b) => {
    const active = b.dataset.wheelCal === state.wheelCalendar;
    b.classList.toggle('is-active', active);
    b.setAttribute('aria-selected', active ? 'true' : 'false');
  });
  body.querySelectorAll('[data-wheel-rule]').forEach((b) => {
    const active = b.dataset.wheelRule === state.wheelRule;
    b.classList.toggle('is-active', active);
    b.setAttribute('aria-pressed', active ? 'true' : 'false');
  });

  const leapRow = body.querySelector('#wheelLeapRow');
  const leapBtn = body.querySelector('#btnWheelLeapMonth');
  if (leapRow) leapRow.hidden = !isLunar;
  if (leapBtn) {
    leapBtn.classList.toggle('is-active', Boolean(state.wheelIsLeapMonth));
    leapBtn.setAttribute('aria-pressed', state.wheelIsLeapMonth ? 'true' : 'false');
    leapBtn.textContent = state.wheelIsLeapMonth ? '✓ 闰月已开启' : '平月（轻点切换闰月）';
  }

  const leadStr = state.wheelLeadDays.join(',');
  body.querySelectorAll('[data-wheel-lead]').forEach((b) => {
    b.classList.toggle('is-active', b.dataset.wheelLead === leadStr);
  });

  const previewEl = body.querySelector('#wheelSummaryPreview');
  if (previewEl) previewEl.textContent = getWheelSummaryLabel();

  const warnEl = body.querySelector('#wheelDateWarn');
  const pastSolarOnce = !isLunar && !isYearly && isSolarDateInPast(state.wheelYear, state.wheelMonth, state.wheelDay);
  if (warnEl) {
    warnEl.hidden = !pastSolarOnce;
    if (pastSolarOnce) {
      warnEl.textContent = '单次提醒日期不能早于今天，请选择今天之后的日期或切换为「每年循环」。';
    }
  }

  const confirmBtn = body.querySelector('#btnConfirmWheel');
  if (confirmBtn) {
    confirmBtn.disabled = pastSolarOnce;
    confirmBtn.textContent = `确认落墨 · ${leadDaysLabel(state.wheelLeadDays)}提醒`;
  }

  const gridHost = body.querySelector('#wheelGridHost');
  if (!gridHost) return;

  const currentYear = new Date().getFullYear();
  const years = Array.from({ length: 6 }, (_, i) => currentYear + i);
  const months = Array.from({ length: 12 }, (_, i) => i + 1);

  if (isLunar) {
    const lunarDays = Array.from({ length: 30 }, (_, i) => i + 1);
    gridHost.innerHTML = `
      <div class="wheel-grid is-two-col">
        <div class="wheel-col-wrap">
          <span class="wheel-col-head">农历月份</span>
          <div class="wheel-col" data-wheel-col="lm">
            ${months.map((m) => `<button class="wheel-opt ${m === state.wheelLunarMonth ? 'is-sel' : ''}" data-wlm="${m}" type="button">${state.wheelIsLeapMonth ? '闰' : ''}${LUNAR_MONTH_NAMES[m - 1]}</button>`).join('')}
          </div>
        </div>
        <div class="wheel-col-wrap">
          <span class="wheel-col-head">农历日期</span>
          <div class="wheel-col" data-wheel-col="ld">
            ${lunarDays.map((d) => `<button class="wheel-opt ${d === state.wheelLunarDay ? 'is-sel' : ''}" data-wld="${d}" type="button">${LUNAR_DAY_NAMES[d - 1]}</button>`).join('')}
          </div>
        </div>
      </div>
    `;
    gridHost.querySelectorAll('[data-wlm]').forEach((b) => b.addEventListener('click', () => {
      state.wheelLunarMonth = Number(b.dataset.wlm);
      triggerHaptic('porcelainTick');
      updateDateWheelPickerDom(body);
    }));
    gridHost.querySelectorAll('[data-wld]').forEach((b) => b.addEventListener('click', () => {
      state.wheelLunarDay = Number(b.dataset.wld);
      triggerHaptic('porcelainTick');
      updateDateWheelPickerDom(body);
    }));
  } else {
    const maxDay = daysInSolarMonth(isYearly ? 2024 : state.wheelYear, state.wheelMonth);
    const solarDays = Array.from({ length: maxDay }, (_, i) => i + 1);
    gridHost.innerHTML = `
      <div class="wheel-grid ${isYearly ? 'is-two-col' : ''}">
        ${!isYearly ? `
          <div class="wheel-col-wrap">
            <span class="wheel-col-head">年份</span>
            <div class="wheel-col" data-wheel-col="y">
              ${years.map((y) => `<button class="wheel-opt ${y === state.wheelYear ? 'is-sel' : ''}" data-wy="${y}" type="button">${y}年</button>`).join('')}
            </div>
          </div>
        ` : ''}
        <div class="wheel-col-wrap">
          <span class="wheel-col-head">月份</span>
          <div class="wheel-col" data-wheel-col="m">
            ${months.map((m) => `<button class="wheel-opt ${m === state.wheelMonth ? 'is-sel' : ''}" data-wm="${m}" type="button">${m}月</button>`).join('')}
          </div>
        </div>
        <div class="wheel-col-wrap">
          <span class="wheel-col-head">日期</span>
          <div class="wheel-col" data-wheel-col="d">
            ${solarDays.map((d) => `<button class="wheel-opt ${d === state.wheelDay ? 'is-sel' : ''}" data-wd="${d}" type="button">${d}日</button>`).join('')}
          </div>
        </div>
      </div>
    `;
    gridHost.querySelectorAll('[data-wy]').forEach((b) => b.addEventListener('click', () => {
      state.wheelYear = Number(b.dataset.wy);
      triggerHaptic('yearDetent');
      updateDateWheelPickerDom(body);
    }));
    gridHost.querySelectorAll('[data-wm]').forEach((b) => b.addEventListener('click', () => {
      state.wheelMonth = Number(b.dataset.wm);
      triggerHaptic('porcelainTick');
      updateDateWheelPickerDom(body);
    }));
    gridHost.querySelectorAll('[data-wd]').forEach((b) => b.addEventListener('click', () => {
      state.wheelDay = Number(b.dataset.wd);
      triggerHaptic('porcelainTick');
      updateDateWheelPickerDom(body);
    }));
  }

  // Keep selected option scrolled into view within each scrollable wheel column (offsetParent-safe)
  const centerWheelCols = () => {
    gridHost.querySelectorAll('.wheel-col').forEach((col) => {
      const sel = col.querySelector('.wheel-opt.is-sel');
      if (!sel || col.clientHeight <= 0) return;
      const colRect = col.getBoundingClientRect();
      const selRect = sel.getBoundingClientRect();
      const relTop = selRect.top - colRect.top + col.scrollTop;
      col.scrollTop = Math.max(0, relTop - col.clientHeight / 2 + selRect.height / 2);
    });
  };
  centerWheelCols();
  requestAnimationFrame(centerWheelCols);
}

function openDateWheelSheet(draftRecId, editReminder = null) {
  if (draftRecId !== undefined) state.wheelDraftRecId = draftRecId;
  const p = currentPerson();
  if (!p) return;
  const editingReminder = editReminder && editReminder.id ? editReminder : null;
  const draft = !editingReminder && state.wheelDraftRecId
    ? p.records.find((r) => r.id === state.wheelDraftRecId)
    : null;
  const body = document.getElementById('dateWheelBody');

  // Always start from a valid future default date (tomorrow) if stored solar date is in the past
  const tomorrow = getDefaultFutureSolarDate(1);
  if (editingReminder) {
    state.wheelCalendar = editingReminder.isLunar ? 'lunar' : 'solar';
    state.wheelRule = editingReminder.rule === 'yearly' ? 'yearly' : 'once';
    state.wheelIsLeapMonth = Boolean(editingReminder.isLeapMonth);
    state.wheelLeadDays = Array.isArray(editingReminder.leadDays) && editingReminder.leadDays.length
      ? editingReminder.leadDays
      : [1, 0];
    state.wheelTitleDraft = editingReminder.title || `给${p.name}准备心意`;
    if (editingReminder.isLunar && editingReminder.targetMonth && editingReminder.targetDay) {
      state.wheelLunarMonth = Number(editingReminder.targetMonth);
      state.wheelLunarDay = Number(editingReminder.targetDay);
    } else if (editingReminder.onceDate && /^\d{4}-\d{2}-\d{2}/.test(editingReminder.onceDate)) {
      state.wheelYear = Number(editingReminder.onceDate.slice(0, 4));
      state.wheelMonth = Number(editingReminder.onceDate.slice(5, 7));
      state.wheelDay = Number(editingReminder.onceDate.slice(8, 10));
    } else if (editingReminder.targetMonth && editingReminder.targetDay) {
      state.wheelMonth = Number(editingReminder.targetMonth);
      state.wheelDay = Number(editingReminder.targetDay);
    }
    if (!editingReminder.isLunar && state.wheelRule === 'once' && isSolarDateInPast(state.wheelYear, state.wheelMonth, state.wheelDay)) {
      state.wheelYear = tomorrow.year;
      state.wheelMonth = tomorrow.month;
      state.wheelDay = tomorrow.day;
    }
  } else {
    if (isSolarDateInPast(state.wheelYear, state.wheelMonth, state.wheelDay)) {
      state.wheelYear = tomorrow.year;
      state.wheelMonth = tomorrow.month;
      state.wheelDay = tomorrow.day;
    }
    state.wheelCalendar = draft?.cardMeta?.isLunar ? 'lunar' : 'solar';
    state.wheelRule = draft?.cardMeta?.rule === 'yearly' ? 'yearly' : 'once';
    state.wheelIsLeapMonth = Boolean(draft?.cardMeta?.isLeapMonth);
    state.wheelLeadDays = [1, 0];
    state.wheelTitleDraft = draft?.card_title || draft?.text?.slice(0, 28) || `给${p.name}准备心意`;
  }

  body.innerHTML = `
    <div class="s-card">
      <div class="s-label"><span>${editingReminder ? '编辑记挂提醒' : '记挂原话'}</span><span>${escapeHtml(editingReminder ? editingReminder.lunar_label : (draft?.lunar_label || '农历/公历双历'))}</span></div>
      <div style="font-family:var(--font-serif);font-size:14px;line-height:1.62;">${escapeHtml(editingReminder ? `修改「${p.name}」的记挂日期或提醒规则。` : (draft?.text || `为「${p.name}」核对一个需要提前提醒的温暖日子。`))}</div>
      <input class="wheel-title-input" id="wheelTitleInput" type="text" maxlength="120" placeholder="输入记挂事项标题…" aria-label="提醒标题" />
    </div>
    <div class="s-card">
      <div class="wheel-controls-bar">
        <div class="wheel-seg-group" role="tablist" aria-label="历法选择">
          <button class="wheel-seg-btn" data-wheel-cal="solar" role="tab" type="button">公历</button>
          <button class="wheel-seg-btn" data-wheel-cal="lunar" role="tab" type="button">农历</button>
        </div>
        <div class="wheel-seg-group" role="group" aria-label="重复周期">
          <button class="wheel-seg-btn" data-wheel-rule="once" type="button">单次提醒</button>
          <button class="wheel-seg-btn" data-wheel-rule="yearly" type="button">每年循环</button>
        </div>
      </div>

      <div class="wheel-leap-row" id="wheelLeapRow" hidden>
        <span>农历闰月选项（仅生辰/纪念日在闰月时开启）</span>
        <button class="s-pill" id="btnWheelLeapMonth" type="button" style="height:26px;font-size:11.5px;">平月（轻点切换闰月）</button>
      </div>

      <div class="s-label"><span>日期核对</span><span id="wheelSummaryPreview"></span></div>
      <div id="wheelGridHost"></div>
      <div class="wheel-warn-line" id="wheelDateWarn" hidden role="alert"></div>

      <div class="s-pill-row" aria-label="提前提醒天数">
        <button class="s-pill" data-wheel-lead="7,1,0" type="button">提前 7 天</button>
        <button class="s-pill is-active" data-wheel-lead="1,0" type="button">提前 1 天</button>
        <button class="s-pill" data-wheel-lead="0" type="button">当天</button>
      </div>

      <button class="s-btn-primary" id="btnConfirmWheel" type="button" style="margin-top:4px;">${editingReminder ? '保存提醒修改' : '确认落墨并提前 1 天提醒'}</button>
    </div>
  `;

  const titleInput = body.querySelector('#wheelTitleInput');
  if (titleInput) {
    titleInput.value = state.wheelTitleDraft;
    attachImeEnterGuard(titleInput);
    titleInput.addEventListener('input', () => {
      state.wheelTitleDraft = titleInput.value;
    });
  }

  body.querySelectorAll('[data-wheel-cal]').forEach((b) => b.addEventListener('click', () => {
    state.wheelCalendar = b.dataset.wheelCal === 'lunar' ? 'lunar' : 'solar';
    triggerHaptic('selection');
    updateDateWheelPickerDom(body);
  }));
  body.querySelectorAll('[data-wheel-rule]').forEach((b) => b.addEventListener('click', () => {
    state.wheelRule = b.dataset.wheelRule === 'yearly' ? 'yearly' : 'once';
    triggerHaptic('selection');
    updateDateWheelPickerDom(body);
  }));
  body.querySelector('#btnWheelLeapMonth')?.addEventListener('click', () => {
    state.wheelIsLeapMonth = !state.wheelIsLeapMonth;
    triggerHaptic('selection');
    updateDateWheelPickerDom(body);
  });
  body.querySelectorAll('[data-wheel-lead]').forEach((b) => b.addEventListener('click', () => {
    state.wheelLeadDays = b.dataset.wheelLead.split(',').map(Number);
    triggerHaptic('selection');
    updateDateWheelPickerDom(body);
  }));

  body.querySelector('#btnConfirmWheel').addEventListener('click', async () => {
    const title = (titleInput?.value || state.wheelTitleDraft || '').trim() || `记挂「${p.name}」`;
    const isLunar = state.wheelCalendar === 'lunar';
    const isYearly = state.wheelRule === 'yearly';

    if (!isLunar && !isYearly && isSolarDateInPast(state.wheelYear, state.wheelMonth, state.wheelDay)) {
      showToast('单次提醒日期不能早于今天，请选择未来日期或切换为每年循环');
      return;
    }

    const basePayload = {
      title: title.slice(0, 240),
      rule: isYearly ? 'yearly' : 'once',
      isLunar,
      isLeapMonth: isLunar ? Boolean(state.wheelIsLeapMonth) : false,
      leadDays: state.wheelLeadDays,
    };

    if (isLunar) {
      basePayload.targetMonth = state.wheelLunarMonth;
      basePayload.targetDay = state.wheelLunarDay;
    } else if (isYearly) {
      basePayload.targetMonth = state.wheelMonth;
      basePayload.targetDay = state.wheelDay;
    } else {
      const maxD = daysInSolarMonth(state.wheelYear, state.wheelMonth);
      const safeDay = Math.min(state.wheelDay, maxD);
      basePayload.onceDate = `${state.wheelYear}-${String(state.wheelMonth).padStart(2, '0')}-${String(safeDay).padStart(2, '0')}`;
    }

    const confirmBtn = body.querySelector('#btnConfirmWheel');
    if (confirmBtn) confirmBtn.disabled = true;
    try {
      if (isNativeIos() && hasNativeChannel('mwNativeUI')) {
        requestNativeNotificationPermission().catch((err) => logDebugError('dateWheel.notifyPerm', err));
      }
      const summaryTxt = getWheelSummaryLabel();
      if (editingReminder) {
        await apiJson(`/reminders/${editingReminder.id}`, {
          method: 'PATCH',
          headers: { 'If-Match': `"${editingReminder.version}"` },
          body: basePayload,
        });
        triggerHaptic('success');
        closeAllSheets();
        await refreshBootstrap({ keepPersonId: true });
        openDossierSheet();
        showToast(`✓ 已更新提醒 · ${summaryTxt}`);
        return;
      }

      await apiJson('/reminders', {
        method: 'POST',
        body: { personId: p.id, ...basePayload },
      });
      if (draft) {
        await apiJson(`/materials/${draft.id}`, {
          method: 'PATCH',
          headers: { 'If-Match': `"${draft.version}"` },
          body: {
            cardMeta: {
              ...(draft.cardMeta || {}),
              lunarHint: `✓ 已落墨 ${summaryTxt}（${leadDaysLabel(state.wheelLeadDays)}）`,
            },
          },
        });
      }
      triggerHaptic('success');
      closeAllSheets();
      await refreshBootstrap({ keepPersonId: true });
      showToast(`✦ 已落墨 ${summaryTxt} 并写入提醒`);
    } catch (err) {
      showToast(err.message || (editingReminder ? '更新提醒失败' : '写入提醒失败'));
    } finally {
      if (confirmBtn) confirmBtn.disabled = false;
    }
  });

  openSheet('dateWheelSheet');
  body.scrollTop = 0;
  updateDateWheelPickerDom(body);
  state.wheelEditReminderId = editingReminder ? editingReminder.id : null;
}

/* ============================================================================
   9. SPOTLIGHT ⌘K & APPLE PHOTOS DARKROOM LIGHTBOX
   ============================================================================ */
function openSpotlight() {
  const opener = document.activeElement;
  closeArrowPopover();
  closeAllSheets({ suppressReturnFocus: true });
  const overlay = document.getElementById('spotlightOverlay');
  const backdrop = document.getElementById('spotlightBackdrop');
  if (!overlay) return;
  if (opener && opener instanceof HTMLElement && opener !== document.body && !overlay.contains(opener) && !modalReturnFocusMap.has('spotlightOverlay')) {
    modalReturnFocusMap.set('spotlightOverlay', opener);
  }
  if (backdrop) {
    backdrop.classList.add('is-open');
    backdrop.setAttribute('aria-hidden', 'false');
  }
  overlay.classList.add('is-open');
  renderSpotlight();
  syncModalAriaState();
  if (!isNativeIos()) {
    setTimeout(() => document.getElementById('spotInput')?.focus(), 40);
  }
}
function closeSpotlight({ suppressReturnFocus = false } = {}) {
  const overlay = document.getElementById('spotlightOverlay');
  const backdrop = document.getElementById('spotlightBackdrop');
  const wasOpen = Boolean(overlay?.classList.contains('is-open'));
  if (overlay) overlay.classList.remove('is-open');
  if (backdrop) {
    backdrop.classList.remove('is-open');
    backdrop.setAttribute('aria-hidden', 'true');
  }
  const inp = document.getElementById('spotInput');
  if (inp) inp.value = '';
  if (wasOpen) syncModalAriaState({ suppressReturnFocus });
}

// MW-107: Highlight matches on RAW unescaped text first, then escape every fragment cleanly!
function hlText(rawText, query) {
  const raw = String(rawText ?? '');
  const q = String(query || '').trim();
  if (!q) return escapeHtml(raw);
  const escRe = q.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const re = new RegExp(escRe, 'gi');
  let out = '';
  let lastIdx = 0;
  let match;
  while ((match = re.exec(raw)) !== null) {
    if (match[0].length === 0) {
      re.lastIndex += 1;
      continue;
    }
    if (match.index > lastIdx) {
      out += escapeHtml(raw.slice(lastIdx, match.index));
    }
    out += `<mark class="spot-mark">${escapeHtml(match[0])}</mark>`;
    lastIdx = match.index + match[0].length;
  }
  if (lastIdx < raw.length) {
    out += escapeHtml(raw.slice(lastIdx));
  }
  return out;
}

function renderSpotlight() {
  const q = (document.getElementById('spotInput')?.value || '').trim();
  const ql = q.toLowerCase();
  const curP = currentPerson();
  const box = document.getElementById('spotResults');
  if (!box) return;

  // MW-106: Graceful zero-person Spotlight empty state (NEVER dead-blank!)
  if (!curP && !state.people.length) {
    box.innerHTML = `
      <div class="spot-empty-state">
        <div>还没有建立人物手帐</div>
        <div class="spot-empty-sub">在欢迎页载入示范集或新添第一位人物后，即可随时全局检索。</div>
      </div>
    `;
    return;
  }
  const items = [];

  // MW-078: Scan ALL persons (current person first, then every other person), ALL materials, ALL facts, ALL reminders!
  const orderedPeople = curP
    ? [curP, ...state.people.filter((x) => x.id !== curP.id)]
    : [...state.people];

  // 1. Direct person switch hits (when searching)
  if (q && state.spotFilter === 'all') {
    orderedPeople.forEach((o) => {
      if (o.id === curP?.id) return;
      const hay = `${o.name || ''} ${o.role || ''} ${o.roleTag || ''} ${o.shortMemo || ''}`.toLowerCase();
      if (hay.includes(ql)) {
        const isSilverO = isSilverPerson(o);
        const veiledO = isSilverO && isSilverPersonVeiled(o);
        items.push({
          icon: isSilverO ? '🛡' : '👤',
          title: `切换至「${o.name}」`,
          sub: veiledO ? `${o.role} · 银盾边界保护中` : o.role,
          go: () => { closeSpotlight({ suppressReturnFocus: true }); selectPerson(o.id); },
        });
      }
    });
  }

  // 2. Scan ALL Reminders across ALL persons
  if (state.spotFilter === 'all' || state.spotFilter === 'reminder') {
    orderedPeople.forEach((person) => {
      const isSilverP = isSilverPerson(person);
      const veiledP = isSilverP && isSilverPersonVeiled(person);
      (person.care_days || []).forEach((cd) => {
        const hay = `${person.name || ''} ${cd.title || ''} ${cd.date_label || ''} ${cd.lunar_label || ''} ${cd.eventDate || ''}`.toLowerCase();
        if (!ql || hay.includes(ql)) {
          items.push({
            icon: veiledP ? '🛡' : '🔔',
            title: veiledP ? `${person.name} · 银盾边界提醒（已收起）` : `${person.name} · ${cd.title}`,
            sub: veiledP
              ? '银盾边界留痕 · 轻触进入档案查看'
              : `${cd.date_label} · ${cd.lunar_label} · ${cd.days_left}${cd.lead_chip ? ` · ${cd.lead_chip}` : ''}`,
            go: () => {
              closeSpotlight({ suppressReturnFocus: true });
              if (person.id !== state.personId) selectPerson(person.id);
              openDossierSheet();
            },
          });
        }
      });
    });
  }

  // 3. Scan ALL Facts across ALL persons
  if (state.spotFilter === 'all' || state.spotFilter === 'fact') {
    orderedPeople.forEach((person) => {
      const isSilverP = isSilverPerson(person);
      const factsVeiled = isSilverP && isSilverPersonVeiled(person);
      (person.facts || []).forEach((f) => {
        const hay = `${person.name || ''} ${f.kind || ''} ${f.text || ''}`.toLowerCase();
        if (!ql || hay.includes(ql)) {
          items.push({
            icon: factsVeiled ? '🛡' : '✦',
            title: factsVeiled ? `${person.name} · 银盾边界玉签（已收起）` : `${f.kind} · ${f.text}`,
            sub: factsVeiled ? '银盾边界留痕 · 轻触进入查看' : `${person.name} · 人物玉签`,
            go: () => {
              closeSpotlight({ suppressReturnFocus: true });
              if (person.id !== state.personId) selectPerson(person.id);
              openDossierSheet();
            },
          });
        }
      });
    });
  }

  // 4. Scan ALL Materials across ALL persons (NO 10-item cap; respects Silver Shield veil!)
  if (state.spotFilter !== 'fact' && state.spotFilter !== 'reminder') {
    orderedPeople.forEach((person) => {
      (person.records || []).forEach((r) => {
        const cat = r.type === 'shield-log' ? 'shield' : r.type;
        if (state.spotFilter !== 'all' && state.spotFilter !== cat) return;
        const body = r.backText || r.caption || (r.segments && r.segments.join('')) || r.summary || r.text || '';
        const hay = `${person.name || ''} ${r.card_title || ''} ${r.tag || ''} ${r.date || ''} ${body}`.toLowerCase();
        if (!ql || hay.includes(ql)) {
          const veiled = isSilverRecordVeiled(person, r.id);
          const icon = veiled ? '🛡' : (r.type === 'voice' ? '🎙' : r.type === 'photo' ? '🖼' : r.type === 'chat' ? '💬' : r.type === 'shield-log' ? '🛡' : r.type === 'draft' ? '✎' : '✦');
          const prefix = person.id !== curP?.id ? `${person.name} · ` : '';
          items.push({
            icon,
            title: veiled
              ? `${person.name} · 边界留痕已收起（${r.date || ''}）`
              : `${prefix}${r.card_title || r.tag || r.date}`,
            sub: veiled
              ? '银盾边界留痕 · 轻触进入查看'
              : `${person.name} · ${r.date} · ${body.slice(0, 46)}`,
            go: () => {
              // MW-078: Cross-person hit switches to target person, switches to 纸页, scrolls smoothly & flashes .is-jump-flash!
              jumpToRecord(r.id, person.id);
            },
          });
        }
      });
    });
  }

  // MW-106: Never show empty quotes `含「」` when query is empty!
  if (!items.length) {
    if (!q) {
      box.innerHTML = `
        <div class="spot-empty-state">
          <div>${state.spotFilter === 'all' ? '输入关键词，搜索全部人物的手帐、玉签与提醒' : '当前分类下暂无记录'}</div>
          <div class="spot-empty-sub">${state.spotFilter === 'all' ? '可输入人名、食物忌口、纪念日或聊天关键词。' : '可切换上方「全部」标签，或回到主页随手记一笔。'}</div>
        </div>
      `;
    } else {
      box.innerHTML = `<div class="spot-empty-state">未在全部人物档案中找到含「${escapeHtml(q)}」的记忆</div>`;
    }
    return;
  }

  const visibleItems = items.slice(0, 60);
  const hintBarHtml = !q
    ? '<div class="spot-hint-bar">输入关键词，搜索全部人物的手帐、玉签与提醒</div>'
    : '';
  box.innerHTML = hintBarHtml + visibleItems.map((it, i) => `
    <button class="spot-item" data-sp-i="${i}" type="button">
      <span class="spot-item-icon" aria-hidden="true">${it.icon}</span>
      <span style="flex:1;min-width:0;">
        <div style="font-size:13px;font-weight:500;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${hlText(it.title, q)}</div>
        <div style="font-size:11.5px;opacity:0.78;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${hlText(it.sub, q)}</div>
      </span>
      <span style="opacity:0.56;font-size:12px;" aria-hidden="true">↗</span>
    </button>
  `).join('');
  box.querySelectorAll('[data-sp-i]').forEach((b) => b.addEventListener('click', () => visibleItems[Number(b.dataset.spI)].go()));
}

function setLightboxZoom(nextScale = 1) {
  state.lbZoom = nextScale > 1 ? 2 : 1;
  const mainImg = document.getElementById('lbMainImg');
  if (mainImg) {
    mainImg.style.transform = state.lbZoom > 1 ? 'scale(2)' : 'scale(1)';
    mainImg.classList.toggle('is-zoomed', state.lbZoom > 1);
  }
}

function setTicketFlipped(nextFlipped) {
  const card = document.getElementById('mwTicketCard3d');
  const hint = document.getElementById('mwTicketHint');
  const flipped = Boolean(nextFlipped);
  state.ticketFlipped = flipped;
  if (card) {
    card.classList.toggle('is-flipped', flipped);
    card.setAttribute('aria-pressed', flipped ? 'true' : 'false');
    card.setAttribute('aria-label', flipped ? '轻触翻转回照片正面' : '轻触卡片翻转，查看背面文字');
  }
  if (hint) {
    hint.textContent = flipped ? '轻触翻转回照片正面' : '轻触卡片翻转，查看背面文字';
  }
  triggerHaptic('selection');
}

function openTicketBackEditor() {
  const rec = state.ticketPhotos[state.ticketIndex];
  if (!rec) return;
  const td = getPhotoTicketData(rec);
  const textEl = document.getElementById('mwTicketBackText');
  const editorEl = document.getElementById('mwTicketBackEditor');
  const taEl = document.getElementById('mwTicketEditTextarea');
  const editBtn = document.getElementById('btnTicketEditBack');
  state.ticketEditing = true;
  if (!state.ticketFlipped) setTicketFlipped(true);
  if (textEl) textEl.hidden = true;
  if (editorEl) editorEl.hidden = false;
  if (editBtn) editBtn.hidden = true;
  if (taEl) {
    taEl.value = td.backText || '';
    try { taEl.focus({ preventScroll: true }); } catch (err) { logDebugError('openTicketBackEditor.focus', err); }
  }
}

function closeTicketBackEditor() {
  state.ticketEditing = false;
  const textEl = document.getElementById('mwTicketBackText');
  const editorEl = document.getElementById('mwTicketBackEditor');
  const editBtn = document.getElementById('btnTicketEditBack');
  if (textEl) textEl.hidden = false;
  if (editorEl) editorEl.hidden = true;
  if (editBtn) editBtn.hidden = false;
}

async function saveTicketBackNote() {
  if (state.ticketSaving) return;
  const p = currentPerson();
  const rec = state.ticketPhotos[state.ticketIndex];
  const taEl = document.getElementById('mwTicketEditTextarea');
  const saveBtn = document.getElementById('btnTicketEditSave');
  if (!p || !rec || !taEl) return;

  const nextText = taEl.value.trim();
  const prevBack = rec.backText;
  const prevCaption = rec.caption;
  const prevCardMeta = { ...(rec.cardMeta || {}) };
  const nextSource = rec.backSource || (rec.mediaType === 'video_clip' ? '短视频配文' : '随手拍配文');
  const nextCardMeta = {
    ...prevCardMeta,
    backText: nextText,
    back_text: nextText,
    backSource: nextSource,
  };

  state.ticketSaving = true;
  if (saveBtn) {
    saveBtn.disabled = true;
    saveBtn.textContent = '保存中…';
  }

  rec.backText = nextText;
  rec.backSource = nextSource;
  rec.cardMeta = nextCardMeta;
  if (nextText) {
    rec.caption = nextText;
    rec.text = nextText;
  }

  try {
    if (state.session?.accessToken && UUID_RE.test(String(rec.id || ''))) {
      const patchBody = { cardMeta: nextCardMeta };
      if (nextText) patchBody.body = nextText;
      let updated = null;
      try {
        updated = await apiJson(`/materials/${rec.id}`, {
          method: 'PATCH',
          headers: rec.version ? { 'If-Match': `"${rec.version}"` } : {},
          body: patchBody,
        });
      } catch (err) {
        if (err && (err.status === 409 || err.status === 412)) {
          updated = await apiJson(`/materials/${rec.id}`, {
            method: 'PATCH',
            body: patchBody,
          });
        } else {
          throw err;
        }
      }
      if (updated) {
        rec.version = updated.version || rec.version;
        if (updated.cardMeta) rec.cardMeta = updated.cardMeta;
      }
    }
    closeTicketBackEditor();
    renderTicketModal();
    renderFeed();
    showToast(nextText ? '✓ 已将文字落墨于照片背面' : '✓ 已清空照片背面文字');
  } catch (err) {
    rec.backText = prevBack;
    rec.caption = prevCaption;
    rec.cardMeta = prevCardMeta;
    showToast(err.message || '保存照片背面文字失败');
  } finally {
    state.ticketSaving = false;
    if (saveBtn) {
      saveBtn.disabled = false;
      saveBtn.textContent = '保存背面';
    }
  }
}

function withInstantTicketSwitch(fn) {
  const card = document.getElementById('mwTicketCard3d');
  if (card) card.classList.add('is-switching');
  fn();
  if (card) {
    // Force layout flush so instant unflip commits before re-enabling 3D flip transition
    void card.offsetWidth;
    requestAnimationFrame(() => card.classList.remove('is-switching'));
  }
}

function stepTicketModal(delta) {
  if (!state.ticketPhotos.length) return;
  withInstantTicketSwitch(() => {
    state.ticketEditing = false;
    state.ticketFlipped = false;
    state.ticketIndex = (state.ticketIndex + delta + state.ticketPhotos.length) % state.ticketPhotos.length;
    renderTicketModal();
  });
}

function openTicketModalById(recId) {
  const p = currentPerson();
  if (!p || isSilverPerson(p)) return;
  const photos = sortRecordsChronologically(p.records || []).filter((r) => r.type === 'photo' && r.img);
  if (!photos.length) return;
  closeArrowPopover();
  state.ticketPhotos = photos;
  state.ticketIndex = Math.max(0, photos.findIndex((x) => x.id === recId));
  state.ticketFlipped = false;
  state.ticketEditing = false;
  state.ticketSaving = false;

  const modal = document.getElementById('mwTicketModal');
  if (!modal) return;
  withInstantTicketSwitch(() => {
    const card = document.getElementById('mwTicketCard3d');
    if (card) card.classList.remove('is-flipped');
    renderTicketModal();
  });
  modal.classList.add('is-open');
  document.documentElement.classList.add('mw-ticket-open');
  syncModalAriaState();
  syncNativeStatusBar();
}

function closeTicketModal() {
  const modal = document.getElementById('mwTicketModal');
  const card = document.getElementById('mwTicketCard3d');
  state.ticketFlipped = false;
  state.ticketEditing = false;
  state.ticketSaving = false;
  if (card) {
    card.classList.remove('is-flipped');
    card.setAttribute('aria-pressed', 'false');
  }
  closeTicketBackEditor();
  if (modal) modal.classList.remove('is-open');
  document.documentElement.classList.remove('mw-ticket-open');
  syncModalAriaState();
  syncNativeStatusBar();
}

function renderTicketModal() {
  const p = currentPerson();
  if (!p || isSilverPerson(p)) {
    closeTicketModal();
    return;
  }
  // Keep ticket list in sync with live person records (e.g. after favorite/bg/delete)
  const livePhotos = sortRecordsChronologically(p.records || []).filter((r) => r.type === 'photo' && r.img);
  if (!livePhotos.length) {
    closeTicketModal();
    return;
  }
  const curId = state.ticketPhotos[state.ticketIndex]?.id;
  state.ticketPhotos = livePhotos;
  const foundIdx = curId ? livePhotos.findIndex((x) => x.id === curId) : state.ticketIndex;
  state.ticketIndex = foundIdx >= 0 ? foundIdx : Math.min(state.ticketIndex, livePhotos.length - 1);

  const rec = state.ticketPhotos[state.ticketIndex];
  if (!rec) return;
  const td = getPhotoTicketData(rec);
  const safeImg = sanitizeImageUrl(rec.img);
  const total = state.ticketPhotos.length;

  const modal = document.getElementById('mwTicketModal');
  const card = document.getElementById('mwTicketCard3d');
  const counterEl = document.getElementById('mwTicketCounter');
  if (counterEl) {
    counterEl.textContent = `${String(state.ticketIndex + 1).padStart(2, '0')} / ${String(total).padStart(2, '0')}`;
  }

  const favBtn = document.getElementById('btnTicketFav');
  if (favBtn) {
    favBtn.textContent = rec.fav ? '★' : '☆';
    favBtn.classList.toggle('is-active', Boolean(rec.fav));
    favBtn.classList.toggle('is-fav', Boolean(rec.fav));
    favBtn.setAttribute('aria-pressed', rec.fav ? 'true' : 'false');
    favBtn.setAttribute('aria-label', rec.fav ? '取消珍藏此相片' : '珍藏此相片');
    favBtn.title = rec.fav ? '已珍藏' : '珍藏';
  }
  const bgBtn = document.getElementById('btnTicketSetBg');
  if (bgBtn) {
    const isBg = p.activeHeroMaterialId === rec.id;
    bgBtn.textContent = isBg ? '✓' : '✦';
    bgBtn.classList.toggle('is-active', isBg);
    bgBtn.setAttribute('aria-label', isBg ? '此相片已是当前背景' : '将此相片设为人物背景');
    bgBtn.title = isBg ? '已是当前背景' : '映作背景';
  }

  const imgEl = document.getElementById('mwTicketImg');
  const blurEl = document.getElementById('mwTicketBlurImg');
  if (imgEl) {
    imgEl.src = safeImg;
    imgEl.alt = td.title;
  }
  if (blurEl) {
    blurEl.src = safeImg;
  }

  // Hydrate live OKLab dominant color wash + WCAG >= 5.5:1 matte back on BOTH modal and 3D card
  hydrateTicketElementOklab([modal, card], imgEl, rec.palette);

  const vidPill = document.getElementById('mwTicketVideoPill');
  if (vidPill) {
    vidPill.hidden = td.mediaType !== 'video_clip';
    if (td.mediaType === 'video_clip') vidPill.textContent = `▶ ${td.duration}`;
  }
  const backPill = document.getElementById('mwTicketBackPill');
  if (backPill) {
    backPill.hidden = !td.hasBack;
  }

  const frontTitle = document.getElementById('mwTicketFrontTitle');
  if (frontTitle) frontTitle.textContent = td.title;
  const stubY = document.getElementById('mwTicketStubYear');
  const stubM = document.getElementById('mwTicketStubMonth');
  const stubD = document.getElementById('mwTicketStubDay');
  if (stubY) stubY.textContent = td.year;
  if (stubM) stubM.textContent = td.month;
  if (stubD) stubD.textContent = td.day;

  const backTitle = document.getElementById('mwTicketBackTitle');
  if (backTitle) backTitle.textContent = td.title;
  const backDate = document.getElementById('mwTicketBackDate');
  if (backDate) backDate.textContent = td.dotDate;
  const backLoc = document.getElementById('mwTicketBackLoc');
  if (backLoc) {
    backLoc.textContent = td.location ? `· ${td.location}` : '';
    backLoc.hidden = !td.location;
  }

  const sourceChip = document.getElementById('mwTicketSourceChip');
  if (sourceChip) {
    sourceChip.textContent = td.backSource || '随手拍配文';
  }
  const editBtn = document.getElementById('btnTicketEditBack');
  if (editBtn) {
    editBtn.textContent = td.hasBack ? '✎ 编辑背面' : '✎ 补记背面';
    editBtn.hidden = Boolean(state.ticketEditing);
  }

  const backTextEl = document.getElementById('mwTicketBackText');
  const backEditorEl = document.getElementById('mwTicketBackEditor');
  if (backTextEl) {
    backTextEl.hidden = Boolean(state.ticketEditing);
    backTextEl.classList.toggle('mw-ticket-back-empty', !td.hasBack);
    backTextEl.textContent = td.hasBack
      ? td.backText
      : '照片背面暂未落字，轻触右上角「补记背面」即可写下这一刻的故事。';
  }
  if (backEditorEl) {
    backEditorEl.hidden = !state.ticketEditing;
  }

  const personaTag = document.getElementById('mwTicketPersonaTag');
  if (personaTag) {
    personaTag.textContent = `致 · ${p.name}`;
  }

  if (card) {
    card.dataset.hasBack = td.hasBack ? 'true' : 'false';
    card.dataset.mediaType = td.mediaType;
    card.classList.toggle('is-flipped', Boolean(state.ticketFlipped));
    card.setAttribute('aria-pressed', state.ticketFlipped ? 'true' : 'false');
    card.setAttribute('aria-label', state.ticketFlipped ? '轻触翻转回照片正面' : '轻触卡片翻转，查看背面文字');
  }
  const hintEl = document.getElementById('mwTicketHint');
  if (hintEl) {
    hintEl.textContent = state.ticketFlipped ? '轻触翻转回照片正面' : '轻触卡片翻转，查看背面文字';
  }

  const prevBtn = document.getElementById('btnTicketPrev');
  const nextBtn = document.getElementById('btnTicketNext');
  if (prevBtn) prevBtn.hidden = total <= 1;
  if (nextBtn) nextBtn.hidden = total <= 1;

  const dotsEl = document.getElementById('mwTicketDots');
  if (dotsEl) {
    if (total <= 1) {
      dotsEl.innerHTML = '';
    } else {
      dotsEl.innerHTML = state.ticketPhotos.map((ph, i) => {
        const phData = getPhotoTicketData(ph);
        return `<button class="mw-ticket-dot ${i === state.ticketIndex ? 'is-active' : ''}" data-ticket-dot="${i}" type="button" role="tab" aria-selected="${i === state.ticketIndex ? 'true' : 'false'}" aria-label="查看第 ${i + 1} 张相片：${escapeHtml(phData.title)}"></button>`;
      }).join('');
      dotsEl.querySelectorAll('[data-ticket-dot]').forEach((btn) => {
        btn.addEventListener('click', (e) => {
          e.stopPropagation();
          const idx = Number(btn.dataset.ticketDot);
          if (Number.isFinite(idx) && idx !== state.ticketIndex) {
            withInstantTicketSwitch(() => {
              state.ticketEditing = false;
              state.ticketFlipped = false;
              state.ticketIndex = idx;
              renderTicketModal();
            });
          }
        });
      });
    }
  }
}

function openLightboxById(recId) {
  openTicketModalById(recId);
}

function closeLightbox() {
  closeTicketModal();
  const lb = document.getElementById('lightboxOverlay');
  if (lb) lb.classList.remove('is-open');
  setLightboxZoom(1);
  syncModalAriaState();
  syncNativeStatusBar();
}

function renderLightbox() {
  if (document.getElementById('mwTicketModal')?.classList.contains('is-open')) {
    renderTicketModal();
    return;
  }
  const rec = state.lbPhotos[state.lbIndex];
  const p = currentPerson();
  if (!rec || !p) return;
  setLightboxZoom(1);
  document.getElementById('lbCounter').textContent = `${String(state.lbIndex + 1).padStart(2, '0')} / ${String(state.lbPhotos.length).padStart(2, '0')} · ${rec.date} · ${rec.tag}`;
  const mainImg = document.getElementById('lbMainImg');
  mainImg.src = sanitizeImageUrl(rec.img);
  mainImg.alt = rec.caption || rec.scene_label || '暗房相片';
}

/* ============================================================================
   10. 1-CLICK LIVE SEEDING INTO POSTGRESQL (MW-112 CONCURRENCY=5 PARALLEL POOL)
   ============================================================================ */
async function runWithConcurrency(tasks, concurrency = 5) {
  const limit = Math.max(1, Math.min(concurrency, tasks.length || 1));
  let cursor = 0;
  const workers = Array.from({ length: limit }, async () => {
    while (cursor < tasks.length) {
      const idx = cursor;
      cursor += 1;
      await tasks[idx]();
    }
  });
  await Promise.all(workers);
}

function resolveSeedAssetUrl(explicitUrl, slugKey) {
  if (explicitUrl && typeof explicitUrl === 'string') {
    const clean = sanitizeImageUrl(explicitUrl);
    if (clean) return clean;
  }
  if (!slugKey || typeof slugKey !== 'string') return '';
  const cleanKey = slugKey.trim().replace(/^\/+/, '').replace(/\.webp$/i, '');
  if (!cleanKey) return '';
  if (cleanKey.startsWith('assets/')) return `/${cleanKey}.webp`;
  return `/assets/v16/${cleanKey}.webp`;
}

function parseSeedDurationSeconds(raw) {
  if (typeof raw === 'number' && Number.isFinite(raw) && raw > 0) return Math.round(raw);
  const s = String(raw || '').trim();
  const mmss = s.match(/^(\d{1,2}):(\d{2})$/);
  if (mmss) return Number(mmss[1]) * 60 + Number(mmss[2]);
  const n = Number(s);
  return Number.isFinite(n) && n > 0 ? Math.round(n) : 18;
}

const TRAIT_KIND_TO_FACT_TYPE = {
  like: { type: 'preference', polarity: 'positive' },
  avoid: { type: 'taboo', polarity: 'negative' },
  banter: { type: 'preference', polarity: 'neutral' },
  clue: { type: 'note', polarity: 'positive' },
  boundary: { type: 'taboo', polarity: 'negative' },
};

async function seedDemoPackIntoBackend() {
  if (state.seeding) return;
  state.seeding = true;
  const btn = document.getElementById('btnLoadDemoPack');
  const track = document.getElementById('seedProgressTrack');
  const fill = document.getElementById('seedProgressFill');
  const lbl = document.getElementById('seedProgressLabel');
  if (btn) btn.disabled = true;
  track.classList.add('is-active');

  try {
    fill.style.width = '6%';
    lbl.textContent = '正在载入示范手帐清单…';
    const bundleResp = await fetch('/assets/v16/seed_bundle.json');
    const bundle = await bundleResp.json();
    const personas = bundle.personas || [];

    // Phase 1: Create persons in deterministic order (fast JSON POSTs)
    const seededEntries = [];
    for (let i = 0; i < personas.length; i += 1) {
      const src = personas[i];
      const isSrcSilver = src.tier === 'silver' || Boolean(src.shield);
      fill.style.width = `${Math.round(8 + ((i + 1) / Math.max(1, personas.length)) * 16)}%`;
      lbl.textContent = `正在建立人物页「${src.name}」(${i + 1}/${personas.length})…`;
      const heroPrint = !isSrcSilver
        ? ((src.stage_prints || []).find((pr) => pr.slug === src.hero_key) || (src.stage_prints && src.stage_prints[0]) || null)
        : null;
      const rawFacts = Array.isArray(src.persona_description?.facts) && src.persona_description.facts.length
        ? src.persona_description.facts
        : (src.traits || []).map((t) => ({ kind: t.kind || 'clue', text: t.label || t.text || '' }));
      const prompts = (src.cupid?.prompts && src.cupid.prompts.length)
        ? src.cupid.prompts
        : (src.cupid_context?.prompts || []);
      const shortMemo = src.persona_description?.summary || src.cupid_context?.summary || src.vibe_line || '';
      const contextSub = src.stage_cue || src.vibe_line || '';

      const personDto = await apiJson('/persons', {
        method: 'POST',
        body: {
          nameCn: src.name,
          roleTag: (src.role || '').split('·').pop().trim() || '手帐人物',
          contextSub: String(contextSub).slice(0, 120),
          shortMemo: String(shortMemo).slice(0, 240),
          traits: rawFacts.slice(0, 4).map((f) => String(f.text || '').slice(0, 180)).filter(Boolean),
          tier: isSrcSilver ? 'silver' : (src.tier || 'gold'),
          visualTokens: isSrcSilver
            ? { cupidPromptsCsv: prompts.join('|').slice(0, 240) }
            : {
                faceZone: heroPrint?.faceZone || 'center',
                deskFocus: heroPrint?.deskFocus || '54% 24%',
                phoneFocus: heroPrint?.phoneFocus || '54% 24%',
                cupidPromptsCsv: prompts.join('|').slice(0, 240),
              },
        },
      });
      seededEntries.push({ idx: i, src, isSrcSilver, rawFacts, pid: personDto.id, heroPrint });
    }

    // Phase 2: Build parallel task queue across all personas (concurrency = 5 -> <2s total!)
    const childTasks = [];
    for (const entry of seededEntries) {
      const { idx: i, src, isSrcSilver, rawFacts, pid, heroPrint } = entry;

      // Hero portrait upload + versioned token PATCH (strictly skipped on Silver Shield & no-hero personas!)
      const heroUrl = !isSrcSilver ? resolveSeedAssetUrl(src.hero_url, src.hero_key) : '';
      if (!isSrcSilver && heroUrl) {
        childTasks.push(async () => {
          const imgResp = await fetch(heroUrl);
          if (!imgResp.ok) return;
          const blob = await imgResp.blob();
          const fname = heroUrl.split('/').pop() || 'hero.webp';
          const fd = new FormData();
          fd.append('file', blob, fname);
          const afterUpload = await apiJson(`/persons/${pid}/photos/main`, { method: 'POST', body: fd });
          if (heroPrint && afterUpload) {
            const mergedTokens = {
              ...(afterUpload.visualTokens || {}),
              faceZone: heroPrint.faceZone || afterUpload.visualTokens?.faceZone || 'center',
              deskFocus: heroPrint.deskFocus || afterUpload.visualTokens?.deskFocus || '54% 24%',
              phoneFocus: heroPrint.phoneFocus || afterUpload.visualTokens?.phoneFocus || '54% 24%',
            };
            Object.keys(mergedTokens).forEach((k) => {
              const v = mergedTokens[k];
              if (v !== null && typeof v === 'object') delete mergedTokens[k];
            });
            await apiJson(`/persons/${pid}`, {
              method: 'PATCH',
              headers: { 'If-Match': `"${afterUpload.version}"` },
              body: { visualTokens: mergedTokens },
            });
          }
        });
      }

      // Facts
      for (const f of rawFacts.slice(0, 4)) {
        const text = String(f.text || f.label || '').trim();
        if (!text) continue;
        const mapped = LABEL_TO_FACT_TYPE[f.kind]
          || TRAIT_KIND_TO_FACT_TYPE[String(f.kind || '').toLowerCase()]
          || { type: isSrcSilver ? 'taboo' : 'preference', polarity: isSrcSilver ? 'negative' : 'positive' };
        childTasks.push(() => apiJson(`/persons/${pid}/facts`, {
          method: 'POST',
          body: { type: mapped.type, polarity: mapped.polarity, content: text },
        }));
      }

      // Voice memos
      for (const v of (src.voice_memos || [])) {
        const segs = Array.isArray(v.segments) && v.segments.length
          ? v.segments
          : String(v.transcript || '').split(/(?<=[。！？!?])\s*/).map((s) => s.trim()).filter(Boolean);
        const bodyTxt = String(v.transcript || segs.join('') || v.title || '语音速记').trim();
        childTasks.push(() => apiJson(`/persons/${pid}/materials`, {
          method: 'POST',
          body: {
            kind: 'voice',
            title: v.card_title || v.title || v.tag || '语音速记',
            body: bodyTxt,
            isFavorite: Boolean(v.fav),
            cardMeta: {
              dateLabel: v.date,
              timeLabel: v.time || '',
              tag: v.tag || '语音速记',
              duration: parseSeedDurationSeconds(v.duration),
              segments: segs.length ? segs : [bodyTxt],
              ring: v.ring || 1,
              angle: v.angle || 54,
              sourceCaptureId: v.source_capture_id || null,
            },
          },
        }));
      }

      // Decomposed WeChat chats
      for (const c of (src.chat_records || [])) {
        const msgs = (c.messages || []).slice(0, 6).map((m) => {
          const isMe = m.side === 'me' || m.sender === 'me' || m.sender === '我' || m.from === '我' || m.is_target === false;
          return {
            from: isMe ? '我' : (m.from || m.sender || src.name),
            sender: isMe ? 'me' : 'them',
            text: m.text,
          };
        });
        childTasks.push(() => apiJson(`/persons/${pid}/materials`, {
          method: 'POST',
          body: {
            kind: 'chat',
            title: c.card_title || c.title || c.tag || '微信片段',
            body: c.distilled || c.summary || msgs.map((m) => `${m.from}：${m.text}`).join('\n') || '微信对话记录',
            snippet: (c.takeaway || c.summary || '').slice(0, 120),
            isFavorite: Boolean(c.fav),
            cardMeta: {
              dateLabel: c.date,
              timeLabel: c.time || '',
              tag: c.tag || '微信片段',
              summary: c.takeaway || c.summary || '',
              messages: msgs,
              ring: c.ring || 1,
              angle: c.angle || 168,
              sourceCaptureId: c.source_capture_id || null,
            },
          },
        }));
      }

      // Real photo / video_clip ticket cards (strictly skipped on Silver Shield!)
      if (!isSrcSilver) {
        for (const ph of (src.photo_records || [])) {
          const photoUrl = resolveSeedAssetUrl(ph.photo_url || ph.asset, ph.media_slug || ph.photo_key);
          if (!photoUrl) continue;
          childTasks.push(async () => {
            const prResp = await fetch(photoUrl);
            if (!prResp.ok) return;
            const pBlob = await prResp.blob();
            const fname = photoUrl.split('/').pop() || 'photo.webp';
            const mediaType = ph.media_type === 'video_clip' || ph.ticket_meta?.media_type === 'video_clip'
              ? 'video_clip'
              : 'photo';
            const duration = ph.duration || ph.ticket_meta?.duration || null;
            const backText = typeof ph.back_text === 'string'
              ? ph.back_text.trim()
              : [ph.story_text, ph.caption, ph.note].filter((x) => typeof x === 'string' && x.trim()).join('\n\n').trim();
            const backSource = ph.back_source || (mediaType === 'video_clip' ? '短视频配文' : '随手拍配文');
            const photoTitle = ph.title || ph.tag || ph.scene_label || '生活留影';
            const tm = ph.ticket_meta || null;
            const happenedOn = tm && tm.year && tm.month && tm.day
              ? `${String(tm.year).padStart(4, '20')}-${String(tm.month).padStart(2, '0')}-${String(tm.day).padStart(2, '0')}`
              : null;

            const fd = new FormData();
            fd.append('photo', pBlob, fname);
            fd.append('kind', 'photo');
            fd.append('title', photoTitle);
            fd.append('body', backText || photoTitle);
            if (happenedOn && /^\d{4}-\d{2}-\d{2}$/.test(happenedOn)) {
              fd.append('happenedOn', happenedOn);
            }
            fd.append('isFavorite', ph.fav ? 'true' : 'false');
            fd.append('cardMeta', JSON.stringify({
              dateLabel: ph.date || '',
              timeLabel: ph.time || '',
              tag: ph.tag || photoTitle,
              title: photoTitle,
              sceneLabel: ph.scene_label || tm?.location || ph.tag || '',
              palette: ph.palette || [],
              ring: ph.ring || 1,
              angle: ph.angle || 132,
              backText,
              back_text: backText,
              backSource,
              backSourceCaptureIds: ph.back_source_capture_ids || [],
              sourceCaptureId: ph.source_capture_id || null,
              mediaType,
              mediaDuration: duration || '',
              duration: duration || null,
              ticketMeta: tm,
              intentBucket: ph.intent_bucket || null,
              ingestionTrace: ph.ingestion_trace || null,
            }));
            await apiJson(`/persons/${pid}/materials`, { method: 'POST', body: fd });
          });
        }
      }

      // Silver shield logs
      for (const sl of (src.shield_logs || [])) {
        const logText = sl.text || [sl.fact, sl.countermeasure ? `应对：${sl.countermeasure}` : ''].filter(Boolean).join('\n') || '边界留痕';
        childTasks.push(() => apiJson(`/persons/${pid}/materials`, {
          method: 'POST',
          body: {
            kind: 'note',
            title: sl.title || sl.tag || '边界留痕',
            body: logText,
            isFavorite: Boolean(sl.fav),
            cardMeta: {
              dateLabel: sl.date,
              timeLabel: sl.time || '',
              tag: sl.tag || '边界留痕',
              ring: sl.ring || 1,
              angle: sl.angle || 45,
              sourceCaptureId: sl.source_capture_id || null,
            },
          },
        }));
      }

      // Draft slip
      if (src.draft_slip) {
        const dr = src.draft_slip;
        childTasks.push(() => apiJson(`/persons/${pid}/materials`, {
          method: 'POST',
          body: {
            kind: 'draft',
            title: dr.tag || '待核对日期',
            body: dr.text || '',
            isFavorite: Boolean(dr.fav),
            cardMeta: {
              dateLabel: dr.date,
              tag: dr.tag || '待核对日期',
              lunarLabel: dr.lunar_label || '',
              lunarHint: dr.lunar_hint || '待核对日期 ✎ · 轻点选择',
              ring: dr.ring || 2,
              angle: dr.angle || 212,
            },
          },
        }));
      }

      // Care reminders (strictly only when persona actually has explicit care_days — zero forced peer countdowns!)
      const firstCare = (src.care_days && src.care_days[0]) || null;
      if (firstCare && firstCare.title) {
        const soonDate = new Date(Date.now() + 86400000 * (4 + i)).toISOString().slice(0, 10);
        childTasks.push(() => apiJson('/reminders', {
          method: 'POST',
          body: { personId: pid, title: firstCare.title, rule: 'once', onceDate: soonDate, leadDays: [1, 0] },
        }));
      }
    }

    let doneCount = 0;
    const totalTasks = Math.max(1, childTasks.length);
    lbl.textContent = `正在并发加密写入 ${totalTasks} 项手帐与留影…`;
    const wrappedTasks = childTasks.map((fn) => async () => {
      await fn();
      doneCount += 1;
      const pct = Math.min(98, Math.round(24 + (doneCount / totalTasks) * 74));
      fill.style.width = `${pct}%`;
      if (doneCount % 6 === 0 || doneCount === totalTasks) {
        lbl.textContent = `正在并发加密写入手帐（${doneCount}/${totalTasks}）…`;
      }
    });
    await runWithConcurrency(wrappedTasks, 5);

    fill.style.width = '100%';
    lbl.textContent = `✓ 全部 ${personas.length} 位示范人物已加密备妥，正在开启手帐…`;
    await refreshBootstrap({ keepPersonId: false });
    showToast(`✦ 已载入 ${personas.length} 位心络日常示范人物`);
  } catch (err) {
    lbl.textContent = `载入中断：${err.message}`;
    showToast(err.message || '载入示范集失败');
  } finally {
    state.seeding = false;
    if (btn) btn.disabled = false;
  }
}

/* ============================================================================
   11. AUTH GATE (DEV 1-TAP + MANUAL EMAIL OTP)
   ============================================================================ */
function resetSeedProgressUi() {
  state.seeding = false;
  const track = document.getElementById('seedProgressTrack');
  const fill = document.getElementById('seedProgressFill');
  const lbl = document.getElementById('seedProgressLabel');
  const btn = document.getElementById('btnLoadDemoPack');
  if (track) track.classList.remove('is-active');
  if (fill) fill.style.width = '0%';
  if (lbl) lbl.textContent = '';
  if (btn) btn.disabled = false;
}

function resetAuthGateUi() {
  state.otpChallenge = null;
  state.otpRequesting = false;
  const emailEl = document.getElementById('authEmailInput');
  const otpEl = document.getElementById('authOtpInput');
  const otpRow = document.getElementById('authOtpRow');
  const hint = document.getElementById('authHint');
  const consentBox = document.getElementById('authConsentBox');
  const consentCheck = document.getElementById('authConsentCheckbox');
  const briefEl = document.getElementById('authPrivacyBrief');
  const briefBtn = document.getElementById('btnTogglePrivacyBrief');
  if (emailEl) emailEl.value = '';
  if (otpEl) otpEl.value = '';
  if (otpRow) otpRow.style.display = 'none';
  if (hint) hint.textContent = '';
  if (consentBox) consentBox.classList.remove('is-error');
  if (consentCheck) consentCheck.checked = false;
  if (briefEl) briefEl.hidden = true;
  if (briefBtn) {
    briefBtn.setAttribute('aria-expanded', 'false');
    briefBtn.textContent = '查看隐私告知摘要 ▾';
  }
}

function resetAllAccountState() {
  abortCupidStream('logout');
  saveSession(null);
  try { localStorage.removeItem(STORAGE_GUEST_EMAIL_KEY); } catch (err) { logDebugError('reset.removeGuestEmail', err); }
  try { localStorage.removeItem(STORAGE_LIGHTING_KEY); } catch (err) { logDebugError('reset.removeLighting', err); }
  try { localStorage.removeItem(STORAGE_FACEID_KEY); } catch (err) { logDebugError('reset.removeFaceId', err); }
  setOfflineState(false);
  state.people = [];
  state.personId = null;
  state.inboxItems = [];
  state.inboxCount = 0;
  state.scale = 'folio';
  state.dirFilter = 'all';
  state.showNewPersonForm = false;
  state.capMode = 'voice';
  state.shieldGlobalOpen = false;
  state.unveiledIds.clear();
  state.dossierRevealedIds.clear();
  state.consents = [];
  state.exportHistory = [];
  state.selectedRingId = null;
  state.cupidMessages = {};
  state.cupidLoaded.clear();
  state.cupidAttachedIds.clear();
  state.cupidThinking = false;
  state.cupidTraceOpen = false;
  state.cupidTraceOpenByPerson.clear();
  state.cupidClearConfirmOpen = false;
  state.cupidPerspectiveOpen = false;
  state.cupidPerspectiveOpenByKey.clear();
  state.cupidAskedPromptsByPerson.clear();
  state.dossierEditPersonOpen = false;
  state.dossierEditFactId = null;
  state.dossierDeletePersonConfirm = false;
  state.wheelEditReminderId = null;
  state.lbPhotos = [];
  state.lbIndex = 0;
  state.lbZoom = 1;
  state.ticketPhotos = [];
  state.ticketIndex = 0;
  state.ticketFlipped = false;
  state.ticketEditing = false;
  state.ticketSaving = false;
  state.faceIdLock = false;
  state.capNativePhotoFile = null;
  state.captureSubmitting = false;
  state.capReminderDateManual = false;
  state.folioFactsExpandedByPerson.clear();
  state.expandedRecordIds.clear();
  state.expandedInboxIds.clear();
  state.careRibbonExpanded = false;
  state.lastFadedFactByPerson.clear();
  state.inboxTierDraftById.clear();
  state.inboxRevealedIds.clear();
  stopCaptureVoice({ keepBlob: false, skipCancelBridge: false });
  clearCaptureWechatFile();
  clearAllDispatchReceipts();
  state.pendingShortcutAction = null;
  state.pendingNotificationEvent = null;
  for (const tid of state.objectUrlTimers) {
    clearTimeout(tid);
  }
  state.objectUrlTimers.clear();
  for (const url of state.objectUrls) {
    try { URL.revokeObjectURL(url); } catch (err) { logDebugError('reset.revokeUrl', err); }
  }
  state.objectUrls.clear();
  stopVoicePlayback({ resetProgress: true });
  state.voiceProgressById.clear();
  purgeAllNativeData().catch((err) => logDebugError('reset.purgeNative', err));
  state.lighting = 'daylight';
  document.documentElement.setAttribute('data-lighting', 'daylight');
  document.documentElement.setAttribute('data-tier', 'gold');
  document.documentElement.setAttribute('data-has-photo', 'false');
  document.documentElement.classList.remove('is-scrolled', 'mw-ticket-open');
  closeArrowPopover();
  closeAllSheets({ suppressReturnFocus: true });
  closeCupid();
  closeVoiceArc({ clearDraft: true, skipCancelBridge: false });
  closeSpotlight({ suppressReturnFocus: true });
  closeTicketModal();
  closeLightbox();
  closeCrisisModal();
  closeStepUpModal(null);
  closeConfirmModal(false);
  renderDirectoryBadge();
  // Wipe all text & file inputs to prevent cross-account draft / photo leakage (MW-080)
  document.querySelectorAll('input[type="file"]').forEach((inp) => {
    try { inp.value = ''; } catch (err) { logDebugError('reset.clearFileInput', err); }
  });
  const capPhotoName = document.getElementById('capPhotoName');
  if (capPhotoName) capPhotoName.textContent = '选择一张生活或人像照片（自动剥离 EXIF 并提取色域）';
  const capPhotoDrop = document.getElementById('capPhotoDrop');
  if (capPhotoDrop) capPhotoDrop.classList.remove('is-show');
  const cap = document.getElementById('capTextarea');
  if (cap) cap.value = '';
  const voiceIn = document.getElementById('voiceArcInput');
  if (voiceIn) voiceIn.value = '';
  const spot = document.getElementById('spotInput');
  if (spot) spot.value = '';
  const cupidIn = document.getElementById('cupidChatInput');
  if (cupidIn) {
    cupidIn.value = '';
    autoResizeCupidInput(cupidIn);
  }
  const cupidBody = document.getElementById('cupidChatBody');
  if (cupidBody) cupidBody.innerHTML = '';
  const dossierBody = document.getElementById('dossierSheetBody');
  if (dossierBody) dossierBody.innerHTML = '';
  const dirBody = document.getElementById('directorySheetBody');
  if (dirBody) dirBody.innerHTML = '';
  const settingsBody = document.getElementById('settingsSheetBody');
  if (settingsBody) settingsBody.innerHTML = '';
  const wheelBody = document.getElementById('dateWheelBody');
  if (wheelBody) wheelBody.innerHTML = '';
  const feed = document.getElementById('feedViewport');
  if (feed) feed.innerHTML = '';
  const titleEl = document.getElementById('personNameTitle');
  if (titleEl) titleEl.textContent = '心络';
  const sealsEl = document.getElementById('dockSealsCluster');
  if (sealsEl) sealsEl.innerHTML = '';
  const bgImg = document.getElementById('backdropImg');
  if (bgImg) {
    bgImg.onload = null;
    bgImg.removeAttribute('src');
    bgImg.removeAttribute('data-loaded-key');
  }
  const lbImg = document.getElementById('lbMainImg');
  if (lbImg) lbImg.removeAttribute('src');
  const tkImg = document.getElementById('mwTicketImg');
  if (tkImg) tkImg.removeAttribute('src');
  const tkBlur = document.getElementById('mwTicketBlurImg');
  if (tkBlur) tkBlur.removeAttribute('src');
  const tkEdit = document.getElementById('mwTicketEditTextarea');
  if (tkEdit) tkEdit.value = '';
  resetSeedProgressUi();
  resetAuthGateUi();
  syncModalAriaState();
  syncNativeStatusBar();
}

function ensureAuthConsentChecked() {
  const cb = document.getElementById('authConsentCheckbox');
  const box = document.getElementById('authConsentBox');
  const hint = document.getElementById('authHint');
  if (!cb || cb.checked) {
    if (box) box.classList.remove('is-error');
    return true;
  }
  if (box) box.classList.add('is-error');
  if (hint) hint.textContent = '请先勾选同意《心络隐私政策》与《敏感个人信息告知书》后再继续登录';
  cb.focus();
  return false;
}

async function recordInitialAuthConsents() {
  const kinds = ['privacy_policy', 'sensitive_personal_info', 'ai_processing'];
  await Promise.allSettled(
    kinds.map((consentKind) =>
      apiJson('/me/consents', {
        method: 'POST',
        body: {
          consentKind,
          policyVersion: PIPL_POLICY_VERSION,
          granted: true,
        },
      }),
    ),
  );
}

function openAuthGate() {
  stopVoicePlayback({ resetProgress: true });
  resetAuthGateUi();
  document.getElementById('authGateOverlay').classList.add('is-open');
  syncModalAriaState();
  syncNativeStatusBar();
}
function closeAuthGate() {
  document.getElementById('authGateOverlay').classList.remove('is-open');
  resetAuthGateUi();
  resetSeedProgressUi();
  syncModalAriaState();
  syncNativeStatusBar();
  flushDeferredNativeIntents();
}

async function handleQuickGuestLogin() {
  if (!ensureAuthConsentChecked()) return;
  const btn = document.getElementById('btnQuickGuestLogin');
  const hint = document.getElementById('authHint');
  btn.disabled = true;
  hint.textContent = '正在建立专属加密会话…';
  try {
    const email = getOrCreateGuestEmail();
    const ch = await apiJson('/auth/email/otp:request', {
      method: 'POST',
      body: { email, purpose: 'login' },
    });
    if (!ch || !ch.devOtpCode) {
      document.getElementById('authEmailInput').value = email;
      hint.textContent = '请输入邮箱收到的 6 位验证码登录';
      document.getElementById('authOtpRow').style.display = 'flex';
      state.otpChallenge = { challengeId: ch.challengeId, email };
      return;
    }
    const verified = await apiJson('/auth/email/otp:verify', {
      method: 'POST',
      body: { challengeId: ch.challengeId, email, code: ch.devOtpCode },
    });
    saveSession({
      userId: verified.userId,
      email,
      accessToken: verified.accessToken,
      refreshToken: verified.refreshToken,
    });
    await recordInitialAuthConsents();
    await refreshBootstrap({ keepPersonId: false });
    closeAuthGate();
  } catch (err) {
    hint.textContent = err.message || '登录稍忙，请重试';
  } finally {
    btn.disabled = false;
  }
}

async function handleManualRequestOtp() {
  if (!ensureAuthConsentChecked()) return;
  if (state.otpRequesting) return;
  const email = (document.getElementById('authEmailInput').value || '').trim().toLowerCase();
  const hint = document.getElementById('authHint');
  if (!email || !email.includes('@')) {
    hint.textContent = '请输入有效邮箱地址';
    return;
  }
  state.otpRequesting = true;
  hint.textContent = '正在发送验证码…';
  try {
    const ch = await apiJson('/auth/email/otp:request', {
      method: 'POST',
      body: { email, purpose: 'login' },
    });
    state.otpChallenge = { challengeId: ch.challengeId, email };
    document.getElementById('authOtpRow').style.display = 'flex';
    if (ch.devOtpCode) {
      document.getElementById('authOtpInput').value = ch.devOtpCode;
      hint.textContent = '开发验证码已自动填入，轻点登录即可';
    } else {
      hint.textContent = '验证码已发送，请查收邮箱';
      document.getElementById('authOtpInput').focus();
    }
  } catch (err) {
    hint.textContent = err.message || '发送失败';
  } finally {
    state.otpRequesting = false;
  }
}

async function handleManualVerifyOtp(e) {
  e.preventDefault();
  const hint = document.getElementById('authHint');
  const currentEmail = (document.getElementById('authEmailInput')?.value || '').trim().toLowerCase();
  const otpInput = document.getElementById('authOtpInput');
  const otpRow = document.getElementById('authOtpRow');
  const code = (otpInput?.value || '').trim();

  if (!currentEmail || !currentEmail.includes('@')) {
    if (hint) hint.textContent = '请输入有效邮箱地址';
    return;
  }
  // Never silently log into a stale cached email if the user edited the email field (MW-079)
  if (state.otpChallenge && state.otpChallenge.email !== currentEmail) {
    state.otpChallenge = null;
    if (otpInput) otpInput.value = '';
    if (otpRow) otpRow.style.display = 'none';
    if (hint) hint.textContent = '邮箱地址已修改，旧验证码已作废，请重新点击「发送验证码」';
    return;
  }
  if (!state.otpChallenge || !code) {
    await handleManualRequestOtp();
    return;
  }
  if (!ensureAuthConsentChecked()) return;
  hint.textContent = '正在校验并解密个人档案…';
  try {
    const verified = await apiJson('/auth/email/otp:verify', {
      method: 'POST',
      body: { challengeId: state.otpChallenge.challengeId, email: currentEmail, code },
    });
    saveSession({
      userId: verified.userId,
      email: currentEmail,
      accessToken: verified.accessToken,
      refreshToken: verified.refreshToken,
    });
    await recordInitialAuthConsents();
    await refreshBootstrap({ keepPersonId: false });
    closeAuthGate();
  } catch (err) {
    hint.textContent = err.message || '验证码无效或已过期';
  }
}

function syncSimChassisScale() {
  const root = document.documentElement;
  if (!root.classList.contains('v15-iphone-sim')) {
    root.style.removeProperty('--sim-scale');
    return;
  }
  const availH = Math.max(240, window.innerHeight - 68);
  const availW = Math.max(240, window.innerWidth - 28);
  const scale = Math.min(1, availH / 876, availW / 417);
  root.style.setProperty('--sim-scale', scale.toFixed(4));
}

/* ============================================================================
   12. EVENT WIRING & BOOTSTRAP
   ============================================================================ */
let sheetFocusScrollTimer = null;
function scrollFocusedSheetInputIntoView(targetEl = null) {
  const el = targetEl || document.activeElement;
  if (!el || !(el instanceof HTMLElement)) return;
  if (!el.matches('input:not([type="hidden"]):not([type="file"]):not([type="checkbox"]):not([type="radio"]), textarea')) return;
  const scrollHost = el.closest('.glass-sheet .sheet-scroll');
  if (!scrollHost) return;
  if (sheetFocusScrollTimer) clearTimeout(sheetFocusScrollTimer);
  sheetFocusScrollTimer = setTimeout(() => {
    sheetFocusScrollTimer = null;
    if (document.activeElement !== el || !el.isConnected) return;
    try {
      el.scrollIntoView({ block: 'center', behavior: 'instant' });
    } catch (err) {
      logDebugError('scrollFocusedSheetInputIntoView', err);
    }
  }, 80);
}

function wireNativePushEvents() {
  onNativeEvent('statusbar.tap', () => {
    scrollActiveViewToTop(true);
  });

  onNativeEvent('keyboard.change', (ev) => {
    if (typeof ev.height !== 'number') return;
    const kbPx = Math.max(0, Math.round(ev.height));
    const r = document.documentElement.style;
    r.setProperty('--mw-kb-inset', `${kbPx}px`);
    r.setProperty('--kb-inset', `${kbPx}px`);
    if (typeof ev.durationMs === 'number') {
      r.setProperty('--mw-kb-dur', `${Math.max(0, Math.round(ev.durationMs))}ms`);
    }
    if (typeof ev.curveCss === 'string' && ev.curveCss) {
      r.setProperty('--mw-kb-curve', ev.curveCss);
    }
    document.documentElement.classList.toggle('is-kb-open', kbPx > 0);
    if (kbPx > 0) {
      scrollFocusedSheetInputIntoView();
    }
  });

  onNativeEvent('a11y.change', (ev) => {
    const rawScale = Number(ev.fontScale || ev.dynamicTypeScale || 1.0);
    const clampedScale = Number.isFinite(rawScale) ? Math.max(0.85, Math.min(1.85, rawScale)) : 1.0;
    state.fontScale = clampedScale;
    state.reduceMotion = Boolean(ev.reduceMotion);
    const root = document.documentElement;
    root.style.setProperty('--mw-dynamic-type-scale', clampedScale.toFixed(2));
    root.style.setProperty('--mw-font-scale', clampedScale.toFixed(2));
    root.classList.toggle('mw-reduce-motion', state.reduceMotion);
    root.classList.toggle('mw-bold-text', Boolean(ev.boldText));
    root.classList.toggle('mw-voiceover', Boolean(ev.voiceOver));
    syncOrbAnimationLifecycle({ paintStatic: true });
  });

  onNativeEvent('shortcut.action', (ev) => {
    handleNativeShortcutAction(ev.action || ev.shortcutType);
  });

  onNativeEvent('network.ready', () => {
    attemptNetworkRecovery('network.ready').catch((err) => logDebugError('nativePush.networkReady', err));
  });

  onNativeEvent('notification.opened', (ev) => {
    handleNativeNotificationEvent(ev).catch((err) => logDebugError('nativePush.notifyOpened', err));
  });
  onNativeEvent('notification.action', (ev) => {
    handleNativeNotificationEvent(ev).catch((err) => logDebugError('nativePush.notifyAction', err));
  });

  [
    'speech.ready',
    'speech.partial',
    'speech.level',
    'speech.final',
    'speech.error',
    'audio.interrupted',
  ].forEach((evType) => {
    onNativeEvent(evType, handleNativeSpeechEvent);
  });
}

function wireEvents() {
  const urlParams = new URLSearchParams(window.location.search);
  const nativeIos = isNativeIos();
  const allowDevFrame = !nativeIos && urlParams.get('devframe') === '1';

  const btnEnterSim = document.getElementById('btnEnterSim');
  if (btnEnterSim) {
    btnEnterSim.hidden = !allowDevFrame;
  }

  if (nativeIos) {
    document.documentElement.classList.add('is-native-ios');
    document.documentElement.classList.remove('v15-iphone-sim');
  } else if (urlParams.get('iphone') === '1') {
    document.documentElement.classList.add('v15-iphone-sim');
    syncSimChassisScale();
  }

  // Respect system prefers-reduced-motion on Web as well (MW-114)
  try {
    const mql = window.matchMedia('(prefers-reduced-motion: reduce)');
    if (mql.matches) {
      state.reduceMotion = true;
      document.documentElement.classList.add('mw-reduce-motion');
    }
    mql.addEventListener?.('change', (ev) => {
      if (!isNativeIos()) {
        state.reduceMotion = Boolean(ev.matches);
        document.documentElement.classList.toggle('mw-reduce-motion', state.reduceMotion);
        syncOrbAnimationLifecycle({ paintStatic: true });
      }
    });
  } catch (err) {
    logDebugError('wireEvents.reducedMotion', err);
  }

  // MW-114: Hibernate orb animation when tab is hidden, resume smoothly when visible
  document.addEventListener('visibilitychange', () => {
    syncOrbAnimationLifecycle({ paintStatic: true });
  });

  // Generic sheet input focus-scroll guard (#143): keep active input centered above soft keyboard
  document.addEventListener('focusin', (e) => {
    scrollFocusedSheetInputIntoView(e.target);
  });

  // Wire all 7 iOS native bridge push event channels via native_bridge.mjs
  wireNativePushEvents();

  // Mobile Safari visualViewport keyboard fallback when outside native WKWebView
  if (window.visualViewport && !nativeIos) {
    const syncVv = () => {
      const kb = Math.max(0, Math.round(window.innerHeight - window.visualViewport.height - window.visualViewport.offsetTop));
      const kbPx = kb > 80 ? kb : 0;
      document.documentElement.style.setProperty('--mw-kb-inset', `${kbPx}px`);
      document.documentElement.classList.toggle('is-kb-open', kbPx > 0);
      if (kbPx > 0) {
        scrollFocusedSheetInputIntoView();
      }
    };
    window.visualViewport.addEventListener('resize', syncVv);
  }

  if (btnEnterSim) {
    btnEnterSim.addEventListener('click', () => {
      if (!allowDevFrame) return;
      document.documentElement.classList.add('v15-iphone-sim');
      syncSimChassisScale();
      syncChromaForPerson(currentPerson());
    });
  }
  document.getElementById('btnExitSim').addEventListener('click', () => {
    document.documentElement.classList.remove('v15-iphone-sim');
    syncSimChassisScale();
    syncChromaForPerson(currentPerson());
  });

  // Auth Gate & PIPL Consent + IME guards (MW-096)
  document.getElementById('btnQuickGuestLogin').addEventListener('click', handleQuickGuestLogin);
  document.getElementById('btnRequestOtp').addEventListener('click', handleManualRequestOtp);
  document.getElementById('authOtpForm').addEventListener('submit', handleManualVerifyOtp);
  const authEmailEl = document.getElementById('authEmailInput');
  attachImeEnterGuard(authEmailEl);
  attachImeEnterGuard(document.getElementById('authOtpInput'));
  attachImeEnterGuard(document.getElementById('stepUpOtpInput'));
  if (authEmailEl) {
    authEmailEl.addEventListener('input', () => {
      if (!state.otpChallenge) return;
      const cur = (authEmailEl.value || '').trim().toLowerCase();
      if (cur !== state.otpChallenge.email) {
        state.otpChallenge = null;
        const otpEl = document.getElementById('authOtpInput');
        const otpRow = document.getElementById('authOtpRow');
        const hint = document.getElementById('authHint');
        if (otpEl) otpEl.value = '';
        if (otpRow) otpRow.style.display = 'none';
        if (hint) hint.textContent = '邮箱已更改，请重新点击「发送验证码」';
      }
    });
  }
  const consentCb = document.getElementById('authConsentCheckbox');
  if (consentCb) {
    consentCb.addEventListener('change', () => {
      if (consentCb.checked) {
        document.getElementById('authConsentBox')?.classList.remove('is-error');
      }
    });
  }
  const toggleBriefBtn = document.getElementById('btnTogglePrivacyBrief');
  if (toggleBriefBtn) {
    toggleBriefBtn.addEventListener('click', () => {
      const briefEl = document.getElementById('authPrivacyBrief');
      if (!briefEl) return;
      const nextOpen = briefEl.hidden;
      briefEl.hidden = !nextOpen;
      toggleBriefBtn.setAttribute('aria-expanded', nextOpen ? 'true' : 'false');
      toggleBriefBtn.textContent = nextOpen ? '收起隐私告知摘要 ▴' : '查看隐私告知摘要 ▾';
    });
  }

  // Offline / Cold-Start Recovery Banner & Browser Online/Offline Listeners (MW-043)
  document.getElementById('btnOfflineRetry')?.addEventListener('click', () => {
    attemptNetworkRecovery('manual', { force: true });
  });
  window.addEventListener('offline', () => {
    if (state.session?.accessToken) {
      setOfflineState(true, '当前处于离线状态 · 网络恢复后将自动同步');
    }
  });
  window.addEventListener('online', () => {
    if (state.session?.accessToken && (state.offline || !state.people.length)) {
      attemptNetworkRecovery('online', { force: true });
    }
  });

  // Reusable In-App Confirmation Modal (Zero window.confirm)
  document.getElementById('btnConfirmModalCancel')?.addEventListener('click', () => closeConfirmModal(false));
  document.getElementById('btnConfirmModalOk')?.addEventListener('click', () => closeConfirmModal(true));
  document.getElementById('mwConfirmModal')?.addEventListener('click', (e) => {
    if (e.target === e.currentTarget) closeConfirmModal(false);
  });

  // Persistent Crisis Aid Modal (MW-021 — explicit ack only!)
  const crisisAckBtn = document.getElementById('btnCrisisAck');
  if (crisisAckBtn) {
    crisisAckBtn.addEventListener('click', closeCrisisModal);
  }

  // Reusable Step-Up OTP Verification Modal (MW-007 & MW-024)
  const stepUpForm = document.getElementById('stepUpOtpForm');
  if (stepUpForm) stepUpForm.addEventListener('submit', handleStepUpOtpSubmit);
  const stepUpResend = document.getElementById('btnStepUpResend');
  if (stepUpResend) stepUpResend.addEventListener('click', sendStepUpOtpChallenge);
  const stepUpCancel = document.getElementById('btnStepUpCancel');
  if (stepUpCancel) stepUpCancel.addEventListener('click', () => closeStepUpModal(null));
  const stepUpClose = document.getElementById('btnStepUpClose');
  if (stepUpClose) stepUpClose.addEventListener('click', () => closeStepUpModal(null));
  const stepUpDevFill = document.getElementById('btnStepUpDevFill');
  if (stepUpDevFill) {
    stepUpDevFill.addEventListener('click', () => {
      const inp = document.getElementById('stepUpOtpInput');
      if (inp && state.stepUpState?.devOtpCode) {
        inp.value = state.stepUpState.devOtpCode;
        document.getElementById('btnStepUpConfirm')?.focus({ preventScroll: true });
      }
    });
  }

  // Empty welcome actions
  document.getElementById('btnLoadDemoPack').addEventListener('click', seedDemoPackIntoBackend);
  document.getElementById('btnWelcomeCreateFirst').addEventListener('click', () => openDirectorySheet(true));

  // Direct hero photo upload input
  document.getElementById('dossierBgUploadInput').addEventListener('change', (e) => {
    const f = e.target.files && e.target.files[0];
    if (f) uploadDirectHeroPhoto(currentPerson(), f);
    e.target.value = '';
  });

  // Top bar
  document.getElementById('btnOpenSettings').addEventListener('click', openSettingsSheet);
  document.getElementById('btnOpenSpotlight').addEventListener('click', openSpotlight);

  const arrowPop = document.getElementById('arrowPopover');
  const arrowPinBtn = document.getElementById('btnArrowPin');
  const setArrowPopoverOpen = (open) => {
    arrowPop.classList.toggle('is-open', open);
    arrowPop.setAttribute('aria-hidden', open ? 'false' : 'true');
    arrowPinBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
  };
  arrowPinBtn.addEventListener('click', (e) => {
    e.stopPropagation();
    setArrowPopoverOpen(!arrowPop.classList.contains('is-open'));
  });
  document.addEventListener('click', () => setArrowPopoverOpen(false));
  document.querySelectorAll('[data-tier-pick]').forEach((b) => b.addEventListener('click', () => {
    setArrowPopoverOpen(false);
    switchPersonTier(b.dataset.tierPick);
  }));

  // Masthead, Care Ribbon expand-on-truncation (MW-123) & Time Scales (MW-084 + MW-096)
  document.getElementById('btnOpenDossier').addEventListener('click', openDossierSheet);
  document.getElementById('btnCareRibbon').addEventListener('click', (e) => {
    const p = currentPerson();
    const ribTxt = document.getElementById('careRibbonText');
    const clickedEta = Boolean(e.target?.closest?.('#careRibbonEta'));
    const isTruncated = Boolean(ribTxt && ribTxt.scrollWidth > ribTxt.clientWidth + 2);
    if (!clickedEta && !state.careRibbonExpanded && isTruncated && p && !(isSilverPerson(p) && isSilverPersonVeiled(p))) {
      state.careRibbonExpanded = true;
      renderTopAndMasthead();
      return;
    }
    state.careRibbonExpanded = false;
    openDossierSheet();
  });
  const scaleTabs = [...document.querySelectorAll('.scale-tab')];
  scaleTabs.forEach((t, idx) => {
    t.addEventListener('click', () => {
      if (state.scale !== t.dataset.scale) {
        stopVoicePlayback({ resetProgress: false });
      }
      state.scale = t.dataset.scale;
      renderFeed();
    });
    t.addEventListener('keydown', (e) => {
      if (isImeComposing(e)) return;
      if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') {
        e.preventDefault();
        const nextIdx = (idx + (e.key === 'ArrowRight' ? 1 : -1) + scaleTabs.length) % scaleTabs.length;
        const nextTab = scaleTabs[nextIdx];
        if (nextTab) {
          if (state.scale !== nextTab.dataset.scale) stopVoicePlayback({ resetProgress: false });
          state.scale = nextTab.dataset.scale;
          renderFeed();
          nextTab.focus();
        }
      }
    });
  });
  document.getElementById('btnScaleRightAction').addEventListener('click', () => {
    const p = currentPerson();
    if (!p) return;
    if (isSilverPerson(p)) {
      if (state.scale !== 'folio') return;
      const anyOpen = state.shieldGlobalOpen || p.records.some((r) => state.unveiledIds.has(r.id));
      if (anyOpen) {
        state.shieldGlobalOpen = false;
        state.unveiledIds.clear();
        state.dossierRevealedIds.delete(p.id);
      } else {
        state.shieldGlobalOpen = true;
      }
      renderFeed();
    } else {
      openDossierSheet();
    }
  });

  // Tri-Dock Voice Orb (Hold >=360ms -> Split-Arc + continuous slide-up / slide-right; Quick Tap -> 4-Mode Capture)
  // Using `click` for quick-tap eliminates iOS WebKit ghost-click dismissal on `#sheetBackdrop`!
  const voiceOrb = document.getElementById('dockVoiceOrb');
  let holdTimer = null, didHold = false, orbGestureActive = false, startX = 0, startY = 0;
  const clearHold = () => { if (holdTimer) { clearTimeout(holdTimer); holdTimer = null; } };
  const resolveSlideRoute = (dx, dy) => {
    if (dy < -52 && Math.abs(dy) >= Math.abs(dx) * 0.75) return 'auto';
    if (dx > 52 && dx >= Math.abs(dy) * 0.75) return 'current';
    return null;
  };
  const onOrbWindowMove = (e) => {
    if (!orbGestureActive || !state.voiceArc.open) return;
    const dx = (e.clientX || 0) - startX;
    const dy = (e.clientY || 0) - startY;
    setVoiceArcRouteHighlight(resolveSlideRoute(dx, dy));
  };
  const onOrbWindowUp = () => {
    if (!orbGestureActive) return;
    orbGestureActive = false;
    window.removeEventListener('pointermove', onOrbWindowMove);
    window.removeEventListener('pointerup', onOrbWindowUp);
    window.removeEventListener('pointercancel', onOrbWindowUp);
    const chosenRoute = state.voiceArc.activeRoute;
    setVoiceArcRouteHighlight(null);
    if (!state.voiceArc.open || !chosenRoute) return;
    const txt = (document.getElementById('voiceArcInput')?.value || '').trim();
    const hasRec = Boolean(state.voiceArc.nativeAudioUrl || state.voiceArc.recordedChunks.length || state.voiceArc.mode === 'ios_native');
    if (txt || hasRec) {
      submitVoiceArc(chosenRoute === 'auto');
    }
  };
  voiceOrb.addEventListener('pointerdown', (e) => {
    didHold = false;
    orbGestureActive = false;
    startX = e.clientX || 0;
    startY = e.clientY || 0;
    clearHold();
    holdTimer = setTimeout(() => {
      didHold = true;
      holdTimer = null;
      orbGestureActive = true;
      triggerHaptic('voiceArm');
      openVoiceArc();
      window.addEventListener('pointermove', onOrbWindowMove);
      window.addEventListener('pointerup', onOrbWindowUp);
      window.addEventListener('pointercancel', onOrbWindowUp);
    }, 360);
  });
  voiceOrb.addEventListener('pointermove', (e) => {
    if (holdTimer && Math.hypot((e.clientX || 0) - startX, (e.clientY || 0) - startY) > 14) {
      clearHold();
    }
  });
  voiceOrb.addEventListener('pointerup', clearHold);
  voiceOrb.addEventListener('pointercancel', clearHold);
  voiceOrb.addEventListener('contextmenu', (e) => e.preventDefault());
  voiceOrb.addEventListener('click', (e) => {
    clearHold();
    if (didHold) {
      e.preventDefault();
      e.stopPropagation();
      didHold = false;
      return;
    }
    openCaptureSheet('voice');
  });

  // MW-085: Dedicated Quick-Capture `+` button inside Tri-Dock center capsule
  document.getElementById('dockQuickAddBtn')?.addEventListener('click', () => {
    openCaptureSheet();
  });

  // Split-Arc Voice Stage (Tap buttons + direct swipe-up / swipe-right / swipe-down gestures)
  const voiceStage = document.getElementById('voiceArcStage');
  const voiceArcInput = document.getElementById('voiceArcInput');
  if (voiceArcInput) {
    attachImeEnterGuard(voiceArcInput);
    voiceArcInput.addEventListener('input', () => {
      const va = state.voiceArc;
      va.userEdited = true;
      // When user explicitly types/pastes text before ASR hears speech, release the silent mic
      // so silent-audio ASR never overwrites their manual multi-person text and WKWebView stays fluid.
      if (
        va.open &&
        va.mode === 'ios_native' &&
        va.sessionId &&
        !va.committedText &&
        voiceArcInput.value.trim()
      ) {
        const sid = va.sessionId;
        va.sessionId = null;
        cancelNativeSpeech(sid);
        setNativeIdleTimer(false);
        enterVoiceArcManualMode('已切换为手动文字编辑 · 点下方按钮立即分拣');
      }
    });
  }
  if (voiceStage) {
    let stageSwipeActive = false;
    let stageStartX = 0;
    let stageStartY = 0;
    voiceStage.addEventListener('pointerdown', (e) => {
      if (e.target.closest('textarea, input, button')) return;
      stageSwipeActive = true;
      stageStartX = e.clientX || 0;
      stageStartY = e.clientY || 0;
    });
    voiceStage.addEventListener('pointermove', (e) => {
      if (!stageSwipeActive || !state.voiceArc.open) return;
      const dx = (e.clientX || 0) - stageStartX;
      const dy = (e.clientY || 0) - stageStartY;
      if (dy > 86 && dy > Math.abs(dx)) {
        setVoiceArcRouteHighlight('cancel');
      } else {
        setVoiceArcRouteHighlight(resolveSlideRoute(dx, dy));
      }
    });
    const finishStageSwipe = () => {
      if (!stageSwipeActive) return;
      stageSwipeActive = false;
      const route = state.voiceArc.activeRoute;
      setVoiceArcRouteHighlight(null);
      if (!state.voiceArc.open || !route) return;
      if (route === 'cancel') {
        cancelVoiceArc();
      } else {
        submitVoiceArc(route === 'auto');
      }
    };
    voiceStage.addEventListener('pointerup', finishStageSwipe);
    voiceStage.addEventListener('pointercancel', () => {
      stageSwipeActive = false;
      setVoiceArcRouteHighlight(null);
    });
  }

  document.getElementById('btnLaunchSplitArc').addEventListener('click', openVoiceArc);
  document.getElementById('btnRouteAuto').addEventListener('click', () => submitVoiceArc(true));
  document.getElementById('btnRouteCurrent').addEventListener('click', () => submitVoiceArc(false));
  document.getElementById('btnRouteCancel').addEventListener('click', cancelVoiceArc);

  // Tri-Dock Directory & Cupid
  document.getElementById('btnOpenDirectory').addEventListener('click', () => openDirectorySheet(false));
  document.getElementById('btnToggleNewPersonForm').addEventListener('click', () => {
    state.showNewPersonForm = !state.showNewPersonForm;
    renderDirectorySheet();
  });
  document.getElementById('dockCupidOrb').addEventListener('click', openCupid);

  // Cupid Full-Screen Controls (MW-055, MW-096, MW-100: Multi-line <textarea>, Shift+Enter newline, Enter send w/ IME guard)
  document.getElementById('btnCloseCupid').addEventListener('click', closeCupid);
  document.getElementById('btnToggleMatDrawer').addEventListener('click', openMatDrawer);
  document.getElementById('btnCupidPlusMat').addEventListener('click', openMatDrawer);
  document.getElementById('btnCloseMatDrawer').addEventListener('click', closeMatDrawer);
  document.getElementById('cupidMatScrim').addEventListener('click', closeMatDrawer);
  document.getElementById('btnCupidSend')?.addEventListener('click', (e) => {
    if (state.cupidThinking) {
      e.preventDefault();
      abortCupidStream('user_stop');
      showToast('已停止生成');
    }
  });
  const cupidInputEl = document.getElementById('cupidChatInput');
  if (cupidInputEl) {
    cupidInputEl.addEventListener('input', () => autoResizeCupidInput(cupidInputEl));
    attachImeEnterGuard(cupidInputEl, (e) => {
      e.preventDefault();
      const form = document.getElementById('cupidChatForm');
      if (form?.requestSubmit) form.requestSubmit();
      else form?.dispatchEvent(new Event('submit', { cancelable: true }));
    });
  }
  document.getElementById('cupidChatForm').addEventListener('submit', (e) => {
    e.preventDefault();
    const inp = document.getElementById('cupidChatInput');
    if (state.cupidThinking) {
      // Preserve draft in input; NEVER drop or clear while streaming (MW-055)
      showToast('丘比特正在回复中，可点右侧「停止」或稍候再发');
      return;
    }
    const q = inp ? inp.value : '';
    const hasPayload = Boolean((q || '').trim() || state.cupidAttachedIds.size > 0);
    if (!hasPayload) return;
    if (inp) {
      inp.value = '';
      autoResizeCupidInput(inp);
    }
    sendCupidQuestion(q);
  });

  // Capture Sheet (3-Mode Contract: Voice toggle, WeChat screenshot picker, Care date picker, Photo bridge — MW-073)
  document.querySelectorAll('[data-cap-mode]').forEach((b) => b.addEventListener('click', () => {
    if (b.dataset.capMode === 'photo' && isSilverPerson(currentPerson())) {
      showToast('银盾模式严格零照片以守护心理边界');
      return;
    }
    state.capMode = b.dataset.capMode;
    updateCapturePreview();
  }));
  document.getElementById('btnCapVoiceToggle')?.addEventListener('click', toggleCaptureVoice);
  const capWechatLabel = document.getElementById('capWechatPickLabel');
  if (capWechatLabel) {
    capWechatLabel.addEventListener('click', async (e) => {
      if (!isNativeIos() || !hasNativeChannel('mwNativeUI')) return;
      e.preventDefault();
      const res = await pickNativePhoto({ tier: 'crystal', maxCount: 1, maxPixelSize: 1600 });
      if (res && res.ok && !res.cancelled && Array.isArray(res.images) && res.images[0]?.base64) {
        const img = res.images[0];
        const blob = base64ToBlob(img.base64, img.mimeType || 'image/jpeg');
        setCaptureWechatFile(new File([blob], 'wechat_screenshot.jpg', { type: img.mimeType || 'image/jpeg' }));
      } else if (res && res.unavailable) {
        document.getElementById('capWechatFileInput')?.click();
      }
    });
  }
  document.getElementById('capWechatFileInput')?.addEventListener('change', (e) => {
    const f = e.target.files && e.target.files[0];
    setCaptureWechatFile(f || null);
  });
  document.getElementById('btnClearWechatFile')?.addEventListener('click', () => {
    clearCaptureWechatFile();
    updateCapturePreview();
  });
  document.getElementById('capReminderDate')?.addEventListener('change', (e) => {
    state.capReminderDateManual = Boolean(e.target.value);
    updateCapturePreview();
  });

  const capPhotoDrop = document.getElementById('capPhotoDrop');
  const capPhotoLabel = capPhotoDrop ? capPhotoDrop.querySelector('label') : null;
  if (capPhotoLabel) {
    capPhotoLabel.addEventListener('click', async (e) => {
      const p = currentPerson();
      if (isSilverPerson(p)) {
        e.preventDefault();
        showToast('银盾模式严格零照片以守护心理边界');
        return;
      }
      if (!isNativeIos() || !hasNativeChannel('mwNativeUI')) return;
      e.preventDefault();
      const res = await pickNativePhoto({ tier: p?.tier || 'gold', maxCount: 1, maxPixelSize: 1600 });
      if (res && res.ok && !res.cancelled && Array.isArray(res.images) && res.images[0]?.base64) {
        const img = res.images[0];
        const blob = base64ToBlob(img.base64, img.mimeType || 'image/jpeg');
        state.capNativePhotoFile = new File([blob], 'capture.jpg', { type: img.mimeType || 'image/jpeg' });
        document.getElementById('capPhotoName').textContent = `✓ 已选相片（${img.width || 0}×${img.height || 0}）`;
      } else if (res && res.error && !res.unavailable) {
        showToast(res.error);
      } else if (res && res.unavailable) {
        document.getElementById('capPhotoFile')?.click();
      }
    });
  }
  document.getElementById('capPhotoFile').addEventListener('change', (e) => {
    const f = e.target.files && e.target.files[0];
    state.capNativePhotoFile = null;
    document.getElementById('capPhotoName').textContent = f ? `✓ 已选相片：${f.name}` : '选择一张生活或人像照片（自动剥离 EXIF 并提取色域）';
  });
  const capTextareaEl = document.getElementById('capTextarea');
  attachImeEnterGuard(capTextareaEl);
  capTextareaEl.addEventListener('input', updateCapturePreview);
  document.querySelectorAll('[data-cap-sample]').forEach((b) => b.addEventListener('click', () => {
    document.getElementById('capTextarea').value = b.dataset.capSample;
    updateCapturePreview();
  }));
  document.getElementById('btnCapAutoRoute').addEventListener('click', () => commitSmartCapture(document.getElementById('capTextarea').value, true));
  document.getElementById('btnCapSaveDirect').addEventListener('click', () => commitSmartCapture(document.getElementById('capTextarea').value, false));

  // Sheets close (debounced against iOS touch ghost-clicks right after openSheet)
  document.getElementById('sheetBackdrop').addEventListener('click', () => {
    if (Date.now() - state.sheetOpenedAt < 260) return;
    closeAllSheets();
  });
  document.querySelectorAll('[data-close-sheet]').forEach((b) => b.addEventListener('click', closeAllSheets));

  // Spotlight + Backdrop + IME Enter guard (MW-096 & MW-106)
  const spotInputEl = document.getElementById('spotInput');
  attachImeEnterGuard(spotInputEl, (e) => {
    e.preventDefault();
    document.querySelector('#spotResults .spot-item')?.click();
  });
  spotInputEl.addEventListener('input', renderSpotlight);
  document.getElementById('spotlightBackdrop')?.addEventListener('click', () => closeSpotlight());
  document.getElementById('btnSpotClear').addEventListener('click', () => { document.getElementById('spotInput').value = ''; renderSpotlight(); });
  document.getElementById('btnSpotClose').addEventListener('click', () => closeSpotlight());
  document.querySelectorAll('[data-sfilter]').forEach((b) => b.addEventListener('click', () => {
    state.spotFilter = b.dataset.sfilter;
    document.querySelectorAll('[data-sfilter]').forEach((x) => {
      const act = x === b;
      x.classList.toggle('is-active', act);
      x.setAttribute('aria-selected', act ? 'true' : 'false');
    });
    renderSpotlight();
  }));

  // Lightbox + Touch Swipe Left/Right + Double-Tap/Double-Click 1x <-> 2x Zoom (MW-105)
  const lbOverlay = document.getElementById('lightboxOverlay');
  const lbMainImg = document.getElementById('lbMainImg');
  document.getElementById('btnLbClose').addEventListener('click', closeLightbox);
  lbOverlay.addEventListener('click', (e) => {
    if (e.target === e.currentTarget) closeLightbox();
  });
  let lbTouchStartX = 0;
  let lbTouchStartY = 0;
  let lbLastTapAt = 0;
  let lbLastTapX = 0;
  let lbLastTapY = 0;
  let lbLastTouchZoomAt = 0;
  lbOverlay.addEventListener('touchstart', (e) => {
    if (e.touches.length !== 1) return;
    if (e.target?.closest?.('.lb-dock, .lb-topbar, button')) return;
    lbTouchStartX = e.touches[0].clientX;
    lbTouchStartY = e.touches[0].clientY;
  }, { passive: true });
  lbOverlay.addEventListener('touchend', (e) => {
    if (!e.changedTouches.length) return;
    if (e.target?.closest?.('.lb-dock, .lb-topbar, button')) return;
    const endX = e.changedTouches[0].clientX;
    const endY = e.changedTouches[0].clientY;
    const dx = endX - lbTouchStartX;
    const dy = endY - lbTouchStartY;
    if (state.lbZoom === 1 && state.lbPhotos.length > 1 && Math.abs(dx) > 48 && Math.abs(dx) > Math.abs(dy) * 1.2) {
      if (dx < 0) {
        state.lbIndex = (state.lbIndex + 1) % state.lbPhotos.length;
      } else {
        state.lbIndex = (state.lbIndex - 1 + state.lbPhotos.length) % state.lbPhotos.length;
      }
      renderLightbox();
      lbLastTapAt = 0;
      return;
    }
    if (e.target === lbMainImg && Math.abs(dx) < 16 && Math.abs(dy) < 16) {
      const now = Date.now();
      if (now - lbLastTapAt < 320 && Math.hypot(endX - lbLastTapX, endY - lbLastTapY) < 28) {
        lbLastTapAt = 0;
        lbLastTouchZoomAt = now;
        setLightboxZoom(state.lbZoom > 1 ? 1 : 2);
      } else {
        lbLastTapAt = now;
        lbLastTapX = endX;
        lbLastTapY = endY;
      }
    }
  }, { passive: true });
  lbMainImg?.addEventListener('dblclick', (e) => {
    e.preventDefault();
    if (Date.now() - lbLastTouchZoomAt < 420) return;
    setLightboxZoom(state.lbZoom > 1 ? 1 : 2);
  });

  document.getElementById('btnLbPrev').addEventListener('click', () => {
    if (!state.lbPhotos.length) return;
    state.lbIndex = (state.lbIndex - 1 + state.lbPhotos.length) % state.lbPhotos.length;
    renderLightbox();
  });
  document.getElementById('btnLbNext').addEventListener('click', () => {
    if (!state.lbPhotos.length) return;
    state.lbIndex = (state.lbIndex + 1) % state.lbPhotos.length;
    renderLightbox();
  });
  document.getElementById('btnLbFav').addEventListener('click', () => {
    const r = state.lbPhotos[state.lbIndex];
    if (r) toggleMaterialFavorite(currentPerson(), r.id);
  });
  document.getElementById('btnLbSetBg').addEventListener('click', () => {
    const r = state.lbPhotos[state.lbIndex];
    if (r) promoteMaterialToBackground(currentPerson(), r.id);
  });
  document.getElementById('btnLbDelete')?.addEventListener('click', () => {
    const r = state.lbPhotos[state.lbIndex];
    if (r) confirmAndDeleteMaterial(currentPerson(), r.id, { fromLightbox: true });
  });

  // 「在目 / Frame」 Ticket-Stub Photo 3D Flip Detail Modal (#mwTicketModal)
  const ticketModal = document.getElementById('mwTicketModal');
  const ticketCard3d = document.getElementById('mwTicketCard3d');
  const ticketEditTa = document.getElementById('mwTicketEditTextarea');
  if (ticketEditTa) attachImeEnterGuard(ticketEditTa);

  let ticketTouchStartX = 0;
  let ticketTouchStartY = 0;
  let ticketSuppressClickUntil = 0;

  document.getElementById('btnTicketClose')?.addEventListener('click', closeTicketModal);
  document.getElementById('btnTicketPrev')?.addEventListener('click', () => stepTicketModal(-1));
  document.getElementById('btnTicketNext')?.addEventListener('click', () => stepTicketModal(1));
  document.getElementById('btnTicketFav')?.addEventListener('click', () => {
    const r = state.ticketPhotos[state.ticketIndex];
    if (r) toggleMaterialFavorite(currentPerson(), r.id);
  });
  document.getElementById('btnTicketSetBg')?.addEventListener('click', () => {
    const r = state.ticketPhotos[state.ticketIndex];
    if (r) promoteMaterialToBackground(currentPerson(), r.id);
  });
  document.getElementById('btnTicketDelete')?.addEventListener('click', () => {
    const r = state.ticketPhotos[state.ticketIndex];
    if (r) confirmAndDeleteMaterial(currentPerson(), r.id, { fromLightbox: true });
  });
  document.getElementById('btnTicketEditBack')?.addEventListener('click', (e) => {
    e.stopPropagation();
    openTicketBackEditor();
  });
  document.getElementById('btnTicketEditCancel')?.addEventListener('click', (e) => {
    e.stopPropagation();
    closeTicketBackEditor();
  });
  document.getElementById('btnTicketEditSave')?.addEventListener('click', (e) => {
    e.stopPropagation();
    saveTicketBackNote();
  });

  if (ticketModal) {
    ticketModal.addEventListener('click', (e) => {
      if (e.target === ticketModal || e.target?.classList?.contains('mw-ticket-stage-wrap') || e.target?.classList?.contains('mw-ticket-stage')) {
        closeTicketModal();
      }
    });
    ticketModal.addEventListener('touchstart', (e) => {
      if (e.touches.length !== 1 || state.ticketEditing) return;
      if (e.target?.closest?.('.mw-ticket-back-editor, textarea, input, button')) return;
      ticketTouchStartX = e.touches[0].clientX;
      ticketTouchStartY = e.touches[0].clientY;
    }, { passive: true });
    ticketModal.addEventListener('touchend', (e) => {
      if (!e.changedTouches.length || state.ticketEditing) return;
      if (e.target?.closest?.('.mw-ticket-back-editor, textarea, input, button')) return;
      const dx = e.changedTouches[0].clientX - ticketTouchStartX;
      const dy = e.changedTouches[0].clientY - ticketTouchStartY;
      if (state.ticketPhotos.length > 1 && Math.abs(dx) > 48 && Math.abs(dx) > Math.abs(dy) * 1.25) {
        ticketSuppressClickUntil = Date.now() + 360;
        stepTicketModal(dx < 0 ? 1 : -1);
      } else if (Math.abs(dy) > 22) {
        // User scrolled the back story body vertically; prevent accidental flip on touchend
        ticketSuppressClickUntil = Date.now() + 260;
      }
    }, { passive: true });
  }

  if (ticketCard3d) {
    const handleTicketFlipTrigger = (e) => {
      if (Date.now() < ticketSuppressClickUntil) return;
      if (state.ticketEditing) return;
      if (e?.target?.closest?.('button, textarea, input, a, .mw-ticket-back-editor')) return;
      setTicketFlipped(!state.ticketFlipped);
    };
    ticketCard3d.addEventListener('click', handleTicketFlipTrigger);
    makeKeyboardActivatable(ticketCard3d, handleTicketFlipTrigger);
  }

  // MW-083 & MW-096: Complete Keyboard Navigation — Tab Focus Trap, Ctrl/Cmd+K Guard, LIFO Escape Stack, Lightbox/Ticket Arrows
  window.addEventListener('keydown', (e) => {
    if (isImeComposing(e)) return;

    if (e.key === 'Tab') {
      trapTabInActiveModal(e);
      return;
    }

    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
      const blockedByModal = Boolean(
        document.getElementById('authGateOverlay')?.classList.contains('is-open')
        || document.getElementById('cupidFullscreen')?.classList.contains('is-open')
        || document.getElementById('crisisModalOverlay')?.classList.contains('is-open')
        || document.getElementById('stepUpOtpModal')?.classList.contains('is-open')
        || document.getElementById('mwConfirmModal')?.classList.contains('is-open')
        || document.getElementById('voiceArcStage')?.classList.contains('is-open')
        || document.getElementById('mwTicketModal')?.classList.contains('is-open')
        || document.getElementById('lightboxOverlay')?.classList.contains('is-open')
        || !state.session?.accessToken,
      );
      if (blockedByModal) {
        e.preventDefault();
        return;
      }
      e.preventDefault();
      if (document.getElementById('spotlightOverlay')?.classList.contains('is-open')) {
        closeSpotlight();
      } else {
        openSpotlight();
      }
      return;
    }

    // Ticket-Stub Detail Modal ArrowLeft / ArrowRight navigation (ignored while typing in back editor)
    const ticketOpen = Boolean(document.getElementById('mwTicketModal')?.classList.contains('is-open'));
    if (ticketOpen && getActiveTopModal()?.id === 'mwTicketModal' && !state.ticketEditing && state.ticketPhotos.length > 1) {
      const tagName = document.activeElement?.tagName;
      if (tagName !== 'TEXTAREA' && tagName !== 'INPUT') {
        if (e.key === 'ArrowLeft') {
          e.preventDefault();
          stepTicketModal(-1);
          return;
        }
        if (e.key === 'ArrowRight') {
          e.preventDefault();
          stepTicketModal(1);
          return;
        }
      }
    }

    // Lightbox ArrowLeft / ArrowRight navigation
    const lbOpen = Boolean(document.getElementById('lightboxOverlay')?.classList.contains('is-open'));
    if (lbOpen && getActiveTopModal()?.id === 'lightboxOverlay' && state.lbPhotos.length > 1) {
      if (e.key === 'ArrowLeft') {
        e.preventDefault();
        state.lbIndex = (state.lbIndex - 1 + state.lbPhotos.length) % state.lbPhotos.length;
        renderLightbox();
        return;
      }
      if (e.key === 'ArrowRight') {
        e.preventDefault();
        state.lbIndex = (state.lbIndex + 1) % state.lbPhotos.length;
        renderLightbox();
        return;
      }
    }

    if (e.key === 'Escape') {
      if (state.confirmModalState || document.getElementById('mwConfirmModal')?.classList.contains('is-open')) {
        e.preventDefault();
        closeConfirmModal(false);
        return;
      }
      if (state.stepUpState || document.getElementById('stepUpOtpModal')?.classList.contains('is-open')) {
        e.preventDefault();
        closeStepUpModal(null);
        return;
      }
      if (document.getElementById('crisisModalOverlay')?.classList.contains('is-open')) {
        e.preventDefault();
        closeCrisisModal();
        return;
      }
      if (arrowPop?.classList.contains('is-open')) {
        e.preventDefault();
        setArrowPopoverOpen(false);
        arrowPinBtn?.focus();
        return;
      }
      if (document.getElementById('mwTicketModal')?.classList.contains('is-open')) {
        e.preventDefault();
        if (state.ticketEditing) {
          closeTicketBackEditor();
        } else {
          closeTicketModal();
        }
        return;
      }
      if (document.getElementById('lightboxOverlay')?.classList.contains('is-open')) {
        e.preventDefault();
        closeLightbox();
        return;
      }
      if (document.getElementById('spotlightOverlay')?.classList.contains('is-open')) {
        e.preventDefault();
        closeSpotlight();
        return;
      }
      if (state.voiceArc.open || document.getElementById('voiceArcStage')?.classList.contains('is-open')) {
        e.preventDefault();
        cancelVoiceArc();
        return;
      }
      if (document.getElementById('cupidMatDrawer')?.classList.contains('is-open')) {
        e.preventDefault();
        closeMatDrawer();
        return;
      }
      if (document.getElementById('cupidFullscreen')?.classList.contains('is-open')) {
        e.preventDefault();
        closeCupid();
        return;
      }
      if (document.querySelector('.glass-sheet.is-open')) {
        e.preventDefault();
        closeAllSheets();
      }
    }
  });

  // MW-119 & MW-130: Progressive backdrop softening (.is-scrolled) + 120ms debounced resize with 768px scroll-ratio preservation
  const mainScrollerEl = document.getElementById('mainScroller');
  let lastResizeIsMobile = isMobileScrollMode();
  let lastKnownScrollRatio = 0;
  let scrollSyncRaf = null;
  let resizeTimer = null;
  let resizeStartMobile = null;
  let resizeStartRatio = 0;

  const readActiveScrollMetrics = (mobileMode = isMobileScrollMode()) => {
    if (mobileMode && mainScrollerEl) {
      const top = mainScrollerEl.scrollTop || 0;
      const max = Math.max(0, mainScrollerEl.scrollHeight - mainScrollerEl.clientHeight);
      return { top, max };
    }
    const top = window.scrollY || document.documentElement.scrollTop || 0;
    const max = Math.max(0, document.documentElement.scrollHeight - window.innerHeight);
    return { top, max };
  };

  const syncScrollAtmosphere = () => {
    scrollSyncRaf = null;
    const { top, max } = readActiveScrollMetrics();
    document.documentElement.classList.toggle('is-scrolled', top > 40);
    if (max > 0) {
      lastKnownScrollRatio = Math.min(1, Math.max(0, top / max));
    } else {
      lastKnownScrollRatio = 0;
    }
  };
  const onAnyScroll = () => {
    if (scrollSyncRaf === null) {
      scrollSyncRaf = requestAnimationFrame(syncScrollAtmosphere);
    }
  };
  window.addEventListener('scroll', onAnyScroll, { passive: true });
  mainScrollerEl?.addEventListener('scroll', onAnyScroll, { passive: true });

  window.addEventListener('resize', () => {
    if (resizeStartMobile === null) {
      resizeStartMobile = lastResizeIsMobile;
      resizeStartRatio = lastKnownScrollRatio;
    }
    if (resizeTimer) clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
      resizeTimer = null;
      syncSimChassisScale();
      syncChromaForPerson(currentPerson());
      const nextMobile = isMobileScrollMode();
      if (nextMobile !== resizeStartMobile && resizeStartRatio > 0) {
        const { max } = readActiveScrollMetrics(nextMobile);
        const restoredTop = Math.round(resizeStartRatio * max);
        if (nextMobile && mainScrollerEl) {
          mainScrollerEl.scrollTo({ top: restoredTop, behavior: 'instant' });
        } else {
          window.scrollTo({ top: restoredTop, behavior: 'instant' });
        }
        document.documentElement.classList.toggle('is-scrolled', restoredTop > 40);
      }
      lastResizeIsMobile = nextMobile;
      resizeStartMobile = null;
      resizeStartRatio = 0;
    }, 120);
  });
}

async function boot() {
  // Apply persisted lighting before first visible frame (MW-063)
  applyLightingTheme(state.lighting, { persistLocal: false, syncBackend: false });
  wireEvents();
  syncOrbAnimationLifecycle({ paintStatic: true });

  if (isNativeIos()) {
    notifyNativeReady();
    syncBiometricsFromNative().catch((err) => logDebugError('boot.syncBiometrics', err));
    syncNativeStatusBar();
  }

  try {
    if (state.session && state.session.accessToken) {
      try {
        await refreshBootstrap({ keepPersonId: false });
        closeAuthGate();
        return;
      } catch (err) {
        // MW-043: ONLY wipe session & open Auth Gate on verified 401 auth rejection (post-refresh)!
        // Network errors, offline/airplane mode, timeouts, and 502/503/504 cold starts MUST preserve the session!
        const isConfirmedAuthRejection = Boolean(
          err && (err.authRejected || (err.status === 401 && !err.isTransient && !state.session?.accessToken)),
        );
        if (isConfirmedAuthRejection) {
          saveSession(null);
          openAuthGate();
          return;
        }
        closeAuthGate();
        setOfflineState(true, '当前网络离线或服务唤醒中 · 登录态已安全保留');
        return;
      }
    }
    openAuthGate();
  } finally {
    document.documentElement.classList.remove('mw-booting');
    syncNativeStatusBar();
    syncOrbAnimationLifecycle({ paintStatic: true });
  }
}

boot();
