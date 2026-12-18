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
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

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
  silver: { label: '银箭', full: '银箭 · 记恨' },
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

const LABEL_TO_FACT_TYPE = {
  '喜好': { type: 'preference', polarity: 'positive' },
  '忌口': { type: 'taboo', polarity: 'negative' },
  '习惯': { type: 'preference', polarity: 'neutral' },
  '心法': { type: 'note', polarity: 'positive' },
  '记挂': { type: 'promise', polarity: 'positive' },
  '日期': { type: 'date', polarity: 'neutral' },
  '规矩': { type: 'taboo', polarity: 'negative' },
  '底线': { type: 'taboo', polarity: 'negative' },
};

/* ============================================================================
   0. STATE & UTILITIES
   ============================================================================ */
const DEFAULT_WHEEL_DATE = getDefaultFutureSolarDate(1);

const state = {
  session: loadSavedSession(),
  otpChallenge: null,
  preferences: { preferredEdition: 'lumina', appLockEnabled: false, version: 1 },
  people: [],
  personId: null,
  inboxItems: [],
  inboxCount: 0,
  scale: 'folio', // folio | season | rings
  lighting: 'daylight', // daylight | evening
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
  spotFilter: 'all',
  cupidMessages: {}, // personId -> array of chat message objects
  cupidLoaded: new Set(),
  cupidThinking: false,
  cupidTraceOpen: false,
  cupidAttachedIds: new Set(),
  cupidPerspectiveOpen: false,
  lbPhotos: [],
  lbIndex: 0,
  faceIdLock: false,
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
  seeding: false,
  sheetOpenedAt: 0,
  consents: [],
  stepUpState: null,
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

function currentPerson() {
  return state.people.find((p) => p.id === state.personId) || state.people[0] || null;
}

let toastTimer = null;
function showToast(msg) {
  const el = document.getElementById('toastPill');
  if (!el) return;
  el.textContent = msg;
  el.classList.add('is-show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('is-show'), 2800);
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
  } catch (_) {}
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
  if (!state.session || !state.session.refreshToken) return false;
  if (refreshPromise) return refreshPromise;
  refreshPromise = (async () => {
    try {
      const resp = await fetch(`${API_BASE}/auth/refresh`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ refreshToken: state.session.refreshToken }),
      });
      if (!resp.ok) {
        saveSession(null);
        return false;
      }
      const data = await resp.json();
      saveSession({
        ...state.session,
        accessToken: data.accessToken,
        refreshToken: data.refreshToken,
      });
      return true;
    } catch (_) {
      return false;
    } finally {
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
  const method = (options.method || 'GET').toUpperCase();
  const headers = new Headers(options.headers || {});
  const isLoginAuth =
    path === '/auth/email/otp:request' ||
    path === '/auth/refresh' ||
    (path === '/auth/email/otp:verify' && !options.attachBearer);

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
  let fetchBody = options.body;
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

  const resp = await fetch(`${API_BASE}${path}`, {
    ...options,
    method,
    headers,
    body: fetchBody && typeof fetchBody === 'object' && !isRawBody ? JSON.stringify(fetchBody) : fetchBody,
  });

  if (resp.status === 401 && !isLoginAuth && allowRetry) {
    const ok = await tryRefreshTokens();
    if (ok) return apiFetch(path, options, false);
    openAuthGate();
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
  } catch (_) {
    data = null;
  }
  if (!resp.ok) {
    const err = new Error((data && (data.detail || data.title)) || `HTTP ${resp.status}`);
    err.status = resp.status;
    err.payload = data;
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

function mapBootstrapPerson(dto) {
  const vt = dto.visualTokens || {};
  const tier = dto.tier || 'gold';
  const records = (dto.materials || []).map((m, idx) => {
    const meta = m.cardMeta || {};
    const kind = m.type || m.kind || 'note';
    const rawBody = m.body || m.snippet || '';
    const mediaSigned = stabilizeSignedUrl(m.mediaUrl || m.thumb || null);
    const imgUrl = kind === 'photo' ? mediaSigned : (m.thumb ? stabilizeSignedUrl(m.thumb) : null);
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

    return {
      id: m.id,
      type: tier === 'silver' && kind !== 'photo' ? 'shield-log' : kind,
      rawKind: kind,
      date: dateLabel,
      time: meta.timeLabel || '',
      ring: meta.ring || ((idx % 3) + 1),
      angle: typeof meta.angle === 'number' ? meta.angle : ((idx * 58 + 38) % 340),
      tag: meta.tag || (kind === 'voice' ? '语音声囊' : kind === 'chat' ? '微信归档' : kind === 'photo' ? (m.title || '相片') : kind === 'draft' ? '待核对日期' : '手帐'),
      card_title: m.title || '',
      scene_label: meta.sceneLabel || m.title || '',
      caption: rawBody,
      text: rawBody,
      summary: meta.summary || m.snippet || '',
      segments: segments.length ? segments : [rawBody],
      duration: durationSec,
      audioUrl,
      hasAudio: Boolean(audioUrl),
      messages,
      palette: Array.isArray(meta.palette) && meta.palette.length >= 3 ? meta.palette.map((c) => sanitizeCssColor(c)) : null,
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

  const facts = (dto.facts || []).map((f) => ({
    id: f.id,
    type: f.type,
    kind: FACT_KIND_LABELS[f.type] || '小事',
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
    const dateStr = r.onceDate || (r.nextFireAt ? String(r.nextFireAt).slice(0, 10) : null);
    const rule = r.rule || 'once';
    let dateLabel = '近期';
    if (dateStr && /^\d{4}-\d{2}-\d{2}/.test(dateStr)) {
      const yr = Number(dateStr.slice(0, 4));
      const mo = Number(dateStr.slice(5, 7));
      const dy = Number(dateStr.slice(8, 10));
      dateLabel = yr !== currentYear ? `${yr}年${mo}月${dy}日` : `${mo}月${dy}日`;
    }
    const baseLunar = r.isLunar && r.targetMonth && r.targetDay
      ? formatLunarDisplay(r.targetMonth, r.targetDay, Boolean(r.isLeapMonth))
      : '公历提醒';
    return {
      id: r.id,
      title: r.title,
      rule,
      isLunar: Boolean(r.isLunar),
      isLeapMonth: Boolean(r.isLeapMonth),
      targetMonth: r.targetMonth || null,
      targetDay: r.targetDay || null,
      nextFireAt: r.nextFireAt || null,
      date_label: dateLabel,
      lunar_label: rule === 'yearly' ? `${baseLunar} · 每年循环` : baseLunar,
      lead: leadDaysLabel(r.leadDays),
      leadDays: r.leadDays || [1, 0],
      days_left: formatDaysLeft(dateStr),
      done: r.status === 'completed',
      status: r.status,
      version: r.version || 1,
      onceDate: dateStr,
    };
  });

  return {
    id: dto.id,
    name: dto.nameCn || '未命名',
    initial: dto.monogram || (dto.nameCn || '络').slice(0, 1),
    tier,
    arrow: tier,
    shield: tier === 'silver',
    role: `${TIER_META[tier]?.label || '金箭'} · ${dto.roleTag || '手帐人物'}`,
    roleTag: dto.roleTag || '',
    contextSub: dto.contextSub || '',
    shortMemo: dto.shortMemo || '',
    traits: dto.traits || [],
    version: dto.version || 1,
    visualTokens: vt,
    mainPhotoUrl: tier === 'silver' ? null : stabilizeSignedUrl(dto.mainPhotoUrl || null),
    activeHeroMaterialId: vt.activeHeroMaterialId || null,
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
  const lbOpen = Boolean(document.getElementById('lightboxOverlay')?.classList.contains('is-open'));
  const voiceOpen = Boolean(document.getElementById('voiceArcStage')?.classList.contains('is-open'));
  const crisisOpen = Boolean(document.getElementById('crisisModalOverlay')?.classList.contains('is-open'));
  const stepUpOpen = Boolean(document.getElementById('stepUpOtpModal')?.classList.contains('is-open'));
  const cupidOpen = Boolean(document.getElementById('cupidFullscreen')?.classList.contains('is-open'));
  const p = currentPerson();
  const isLightSurface = !p || isSilverPerson(p) || !p.mainPhotoUrl;

  let style = 'dark';
  if (authOpen || lbOpen || voiceOpen || crisisOpen || stepUpOpen) {
    style = 'light';
  } else if (cupidOpen) {
    style = isLightSurface ? 'dark' : 'light';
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
  } catch (_) {}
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
    } catch (_) {}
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
    handleNativeNotificationEvent(ev).catch(() => {});
  }
  if (state.pendingShortcutAction) {
    const act = state.pendingShortcutAction;
    state.pendingShortcutAction = null;
    handleNativeShortcutAction(act);
  }
}

async function refreshBootstrap({ keepPersonId = true } = {}) {
  const prevId = keepPersonId ? state.personId : null;
  const [snap, inboxPage] = await Promise.all([
    apiJson('/bootstrap'),
    apiJson('/inbox?status=open&limit=30').catch(() => ({ items: [] })),
  ]);

  state.preferences = snap.preferences || { preferredEdition: 'lumina', appLockEnabled: false, version: 1 };
  if (!isNativeIos()) {
    state.faceIdLock = false;
  }
  state.inboxCount = snap.inboxCount || 0;
  state.inboxItems = (inboxPage && Array.isArray(inboxPage.items)) ? inboxPage.items : [];

  const orderedIds = [...(snap.coreIds || []), ...(snap.casualIds || [])];
  const seen = new Set();
  const list = [];
  for (const pid of orderedIds) {
    if (snap.people && snap.people[pid] && !seen.has(pid)) {
      seen.add(pid);
      list.push(mapBootstrapPerson(snap.people[pid]));
    }
  }
  Object.keys(snap.people || {}).forEach((pid) => {
    if (!seen.has(pid)) {
      seen.add(pid);
      list.push(mapBootstrapPerson(snap.people[pid]));
    }
  });
  state.people = list;

  // Prefer Lumina edition silently on first login if still default
  if (state.preferences && state.preferences.preferredEdition !== 'lumina' && state.preferences.version === 1) {
    apiJson('/me/preferences', {
      method: 'PATCH',
      headers: { 'If-Match': `"${state.preferences.version}"` },
      body: { preferredEdition: 'lumina' },
    })
      .then((updated) => {
        if (updated) state.preferences = updated;
      })
      .catch(() => {});
  }

  if (prevId && state.people.some((p) => p.id === prevId)) {
    state.personId = prevId;
  } else {
    state.personId = state.people.length ? state.people[0].id : null;
  }

  renderApp();
  syncAllRemindersToNative().catch(() => {});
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

function syncChromaForPerson(p) {
  if (!p) {
    document.documentElement.setAttribute('data-tier', 'crystal');
    document.documentElement.setAttribute('data-has-photo', 'false');
    document.documentElement.setAttribute('data-face-zone', 'none');
    document.documentElement.setAttribute('data-photo-luma', 'normal');
    applyChromaTokens({ deepHex: '#243445', realWarm: '#6F9BC2', realCool: '#5B84A6', realLight: '#E6F1FA', realVivid: '#4E7EA6', textures: null, isBright: false });
    syncNativeStatusBar();
    return;
  }

  const isSilver = p.tier === 'silver';
  const photoUrl = !isSilver && p.mainPhotoUrl ? p.mainPhotoUrl : null;
  const photoKey = photoUrl ? stablePhotoCacheKey(p.id, photoUrl) : null;
  const vt = p.visualTokens || {};
  document.documentElement.setAttribute('data-tier', p.tier);
  document.documentElement.setAttribute('data-has-photo', photoUrl ? 'true' : 'false');
  syncNativeStatusBar();

  const bgImg = document.getElementById('backdropImg');
  if (photoUrl && bgImg) {
    if (bgImg.getAttribute('data-loaded-key') !== photoKey) {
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
      bgImg.removeAttribute('src');
      bgImg.removeAttribute('data-loaded-key');
    }
  }

  if (!photoUrl || !photoKey) {
    applyChromaTokens(
      isSilver
        ? { deepHex: '#1E2C3A', realWarm: '#56728C', realCool: '#476078', realLight: '#DCE7F2', realVivid: '#3E5A75', textures: null, isBright: false }
        : { deepHex: '#243445', realWarm: '#6F9BC2', realCool: '#5B84A6', realLight: '#E6F1FA', realVivid: '#4E7EA6', textures: null, isBright: false },
    );
    return;
  }

  // Apply server-extracted real-photo tokens immediately for zero-flash paint
  if (vt.realWarm) {
    const cached = amTextureCache.get(photoKey);
    applyChromaTokens({
      deepHex: vt.deepHex || '#1E241C',
      realWarm: vt.realWarm,
      realCool: vt.realCool || '#88A89A',
      realLight: vt.realLight || '#F2E7D8',
      realVivid: vt.realVivid || '#C97D5E',
      textures: cached?.textures || null,
      isBright: Boolean(cached?.isBright),
    });
  }

  if (amTextureCache.has(photoKey)) {
    applyChromaTokens(amTextureCache.get(photoKey));
    return;
  }

  const probe = new Image();
  probe.crossOrigin = 'anonymous';
  probe.onload = () => {
    try {
      const zones = analyzeRealPhotoZones(probe);
      const textures = bakeAppleMusicTextures(probe, zones);
      const res = { ...zones, textures };
      amTextureCache.set(photoKey, res);
      if (currentPerson()?.id === p.id) applyChromaTokens(res);
    } catch (_) {}
  };
  probe.src = photoUrl;
}

function amMeshHtml(phaseSec = 0) {
  const p = currentPerson();
  if (!p || p.tier === 'silver' || !p.mainPhotoUrl) return '';
  const degA = Math.round(((Math.abs(phaseSec) * 37) % 360));
  const degB = Math.round(((Math.abs(phaseSec) * 53 + 145) % 360));
  return `<div class="am-card-canvas" style="--am-deg-a:${degA}deg;--am-deg-b:${degB}deg" aria-hidden="true"><div class="am-art-layer am-art-base"></div><div class="am-art-layer am-art-eddy"></div><div class="am-art-veil"></div></div>`;
}

/* ============================================================================
   4. ANIMATED PHOTO-REACTIVE FLUID CUPID ORB
   ============================================================================ */
let orbT = 0;
let orbSpeed = 1.0;
let lastOrbTs = 0;
const orbPalette = {
  cLight: '#F4E5CE',
  cWarm: '#DFAA74',
  cVivid: '#C46E50',
  cDeep: '#222A24',
};

function syncOrbPaletteCache(t) {
  orbPalette.cLight = t.realLight || '#F4E5CE';
  orbPalette.cWarm = t.realWarm || '#DFAA74';
  orbPalette.cVivid = t.realVivid || '#C46E50';
  orbPalette.cDeep = t.deepHex || '#222A24';
  if (state.reduceMotion) {
    renderFluidOrbToCanvas(document.getElementById('dockCupidCanvas'), 42);
    renderFluidOrbToCanvas(document.getElementById('cupidHeadCanvas'), 32);
  }
}

function renderFluidOrbToCanvas(canvas, size) {
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  if (canvas.width !== size * dpr) { canvas.width = size * dpr; canvas.height = size * dpr; }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  const p = currentPerson();
  const isSilver = p && p.tier === 'silver';
  const isCrystal = !p || (p.tier === 'crystal' && !p.mainPhotoUrl);
  const cLight = isSilver ? '#EBF3FA' : isCrystal ? '#EAF4FC' : orbPalette.cLight;
  const cWarm  = isSilver ? '#8BA5BD' : isCrystal ? '#79A9CF' : orbPalette.cWarm;
  const cVivid = isSilver ? '#496783' : isCrystal ? '#5A88B4' : orbPalette.cVivid;
  const cDeep  = isSilver ? '#1D2C3C' : isCrystal ? '#243A50' : orbPalette.cDeep;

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
    ctx.globalCompositeOperation = 'screen';
    ctx.fillStyle = g;
    ctx.beginPath(); ctx.arc(b.x, b.y, b.r, 0, Math.PI * 2); ctx.fill();
  });

  ctx.globalCompositeOperation = 'source-over';
  const rim = ctx.createRadialGradient(size * 0.5, size * 0.5, size * 0.24, size * 0.5, size * 0.5, size * 0.52);
  rim.addColorStop(0, 'rgba(0,0,0,0)'); rim.addColorStop(0.75, 'rgba(8,10,14,0.16)'); rim.addColorStop(1, 'rgba(4,6,10,0.52)');
  ctx.fillStyle = rim; ctx.fillRect(0, 0, size, size);

  const spec = ctx.createRadialGradient(size * 0.30, size * 0.24, 1, size * 0.30, size * 0.24, size * 0.38);
  spec.addColorStop(0, 'rgba(255,255,255,0.72)'); spec.addColorStop(0.45, 'rgba(255,255,255,0.16)'); spec.addColorStop(1, 'rgba(255,255,255,0)');
  ctx.fillStyle = spec; ctx.fillRect(0, 0, size, size);
  ctx.restore();
}

function animateOrbs(ts = 0) {
  const interval = state.reduceMotion ? 1000 : 66;
  if (!lastOrbTs || ts - lastOrbTs >= interval) {
    lastOrbTs = ts;
    if (!state.reduceMotion) {
      const target = state.cupidThinking ? 3.4 : 1.0;
      orbSpeed += (target - orbSpeed) * 0.14;
      orbT += 0.065 * orbSpeed;
    }
    const cupidOpen = document.getElementById('cupidFullscreen')?.classList.contains('is-open');
    const authOpen = document.getElementById('authGateOverlay')?.classList.contains('is-open');
    const sheetOpen = document.getElementById('sheetBackdrop')?.classList.contains('is-open');
    const lbOpen = document.getElementById('lightboxOverlay')?.classList.contains('is-open');
    const voiceOpen = document.getElementById('voiceArcStage')?.classList.contains('is-open');
    const crisisOpen = document.getElementById('crisisModalOverlay')?.classList.contains('is-open');
    const stepUpOpen = document.getElementById('stepUpOtpModal')?.classList.contains('is-open');
    if (cupidOpen) {
      renderFluidOrbToCanvas(document.getElementById('cupidHeadCanvas'), 32);
    } else if (!authOpen && !sheetOpen && !lbOpen && !voiceOpen && !crisisOpen && !stepUpOpen) {
      renderFluidOrbToCanvas(document.getElementById('dockCupidCanvas'), 42);
    }
  }
  requestAnimationFrame(animateOrbs);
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
    pinWrap.style.visibility = 'hidden';
    syncChromaForPerson(null);
    return;
  }

  emptyStage.classList.remove('is-show');
  portraitWin.style.display = '';
  dock.style.display = '';
  pinWrap.style.visibility = 'visible';

  syncChromaForPerson(p);
  renderTriDockSeals();
  renderFeed();
}

function renderTopAndMasthead() {
  const p = currentPerson();
  if (!p) return;
  const isSilver = isSilverPerson(p);
  document.documentElement.setAttribute('data-scale', state.scale);
  document.getElementById('personNameTitle').textContent = p.name;
  document.getElementById('arrowPinImg').src = ARROW_PINS[p.tier] || ARROW_PINS.gold;
  document.getElementById('arrowPinLabel').textContent = TIER_META[p.tier]?.label || '金箭';
  document.querySelectorAll('[data-tier-pick]').forEach((b) => b.classList.toggle('is-active', b.dataset.tierPick === p.tier));
  document.querySelectorAll('.scale-tab').forEach((t) => t.classList.toggle('is-active', t.dataset.scale === state.scale));

  const rightBtn = document.getElementById('btnScaleRightAction');
  if (isSilver) {
    const anyUnveiled = state.shieldGlobalOpen || p.records.some((r) => state.unveiledIds.has(r.id));
    rightBtn.textContent = anyUnveiled ? '收起全部留痕' : '展开全部留痕';
  } else {
    rightBtn.textContent = `2026 · ${p.records.length} 页`;
  }

  const firstCare = (p.care_days && p.care_days[0]) || null;
  const ribTxt = document.getElementById('careRibbonText');
  const ribEta = document.getElementById('careRibbonEta');
  if (isSilver && isSilverPersonVeiled(p)) {
    if (firstCare) {
      ribTxt.textContent = '边界提醒 · 轻触档案查看';
      ribEta.textContent = firstCare.done ? '✓ 已记完' : `${firstCare.days_left} ›`;
    } else {
      ribTxt.textContent = '边界留痕已收起 · 轻触档案查看';
      ribEta.textContent = '档案 ›';
    }
  } else if (firstCare) {
    ribTxt.textContent = `${firstCare.date_label} · ${firstCare.title}`;
    ribEta.textContent = firstCare.done ? '✓ 已记完' : `${firstCare.days_left} ›`;
  } else if (p.shortMemo) {
    ribTxt.textContent = p.shortMemo.slice(0, 42);
    ribEta.textContent = '档案 ›';
  } else {
    ribTxt.textContent = `轻点打开「${p.name}」人物档案与记挂日程`;
    ribEta.textContent = '查看 ›';
  }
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
    const imgUrl = !isSilver && p.mainPhotoUrl ? sanitizeImageUrl(p.mainPhotoUrl) : '';
    const cls = [
      'dock-seal-btn',
      p.id === state.personId ? 'is-active' : '',
      isSilver ? 'is-silver-seal' : '',
      isCrystal && !imgUrl ? 'is-crystal-seal' : '',
    ].filter(Boolean).join(' ');
    return `<button class="${cls}" data-dock-pid="${escapeHtml(p.id)}" type="button" title="${escapeHtml(p.name)} · ${TIER_META[p.tier]?.label || ''}">
      ${imgUrl ? `<img src="${escapeHtml(imgUrl)}" alt="${escapeHtml(p.name)}" />` : escapeHtml(p.initial || p.name.slice(0, 1))}
    </button>`;
  }).join('');
  strip.querySelectorAll('[data-dock-pid]').forEach((b) => {
    b.addEventListener('click', () => selectPerson(b.dataset.dockPid));
  });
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

function renderFolioFeed(vp, p) {
  const isSilver = p.tier === 'silver';
  const hasPhoto = !isSilver && Boolean(p.mainPhotoUrl);
  vp.classList.toggle('is-folio-wings', hasPhoto);

  const facts = (p.facts || []).filter((f) => !f.faded);
  const recs = [...p.records];
  const items = [];

  if (!isSilver) {
    const firstVoiceIdx = recs.findIndex((r) => r.type === 'voice');
    const firstPhotoIdx = recs.findIndex((r) => r.type === 'photo' && r.img);
    const firstChatIdx  = recs.findIndex((r) => r.type === 'chat');
    const used = new Set();

    if (facts[0]) items.push({ _kind: 'fact', data: facts[0], id: facts[0].id });
    if (firstVoiceIdx >= 0) { items.push({ _kind: 'rec', data: recs[firstVoiceIdx] }); used.add(firstVoiceIdx); }
    if (firstPhotoIdx >= 0) { items.push({ _kind: 'rec', data: recs[firstPhotoIdx] }); used.add(firstPhotoIdx); }
    if (facts[1]) items.push({ _kind: 'fact', data: facts[1], id: facts[1].id });
    if (firstChatIdx >= 0)  { items.push({ _kind: 'rec', data: recs[firstChatIdx] }); used.add(firstChatIdx); }
    if (facts[2]) items.push({ _kind: 'fact', data: facts[2], id: facts[2].id });
    recs.forEach((r, idx) => { if (!used.has(idx)) items.push({ _kind: 'rec', data: r }); });
  } else {
    recs.forEach((r) => items.push({ _kind: 'rec', data: r }));
  }

  const renderItemCard = (item, idx) => {
    const staggerCls = idx % 2 === 0 ? 'is-stagger-left' : 'is-stagger-right';
    const phase = -(idx * 5 + 1);

    if (item._kind === 'fact') {
      const f = item.data;
      return `
        <article class="slip-shell kind-fact ${staggerCls}" data-open-dossier-fact="1" style="cursor:pointer;">
          <div class="slip-inner">
            ${amMeshHtml(phase)}
            <div class="slip-body">
              <div class="fact-pill-kicker">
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
                  <span style="font-size:12px;color:#243445;font-weight:500;">边界留痕已收起 · ${escapeHtml(rec.date)}</span>
                  <button class="fluted-unveil-btn" data-unveil-id="${escapeHtml(rec.id)}" type="button">查看原文</button>
                </div>
              </div>
              <div class="slip-foot">
                <div style="display:inline-flex;align-items:center;gap:6px;flex-wrap:wrap;">
                  <button class="slip-fav-btn ${rec.fav ? 'is-fav' : ''}" data-fav-id="${escapeHtml(rec.id)}" type="button">${rec.fav ? '★' : '☆'}</button>
                  ${!veiled ? `<button class="s-pill" data-copy-silver="${escapeHtml(rec.id)}" type="button" style="height:24px;font-size:11px;">复制留痕</button>` : ''}
                  ${!veiled ? `<button class="s-pill" data-reveil-id="${escapeHtml(rec.id)}" type="button" style="height:24px;font-size:11px;">收起留痕</button>` : ''}
                </div>
                <span style="font-family:var(--font-mono);">${escapeHtml(rec.date)}</span>
              </div>
            </div>
          </div>
        </article>
      `;
    }

    if (rec.type === 'photo' && rec.img) {
      const pal = (rec.palette || ['#D8C2A0', '#8B7D6B', '#463D34']).slice(0, 3);
      const safeImg = sanitizeImageUrl(rec.img);
      const isCurrentBg = p.activeHeroMaterialId === rec.id;
      return `
        <article class="slip-shell kind-photo ${staggerCls}" data-rec-id="${escapeHtml(rec.id)}">
          <div class="slip-inner">
            <div class="photo-slip-stage" data-open-lb="${escapeHtml(rec.id)}">
              <img src="${escapeHtml(safeImg)}" alt="${escapeHtml(rec.caption)}" />
              <div class="photo-slip-scrim"></div>
              <div class="photo-top-bar">
                <span class="photo-date-chip">${escapeHtml(rec.scene_label || rec.tag)}</span>
                <span class="photo-pigments" style="position:static;" aria-hidden="true">${pal.map((c) => `<i style="background:${sanitizeCssColor(c)}"></i>`).join('')}</span>
              </div>
              <div class="photo-slip-caption-wrap">
                <div class="photo-slip-caption">${escapeHtml(rec.caption)}</div>
                <div class="photo-foot-actions">
                  <button class="photo-hero-pill" data-quick-bg-mat="${escapeHtml(rec.id)}" type="button">${isCurrentBg ? '✓ 当前背景' : '✦ 映作背景'}</button>
                  <button class="slip-fav-btn ${rec.fav ? 'is-fav' : ''}" data-fav-id="${escapeHtml(rec.id)}" type="button" style="color:#FAF6F0;">${rec.fav ? '★' : '☆'}</button>
                  <span style="font-family:var(--font-mono);font-size:11px;opacity:0.84;">${escapeHtml(rec.date)}</span>
                </div>
              </div>
            </div>
          </div>
        </article>
      `;
    }

    if (rec.type === 'voice') {
      const playing = state.playingVoiceId === rec.id;
      const saved = state.voiceProgressById.get(rec.id);
      const prog = playing ? state.voiceProgress : (saved ? saved.progress : 0);
      const segs = rec.segments || [rec.text || ''];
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
                  <button class="slip-fav-btn ${rec.fav ? 'is-fav' : ''}" data-fav-id="${escapeHtml(rec.id)}" type="button">${rec.fav ? '★' : '☆'}</button>
                </div>
              </div>
              <div class="voice-transcript">
                ${segs.map((sg, si) => `<span class="voice-seg ${si === activeSegIdx ? 'is-spoken' : ''}">${escapeHtml(sg)}</span>`).join('')}
              </div>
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
      const msgs = (rec.messages || []).slice(0, 4);
      return `
        <article class="slip-shell kind-chat ${staggerCls}" data-rec-id="${escapeHtml(rec.id)}">
          <div class="slip-inner">
            ${amMeshHtml(phase)}
            <div class="slip-body">
              <div class="chat-head-row">
                <span class="chat-tag-pill">● ${escapeHtml(rec.date)} · 微信归档</span>
                <button class="slip-fav-btn ${rec.fav ? 'is-fav' : ''}" data-fav-id="${escapeHtml(rec.id)}" type="button">${rec.fav ? '★' : '☆'}</button>
              </div>
              <div style="font-family:var(--font-serif);font-size:15px;font-weight:600;letter-spacing:0.02em;">${escapeHtml(rec.card_title || rec.tag)}</div>
              ${rec.summary ? `<div class="chat-takeaway">${escapeHtml(rec.summary)}</div>` : ''}
              ${msgs.length ? `
                <div class="chat-exchange">
                  ${msgs.map((m) => {
                    const isMe = m.from === '我' || m.sender === 'me' || m.is_target === false;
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
                <button class="slip-fav-btn ${rec.fav ? 'is-fav' : ''}" data-fav-id="${escapeHtml(rec.id)}" type="button">${rec.fav ? '★' : '☆'}</button>
                <span style="font-family:var(--font-mono);">${escapeHtml(rec.date)}</span>
              </div>
            </div>
          </div>
        </article>
      `;
    }

    return `
      <article class="slip-shell kind-note ${staggerCls}" data-rec-id="${escapeHtml(rec.id)}">
        <div class="slip-inner">
          ${amMeshHtml(phase)}
          <div class="slip-body">
            ${rec.card_title ? `<div style="font-family:var(--font-serif);font-size:15px;font-weight:600;">${escapeHtml(rec.card_title)}</div>` : ''}
            <div class="voice-transcript">${escapeHtml(rec.text || rec.summary || '')}</div>
            <div class="slip-foot">
              <button class="slip-fav-btn ${rec.fav ? 'is-fav' : ''}" data-fav-id="${escapeHtml(rec.id)}" type="button">${rec.fav ? '★' : '☆'}</button>
              <span style="font-family:var(--font-mono);">${escapeHtml(rec.date)}</span>
            </div>
          </div>
        </div>
      </article>
    `;
  };

  const pendingMention = state.inboxItems.find((it) => it.kind === 'person_disambiguation' || it.kind === 'new_person_confirm' || it.kind === 'fact_confirm');
  const whisperHtml = !isSilver && pendingMention
    ? `<button class="question-whisper-btn" id="btnQuestionEntry" type="button">
         <span>● ${pendingMention.kind === 'fact_confirm' ? `发现待确认记录「${escapeHtml(pendingMention.personName || pendingMention.mention || '档案')}」· 轻点核对` : `发现待确认人物「${escapeHtml(pendingMention.mention || '新人物')}」· 轻点归属`}</span>
         <span>›</span>
       </button>`
    : '';

  if (!items.length) {
    vp.innerHTML = `
      <article class="slip-shell kind-note">
        <div class="slip-inner">
          ${amMeshHtml(-1)}
          <div class="slip-body" style="text-align:center;padding:24px 16px;">
            <div class="voice-transcript">「${escapeHtml(p.name)}」的手帐页刚刚翻开，轻点左下角麦克风记下第一笔吧。</div>
          </div>
        </div>
      </article>
    ` + whisperHtml;
  } else {
    vp.innerHTML = items.map((it, i) => renderItemCard(it, i)).join('') + whisperHtml;
  }

  vp.querySelectorAll('[data-open-lb]').forEach((el) => el.addEventListener('click', (e) => {
    if (e.target.closest('[data-quick-bg-mat]') || e.target.closest('[data-fav-id]')) return;
    openLightboxById(el.dataset.openLb);
  }));
  vp.querySelectorAll('[data-quick-bg-mat]').forEach((el) => el.addEventListener('click', (e) => {
    e.stopPropagation();
    promoteMaterialToBackground(p, el.dataset.quickBgMat);
  }));
  vp.querySelectorAll('[data-open-dossier-fact]').forEach((el) => el.addEventListener('click', openDossierSheet));
  vp.querySelectorAll('[data-play-voice]').forEach((el) => el.addEventListener('click', () => toggleVoicePlay(el.dataset.playVoice)));
  vp.querySelectorAll('[data-fav-id]').forEach((el) => el.addEventListener('click', (e) => {
    e.stopPropagation();
    toggleMaterialFavorite(p, el.dataset.favId);
  }));
  vp.querySelectorAll('[data-unveil-id]').forEach((el) => el.addEventListener('click', () => {
    state.unveiledIds.add(el.dataset.unveilId);
    renderFeed();
  }));
  vp.querySelectorAll('[data-reveil-id]').forEach((el) => el.addEventListener('click', () => {
    state.unveiledIds.delete(el.dataset.reveilId);
    if (state.shieldGlobalOpen) state.shieldGlobalOpen = false;
    renderFeed();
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
  const qe = vp.querySelector('#btnQuestionEntry');
  if (qe) qe.addEventListener('click', () => openDirectorySheet(false));
}

function renderSeasonFeed(vp, p) {
  vp.classList.remove('is-folio-wings');
  const isSilver = isSilverPerson(p);
  let featDone = false;
  vp.innerHTML = `<div class="season-grid">${p.records.map((rec, idx) => {
    const isPhoto = !isSilver && rec.type === 'photo' && rec.img;
    const isFeat = isPhoto && !featDone;
    if (isFeat) featDone = true;
    const txt = rec.caption || (rec.segments && rec.segments.join('')) || rec.summary || rec.text || '';
    if (isPhoto) {
      const pal = (rec.palette || ['#D8C2A0', '#8B7D6B', '#463D34']).slice(0, 3);
      const safeImg = sanitizeImageUrl(rec.img);
      return `
        <div class="slip-shell season-tile-shell ${isFeat ? 'is-featured' : ''}" data-s-open="${escapeHtml(rec.id)}" data-s-photo="1">
          <div class="slip-inner season-tile" style="position:relative;">
            <img src="${escapeHtml(safeImg)}" alt="" style="position:absolute;inset:0;width:100%;height:100%;object-fit:cover;" />
            <div class="photo-slip-scrim"></div>
            <div style="position:relative;z-index:2;padding:10px 12px;display:flex;justify-content:space-between;align-items:center;">
              <span style="font-size:11px;padding:3px 8px;border-radius:999px;background:rgba(14,15,18,0.42);color:#FAF6F0;">${escapeHtml(rec.date)}</span>
              <span style="display:inline-flex;gap:4px;padding:3px 6px;border-radius:999px;background:rgba(14,15,18,0.38);">${pal.map((c) => `<i style="width:6px;height:6px;border-radius:50%;background:${sanitizeCssColor(c)};display:block;"></i>`).join('')}</span>
            </div>
            <div style="position:relative;z-index:2;padding:10px 12px;color:#FAF6F0;font-family:var(--font-serif);font-size:13px;line-height:1.45;">${escapeHtml(txt.slice(0, 40))}</div>
          </div>
        </div>
      `;
    }
    if (isSilver || rec.type === 'shield-log') {
      const veiled = isSilverRecordVeiled(p, rec.id);
      if (veiled) {
        return `
          <div class="slip-shell season-tile-shell kind-silver" data-s-open="${escapeHtml(rec.id)}">
            <div class="slip-inner season-tile">
              <div class="slip-body" style="height:100%;justify-content:space-between;gap:8px;">
                <span style="font-size:11px;opacity:0.74;font-family:var(--font-mono);">${escapeHtml(rec.date)} · 银盾留痕</span>
                <div class="fluted-veil-box is-veiled is-compact">
                  <div class="fluted-raw-text">边界留痕已收起</div>
                  <div class="fluted-glass-overlay">
                    <span style="font-size:11.5px;color:#243445;font-weight:500;">边界留痕已收起 · ${escapeHtml(rec.date)}</span>
                    <button class="fluted-unveil-btn" data-unveil-season="${escapeHtml(rec.id)}" type="button">查看</button>
                  </div>
                </div>
              </div>
            </div>
          </div>
        `;
      }
      return `
        <div class="slip-shell season-tile-shell kind-silver" data-s-open="${escapeHtml(rec.id)}">
          <div class="slip-inner season-tile">
            <div class="slip-body" style="height:100%;justify-content:space-between;">
              <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;">
                <span style="font-size:11px;opacity:0.74;font-family:var(--font-mono);">${escapeHtml(rec.date)} · 边界留痕</span>
                <button class="s-pill" data-reveil-season="${escapeHtml(rec.id)}" type="button" style="height:22px;font-size:10.5px;">收起</button>
              </div>
              <div style="font-family:var(--font-serif);font-size:13px;line-height:1.52;">${escapeHtml(txt.slice(0, 48))}</div>
            </div>
          </div>
        </div>
      `;
    }
    return `
      <div class="slip-shell season-tile-shell kind-${rec.type === 'voice' ? 'voice' : 'chat'}" data-s-open="${escapeHtml(rec.id)}">
        <div class="slip-inner season-tile">
          ${amMeshHtml(-(idx * 3 + 2))}
          <div class="slip-body" style="height:100%;justify-content:space-between;">
            <span style="font-size:11px;opacity:0.74;font-family:var(--font-mono);">${escapeHtml(rec.date)} · ${escapeHtml(rec.tag || '手帐')}</span>
            <div style="font-family:var(--font-serif);font-size:13px;line-height:1.52;">${escapeHtml(txt.slice(0, 48))}</div>
          </div>
        </div>
      </div>
    `;
  }).join('')}</div>`;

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
      state.unveiledIds.delete(btn.dataset.reveilSeason);
      if (state.shieldGlobalOpen) state.shieldGlobalOpen = false;
      renderFeed();
    });
  });
  vp.querySelectorAll('[data-s-open]').forEach((el) => {
    el.addEventListener('click', (e) => {
      if (e.target.closest('[data-unveil-season]') || e.target.closest('[data-reveil-season]')) return;
      if (el.dataset.sPhoto) openLightboxById(el.dataset.sOpen);
      else jumpToRecord(el.dataset.sOpen);
    });
  });
}

function renderRingsFeed(vp, p) {
  vp.classList.remove('is-folio-wings');
  const isSilver = isSilverPerson(p);
  const list = p.records;
  if (!list.length) {
    vp.innerHTML = `<div style="text-align:center;opacity:0.7;padding:32px;">暂无光阴年轮节点</div>`;
    return;
  }
  if (!state.selectedRingId || !list.some((r) => r.id === state.selectedRingId)) state.selectedRingId = list[0].id;
  const selIdx = Math.max(0, list.findIndex((r) => r.id === state.selectedRingId));
  const sel = list[selIdx];
  const cx = 200, cy = 200, radii = { 1: 68, 2: 112, 3: 154 };

  const ticks = Array.from({ length: 60 }, (_, i) => {
    const a = (i * 6 - 90) * Math.PI / 180;
    const major = i % 5 === 0;
    const r1 = major ? 166 : 170, r2 = 176;
    return `<line x1="${(cx + Math.cos(a) * r1).toFixed(1)}" y1="${(cy + Math.sin(a) * r1).toFixed(1)}" x2="${(cx + Math.cos(a) * r2).toFixed(1)}" y2="${(cy + Math.sin(a) * r2).toFixed(1)}" stroke="currentColor" stroke-width="${major ? 1.2 : 0.6}" opacity="${major ? 0.36 : 0.16}"/>`;
  }).join('');

  // Spread nodes sharing the same concentric ring evenly so date labels NEVER overlap!
  const ringBuckets = { 1: [], 2: [], 3: [] };
  list.forEach((rec, idx) => {
    const rk = radii[rec.ring] ? rec.ring : ((idx % 3) + 1);
    ringBuckets[rk].push(rec.id);
  });
  const ringOffsets = { 1: 28, 2: 72, 3: 118 };

  const nodes = list.map((rec, idx) => {
    const rk = radii[rec.ring] ? rec.ring : ((idx % 3) + 1);
    const r = radii[rk];
    const bucket = ringBuckets[rk];
    const bIdx = Math.max(0, bucket.indexOf(rec.id));
    const deg = (ringOffsets[rk] + (bIdx * 360) / Math.max(bucket.length, 1)) % 360;
    const rad = (deg - 90) * Math.PI / 180;
    const x = cx + Math.cos(rad) * r, y = cy + Math.sin(rad) * r;
    const isSel = rec.id === sel.id;
    const fill = isSilver ? '#4F6D88' : 'var(--real-warm, #E6BE86)';
    return `
      <g data-ring-id="${escapeHtml(rec.id)}" style="cursor:pointer;">
        ${isSel ? `<line x1="${cx}" y1="${cy}" x2="${x.toFixed(1)}" y2="${y.toFixed(1)}" stroke="${fill}" stroke-width="1" stroke-dasharray="3 4" opacity="0.72"/>` : ''}
        <circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="${isSel ? 15 : 9}" fill="${fill}" opacity="${isSel ? 0.24 : 0.08}"/>
        <circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="${isSel ? 6.5 : 4.5}" fill="${fill}" stroke="rgba(14,16,20,0.72)" stroke-width="1.6"/>
        <text x="${(x + (x >= cx ? 11 : -11)).toFixed(1)}" y="${(y + 4).toFixed(1)}" text-anchor="${x >= cx ? 'start' : 'end'}" fill="currentColor" font-size="10.5" font-family="var(--font-mono)" opacity="${isSel ? 0.98 : 0.72}">${escapeHtml(rec.date)}</text>
      </g>
    `;
  }).join('');

  const bodyTxt = sel.caption || (sel.segments && sel.segments.join('')) || sel.summary || sel.text || '';
  const ringVeiled = isSilverRecordVeiled(p, sel.id);
  const safeSelImg = !isSilver && sel.type === 'photo' && sel.img ? sanitizeImageUrl(sel.img) : '';
  vp.innerHTML = `
    <article class="slip-shell kind-chat kind-rings-wide">
      <div class="slip-inner">
        ${amMeshHtml(-4)}
        <div class="slip-body rings-card-body">
          <svg class="rings-svg" viewBox="0 0 400 400" aria-label="光阴年轮星盘">
            ${ticks}
            <circle cx="${cx}" cy="${cy}" r="154" fill="none" stroke="currentColor" stroke-width="0.9" stroke-dasharray="4 5" opacity="0.28"/>
            <circle cx="${cx}" cy="${cy}" r="112" fill="none" stroke="currentColor" stroke-width="0.9" opacity="0.26"/>
            <circle cx="${cx}" cy="${cy}" r="68"  fill="none" stroke="currentColor" stroke-width="1" opacity="0.34"/>
            <circle cx="${cx}" cy="${cy}" r="30"  fill="rgba(255,255,255,0.08)" stroke="currentColor" stroke-width="0.9" opacity="0.45"/>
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
                  <span style="font-size:12px;color:#243445;font-weight:500;">边界留痕已收起 · ${escapeHtml(sel.date)}</span>
                  <button class="fluted-unveil-btn" data-unveil-ring="${escapeHtml(sel.id)}" type="button">查看原文</button>
                </div>
              </div>
            ` : `
              <div class="voice-transcript">${escapeHtml(bodyTxt)}</div>
              ${isSilver ? `<button class="s-pill" data-reveil-ring="${escapeHtml(sel.id)}" type="button" style="width:fit-content;height:26px;font-size:11px;">收起本条留痕</button>` : ''}
            `}
            <div style="display:flex;gap:8px;margin-top:4px;">
              <button class="s-btn-primary" id="btnRingOpen" type="button" style="height:34px;font-size:12px;">${safeSelImg ? '暗房观片 ↗' : '定位原件 ↗'}</button>
              <button class="s-btn-ghost" id="btnRingPrev" type="button" style="height:34px;font-size:12px;">← 上一刻</button>
              <button class="s-btn-ghost" id="btnRingNext" type="button" style="height:34px;font-size:12px;">下一刻 →</button>
            </div>
          </div>
        </div>
      </div>
    </article>
  `;
  vp.querySelectorAll('[data-ring-id]').forEach((g) => g.addEventListener('click', () => { state.selectedRingId = g.dataset.ringId; renderFeed(); }));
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
      state.unveiledIds.delete(reveilRingBtn.dataset.reveilRing);
      if (state.shieldGlobalOpen) state.shieldGlobalOpen = false;
      renderFeed();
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
    } catch (_) {}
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
      setNativeAudioMode('playback').catch(() => {});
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
      } catch (_) {}
    }
    state.playingVoiceId = recId;
    state.voiceProgress = saved ? saved.progress : 0.02;
    syncVoiceCardDomInPlace(recId);
    try {
      await audio.play();
    } catch (_) {
      if (state.playingVoiceId === recId) {
        startTextOnlyVoiceTicker(rec);
      }
    }
    return;
  }

  // Text-only seed voice capsule: in-place progress preview (ZERO full-feed rebuild)
  startTextOnlyVoiceTicker(rec);
}

function jumpToRecord(recId) {
  closeCupid();
  closeAllSheets();
  closeSpotlight();
  state.scale = 'folio';
  renderFeed();
  setTimeout(() => {
    const el = findVoiceCardElement(recId) || document.querySelector(`[data-rec-id="${recId}"]`);
    if (el) {
      el.scrollIntoView({ behavior: 'smooth', block: 'center' });
      el.classList.add('is-jump-flash');
      setTimeout(() => el.classList.remove('is-jump-flash'), 1200);
    }
  }, 60);
}

function scrollMainToTop(smooth = false) {
  const sc = document.getElementById('mainScroller');
  const root = document.documentElement;
  const behavior = smooth && !state.reduceMotion ? 'smooth' : 'instant';
  if (sc && (root.classList.contains('v15-iphone-sim') || root.classList.contains('is-native-ios') || window.innerWidth <= 768)) {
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
  state.personId = pid;
  state.scale = 'folio';
  state.selectedRingId = null;
  state.cupidAttachedIds.clear();
  renderApp();
  scrollMainToTop(false);
}

/* ============================================================================
   6. LIVE MUTATIONS: FAVORITE, BACKGROUND PROMOTE, TIER SWITCH, PHOTO UPLOAD
   ============================================================================ */
async function toggleMaterialFavorite(p, recId) {
  const rec = p.records.find((r) => r.id === recId);
  if (!rec) return;
  const nextFav = !rec.fav;
  rec.fav = nextFav;
  renderFeed();
  if (document.getElementById('lightboxOverlay').classList.contains('is-open')) renderLightbox();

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
    showToast(err.message || '同步珍藏状态失败');
  }
}

async function promoteMaterialToBackground(p, materialId) {
  if (p.tier === 'silver') {
    showToast('银箭人物遵循零照片隐私护盾，不设背景摄影');
    return;
  }
  try {
    const updated = await apiJson(`/persons/${p.id}/background:from-material`, {
      method: 'POST',
      body: { materialId },
    });
    if (updated) {
      p.mainPhotoUrl = updated.mainPhotoUrl ? stabilizeSignedUrl(updated.mainPhotoUrl, true) : p.mainPhotoUrl;
      p.visualTokens = updated.visualTokens || p.visualTokens;
      p.activeHeroMaterialId = materialId;
      p.version = updated.version || p.version;
      bumpPhotoCacheGen(p.id);
      syncChromaForPerson(p);
      renderTriDockSeals();
      renderFeed();
      if (document.getElementById('lightboxOverlay').classList.contains('is-open')) renderLightbox();
      if (document.getElementById('dossierSheet').classList.contains('is-open')) openDossierSheet();
      showToast('✦ 已映作背景并实时提取真原图琉璃色域');
    }
  } catch (err) {
    showToast(err.message || '切换背景相纸失败');
  }
}

async function uploadDirectHeroPhoto(p, file) {
  if (!p || !file) return;
  if (p.tier === 'silver') {
    showToast('银箭人物遵循零照片隐私护盾，不设背景摄影');
    return;
  }
  const fd = new FormData();
  fd.append('file', file);
  try {
    const updated = await apiJson(`/persons/${p.id}/photos/main`, { method: 'POST', body: fd });
    if (updated) {
      p.mainPhotoUrl = stabilizeSignedUrl(updated.mainPhotoUrl, true);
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
  const p = currentPerson();
  if (!p || p.tier === tier) return;
  try {
    const updated = await apiJson(`/persons/${p.id}/tier`, {
      method: 'PATCH',
      headers: { 'If-Match': `"${p.version}"` },
      body: { tier },
    });
    if (updated) {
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
async function openCupid() {
  const p = currentPerson();
  if (!p) return;
  stopVoicePlayback({ resetProgress: true });
  closeAllSheets();
  closeSpotlight();
  const staleToast = document.getElementById('toastPill');
  if (staleToast) staleToast.classList.remove('is-show');
  document.getElementById('cupidHeadTitle').textContent = p.tier === 'silver' ? `丘比特 · ${p.name}（同盟）` : `丘比特 · ${p.name}`;
  document.getElementById('cupidHeadTierImg').src = ARROW_PINS[p.tier] || ARROW_PINS.gold;
  document.getElementById('cupidMatCount').textContent = `手帐 ${p.records.length}`;
  document.getElementById('cupidChatInput').placeholder = p.tier === 'silver'
    ? '尽管跟丘比特吐吐槽，完全站你这边…'
    : `和丘比特说说关于「${p.name}」…`;
  document.getElementById('cupidFullscreen').classList.add('is-open');
  syncModalAriaState();
  syncNativeStatusBar();
  renderMatDrawer();
  renderCupidChat();

  if (!state.cupidLoaded.has(p.id)) {
    try {
      const page = await apiJson(`/persons/${p.id}/chat/messages?limit=50&order=asc`);
      const msgs = (page && Array.isArray(page.items)) ? page.items : [];
      state.cupidMessages[p.id] = msgs.map((m) => {
        const safetyCategory = m.safetyCategory || m.safety_category || 'normal';
        const rawCrisis = m.crisisCard || m.crisis_card || null;
        const isCrisisRole = m.role !== 'user' && (Boolean(rawCrisis) || safetyCategory === 'crisis' || safetyCategory === 'violence_victim');
        return {
          id: m.id,
          role: m.role === 'user' ? 'user' : 'ai',
          text: m.content || '',
          whisper: m.whisperNote || '',
          perspectives: p.tier === 'gold' && Array.isArray(m.perspectives) ? m.perspectives : [],
          citations: Array.isArray(m.citations) ? m.citations : [],
          suggestions: Array.isArray(m.suggestions) ? m.suggestions : [],
          safetyCategory,
          crisis: isCrisisRole ? normalizeCrisisCard(rawCrisis, safetyCategory, m.content || '') : null,
        };
      });
      state.cupidLoaded.add(p.id);
      renderCupidChat();
    } catch (_) {}
  }
}

function closeCupid() {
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
}

function closeMatDrawer() {
  document.getElementById('cupidMatScrim').classList.remove('is-open');
  const drawer = document.getElementById('cupidMatDrawer');
  drawer.classList.remove('is-open');
  drawer.setAttribute('aria-hidden', 'true');
}

function renderMatDrawer() {
  const p = currentPerson();
  if (!p) return;
  document.getElementById('matDrawerTitle').textContent = `${p.name}的手帐素材`;
  const list = document.getElementById('matDrawerList');
  list.innerHTML = p.records.map((r) => {
    const picked = state.cupidAttachedIds.has(r.id);
    const veiled = isSilverRecordVeiled(p, r.id);
    const txt = veiled
      ? `边界留痕已收起 · ${r.date}（点选引用）`
      : (r.caption || (r.segments && r.segments.join('')) || r.summary || r.text || '');
    const icon = r.type === 'voice' ? '🎙' : r.type === 'photo' ? '🖼' : r.type === 'chat' ? '💬' : r.type === 'shield-log' ? '🛡' : r.type === 'draft' ? '✎' : '✦';
    return `
      <button class="drawer-item ${picked ? 'is-picked' : ''}" data-pick-mat="${escapeHtml(r.id)}" type="button">
        <div style="display:flex;justify-content:space-between;font-size:11px;opacity:0.72;">
          <span>${icon} ${escapeHtml(r.date)} · ${escapeHtml(veiled ? '银盾留痕' : (r.tag || '手帐'))}</span>
          <span>${picked ? '✓ 已引用' : '+ 引用'}</span>
        </div>
        <div>${escapeHtml(txt.slice(0, 56))}</div>
      </button>
    `;
  }).join('');
  list.querySelectorAll('[data-pick-mat]').forEach((b) => {
    b.addEventListener('click', () => {
      const id = b.dataset.pickMat;
      if (state.cupidAttachedIds.has(id)) state.cupidAttachedIds.delete(id);
      else state.cupidAttachedIds.add(id);
      renderMatDrawer();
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
    return `<span class="cupid-attached-chip"><span>📎 ${escapeHtml(r.date)} ${escapeHtml(r.tag || '手帐')}</span><button type="button" data-rm-att="${escapeHtml(id)}" style="opacity:0.75;">✕</button></span>`;
  }).join('');
  tray.querySelectorAll('[data-rm-att]').forEach((b) => b.addEventListener('click', () => {
    state.cupidAttachedIds.delete(b.dataset.rmAtt);
    renderAttachedTray();
    renderMatDrawer();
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

function renderCupidChat() {
  const p = currentPerson();
  if (!p) return;
  const thread = state.cupidMessages[p.id] || [];
  const citeIcon = (tid) => {
    const r = p.records.find((x) => x.id === tid);
    if (!r) return '✦';
    return r.type === 'voice' ? '🎙' : r.type === 'photo' ? '🖼' : r.type === 'chat' ? '💬' : r.type === 'shield-log' ? '🛡' : r.type === 'draft' ? '✎' : '✦';
  };

  const body = document.getElementById('cupidChatBody');
  const traces = p.records.slice(0, 3).map((r) => (
    isSilverRecordVeiled(p, r.id)
      ? `${r.date} 银盾留痕：边界留痕已收起`
      : `${r.date} ${r.tag}：${(r.caption || r.text || r.summary || '').slice(0, 44)}`
  ));
  const introLetter = p.tier === 'silver'
    ? `已为你备妥「${p.name}」的 ${p.records.length} 条加密边界留痕。这里是完全站你这边的私密树洞——想吐槽、想复盘时间线，还是想拟一封不卑不亢的书面回复，直接开口就好。`
    : p.tier === 'crystal'
      ? `已翻阅「${p.name}」的 ${p.records.length} 条往来备忘与 ${p.facts.length} 项规矩玉签。需要核对细节或起草一段干脆礼貌的消息，随时告诉我。`
      : `已翻阅「${p.name}」的 ${p.records.length} 条真实日常手帐与 ${p.facts.length} 项小习惯。你可以直接提问，或点右上角「手帐」抽屉附带某条原件来聊。`;

  const lastAi = [...thread].reverse().find((m) => m.role === 'ai');
  const lastIsCrisis = Boolean(lastAi && isCrisisMessage(lastAi));
  const prompts = lastIsCrisis ? [] : ((lastAi && lastAi.suggestions && lastAi.suggestions.length) ? lastAi.suggestions : p.cupidPrompts);

  const chatInput = document.getElementById('cupidChatInput');
  if (chatInput) {
    chatInput.placeholder = lastIsCrisis
      ? '请优先联系上方 24 小时专业援助热线…'
      : (p.tier === 'silver' ? '尽管跟丘比特吐吐槽，完全站你这边…' : `和丘比特说说关于「${p.name}」…`);
  }

  body.innerHTML = `
    <div style="text-align:center;font-size:11.5px;opacity:0.62;">已核对 ${p.records.length} 条实库加密手帐 · ${p.facts.length} 项记住的小事</div>

    ${traces.length ? `
      <div class="cupid-trace-pill">
        <button class="cupid-trace-toggle" id="btnCupidTrace" type="button">
          <span>✦ 已载入「${escapeHtml(p.name)}」近期 ${traces.length} 组手帐原件</span>
          <span>${state.cupidTraceOpen ? '收起 ▴' : '查看原件 ▾'}</span>
        </button>
        <div class="cupid-trace-list ${state.cupidTraceOpen ? '' : 'is-collapsed'}">
          ${traces.map((t) => `<div>· ${escapeHtml(t)}</div>`).join('')}
        </div>
      </div>
    ` : ''}

    <div class="cupid-msg is-ai">
      <div>${escapeHtml(introLetter)}</div>
    </div>

    ${thread.map((m) => {
      if (m.role === 'user') {
        return `<div class="cupid-msg is-user">${m.refs ? `<div style="font-size:11px;opacity:0.75;margin-bottom:4px;">📎 引用了 ${escapeHtml(m.refs)}</div>` : ''}${escapeHtml(m.text)}</div>`;
      }
      if (isCrisisMessage(m)) {
        return renderCupidCrisisCardHtml(m.crisis, m.safetyCategory || 'crisis', m.text || '');
      }
      const cits = (m.citations || []).map((ct) => {
        const mid = ct.materialId || ct.targetId || '';
        const lbl = ct.title || ct.label || '手帐原件';
        return `<button class="cupid-cite-chip" data-cite-jump="${escapeHtml(mid)}" type="button"><span>${citeIcon(mid)}</span><span>${escapeHtml(lbl.slice(0, 18))}</span><span>↗</span></button>`;
      }).join('');
      const perspHtml = p.tier === 'gold' && m.perspectives && m.perspectives.length
        ? `<div class="cupid-perspective-card" style="margin-top:10px;">
             <div style="font-size:11.5px;font-weight:600;opacity:0.86;margin-bottom:4px;">✦ 换个角度想想 · 金箭专属</div>
             <div style="opacity:0.90;">${m.perspectives.map((pt) => escapeHtml(pt)).join('；')}</div>
           </div>`
        : '';
      const streamAttr = m._streamId ? ` data-cupid-stream-id="${escapeHtml(m._streamId)}"` : '';
      return `<div class="cupid-msg is-ai"${streamAttr}>
        <div class="cupid-msg-text">${escapeHtml(m.text)}</div>
        ${cits ? `<div class="cupid-cites-row">${cits}</div>` : ''}
        ${m.whisper ? `<div class="cupid-whisper-line">${escapeHtml(m.whisper)}</div>` : ''}
        ${perspHtml}
      </div>`;
    }).join('')}

    ${state.cupidThinking ? `<div style="font-size:12.5px;opacity:0.80;padding:4px 8px;">✦ ${p.tier === 'silver' ? '正在核对时间线并起草回应…' : '丘比特正在翻阅手帐原件…'}</div>` : ''}

    ${!lastIsCrisis ? `
      <div class="cupid-prompts-strip">
        ${prompts.map((q) => `<button class="cupid-prompt-chip" data-ask-q="${escapeHtml(q)}" type="button">${escapeHtml(q)}</button>`).join('')}
        ${thread.length ? `<button class="cupid-prompt-chip" id="btnClearCupidThread" type="button" style="opacity:0.65;">清空对话</button>` : ''}
      </div>
    ` : ''}
  `;

  document.getElementById('cupidShimmerShell').classList.toggle('is-thinking', state.cupidThinking);
  renderAttachedTray();

  const tb = body.querySelector('#btnCupidTrace');
  if (tb) tb.addEventListener('click', () => { state.cupidTraceOpen = !state.cupidTraceOpen; renderCupidChat(); });
  body.querySelectorAll('[data-cite-jump]').forEach((b) => b.addEventListener('click', () => {
    if (b.dataset.citeJump) jumpToRecord(b.dataset.citeJump);
  }));
  body.querySelectorAll('[data-ask-q]').forEach((b) => b.addEventListener('click', () => sendCupidQuestion(b.dataset.askQ)));
  const clr = body.querySelector('#btnClearCupidThread');
  if (clr) {
    clr.addEventListener('click', async () => {
      try {
        await apiJson(`/persons/${p.id}/chat/messages`, { method: 'DELETE' });
        state.cupidMessages[p.id] = [];
        renderCupidChat();
        showToast('已清空本页丘比特对话记录');
      } catch (err) {
        showToast(err.message || '清空失败');
      }
    });
  }
  body.scrollTop = body.scrollHeight;
}

async function sendCupidQuestion(qText) {
  const p = currentPerson();
  if (!p || state.cupidThinking) return;
  const attachedRecs = [...state.cupidAttachedIds].map((id) => p.records.find((r) => r.id === id)).filter(Boolean);
  const q = (qText || '').trim() || (attachedRecs.length ? `结合我引用的这${attachedRecs.length}条手帐，帮我出出主意吧？` : '');
  if (!q) return;

  if (!state.cupidMessages[p.id]) state.cupidMessages[p.id] = [];
  const refStr = attachedRecs.map((r) => `${r.date} ${r.tag || '手帐'}`).join('、');
  const validMaterialIds = attachedRecs.map((r) => r.id).filter((id) => UUID_RE.test(id));
  const streamId = makeUuid();

  state.cupidMessages[p.id].push({ role: 'user', text: q, refs: refStr });
  const aiMsg = {
    role: 'ai',
    text: '',
    whisper: '',
    perspectives: [],
    citations: [],
    suggestions: [],
    safetyCategory: 'normal',
    crisis: null,
    _streamId: streamId,
  };
  state.cupidMessages[p.id].push(aiMsg);

  state.cupidAttachedIds.clear();
  closeMatDrawer();
  state.cupidThinking = true;
  renderCupidChat();

  const updateStreamTextInPlace = () => {
    const body = document.getElementById('cupidChatBody');
    if (!body) return false;
    const node = body.querySelector(`[data-cupid-stream-id="${streamId}"] .cupid-msg-text`);
    if (!node) return false;
    node.textContent = aiMsg.text;
    body.scrollTop = body.scrollHeight;
    return true;
  };

  try {
    const resp = await apiFetch(`/persons/${p.id}/chat/stream`, {
      method: 'POST',
      headers: { Accept: 'text/event-stream' },
      body: {
        message: q,
        referencedMaterialIds: validMaterialIds,
        clientMessageId: makeUuid(),
      },
    });
    if (!resp.ok || !resp.body) throw new Error(`HTTP ${resp.status}`);

    const reader = resp.body.getReader();
    const decoder = new TextDecoder('utf-8');
    let buffer = '';

    const handleBlock = (block) => {
      const lines = block.split(/\r?\n/);
      let evName = 'message';
      const dataLines = [];
      for (const ln of lines) {
        if (ln.startsWith('event:')) evName = ln.slice(6).trim();
        else if (ln.startsWith('data:')) dataLines.push(ln.slice(5).trim());
      }
      if (!dataLines.length) return;
      let payload = null;
      try { payload = JSON.parse(dataLines.join('\n')); } catch (_) { return; }

      if (evName === 'delta' && payload?.text) {
        aiMsg.text += payload.text;
        if (!updateStreamTextInPlace()) {
          renderCupidChat();
        }
      } else if (evName === 'citation' && payload?.materialId) {
        if (!aiMsg.citations.some((c) => c.materialId === payload.materialId)) {
          aiMsg.citations.push(payload);
        }
      } else if (evName === 'whisper' && payload?.text) {
        aiMsg.whisper = payload.text;
      } else if (evName === 'perspective' && p.tier === 'gold' && Array.isArray(payload?.items)) {
        aiMsg.perspectives = payload.items;
      } else if (evName === 'suggestion' && Array.isArray(payload?.items)) {
        aiMsg.suggestions = payload.items;
      } else if (evName === 'crisis' && payload) {
        aiMsg.safetyCategory = payload.safetyCategory || (String(payload.templateId || '').includes('violence') ? 'violence_victim' : 'crisis');
        aiMsg.crisis = normalizeCrisisCard(payload, aiMsg.safetyCategory, aiMsg.text);
        renderCupidChat();
      } else if (evName === 'done' && payload) {
        const doneCat = payload.safetyCategory || payload.safety_category || aiMsg.safetyCategory;
        if (doneCat) aiMsg.safetyCategory = doneCat;
        const doneCrisis = payload.crisisCard || payload.crisis_card || null;
        if (doneCrisis || doneCat === 'crisis' || doneCat === 'violence_victim') {
          aiMsg.crisis = normalizeCrisisCard(doneCrisis || aiMsg.crisis, doneCat, aiMsg.text);
        }
      }
    };

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let sep = buffer.indexOf('\n\n');
      while (sep !== -1) {
        const blk = buffer.slice(0, sep);
        buffer = buffer.slice(sep + 2);
        if (blk.trim()) handleBlock(blk);
        sep = buffer.indexOf('\n\n');
      }
    }
    if (buffer.trim()) handleBlock(buffer);
    if (!aiMsg.text && !aiMsg.crisis) {
      aiMsg.text = '丘比特刚刚收到了你的话，正在整理思路，再发一次试试吧。';
    }
  } catch (err) {
    aiMsg.text = aiMsg.text || `网络轻晃了一下（${err.message}），稍后再试。`;
  } finally {
    delete aiMsg._streamId;
    state.cupidThinking = false;
    renderCupidChat();
  }
}

/* ============================================================================
   8. LIQUID GLASS SHEETS (DOSSIER, DIRECTORY, CAPTURE, SETTINGS, LUNAR WHEEL)
   ============================================================================ */
function syncModalAriaState() {
  const crisisEl = document.getElementById('crisisModalOverlay');
  const stepUpEl = document.getElementById('stepUpOtpModal');
  const crisisOpen = Boolean(crisisEl?.classList.contains('is-open'));
  const stepUpOpen = Boolean(stepUpEl?.classList.contains('is-open'));
  if (crisisEl) crisisEl.setAttribute('aria-hidden', crisisOpen ? 'false' : 'true');
  if (stepUpEl) stepUpEl.setAttribute('aria-hidden', stepUpOpen ? 'false' : 'true');

  const modalOpen = Boolean(
    document.getElementById('authGateOverlay')?.classList.contains('is-open')
    || document.getElementById('lightboxOverlay')?.classList.contains('is-open')
    || document.getElementById('cupidFullscreen')?.classList.contains('is-open')
    || document.getElementById('voiceArcStage')?.classList.contains('is-open')
    || document.getElementById('sheetBackdrop')?.classList.contains('is-open')
    || crisisOpen
    || stepUpOpen
  );
  const layers = [
    document.querySelector('.top-bar'),
    document.getElementById('mainScroller'),
    document.getElementById('glebTriDock'),
  ];
  layers.forEach((el) => {
    if (!el) return;
    if (modalOpen) el.setAttribute('aria-hidden', 'true');
    else el.removeAttribute('aria-hidden');
  });
}

function openSheet(id) {
  closeAllSheets();
  closeSpotlight();
  state.sheetOpenedAt = Date.now();
  document.getElementById('sheetBackdrop').classList.add('is-open');
  document.getElementById(id).classList.add('is-open');
  syncModalAriaState();
}

function closeAllSheets() {
  document.getElementById('sheetBackdrop').classList.remove('is-open');
  document.querySelectorAll('.glass-sheet.is-open').forEach((s) => s.classList.remove('is-open'));
  if (state.capWaveRaf) { cancelAnimationFrame(state.capWaveRaf); state.capWaveRaf = null; }
  syncModalAriaState();
}

/* Sheet 1: 人物档案口袋 */
function openDossierSheet() {
  const p = currentPerson();
  if (!p) return;
  const isSilver = isSilverPerson(p);
  const dossierVeiled = isSilver && !state.shieldGlobalOpen && !state.dossierRevealedIds.has(p.id);
  document.getElementById('dossierSheetTitle').textContent = `${p.name} · 人物档案`;
  const body = document.getElementById('dossierSheetBody');
  const photoMats = isSilver ? [] : p.records.filter((r) => r.type === 'photo' && r.img);

  body.innerHTML = `
    <div class="s-card">
      <div class="s-label"><span>近况简报</span><span>${TIER_META[p.tier]?.full || ''}</span></div>
      ${dossierVeiled ? `
        <div class="fluted-veil-box is-veiled is-compact">
          <div class="fluted-raw-text">边界留痕已收起 · 银盾档案默认遮蔽</div>
          <div class="fluted-glass-overlay">
            <span style="font-size:12px;color:#243445;font-weight:500;">边界留痕已收起 · 轻触展开档案</span>
            <button class="fluted-unveil-btn" id="btnDossierUnveilBrief" type="button">查看原文</button>
          </div>
        </div>
      ` : `
        <div style="font-family:var(--font-serif);font-size:14px;line-height:1.68;">${escapeHtml(p.shortMemo || p.contextSub || `已为「${p.name}」建立独立加密关系档案。`)}</div>
      `}
      <button class="s-btn-primary" id="btnDossierToCupid" type="button" style="width:fit-content;height:34px;font-size:12.5px;">让丘比特帮我准备 →</button>
    </div>

    ${!isSilver ? `
      <div class="s-card">
        <div class="s-label">
          <span>背景摄影相纸</span>
          <button class="s-pill is-active" id="btnDossierUploadBg" type="button" style="height:24px;font-size:11px;">＋ 上传照片</button>
        </div>
        ${photoMats.length ? `
          <div class="bg-picker-strip">
            ${photoMats.map((ph) => `
              <button class="bg-pick-btn ${ph.id === p.activeHeroMaterialId ? 'is-active' : ''}" data-bg-mat-id="${escapeHtml(ph.id)}" type="button">
                <img src="${escapeHtml(sanitizeImageUrl(ph.img))}" alt="${escapeHtml(ph.scene_label || ph.tag)}" />
                <span>${escapeHtml((ph.scene_label || ph.tag || '相片').slice(0, 8))}</span>
              </button>
            `).join('')}
          </div>
        ` : `<div style="font-size:12px;opacity:0.7;">上传一张人物摄影或生活留影，心络将实时提取真原图琉璃色域。</div>`}
      </div>
    ` : `
      <div class="s-card">
        <div class="s-label">
          <span>银箭零照片隐私护盾</span>
          <button class="s-pill ${dossierVeiled ? '' : 'is-active'}" id="btnToggleDossierVeil" type="button" style="height:24px;font-size:11px;">${dossierVeiled ? '临时查看档案' : '收起档案留痕'}</button>
        </div>
        <div style="font-size:12.5px;line-height:1.6;opacity:0.82;">银箭人物不设背景摄影、不渲染彩墨流光，所有边界留痕与玉签默认由长虹玻璃幕布收起。</div>
      </div>
    `}

    <div class="s-card">
      <div class="s-label">
        <span>记挂的日子 · 农历/公历双历</span>
        <button class="s-pill" id="btnDossierAddDate" type="button" style="height:24px;font-size:11px;">＋ 核对农历</button>
      </div>
      ${p.care_days.length ? p.care_days.map((cd) => `
        <div style="display:flex;flex-direction:column;gap:8px;padding:10px;border-radius:13px;background:rgba(255,255,255,0.06);border:0.75px solid rgba(255,255,255,0.12);">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
            <div>
              <div style="font-size:13.5px;font-weight:600;">${escapeHtml(dossierVeiled ? '边界提醒（已收起）' : cd.title)}</div>
              <div style="font-size:11.5px;opacity:0.68;margin-top:2px;">${escapeHtml(cd.date_label)} · ${escapeHtml(cd.lunar_label)} · ${escapeHtml(cd.days_left)}</div>
            </div>
            <button class="s-pill ${cd.done ? 'is-active' : ''}" data-cd-done="${escapeHtml(cd.id)}" type="button">${cd.done ? '✓ 记完了' : '记完了'}</button>
          </div>
          <div class="s-pill-row">
            ${[['提前 7 天', [7, 1, 0]], ['提前 1 天', [1, 0]], ['当天', [0]]].map(([lbl, arr]) =>
              `<button class="s-pill ${cd.lead === lbl ? 'is-active' : ''}" data-cd-lead="${escapeHtml(cd.id)}" data-lead-arr="${arr.join(',')}" type="button">${lbl}</button>`
            ).join('')}
          </div>
        </div>
      `).join('') : `<div style="font-size:12.5px;opacity:0.66;">还没有记挂日程，点击右上角「核对农历」添入第一条。</div>`}
    </div>

    <div class="s-card">
      <div class="s-label"><span>记住的小事 · 实库玉签</span><span>${p.facts.length} 项</span></div>
      ${dossierVeiled ? `
        <div class="fluted-veil-box is-veiled is-compact">
          <div class="fluted-raw-text">边界玉签已收起</div>
          <div class="fluted-glass-overlay">
            <span style="font-size:12px;color:#243445;font-weight:500;">边界玉签已收起（共 ${p.facts.length} 项）</span>
            <button class="fluted-unveil-btn" id="btnDossierUnveilFacts" type="button">查看玉签</button>
          </div>
        </div>
      ` : p.facts.map((f, fi) => `
        <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;padding:7px 0;border-top:${fi ? '0.75px solid rgba(255,255,255,0.10)' : 'none'};">
          <div style="font-size:13px;line-height:1.5;opacity:${f.faded ? 0.42 : 0.94};text-decoration:${f.faded ? 'line-through' : 'none'};">
            <strong style="margin-right:6px;opacity:0.74;">${escapeHtml(f.kind)}</strong>${escapeHtml(f.text)}
          </div>
          <button class="s-pill" data-fact-toggle="${escapeHtml(f.id)}" type="button">${f.faded ? '恢复' : '淡忘'}</button>
        </div>
      `).join('')}
      <form id="addFactForm" style="display:flex;gap:8px;margin-top:6px;">
        <input class="spot-input" id="newFactInput" type="text" placeholder="添记一条小习惯或忌口…" style="flex:1;padding:7px 11px;border-radius:11px;background:rgba(255,255,255,0.08);border:0.75px solid rgba(255,255,255,0.16);" />
        <button class="s-pill is-active" type="submit">落墨</button>
      </form>
    </div>
  `;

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
  const btnDossierVeil = body.querySelector('#btnToggleDossierVeil');
  if (btnDossierVeil) btnDossierVeil.addEventListener('click', toggleDossierVeil);
  const btnUnveilBrief = body.querySelector('#btnDossierUnveilBrief');
  if (btnUnveilBrief) btnUnveilBrief.addEventListener('click', toggleDossierVeil);
  const btnUnveilFacts = body.querySelector('#btnDossierUnveilFacts');
  if (btnUnveilFacts) btnUnveilFacts.addEventListener('click', toggleDossierVeil);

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
  body.querySelectorAll('[data-bg-mat-id]').forEach((b) => b.addEventListener('click', () => {
    promoteMaterialToBackground(p, b.dataset.bgMatId);
  }));
  body.querySelector('#btnDossierAddDate').addEventListener('click', () => openDateWheelSheet(null));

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

  body.querySelectorAll('[data-fact-toggle]').forEach((b) => b.addEventListener('click', async () => {
    const f = p.facts.find((x) => x.id === b.dataset.factToggle);
    if (!f) return;
    const nextStatus = f.faded ? 'confirmed' : 'rejected';
    try {
      await apiJson(`/facts/${f.id}`, {
        method: 'PATCH',
        headers: { 'If-Match': `"${f.version}"` },
        body: { status: nextStatus },
      });
      await refreshBootstrap({ keepPersonId: true });
      openDossierSheet();
      showToast(nextStatus === 'rejected' ? '已淡忘此条玉签' : '已恢复玉签');
    } catch (err) { showToast(err.message || '更新玉签失败'); }
  }));

  body.querySelector('#addFactForm').addEventListener('submit', async (e) => {
    e.preventDefault();
    const inp = body.querySelector('#newFactInput');
    const txt = (inp.value || '').trim();
    if (!txt) return;
    try {
      await apiJson(`/persons/${p.id}/facts`, {
        method: 'POST',
        body: { type: 'preference', polarity: 'positive', content: txt },
      });
      await refreshBootstrap({ keepPersonId: true });
      openDossierSheet();
      showToast('✦ 已加密落墨至人物玉签');
    } catch (err) { showToast(err.message || '添加玉签失败'); }
  });

  openSheet('dossierSheet');
}

/* Sheet 2: 人物名册与记繁琐 + 72h 冷静区 + 新添人物 */
function openDirectorySheet(focusNew = false) {
  if (focusNew) state.showNewPersonForm = true;
  renderDirectorySheet();
  openSheet('directorySheet');
}

function renderDirectorySheet() {
  const body = document.getElementById('directorySheetBody');
  const list = state.people.filter((p) => state.dirFilter === 'all' || p.tier === state.dirFilter);
  const coolingItems = state.inboxItems.filter((it) => it.kind === 'venting_hold');
  const pendingItems = state.inboxItems.filter((it) => it.kind !== 'venting_hold');

  body.innerHTML = `
    ${state.showNewPersonForm ? `
      <form class="s-card" id="newPersonForm">
        <div class="s-label"><span>新添一页手帐人物</span><button type="button" id="btnCancelNewP" style="opacity:0.7;">收起</button></div>
        <input class="s-field-input" id="newPName" type="text" placeholder="姓名（例如：妈妈 / 表姨 / 张学长）" required />
        <input class="s-field-input" id="newPRole" type="text" placeholder="关系身份（选填，如：母亲 / 伴侣 / 项目同事）" />
        <input class="s-field-input" id="newPMemo" type="text" placeholder="一句初印象或小习惯（选填）" />
        <div class="s-pill-row" id="newPTierRow">
          <button class="s-pill is-active" data-new-tier="gold" type="button">金箭 · 记爱</button>
          <button class="s-pill" data-new-tier="crystal" type="button">水晶箭 · 记繁琐</button>
          <button class="s-pill" data-new-tier="silver" type="button">银箭 · 记恨</button>
        </div>
        <button class="s-btn-primary" type="submit">添入名册并建页</button>
      </form>
    ` : ''}

    <div class="s-pill-row">
      <button class="s-pill ${state.dirFilter === 'all' ? 'is-active' : ''}" data-df="all" type="button">全部 (${state.people.length})</button>
      <button class="s-pill ${state.dirFilter === 'gold' ? 'is-active' : ''}" data-df="gold" type="button">金箭 (${state.people.filter((x) => x.tier === 'gold').length})</button>
      <button class="s-pill ${state.dirFilter === 'crystal' ? 'is-active' : ''}" data-df="crystal" type="button">水晶箭 (${state.people.filter((x) => x.tier === 'crystal').length})</button>
      <button class="s-pill ${state.dirFilter === 'silver' ? 'is-active' : ''}" data-df="silver" type="button">银箭 (${state.people.filter((x) => x.tier === 'silver').length})</button>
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
                <span style="font-size:11px;opacity:0.68;">${escapeHtml(p.role)}</span>
              </div>
              <div style="font-size:11.5px;opacity:0.65;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:2px;">${escapeHtml(previewTxt)}</div>
            </span>
            <span style="font-size:11.5px;opacity:0.65;">${p.records.length} 页 ›</span>
          </button>
        `;
      }).join('')}
    </div>

    ${pendingItems.length ? pendingItems.map((it) => {
      const existingPerson = it.personId ? state.people.find((x) => x.id === it.personId) : null;
      const isFactConfirm =
        it.kind === 'fact_confirm'
        || it.kind === 'fact_conflict'
        || (Boolean(existingPerson) && it.kind !== 'new_person_confirm' && it.kind !== 'person_disambiguation');
      const candidates = Array.isArray(it.candidatePersons) ? it.candidatePersons : [];
      const isDisambig = it.kind === 'person_disambiguation' && candidates.length > 0;
      const labelTarget = it.personName || existingPerson?.name || it.mention || '新人物';

      if (isFactConfirm) {
        return `
          <div class="s-card">
            <div class="s-label"><span>待确认入档</span><span>${escapeHtml(labelTarget)}</span></div>
            <div style="font-size:13px;line-height:1.55;">${escapeHtml(it.summary || '')}</div>
            <div class="s-pill-row">
              <button class="s-pill is-active" data-inbox-confirm="${escapeHtml(it.id)}" data-inbox-person-id="${escapeHtml(it.personId || '')}" data-inbox-name="${escapeHtml(labelTarget)}" type="button">确认入档</button>
              <button class="s-pill" data-inbox-discard="${escapeHtml(it.id)}" type="button">暂不归档</button>
            </div>
          </div>
        `;
      }

      if (isDisambig) {
        return `
          <div class="s-card">
            <div class="s-label"><span>待确认归属</span><span>${escapeHtml(it.mention || labelTarget)}</span></div>
            <div style="font-size:13px;line-height:1.55;">${escapeHtml(it.summary || '')}</div>
            <div class="s-pill-row">
              ${candidates.slice(0, 3).map((cand) => `
                <button class="s-pill is-active" data-inbox-assign="${escapeHtml(it.id)}" data-target-pid="${escapeHtml(cand.personId)}" data-target-name="${escapeHtml(cand.displayName || '人物')}" type="button">归属「${escapeHtml(cand.displayName || '人物')}」</button>
              `).join('')}
              <button class="s-pill" data-inbox-create="${escapeHtml(it.id)}" data-inbox-name="${escapeHtml(it.mention || '新人物')}" type="button">新建人物并归档</button>
              <button class="s-pill" data-inbox-discard="${escapeHtml(it.id)}" type="button">暂不归档</button>
            </div>
          </div>
        `;
      }

      return `
        <div class="s-card">
          <div class="s-label"><span>待确认归属</span><span>${escapeHtml(it.mention || '新人物')}</span></div>
          <div style="font-size:13px;line-height:1.55;">${escapeHtml(it.summary || '')}</div>
          <div class="s-pill-row">
            <button class="s-pill is-active" data-inbox-create="${escapeHtml(it.id)}" data-inbox-name="${escapeHtml(it.mention || '新人物')}" type="button">新建人物并归档</button>
            <button class="s-pill" data-inbox-discard="${escapeHtml(it.id)}" type="button">暂不归档</button>
          </div>
        </div>
      `;
    }).join('') : ''}

    <div class="s-card">
      <div class="s-label"><span>72h 冷静区 · 金箭关系保护</span><span>${coolingItems.length} 条</span></div>
      ${coolingItems.length ? coolingItems.map((cz) => `
        <div style="font-size:12.5px;line-height:1.58;opacity:0.86;">
          <div style="font-size:11px;opacity:0.65;margin-bottom:3px;">${escapeHtml(cz.personName || '金箭保护')} · 72h 情绪缓冲</div>
          <div>${escapeHtml(cz.summary || '')}</div>
          <div class="s-pill-row" style="margin-top:8px;">
            <button class="s-pill" data-inbox-discard="${escapeHtml(cz.id)}" type="button">释怀淡忘</button>
            <button class="s-pill" data-inbox-keep="${escapeHtml(cz.id)}" type="button">仍写入手帐</button>
          </div>
        </div>
      `).join('') : `<div style="font-size:12.5px;opacity:0.65;">当前无情绪气话暂存，你的关系档案保持温润清澈。</div>`}
    </div>
  `;

  body.querySelectorAll('[data-df]').forEach((b) => b.addEventListener('click', () => { state.dirFilter = b.dataset.df; renderDirectorySheet(); }));
  body.querySelectorAll('[data-pick-person]').forEach((b) => b.addEventListener('click', () => { selectPerson(b.dataset.pickPerson); closeAllSheets(); }));
  body.querySelectorAll('[data-inbox-discard]').forEach((b) => b.addEventListener('click', async () => {
    try {
      await apiJson(`/inbox/${b.dataset.inboxDiscard}:resolve`, { method: 'POST', body: { action: 'discard' } });
      await refreshBootstrap({ keepPersonId: true });
      renderDirectorySheet();
      showToast('已释怀移除');
    } catch (err) { showToast(err.message || '操作失败'); }
  }));
  body.querySelectorAll('[data-inbox-keep]').forEach((b) => b.addEventListener('click', async () => {
    try {
      await apiJson(`/inbox/${b.dataset.inboxKeep}:resolve`, { method: 'POST', body: { action: 'keep_as_note' } });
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
      await refreshBootstrap({ keepPersonId: true });
      renderDirectorySheet();
      showToast(`已归属至「${b.dataset.targetName || '人物档案'}」`);
    } catch (err) { showToast(err.message || '归属失败'); }
  }));
  body.querySelectorAll('[data-inbox-create]').forEach((b) => b.addEventListener('click', async () => {
    try {
      await apiJson(`/inbox/${b.dataset.inboxCreate}:resolve`, {
        method: 'POST',
        body: { action: 'create_person', displayName: b.dataset.inboxName, tier: 'crystal' },
      });
      await refreshBootstrap({ keepPersonId: false });
      renderDirectorySheet();
      showToast(`已为「${b.dataset.inboxName}」建页并归档`);
    } catch (err) { showToast(err.message || '建页失败'); }
  }));

  const form = body.querySelector('#newPersonForm');
  if (form) {
    let chosenTier = 'gold';
    form.querySelector('#btnCancelNewP').addEventListener('click', () => { state.showNewPersonForm = false; renderDirectorySheet(); });
    form.querySelectorAll('[data-new-tier]').forEach((tb) => tb.addEventListener('click', () => {
      chosenTier = tb.dataset.newTier;
      form.querySelectorAll('[data-new-tier]').forEach((x) => x.classList.toggle('is-active', x === tb));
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
}

/* Sheet 3: 轻声记一笔 (Voice / WeChat Chat / Photo Upload / Care Reminder) */
function startCaptureWave() {
  if (state.capWaveRaf) {
    cancelAnimationFrame(state.capWaveRaf);
    state.capWaveRaf = null;
  }
  const cv = document.getElementById('capWaveCv');
  if (!cv) return;
  const ctx = cv.getContext('2d');
  const warm = getComputedStyle(document.documentElement).getPropertyValue('--real-warm').trim() || '#E5BC8B';
  const p = currentPerson();
  const isLight = !p || p.tier === 'silver' || !p.mainPhotoUrl;
  let phase = 0;
  let lastTs = 0;
  const draw = (ts = 0) => {
    if (!lastTs || ts - lastTs >= 50) {
      lastTs = ts;
      const W = cv.width, H = cv.height;
      ctx.clearRect(0, 0, W, H);
      const bars = 46, gap = W / bars;
      for (let i = 0; i < bars; i++) {
        const amp = 0.25 + 0.65 * Math.abs(Math.sin(phase + i * 0.34) * Math.cos(phase * 0.5 + i * 0.17));
        const bh = Math.max(5, amp * (H - 12));
        ctx.fillStyle = i % 4 === 0 ? warm : (isLight ? 'rgba(32,52,74,0.28)' : 'rgba(255,250,242,0.38)');
        ctx.beginPath();
        ctx.roundRect(i * gap + 2, (H - bh) / 2, Math.max(3, gap - 5), bh, 3);
        ctx.fill();
      }
      phase += 0.14;
    }
    state.capWaveRaf = requestAnimationFrame(draw);
  };
  state.capWaveRaf = requestAnimationFrame(draw);
}

function updateCapturePreview() {
  const p = currentPerson();
  if (!p) return;
  const txt = (document.getElementById('capTextarea').value || '').trim();
  const hits = state.people.filter((x) => txt && txt.includes(x.name));
  const pv = document.getElementById('capAiRoutePreview');
  const drop = document.getElementById('capPhotoDrop');
  drop.classList.toggle('is-show', state.capMode === 'photo');

  const modeLbl =
    state.capMode === 'voice' ? '语音声囊'
      : state.capMode === 'wechat' ? '微信拆解单卡'
        : state.capMode === 'photo' ? '相片留影卡'
          : '记挂提醒';
  if (state.capMode !== 'photo' && hits.length >= 2) {
    pv.textContent = `多人自动拆入 → 「${hits.map((h) => h.name).join('」+「')}」`;
  } else {
    const t = hits[0] || p;
    pv.textContent = t.tier === 'silver' ? `智能路由 →「${t.name}」· 银箭长虹玻璃留痕` : `智能拆解 →「${t.name}」· 自动生成${modeLbl}`;
  }
}

function openCaptureSheet() {
  const p = currentPerson();
  if (!p) return;
  document.getElementById('capSheetTitle').textContent = `随口记一笔 · ${p.name}`;
  document.getElementById('btnCapSaveDirect').textContent = `存入「${p.name}」`;
  updateCapturePreview();
  openSheet('captureSheet');
  startCaptureWave();
}

async function commitSmartCapture(text, autoMulti, options = {}) {
  const p = currentPerson();
  if (!p) return false;
  const raw = (text || '').trim();
  const fileInput = document.getElementById('capPhotoFile');
  const chosenFile = state.capNativePhotoFile || (fileInput && fileInput.files && fileInput.files[0]);

  if (state.capMode === 'photo' && !options.fromVoiceArc) {
    if (!chosenFile) {
      showToast('请先挑选一张照片');
      return false;
    }
    const fd = new FormData();
    fd.append('photo', chosenFile);
    fd.append('kind', 'photo');
    fd.append('title', raw.slice(0, 18) || '生活留影');
    fd.append('body', raw || '随手拍下的一帧生活瞬间。');
    fd.append('cardMeta', JSON.stringify({ sceneLabel: raw.slice(0, 14) || '生活留影' }));
    try {
      await apiJson(`/persons/${p.id}/materials`, { method: 'POST', body: fd });
      state.capNativePhotoFile = null;
      if (fileInput) fileInput.value = '';
      document.getElementById('capPhotoName').textContent = '选择一张生活或人像照片（自动剥离 EXIF 并提取色域）';
      document.getElementById('capTextarea').value = '';
      closeAllSheets();
      await refreshBootstrap({ keepPersonId: true });
      showToast('✦ 已剥离 EXIF 并加密归档相片卡');
      return true;
    } catch (err) {
      showToast(err.message || '相片上传失败');
      return false;
    }
  }

  const audioBlob = options.audioBlob || null;
  const hasAudioBlob = Boolean(audioBlob && audioBlob.size > 64);

  if (!raw && !hasAudioBlob) {
    showToast('先说一句或键入内容后再存入');
    return false;
  }

  if (state.capMode === 'care' && !options.fromVoiceArc) {
    try {
      if (isNativeIos() && hasNativeChannel('mwNativeUI')) {
        requestNativeNotificationPermission().catch(() => {});
      }
      const targetDate = new Date(Date.now() + 86400000 * 3).toISOString().slice(0, 10);
      await apiJson('/reminders', {
        method: 'POST',
        body: {
          personId: p.id,
          title: raw.slice(0, 120),
          rule: 'once',
          isLunar: false,
          onceDate: targetDate,
          leadDays: [1, 0],
        },
      });
      await apiJson(`/persons/${p.id}/materials`, {
        method: 'POST',
        body: { kind: 'note', title: '记挂待办', body: raw },
      });
      document.getElementById('capTextarea').value = '';
      closeAllSheets();
      await refreshBootstrap({ keepPersonId: true });
      showToast(`✦ 已写入「${p.name}」近期记挂提醒带`);
      return true;
    } catch (err) {
      showToast(err.message || '创建记挂失败');
      return false;
    }
  }

  const routeMode = autoMulti ? 'global' : 'current';
  const speechSessionId = options.speechSessionId || null;

  try {
    let res = null;
    if (hasAudioBlob) {
      const fd = new FormData();
      const fname = options.audioFilename || (String(audioBlob.type || '').includes('mp4') ? 'voice.m4a' : 'voice.webm');
      fd.append('audio', audioBlob, fname);
      fd.append('source', 'voice');
      fd.append('routeMode', routeMode);
      fd.append('activePersonId', p.id);
      fd.append('keepOriginalMedia', 'true');
      if (raw) fd.append('text', raw);
      try {
        res = await apiJson('/captures?sync=true', { method: 'POST', body: fd });
      } catch (audioErr) {
        if (!raw) throw audioErr;
        res = await apiJson('/captures?sync=true', {
          method: 'POST',
          body: {
            source: 'text',
            routeMode,
            activePersonId: p.id,
            text: raw,
          },
        });
      }
    } else {
      const source = !options.fromVoiceArc && state.capMode === 'wechat' ? 'chat' : 'text';
      res = await apiJson('/captures?sync=true', {
        method: 'POST',
        body: {
          source,
          routeMode,
          activePersonId: p.id,
          text: raw,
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
        refreshBootstrap({ keepPersonId: true }).catch(() => {});
      }, 250);
    } else {
      refreshBootstrap({ keepPersonId: true }).catch(() => {});
    }
    return true;
  } catch (err) {
    showToast(err.message || '归档失败');
    return false;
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

function showDispatchReceipt(captureResp) {
  const box = document.getElementById('dispatchReceipt');
  if (captureResp && captureResp.crisisCard) {
    openCrisisModal(captureResp.crisisCard, captureResp.safetyCategory || 'crisis');
    return;
  }
  const splits = (captureResp && Array.isArray(captureResp.splits)) ? captureResp.splits : [];
  if (!splits.length) {
    showToast('已记录入待整理收件箱');
    return;
  }
  const captureId = captureResp.captureId || captureResp.jobId;
  box.innerHTML = `
    <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:6px;">
      <strong style="font-size:13px;">✓ 已落墨拆入 ${splits.length} 条手帐</strong>
      ${captureId ? `<button class="s-pill" id="btnUndoDispatch" type="button" style="height:28px;min-width:68px;justify-content:center;font-size:11.5px;font-variant-numeric:tabular-nums;">撤销 5s</button>` : ''}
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
  box.classList.add('is-open');

  const undoBtn = box.querySelector('#btnUndoDispatch');
  clearInterval(box._undoIv);
  if (undoBtn && captureId) {
    const deadlineMs = captureResp.undoDeadline
      ? Date.parse(captureResp.undoDeadline)
      : Date.now() + 4800;
    const syncCountdown = () => {
      const remMs = deadlineMs - Date.now();
      if (remMs <= 0) {
        clearInterval(box._undoIv);
        undoBtn.disabled = true;
        undoBtn.textContent = '已入账';
        undoBtn.style.opacity = '0.48';
        return;
      }
      undoBtn.textContent = `撤销 ${Math.max(1, Math.ceil(remMs / 1000))}s`;
    };
    syncCountdown();
    box._undoIv = setInterval(syncCountdown, 400);
    let undoing = false;
    undoBtn.addEventListener('click', async () => {
      if (undoing) return;
      undoing = true;
      undoBtn.disabled = true;
      clearInterval(box._undoIv);
      try {
        await apiJson(`/captures/${captureId}:undo`, { method: 'POST', body: {} });
        box.classList.remove('is-open');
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
  box.querySelectorAll('[data-jump-person]').forEach((b) => b.addEventListener('click', () => {
    clearInterval(box._undoIv);
    box.classList.remove('is-open');
    selectPerson(b.dataset.jumpPerson);
  }));
  clearTimeout(box._t);
  box._t = setTimeout(() => {
    clearInterval(box._undoIv);
    box.classList.remove('is-open');
  }, 7500);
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
  if (va.mode === 'ios_native') {
    timerEl.textContent = `正在聆听 ${clock}`;
  } else if (va.mode === 'web_asr') {
    timerEl.textContent = `正在聆听 ${clock}`;
  } else if (va.mode === 'manual') {
    timerEl.textContent = `手动速记 · 可直接输入或粘贴 ${clock}`;
  } else {
    timerEl.textContent = `准备中 ${clock}`;
  }
  if (dotEl) {
    dotEl.classList.toggle('is-manual', va.mode === 'manual');
    const scale = va.mode === 'manual' || state.reduceMotion ? 1 : (1 + Math.min(0.6, va.rms * 0.6));
    dotEl.style.transform = `scale(${scale.toFixed(2)})`;
  }
  if (levelEl) {
    const pct = va.mode === 'manual' ? 10 : Math.max(8, Math.min(100, Math.round(10 + va.rms * 90)));
    levelEl.style.width = `${pct}%`;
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
    try { rec.onresult = null; rec.onerror = null; rec.onend = null; } catch (_) {}
    try { keepRecordedBlob ? rec.stop() : rec.abort(); } catch (_) {}
  }
  if (va.mediaRecorder) {
    const mr = va.mediaRecorder;
    va.mediaRecorder = null;
    try {
      if (mr.state !== 'inactive') mr.stop();
    } catch (_) {}
  }
  if (va.mediaStream) {
    try {
      va.mediaStream.getTracks().forEach((tr) => tr.stop());
    } catch (_) {}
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
    } catch (_) {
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
        try { return MediaRecorder.isTypeSupported(m); } catch (_) { return false; }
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
    }).catch(() => {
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
  const va = state.voiceArc;
  if (!ev || typeof ev !== 'object') return;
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
    const inp = document.getElementById('voiceArcInput');
    if (inp && text) inp.value = text;
    return;
  }
  if (ev.type === 'speech.final') {
    va.nativeAudioUrl = ev.audioUrl || null;
    va.nativeAudioMime = ev.audioMimeType || 'audio/mp4';
    va.nativeDurationMs = Number(ev.durationMs || 0);
    const finalTranscript = String(ev.transcript || '').trim();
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
        } catch (_) {}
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
          try { mr.stop(); } catch (_) { clearTimeout(t); resolve(); }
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

    if (res && res.ok) {
      try {
        const headers = state.preferences?.version ? { 'If-Match': `"${state.preferences.version}"` } : {};
        const updatedPrefs = await apiJson('/me/preferences', {
          method: 'PATCH',
          headers,
          body: { appLockEnabled: actualEnabled },
        });
        if (updatedPrefs) state.preferences = updatedPrefs;
      } catch (_) {}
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

/* Sheet 4: 设置 · 生物锁 · 真实 PIPL 数据主权导出 · 同意管理 · 账号注销 */
function openSettingsSheet() {
  const body = document.getElementById('settingsSheetBody');
  const email = state.session?.email || '当前加密会话';
  const nativeBio = isNativeIos() && hasNativeChannel('mwBiometrics');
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
      <div style="font-size:12.5px;opacity:0.78;">已登录：${escapeHtml(email)}</div>
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;">
        <div>
          <div id="faceIdTitle" style="font-size:13.5px;font-weight:600;">${escapeHtml(nativeBio ? `${state.biometrics.labelCn || '面容 ID'} 锁屏保护` : '面容 ID 锁屏保护')}</div>
          <div id="faceIdDesc" style="font-size:11.5px;opacity:0.68;margin-top:2px;">${nativeBio ? '正在读取系统锁屏状态…' : '浏览器端暂不支持系统面容 ID 锁屏，请在心络 iOS 客户端中开启'}</div>
        </div>
        <button class="s-pill" id="btnToggleFaceId" type="button" ${nativeBio ? '' : 'disabled aria-disabled="true"'}>${nativeBio ? (state.biometrics.enabled ? '已开启' : '已关闭') : '仅 iOS 客户端可用'}</button>
      </div>
      <div style="display:flex;gap:8px;margin-top:4px;">
        <button class="s-pill" id="btnSettingsLogout" type="button">退出当前账号</button>
      </div>
    </div>

    <div class="s-card">
      <div class="s-label"><span>隐私同意管理（《个保法》第 14/15 条）</span><span>可随时撤回</span></div>
      <div id="settingsConsentsList" style="display:flex;flex-direction:column;gap:4px;">
        <div style="font-size:12px;opacity:0.68;">正在读取你的隐私同意记录…</div>
      </div>
    </div>

    <div class="s-card">
      <div class="s-label"><span>数据主权（《个保法》第 45/47 条）</span><span>GB 45438-2025</span></div>
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;">
        <div>
          <div style="font-size:13px;font-weight:600;">导出全部加密手帐（.zip + SHA-256）</div>
          <div style="font-size:11.5px;opacity:0.68;">需通过邮箱二次验证，含原文、照片、玉签与同意记录</div>
        </div>
        <button class="s-pill is-active" id="btnExportData" type="button">实时导出</button>
      </div>
      <div id="exportResultLine" style="font-size:11.5px;opacity:0.74;word-break:break-all;"></div>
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
      <div id="deleteResultLine" style="font-size:11.5px;opacity:0.78;"></div>
    </div>

    <div class="s-card">
      <div class="s-label"><span>双层生命安全保护通道</span><span>随时守候</span></div>
      <div style="font-size:12px;line-height:1.62;opacity:0.80;">任何箭矢层级下，若识别到极端情绪或人身安全危机，立即固定提供 12356 / 400-161-9995 / 120 / 110 / 12338 求助通道与 12110 无声短信报警指引，永不诱导病态情感依赖。</div>
    </div>
  `;

  renderBiometricsSettingsRow(body);

  body.querySelectorAll('[data-set-light]').forEach((b) => b.addEventListener('click', () => {
    state.lighting = b.dataset.setLight;
    document.documentElement.setAttribute('data-lighting', state.lighting);
    syncNativeStatusBar();
    openSettingsSheet();
  }));
  body.querySelector('#btnToggleFaceId').addEventListener('click', () => handleBiometricsToggleClick(body));
  const lo = body.querySelector('#btnSettingsLogout');
  if (lo) {
    lo.addEventListener('click', async () => {
      try {
        await apiJson('/auth/logout', { method: 'POST', body: { refreshToken: state.session?.refreshToken } });
      } catch (_) {}
      await purgeAllNativeData();
      resetAllAccountState();
      openAuthGate();
    });
  }
  body.querySelector('#btnExportData').addEventListener('click', () => handleLivePiplExport(body.querySelector('#exportResultLine')));

  const delBtn = body.querySelector('#btnDeleteAccount');
  const delConfirmBox = body.querySelector('#deleteAccountConfirmBox');
  const delCancelBtn = body.querySelector('#btnCancelDeleteProceed');
  const delProceedBtn = body.querySelector('#btnConfirmDeleteProceed');
  const delStatusEl = body.querySelector('#deleteResultLine');
  if (delBtn && delConfirmBox) {
    delBtn.addEventListener('click', () => {
      delConfirmBox.hidden = false;
      delConfirmBox.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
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
  loadAndRenderConsents(body.querySelector('#settingsConsentsList'));
  if (nativeBio) {
    syncBiometricsFromNative().then(() => {
      if (document.getElementById('settingsSheet')?.classList.contains('is-open')) {
        renderBiometricsSettingsRow(body);
      }
    }).catch(() => {});
  }
}

async function handleLivePiplExport(statusEl) {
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
      throw new Error(`下载导出归档包失败（HTTP ${dlResp ? dlResp.status : 'network'}）`);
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
      const a = document.createElement('a');
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 5000);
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

  // Keep selected option scrolled into view within each scrollable wheel column
  requestAnimationFrame(() => {
    gridHost.querySelectorAll('.wheel-col').forEach((col) => {
      const sel = col.querySelector('.wheel-opt.is-sel');
      if (sel) {
        col.scrollTop = Math.max(0, sel.offsetTop - col.clientHeight / 2 + sel.clientHeight / 2);
      }
    });
  });
}

function openDateWheelSheet(draftRecId) {
  if (draftRecId !== undefined) state.wheelDraftRecId = draftRecId;
  const p = currentPerson();
  if (!p) return;
  const draft = state.wheelDraftRecId ? p.records.find((r) => r.id === state.wheelDraftRecId) : null;
  const body = document.getElementById('dateWheelBody');

  // Always start from a valid future default date (tomorrow) if stored solar date is in the past
  const tomorrow = getDefaultFutureSolarDate(1);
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

  body.innerHTML = `
    <div class="s-card">
      <div class="s-label"><span>记挂原话</span><span>${escapeHtml(draft?.lunar_label || '农历/公历双历')}</span></div>
      <div style="font-family:var(--font-serif);font-size:14px;line-height:1.62;">${escapeHtml(draft?.text || `为「${p.name}」核对一个需要提前提醒的温暖日子。`)}</div>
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

      <button class="s-btn-primary" id="btnConfirmWheel" type="button" style="margin-top:4px;">确认落墨并提前 1 天提醒</button>
    </div>
  `;

  const titleInput = body.querySelector('#wheelTitleInput');
  if (titleInput) {
    titleInput.value = state.wheelTitleDraft;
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

    const payload = {
      personId: p.id,
      title: title.slice(0, 240),
      rule: isYearly ? 'yearly' : 'once',
      isLunar,
      isLeapMonth: isLunar ? Boolean(state.wheelIsLeapMonth) : false,
      leadDays: state.wheelLeadDays,
    };

    if (isLunar) {
      payload.targetMonth = state.wheelLunarMonth;
      payload.targetDay = state.wheelLunarDay;
    } else if (isYearly) {
      payload.targetMonth = state.wheelMonth;
      payload.targetDay = state.wheelDay;
    } else {
      const maxD = daysInSolarMonth(state.wheelYear, state.wheelMonth);
      const safeDay = Math.min(state.wheelDay, maxD);
      payload.onceDate = `${state.wheelYear}-${String(state.wheelMonth).padStart(2, '0')}-${String(safeDay).padStart(2, '0')}`;
    }

    const confirmBtn = body.querySelector('#btnConfirmWheel');
    if (confirmBtn) confirmBtn.disabled = true;
    try {
      if (isNativeIos() && hasNativeChannel('mwNativeUI')) {
        requestNativeNotificationPermission().catch(() => {});
      }
      await apiJson('/reminders', {
        method: 'POST',
        body: payload,
      });
      const summaryTxt = getWheelSummaryLabel();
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
      showToast(err.message || '写入提醒失败');
    } finally {
      if (confirmBtn) confirmBtn.disabled = false;
    }
  });

  updateDateWheelPickerDom(body);
  openSheet('dateWheelSheet');
}

/* ============================================================================
   9. SPOTLIGHT ⌘K & APPLE PHOTOS DARKROOM LIGHTBOX
   ============================================================================ */
function openSpotlight() {
  closeAllSheets();
  document.getElementById('spotlightOverlay').classList.add('is-open');
  renderSpotlight();
  setTimeout(() => document.getElementById('spotInput').focus(), 40);
}
function closeSpotlight() {
  document.getElementById('spotlightOverlay').classList.remove('is-open');
  document.getElementById('spotInput').value = '';
}
function hlText(txt, q) {
  const safe = escapeHtml(txt || '');
  if (!q) return safe;
  const esc = q.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  return safe.replace(new RegExp(esc, 'gi'), (m) => `<mark class="spot-mark">${m}</mark>`);
}

function renderSpotlight() {
  const q = (document.getElementById('spotInput').value || '').trim();
  const ql = q.toLowerCase();
  const p = currentPerson();
  if (!p) return;
  const isSilver = isSilverPerson(p);
  const items = [];

  if (q) {
    state.people.filter((x) => x.id !== p.id && (x.name + x.role).toLowerCase().includes(ql)).forEach((o) => {
      items.push({ icon: '👤', title: `切换至「${o.name}」`, sub: o.role, go: () => { selectPerson(o.id); closeSpotlight(); } });
    });
  }
  if (state.spotFilter === 'all' || state.spotFilter === 'fact') {
    const factsVeiled = isSilver && isSilverPersonVeiled(p);
    (p.facts || []).forEach((f) => {
      if (!ql || (f.kind + f.text).toLowerCase().includes(ql)) {
        items.push({
          icon: factsVeiled ? '🛡' : '✦',
          title: factsVeiled ? '银盾边界玉签 · 已收起' : `${f.kind} · ${f.text}`,
          sub: factsVeiled ? '银盾边界留痕 · 轻触进入查看' : `${p.name} · 人物玉签`,
          go: () => { closeSpotlight(); openDossierSheet(); },
        });
      }
    });
  }
  p.records.forEach((r) => {
    const cat = r.type === 'shield-log' ? 'shield' : r.type;
    if (state.spotFilter !== 'all' && state.spotFilter !== cat) return;
    const body = r.caption || (r.segments && r.segments.join('')) || r.summary || r.text || '';
    const hay = `${r.card_title || ''} ${r.tag || ''} ${r.date || ''} ${body}`.toLowerCase();
    if (!ql || hay.includes(ql)) {
      const veiled = isSilverRecordVeiled(p, r.id);
      const icon = veiled ? '🛡' : (r.type === 'voice' ? '🎙' : r.type === 'photo' ? '🖼' : r.type === 'chat' ? '💬' : r.type === 'shield-log' ? '🛡' : r.type === 'draft' ? '✎' : '✦');
      items.push({
        icon,
        title: veiled ? `边界留痕已收起 · ${r.date || ''}` : (r.card_title || r.tag || r.date),
        sub: veiled ? '银盾边界留痕 · 轻触进入查看' : `${r.date} · ${body.slice(0, 40)}`,
        go: () => {
          closeSpotlight();
          if (!isSilver && r.type === 'photo' && r.img) openLightboxById(r.id);
          else jumpToRecord(r.id);
        },
      });
    }
  });

  const box = document.getElementById('spotResults');
  if (!items.length) {
    box.innerHTML = `<div style="padding:16px;text-align:center;font-size:12.5px;opacity:0.62;">未找到含「${escapeHtml(q)}」的记忆</div>`;
    return;
  }
  box.innerHTML = items.slice(0, 8).map((it, i) => `
    <button class="spot-item" data-sp-i="${i}" type="button">
      <span style="width:26px;height:26px;border-radius:8px;background:rgba(255,255,255,0.12);display:inline-flex;align-items:center;justify-content:center;font-size:12px;flex-shrink:0;">${it.icon}</span>
      <span style="flex:1;min-width:0;">
        <div style="font-size:13px;font-weight:500;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${hlText(it.title, q)}</div>
        <div style="font-size:11.5px;opacity:0.68;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${hlText(it.sub, q)}</div>
      </span>
      <span style="opacity:0.45;font-size:12px;">↗</span>
    </button>
  `).join('');
  box.querySelectorAll('[data-sp-i]').forEach((b) => b.addEventListener('click', () => items[Number(b.dataset.spI)].go()));
}

function openLightboxById(recId) {
  const p = currentPerson();
  if (!p || isSilverPerson(p)) return;
  const photos = p.records.filter((r) => r.type === 'photo' && r.img);
  if (!photos.length) return;
  state.lbPhotos = photos;
  state.lbIndex = Math.max(0, photos.findIndex((x) => x.id === recId));
  renderLightbox();
  document.getElementById('lightboxOverlay').classList.add('is-open');
  syncModalAriaState();
  syncNativeStatusBar();
}

function closeLightbox() {
  const lb = document.getElementById('lightboxOverlay');
  if (lb) lb.classList.remove('is-open');
  syncModalAriaState();
  syncNativeStatusBar();
}

function renderLightbox() {
  const rec = state.lbPhotos[state.lbIndex];
  const p = currentPerson();
  if (!rec || !p) return;
  document.getElementById('lbCounter').textContent = `${String(state.lbIndex + 1).padStart(2, '0')} / ${String(state.lbPhotos.length).padStart(2, '0')} · ${rec.date} · ${rec.tag}`;
  const pal = (rec.palette || ['#D8C2A0', '#8B7D6B', '#463D34']).slice(0, 3);
  const pigEl = document.getElementById('lbPigments');
  if (pigEl) {
    pigEl.textContent = '';
    pal.forEach((c) => {
      const dot = document.createElement('i');
      dot.style.width = '7px';
      dot.style.height = '7px';
      dot.style.borderRadius = '50%';
      dot.style.display = 'block';
      dot.style.backgroundColor = sanitizeCssColor(c);
      pigEl.appendChild(dot);
    });
  }
  document.getElementById('lbMainImg').src = sanitizeImageUrl(rec.img);
  document.getElementById('lbCaption').textContent = rec.caption || '';
  document.getElementById('btnLbFav').textContent = rec.fav ? '★ 已珍藏' : '☆ 珍藏';
  document.getElementById('btnLbSetBg').textContent = p.activeHeroMaterialId === rec.id ? '✓ 已作背景' : '✦ 映作背景';
  const th = document.getElementById('lbThumbs');
  th.innerHTML = state.lbPhotos.map((ph, i) => `<button class="lb-thumb-btn ${i === state.lbIndex ? 'is-active' : ''}" data-lbi="${i}" type="button"><img src="${escapeHtml(sanitizeImageUrl(ph.img))}" alt="" /></button>`).join('');
  th.querySelectorAll('[data-lbi]').forEach((b) => b.addEventListener('click', () => { state.lbIndex = Number(b.dataset.lbi); renderLightbox(); }));
}

/* ============================================================================
   10. 1-CLICK LIVE SEEDING INTO POSTGRESQL (8 AUTHENTIC EVERYDAY PERSONAS)
   ============================================================================ */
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
    lbl.textContent = '正在载入示范手帐清单…';
    const bundleResp = await fetch('/assets/v16/seed_bundle.json');
    const bundle = await bundleResp.json();
    const personas = bundle.personas || [];

    for (let i = 0; i < personas.length; i++) {
      const src = personas[i];
      const pct = Math.round(((i + 0.2) / personas.length) * 100);
      fill.style.width = `${pct}%`;
      lbl.textContent = `正在加密写入「${src.name}」(${i + 1}/${personas.length})…`;

      const heroPrint = (src.stage_prints || []).find((pr) => pr.slug === src.hero_key) || (src.stage_prints && src.stage_prints[0]) || null;
      const personDto = await apiJson('/persons', {
        method: 'POST',
        body: {
          nameCn: src.name,
          roleTag: (src.role || '').split('·').pop().trim() || '手帐人物',
          contextSub: (src.stage_cue || '').slice(0, 120),
          shortMemo: (src.persona_description?.summary || '').slice(0, 240),
          traits: (src.persona_description?.facts || []).slice(0, 4).map((f) => String(f.text || '').slice(0, 180)),
          tier: src.tier || 'gold',
          visualTokens: {
            faceZone: heroPrint?.faceZone || 'center',
            deskFocus: heroPrint?.deskFocus || '54% 24%',
            phoneFocus: heroPrint?.phoneFocus || '54% 24%',
            cupidPromptsCsv: (src.cupid?.prompts || []).join('|').slice(0, 240),
          },
        },
      });
      const pid = personDto.id;

      // Upload authentic hero portrait photo (strictly skipped on Silver Shield!)
      if (src.tier !== 'silver' && src.hero_key) {
        const imgResp = await fetch(`/assets/v16/${src.hero_key}.webp`);
        if (imgResp.ok) {
          const blob = await imgResp.blob();
          const fd = new FormData();
          fd.append('file', blob, `${src.hero_key}.webp`);
          const afterUpload = await apiJson(`/persons/${pid}/photos/main`, { method: 'POST', body: fd });
          // Preserve curated portrait framing alongside server-extracted pigments
          if (heroPrint && afterUpload) {
            const mergedTokens = {
              ...(afterUpload.visualTokens || {}),
              faceZone: heroPrint.faceZone || afterUpload.visualTokens?.faceZone || 'center',
              deskFocus: heroPrint.deskFocus || afterUpload.visualTokens?.deskFocus || '54% 24%',
              phoneFocus: heroPrint.phoneFocus || afterUpload.visualTokens?.phoneFocus || '54% 24%',
            };
            // Keep only scalar tokens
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
        }
      }

      // Seed facts
      for (const f of (src.persona_description?.facts || []).slice(0, 4)) {
        const mapped = LABEL_TO_FACT_TYPE[f.kind] || { type: 'preference', polarity: 'positive' };
        await apiJson(`/persons/${pid}/facts`, {
          method: 'POST',
          body: { type: mapped.type, polarity: mapped.polarity, content: f.text },
        });
      }

      // Seed voice memos
      for (const v of (src.voice_memos || [])) {
        await apiJson(`/persons/${pid}/materials`, {
          method: 'POST',
          body: {
            kind: 'voice',
            title: v.card_title || v.tag || '语音速记',
            body: (v.segments || []).join(''),
            isFavorite: Boolean(v.fav),
            cardMeta: {
              dateLabel: v.date,
              timeLabel: v.time || '',
              tag: v.tag || '语音速记',
              duration: v.duration || 16,
              segments: v.segments || [],
              ring: v.ring || 1,
              angle: v.angle || 54,
            },
          },
        });
      }

      // Seed decomposed WeChat chats
      for (const c of (src.chat_records || [])) {
        const msgs = (c.messages || []).slice(0, 4).map((m) => ({
          from: m.sender || m.from || src.name,
          sender: m.is_target === false || m.sender === '我' ? 'me' : 'them',
          text: m.text,
        }));
        await apiJson(`/persons/${pid}/materials`, {
          method: 'POST',
          body: {
            kind: 'chat',
            title: c.card_title || c.tag || '微信片段',
            body: c.distilled || c.summary || msgs.map((m) => `${m.from}：${m.text}`).join('\n'),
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
            },
          },
        });
      }

      // Seed real photo cards (up to 3 per person for crisp speed & rich gallery)
      if (src.tier !== 'silver') {
        for (const ph of (src.photo_records || []).slice(0, 3)) {
          const prResp = await fetch(`/assets/v16/${ph.media_slug}.webp`);
          if (!prResp.ok) continue;
          const pBlob = await prResp.blob();
          const fd = new FormData();
          fd.append('photo', pBlob, `${ph.media_slug}.webp`);
          fd.append('kind', 'photo');
          fd.append('title', ph.tag || '生活留影');
          fd.append('body', ph.caption || '');
          fd.append('isFavorite', ph.fav ? 'true' : 'false');
          fd.append('cardMeta', JSON.stringify({
            dateLabel: ph.date,
            timeLabel: ph.time || '',
            tag: ph.tag || '相片',
            sceneLabel: ph.scene_label || ph.tag || '',
            palette: ph.palette || [],
            ring: ph.ring || 1,
            angle: ph.angle || 132,
          }));
          await apiJson(`/persons/${pid}/materials`, { method: 'POST', body: fd });
        }
      }

      // Seed silver shield logs
      for (const sl of (src.shield_logs || [])) {
        await apiJson(`/persons/${pid}/materials`, {
          method: 'POST',
          body: {
            kind: 'note',
            title: sl.tag || '边界留痕',
            body: sl.text || '',
            isFavorite: Boolean(sl.fav),
            cardMeta: { dateLabel: sl.date, timeLabel: sl.time || '', tag: sl.tag || '边界留痕', ring: sl.ring || 1, angle: sl.angle || 45 },
          },
        });
      }

      // Seed draft slip
      if (src.draft_slip) {
        const dr = src.draft_slip;
        await apiJson(`/persons/${pid}/materials`, {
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
        });
      }

      // Seed first care reminder
      const firstCare = (src.care_days && src.care_days[0]) || null;
      if (firstCare) {
        const soonDate = new Date(Date.now() + 86400000 * (4 + i)).toISOString().slice(0, 10);
        await apiJson('/reminders', {
          method: 'POST',
          body: { personId: pid, title: firstCare.title, rule: 'once', onceDate: soonDate, leadDays: [1, 0] },
        });
      }
    }

    fill.style.width = '100%';
    lbl.textContent = '✓ 全部 8 位示范人物已加密备妥，正在开启手帐…';
    await refreshBootstrap({ keepPersonId: false });
    showToast('✦ 已载入 8 位心络日常示范人物');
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
  saveSession(null);
  try { localStorage.removeItem(STORAGE_GUEST_EMAIL_KEY); } catch (_) {}
  state.people = [];
  state.personId = null;
  state.inboxItems = [];
  state.inboxCount = 0;
  state.scale = 'folio';
  state.dirFilter = 'all';
  state.showNewPersonForm = false;
  state.shieldGlobalOpen = false;
  state.unveiledIds.clear();
  state.dossierRevealedIds.clear();
  state.consents = [];
  state.selectedRingId = null;
  state.cupidMessages = {};
  state.cupidLoaded.clear();
  state.cupidAttachedIds.clear();
  state.cupidThinking = false;
  state.cupidTraceOpen = false;
  state.cupidPerspectiveOpen = false;
  state.capNativePhotoFile = null;
  state.pendingShortcutAction = null;
  state.pendingNotificationEvent = null;
  stopVoicePlayback({ resetProgress: true });
  state.voiceProgressById.clear();
  purgeAllNativeData().catch(() => {});
  state.lighting = 'daylight';
  document.documentElement.setAttribute('data-lighting', 'daylight');
  document.documentElement.setAttribute('data-tier', 'gold');
  document.documentElement.setAttribute('data-has-photo', 'false');
  closeAllSheets();
  closeCupid();
  closeVoiceArc({ clearDraft: true, skipCancelBridge: false });
  closeSpotlight();
  closeLightbox();
  closeCrisisModal();
  closeStepUpModal(null);
  const dr = document.getElementById('dispatchReceipt');
  if (dr) dr.classList.remove('is-open');
  const cap = document.getElementById('capTextarea');
  if (cap) cap.value = '';
  const voiceIn = document.getElementById('voiceArcInput');
  if (voiceIn) voiceIn.value = '';
  const spot = document.getElementById('spotInput');
  if (spot) spot.value = '';
  const cupidIn = document.getElementById('cupidChatInput');
  if (cupidIn) cupidIn.value = '';
  const feed = document.getElementById('feedViewport');
  if (feed) feed.innerHTML = '';
  const titleEl = document.getElementById('personNameTitle');
  if (titleEl) titleEl.textContent = '心络';
  const sealsEl = document.getElementById('dockSealsCluster');
  if (sealsEl) sealsEl.innerHTML = '';
  const bgImg = document.getElementById('backdropImg');
  if (bgImg) bgImg.removeAttribute('src');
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
      hint.textContent = '开发验证码已自动填入，勾选隐私同意后轻点登录即可';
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
  const code = (document.getElementById('authOtpInput').value || '').trim();
  if (!state.otpChallenge || !code) {
    await handleManualRequestOtp();
    return;
  }
  if (!ensureAuthConsentChecked()) return;
  hint.textContent = '正在校验并解密个人档案…';
  try {
    const verified = await apiJson('/auth/email/otp:verify', {
      method: 'POST',
      body: { challengeId: state.otpChallenge.challengeId, email: state.otpChallenge.email, code },
    });
    saveSession({
      userId: verified.userId,
      email: state.otpChallenge.email,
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
  });

  onNativeEvent('shortcut.action', (ev) => {
    handleNativeShortcutAction(ev.action || ev.shortcutType);
  });

  onNativeEvent('network.ready', () => {
    const now = Date.now();
    if (!state.session?.accessToken || now - state.lastNetSyncAt < 2500) return;
    state.lastNetSyncAt = now;
    refreshBootstrap({ keepPersonId: true }).catch(() => {});
  });

  onNativeEvent('notification.opened', (ev) => {
    handleNativeNotificationEvent(ev).catch(() => {});
  });
  onNativeEvent('notification.action', (ev) => {
    handleNativeNotificationEvent(ev).catch(() => {});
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

  // Respect system prefers-reduced-motion on Web as well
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
      }
    });
  } catch (_) {}

  // Wire all 7 iOS native bridge push event channels via native_bridge.mjs
  wireNativePushEvents();

  // Mobile Safari visualViewport keyboard fallback when outside native WKWebView
  if (window.visualViewport && !nativeIos) {
    const syncVv = () => {
      const kb = Math.max(0, Math.round(window.innerHeight - window.visualViewport.height - window.visualViewport.offsetTop));
      const kbPx = kb > 80 ? kb : 0;
      document.documentElement.style.setProperty('--mw-kb-inset', `${kbPx}px`);
      document.documentElement.classList.toggle('is-kb-open', kbPx > 0);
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

  // Auth Gate & PIPL Consent
  document.getElementById('btnQuickGuestLogin').addEventListener('click', handleQuickGuestLogin);
  document.getElementById('btnRequestOtp').addEventListener('click', handleManualRequestOtp);
  document.getElementById('authOtpForm').addEventListener('submit', handleManualVerifyOtp);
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
        inp.focus();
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

  // Masthead & Time Scales
  document.getElementById('btnOpenDossier').addEventListener('click', openDossierSheet);
  document.getElementById('btnCareRibbon').addEventListener('click', openDossierSheet);
  document.querySelectorAll('.scale-tab').forEach((t) => t.addEventListener('click', () => {
    if (state.scale !== t.dataset.scale) {
      stopVoicePlayback({ resetProgress: false });
    }
    state.scale = t.dataset.scale;
    renderFeed();
  }));
  document.getElementById('btnScaleRightAction').addEventListener('click', () => {
    const p = currentPerson();
    if (!p) return;
    if (isSilverPerson(p)) {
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
    openCaptureSheet();
  });

  // Split-Arc Voice Stage (Tap buttons + direct swipe-up / swipe-right / swipe-down gestures)
  const voiceStage = document.getElementById('voiceArcStage');
  const voiceArcInput = document.getElementById('voiceArcInput');
  if (voiceArcInput) {
    voiceArcInput.addEventListener('input', () => {
      state.voiceArc.userEdited = true;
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

  // Cupid Full-Screen Controls
  document.getElementById('btnCloseCupid').addEventListener('click', closeCupid);
  document.getElementById('btnToggleMatDrawer').addEventListener('click', openMatDrawer);
  document.getElementById('btnCupidPlusMat').addEventListener('click', openMatDrawer);
  document.getElementById('btnCloseMatDrawer').addEventListener('click', closeMatDrawer);
  document.getElementById('cupidMatScrim').addEventListener('click', closeMatDrawer);
  document.getElementById('cupidChatForm').addEventListener('submit', (e) => {
    e.preventDefault();
    const inp = document.getElementById('cupidChatInput');
    const q = inp.value;
    inp.value = '';
    sendCupidQuestion(q);
  });

  // Capture Sheet (with iOS native PHPicker photo bridge)
  document.querySelectorAll('[data-cap-mode]').forEach((b) => b.addEventListener('click', () => {
    state.capMode = b.dataset.capMode;
    document.querySelectorAll('[data-cap-mode]').forEach((x) => x.classList.toggle('is-active', x === b));
    updateCapturePreview();
  }));
  const capPhotoDrop = document.getElementById('capPhotoDrop');
  const capPhotoLabel = capPhotoDrop ? capPhotoDrop.querySelector('label') : null;
  if (capPhotoLabel) {
    capPhotoLabel.addEventListener('click', async (e) => {
      if (!isNativeIos() || !hasNativeChannel('mwNativeUI')) return;
      e.preventDefault();
      const p = currentPerson();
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
  document.getElementById('capTextarea').addEventListener('input', updateCapturePreview);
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

  // Spotlight
  document.getElementById('spotInput').addEventListener('input', renderSpotlight);
  document.getElementById('btnSpotClear').addEventListener('click', () => { document.getElementById('spotInput').value = ''; renderSpotlight(); });
  document.getElementById('btnSpotClose').addEventListener('click', closeSpotlight);
  document.querySelectorAll('[data-sfilter]').forEach((b) => b.addEventListener('click', () => {
    state.spotFilter = b.dataset.sfilter;
    document.querySelectorAll('[data-sfilter]').forEach((x) => x.classList.toggle('is-active', x === b));
    renderSpotlight();
  }));

  // Lightbox
  document.getElementById('btnLbClose').addEventListener('click', closeLightbox);
  document.getElementById('lightboxOverlay').addEventListener('click', (e) => {
    if (e.target === e.currentTarget) closeLightbox();
  });
  document.getElementById('btnLbPrev').addEventListener('click', () => { state.lbIndex = (state.lbIndex - 1 + state.lbPhotos.length) % state.lbPhotos.length; renderLightbox(); });
  document.getElementById('btnLbNext').addEventListener('click', () => { state.lbIndex = (state.lbIndex + 1) % state.lbPhotos.length; renderLightbox(); });
  document.getElementById('btnLbFav').addEventListener('click', () => {
    const r = state.lbPhotos[state.lbIndex];
    if (r) toggleMaterialFavorite(currentPerson(), r.id);
  });
  document.getElementById('btnLbSetBg').addEventListener('click', () => {
    const r = state.lbPhotos[state.lbIndex];
    if (r) promoteMaterialToBackground(currentPerson(), r.id);
  });

  // Keyboard shortcuts
  window.addEventListener('keydown', (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') { e.preventDefault(); openSpotlight(); }
    if (e.key === 'Escape') {
      if (state.stepUpState) {
        closeStepUpModal(null);
        return;
      }
      closeSpotlight();
      closeAllSheets();
      if (state.voiceArc.open) cancelVoiceArc();
      closeLightbox();
    }
  });
  window.addEventListener('resize', () => {
    syncSimChassisScale();
    syncChromaForPerson(currentPerson());
  });
}

async function boot() {
  wireEvents();
  animateOrbs();

  if (isNativeIos()) {
    notifyNativeReady();
    syncBiometricsFromNative().catch(() => {});
    syncNativeStatusBar();
  }

  try {
    if (state.session && state.session.accessToken) {
      try {
        await refreshBootstrap({ keepPersonId: false });
        closeAuthGate();
        return;
      } catch (_) {
        saveSession(null);
      }
    }
    openAuthGate();
  } finally {
    document.documentElement.classList.remove('mw-booting');
    syncNativeStatusBar();
  }
}

boot();
