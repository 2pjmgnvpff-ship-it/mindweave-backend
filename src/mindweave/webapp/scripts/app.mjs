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
  signInWithApple,
  startNativeSpeech,
  stopNativeSpeech,
  syncNativeReminders,
  triggerHaptic,
  withNativeAudioToken,
} from './native_bridge.mjs?v=26';
import {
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
} from './dom_safe.mjs?v=26';
import {
  STORAGE_FACEID_KEY,
  STORAGE_GUEST_EMAIL_KEY,
  STORAGE_LIGHTING_KEY,
  STORAGE_SESSION_KEY,
  STORAGE_SILVER_PIN_KEY,
  clearAccountCaches,
  clearAccountStorage,
  createSessionEpochController,
} from './state_epoch.mjs?v=26';
import {
  MONOGRAM_ROLE_PREFIX_RE,
  PHOTO_VISUAL_TOKEN_KEYS,
  assignCollisionFreeMonograms,
  attachImeEnterGuard,
  buildPinyinSearchTokens,
  computeBaseMonogram,
  isImeComposing,
  isSilverPerson,
  loadSilverPin,
  logDebugError,
  makeUuid,
  normalizeDedupText,
  saveSilverPin,
} from './modules/pinyin_and_text.mjs?v=26';
import {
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
} from './modules/dates_and_lunar.mjs?v=26';
import {
  inferUploadMime,
  serializeFormDataForIos,
  signedUrlCache,
  stabilizeSignedUrl,
} from './modules/ios_multipart.mjs?v=26';
import {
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
} from './modules/chroma_and_oklab.mjs?v=26';

const API_BASE = '/v1';
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function loadSavedLighting() {
  try {
    if (typeof localStorage === 'undefined') return 'daylight';
    const saved = localStorage.getItem(STORAGE_LIGHTING_KEY);
    if (saved === 'evening' || saved === 'daylight') return saved;
  } catch (err) {
    logDebugError('loadSavedLighting', err);
  }
  return 'daylight';
}

function loadSavedFaceIdLock() {
  try {
    if (typeof localStorage === 'undefined') return false;
    return localStorage.getItem(STORAGE_FACEID_KEY) === '1';
  } catch (err) {
    logDebugError('loadSavedFaceIdLock', err);
    return false;
  }
}

function readConfiguredSilverPin() {
  try {
    if (typeof localStorage === 'undefined') return '';
    const saved = localStorage.getItem(STORAGE_SILVER_PIN_KEY);
    if (saved && /^\d{4,6}$/.test(saved)) return saved;
  } catch (err) {
    logDebugError('readConfiguredSilverPin', err);
  }
  return '';
}

const INITIAL_LIGHTING = loadSavedLighting();
const INITIAL_CONFIGURED_SILVER_PIN = readConfiguredSilverPin();
if (typeof document !== 'undefined' && document.documentElement) {
  document.documentElement.setAttribute('data-lighting', INITIAL_LIGHTING);
}

const ARROW_PINS = {
  gold: '/assets/cupid/arrow_pin_gold.webp',
  crystal: '/assets/cupid/arrow_pin_crystal.webp',
  silver: '/assets/cupid/arrow_pin_silver.webp',
};

const TIER_META = {
  gold: { label: '金箭', full: '金箭 · 记爱' },
  crystal: { label: '水晶箭', full: '水晶箭 · 记友' },
  silver: { label: '银箭', full: '银箭 · 边界' },
};

const FACT_KIND_LABELS = {
  preference: '喜好',
  taboo: '忌口',
  date: '重要日子',
  wish: '心愿',
  promise: '约定',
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

const EDIT_FACT_CATEGORY_OPTIONS = [
  ...FACT_CATEGORY_OPTIONS,
  { key: 'event', label: '往事', type: 'event', polarity: 'neutral' },
  { key: 'wish', label: '心愿', type: 'wish', polarity: 'positive' },
  { key: 'date', label: '重要日子', type: 'date', polarity: 'neutral' },
  { key: 'promise', label: '约定', type: 'promise', polarity: 'positive' },
  { key: 'note', label: '小事', type: 'note', polarity: 'neutral' },
];

const TABOO_KEYWORD_RE = /(过敏|忌口|不吃|不能吃|不能碰|讨厌|避开|反感|别送|不喜欢|戒糖|戒冰|乳糖不耐|哮喘|忌|雷区|绝对不能)/;
const BOUNDARY_KEYWORD_RE = /(边界|底线|红线|绝不|别提|不要问|勿提|隐私|禁区)/;
const HABIT_KEYWORD_RE = /(习惯|每天|总是|通常|一般|睡前|早上|晚上|作息|喜欢先)/;
const RULE_KEYWORD_RE = /(心法|沟通|相处|哄|顺毛|策略|要点)/;

const NON_PERSON_DESCRIPTOR_RE = /^(?:.+的(?:主人|老板|司机|店员|客服|老师傅|小哥|大叔|阿姨|姑娘|男生|女生|朋友|同事|对象|室友|同学)|未知|未知人物|新人物|某人|对方|路人|店老板|服务员|外卖员|司机|主唱|朋友)$/u;

function isPhantomNonPersonDescriptor(rawName) {
  const s = String(rawName || '').trim();
  if (!s) return true;
  if (NON_PERSON_DESCRIPTOR_RE.test(s)) return true;
  if (s.length > 8 && s.includes('的')) return true;
  return false;
}

function isGenuinePrefOrTabooFact(f) {
  if (!f || f.faded) return false;
  return f.type === 'preference' || f.type === 'taboo';
}

function isGenuineTabooFact(f) {
  if (!f) return false;
  if (f.type === 'taboo') return true;
  if (f.type === 'preference') {
    const content = String(f.content || f.text || '');
    return f.polarity === 'negative' || TABOO_KEYWORD_RE.test(content);
  }
  return false;
}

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
  return EDIT_FACT_CATEGORY_OPTIONS.find((opt) => opt.key === key) || FACT_CATEGORY_OPTIONS[0];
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
  if (type === 'event' || type === 'wish' || type === 'date' || type === 'promise') {
    return type;
  }
  if (type === 'note') {
    return polarity === 'positive' ? 'rule' : 'note';
  }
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

const LEGACY_VOICE_CAPSULE_RE = /\u8bed\u97f3\u58f0\u56ca/g;
const LEGACY_JOURNAL_PERSON_RE = /\u624b\u5e10\u4eba\u7269/g;

function normalizeConsumerTag(rawTag, fallback = '') {
  const s = String(rawTag || '').replace(LEGACY_VOICE_CAPSULE_RE, '语音随记').trim();
  return s || fallback;
}

function normalizeConsumerRole(rawRole, fallback = '') {
  const s = String(rawRole || '').replace(LEGACY_JOURNAL_PERSON_RE, '朋友').trim();
  return s || fallback;
}

function cleanJournalBodyText(rawText) {
  const base = stripMachinePrefixes(rawText || '')
    .replace(LEGACY_VOICE_CAPSULE_RE, '语音随记')
    .replace(/([\u4e00-\u9fff])[ \t]*\b[Mm]e\b[ \t]*(?=[\u4e00-\u9fff])/g, '$1我')
    .replace(/([。！？!?])\s*[；;]+/g, '$1')
    .replace(/[；;]{2,}/g, '；')
    .trim();
  const trimmedFiller = base.replace(/^(?:那个|呃|唔)[，,、]\s*(?=.{8,})/u, '').trim();
  return trimmedFiller || base;
}

function cleanLivingPageArcText(rawArc) {
  return cleanJournalBodyText(rawArc || '')
    .replace(LEGACY_JOURNAL_PERSON_RE, '朋友')
    .replace(/（?如：([^：；（）]{1,24})：/g, '（例如$1，');
}

function parseMmSsToSeconds(rawDur, fallbackSec = 0) {
  if (typeof rawDur === 'number' && Number.isFinite(rawDur) && rawDur > 0) {
    return Math.max(1, Math.round(rawDur));
  }
  const s = String(rawDur || '').trim();
  if (!s) return fallbackSec;
  const colonMatch = s.match(/^(\d+):(\d{1,2})$/);
  if (colonMatch) {
    const total = Number(colonMatch[1]) * 60 + Number(colonMatch[2]);
    return total > 0 ? total : fallbackSec;
  }
  const num = Number(s.replace(/[^\d.]/g, ''));
  if (Number.isFinite(num) && num > 0) return Math.max(1, Math.round(num));
  return fallbackSec;
}

function clampVoicePlaybackClock({
  recDuration = 0,
  savedDuration = 0,
  liveDuration = 0,
  currentTime = 0,
  progress = 0,
} = {}) {
  const bestTotal = Math.max(
    0,
    Math.round(Number(liveDuration) || 0),
    Math.round(Number(savedDuration) || 0),
    Math.round(Number(recDuration) || 0),
  );
  const rawCur = Number.isFinite(Number(currentTime)) && Number(currentTime) > 0
    ? Math.round(Number(currentTime))
    : Math.round(Math.max(0, Math.min(1, Number(progress) || 0)) * bestTotal);
  const totalSec = bestTotal > 0 ? Math.max(bestTotal, rawCur) : (rawCur > 0 ? rawCur : 0);
  const curSec = totalSec > 0 ? Math.max(0, Math.min(totalSec, rawCur)) : 0;
  const label = totalSec > 0
    ? ((Number(progress) > 0 || curSec > 0)
      ? `${formatClockSeconds(curSec)} / ${formatClockSeconds(totalSec)}`
      : formatClockSeconds(totalSec))
    : '语音原声';
  return { curSec, totalSec, label };
}

function deStutterReminderTitle(rawTitle, personName = '', dateLabel = '') {
  let s = cleanJournalBodyText(rawTitle || '');
  if (!s) return '近期记挂';
  const escRe = (str) => String(str || '').replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  if (personName) {
    const leadNameRe = new RegExp(`^${escRe(personName)}(?:的)?\\s*`, 'u');
    s = s.replace(leadNameRe, '').trim();
  }
  if (dateLabel) {
    const moDay = String(dateLabel).match(/(\d{1,2})月(\d{1,2})[日号]?/);
    if (moDay) {
      const m = Number(moDay[1]);
      const d = Number(moDay[2]);
      const dtRe = new RegExp(`(?:\\d{4}年)?0?${m}月0?${d}[日号]?`, 'gu');
      s = s.replace(dtRe, '').trim();
    } else {
      s = s.replace(new RegExp(escRe(dateLabel), 'gu'), '').trim();
    }
  }
  s = s
    .replace(/^(?:是|在|为|有|要)\s*/u, '')
    .replace(/\s*(?:是|在|为)$/u, '')
    .replace(/^[·，,、：:\-—\s]+|[·，,、：:。！？!?\-—\s]+$/gu, '')
    .trim();
  if (personName && s) {
    const secondLeadRe = new RegExp(`^${escRe(personName)}(?:的)?\\s*`, 'u');
    s = s.replace(secondLeadRe, '').trim();
  }
  return s || cleanJournalBodyText(rawTitle || '') || '重要日子';
}

function resolveInboxFactConfirmHeading(item, itemFacts = [], isConflict = false) {
  if (isConflict) return '⚡ 档案变动核对';
  const list = Array.isArray(itemFacts) ? itemFacts : [];
  const types = new Set(list.map((f) => f?.type).filter(Boolean));
  const summary = String(item?.summary || '');
  if (types.has('date') && !types.has('taboo') && !types.has('preference')) return '待确认重要日子';
  if (!types.size && /(生日|纪念日|周年|农历|公历\s*\d{1,2}\s*月)/u.test(summary)) return '待确认重要日子';
  if (types.has('promise') && !types.has('taboo') && !types.has('preference')) return '待确认约定';
  if (!types.size && /(约定|答应|借我|还给|约好)/u.test(summary)) return '待确认约定';
  if (types.has('wish') && !types.has('taboo') && !types.has('preference')) return '待确认心愿';
  if (types.has('event') && !types.has('taboo') && !types.has('preference')) return '待确认近期动态';
  if (types.has('preference') || types.has('taboo')) return '待确认喜好与忌口';
  return '待确认档案更新';
}

function formatFactMemoryChipText(fact, personName = '') {
  let core = cleanJournalBodyText(fact?.text || fact?.content || '');
  if (personName) {
    const esc = personName.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    core = core.replace(new RegExp(`^${esc}(?:的)?\\s*`, 'u'), '').trim();
  }
  core = core
    .replace(/^(?:最近|打算|计划|准备|说是|提到|希望|想要|记着|记得)\s*/u, '')
    .trim();
  const shortCore = truncateBalancedText(core || fact?.kind || '小事', 12);
  let dateSuffix = '';
  if (fact?.triggerDate && /^\d{4}-\d{2}-\d{2}/.test(String(fact.triggerDate))) {
    dateSuffix = ` · ${String(fact.triggerDate).slice(5, 10)}`;
  } else if (fact?.isLunar && fact?.lunarMonth && fact?.lunarDay) {
    dateSuffix = ` · ${formatLunarDisplay(fact.lunarMonth, fact.lunarDay, false).replace(/^农历/, '')}`;
  }
  return `✦ ${shortCore}${dateSuffix}`;
}

function matchStoryExtractedFacts(records = [], facts = [], personName = '') {
  const chipsByRecId = new Map();
  const standaloneFacts = [];
  const storyRecs = (records || []).filter(
    (r) => r && ['voice', 'note', 'photo', 'chat'].includes(r.type || r.rawKind),
  );
  if (!storyRecs.length) {
    return { chipsByRecId, standaloneFacts: [...(facts || [])] };
  }

  const storyIndex = storyRecs.map((rec) => {
    const combined = [
      rec.card_title || '',
      rec.text || '',
      rec.summary || '',
      rec.caption || '',
      rec.backText || '',
      Array.isArray(rec.segments) ? rec.segments.join('') : '',
      Array.isArray(rec.messages) ? rec.messages.map((m) => m?.text || '').join('') : '',
    ].join(' ');
    return {
      rec,
      norm: normalizeDedupText(combined),
    };
  });

  const stripFactLead = (txt) => {
    let s = cleanJournalBodyText(txt);
    if (personName) {
      const esc = personName.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      s = s.replace(new RegExp(`^${esc}(?:的)?`, 'u'), '');
    }
    return normalizeDedupText(
      s.replace(/^(?:最近|打算|计划|准备|说是|提到|喜欢|不吃|不能吃|讨厌|对)/u, ''),
    );
  };

  for (const f of (facts || [])) {
    if (!f) continue;
    let matchedRec = null;
    if (f.sourceRecordId) {
      matchedRec = storyRecs.find((r) => r.id === f.sourceRecordId) || null;
    }
    if (!matchedRec && f.sourceCaptureId) {
      matchedRec = storyRecs.find((r) => r.sourceCaptureId && r.sourceCaptureId === f.sourceCaptureId) || null;
    }
    if (!matchedRec) {
      const coreNorm = stripFactLead(f.text || f.content || '');
      const fullNorm = normalizeDedupText(f.text || f.content || '');
      if (coreNorm.length >= 2) {
        let bestScore = 0;
        for (const entry of storyIndex) {
          if (!entry.norm) continue;
          if (entry.norm.includes(coreNorm) || (fullNorm.length >= 3 && entry.norm.includes(fullNorm))) {
            matchedRec = entry.rec;
            bestScore = 1;
            break;
          }
          if (coreNorm.length >= 3) {
            let hits = 0;
            const totalBigrams = coreNorm.length - 1;
            for (let i = 0; i < totalBigrams; i += 1) {
              if (entry.norm.includes(coreNorm.slice(i, i + 2))) hits += 1;
            }
            const score = hits / totalBigrams;
            if (score >= 0.45 && score > bestScore) {
              bestScore = score;
              matchedRec = entry.rec;
            }
          }
        }
      }
    }

    if (matchedRec) {
      const bucket = chipsByRecId.get(matchedRec.id) || [];
      if (bucket.length < 3) {
        const chipLabel = formatFactMemoryChipText(f, personName);
        if (!bucket.includes(chipLabel)) bucket.push(chipLabel);
      }
      chipsByRecId.set(matchedRec.id, bucket);
    } else {
      standaloneFacts.push(f);
    }
  }

  return { chipsByRecId, standaloneFacts };
}

const LABEL_TO_FACT_TYPE = {
  '喜好': { type: 'preference', polarity: 'positive' },
  '忌口': { type: 'taboo', polarity: 'negative' },
  '习惯': { type: 'preference', polarity: 'neutral' },
  '心法': { type: 'note', polarity: 'positive' },
  '约定': { type: 'promise', polarity: 'positive' },
  '记挂': { type: 'promise', polarity: 'positive' },
  '重要日子': { type: 'date', polarity: 'neutral' },
  '日期': { type: 'date', polarity: 'neutral' },
  '往事': { type: 'event', polarity: 'neutral' },
  '心愿': { type: 'wish', polarity: 'positive' },
  '规矩': { type: 'taboo', polarity: 'negative' },
  '底线': { type: 'taboo', polarity: 'negative' },
  '边界': { type: 'taboo', polarity: 'negative' },
};

/* ============================================================================
   0. STATE & UTILITIES
   ============================================================================ */
const sessionEpochCtrl = createSessionEpochController(0);
function bumpSessionEpoch() {
  const next = sessionEpochCtrl.bump();
  if (typeof state !== 'undefined' && state) {
    state.sessionEpoch = next;
  }
  return next;
}

const DEFAULT_WHEEL_DATE = getDefaultFutureSolarDate(1);

const state = {
  sessionEpoch: sessionEpochCtrl.current(),
  authCapabilities: {
    loaded: false,
    devQuickLoginEnabled: false,
    emailOtpEnabled: true,
    appleSignInEnabled: false,
  },
  session: loadSavedSession(),
  otpChallenge: null,
  otpRequesting: false,
  otpVerifying: false,
  otpCooldownUntil: 0,
  otpCooldownTimer: null,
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
  scale: 'folio', // folio | season | moments (rings retired -> folio)
  heroCollapseMode: 'default', // default | collapsed | expanded
  heroManualExpanded: false,
  folioFilter: 'all', // all | fact | dialogue | photo
  seasonExpandedIds: new Set(),
  lighting: INITIAL_LIGHTING, // daylight | evening (persisted in mw_v16_lighting)
  offline: false,
  offlineReason: '',
  recoveringNetwork: false,
  shieldGlobalOpen: false,
  unveiledIds: new Set(),
  dossierRevealedIds: new Set(),
  silverVaultUnlocked: false,
  silverPin: INITIAL_CONFIGURED_SILVER_PIN,
  silverPinConfigured: Boolean(INITIAL_CONFIGURED_SILVER_PIN),
  silverChangePinMode: false,
  pinModalState: null,
  playingVoiceId: null,
  voiceTimer: null,
  voiceRaf: null,
  voiceProgress: 0,
  voiceProgressById: new Map(), // recId -> { progress, currentTime, duration }
  voicePlayStartedAt: 0,
  voicePlayBaseSec: 0,
  voiceArc: {
    open: false,
    preparing: false,
    speechReady: false,
    openedAt: 0,
    orbHoldActive: false,
    mode: 'idle', // idle | preparing | ios_native | web_asr | manual
    sessionId: null,
    startedAt: 0,
    pausedElapsedMs: 0,
    paused: false,
    lockedHandsFree: false,
    timerIv: null,
    activeRoute: null, // auto | current | cancel | lock | null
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
    isIosNativeSession: false,
    finalResolver: null,
    submitting: false,
  },
  selectedRingId: null,
  dirFilter: 'all', // all | gold | crystal | recent
  dirSearchQuery: '',
  dirInboxExpanded: false,
  inboxExpanded: false,
  showNewPersonForm: false,
  capMode: 'voice', // voice | wechat | photo | care
  capTargetMode: 'global', // global | current
  capTargetManualOverride: false,
  capWaveRaf: null,
  capNativePhotoFile: null,
  capPhotoFiles: [],
  capPhotoPreviewUrls: [],
  capWechatFile: null,
  capWechatFiles: [],
  capWechatPreviewUrl: null,
  capReminderDateManual: false,
  captureSubmitting: false,
  captureTranscriptUserEdited: false,
  capVoice: {
    preparing: false,
    speechReady: false,
    recording: false,
    paused: false,
    pausedElapsedMs: 0,
    hasDraft: false,
    recordedDurationSec: 0,
    previewPlaying: false,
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
    audioBlob: null,
    nativeAudioUrl: null,
    nativeAudioMime: 'audio/mp4',
    finalResolver: null,
    committedText: '',
  },
  receiptQueue: [],
  folioFactsExpandedByPerson: new Set(),
  expandedRecordIds: new Set(),
  expandedChatIds: new Set(),
  expandedInboxIds: new Set(),
  careRibbonExpanded: false,
  lastFadedFactByPerson: new Map(), // personId -> { id, version, kind, text }
  inboxTierDraftById: new Map(),
  inboxRenameDraftById: new Map(),
  inboxRenameOpenIds: new Set(),
  inboxMergeOpenIds: new Set(),
  inboxRevealedIds: new Set(),
  spotFilter: 'all',
  cupidScope: 'person', // person | global
  globalCupidMessages: [],
  globalCupidAskedPrompts: new Set(),
  citePeekData: null,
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
  cupidCommentaryOpenByKey: new Set(),
  cupidEditingCardIds: new Set(),
  cupidAskedPromptsByPerson: new Map(), // personId -> Set<string>
  cupidVoice: {
    preparing: false,
    speechReady: false,
    recording: false,
    transcribing: false,
    mode: 'idle',
    sessionId: null,
    startedAt: 0,
    timerIv: null,
    baseText: '',
    speechRec: null,
    mediaRecorder: null,
    mediaStream: null,
    recordedChunks: [],
    nativeAudioUrl: null,
    finalResolver: null,
  },
  livingPagesByPerson: new Map(), // personId -> PersonLivingPageDto
  livingPageLoadingIds: new Set(),
  livingPageEditOpen: false,
  sparks: [],
  sparksInterruptionBar: 0.55,
  sparksLoaded: false,
  circles: [],
  circlesLoaded: false,
  dirCirclesExpanded: false,
  dirCircleCreateOpen: false,
  dirActiveCircleId: null,
  dirCircleEditId: null,
  aiConsent: null,
  forgetModalState: null, // { personId, personName, lastPreview }
  dossierEditPersonOpen: false,
  dossierEditFactId: null,
  dossierDeletePersonConfirm: false,
  cardActionTarget: null, // { personId, recId, mode: 'menu' | 'edit' | 'reassign' }
  lbPhotos: [],
  lbIndex: 0,
  lbZoom: 1,
  ticketPhotos: [],
  ticketIndex: 0,
  ticketFlipped: false,
  ticketEditing: false,
  ticketSaving: false,
  ticketVideoPlaying: false,
  ticketVideoTimer: null,
  ticketVideoElapsed: 0,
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
    desc: '账号登录保护、独立私密空间与本机安全会话',
  },
  {
    kind: 'sensitive_personal_info',
    title: '私人手帐独立加密保存',
    desc: '朋友手帐、日常心情与相片均独立加密保存，仅你本人可见',
  },
  {
    kind: 'ai_processing',
    title: '丘比特 AI 伴侣与智能拆解',
    desc: '仅在你主动对话或整理随记时读取相关片段，绝不用于模型训练',
  },
];

const CANONICAL_CRISIS_HOTLINES = [
  { name: '全国统一心理援助热线', phone: '12356', note: '卫健委设立，24小时心理疏导与危机干预' },
  { name: '希望24热线', phone: '400-161-9995', note: '全国24小时免费心理危机干预' },
  { name: '紧急医疗救援电话', phone: '120', note: '24小时紧急医疗救助' },
  { name: '紧急报警求助电话', phone: '110', note: '不便语音时可发位置短信至 12110 短信报警' },
  { name: '全国妇联妇女维权热线', phone: '12338', note: '妇女维权与反家暴求助' },
];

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

function setScale(nextScale) {
  const normalized = nextScale === 'rings'
    ? 'folio'
    : (['folio', 'season', 'moments'].includes(nextScale) ? nextScale : 'folio');
  if (state.scale !== normalized || state.playingVoiceId) {
    stopVoicePlayback({ resetProgress: false });
  }
  state.scale = normalized;
  renderApp();
}

function compareRecordsChronologically(a, b) {
  const da = getRecordSortKey(a);
  const db = getRecordSortKey(b);
  if (db !== da) return db - da;
  const ca = a?.createdAt ? Date.parse(a.createdAt) : NaN;
  const cb = b?.createdAt ? Date.parse(b.createdAt) : NaN;
  if (Number.isFinite(ca) && Number.isFinite(cb) && cb !== ca) return cb - ca;
  return (a?.originalIndex ?? 0) - (b?.originalIndex ?? 0);
}

function sortRecordsChronologically(records) {
  return [...(records || [])].sort(compareRecordsChronologically);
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
  if (!Number.isFinite(expMs)) return '72 小时情绪缓冲中';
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
    txt.textContent = '正在重新连接并同步你的手帐…';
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

const ACTION_CARD_KIND_LABELS = {
  memory_writeback: '写入关系档案',
  draft_message: '消息草稿',
  living_page_update: '整理关系活页',
  care_reminder: '记挂日程建议',
};

function actionCardKindLabel(kind) {
  return ACTION_CARD_KIND_LABELS[kind] || '行动建议';
}

function closeForgetModal() {
  const modal = document.getElementById('mwForgetModal');
  if (modal) {
    modal.classList.remove('is-open');
    modal.setAttribute('aria-hidden', 'true');
  }
  state.forgetModalState = null;
  const previewBox = document.getElementById('mwForgetPreviewBox');
  const statusEl = document.getElementById('mwForgetStatus');
  const previewBtn = document.getElementById('btnForgetPreview');
  const execBtn = document.getElementById('btnForgetExecute');
  if (previewBox) {
    previewBox.hidden = true;
    previewBox.innerHTML = '';
  }
  if (statusEl) statusEl.textContent = '';
  if (previewBtn) {
    previewBtn.hidden = false;
    previewBtn.disabled = false;
  }
  if (execBtn) {
    execBtn.hidden = true;
    execBtn.disabled = false;
  }
  if (typeof syncModalAriaState === 'function') syncModalAriaState();
  if (typeof syncNativeStatusBar === 'function') syncNativeStatusBar();
}

function openForgetModal({ personId = null, personName = '' } = {}) {
  const modal = document.getElementById('mwForgetModal');
  if (!modal) return;
  const scopeDesc = document.getElementById('mwForgetScopeDesc');
  const topicInput = document.getElementById('mwForgetTopicInput');
  const delChatCheck = document.getElementById('mwForgetDeleteChatCheck');
  const previewBox = document.getElementById('mwForgetPreviewBox');
  const statusEl = document.getElementById('mwForgetStatus');
  const previewBtn = document.getElementById('btnForgetPreview');
  const execBtn = document.getElementById('btnForgetExecute');

  state.forgetModalState = {
    personId: personId && UUID_RE.test(personId) ? personId : null,
    personName: personName || '',
    lastPreview: null,
  };
  if (scopeDesc) {
    scopeDesc.textContent = state.forgetModalState.personId
      ? `当前范围：仅「${state.forgetModalState.personName || '此好友'}」。将同步抹除匹配的手帐原件、喜好玉签、对话引用、活页摘要与提醒火花，不可恢复。`
      : '当前范围：全部好友档案与对话。将同步抹除匹配的手帐原件、喜好玉签、对话引用、活页摘要与提醒火花，不可恢复。';
  }
  if (topicInput) topicInput.value = '';
  if (delChatCheck) delChatCheck.checked = false;
  if (previewBox) {
    previewBox.hidden = true;
    previewBox.innerHTML = '';
  }
  if (statusEl) statusEl.textContent = '';
  if (previewBtn) {
    previewBtn.hidden = false;
    previewBtn.disabled = false;
  }
  if (execBtn) {
    execBtn.hidden = true;
    execBtn.disabled = false;
  }
  modal.classList.add('is-open');
  modal.setAttribute('aria-hidden', 'false');
  if (typeof syncModalAriaState === 'function') syncModalAriaState();
  if (typeof syncNativeStatusBar === 'function') syncNativeStatusBar();
}

async function runForgetWorkflow({ dryRun = true } = {}) {
  const fState = state.forgetModalState;
  if (!fState) return;
  const topicInput = document.getElementById('mwForgetTopicInput');
  const delChatCheck = document.getElementById('mwForgetDeleteChatCheck');
  const previewBox = document.getElementById('mwForgetPreviewBox');
  const statusEl = document.getElementById('mwForgetStatus');
  const previewBtn = document.getElementById('btnForgetPreview');
  const execBtn = document.getElementById('btnForgetExecute');

  const topicQuery = (topicInput?.value || '').trim();
  if (!topicQuery) {
    if (statusEl) statusEl.textContent = '请先输入要彻底遗忘的关键词或话题';
    return;
  }
  const deleteChatMessages = Boolean(delChatCheck?.checked);
  const payload = {
    topicQuery,
    deleteChatMessages,
    dryRun: Boolean(dryRun),
  };
  if (fState.personId) payload.personId = fState.personId;

  if (previewBtn) previewBtn.disabled = true;
  if (execBtn) execBtn.disabled = true;
  if (statusEl) statusEl.textContent = dryRun ? '正在核对受影响记忆范围…' : '正在执行加密抹除并重建关系活页…';

  try {
    const receipt = await apiJson('/companion/forget', {
      method: 'POST',
      body: payload,
    });
    if (dryRun) {
      fState.lastPreview = { topicQuery, deleteChatMessages, receipt };
      const recCnt = Number(receipt?.scrubbedRecordCount || 0);
      const factCnt = Number(receipt?.scrubbedFactCount || 0);
      const chatCnt = Number(receipt?.excludedChatMessageCount || 0) + Number(receipt?.deletedChatMessageCount || 0);
      const pageCnt = Number(receipt?.rebuiltPersonPageCount || 0) + Number(receipt?.rebuiltCirclePageCount || 0);
      const sparkCnt = Number(receipt?.purgedSparkCount || 0);
      const snippets = Array.isArray(receipt?.matchedSnippets) ? receipt.matchedSnippets.slice(0, 4) : [];
      const totalHits = recCnt + factCnt + chatCnt + sparkCnt + pageCnt;

      if (previewBox) {
        previewBox.hidden = false;
        previewBox.innerHTML = totalHits > 0
          ? `
            <strong>预览结果（尚未删除）</strong>
            <div>将抹除：${recCnt} 条手帐原件 · ${factCnt} 条喜好玉签 · ${chatCnt} 条对话记录 · ${sparkCnt} 条火花，并重建 ${pageCnt} 页关系活页。</div>
            ${snippets.map((s) => `<div class="mw-forget-snippet">${escapeHtml(String(s).slice(0, 88))}</div>`).join('')}
          `
          : '<strong>未检索到与该关键词匹配的记录</strong><div>可换一个更短的关键词重试。</div>';
      }
      if (statusEl) statusEl.textContent = totalHits > 0 ? '请核对以上范围，确认无误后点击「确认永久抹除」。' : '';
      if (previewBtn) previewBtn.hidden = totalHits > 0;
      if (execBtn) {
        execBtn.hidden = totalHits === 0;
        execBtn.disabled = totalHits === 0;
      }
    } else {
      const recCnt = Number(receipt?.scrubbedRecordCount || 0);
      const factCnt = Number(receipt?.scrubbedFactCount || 0);
      const chatCnt = Number(receipt?.excludedChatMessageCount || 0) + Number(receipt?.deletedChatMessageCount || 0);
      state.livingPagesByPerson.clear();
      state.sparksLoaded = false;
      state.sparks = [];
      state.circlesLoaded = false;
      state.circles = [];
      state.cupidLoaded.clear();
      state.cupidMessages = {};
      state.globalCupidMessages = [];
      clearAccountCaches([
        typeof signedUrlCache !== 'undefined' ? signedUrlCache : null,
        typeof amTextureCache !== 'undefined' ? amTextureCache : null,
        typeof ticketOklabCache !== 'undefined' ? ticketOklabCache : null,
        typeof heroPhotoPromiseCache !== 'undefined' ? heroPhotoPromiseCache : null,
      ]);
      await refreshBootstrap({ keepPersonId: true });
      closeForgetModal();
      if (document.getElementById('dossierSheet')?.classList.contains('is-open')) {
        openDossierSheet();
      }
      if (document.getElementById('directorySheet')?.classList.contains('is-open')) {
        renderDirectorySheet();
        if (state.dirCirclesExpanded) {
          loadFriendCircles({ discover: true, force: true });
        }
      }
      if (document.getElementById('cupidFullscreen')?.classList.contains('is-open')) {
        renderCupidChat({ forceScroll: true });
        loadCupidThreadHistory(getActiveCupidThreadKey());
        loadCompanionSparks({ force: true });
      }
      showToast(`✓ 已彻底遗忘：抹除 ${recCnt} 条手帐、${factCnt} 条玉签与 ${chatCnt} 条对话记录`);
    }
  } catch (err) {
    if (statusEl) statusEl.textContent = err.message || '执行遗忘操作失败，请稍后重试';
  } finally {
    if (previewBtn) previewBtn.disabled = false;
    if (execBtn && !execBtn.hidden) execBtn.disabled = false;
  }
}

function formatLivingGapDisplay(rawText) {
  return String(rawText || '')
    .replace(/\s*[（(][a-z0-9_]+[:：][^）)]*[）)]/gi, '')
    .trim();
}

async function loadPersonLivingPage(personId, { force = false } = {}) {
  if (!personId || !UUID_RE.test(personId) || !state.session?.accessToken) return null;
  if (!force && state.livingPagesByPerson.has(personId)) {
    return state.livingPagesByPerson.get(personId);
  }
  if (state.livingPageLoadingIds.has(personId)) return null;
  const epoch = state.sessionEpoch;
  state.livingPageLoadingIds.add(personId);
  try {
    const dto = await apiJson(`/persons/${personId}/living-page`);
    if (epoch !== state.sessionEpoch) return null;
    if (dto && dto.personId) {
      state.livingPagesByPerson.set(personId, dto);
      const cur = currentPerson();
      if (
        document.getElementById('dossierSheet')?.classList.contains('is-open')
        && cur
        && cur.id === personId
      ) {
        if (typeof renderDossierLivingPageCard === 'function') {
          renderDossierLivingPageCard(cur);
        }
      }
      return dto;
    }
  } catch (err) {
    logDebugError('loadPersonLivingPage', err);
  } finally {
    state.livingPageLoadingIds.delete(personId);
  }
  return null;
}

async function loadCompanionSparks({ force = false } = {}) {
  if (!state.session?.accessToken) return [];
  if (!force && state.sparksLoaded) return state.sparks;
  const epoch = state.sessionEpoch;
  try {
    const res = await apiJson('/companion/sparks?status=open');
    if (epoch !== state.sessionEpoch) return [];
    state.sparks = Array.isArray(res?.items) ? res.items : [];
    if (typeof res?.proactiveInterruptionBar === 'number') {
      state.sparksInterruptionBar = res.proactiveInterruptionBar;
    }
    state.sparksLoaded = true;
    if (document.getElementById('cupidFullscreen')?.classList.contains('is-open')) {
      renderCupidChat({ preserveScroll: true });
    }
  } catch (err) {
    logDebugError('loadCompanionSparks', err);
  }
  return state.sparks;
}

async function loadFriendCircles({ discover = true, force = false } = {}) {
  if (!state.session?.accessToken) return [];
  if (!force && state.circlesLoaded) return state.circles;
  const epoch = state.sessionEpoch;
  try {
    const res = await apiJson(`/circles?discover=${discover ? 'true' : 'false'}`);
    if (epoch !== state.sessionEpoch) return [];
    state.circles = Array.isArray(res?.items) ? res.items : [];
    state.circlesLoaded = true;
    if (document.getElementById('directorySheet')?.classList.contains('is-open')) {
      renderDirectorySheet();
    }
  } catch (err) {
    logDebugError('loadFriendCircles', err);
  }
  return state.circles;
}

/* ============================================================================
   1. SESSION STORAGE & AUTHENTICATED FASTAPI CLIENT (`/v1/*`)
   ============================================================================ */
function loadSavedSession() {
  try {
    if (typeof localStorage === 'undefined') return null;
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
  const prevUserId = state.session?.userId || null;
  state.session = sess;
  if (sess) {
    if (prevUserId && sess.userId && prevUserId !== sess.userId) {
      bumpSessionEpoch();
    }
    localStorage.setItem(STORAGE_SESSION_KEY, JSON.stringify(sess));
  } else {
    bumpSessionEpoch();
    localStorage.removeItem(STORAGE_SESSION_KEY);
    clearAccountCaches([
      typeof signedUrlCache !== 'undefined' ? signedUrlCache : null,
      typeof amTextureCache !== 'undefined' ? amTextureCache : null,
      typeof heroPhotoPromiseCache !== 'undefined' ? heroPhotoPromiseCache : null,
      typeof ticketOklabCache !== 'undefined' ? ticketOklabCache : null,
    ]);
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
let refreshPromiseEpoch = -1;
async function tryRefreshTokens() {
  if (!state.session || !state.session.refreshToken) {
    return { ok: false, authRejected: true, transient: false };
  }
  const epoch = state.sessionEpoch;
  if (refreshPromise && refreshPromiseEpoch === epoch) return refreshPromise;
  const refreshTokenSnapshot = state.session.refreshToken;
  const sessionSnapshot = { ...state.session };
  refreshPromiseEpoch = epoch;
  const currentPromise = (async () => {
    const ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
    const timer = ctrl ? setTimeout(() => ctrl.abort(), 15000) : null;
    try {
      const resp = await fetch(`${API_BASE}/auth/refresh`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ refreshToken: refreshTokenSnapshot }),
        signal: ctrl ? ctrl.signal : undefined,
      });
      if (epoch !== state.sessionEpoch || !state.session) {
        return { ok: false, authRejected: true, transient: false };
      }
      if (resp.status === 401 || resp.status === 403) {
        saveSession(null);
        return { ok: false, authRejected: true, transient: false };
      }
      if (!resp.ok) {
        // 502/503/504/500/429 during cold start or proxy blip — NEVER wipe valid session!
        return { ok: false, authRejected: false, transient: true };
      }
      const data = await resp.json();
      if (epoch !== state.sessionEpoch || !state.session) {
        return { ok: false, authRejected: true, transient: false };
      }
      saveSession({
        ...sessionSnapshot,
        accessToken: data.accessToken,
        refreshToken: data.refreshToken,
      });
      return { ok: true, authRejected: false, transient: false };
    } catch (_) {
      // Offline / TypeError: Failed to fetch / Timeout — NEVER wipe valid session!
      return { ok: false, authRejected: false, transient: true };
    } finally {
      if (timer) clearTimeout(timer);
      if (refreshPromise === currentPromise) {
        refreshPromise = null;
        refreshPromiseEpoch = -1;
      }
    }
  })();
  refreshPromise = currentPromise;
  return currentPromise;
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

  let fetchBody = fetchOptions.body;
  if (fetchBody instanceof FormData) {
    // iOS 26 Redline #1: Always serialize FormData via serializeFormDataForIos() for 100% WebKit/WKURLSchemeHandler parity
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
    const rawDetail = (data && (data.error?.message || data.detail || data.title || data.message)) || `HTTP ${resp.status}`;
    const errCode = extractApiErrorCode(data);
    if (resp.status === 403 && errCode.toLowerCase() === 'ai_consent_required') {
      state.aiConsent = { ...(state.aiConsent || {}), granted: false };
    }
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
    const isEvidence = Boolean(
      meta.isEvidence === true
      || meta.is_evidence === true
      || meta.recordKind === 'evidence'
      || meta.record_kind === 'evidence'
      || kind === 'evidence',
    );
    const mediaSigned = (isSilver && kind === 'photo' && !isEvidence)
      ? null
      : stabilizeSignedUrl(m.mediaUrl || m.thumb || null);
    const imgUrl = isSilver
      ? null
      : (kind === 'photo' ? mediaSigned : (m.thumb ? stabilizeSignedUrl(m.thumb) : null));
    const evidenceMediaUrl = isEvidence && mediaSigned ? mediaSigned : null;
    const mediaId = m.mediaId || meta.mediaId || meta.media_id || null;
    const rawAudioDurationMs = Number(m.audioDurationMs ?? meta.audioDurationMs ?? meta.durationMs ?? 0);
    const isVoiceMedia = kind === 'voice'
      || Boolean(meta.audioUrl || rawAudioDurationMs > 0 || (isSilver && !isEvidence && (m.mediaUrl || mediaId)));
    const audioUrl = isVoiceMedia
      ? stabilizeSignedUrl(m.mediaUrl || meta.audioUrl || (mediaId ? `/v1/materials/${m.id}/media` : null))
      : null;
    const videoUrl = !isSilver && (meta.videoUrl || meta.video_url)
      ? stabilizeSignedUrl(meta.videoUrl || meta.video_url)
      : null;
    const dateLabel = meta.dateLabel || formatShortDate(m.happenedOn || m.createdAt);
    const cleanedBody = cleanJournalBodyText(rawBody);
    const segments =
      Array.isArray(meta.segments) && meta.segments.length
        ? meta.segments.map((s) => cleanJournalBodyText(s)).filter(Boolean)
        : (cleanedBody || rawBody)
            .split(/(?<=[。！？!?])\s*/)
            .map((s) => cleanJournalBodyText(s))
            .filter(Boolean);
    const messages = Array.isArray(meta.messages) ? meta.messages : [];
    const durationSec = rawAudioDurationMs > 0
      ? Math.max(1, Math.round(rawAudioDurationMs / 1000))
      : parseMmSsToSeconds(m.dur ?? meta.duration ?? meta.dur, 0);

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
    const location = String(rawTicketMeta?.location || meta.location || '').trim();
    const rawMetaTag = normalizeConsumerTag(meta.tag);

    return {
      id: m.id,
      originalIndex: idx,
      type: isSilver ? 'shield-log' : kind,
      rawKind: kind,
      isEvidence,
      evidenceKind: String(meta.evidenceKind || meta.evidence_kind || (isEvidence ? 'documentary_receipt' : '')),
      evidenceSha256: String(meta.evidenceSha256 || meta.evidence_sha256 || ''),
      evidenceIngestedAt: String(meta.evidenceIngestedAt || meta.evidence_ingested_at || m.createdAt || ''),
      evidenceMediaUrl,
      date: dateLabel,
      time: meta.timeLabel || '',
      ring: meta.ring || ((idx % 3) + 1),
      angle: typeof meta.angle === 'number' ? meta.angle : ((idx * 58 + 38) % 340),
      tag: isEvidence
        ? '凭证留证'
        : (rawMetaTag || (kind === 'voice' ? '语音随记' : kind === 'chat' ? '微信归档' : kind === 'photo' ? (m.title || '相片') : kind === 'draft' ? '待核对日期' : '手帐')),
      card_title: m.title || meta.title || '',
      scene_label: meta.sceneLabel || m.title || '',
      location,
      caption: cleanedBody || rawBody,
      backText: resolvedBackText,
      backSource,
      mediaType,
      mediaDuration,
      videoUrl,
      ticketMeta: rawTicketMeta,
      sourceCaptureId: meta.sourceCaptureId || meta.source_capture_id || null,
      ingestionTrace: meta.ingestionTrace || meta.ingestion_trace || null,
      text: cleanedBody || rawBody,
      summary: cleanJournalBodyText(meta.summary || m.snippet || ''),
      segments: segments.length ? segments : [cleanedBody || rawBody],
      duration: durationSec,
      audioDurationMs: rawAudioDurationMs > 0 ? rawAudioDurationMs : null,
      mediaId,
      audioUrl,
      hasAudio: Boolean(audioUrl || mediaId),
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
      createdAt: m.createdAt || meta.createdAt || null,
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
    sourceRecordId: f.sourceRecordId || f.recordId || null,
    sourceCaptureId: f.sourceCaptureId || null,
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
  const nameCn = dto.nameCn || '未命名';
  const isDemoSeed = Boolean(rawVt.isDemoSeed === true);
  const cleanRoleTag = normalizeConsumerRole(dto.roleTag);

  return {
    id: dto.id,
    name: nameCn,
    serverInitial: dto.monogram || '',
    initial: computeBaseMonogram(nameCn, dto.monogram || ''),
    isDemoSeed,
    tier,
    arrow: tier,
    shield: isSilver,
    role: `${TIER_META[tier]?.label || '金箭'} · ${cleanRoleTag || '朋友'}`,
    roleTag: cleanRoleTag,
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
          ? [`和「${dto.nameCn}」约饭聚会要注意哪些喜好？`, `帮我想个自然熟络的约TA开场白`]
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
  const pinOpen = Boolean(document.getElementById('mwPinModal')?.classList.contains('is-open'));
  const policyOpen = Boolean(document.getElementById('mwPolicyModal')?.classList.contains('is-open'));
  const confirmOpen = Boolean(
    document.getElementById('mwConfirmModal')?.classList.contains('is-open')
    || document.getElementById('mwForgetModal')?.classList.contains('is-open'),
  );
  const cupidOpen = Boolean(document.getElementById('cupidFullscreen')?.classList.contains('is-open'));
  const p = currentPerson();
  const isLightSurface = !p || isSilverPerson(p) || !p.mainPhotoUrl;

  let style = 'dark';
  if (lbOpen || voiceOpen) {
    style = 'light';
  } else if (authOpen || crisisOpen || stepUpOpen || confirmOpen || pinOpen || policyOpen) {
    style = state.lighting === 'evening' ? 'light' : 'dark';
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
  const epoch = state.sessionEpoch;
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
  if (epoch !== state.sessionEpoch || !state.session?.accessToken) return;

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
  assignCollisionFreeMonograms(list);
  state.people = list;

  // Prefer Lumina edition silently on first login if still default
  if (state.preferences && state.preferences.preferredEdition !== 'lumina' && state.preferences.version === 1) {
    patchPreferencesSafe({ preferredEdition: 'lumina' }, { notifyOnError: false });
  }

  if (prevId && state.people.some((p) => p.id === prevId)) {
    state.personId = prevId;
  } else {
    const firstSafe = state.people.find((p) => !isSilverPerson(p)) || state.people[0] || null;
    state.personId = firstSafe ? firstSafe.id : null;
  }

  renderApp();
  syncAllRemindersToNative().catch((err) => logDebugError('refreshBootstrap.syncReminders', err));
  flushDeferredNativeIntents();
}

/* ============================================================================
   3. TRUE APPLE MUSIC MULTI-COPY RADIAL-TWIST ARTWORK ENGINE (via ./modules/chroma_and_oklab.mjs)
   ============================================================================ */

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
    document.documentElement.setAttribute('data-tier', 'gold');
    document.documentElement.setAttribute('data-has-photo', 'false');
    document.documentElement.setAttribute('data-face-zone', 'none');
    document.documentElement.setAttribute('data-photo-luma', 'normal');
    if (cupidEl) {
      cupidEl.setAttribute('data-arrow', 'gold');
      cupidEl.setAttribute('data-has-photo', 'false');
    }
    applyChromaTokens({ deepHex: '#332519', realWarm: '#C99552', realCool: '#B08558', realLight: '#FAF5EE', realVivid: '#B8783C', textures: null, isBright: false });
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
  const confirmOpen = Boolean(
    document.getElementById('mwConfirmModal')?.classList.contains('is-open')
    || document.getElementById('mwForgetModal')?.classList.contains('is-open')
    || document.getElementById('mwPolicyModal')?.classList.contains('is-open'),
  );
  const pinOpen = Boolean(document.getElementById('mwPinModal')?.classList.contains('is-open'));
  const citePeekOpen = Boolean(document.getElementById('cupidCitePeekDrawer')?.classList.contains('is-open'));
  const matDrawerOpen = Boolean(document.getElementById('cupidMatDrawer')?.classList.contains('is-open'));
  if (authOpen || lbOpen || voiceOpen || crisisOpen || stepUpOpen || confirmOpen || pinOpen || citePeekOpen || matDrawerOpen) return null;
  const cupidOpen = Boolean(document.getElementById('cupidFullscreen')?.classList.contains('is-open'));
  if (cupidOpen) return 'cupid';
  const sheetOpen = Boolean(
    document.getElementById('sheetBackdrop')?.classList.contains('is-open')
    || document.getElementById('mwDisputeLedgerModal')?.classList.contains('is-open')
    || document.getElementById('mwCardActionSheet')?.classList.contains('is-open'),
  );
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
function syncHeroCollapseClasses() {
  const portraitWin = document.getElementById('portraitWindow');
  const toggleBtn = document.getElementById('btnHeroExpandToggle');
  const p = currentPerson();
  const inMoments = state.scale === 'moments';
  const hasPhoto = Boolean(p && !inMoments && !isSilverPerson(p) && p.mainPhotoUrl);
  const collapsed = state.heroCollapseMode === 'collapsed' && !state.heroManualExpanded;
  const expanded = hasPhoto && (state.heroCollapseMode === 'expanded' || state.heroManualExpanded);

  document.documentElement.classList.toggle('is-hero-collapsed', collapsed);
  document.documentElement.classList.toggle('is-hero-expanded', expanded);
  if (portraitWin) {
    portraitWin.classList.toggle('is-hero-collapsed', collapsed);
    portraitWin.classList.toggle('is-hero-expanded', expanded);
  }
  if (toggleBtn) {
    toggleBtn.hidden = !hasPhoto;
    toggleBtn.textContent = expanded ? '收起主图 ▴' : '全幅主图 ▾';
    toggleBtn.setAttribute('aria-expanded', expanded ? 'true' : 'false');
  }
}

async function computeSha256Hex(arrayBuffer) {
  try {
    if (typeof crypto !== 'undefined' && crypto.subtle && typeof crypto.subtle.digest === 'function') {
      const digest = await crypto.subtle.digest('SHA-256', arrayBuffer);
      return Array.from(new Uint8Array(digest))
        .map((b) => b.toString(16).padStart(2, '0'))
        .join('');
    }
  } catch (err) {
    logDebugError('computeSha256Hex.subtle', err);
  }
  // Deterministic FNV-1a x2 fallback hex when WebCrypto is unavailable in non-HTTPS test harness
  const bytes = new Uint8Array(arrayBuffer || 0);
  const parts = [];
  for (let seedIdx = 0; seedIdx < 8; seedIdx += 1) {
    let h = (0x811c9dc5 ^ (seedIdx * 0x9e3779b9)) >>> 0;
    for (let i = 0; i < bytes.length; i += 1) {
      h ^= bytes[i];
      h = Math.imul(h, 0x01000193) >>> 0;
    }
    parts.push(h.toString(16).padStart(8, '0'));
  }
  return parts.join('');
}

function openSilverPinModalInternal({
  mode = 'verify',
  unlockOnSuccess = true,
  title = '',
  description = '',
  confirmLabel = '',
} = {}) {
  const modal = document.getElementById('mwPinModal');
  if (!modal) {
    if (unlockOnSuccess) state.silverVaultUnlocked = true;
    return Promise.resolve(true);
  }
  if (state.pinModalState && typeof state.pinModalState.resolve === 'function') {
    state.pinModalState.resolve(false);
  }
  const isSetup = mode === 'setup' || !state.silverPinConfigured;
  const titleEl = document.getElementById('mwPinModalTitle');
  const descEl = document.getElementById('mwPinModalDesc');
  const inpEl = document.getElementById('mwPinModalInput');
  const statusEl = document.getElementById('mwPinModalStatus');
  const confirmBtn = document.getElementById('btnPinModalConfirm');

  const resolvedTitle = title || (isSetup ? '🔒 设置银箭独立保护密码' : '🔒 解锁银箭边界档案夹');
  const resolvedDesc = description || (
    isSetup
      ? '首次使用银箭边界保护，请先设置 4–6 位纯数字独立保护密码。后续查看原文或解锁边界档案夹均需验证此密码。'
      : '请输入你设置的 4–6 位银箭隐私保护密码以查看加密留痕。'
  );
  const resolvedConfirm = confirmLabel || (
    isSetup
      ? (unlockOnSuccess ? '设置并解锁' : '确认设置')
      : '验证解锁'
  );

  if (titleEl) titleEl.textContent = resolvedTitle;
  if (descEl) descEl.textContent = resolvedDesc;
  if (inpEl) {
    inpEl.value = '';
    inpEl.placeholder = isSetup ? '设置 4–6 位数字密码' : '输入 4–6 位隐私密码';
  }
  if (confirmBtn) confirmBtn.textContent = resolvedConfirm;
  if (statusEl) statusEl.textContent = '';

  return new Promise((resolve) => {
    state.pinModalState = {
      mode: isSetup ? 'setup' : 'verify',
      unlockOnSuccess: Boolean(unlockOnSuccess),
      resolve,
    };
    modal.classList.add('is-open');
    syncModalAriaState();
    syncNativeStatusBar();
  });
}

function openSilverPinSetupModal({ unlockAfterSetup = false } = {}) {
  return openSilverPinModalInternal({
    mode: 'setup',
    unlockOnSuccess: Boolean(unlockAfterSetup),
    title: '🔒 设置银箭独立保护密码',
  });
}

function ensureSilverPinUnlocked({
  title = '',
  description = '',
} = {}) {
  if (state.silverVaultUnlocked && state.silverPinConfigured) return Promise.resolve(true);
  const isSetup = !state.silverPinConfigured;
  return openSilverPinModalInternal({
    mode: isSetup ? 'setup' : 'verify',
    unlockOnSuccess: true,
    title: isSetup ? '🔒 设置银箭独立保护密码' : (title || '🔒 解锁银箭边界档案夹'),
    description: isSetup
      ? '首次查看银箭边界档案，请先设置 4–6 位纯数字独立保护密码。后续每次解锁查看均需验证此密码。'
      : (description || '请输入 4–6 位隐私保护密码以查看加密留痕。'),
  });
}

function persistConfiguredSilverPin(nextPin) {
  const cleanPin = String(nextPin || '').trim();
  if (!/^\d{4,6}$/.test(cleanPin)) return false;
  state.silverPin = cleanPin;
  state.silverPinConfigured = true;
  saveSilverPin(cleanPin);
  return true;
}

if (typeof window !== 'undefined') {
  window.__mwSilverPinHook = Object.freeze({
    isConfigured: () => Boolean(state.silverPinConfigured),
    isUnlocked: () => Boolean(state.silverVaultUnlocked),
  });
}

function closeSilverPinModal(unlocked = false) {
  const modal = document.getElementById('mwPinModal');
  if (modal) modal.classList.remove('is-open');
  const pending = state.pinModalState;
  state.pinModalState = null;
  const inpEl = document.getElementById('mwPinModalInput');
  const statusEl = document.getElementById('mwPinModalStatus');
  if (inpEl) inpEl.value = '';
  if (statusEl) statusEl.textContent = '';
  syncModalAriaState();
  syncNativeStatusBar();
  if (pending && typeof pending.resolve === 'function') {
    pending.resolve(Boolean(unlocked));
  }
}

const SILVER_VAULT_IDLE_MS = 5 * 60 * 1000;
let _silverAutoRelockTimer = null;

function clearSilverVaultAutoRelock() {
  if (_silverAutoRelockTimer) {
    clearTimeout(_silverAutoRelockTimer);
    _silverAutoRelockTimer = null;
  }
}

function armSilverVaultAutoRelock() {
  clearSilverVaultAutoRelock();
  if (!state.silverVaultUnlocked) return;
  _silverAutoRelockTimer = setTimeout(() => {
    _silverAutoRelockTimer = null;
    if (state.silverVaultUnlocked) {
      lockSilverVaultNow({ silent: true });
    }
  }, SILVER_VAULT_IDLE_MS);
}

function markSilverVaultUnlocked() {
  state.silverVaultUnlocked = true;
  armSilverVaultAutoRelock();
}

function lockSilverVaultNow({ silent = false } = {}) {
  clearSilverVaultAutoRelock();
  if (state.playingVoiceId) {
    stopVoicePlayback({ resetProgress: false });
  }
  state.silverVaultUnlocked = false;
  state.silverChangePinMode = false;
  state.shieldGlobalOpen = false;
  state.unveiledIds.clear();
  state.dossierRevealedIds.clear();
  state.inboxRevealedIds.clear();
  const p = currentPerson();
  if (p && isSilverPerson(p)) {
    const safeFallback = state.people.find((x) => !isSilverPerson(x)) || null;
    if (safeFallback) {
      state.personId = safeFallback.id;
    }
  }
  renderApp();
  if (document.getElementById('directorySheet')?.classList.contains('is-open')) {
    renderDirectorySheet();
  }
  if (document.getElementById('dossierSheet')?.classList.contains('is-open')) {
    closeAllSheets();
  }
  if (!silent) {
    showToast('🔒 银箭边界档案夹已立即隐身锁定');
  }
}

async function uploadSilverEvidenceFiles(p, fileList) {
  if (!p || !isSilverPerson(p)) return;
  const files = Array.from(fileList || []).filter(Boolean).slice(0, 9);
  if (!files.length) return;

  showToast(`正在加密保存 ${files.length} 张凭证截图并生成防篡改校验码…`);
  let successCount = 0;
  const todayIso = formatLocalIsoDate(new Date());
  const shortDate = formatShortDate(todayIso);

  for (const file of files) {
    try {
      const ab = await file.arrayBuffer();
      const shaHex = await computeSha256Hex(ab);
      const ingestedAt = new Date().toISOString();
      const cleanName = (file.name || 'receipt.png').slice(0, 48);
      const cardMetaObj = {
        isEvidence: true,
        recordKind: 'evidence',
        evidenceKind: 'transfer_receipt',
        keepOriginalMedia: true,
        evidenceSha256: shaHex,
        evidenceIngestedAt: ingestedAt,
        evidenceMimeType: file.type || 'image/png',
        dateLabel: shortDate,
        tag: '凭证留证',
      };
      const fd = new FormData();
      fd.append('photo', file, cleanName);
      fd.append('kind', 'evidence');
      fd.append('isEvidence', 'true');
      fd.append('recordKind', 'evidence');
      fd.append('evidenceKind', 'transfer_receipt');
      fd.append('keepOriginalMedia', 'true');
      fd.append('title', `凭证留证 · ${cleanName}`);
      fd.append('body', `电子凭证截图留证（${cleanName} · 校验码 ${shaHex.slice(0, 12)}）`);
      fd.append('happenedOn', todayIso);
      fd.append('cardMeta', JSON.stringify(cardMetaObj));

      try {
        const created = await apiJson(`/persons/${p.id}/materials`, { method: 'POST', body: fd });
        if (created?.id && state.silverVaultUnlocked) state.unveiledIds.add(created.id);
        successCount += 1;
      } catch (matErr) {
        logDebugError('uploadSilverEvidenceFiles.fallbackCapture', matErr);
        const capFd = new FormData();
        capFd.append('image', file, cleanName);
        capFd.append('source', 'image');
        capFd.append('routeMode', 'current');
        capFd.append('activePersonId', p.id);
        capFd.append('isEvidence', 'true');
        capFd.append('recordKind', 'evidence');
        capFd.append('evidenceKind', 'transfer_receipt');
        capFd.append('keepOriginalMedia', 'true');
        capFd.append('text', `电子凭证截图留证：${cleanName}`);
        await apiJson('/captures?sync=true', { method: 'POST', body: capFd });
        successCount += 1;
      }
    } catch (err) {
      logDebugError('uploadSilverEvidenceFiles.item', err);
      showToast(err.message || '凭证上传失败');
    }
  }

  if (successCount > 0) {
    await refreshBootstrap({ keepPersonId: true });
    showToast(`✓ 已加密保存 ${successCount} 份凭证（已抹除拍摄位置并生成防篡改校验码）`);
  }
}

function buildFallbackDisputeLedger(p) {
  const entries = [];
  let totalAmount = 0;
  let evidenceCount = 0;
  const amountRe = /(?:[¥￥]\s*([0-9,]+(?:\.\d{1,2})?))|(?:([0-9,]+(?:\.\d{1,2})?)\s*(?:元|块))/g;

  const recs = [...(p.records || [])].reverse();
  recs.forEach((r) => {
    const txt = String(r.text || r.summary || r.caption || '').trim();
    const amounts = [];
    let m;
    amountRe.lastIndex = 0;
    while ((m = amountRe.exec(txt)) !== null) {
      const rawNum = String(m[1] || m[2] || '').replace(/,/g, '');
      const val = Number(rawNum);
      if (Number.isFinite(val) && val > 0) amounts.push(val);
    }
    const rowSum = amounts.reduce((a, b) => a + b, 0);
    totalAmount += rowSum;
    if (r.isEvidence) evidenceCount += 1;
    entries.push({
      id: r.id,
      happenedOn: parseRecordIsoDate(r) || r.date || '近期',
      title: r.card_title || (r.isEvidence ? '电子凭证留证' : '边界留痕记录'),
      summary: txt,
      amounts,
      amountTotal: rowSum,
      isEvidence: Boolean(r.isEvidence),
      evidenceSha256: r.evidenceSha256 || '',
      evidenceIngestedAt: r.evidenceIngestedAt || '',
    });
  });

  const formattedTotalAmount = `¥${totalAmount.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  const mdLines = [
    `# ${p.name} · 边界留痕与维权时间线清单`,
    `- 生成时间: ${new Date().toISOString().slice(0, 19).replace('T', ' ')}`,
    `- 涉及总金额合计: ${formattedTotalAmount}`,
    `- 记录总数: ${entries.length} 条（含加密原始凭证 ${evidenceCount} 份）`,
    '',
    '## 时间线明细',
    ...entries.map((e, idx) => {
      const amtTag = e.amountTotal > 0 ? ` [涉事金额: ¥${e.amountTotal.toFixed(2)}]` : '';
      const cleanTs = e.evidenceIngestedAt ? String(e.evidenceIngestedAt).slice(0, 19).replace('T', ' ') : '-';
      const shaTag = e.evidenceSha256 ? `\n  - 防篡改校验码: \`${e.evidenceSha256}\` (存证时间: ${cleanTs})` : '';
      return `${idx + 1}. **${e.happenedOn}** · ${e.title}${amtTag}\n  - ${e.summary}${shaTag}`;
    }),
  ];
  const markdown = mdLines.join('\n');
  return {
    personName: p.name,
    formattedTotalAmount,
    totalAmount,
    entryCount: entries.length,
    evidenceCount,
    entries,
    markdown,
    plainText: markdown,
  };
}

async function openDisputeLedgerModal(p) {
  if (!p) return;
  if (isSilverPerson(p) && !state.silverVaultUnlocked) {
    const ok = await ensureSilverPinUnlocked({
      title: '🔒 验证密码以导出维权时间线',
      description: '导出银箭维权账本前，请输入 4–6 位隐私保护密码。',
    });
    if (!ok) return;
  }
  const titleEl = document.getElementById('disputeLedgerTitle');
  const bodyEl = document.getElementById('disputeLedgerBody');
  if (!bodyEl) return;
  if (titleEl) titleEl.textContent = `${p.name} · 维权时间线清单`;
  bodyEl.innerHTML = `<div class="s-card" style="text-align:center;padding:24px;">正在汇总加密留痕与涉事金额…</div>`;
  openSheet('mwDisputeLedgerModal');

  let ledger = null;
  try {
    ledger = await apiJson(`/persons/${p.id}/dispute-ledger`);
  } catch (err) {
    logDebugError('openDisputeLedgerModal.fallback', err);
    ledger = buildFallbackDisputeLedger(p);
  }
  if (!ledger) ledger = buildFallbackDisputeLedger(p);

  const totalFmt = ledger.formattedTotalAmount
    || `¥${Number(ledger.totalAmount || 0).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  const entries = Array.isArray(ledger.entries) ? ledger.entries : [];
  const exportText = String(ledger.markdown || ledger.plainText || buildFallbackDisputeLedger(p).markdown);

  bodyEl.innerHTML = `
    <div class="s-card mw-dispute-ledger-card">
      <div class="mw-dispute-total-bar" style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
        <div>
          <div style="font-size:12px;opacity:0.76;">涉事款项自动汇总</div>
          <strong style="font-size:22px;font-variant-numeric:tabular-nums;">${escapeHtml(totalFmt)}</strong>
        </div>
        <div style="text-align:right;font-size:12px;opacity:0.82;">
          <div>共 ${Number(ledger.entryCount ?? entries.length)} 条边界事实</div>
          <div>含 ${Number(ledger.evidenceCount || 0)} 份防篡改凭证</div>
        </div>
      </div>
      <div class="mw-dispute-export-actions" style="display:flex;gap:8px;flex-wrap:wrap;margin-top:10px;">
        <button class="s-btn-primary" id="btnCopyDisputeLedger" type="button" style="flex:1;min-height:44px;">📋 一键复制维权清单</button>
        <button class="s-btn-ghost" id="btnDownloadDisputeLedger" type="button" style="flex:1;min-height:44px;">⬇ 导出维权时间线文档</button>
      </div>
    </div>
    <div class="mw-dispute-timeline" style="display:flex;flex-direction:column;gap:8px;">
      ${entries.length ? entries.map((ent) => `
        <div class="s-card" style="gap:6px;">
          <div class="s-label">
            <span>${escapeHtml(ent.happenedOn || '记录')} · ${escapeHtml(ent.title || (ent.isEvidence ? '凭证留证' : '边界留痕'))}</span>
            ${Number(ent.amountTotal || 0) > 0 ? `<strong style="color:#B43C38;font-variant-numeric:tabular-nums;">¥${Number(ent.amountTotal).toFixed(2)}</strong>` : ''}
          </div>
          <div style="font-size:13px;line-height:1.58;">${escapeHtml(ent.summary || '')}</div>
          ${ent.evidenceSha256 ? `<div class="mw-evidence-sha-badge mw-evidence-sha" style="font-family:var(--font-mono);font-size:11px;opacity:0.82;word-break:break-all;">🔐 防篡改校验码: ${escapeHtml(ent.evidenceSha256)}</div>` : ''}
          ${ent.evidenceIngestedAt ? `<div class="mw-evidence-ts-badge" style="font-family:var(--font-mono);font-size:11px;opacity:0.72;">🕒 存证时间: ${escapeHtml(String(ent.evidenceIngestedAt).slice(0, 19).replace('T', ' '))}</div>` : ''}
        </div>
      `).join('') : `<div class="s-card" style="font-size:13px;opacity:0.78;">暂无留痕条目，可在主页添加文字留痕或上传转账/水电单截图。</div>`}
    </div>
  `;

  bodyEl.querySelector('#btnCopyDisputeLedger')?.addEventListener('click', async () => {
    const res = await copyToClipboard(exportText, { localOnly: true, ttlSeconds: 300 });
    if (res?.ok) {
      triggerHaptic('selection');
      showToast(res.localOnly ? '✓ 已复制维权清单（仅本机隐私剪贴板 · 5 分钟自动过期）' : '✓ 已复制完整维权时间线与凭证清单');
    } else {
      showToast('当前环境暂不支持剪贴板复制');
    }
  });
  bodyEl.querySelector('#btnDownloadDisputeLedger')?.addEventListener('click', async () => {
    const filename = `${p.name}_维权时间线清单_${formatLocalIsoDate(new Date())}.md`;
    const blob = new Blob([exportText], { type: 'text/markdown;charset=utf-8' });
    if (isNativeIos() && hasNativeChannel('mwShare')) {
      try {
        const base64Data = await blobToBase64(blob);
        const shareRes = await shareNativeFile({
          filename,
          mimeType: 'text/markdown',
          base64Data,
          title: `${p.name} · 维权时间线清单`,
        });
        if (shareRes && shareRes.ok) {
          if (shareRes.completed) {
            triggerHaptic('success');
            showToast('✓ 已通过系统分享保存维权时间线清单');
          } else {
            showToast('已关闭系统分享面板');
          }
          return;
        }
        showToast(shareRes?.error || '系统分享调用失败，请稍后重试');
        return;
      } catch (err) {
        logDebugError('downloadDisputeLedger.nativeShare', err);
      }
    }
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1500);
    showToast('✓ 已导出维权时间线清单');
  });
}

async function clearDemoDataFromBackend() {
  const targets = state.people.filter((p) => p.isDemoSeed === true);
  if (!targets.length) {
    showToast('当前没有示范数据需要清空');
    return;
  }
  const ok = await openConfirmModal({
    title: '🧹 清空示范手帐数据',
    description: `将一键清除 ${targets.length} 位示范人物及其手帐记录，你的真实新建好友将完整保留。确认清空？`,
    confirmLabel: '确认清空',
    cancelLabel: '保留',
    danger: true,
  });
  if (!ok) return;

  try {
    abortCupidStream('clear_demo');
    await Promise.allSettled(
      targets.map((tp) => apiJson(`/persons/${tp.id}`, { method: 'DELETE' })),
    );
    targets.forEach((tp) => {
      delete state.cupidMessages[tp.id];
      state.cupidLoaded.delete(tp.id);
    });
    closeAllSheets();
    await refreshBootstrap({ keepPersonId: false });
    showToast(`✓ 已清空 ${targets.length} 位示范人物，手帐已恢复纯净`);
  } catch (err) {
    showToast(err.message || '清空示范数据失败');
  }
}

function softDeleteMaterialWithUndo(p, recId) {
  if (!p || !recId) return;
  const idx = (p.records || []).findIndex((r) => r.id === recId);
  if (idx < 0) return;
  const [removed] = p.records.splice(idx, 1);
  if (state.playingVoiceId === recId) stopVoicePlayback({ resetProgress: true });
  closeAllSheets();
  renderApp();

  let cancelled = false;
  const commitTimer = setTimeout(async () => {
    if (cancelled) return;
    try {
      await apiJson(`/materials/${recId}`, { method: 'DELETE' });
      state.cupidAttachedIds.delete(recId);
      state.unveiledIds.delete(recId);
      await refreshBootstrap({ keepPersonId: true });
    } catch (err) {
      logDebugError('softDeleteMaterialWithUndo.commit', err);
      await refreshBootstrap({ keepPersonId: true });
    }
  }, 5200);

  showDispatchReceipt({
    captureId: `del_${recId}`,
    receiptTitle: `已移出「${p.name}」的 1 条记录`,
    splits: [
      {
        personId: p.id,
        personName: p.name,
        tier: p.tier,
        body: removed.text || removed.summary || removed.card_title || '可点右侧 5 秒内无损撤回',
      },
    ],
    undoDeadline: new Date(Date.now() + 5000).toISOString(),
    customUndo: async () => {
      cancelled = true;
      clearTimeout(commitTimer);
      p.records.splice(Math.min(idx, p.records.length), 0, removed);
      renderApp();
    },
  });
}

function openCardActionSheet(p, recId, mode = 'menu') {
  if (!p || !recId) return;
  const rec = (p.records || []).find((r) => r.id === recId);
  if (!rec) return;
  state.cardActionTarget = { personId: p.id, recId, mode };

  const titleEl = document.getElementById('cardActionSheetTitle');
  const bodyEl = document.getElementById('cardActionSheetBody');
  if (!bodyEl) return;
  if (titleEl) {
    titleEl.textContent = mode === 'edit'
      ? '编辑手帐内容'
      : mode === 'reassign'
        ? '改归属到其他好友'
        : `${p.name} · 手帐卡片操作`;
  }

  const curText = String(rec.backText || rec.text || rec.caption || (rec.segments && rec.segments.join('')) || rec.summary || '').trim();
  const curTitle = String(rec.card_title || '').trim();
  const otherPeople = state.people.filter((x) => x.id !== p.id && (!isSilverPerson(x) || state.silverVaultUnlocked));

  if (mode === 'edit') {
    bodyEl.innerHTML = `
      <form class="s-card mw-card-edit-box mw-card-inline-editor" id="cardActionEditForm" style="display:flex;flex-direction:column;gap:10px;">
        <div class="s-label"><span>修改卡片标题与正文</span><span>${escapeHtml(rec.date || '')}</span></div>
        <input class="s-field-input" id="cardActionTitleInput" type="text" maxlength="120" value="${escapeHtml(curTitle)}" placeholder="卡片标题（选填）" aria-label="编辑卡片标题" style="font-size:16px;" />
        <textarea class="cap-textarea" id="cardActionBodyInput" rows="5" required placeholder="输入修改后的手帐内容…" aria-label="编辑卡片正文" style="font-size:16px;">${escapeHtml(curText)}</textarea>
        <div style="display:flex;gap:8px;justify-content:flex-end;">
          <button class="s-btn-ghost" id="btnCardEditBack" type="button" style="min-height:44px;">返回</button>
          <button class="s-btn-primary" id="btnCardEditSave" type="submit" style="min-height:44px;padding:0 18px;">保存修改</button>
        </div>
      </form>
    `;
    attachImeEnterGuard(bodyEl.querySelector('#cardActionTitleInput'));
    bodyEl.querySelector('#btnCardEditBack')?.addEventListener('click', () => openCardActionSheet(p, recId, 'menu'));
    bodyEl.querySelector('#cardActionEditForm')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      const nextTitle = (bodyEl.querySelector('#cardActionTitleInput')?.value || '').trim();
      const nextBody = (bodyEl.querySelector('#cardActionBodyInput')?.value || '').trim();
      if (!nextBody) {
        showToast('正文内容不能为空');
        return;
      }
      const saveBtn = bodyEl.querySelector('#btnCardEditSave');
      if (saveBtn) saveBtn.disabled = true;
      try {
        const nextMeta = { ...(rec.cardMeta || {}) };
        if (nextTitle) nextMeta.title = nextTitle;
        if (rec.type === 'photo') {
          nextMeta.backText = nextBody;
          nextMeta.back_text = nextBody;
        }
        if (rec.type === 'voice') {
          nextMeta.segments = nextBody.split(/(?<=[。！？!?])\s*/).map((s) => s.trim()).filter(Boolean);
        }
        if (rec.type === 'chat') {
          const editedLines = nextBody.split(/\r?\n/).map((ln) => ln.trim()).filter(Boolean);
          nextMeta.messages = editedLines.map((ln) => {
            const m = ln.match(/^(我|[^：:\s]{1,12})[：:]\s*(.+)$/);
            if (m) {
              const spk = m[1].trim();
              const isMe = spk === '我';
              return { from: spk, sender: isMe ? 'me' : 'them', time: '', text: m[2].trim(), is_target: !isMe };
            }
            return { from: p.name, sender: 'them', time: '', text: ln, is_target: true };
          });
          nextMeta.summary = nextBody.slice(0, 180);
        } else if (nextMeta.summary) {
          nextMeta.summary = nextBody.slice(0, 180);
        }
        const patchPayload = { body: nextBody, snippet: nextBody.slice(0, 180), cardMeta: nextMeta };
        if (nextTitle) patchPayload.title = nextTitle;
        await apiJson(`/materials/${rec.id}`, {
          method: 'PATCH',
          headers: rec.version ? { 'If-Match': `"${rec.version}"` } : {},
          body: patchPayload,
        });
        closeAllSheets();
        await refreshBootstrap({ keepPersonId: true });
        showToast('✓ 已保存手帐修改');
      } catch (err) {
        if (saveBtn) saveBtn.disabled = false;
        showToast(err.message || '保存修改失败');
      }
    });
  } else if (mode === 'reassign') {
    bodyEl.innerHTML = `
      <div class="s-card mw-card-reassign-list" style="display:flex;flex-direction:column;gap:8px;">
        <div class="s-label"><span>将此条手帐改归属至：</span><button class="s-pill" id="btnCardReassignBack" type="button">返回</button></div>
        ${otherPeople.length ? otherPeople.map((tp) => `
          <button class="dir-person-row mw-card-reassign-row" data-reassign-to="${escapeHtml(tp.id)}" type="button" style="min-height:48px;">
            <span class="dir-avatar">${escapeHtml(tp.initial || tp.name.slice(0, 1))}</span>
            <span style="flex:1;min-width:0;text-align:left;">
              <strong style="font-size:14px;">${escapeHtml(tp.name)}</strong>
              <span style="font-size:11.5px;opacity:0.75;margin-left:6px;">${escapeHtml(TIER_META[tp.tier]?.label || '')}</span>
            </span>
            <span style="font-size:12px;opacity:0.8;">移入 ›</span>
          </button>
        `).join('') : `<div style="font-size:13px;opacity:0.78;padding:12px 4px;">暂无其他可移入的好友，请先在名册新添好友。</div>`}
      </div>
    `;
    bodyEl.querySelector('#btnCardReassignBack')?.addEventListener('click', () => openCardActionSheet(p, recId, 'menu'));
    bodyEl.querySelectorAll('[data-reassign-to]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const targetPid = btn.dataset.reassignTo;
        const targetPerson = state.people.find((x) => x.id === targetPid);
        if (!targetPerson) return;
        btn.disabled = true;
        try {
          await apiJson(`/materials/${rec.id}`, {
            method: 'PATCH',
            headers: rec.version ? { 'If-Match': `"${rec.version}"` } : {},
            body: { personId: targetPid },
          });
          closeAllSheets();
          await refreshBootstrap({ keepPersonId: true });
          showToast(`✓ 已改归属至「${targetPerson.name}」的手帐`);
        } catch (err) {
          btn.disabled = false;
          showToast(err.message || '改归属失败');
        }
      });
    });
  } else {
    const previewSnippet = isSilverRecordVeiled(p, rec.id)
      ? '银箭加密留痕（已收起）'
      : (curText.slice(0, 60) || curTitle || '手帐记录');
    bodyEl.innerHTML = `
      <div class="s-card" style="gap:4px;">
        <div style="font-size:11.5px;opacity:0.74;">${escapeHtml(rec.date || '')} · ${escapeHtml(rec.tag || '手帐')}</div>
        <div style="font-size:13.5px;line-height:1.5;">${escapeHtml(previewSnippet)}</div>
      </div>
      <div class="mw-card-menu is-open" role="menu" style="position:static;display:flex;flex-direction:column;gap:8px;width:100%;">
        <button class="s-card mw-card-menu-item" id="btnCardMenuEdit" role="menuitem" type="button" style="min-height:48px;flex-direction:row;align-items:center;justify-content:space-between;">
          <span>✎ 编辑内容</span><span aria-hidden="true">›</span>
        </button>
        <button class="s-card mw-card-menu-item" id="btnCardMenuReassign" role="menuitem" type="button" style="min-height:48px;flex-direction:row;align-items:center;justify-content:space-between;">
          <span>↗ 改归属到其他好友…</span><span aria-hidden="true">›</span>
        </button>
        <button class="s-card mw-card-menu-item" id="btnCardMenuFav" role="menuitem" type="button" style="min-height:48px;flex-direction:row;align-items:center;justify-content:space-between;">
          <span>${rec.fav ? '★ 取消珍藏' : '☆ 收藏此条记录'}</span><span aria-hidden="true">›</span>
        </button>
        <button class="s-card mw-card-menu-item is-danger" id="btnCardMenuDelete" role="menuitem" type="button" style="min-height:48px;flex-direction:row;align-items:center;justify-content:space-between;color:#D64844;">
          <span>🗑 删除记录（5 秒内可撤销）</span><span aria-hidden="true">›</span>
        </button>
      </div>
    `;
    bodyEl.querySelector('#btnCardMenuEdit')?.addEventListener('click', () => openCardActionSheet(p, recId, 'edit'));
    bodyEl.querySelector('#btnCardMenuReassign')?.addEventListener('click', () => openCardActionSheet(p, recId, 'reassign'));
    bodyEl.querySelector('#btnCardMenuFav')?.addEventListener('click', async () => {
      closeAllSheets();
      await toggleMaterialFavorite(p, recId);
    });
    bodyEl.querySelector('#btnCardMenuDelete')?.addEventListener('click', () => {
      softDeleteMaterialWithUndo(p, recId);
    });
  }

  if (!document.getElementById('mwCardActionSheet')?.classList.contains('is-open')) {
    openSheet('mwCardActionSheet');
  }
}

/* ============================================================================
   5. MAIN RENDER: EMPTY ONBOARDING vs. JOURNAL STAGE, PRE-MEET STRIP & FEEDS
   ============================================================================ */
function renderApp() {
  if (state.scale === 'rings') state.scale = 'folio';
  const p = currentPerson();
  const emptyStage = document.getElementById('emptyWelcomeStage');
  const portraitWin = document.getElementById('portraitWindow');
  const premeetStrip = document.getElementById('mwPremeetStrip');
  const feedVp = document.getElementById('feedViewport');
  const dock = document.getElementById('glebTriDock');
  const pinWrap = document.getElementById('arrowPinWrap');

  // UX-P1-01: Keep Bottom Dock ALWAYS visible — even on 0-person accounts — for Stream-First capture!
  if (dock) dock.style.display = '';

  if (!p && !state.people.length) {
    emptyStage.classList.add('is-show');
    portraitWin.style.display = 'none';
    if (premeetStrip) {
      premeetStrip.hidden = true;
      premeetStrip.innerHTML = '';
    }
    feedVp.innerHTML = '';
    pinWrap.style.display = 'none';
    pinWrap.style.visibility = 'hidden';
    document.documentElement.setAttribute('data-scale', 'folio');
    syncChromaForPerson(null);
    renderTriDockSeals();
    syncOrbAnimationLifecycle({ paintStatic: true });
    return;
  }

  emptyStage.classList.remove('is-show');
  dock.style.display = '';

  if (state.scale === 'moments') {
    portraitWin.style.display = 'none';
    if (premeetStrip) {
      premeetStrip.hidden = true;
      premeetStrip.innerHTML = '';
    }
    pinWrap.style.display = 'none';
    pinWrap.style.visibility = 'hidden';
    document.documentElement.setAttribute('data-scale', 'moments');
    syncChromaForPerson(null);
    renderTriDockSeals();
    renderFeed();
    syncOrbAnimationLifecycle({ paintStatic: true });
    return;
  }

  portraitWin.style.display = '';
  pinWrap.style.display = '';
  pinWrap.style.visibility = 'visible';

  syncChromaForPerson(p);
  syncHeroCollapseClasses();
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

function renderPreMeetStrip(p) {
  const strip = document.getElementById('mwPremeetStrip');
  if (!strip) return;
  if (!p || state.scale === 'moments' || isSilverPerson(p)) {
    strip.hidden = true;
    strip.innerHTML = '';
    return;
  }

  const activeFacts = (p.facts || []).filter((f) => !f.faded);
  const taboos = activeFacts.filter(isGenuineTabooFact);
  const firstCare = (p.care_days && p.care_days.find((c) => !c.done))
    || null;
  const topLike = activeFacts.find((f) => f.type === 'preference' && !isGenuineTabooFact(f));

  // Show at most ONE crisp single-line glance chip so the friend's portrait breathes unobstructed
  let chipHtml = '';
  if (firstCare) {
    const cleanTitle = truncateBalancedText(
      deStutterReminderTitle(firstCare.title, p.name, firstCare.date_label),
      18,
    );
    chipHtml = `
      <button class="mw-premeet-pill is-care" data-premeet-action="care" type="button" title="查看记挂日程">
        <span>🗓 ${escapeHtml(firstCare.date_label)} · ${escapeHtml(cleanTitle)}（${escapeHtml(firstCare.days_left)}）</span>
      </button>
    `;
  } else if (taboos.length) {
    const tabooText = truncateBalancedText(cleanJournalBodyText(taboos[0].text), 20);
    chipHtml = `
      <button class="mw-premeet-pill is-taboo" data-premeet-action="taboo" type="button" title="打开档案查看全部忌口与偏好">
        <span>🚫 ${escapeHtml(tabooText)}</span>
      </button>
    `;
  } else if (topLike) {
    const likeText = truncateBalancedText(cleanJournalBodyText(topLike.text), 20);
    chipHtml = `
      <button class="mw-premeet-pill is-topic" data-premeet-action="dossier" type="button" title="打开人物档案">
        <span>✦ ${escapeHtml(likeText)}</span>
      </button>
    `;
  }

  if (!chipHtml) {
    strip.hidden = true;
    strip.innerHTML = '';
    return;
  }

  strip.hidden = false;
  strip.innerHTML = chipHtml;
  strip.querySelectorAll('[data-premeet-action]').forEach((btn) => {
    btn.addEventListener('click', () => openDossierSheet());
  });
}

function renderTopAndMasthead() {
  const p = currentPerson();
  if (!p || state.scale === 'moments') {
    document.documentElement.setAttribute('data-scale', state.scale);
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

  const rightBtn = document.getElementById('btnScaleRightAction');
  if (isSilver) {
    if (state.scale === 'folio') {
      rightBtn.hidden = false;
      const anyUnveiled = state.shieldGlobalOpen || p.records.some((r) => state.unveiledIds.has(r.id));
      rightBtn.textContent = anyUnveiled ? '🔒 立即隐身锁定' : '🔓 解锁查看留痕';
      rightBtn.setAttribute('aria-label', anyUnveiled ? '收起全部银箭留痕并锁定' : '展开全部银箭留痕');
    } else {
      rightBtn.hidden = true;
    }
  } else if (p.records.length > 0) {
    rightBtn.hidden = false;
    rightBtn.textContent = `${new Date().getFullYear()} · ${p.records.length} 页`;
    rightBtn.setAttribute('aria-label', `共 ${p.records.length} 页手帐，打开人物档案`);
  } else {
    rightBtn.hidden = false;
    rightBtn.textContent = `${new Date().getFullYear()}`;
    rightBtn.setAttribute('aria-label', '打开人物档案');
  }

  // Keep Care Ribbon hidden on person views to avoid stacking 4 bars over the friend portrait
  const ribBtn = document.getElementById('btnCareRibbon');
  if (ribBtn) {
    ribBtn.hidden = true;
    ribBtn.classList.remove('is-expanded');
    ribBtn.setAttribute('aria-expanded', 'false');
  }

  renderPreMeetStrip(p);
  syncHeroCollapseClasses();
  renderDirectoryBadge();
}

function renderTriDockSeals() {
  const strip = document.getElementById('dockSealsCluster');
  const momentsBtn = document.getElementById('btnDockMoments');
  const inMoments = state.scale === 'moments';
  if (momentsBtn) {
    momentsBtn.classList.toggle('is-active', inMoments);
    momentsBtn.setAttribute('aria-pressed', inMoments ? 'true' : 'false');
  }
  if (!strip) {
    renderDirectoryBadge();
    return;
  }

  // Decision #2 & #3: Strictly <= 3 most-recently-active NON-SILVER friends in bottom dock!
  const nonSilver = state.people
    .filter((p) => !isSilverPerson(p))
    .sort((a, b) => getPersonLatestActivityMs(b) - getPersonLatestActivityMs(a));
  const featured = nonSilver.slice(0, 3);
  if (!inMoments && state.personId && !featured.some((x) => x.id === state.personId)) {
    const active = currentPerson();
    if (active && !isSilverPerson(active)) {
      if (featured.length < 3) featured.push(active);
      else featured[2] = active;
    }
  }

  strip.innerHTML = featured.map((p) => {
    const isCrystal = p.tier === 'crystal';
    const isGold = p.tier === 'gold';
    const isActive = !inMoments && p.id === state.personId;
    const imgUrl = p.mainPhotoUrl ? sanitizeImageUrl(p.mainPhotoUrl) : '';
    const cls = [
      'dock-seal-btn',
      isActive ? 'is-active' : '',
      isCrystal && !imgUrl ? 'is-crystal-seal' : '',
      isGold && !imgUrl ? 'is-gold-seal' : '',
    ].filter(Boolean).join(' ');
    const tierLbl = TIER_META[p.tier]?.label || '';
    return `<button class="${cls}" data-dock-pid="${escapeHtml(p.id)}" data-tier="${escapeHtml(p.tier)}" type="button" aria-label="切换至${escapeHtml(p.name)}（${escapeHtml(tierLbl)}）" aria-current="${isActive ? 'page' : 'false'}" title="${escapeHtml(p.name)} · ${escapeHtml(tierLbl)}">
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
  if (state.playingVoiceId === recId) {
    stopVoicePlayback({ resetProgress: false });
  }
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
  const isSilver = isSilverPerson(p);
  const hasPhoto = !isSilver && Boolean(p.mainPhotoUrl);
  vp.classList.toggle('is-folio-wings', hasPhoto);

  const recs = sortRecordsChronologically(p.records);
  const seenFactNorms = new Set();
  const facts = (p.facts || []).filter((f) => {
    if (f.faded) return false;
    const norm = normalizeDedupText(f.text);
    if (!norm || seenFactNorms.has(norm)) return false;
    seenFactNorms.add(norm);
    return true;
  });
  const prefTabooFacts = facts.filter(isGenuinePrefOrTabooFact);

  const allMatch = !isSilver
    ? matchStoryExtractedFacts(recs, facts, p.name)
    : { chipsByRecId: new Map(), standaloneFacts: [] };
  const chipsByRecId = allMatch.chipsByRecId;
  const standaloneFacts = allMatch.standaloneFacts;

  const activeFilter = isSilver ? 'all' : (state.folioFilter || 'all');
  const filteredRecs = recs.filter((r) => {
    if (activeFilter === 'fact') {
      const attached = chipsByRecId.get(r.id) || [];
      return attached.some(isGenuinePrefOrTabooFact);
    }
    if (activeFilter === 'dialogue') return r.type === 'voice' || r.type === 'chat' || r.type === 'note';
    if (activeFilter === 'photo') return r.type === 'photo' && Boolean(r.img);
    return true;
  });

  const items = [];
  if (!isSilver && activeFilter === 'fact') {
    filteredRecs.forEach((r) => items.push({ _kind: 'rec', data: r }));
    standaloneFacts.filter(isGenuinePrefOrTabooFact).forEach((f) => items.push({ _kind: 'fact', data: f, id: f.id }));
  } else {
    filteredRecs.forEach((r) => items.push({ _kind: 'rec', data: r }));
    if (!isSilver && activeFilter === 'all') {
      const factsExpanded = state.folioFactsExpandedByPerson.has(p.id);
      const visibleFacts = factsExpanded ? standaloneFacts : standaloneFacts.slice(0, 6);
      visibleFacts.forEach((f) => items.push({ _kind: 'fact', data: f, id: f.id }));
    }
  }

  const filterBarHtml = !isSilver ? `
    <div class="mw-folio-filter-bar mw-folio-filters" role="tablist" aria-label="手帐类型筛选">
      ${[
        ['all', `全部 (${recs.length})`],
        ['fact', `喜好忌口 (${prefTabooFacts.length})`],
        ['dialogue', '对话语音'],
        ['photo', '票根留影'],
      ].map(([key, lbl]) => `
        <button class="mw-folio-filter-pill ${activeFilter === key ? 'is-active' : ''}" data-folio-filter="${key}" role="tab" aria-selected="${activeFilter === key ? 'true' : 'false'}" type="button">${escapeHtml(lbl)}</button>
      `).join('')}
    </div>
  ` : `
    <div class="mw-silver-toolbar mw-silver-actions-bar" role="toolbar" aria-label="银箭证据与维权工具栏">
      <button class="s-btn-primary mw-evidence-upload-btn" id="btnSilverAddEvidence" type="button">📎 添加凭证截图 (转账/水电单/聊天留证)</button>
      <div style="display:flex;gap:8px;width:100%;">
        <button class="s-btn-ghost mw-ledger-open-btn" id="btnSilverDisputeLedger" type="button" style="flex:1;">📄 导出维权时间线清单</button>
        ${!state.silverPinConfigured ? `<button class="s-btn-ghost" id="btnSilverToolbarSetupPin" type="button">🔒 设密码</button>` : ''}
      </div>
    </div>
  `;

  const renderMoreMenuBtn = (recId, label = '卡片更多操作') => (
    `<span class="mw-card-more-wrap"><button class="mw-card-more-btn" data-card-more="${escapeHtml(recId)}" type="button" aria-label="${escapeHtml(label)}" title="编辑 / 改归属 / 收藏 / 删除">⋯</button></span>`
  );

  const renderStoryChipsHtml = (recId) => {
    const chips = chipsByRecId.get(recId);
    if (!chips || !chips.length) return '';
    return `
      <div class="story-memory-chips">
        ${chips.map((lbl) => `<button class="story-memory-chip" data-open-dossier-fact="1" type="button" title="查看提取档案">${escapeHtml(lbl)}</button>`).join('')}
      </div>
    `;
  };

  const GENERIC_VOICE_TITLES = new Set(['语音随记', '随口速记', '随手记', '手帐', '边界留痕']);

  const renderItemCard = (item, idx) => {
    const staggerCls = idx % 2 === 0 ? 'is-stagger-left' : 'is-stagger-right';
    const phase = -(idx * 5 + 1);

    if (item._kind === 'fact') {
      const f = item.data;
      const isTaboo = isGenuineTabooFact(f);
      return `
        <article class="slip-shell kind-fact ${staggerCls}" data-open-dossier-fact="1" tabindex="0" role="button" aria-label="打开人物档案查看记忆：${escapeHtml(f.kind)}，${escapeHtml(f.text.slice(0, 40))}" style="cursor:pointer;">
          <div class="slip-inner">
            ${amMeshHtml(phase)}
            <div class="slip-body">
              <div class="fact-pill-kicker ${isTaboo ? 'is-taboo-kicker' : ''}">
                <span class="fact-pill-dot" aria-hidden="true"></span>
                <span>${escapeHtml(f.kind)}</span>
              </div>
              <div class="fact-pill-text">${escapeHtml(cleanJournalBodyText(f.text))}</div>
            </div>
          </div>
        </article>
      `;
    }

    const rec = item.data;
    if (isSilver || rec.type === 'shield-log') {
      const veiled = isSilverRecordVeiled(p, rec.id);
      const bodyTxt = cleanJournalBodyText(rec.text || rec.summary || (rec.segments && rec.segments.join('')) || rec.caption || '');
      const cleanSilverTitle = cleanJournalBodyText(rec.card_title || '');
      const showSilverTitle = Boolean(
        !veiled
        && cleanSilverTitle
        && !GENERIC_VOICE_TITLES.has(cleanSilverTitle)
        && normalizeDedupText(cleanSilverTitle) !== normalizeDedupText(bodyTxt),
      );
      const displayTxt = veiled ? '边界留痕已收起 · 长虹隐私玻璃保护中' : bodyTxt;
      const safeEvidenceUrl = rec.isEvidence && rec.evidenceMediaUrl ? sanitizeImageUrl(rec.evidenceMediaUrl) : '';
      const hasSilverVoice = Boolean(rec.hasAudio || rec.audioUrl || rec.mediaId);
      const playing = state.playingVoiceId === rec.id;
      const saved = state.voiceProgressById.get(rec.id);
      const prog = playing ? state.voiceProgress : (saved ? saved.progress : 0);
      const silverClock = clampVoicePlaybackClock({
        recDuration: rec.duration,
        savedDuration: saved?.duration,
        currentTime: saved?.currentTime,
        progress: prog,
      });
      if (silverClock.totalSec > 0 && (!rec.duration || rec.duration < silverClock.totalSec)) {
        rec.duration = silverClock.totalSec;
      }
      return `
        <article class="slip-shell kind-silver" data-rec-id="${escapeHtml(rec.id)}">
          <div class="slip-inner">
            <div class="slip-body">
              ${showSilverTitle ? `<div style="font-family:var(--font-serif);font-size:14.5px;font-weight:600;">${escapeHtml(cleanSilverTitle)}</div>` : ''}
              <div class="fluted-veil-box ${veiled ? 'is-veiled' : ''}">
                <div class="fluted-raw-text">${escapeHtml(displayTxt)}</div>
                <div class="fluted-glass-overlay">
                  <span style="font-size:12px;color:#243445;font-weight:500;">${rec.isEvidence ? '加密电子凭证已收起' : (hasSilverVoice ? '语音边界留痕已收起' : '边界留痕已收起')}</span>
                  <button class="fluted-unveil-btn" data-unveil-id="${escapeHtml(rec.id)}" type="button">查看原文</button>
                </div>
              </div>
              ${!veiled && hasSilverVoice ? `
                <div class="voice-bar-row">
                  <button class="voice-play-orb ${playing ? 'is-playing' : ''}" data-play-voice="${escapeHtml(rec.id)}" type="button" aria-label="${playing ? '暂停' : '播放原声留证'}">${playing ? '❚❚' : '▶'}</button>
                  <div class="voice-bars" aria-hidden="true">${buildVoiceBarsHtml(rec)}</div>
                  <span class="voice-dur">${escapeHtml(silverClock.label)}</span>
                </div>
              ` : ''}
              ${rec.isEvidence ? `
                <div class="mw-evidence-grid">
                  <div class="mw-evidence-card mw-evidence-thumb ${veiled ? 'is-veiled' : ''}" data-evidence-toggle="${escapeHtml(rec.id)}">
                    ${!veiled && safeEvidenceUrl ? `<img src="${escapeHtml(safeEvidenceUrl)}" alt="加密电子凭证截图" style="width:100%;max-height:220px;object-fit:contain;border-radius:10px;" />` : `<div style="padding:12px;font-size:12px;opacity:0.8;">📎 电子凭证附件（${veiled ? '解锁后轻触查看原图' : '已加密存证'}）</div>`}
                    ${rec.evidenceSha256 ? `<div class="mw-evidence-sha-badge mw-evidence-sha">🔐 校验码: ${escapeHtml(rec.evidenceSha256.slice(0, 16))}…</div>` : ''}
                    ${rec.evidenceIngestedAt ? `<div class="mw-evidence-ts-badge">🕒 存证: ${escapeHtml(String(rec.evidenceIngestedAt).slice(0, 19).replace('T', ' '))}</div>` : ''}
                  </div>
                </div>
              ` : ''}
              <div class="slip-foot">
                <div style="display:inline-flex;align-items:center;gap:6px;flex-wrap:wrap;">
                  <button class="slip-fav-btn ${rec.fav ? 'is-fav' : ''}" data-fav-id="${escapeHtml(rec.id)}" type="button" aria-label="${rec.fav ? '取消珍藏此留痕' : '珍藏此留痕'}" aria-pressed="${rec.fav ? 'true' : 'false'}">${rec.fav ? '★' : '☆'}</button>
                  ${!veiled ? `<button class="s-pill" data-copy-silver="${escapeHtml(rec.id)}" type="button">复制留痕</button>` : ''}
                  ${!veiled ? `<button class="s-pill" data-reveil-id="${escapeHtml(rec.id)}" type="button">收起留痕</button>` : ''}
                  ${renderMoreMenuBtn(rec.id, '留痕更多操作')}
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
      const rawSegs = rec.segments || [rec.text || ''];
      const segs = rawSegs.map((sg) => cleanJournalBodyText(sg)).filter(Boolean);
      const fullTranscript = segs.join('');
      const cleanVoiceTitle = cleanJournalBodyText(rec.card_title || '');
      const showVoiceTitle = Boolean(
        cleanVoiceTitle
        && !GENERIC_VOICE_TITLES.has(cleanVoiceTitle)
        && normalizeDedupText(cleanVoiceTitle) !== normalizeDedupText(fullTranscript),
      );
      const isLongVoice = fullTranscript.length > 88;
      const isExpandedVoice = state.expandedRecordIds.has(rec.id) || playing;
      const activeSegIdx = rec.hasAudio && prog > 0 && (playing || prog < 1)
        ? Math.min(segs.length - 1, Math.floor(prog * segs.length))
        : -1;
      const clock = clampVoicePlaybackClock({
        recDuration: rec.duration,
        savedDuration: saved?.duration,
        currentTime: saved?.currentTime,
        progress: prog,
      });
      if (clock.totalSec > 0 && (!rec.duration || rec.duration < clock.totalSec)) {
        rec.duration = clock.totalSec;
      }
      return `
        <article class="slip-shell kind-voice ${staggerCls}" data-rec-id="${escapeHtml(rec.id)}" data-voice-card="1">
          <div class="slip-inner">
            ${amMeshHtml(phase)}
            <div class="slip-body">
              <div class="chat-head-row">
                <span class="chat-tag-pill">● ${escapeHtml(rec.date)} · ${rec.hasAudio ? '语音随记' : '随口速记'}</span>
                <div style="display:inline-flex;align-items:center;gap:4px;">
                  <button class="slip-fav-btn ${rec.fav ? 'is-fav' : ''}" data-fav-id="${escapeHtml(rec.id)}" type="button" aria-label="${rec.fav ? '取消珍藏此语音' : '珍藏此语音'}" aria-pressed="${rec.fav ? 'true' : 'false'}">${rec.fav ? '★' : '☆'}</button>
                  ${renderMoreMenuBtn(rec.id, '语音卡片更多操作')}
                </div>
              </div>
              ${showVoiceTitle ? `<div style="font-family:var(--font-serif);font-size:15px;font-weight:600;letter-spacing:0.02em;">${escapeHtml(cleanVoiceTitle)}</div>` : ''}
              <div class="voice-transcript ${isLongVoice && !isExpandedVoice ? 'is-clamped' : ''}">
                ${segs.map((sg, si) => `<span class="voice-seg ${si === activeSegIdx ? 'is-spoken' : ''}">${escapeHtml(sg)}</span>`).join('')}
              </div>
              ${isLongVoice ? `<button class="transcript-expand-btn" data-toggle-expand="${escapeHtml(rec.id)}" type="button" aria-expanded="${isExpandedVoice ? 'true' : 'false'}">${isExpandedVoice ? '收起全文 ▴' : '展开全文 ▾'}</button>` : ''}
              ${rec.hasAudio ? `
                <div class="voice-bar-row">
                  <button class="voice-play-orb ${playing ? 'is-playing' : ''}" data-play-voice="${escapeHtml(rec.id)}" type="button" aria-label="${playing ? '暂停' : '播放语音'}">${playing ? '❚❚' : '▶'}</button>
                  <div class="voice-bars" aria-hidden="true">${buildVoiceBarsHtml(rec)}</div>
                  <span class="voice-dur">${escapeHtml(clock.label)}</span>
                </div>
              ` : ''}
              ${renderStoryChipsHtml(rec.id)}
            </div>
          </div>
        </article>
      `;
    }

    if (rec.type === 'chat') {
      const allMsgs = Array.isArray(rec.messages) ? rec.messages : [];
      const isChatExpanded = state.expandedChatIds.has(rec.id);
      const msgs = isChatExpanded ? allMsgs : allMsgs.slice(0, 6);
      const titleText = cleanJournalBodyText(rec.card_title || rec.tag || '微信对话');
      const titleNorm = normalizeDedupText(titleText);
      const firstBubbleNorm = allMsgs[0]?.text ? normalizeDedupText(allMsgs[0].text) : '';
      const cleanSummary = cleanJournalBodyText(rec.summary || '');
      const summaryNorm = normalizeDedupText(cleanSummary);
      const showSummary = Boolean(
        cleanSummary
        && summaryNorm !== titleNorm
        && (!firstBubbleNorm || summaryNorm !== firstBubbleNorm),
      );
      return `
        <article class="slip-shell kind-chat ${staggerCls}" data-rec-id="${escapeHtml(rec.id)}">
          <div class="slip-inner">
            ${amMeshHtml(phase)}
            <div class="slip-body">
              <div class="chat-head-row">
                <span class="chat-tag-pill">● ${escapeHtml(rec.date)} · 微信归档</span>
                <div style="display:inline-flex;align-items:center;gap:4px;">
                  <button class="slip-fav-btn ${rec.fav ? 'is-fav' : ''}" data-fav-id="${escapeHtml(rec.id)}" type="button" aria-label="${rec.fav ? '取消珍藏此微信记录' : '珍藏此微信记录'}" aria-pressed="${rec.fav ? 'true' : 'false'}">${rec.fav ? '★' : '☆'}</button>
                  ${renderMoreMenuBtn(rec.id, '微信卡片更多操作')}
                </div>
              </div>
              <div style="font-family:var(--font-serif);font-size:15px;font-weight:600;letter-spacing:0.02em;">${escapeHtml(titleText)}</div>
              ${showSummary ? `<div class="chat-takeaway">${escapeHtml(cleanSummary)}</div>` : ''}
              ${msgs.length ? `
                <div class="chat-exchange">
                  ${msgs.map((m) => {
                    const isMe = m.from === '我' || m.sender === 'me' || m.sender === '我' || m.side === 'me' || m.is_target === false;
                    const spk = isMe ? '我' : (m.from && m.from !== 'them' ? m.from : (m.sender && m.sender !== 'them' ? m.sender : p.name));
                    const timeBadge = m.time ? `<em style="font-style:normal;opacity:0.55;font-size:11px;margin-left:4px;">${escapeHtml(m.time)}</em>` : '';
                    return `<div class="chat-msg-row ${isMe ? 'is-me' : ''}"><span class="chat-speaker">${escapeHtml(spk)}${timeBadge}</span><span>${escapeHtml(m.text)}</span></div>`;
                  }).join('')}
                </div>
                ${allMsgs.length > 6 ? `
                  <button class="mw-chat-expand-btn" data-toggle-chat-expand="${escapeHtml(rec.id)}" type="button" aria-expanded="${isChatExpanded ? 'true' : 'false'}">
                    ${isChatExpanded ? `收起部分对话（共 ${allMsgs.length} 条）▴` : `展开全部 ${allMsgs.length} 条对话 ▾`}
                  </button>
                ` : ''}
              ` : `<div class="voice-transcript">${escapeHtml(cleanJournalBodyText(rec.text))}</div>`}
              ${renderStoryChipsHtml(rec.id)}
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
              <div class="voice-transcript">${escapeHtml(cleanJournalBodyText(rec.text))}</div>
              <button class="draft-pencil-hint" data-open-wheel="${escapeHtml(rec.id)}" type="button">
                <span>${escapeHtml(rec.lunar_hint || '待核对日期 ✎ · 轻点选择')}</span>
              </button>
              <div class="slip-foot">
                <div style="display:inline-flex;align-items:center;gap:4px;">
                  <button class="slip-fav-btn ${rec.fav ? 'is-fav' : ''}" data-fav-id="${escapeHtml(rec.id)}" type="button" aria-label="${rec.fav ? '取消珍藏此草稿' : '珍藏此草稿'}" aria-pressed="${rec.fav ? 'true' : 'false'}">${rec.fav ? '★' : '☆'}</button>
                  ${renderMoreMenuBtn(rec.id, '草稿更多操作')}
                </div>
                <span style="font-family:var(--font-mono);">${escapeHtml(rec.date)}</span>
              </div>
            </div>
          </div>
        </article>
      `;
    }

    const noteTxt = cleanJournalBodyText(rec.text || rec.summary || '');
    const cleanCardTitle = cleanJournalBodyText(rec.card_title || '');
    const isLongNote = noteTxt.length > 96;
    const isExpandedNote = state.expandedRecordIds.has(rec.id);
    return `
      <article class="slip-shell kind-note ${staggerCls}" data-rec-id="${escapeHtml(rec.id)}">
        <div class="slip-inner">
          ${amMeshHtml(phase)}
          <div class="slip-body">
            ${cleanCardTitle && normalizeDedupText(cleanCardTitle) !== normalizeDedupText(noteTxt) ? `<div style="font-family:var(--font-serif);font-size:15px;font-weight:600;">${escapeHtml(cleanCardTitle)}</div>` : ''}
            <div class="voice-transcript ${isLongNote && !isExpandedNote ? 'is-clamped' : ''}">${escapeHtml(noteTxt)}</div>
            ${isLongNote ? `<button class="transcript-expand-btn" data-toggle-expand="${escapeHtml(rec.id)}" type="button" aria-expanded="${isExpandedNote ? 'true' : 'false'}">${isExpandedNote ? '收起全文 ▴' : '展开全文 ▾'}</button>` : ''}
            ${renderStoryChipsHtml(rec.id)}
            <div class="slip-foot">
              <div style="display:inline-flex;align-items:center;gap:4px;">
                <button class="slip-fav-btn ${rec.fav ? 'is-fav' : ''}" data-fav-id="${escapeHtml(rec.id)}" type="button" aria-label="${rec.fav ? '取消珍藏此记录' : '珍藏此记录'}" aria-pressed="${rec.fav ? 'true' : 'false'}">${rec.fav ? '★' : '☆'}</button>
                ${renderMoreMenuBtn(rec.id, '手帐卡片更多操作')}
              </div>
              <span style="font-family:var(--font-mono);">${escapeHtml(rec.date)}</span>
            </div>
          </div>
        </div>
      </article>
    `;
  };

  const factsExpanded = state.folioFactsExpandedByPerson.has(p.id);
  const factsToggleHtml = !isSilver && activeFilter === 'all' && standaloneFacts.length > 6
    ? `<button class="folio-facts-toggle-btn is-stagger-left" id="btnToggleFolioFacts" type="button" aria-expanded="${factsExpanded ? 'true' : 'false'}">
         <span>${factsExpanded ? `收起部分独立记忆（共 ${standaloneFacts.length} 项）▴` : `展开全部 ${standaloneFacts.length} 项独立记忆 ▾`}</span>
       </button>`
    : '';

  const PENDING_INBOX_KINDS = new Set([
    'person_disambiguation',
    'new_person_confirm',
    'provisional_person',
    'fact_confirm',
    'fact_conflict',
    'venting_hold',
  ]);
  const scopedOpenInboxList = (state.inboxItems || []).filter((it) => {
    if (!it || !PENDING_INBOX_KINDS.has(it.kind)) return false;
    const belongsToThisPerson = Boolean(
      (it.personId && it.personId === p.id)
      || (!it.personId && (it.personName === p.name || it.mention === p.name)),
    );
    if (isSilver) {
      return Boolean(belongsToThisPerson && state.silverVaultUnlocked);
    }
    if (it.personId || it.personName) {
      return belongsToThisPerson;
    }
    if (it.kind === 'new_person_confirm' || it.kind === 'provisional_person') {
      return it.mention === p.name;
    }
    return false;
  });
  const pendingPrimary = scopedOpenInboxList.find((it) => it.kind !== 'venting_hold') || scopedOpenInboxList[0] || null;
  let whisperText = '';
  if (pendingPrimary) {
    const countSuffix = scopedOpenInboxList.length > 1 ? `（共 ${scopedOpenInboxList.length} 条待核对）` : '';
    if (pendingPrimary.kind === 'person_disambiguation') {
      whisperText = `同名好友待确认「${escapeHtml(p.name)}」${countSuffix} · 轻点归属`;
    } else if (pendingPrimary.kind === 'fact_confirm' || pendingPrimary.kind === 'fact_conflict') {
      whisperText = `待确认档案更新「${escapeHtml(p.name)}」${countSuffix} · 轻点核对`;
    } else if (pendingPrimary.kind === 'venting_hold') {
      const remLabel = formatCoolingRemaining(pendingPrimary.expiresAt, pendingPrimary.createdAt);
      whisperText = `72 小时冷静区暂存 ${scopedOpenInboxList.length} 条（${escapeHtml(remLabel)}）· 轻点查看`;
    } else {
      whisperText = `待确认新人物「${escapeHtml(p.name)}」${countSuffix} · 轻点归属`;
    }
  }
  const whisperHtml = whisperText
    ? `<button class="question-whisper-btn" id="btnQuestionEntry" type="button" aria-label="打开人物名册处理待审核收件箱">
         <span>● ${whisperText}</span>
         <span aria-hidden="true">›</span>
       </button>`
    : '';

  if (!items.length) {
    vp.innerHTML = filterBarHtml + `
      <article class="slip-shell kind-note">
        <div class="slip-inner">
          ${isSilver ? '' : amMeshHtml(-1)}
          <div class="slip-body" style="text-align:center;padding:24px 16px;">
            <div class="voice-transcript">${activeFilter !== 'all' ? '当前筛选分类下暂无记录，可切换回「全部」或轻点「＋」记一笔。' : `「${escapeHtml(p.name)}」的手帐页刚刚翻开，轻点底栏「＋」或麦克风记下第一笔吧。`}</div>
          </div>
        </div>
      </article>
    ` + whisperHtml;
  } else {
    vp.innerHTML = filterBarHtml + items.map((it, i) => renderItemCard(it, i)).join('') + factsToggleHtml + whisperHtml;
  }

  hydrateTicketCardsInContainer(vp, p);

  vp.querySelectorAll('[data-folio-filter]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.folioFilter = btn.dataset.folioFilter || 'all';
      renderFeed();
    });
  });
  vp.querySelector('#btnSilverAddEvidence')?.addEventListener('click', async () => {
    if (isNativeIos() && hasNativeChannel('mwNativeUI')) {
      const res = await pickNativePhoto({
        tier: 'silver',
        purpose: 'silver_evidence',
        maxCount: 9,
        maxPixelSize: 1800,
      });
      if (res && res.ok && !res.cancelled && Array.isArray(res.images) && res.images.length) {
        const files = res.images.map((img, i) => {
          const blob = base64ToBlob(img.base64, img.mimeType || 'image/jpeg');
          return new File([blob], `evidence_${i + 1}.jpg`, { type: img.mimeType || 'image/jpeg' });
        });
        await uploadSilverEvidenceFiles(p, files);
        return;
      }
      if (res && !res.unavailable) return;
    }
    document.getElementById('silverEvidenceFileInput')?.click();
  });
  vp.querySelector('#btnSilverDisputeLedger')?.addEventListener('click', () => openDisputeLedgerModal(p));
  vp.querySelector('#btnSilverToolbarSetupPin')?.addEventListener('click', async () => {
    const ok = await openSilverPinSetupModal({ unlockAfterSetup: false });
    if (ok) {
      renderFeed();
      showToast('✓ 已设置银箭独立保护密码');
    }
  });

  vp.querySelectorAll('[data-open-ticket], [data-open-lb]').forEach((el) => {
    const recId = el.dataset.openTicket || el.dataset.openLb;
    const activateTicket = (e) => {
      if (e?.target?.closest?.('[data-quick-bg-mat]') || e?.target?.closest?.('[data-fav-id]') || e?.target?.closest?.('[data-card-more]')) return;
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
  vp.querySelectorAll('[data-toggle-chat-expand]').forEach((btn) => btn.addEventListener('click', (e) => {
    e.stopPropagation();
    const rid = btn.dataset.toggleChatExpand;
    if (state.expandedChatIds.has(rid)) state.expandedChatIds.delete(rid);
    else state.expandedChatIds.add(rid);
    renderFeed();
  }));
  vp.querySelectorAll('[data-fav-id]').forEach((el) => el.addEventListener('click', (e) => {
    e.stopPropagation();
    toggleMaterialFavorite(p, el.dataset.favId);
  }));
  vp.querySelectorAll('[data-card-more]').forEach((el) => el.addEventListener('click', (e) => {
    e.stopPropagation();
    openCardActionSheet(p, el.dataset.cardMore, 'menu');
  }));
  vp.querySelectorAll('[data-unveil-id], [data-evidence-toggle]').forEach((el) => el.addEventListener('click', async () => {
    const rid = el.dataset.unveilId || el.dataset.evidenceToggle;
    if (!rid) return;
    if (!state.silverVaultUnlocked) {
      const ok = await ensureSilverPinUnlocked();
      if (!ok) return;
    }
    state.unveiledIds.add(rid);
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
      state.dirInboxExpanded = true;
      openDirectorySheet(false);
      setTimeout(() => {
        document.getElementById('dirInboxAnchor')?.scrollIntoView({ behavior: state.reduceMotion ? 'instant' : 'smooth', block: 'start' });
      }, 80);
    });
  }
}

function isSyntheticFactBackingRecord(rec, p) {
  if (!rec) return false;
  if (rec.type === 'fact' || rec.rawKind === 'fact') return true;
  if (rec.rawKind !== 'note' || rec.isEvidence || rec.hasMedia) return false;
  const meta = rec.cardMeta || {};
  if (meta.dateLabel || meta.tag || meta.sourceCaptureId || meta.source_capture_id) return false;
  const normBody = normalizeDedupText(rec.text || rec.summary || '');
  if (!normBody) return false;
  return Boolean(
    p && Array.isArray(p.facts)
    && p.facts.some((f) => normalizeDedupText(f.text) === normBody),
  );
}

function renderSeasonFeed(vp, p) {
  vp.classList.remove('is-folio-wings');
  const isSilver = isSilverPerson(p);
  const datedRecs = (p.records || []).filter((r) => !isSyntheticFactBackingRecord(r, p));
  const recs = sortRecordsChronologically(datedRecs.length ? datedRecs : p.records);

  if (!recs.length) {
    vp.innerHTML = `
      <article class="slip-shell kind-note season-empty-card">
        <div class="slip-inner">
          ${isSilver ? '' : amMeshHtml(-2)}
          <div class="slip-body" style="text-align:center;padding:28px 18px;gap:10px;">
            <div style="font-family:var(--font-serif);font-size:15.5px;font-weight:600;">「${escapeHtml(p.name)}」的拾光册尚在留白</div>
            <div style="font-size:12.5px;opacity:0.74;line-height:1.6;">记下第一段文字、语音、微信对话或生活留影，心络会按真实发生月份为你装订成册。</div>
            <button class="s-pill is-active" id="btnSeasonEmptyCapture" type="button" style="align-self:center;margin-top:4px;">＋ 记下第一笔</button>
          </div>
        </div>
      </article>
    `;
    vp.querySelector('#btnSeasonEmptyCapture')?.addEventListener('click', () => openCaptureSheet());
    return;
  }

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
      const isInlineOpen = state.seasonExpandedIds.has(rec.id);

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
            <div class="slip-shell season-tile-shell kind-silver" data-s-open="${escapeHtml(rec.id)}" tabindex="0" role="button" aria-label="${escapeHtml(rec.date)} 银箭边界留痕（已收起）">
              <div class="slip-inner season-tile">
                <div class="slip-body" style="height:100%;justify-content:space-between;gap:8px;">
                  <span style="font-size:11px;opacity:0.84;font-family:var(--font-mono);">${escapeHtml(rec.date)} · 银箭留痕</span>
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
          <div class="slip-shell season-tile-shell kind-silver ${isInlineOpen ? 'is-featured' : ''}" data-s-open="${escapeHtml(rec.id)}" tabindex="0" role="button" aria-expanded="${isInlineOpen ? 'true' : 'false'}">
            <div class="slip-inner season-tile">
              <div class="slip-body" style="height:100%;justify-content:space-between;">
                <div class="season-tile-head">
                  <span class="season-tile-meta">${escapeHtml(rec.date)} · 留痕</span>
                  <button class="s-pill season-tile-toggle" data-reveil-season="${escapeHtml(rec.id)}" type="button">收起</button>
                </div>
                <div style="font-family:var(--font-serif);font-size:13px;line-height:1.55;">${escapeHtml(isInlineOpen ? stripMachinePrefixes(txt) : truncateBalancedText(stripMachinePrefixes(txt), 48))}</div>
              </div>
            </div>
          </div>
        `;
      }
      const shortSeasonTag = rec.type === 'voice'
        ? '语音'
        : (rec.type === 'chat' ? '微信' : (rec.type === 'draft' ? '待核' : '手帐'));
      const cleanTxt = stripMachinePrefixes(txt);
      return `
        <div class="slip-shell season-tile-shell kind-${rec.type === 'voice' ? 'voice' : 'chat'} ${isInlineOpen ? 'is-featured' : ''}" data-s-open="${escapeHtml(rec.id)}" tabindex="0" role="button" aria-expanded="${isInlineOpen ? 'true' : 'false'}" aria-label="${escapeHtml(rec.date)} ${escapeHtml(shortSeasonTag)}：${escapeHtml(cleanTxt.slice(0, 36))}">
          <div class="slip-inner season-tile">
            ${amMeshHtml(-(idx * 3 + 2))}
            <div class="slip-body" style="height:100%;justify-content:space-between;gap:8px;">
              <div class="season-tile-head">
                <span class="season-tile-meta">${escapeHtml(rec.date)} · ${escapeHtml(shortSeasonTag)}</span>
                <span class="season-tile-toggle">${isInlineOpen ? '收起 ▴' : '展开 ▾'}</span>
              </div>
              <div style="font-family:var(--font-serif);font-size:13px;line-height:1.56;">${escapeHtml(isInlineOpen ? cleanTxt : truncateBalancedText(cleanTxt, 48))}</div>
              ${isInlineOpen ? `<button class="s-pill" data-season-jump-folio="${escapeHtml(rec.id)}" type="button" style="align-self:flex-start;">在纸页中定位 ↗</button>` : ''}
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
    btn.addEventListener('click', async (e) => {
      e.stopPropagation();
      if (!state.silverVaultUnlocked) {
        const ok = await ensureSilverPinUnlocked();
        if (!ok) return;
      }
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
  vp.querySelectorAll('[data-season-jump-folio]').forEach((btn) => {
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      jumpToRecord(btn.dataset.seasonJumpFolio, p.id);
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
      if (e?.target?.closest?.('[data-unveil-season]') || e?.target?.closest?.('[data-reveil-season]') || e?.target?.closest?.('[data-season-jump-folio]')) return;
      // UX-P1-02: Expand/collapse non-photo tiles inline inside 拾光 instead of unexpectedly bouncing to 纸页!
      const rid = el.dataset.sOpen;
      if (state.seasonExpandedIds.has(rid)) state.seasonExpandedIds.delete(rid);
      else state.seasonExpandedIds.add(rid);
      renderFeed();
    };
    el.addEventListener('click', activateTile);
    makeKeyboardActivatable(el, activateTile);
  });
}

function renderMomentsFeed(vp) {
  vp.classList.remove('is-folio-wings');
  const nonSilverPeople = state.people.filter((p) => !isSilverPerson(p));
  const now = new Date();
  const todayMid = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();

  // 1. Gather upcoming 30-day birthdays, reminders & promises across ALL non-Silver friends
  const upcomingCares = [];
  nonSilverPeople.forEach((person) => {
    (person.care_days || []).forEach((cd) => {
      if (cd.done) return;
      let diffDays = 14;
      if (cd.eventDate && /^\d{4}-\d{2}-\d{2}/.test(cd.eventDate)) {
        const dt = new Date(`${cd.eventDate.slice(0, 10)}T00:00:00`).getTime();
        if (Number.isFinite(dt)) diffDays = Math.round((dt - todayMid) / 86400000);
      }
      if (diffDays >= -1 && diffDays <= 45) {
        upcomingCares.push({
          person,
          title: cd.title,
          dateLabel: cd.date_label,
          daysLeft: cd.days_left,
          sortDays: diffDays,
        });
      }
    });
  });
  upcomingCares.sort((a, b) => a.sortDays - b.sortDays);

  // 2. Gather chronological cross-friend moments across ALL non-Silver friends (prioritize real dated memories over undated fact rows)
  const crossMoments = [];
  const fallbackFactMoments = [];
  nonSilverPeople.forEach((person) => {
    (person.records || []).forEach((rec) => {
      const entry = {
        person,
        rec,
        sortKey: getRecordSortKey(rec),
      };
      if (isSyntheticFactBackingRecord(rec, person)) {
        fallbackFactMoments.push(entry);
      } else {
        crossMoments.push(entry);
      }
    });
  });
  if (!crossMoments.length && fallbackFactMoments.length) {
    crossMoments.push(...fallbackFactMoments);
  }
  crossMoments.sort((a, b) => compareRecordsChronologically(a.rec, b.rec));

  const hasDemo = Boolean(state.authCapabilities?.devQuickLoginEnabled)
    && state.people.some((p) => p.isDemoSeed === true);

  vp.innerHTML = `
    <div class="mw-moments-view mw-moments-stream" style="padding-top:68px;display:flex;flex-direction:column;gap:12px;">
      <div class="s-card" style="gap:6px;">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;">
          <div>
            <h2 style="font-family:var(--font-serif);font-size:20px;margin:0;">🌐 友圈近况</h2>
            <div style="font-size:12px;opacity:0.76;margin-top:2px;">跨好友最新动态与未来 30 天记挂（${nonSilverPeople.length} 位好友）</div>
          </div>
          <button class="s-pill is-active" id="btnMomentsAskGlobalCupid" type="button">✦ 问全局丘比特</button>
        </div>
      </div>

      ${upcomingCares.length ? `
        <section class="s-card mw-moments-care-strip" aria-label="未来30天记挂日程">
          <div class="s-label"><span>🗓 未来 30 天近期记挂</span><span>${upcomingCares.length} 项</span></div>
          <div style="display:flex;flex-direction:column;gap:8px;">
            ${upcomingCares.slice(0, 8).map((uc) => {
              const cleanCareTitle = deStutterReminderTitle(uc.title, uc.person.name, uc.dateLabel);
              return `
                <button class="mw-premeet-pill is-care mw-moments-care-chip" data-moment-care-pid="${escapeHtml(uc.person.id)}" type="button">
                  <span class="mw-moments-care-main"><strong>${escapeHtml(uc.person.name)}</strong> · ${escapeHtml(uc.dateLabel)} · ${escapeHtml(truncateBalancedText(cleanCareTitle, 20))}</span>
                  <span class="mw-moments-care-days">${escapeHtml(uc.daysLeft)}</span>
                </button>
              `;
            }).join('')}
          </div>
        </section>
      ` : ''}

      ${crossMoments.length ? crossMoments.slice(0, 40).map(({ person, rec }) => {
        const imgUrl = person.mainPhotoUrl ? sanitizeImageUrl(person.mainPhotoUrl) : '';
        const recImg = rec.type === 'photo' && rec.img ? sanitizeImageUrl(rec.img) : '';
        const rawSnippet = rec.backText || rec.caption || (rec.messages && rec.messages[0]?.text) || rec.summary || rec.text || '';
        const snippet = cleanJournalBodyText(rawSnippet);
        const cleanTitle = cleanJournalBodyText(rec.card_title || '');
        const cleanTag = normalizeConsumerTag(rec.tag, '手帐');
        const showMomentTitle = Boolean(
          cleanTitle
          && !['语音随记', '手帐', '随手记', '随口速记'].includes(cleanTitle)
          && normalizeDedupText(cleanTitle) !== normalizeDedupText(snippet),
        );
        return `
          <article class="s-card mw-moments-card mw-moment-card" data-moment-pid="${escapeHtml(person.id)}" data-moment-rid="${escapeHtml(rec.id)}" data-moment-photo="${recImg ? '1' : ''}" tabindex="0" role="button" style="cursor:pointer;gap:8px;">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;">
              <span class="mw-moments-person-badge" style="display:inline-flex;align-items:center;gap:8px;">
                <span class="dir-avatar" style="width:28px;height:28px;font-size:12px;">${imgUrl ? `<img src="${escapeHtml(imgUrl)}" alt="" />` : escapeHtml(person.initial)}</span>
                <strong style="font-size:14px;">${escapeHtml(person.name)}</strong>
                <span style="font-size:11.5px;opacity:0.7;">${escapeHtml(cleanTag)}</span>
              </span>
              <span style="font-family:var(--font-mono);font-size:11.5px;opacity:0.72;">${escapeHtml(parseRecordIsoDate(rec) || rec.date || '')}</span>
            </div>
            ${recImg ? `<img src="${escapeHtml(recImg)}" alt="${escapeHtml(cleanTitle || '留影')}" style="width:100%;max-height:190px;object-fit:cover;border-radius:12px;" />` : ''}
            ${showMomentTitle ? `<div style="font-family:var(--font-serif);font-size:14.5px;font-weight:600;">${escapeHtml(cleanTitle)}</div>` : ''}
            <div style="font-size:13.5px;line-height:1.58;">${escapeHtml(truncateBalancedText(snippet, 110))}</div>
          </article>
        `;
      }).join('') : `
        <div class="s-card" style="text-align:center;padding:24px;">
          <div style="font-size:14px;">还没有跨好友近况，轻点底部「＋」或「🎙」随手记下第一条吧。</div>
        </div>
      `}

      ${hasDemo ? `
        <div style="display:flex;justify-content:center;padding:6px 0 18px;">
          <button class="s-btn-ghost" id="btnMomentsClearDemo" type="button">🧹 清空示范数据</button>
        </div>
      ` : ''}
    </div>
  `;

  vp.querySelector('#btnMomentsAskGlobalCupid')?.addEventListener('click', () => openCupid('global'));
  vp.querySelector('#btnMomentsClearDemo')?.addEventListener('click', clearDemoDataFromBackend);
  vp.querySelectorAll('[data-moment-care-pid]').forEach((btn) => {
    btn.addEventListener('click', () => {
      selectPerson(btn.dataset.momentCarePid);
      openDossierSheet();
    });
  });
  vp.querySelectorAll('[data-moment-pid]').forEach((card) => {
    const go = () => {
      const pid = card.dataset.momentPid;
      const rid = card.dataset.momentRid;
      const isPhoto = card.dataset.momentPhoto === '1';
      selectPerson(pid);
      if (isPhoto && rid) {
        openTicketModalById(rid);
      } else if (rid) {
        jumpToRecord(rid, pid);
      }
    };
    card.addEventListener('click', go);
    makeKeyboardActivatable(card, go);
  });
}

function renderFeed() {
  const vp = document.getElementById('feedViewport');
  if (!vp) return;
  if (state.scale === 'rings') state.scale = 'folio';
  if (state.scale === 'moments') {
    renderTopAndMasthead();
    renderMomentsFeed(vp);
    return;
  }
  const p = currentPerson();
  if (!p) return;
  renderTopAndMasthead();
  if (state.scale === 'season') renderSeasonFeed(vp, p);
  else renderFolioFeed(vp, p);
}

let voiceAudioEl = null;
let voiceAudioWired = false;

function syncKnownAudioDuration(recId, rawDurationSec) {
  if (!recId || !Number.isFinite(rawDurationSec) || rawDurationSec <= 0) return 0;
  const rounded = Math.max(1, Math.round(rawDurationSec));
  const rec = findVoiceRecordById(recId);
  if (rec) {
    rec.duration = Math.max(Number(rec.duration || 0), rounded);
  }
  const prev = state.voiceProgressById.get(recId);
  if (prev) {
    const nextTotal = Math.max(Number(prev.duration || 0), rounded);
    const nextCur = Math.min(nextTotal, Math.max(0, Number(prev.currentTime || 0)));
    state.voiceProgressById.set(recId, {
      progress: nextTotal > 0 ? Math.max(0, Math.min(1, nextCur / nextTotal)) : prev.progress,
      currentTime: nextCur,
      duration: nextTotal,
    });
  }
  return rounded;
}

function getVoiceAudioEl() {
  if (!voiceAudioEl) {
    voiceAudioEl = document.getElementById('mwVoicePlayer') || new Audio();
  }
  if (!voiceAudioWired && voiceAudioEl) {
    voiceAudioWired = true;
    const onDurationMeta = () => {
      const recId = voiceAudioEl.getAttribute('data-rec-id') || state.playingVoiceId;
      if (!recId) return;
      if (Number.isFinite(voiceAudioEl.duration) && voiceAudioEl.duration > 0) {
        syncKnownAudioDuration(recId, voiceAudioEl.duration);
        syncVoiceCardDomInPlace(recId);
      }
    };
    voiceAudioEl.addEventListener('loadedmetadata', onDurationMeta);
    voiceAudioEl.addEventListener('durationchange', onDurationMeta);
    voiceAudioEl.addEventListener('timeupdate', () => {
      const recId = state.playingVoiceId;
      if (!recId) return;
      const rec = findVoiceRecordById(recId);
      if (!rec || !rec.hasAudio) return;
      const liveDur = Number.isFinite(voiceAudioEl.duration) && voiceAudioEl.duration > 0
        ? syncKnownAudioDuration(recId, voiceAudioEl.duration)
        : 0;
      const fallbackDur = Math.max(1, Number(rec.duration || liveDur || 1));
      const rawCur = Math.max(0, voiceAudioEl.currentTime || 0);
      const total = Math.max(liveDur || fallbackDur, Math.ceil(rawCur));
      if (!rec.duration || rec.duration < total) {
        rec.duration = total;
      }
      const cur = Math.min(total, rawCur);
      const prog = Math.max(0, Math.min(1, cur / total));
      state.voiceProgress = prog;
      state.voiceProgressById.set(recId, { progress: prog, currentTime: cur, duration: total });
      syncVoiceCardDomInPlace(recId);
    });
    voiceAudioEl.addEventListener('ended', () => {
      const recId = state.playingVoiceId;
      if (recId && Number.isFinite(voiceAudioEl.duration) && voiceAudioEl.duration > 0) {
        syncKnownAudioDuration(recId, voiceAudioEl.duration);
      }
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
  if (!recId) return null;
  const p = currentPerson();
  if (p) {
    const hit = (p.records || []).find((r) => r.id === recId);
    if (hit) return hit;
  }
  for (const person of state.people) {
    const hit = (person.records || []).find((r) => r.id === recId);
    if (hit) return hit;
  }
  return null;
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
  const clock = clampVoicePlaybackClock({
    recDuration: rec?.duration,
    savedDuration: saved?.duration,
    currentTime: saved?.currentTime,
    progress: prog,
  });
  if (rec && clock.totalSec > 0 && (!rec.duration || rec.duration < clock.totalSec)) {
    rec.duration = clock.totalSec;
  }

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
    durEl.textContent = clock.label;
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
  const totalSec = Math.max(4, Number(rec.duration || 12));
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

  // Pause active card while preserving exact clamped playback progress
  if (state.playingVoiceId === recId) {
    const saved = state.voiceProgressById.get(recId);
    if (rec.hasAudio && voiceAudioEl && Number.isFinite(voiceAudioEl.currentTime)) {
      const liveDur = Number.isFinite(voiceAudioEl.duration) && voiceAudioEl.duration > 0
        ? syncKnownAudioDuration(recId, voiceAudioEl.duration)
        : 0;
      const rawCur = Math.max(0, voiceAudioEl.currentTime);
      const total = Math.max(liveDur || Number(rec.duration || 1), Math.ceil(rawCur), 1);
      rec.duration = Math.max(Number(rec.duration || 0), total);
      const cur = Math.min(total, rawCur);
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
  state.folioFilter = 'all';
  state.seasonExpandedIds.clear();
  state.heroCollapseMode = 'default';
  state.heroManualExpanded = false;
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
    showToast('银箭模式严格零照片以守护心理边界');
    return;
  }
  try {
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
      showToast('✦ 已设为人物背景并融入相片光影色彩');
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
    showToast('银箭模式严格零照片以守护心理边界');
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
      showToast('✦ 已更新背景相片并融入光影色彩');
    }
  } catch (err) {
    showToast(err.message || '上传背景摄影失败');
  }
}

async function switchPersonTier(tier) {
  closeArrowPopover();
  const p = currentPerson();
  if (!p || p.tier === tier) return;

  // UX-P0-02: Mandatory confirmation dialog before entering Silver Shield + soft-vault assurance!
  if (tier === 'silver' && p.tier !== 'silver') {
    const ok = await openConfirmModal({
      title: `🛡 将「${p.name}」切入银箭边界档案夹`,
      description: '切换为银箭模式后，主页肖像与底栏快捷头像将立即隐身遮蔽（原主图将加密封存于金库，切回金箭或水晶箭即可自动无损恢复，绝不物理粉碎）。确认切换？',
      confirmLabel: '确认切入银箭',
      cancelLabel: '保留当前级别',
      danger: false,
    });
    if (!ok) return;
  }

  try {
    const updated = await apiJson(`/persons/${p.id}/tier`, {
      method: 'PATCH',
      headers: { 'If-Match': `"${p.version}"` },
      body: { tier, purgeMedia: false },
    });
    if (updated) {
      if (tier === 'silver') {
        p.tier = 'silver';
        p.arrow = 'silver';
        p.shield = true;
        p.mainPhotoUrl = null;
        p.rawMainPhotoUrl = null;
        p.subPhotoUrl = null;
        p.activeHeroMaterialId = null;
        p.backgroundHidden = false;
        bumpPhotoCacheGen(p.id);
        syncChromaForPerson(p);
        renderTriDockSeals();
        renderFeed();
      } else {
        bumpPhotoCacheGen(p.id);
      }
      await refreshBootstrap({ keepPersonId: true });
      const restoredNote = tier !== 'silver' && currentPerson()?.mainPhotoUrl ? '（已自动无损恢复封存主图）' : '';
      showToast(`已将「${p.name}」切换为 ${TIER_META[tier].full}${restoredNote}`);
    }
  } catch (err) {
    showToast(err.message || '切换关系级别失败');
  }
}

/* ============================================================================
   7. SCENE 6: DUAL-SCOPE (PERSON | GLOBAL) CUPID COMPANION + WRITEBACK + CITE PEEK
   ============================================================================ */
const GLOBAL_CUPID_THREAD_KEY = '__global__';
const GLOBAL_CUPID_STARTERS = [
  '最近想约朋友们聚聚，吃什么或安排什么合适？',
  '帮我看看近期有哪些朋友的重要日子或记挂的事？',
  '最近大家各自在忙什么近况？帮我串起来看看',
];

function autoResizeCupidInput(el = null) {
  const inp = el || document.getElementById('cupidChatInput');
  if (!inp) return;
  inp.style.height = 'auto';
  const nextH = Math.min(156, Math.max(34, inp.scrollHeight || 34));
  inp.style.height = `${nextH}px`;
}

function formatCupidRefLabels(person, refIds) {
  if (!Array.isArray(refIds) || !refIds.length) return '';
  const labels = refIds.map((rid) => {
    let rec = person && Array.isArray(person.records)
      ? person.records.find((r) => r.id === rid)
      : null;
    let ownerName = '';
    if (!rec) {
      for (const cand of state.people) {
        const hit = (cand.records || []).find((r) => r.id === rid);
        if (hit) {
          rec = hit;
          if (!person && !isSilverPerson(cand)) ownerName = cand.name || '';
          break;
        }
      }
    }
    if (rec) {
      const cleanTag = normalizeConsumerTag(rec.tag, '手帐');
      return ownerName ? `${ownerName} · ${rec.date} ${cleanTag}` : `${rec.date} ${cleanTag}`;
    }
    return '手帐原件';
  });
  return [...new Set(labels)].join('、');
}

function isCupidPromptQuestion(text) {
  const s = String(text || '').trim();
  if (!s) return false;
  if (/[？?]$/.test(s)) return true;
  if (/(帮我|请问|怎么|如何|什么|哪些|谁|能否|可以吗|要不要|是不是|起草|拟一|理一下|准备|分析|聊聊|说说|盘点)/.test(s)) {
    return true;
  }
  return false;
}

function markCupidPromptAsked(threadKey, promptText) {
  const key = String(promptText || '').trim();
  if (!threadKey || !key) return;
  if (threadKey === GLOBAL_CUPID_THREAD_KEY) {
    state.globalCupidAskedPrompts.add(key);
    return;
  }
  let bucket = state.cupidAskedPromptsByPerson.get(threadKey);
  if (!bucket) {
    bucket = new Set();
    state.cupidAskedPromptsByPerson.set(threadKey, bucket);
  }
  bucket.add(key);
}

function isCupidNearBottom(el, threshold = 80) {
  if (!el) return true;
  return (el.scrollHeight - el.scrollTop - el.clientHeight) < threshold;
}

function getActiveCupidThreadKey() {
  if (state.cupidScope === 'global' || !currentPerson()) return GLOBAL_CUPID_THREAD_KEY;
  return currentPerson().id;
}

function syncCupidScopeHeaderUi() {
  const p = currentPerson();
  const isGlobal = state.cupidScope === 'global' || !p;
  const cupidEl = document.getElementById('cupidFullscreen');
  const hasPhoto = !isGlobal && p && !isSilverPerson(p) && Boolean(p.mainPhotoUrl);
  if (cupidEl) {
    cupidEl.setAttribute('data-cupid-scope', isGlobal ? 'global' : 'person');
    cupidEl.setAttribute('data-arrow', isGlobal ? 'gold' : (p?.tier || 'gold'));
    cupidEl.setAttribute('data-has-photo', hasPhoto ? 'true' : 'false');
  }
  const personBtn = document.getElementById('btnCupidScopePerson');
  const globalBtn = document.getElementById('btnCupidScopeGlobal');
  if (personBtn) {
    personBtn.disabled = !p;
    personBtn.classList.toggle('is-active', !isGlobal);
    personBtn.setAttribute('aria-selected', !isGlobal ? 'true' : 'false');
    personBtn.textContent = p ? `当前：${p.name.slice(0, 6)}` : '当前好友';
  }
  if (globalBtn) {
    globalBtn.classList.toggle('is-active', isGlobal);
    globalBtn.setAttribute('aria-selected', isGlobal ? 'true' : 'false');
  }

  const headTitle = document.getElementById('cupidHeadTitle');
  const tierImg = document.getElementById('cupidHeadTierImg');
  const matCount = document.getElementById('cupidMatCount');
  const drawerBtn = document.getElementById('btnToggleMatDrawer');
  const plusBtn = document.getElementById('btnCupidPlusMat');

  if (isGlobal) {
    if (headTitle) headTitle.textContent = '丘比特 · 全局友圈';
    if (tierImg) tierImg.src = ARROW_PINS.gold;
    const nonSilverPeople = state.people.filter((x) => !isSilverPerson(x));
    const totalRecs = nonSilverPeople.reduce((acc, x) => acc + (x.records?.length || 0), 0);
    if (matCount) matCount.textContent = `全库 ${totalRecs}`;
    if (drawerBtn) drawerBtn.hidden = !nonSilverPeople.length && !p;
    if (plusBtn) plusBtn.hidden = !nonSilverPeople.length && !p;
  } else if (p) {
    if (headTitle) headTitle.textContent = p.tier === 'silver' ? `${p.name} · 银箭` : `丘比特 · ${p.name}`;
    if (tierImg) tierImg.src = ARROW_PINS[p.tier] || ARROW_PINS.gold;
    if (matCount) matCount.textContent = `手帐 ${p.records.length}`;
    if (drawerBtn) drawerBtn.hidden = false;
    if (plusBtn) plusBtn.hidden = false;
  }
}

function syncCupidComposerState() {
  const activeKey = getActiveCupidThreadKey();
  const isThisThinking = Boolean(
    state.cupidThinking && state.cupidActiveStreamPersonId === activeKey,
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

async function loadCupidThreadHistory(threadKey) {
  if (state.cupidLoaded.has(threadKey)) return;
  const epoch = state.sessionEpoch;
  const p = threadKey === GLOBAL_CUPID_THREAD_KEY ? null : state.people.find((x) => x.id === threadKey);
  const endpoint = threadKey === GLOBAL_CUPID_THREAD_KEY
    ? '/companion/global/chat/messages?limit=50&order=asc'
    : `/persons/${threadKey}/chat/messages?limit=50&order=asc`;
  try {
    const page = await apiJson(endpoint);
    if (epoch !== state.sessionEpoch) return;
    const msgs = (page && Array.isArray(page.items)) ? page.items : [];
    const mapped = msgs.map((m) => {
      const safetyCategory = m.safetyCategory || m.safety_category || 'normal';
      const rawCrisis = m.crisisCard || m.crisis_card || null;
      const isCrisisRole = m.role !== 'user' && (Boolean(rawCrisis) || safetyCategory === 'crisis' || safetyCategory === 'violence_victim');
      const refIds = Array.isArray(m.referencedMaterialIds)
        ? m.referencedMaterialIds
        : (Array.isArray(m.referenced_material_ids) ? m.referenced_material_ids : []);
      const role = m.role === 'user' ? 'user' : 'ai';
      if (role === 'user' && m.content) {
        markCupidPromptAsked(threadKey, m.content);
      }
      const wb = Array.isArray(m.writebackFacts)
        ? m.writebackFacts
        : (Array.isArray(m.writeback_facts) ? m.writeback_facts : []);
      const cSteps = Array.isArray(m.commentarySteps)
        ? m.commentarySteps
        : (Array.isArray(m.commentary_steps) ? m.commentary_steps : []);
      const pCards = Array.isArray(m.proposedCards)
        ? m.proposedCards
        : (Array.isArray(m.proposed_cards) ? m.proposed_cards : []);
      return {
        id: m.id,
        role,
        text: m.content || '',
        refs: role === 'user' ? formatCupidRefLabels(p, refIds) : '',
        referencedMaterialIds: refIds,
        whisper: m.whisperNote || '',
        perspectives: p && p.tier === 'gold' && Array.isArray(m.perspectives) ? m.perspectives : [],
        citations: Array.isArray(m.citations) ? m.citations : [],
        suggestions: Array.isArray(m.suggestions) ? m.suggestions : [],
        commentarySteps: cSteps,
        proposedCards: pCards,
        writebackFacts: wb,
        safetyCategory,
        crisis: isCrisisRole ? normalizeCrisisCard(rawCrisis, safetyCategory, m.content || '') : null,
        isFallback: Boolean(m.degraded || m.fallback || m.isFallback),
      };
    });
    if (threadKey === GLOBAL_CUPID_THREAD_KEY) {
      state.globalCupidMessages = mapped;
    } else {
      state.cupidMessages[threadKey] = mapped;
    }
    state.cupidLoaded.add(threadKey);
    if (getActiveCupidThreadKey() === threadKey && document.getElementById('cupidFullscreen')?.classList.contains('is-open')) {
      renderCupidChat({ forceScroll: true });
    }
  } catch (err) {
    logDebugError('loadCupidThreadHistory', err);
  }
}

async function setCupidScope(nextScope) {
  const p = currentPerson();
  const resolved = (!p || nextScope === 'global') ? 'global' : 'person';
  if (state.cupidScope === resolved) return;
  abortCupidStream('scope_switch');
  closeCitePeekDrawer();
  state.cupidClearConfirmOpen = false;
  state.cupidAttachedIds.clear();
  state.cupidScope = resolved;
  syncCupidScopeHeaderUi();
  renderMatDrawer();
  renderCupidChat({ forceScroll: true });
  loadCompanionSparks({ force: false });
  await loadCupidThreadHistory(getActiveCupidThreadKey());
}

async function openCupid(requestedScope = null) {
  const p = currentPerson();
  if (requestedScope === 'global' || !p || state.scale === 'moments') {
    state.cupidScope = 'global';
  } else if (requestedScope === 'person') {
    state.cupidScope = 'person';
  } else if (!['person', 'global'].includes(state.cupidScope)) {
    state.cupidScope = p ? 'person' : 'global';
  }

  stopVoicePlayback({ resetProgress: true });
  closeArrowPopover();
  closeAllSheets();
  closeSpotlight();
  closeCitePeekDrawer();
  state.cupidClearConfirmOpen = false;
  const staleToast = document.getElementById('toastPill');
  if (staleToast) staleToast.classList.remove('is-show');

  const cupidEl = document.getElementById('cupidFullscreen');
  if (cupidEl) {
    cupidEl.classList.add('is-open');
  }
  syncCupidScopeHeaderUi();

  const chatInput = document.getElementById('cupidChatInput');
  if (chatInput) {
    autoResizeCupidInput(chatInput);
  }
  renderFluidOrbToCanvas(document.getElementById('cupidHeadCanvas'), 32);
  syncModalAriaState();
  syncNativeStatusBar();
  renderMatDrawer();
  renderCupidChat({ forceScroll: true });

  if (state.aiConsent === null && state.session?.accessToken) {
    const epoch = state.sessionEpoch;
    apiJson('/me/ai-consent', { skipClearOffline: true })
      .then((res) => {
        if (epoch !== state.sessionEpoch || !res) return;
        state.aiConsent = res;
        if (document.getElementById('cupidFullscreen')?.classList.contains('is-open')) {
          renderCupidChat({ preserveScroll: true });
        }
      })
      .catch((err) => logDebugError('openCupid.aiConsent', err));
  }
  loadCompanionSparks({ force: false });
  await loadCupidThreadHistory(getActiveCupidThreadKey());
}

function populateCupidInputFromDictation(inp, nextText) {
  if (!inp || !nextText) return;
  inp.value = nextText;
  autoResizeCupidInput(inp);
  inp.scrollTop = inp.scrollHeight;
}

function syncCupidVoiceBtnUi() {
  const btn = document.getElementById('btnCupidVoice');
  if (!btn) return;
  if (!btn._defaultMicHtml) {
    btn._defaultMicHtml = btn.innerHTML;
  }
  const cv = state.cupidVoice;
  const preparing = Boolean(cv.preparing && !cv.recording);
  const recording = Boolean(cv.recording);
  const transcribing = Boolean(cv.transcribing);
  btn.disabled = transcribing;
  btn.classList.toggle('is-recording', recording);
  btn.classList.toggle('is-transcribing', transcribing);
  btn.setAttribute('aria-pressed', (recording || preparing) ? 'true' : 'false');
  btn.setAttribute(
    'aria-label',
    transcribing
      ? '正在转写语音'
      : (recording || preparing ? '结束语音提问' : '语音提问'),
  );
  btn.title = transcribing
    ? '正在转写语音…'
    : (preparing ? '正在准备麦克风…' : (recording ? '轻点结束语音提问' : '语音和丘比特说说'));

  if (recording) {
    const elapsedSec = cv.startedAt ? Math.max(0, Math.floor((Date.now() - cv.startedAt) / 1000)) : 0;
    const label = `⏹ ${formatClockSeconds(elapsedSec)}`;
    if (btn.textContent !== label) {
      btn.textContent = label;
    }
  } else if (preparing) {
    if (btn.textContent !== '⏳') {
      btn.textContent = '⏳';
    }
  } else if (transcribing) {
    if (btn.textContent !== '⏳') {
      btn.textContent = '⏳';
    }
  } else if (btn.innerHTML !== btn._defaultMicHtml) {
    btn.innerHTML = btn._defaultMicHtml;
  }
}

function markCupidVoiceReady() {
  const cv = state.cupidVoice;
  cv.preparing = false;
  cv.speechReady = true;
  cv.recording = true;
  if (!cv.startedAt) {
    cv.startedAt = Date.now();
  }
  if (!cv.timerIv) {
    cv.timerIv = setInterval(() => {
      if (cv.recording) syncCupidVoiceBtnUi();
    }, 1000);
  }
  const inp = document.getElementById('cupidChatInput');
  if (inp && !inp.value.trim()) {
    inp.placeholder = '正在聆听你的提问，说完再点一下右侧红钮…';
  }
  syncCupidVoiceBtnUi();
}

function stopCupidVoiceDictation({ skipCancelBridge = false } = {}) {
  const cv = state.cupidVoice;
  const prevSid = cv.sessionId;
  const wasNative = cv.mode === 'ios_native';
  if (cv.timerIv) {
    clearInterval(cv.timerIv);
    cv.timerIv = null;
  }
  cv.preparing = false;
  cv.speechReady = false;
  cv.recording = false;
  cv.startedAt = 0;
  cv.mode = 'idle';
  cv.sessionId = null;
  cv.nativeAudioUrl = null;
  if (typeof cv.finalResolver === 'function') {
    const resolve = cv.finalResolver;
    cv.finalResolver = null;
    resolve(null);
  }
  if (cv.speechRec) {
    const rec = cv.speechRec;
    cv.speechRec = null;
    try { rec.onresult = null; rec.onerror = null; rec.onend = null; rec.abort(); } catch (err) { logDebugError('cupidVoice.stopRec', err); }
  }
  if (cv.mediaRecorder) {
    const mr = cv.mediaRecorder;
    cv.mediaRecorder = null;
    try { if (mr.state !== 'inactive') mr.stop(); } catch (err) { logDebugError('cupidVoice.stopMr', err); }
  }
  if (cv.mediaStream) {
    try { cv.mediaStream.getTracks().forEach((tr) => tr.stop()); } catch (err) { logDebugError('cupidVoice.stopStream', err); }
    cv.mediaStream = null;
  }
  cv.recordedChunks = [];
  if (wasNative && !skipCancelBridge && prevSid) {
    cancelNativeSpeech(prevSid);
  }
  if (isNativeIos() && wasNative) {
    setNativeIdleTimer(false);
  }
  syncCupidVoiceBtnUi();
}

async function transcribeCupidAudioBlob(audioBlob, filename = 'cupid_query.m4a', speechSessionId = null) {
  if (!audioBlob || audioBlob.size <= 64) return '';
  const cv = state.cupidVoice;
  const inp = document.getElementById('cupidChatInput');
  const p = currentPerson();
  const isGlobal = state.cupidScope === 'global' || !p;
  const defaultPlaceholder = isGlobal
    ? '问问友圈里的事…'
    : (p?.tier === 'silver' ? '说说遇到的事，我站在你这边…' : `和丘比特聊聊「${p?.name || '朋友'}」…`);
  cv.transcribing = true;
  syncCupidVoiceBtnUi();
  if (inp) inp.placeholder = '正在转写语音…';
  try {
    const fastFd = new FormData();
    fastFd.append('audio', audioBlob, filename);
    if (!isGlobal && p?.id && !isSilverPerson(p)) {
      fastFd.append('person_id', p.id);
    }
    let res = null;
    try {
      res = await apiJson('/captures/transcribe', { method: 'POST', body: fastFd });
    } catch (fastErr) {
      if (fastErr && (fastErr.status === 404 || fastErr.status === 405)) {
        const legacyFd = new FormData();
        legacyFd.append('audio', audioBlob, filename);
        legacyFd.append('source', 'voice');
        legacyFd.append('routeMode', 'global');
        legacyFd.append('keepOriginalMedia', 'false');
        res = await apiJson('/captures?sync=true', { method: 'POST', body: legacyFd });
        if (res?.captureId) {
          await apiJson(`/captures/${res.captureId}:undo`, { method: 'POST', body: {} }).catch((undoErr) => {
            logDebugError('transcribeCupidAudioBlob.undo', undoErr);
          });
        }
      } else {
        throw fastErr;
      }
    }
    if (speechSessionId && isNativeIos()) {
      acknowledgeSpeechDraftUploaded(speechSessionId);
    }
    return String(res?.transcript || '').trim();
  } catch (err) {
    logDebugError('transcribeCupidAudioBlob', err);
    showToast(err.message || '语音转写失败，请重试或直接输入');
    return '';
  } finally {
    cv.transcribing = false;
    if (inp && (inp.placeholder === '正在转写语音…' || inp.placeholder.startsWith('正在聆听') || inp.placeholder.startsWith('正在准备'))) {
      inp.placeholder = defaultPlaceholder;
    }
    syncCupidVoiceBtnUi();
  }
}

async function toggleCupidVoiceDictation() {
  const cv = state.cupidVoice;
  if (cv.transcribing) return;
  const inp = document.getElementById('cupidChatInput');

  if (cv.recording || cv.preparing) {
    const sid = cv.sessionId;
    const basePrefix = cv.baseText ? `${cv.baseText} ` : '';
    if (cv.timerIv) {
      clearInterval(cv.timerIv);
      cv.timerIv = null;
    }
    if (cv.mode === 'ios_native' && sid) {
      const wasOnlyPreparing = Boolean(cv.preparing && !cv.recording);
      cv.preparing = false;
      cv.recording = false;
      if (wasOnlyPreparing) {
        stopCupidVoiceDictation({ skipCancelBridge: false });
        return;
      }
      if (inp && !inp.value.trim()) {
        inp.placeholder = '正在转写语音…';
      }
      syncCupidVoiceBtnUi();
      const waitFinal = new Promise((resolve) => {
        if (cv.nativeAudioUrl) {
          resolve({ audioUrl: cv.nativeAudioUrl, transcript: inp?.value || '' });
          return;
        }
        const t = setTimeout(() => {
          cv.finalResolver = null;
          resolve(null);
        }, 3000);
        cv.finalResolver = (ev) => {
          clearTimeout(t);
          resolve(ev);
        };
      });
      stopNativeSpeech(sid);
      setNativeIdleTimer(false);
      const finalEv = await waitFinal;
      const audioUrl = finalEv?.audioUrl || cv.nativeAudioUrl || null;
      const currentTxt = String(inp?.value || '').trim();
      const nativeTxt = String(finalEv?.transcript || '').trim();
      stopCupidVoiceDictation({ skipCancelBridge: true });

      if (nativeTxt && inp) {
        populateCupidInputFromDictation(inp, `${basePrefix}${nativeTxt}`.trim());
        return;
      }
      if ((!currentTxt || currentTxt === cv.baseText) && audioUrl) {
        try {
          const fetchUrl = withNativeAudioToken(audioUrl);
          const token = getNativeAudioToken();
          const headers = token ? { 'X-MW-Audio-Token': token } : {};
          const audioResp = await fetch(fetchUrl, { headers });
          if (audioResp.ok) {
            const blob = await audioResp.blob();
            const transcribed = await transcribeCupidAudioBlob(blob, `cupid_${sid.slice(0, 8)}.m4a`, sid);
            if (transcribed && inp) {
              populateCupidInputFromDictation(inp, `${basePrefix}${transcribed}`.trim());
            }
          }
        } catch (err) {
          logDebugError('toggleCupidVoiceDictation.fetchNative', err);
        }
      }
      return;
    }

    let webBlob = null;
    if (cv.mediaRecorder && cv.mediaRecorder.state !== 'inactive') {
      await new Promise((resolve) => {
        const mr = cv.mediaRecorder;
        const t = setTimeout(resolve, 600);
        mr.onstop = () => {
          clearTimeout(t);
          if (cv.recordedChunks.length) {
            webBlob = new Blob(cv.recordedChunks, { type: mr.mimeType || 'audio/webm' });
          }
          resolve();
        };
        try { mr.stop(); } catch (_) { clearTimeout(t); resolve(); }
      });
    }
    stopCupidVoiceDictation({ skipCancelBridge: true });
    const currentVal = String(inp?.value || '').trim();
    if ((!currentVal || currentVal === cv.baseText) && webBlob && webBlob.size > 256) {
      const ext = String(webBlob.type || '').includes('mp4') ? 'm4a' : 'webm';
      const transcribed = await transcribeCupidAudioBlob(webBlob, `cupid.${ext}`);
      if (transcribed && inp) {
        populateCupidInputFromDictation(inp, `${basePrefix}${transcribed}`.trim());
      }
    }
    return;
  }

  stopCupidVoiceDictation();
  cv.preparing = true;
  cv.speechReady = false;
  cv.recording = false;
  cv.startedAt = 0;
  cv.sessionId = makeUuid();
  cv.baseText = (inp?.value || '').trim();
  cv.nativeAudioUrl = null;
  cv.recordedChunks = [];
  if (inp && !cv.baseText) {
    inp.placeholder = '正在准备麦克风…';
  }
  syncCupidVoiceBtnUi();

  if (isNativeIos() && hasNativeChannel('mwSpeech')) {
    cv.mode = 'ios_native';
    setNativeIdleTimer(true);
    const nonSilverNames = state.people.filter((x) => !isSilverPerson(x)).map((x) => x.name).filter(Boolean);
    const contextualStrings = ['丘比特', ...nonSilverNames].slice(0, 60);
    const ok = startNativeSpeech({
      sessionId: cv.sessionId,
      mode: 'dictation',
      locale: 'zh-CN',
      contextualStrings,
      recordAudio: true,
      liveSpeechRecognition: false,
      maxDurationSec: 90,
      preferOnDevice: true,
    });
    if (!ok) {
      stopCupidVoiceDictation();
      showToast('当前环境暂不支持语音提问，请直接键入');
      return;
    }
    syncCupidVoiceBtnUi();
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
      cv.speechRec = rec;
      let sessionFinal = '';
      rec.onstart = () => {
        if (!cv.sessionId) return;
        markCupidVoiceReady();
      };
      rec.onresult = (event) => {
        if (!cv.recording) return;
        let interim = '';
        for (let i = event.resultIndex; i < event.results.length; i += 1) {
          const chunk = event.results[i]?.[0]?.transcript || '';
          if (event.results[i].isFinal) sessionFinal += chunk;
          else interim += chunk;
        }
        const prefix = cv.baseText ? `${cv.baseText} ` : '';
        const combined = `${prefix}${sessionFinal}${interim}`.trim();
        if (inp && combined) {
          populateCupidInputFromDictation(inp, combined);
        }
      };
      rec.start();
      startedAny = true;
      cv.mode = 'web_asr';
    } catch (err) {
      logDebugError('cupidVoice.speechRec', err);
      cv.speechRec = null;
    }
  }
  if (typeof navigator !== 'undefined' && navigator.mediaDevices?.getUserMedia && typeof MediaRecorder !== 'undefined') {
    navigator.mediaDevices.getUserMedia({ audio: true }).then((stream) => {
      if (!cv.sessionId) {
        stream.getTracks().forEach((tr) => tr.stop());
        return;
      }
      cv.mediaStream = stream;
      const mr = new MediaRecorder(stream);
      cv.mediaRecorder = mr;
      mr.ondataavailable = (ev) => {
        if (ev.data && ev.data.size > 0) cv.recordedChunks.push(ev.data);
      };
      mr.start(250);
      cv.mode = 'web_asr';
      triggerHaptic('voiceArm');
      markCupidVoiceReady();
    }).catch((err) => {
      logDebugError('cupidVoice.getUserMedia', err);
      if (!startedAny) {
        stopCupidVoiceDictation();
        showToast('未检测到可用麦克风权限，请直接键入提问');
      }
    });
  } else if (!startedAny) {
    stopCupidVoiceDictation();
    showToast('当前环境暂不支持语音提问，请直接键入');
    return;
  }
  syncCupidVoiceBtnUi();
}

function closeCupid() {
  stopCupidVoiceDictation();
  abortCupidStream('close_cupid');
  state.cupidClearConfirmOpen = false;
  document.getElementById('cupidFullscreen').classList.remove('is-open');
  closeMatDrawer();
  closeCitePeekDrawer();
  syncModalAriaState();
  syncNativeStatusBar();
}

function openCitePeekDrawer(citeObj) {
  if (!citeObj) return;
  const mid = citeObj.materialId || citeObj.recordId || citeObj.targetId || '';
  const targetPid = citeObj.personId || currentPerson()?.id || null;
  let owner = targetPid ? state.people.find((x) => x.id === targetPid) : null;
  let rec = owner ? (owner.records || []).find((r) => r.id === mid) : null;
  if (!rec && mid) {
    for (const cand of state.people) {
      const hit = (cand.records || []).find((r) => r.id === mid);
      if (hit) {
        owner = cand;
        rec = hit;
        break;
      }
    }
  }

  if (owner && isSilverPerson(owner) && !state.silverVaultUnlocked) {
    ensureSilverPinUnlocked().then((ok) => {
      if (ok) openCitePeekDrawer(citeObj);
    });
    return;
  }

  const titleEl = document.getElementById('citePeekTitle');
  const metaEl = document.getElementById('citePeekMeta');
  const bodyEl = document.getElementById('citePeekBody');
  const scrim = document.getElementById('cupidCitePeekScrim');
  const drawer = document.getElementById('cupidCitePeekDrawer');
  if (!drawer || !bodyEl) return;

  const personName = citeObj.personName || owner?.name || '手帐档案';
  const dateStr = citeObj.happenedOn || rec?.date || '';
  const titleStr = String(citeObj.title || rec?.card_title || rec?.tag || '手帐原件');
  const fullText = rec
    ? (rec.backText || rec.text || rec.caption || (rec.segments && rec.segments.join('')) || rec.summary || '')
    : (citeObj.snippet || '已加密归档的档案事实依据');

  const titleAlreadyPrefixed = Boolean(personName && titleStr.startsWith(personName));
  if (titleEl) titleEl.textContent = (personName && !titleAlreadyPrefixed) ? `${personName} · ${titleStr}` : titleStr;
  if (metaEl) metaEl.textContent = dateStr ? `${dateStr} · 点击空白处继续与丘比特对话` : '点击空白处继续与丘比特对话';

  bodyEl.innerHTML = `
    <div class="s-card" style="gap:10px;">
      <div style="font-size:13.5px;line-height:1.68;white-space:pre-wrap;">${escapeHtml(fullText)}</div>
      ${rec && owner ? `
        <button class="s-btn-ghost" id="btnCitePeekJumpFolio" type="button" style="min-height:44px;">离开伴聊并定位手帐原件 ↗</button>
      ` : ''}
    </div>
  `;
  bodyEl.querySelector('#btnCitePeekJumpFolio')?.addEventListener('click', () => {
    closeCitePeekDrawer();
    jumpToRecord(rec.id, owner.id, { unveilSilver: true });
  });

  stopOrbAnimation();
  scrim?.classList.add('is-open');
  drawer.classList.add('is-open');
  drawer.setAttribute('aria-hidden', 'false');
  syncModalAriaState();
}

function closeCitePeekDrawer() {
  document.getElementById('cupidCitePeekScrim')?.classList.remove('is-open');
  const drawer = document.getElementById('cupidCitePeekDrawer');
  const wasOpen = Boolean(drawer?.classList.contains('is-open'));
  if (drawer) {
    drawer.classList.remove('is-open');
    drawer.setAttribute('aria-hidden', 'true');
  }
  if (wasOpen) syncModalAriaState();
}

function openMatDrawer() {
  const isGlobal = state.cupidScope === 'global' || !currentPerson();
  if (!isGlobal && !currentPerson()) return;
  closeCitePeekDrawer();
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
  const isGlobal = state.cupidScope === 'global' || !p;
  const titleEl = document.getElementById('matDrawerTitle');
  const list = document.getElementById('matDrawerList');
  if (!list) return;
  const prevScrollTop = list.scrollTop;

  if (isGlobal) {
    const nonSilverPeople = state.people.filter((x) => !isSilverPerson(x));
    const globalEntries = [];
    nonSilverPeople.forEach((person) => {
      (person.records || []).forEach((rec) => {
        globalEntries.push({
          person,
          rec,
          sortKey: getRecordSortKey(rec),
        });
      });
    });
    globalEntries.sort((a, b) => compareRecordsChronologically(a.rec, b.rec));

    if (titleEl) {
      titleEl.textContent = `全局友圈手帐素材 · ${globalEntries.length} 条`;
    }
    if (!globalEntries.length) {
      list.innerHTML = `
        <div class="cupid-drawer-empty">
          <div class="cupid-drawer-empty-title">还没有友圈手帐原件</div>
          <p class="cupid-drawer-empty-desc">随手记下朋友的一段小故事后，即可在这里勾选多条跨好友记忆一起和丘比特商量。</p>
          <button class="s-pill is-active" id="btnDrawerGoCapture" type="button">回到主页记一笔</button>
        </div>
      `;
      list.querySelector('#btnDrawerGoCapture')?.addEventListener('click', () => {
        closeCupid();
        openCaptureSheet();
      });
      return;
    }

    list.innerHTML = globalEntries.map(({ person, rec: r }) => {
      const picked = state.cupidAttachedIds.has(r.id);
      const rawTxt = r.caption || (r.segments && r.segments.join('')) || r.summary || r.text || '';
      const preview = truncateBalancedText(cleanJournalBodyText(rawTxt), 52);
      const cleanTag = normalizeConsumerTag(r.tag, '手帐');
      const icon = r.type === 'voice' ? '🎙' : r.type === 'photo' ? '🖼' : r.type === 'chat' ? '💬' : r.type === 'draft' ? '✎' : '✦';
      return `
        <button class="drawer-item ${picked ? 'is-picked' : ''}" data-pick-mat="${escapeHtml(r.id)}" type="button" role="checkbox" aria-checked="${picked ? 'true' : 'false'}" aria-label="引用手帐：${escapeHtml(person.name)} ${escapeHtml(r.date)} ${escapeHtml(cleanTag)}，${escapeHtml(preview)}">
          <div style="display:flex;justify-content:space-between;font-size:11px;opacity:0.82;gap:6px;">
            <span>${icon} <strong>${escapeHtml(person.name)}</strong> · ${escapeHtml(r.date)} · ${escapeHtml(cleanTag)}</span>
            <span class="drawer-pick-status">${picked ? '✓ 已引用' : '+ 引用'}</span>
          </div>
          <div>${escapeHtml(preview)}</div>
        </button>
      `;
    }).join('');
    list.scrollTop = prevScrollTop;
    list.querySelectorAll('[data-pick-mat]').forEach((b) => {
      b.addEventListener('click', () => {
        const id = b.dataset.pickMat;
        if (state.cupidAttachedIds.has(id)) state.cupidAttachedIds.delete(id);
        else state.cupidAttachedIds.add(id);
        syncMatDrawerItemStates();
        renderAttachedTray();
      });
    });
    return;
  }

  if (titleEl) {
    titleEl.textContent = `${p.name}的手帐素材 · ${p.records.length} 条`;
  }

  if (!p.records.length) {
    list.innerHTML = `
      <div class="cupid-drawer-empty">
        <div class="cupid-drawer-empty-title">还没有手帐原件</div>
        <p class="cupid-drawer-empty-desc">这位朋友还没有手帐原件，回到主页随手记一笔吧。</p>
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
    const rawTxt = r.caption || (r.segments && r.segments.join('')) || r.summary || r.text || '';
    const preview = veiled
      ? `边界留痕已收起 · ${r.date}（点选引用）`
      : truncateBalancedText(cleanJournalBodyText(rawTxt), 52);
    const cleanTag = veiled ? '银箭留痕' : normalizeConsumerTag(r.tag, '手帐');
    const icon = r.type === 'voice' ? '🎙' : r.type === 'photo' ? '🖼' : r.type === 'chat' ? '💬' : r.type === 'shield-log' ? '🛡' : r.type === 'draft' ? '✎' : '✦';
    return `
      <button class="drawer-item ${picked ? 'is-picked' : ''}" data-pick-mat="${escapeHtml(r.id)}" type="button" role="checkbox" aria-checked="${picked ? 'true' : 'false'}" aria-label="引用手帐：${escapeHtml(r.date)} ${escapeHtml(cleanTag)}，${escapeHtml(preview)}">
        <div style="display:flex;justify-content:space-between;font-size:11px;opacity:0.80;">
          <span>${icon} ${escapeHtml(r.date)} · ${escapeHtml(cleanTag)}</span>
          <span class="drawer-pick-status">${picked ? '✓ 已引用' : '+ 引用'}</span>
        </div>
        <div>${escapeHtml(preview)}</div>
      </button>
    `;
  }).join('');
  list.scrollTop = prevScrollTop;
  list.querySelectorAll('[data-pick-mat]').forEach((b) => {
    b.addEventListener('click', () => {
      const id = b.dataset.pickMat;
      if (state.cupidAttachedIds.has(id)) state.cupidAttachedIds.delete(id);
      else state.cupidAttachedIds.add(id);
      syncMatDrawerItemStates();
      renderAttachedTray();
    });
  });
}

function renderAttachedTray() {
  const tray = document.getElementById('cupidAttachedTray');
  if (!tray) return;
  const p = currentPerson();
  const isGlobal = state.cupidScope === 'global' || !p;
  const ids = [...state.cupidAttachedIds];
  if (!ids.length) { tray.innerHTML = ''; return; }
  tray.innerHTML = ids.map((id) => {
    if (isGlobal) {
      for (const person of state.people) {
        if (isSilverPerson(person)) continue;
        const hit = (person.records || []).find((x) => x.id === id);
        if (hit) {
          const cleanTag = normalizeConsumerTag(hit.tag, '手帐');
          return `<span class="cupid-attached-chip"><span>📎 ${escapeHtml(person.name)} · ${escapeHtml(hit.date)} ${escapeHtml(cleanTag)}</span><button type="button" data-rm-att="${escapeHtml(id)}" aria-label="移除引用：${escapeHtml(person.name)} ${escapeHtml(hit.date)} ${escapeHtml(cleanTag)}" style="opacity:0.82;">✕</button></span>`;
        }
      }
      return '';
    }
    const r = p?.records?.find((x) => x.id === id);
    if (!r) return '';
    const cleanTag = normalizeConsumerTag(r.tag, '手帐');
    return `<span class="cupid-attached-chip"><span>📎 ${escapeHtml(r.date)} ${escapeHtml(cleanTag)}</span><button type="button" data-rm-att="${escapeHtml(id)}" aria-label="移除引用：${escapeHtml(r.date)} ${escapeHtml(cleanTag)}" style="opacity:0.82;">✕</button></span>`;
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
  const isGlobal = state.cupidScope === 'global' || !p;
  if (!isGlobal && !p) return;

  syncCupidScopeHeaderUi();
  const activeKey = isGlobal ? GLOBAL_CUPID_THREAD_KEY : p.id;
  const thread = isGlobal ? (state.globalCupidMessages || []) : (state.cupidMessages[p.id] || []);
  const isThisThinking = Boolean(state.cupidThinking && state.cupidActiveStreamPersonId === activeKey);

  const citeIcon = (tid) => {
    for (const cand of state.people) {
      const r = (cand.records || []).find((x) => x.id === tid);
      if (r) {
        return r.type === 'voice' ? '🎙' : r.type === 'photo' ? '🖼' : r.type === 'chat' ? '💬' : r.type === 'shield-log' ? '🛡' : r.type === 'draft' ? '✎' : '✦';
      }
    }
    return '✦';
  };

  const body = document.getElementById('cupidChatBody');
  if (!body) return;
  const prevScrollTop = body.scrollTop;
  const wasNearBottom = isCupidNearBottom(body, 80);

  // Part II #31: 100% Silver exclusion in Global Cupid friend & record counts!
  const globalNonSilverPeople = state.people.filter((x) => !isSilverPerson(x));
  const totalFriends = globalNonSilverPeople.length;
  const totalRecords = globalNonSilverPeople.reduce((acc, x) => acc + (x.records?.length || 0), 0);

  let introLetter = '';
  let metaLine = '';
  if (isGlobal) {
    metaLine = `${totalFriends} 位朋友 · ${totalRecords} 段手帐`;
    introLetter = totalFriends === 0
      ? '这里是你的**全局友圈伴侣**。随口说说朋友的小故事或聚会想法，我会帮你记入对应手帐，也能帮你跨好友回想细节。'
      : `已经串起 **${totalFriends} 位朋友** 的日常点滴。想约大家聚聚、回想某件共同小事，或者看看近期有哪些重要日子，直接问我就好。`;
  } else if (p.records.length === 0) {
    metaLine = p.tier === 'silver'
      ? `边界留痕 0 条 · 边界线索 ${p.facts.length} 条`
      : p.tier === 'crystal'
        ? `往来记录 0 条 · 相处要点 ${p.facts.length} 条`
        : `日常手帐 0 段 · 记住的小事 ${p.facts.length} 条`;
    introLetter = p.tier === 'silver'
      ? `「${p.name}」目前还没有边界留痕。这里是完全站你这边的私密树洞——直接说说遇到什么事，我会帮你理清时间线或起草客观书面回应。`
      : p.tier === 'crystal'
        ? `「${p.name}」目前还没有往来备忘。直接告诉我需要对接的事项，我来帮你梳理要点或起草礼貌干脆的消息。`
        : `「${p.name}」的手帐页刚刚翻开。你可以先和我聊聊近况，或随口记下新发现的小习惯。`;
  } else {
    metaLine = p.tier === 'silver'
      ? `${p.records.length} 条加密边界留痕 · ${p.facts.length} 条边界线索`
      : p.tier === 'crystal'
        ? `${p.records.length} 条往来记录 · ${p.facts.length} 条相处要点`
        : `${p.records.length} 段日常手帐 · ${p.facts.length} 条记住的小事`;
    introLetter = p.tier === 'silver'
      ? `「${p.name}」的 ${p.records.length} 条加密边界留痕都在手边。想吐槽、理清时间线，还是拟一封清晰克制的书面回复，直接开口就好。`
      : p.tier === 'crystal'
        ? `「${p.name}」的 ${p.records.length} 条往来记录与 ${p.facts.length} 条相处要点都在手边。需要核对细节或起草礼貌干脆的消息，随时告诉我。`
        : `「${p.name}」的 ${p.records.length} 段手帐与 ${p.facts.length} 条记住的小事都在这里。直接聊，或者点右上角「手帐」抽屉附带原件一起看。`;
  }

  const lastAi = [...thread].reverse().find((m) => m.role === 'ai');
  const lastIsCrisis = Boolean(lastAi && isCrisisMessage(lastAi));
  const aiPaused = Boolean(state.aiConsent && state.aiConsent.granted === false);
  const askedSet = isGlobal ? state.globalCupidAskedPrompts : (state.cupidAskedPromptsByPerson.get(p.id) || new Set());
  const defaultStarters = isGlobal ? GLOBAL_CUPID_STARTERS : (p?.cupidPrompts || []);
  const rawSuggestions = (lastIsCrisis || aiPaused)
    ? []
    : ((lastAi && lastAi.suggestions && lastAi.suggestions.length) ? lastAi.suggestions : defaultStarters);
  const visibleSuggestions = rawSuggestions.filter((q) => q && !askedSet.has(String(q).trim()));
  const questionPrompts = visibleSuggestions.filter((q) => isCupidPromptQuestion(q));
  const actionTips = visibleSuggestions.filter((q) => !isCupidPromptQuestion(q));

  const chatInput = document.getElementById('cupidChatInput');
  const voiceBusy = Boolean(state.cupidVoice.preparing || state.cupidVoice.recording || state.cupidVoice.transcribing);
  if (chatInput && !voiceBusy) {
    chatInput.placeholder = lastIsCrisis
      ? '请优先联系上方 24 小时专业援助热线…'
      : aiPaused
        ? 'AI 陪伴已暂停，前往「设置」开启…'
        : isGlobal
          ? '问问友圈里的事…'
          : (p.tier === 'silver' ? '说说遇到的事，我站在你这边…' : `和丘比特聊聊「${p.name}」…`);
  }

  const citeMap = new Map();
  let citeSeq = 0;

  const isSilverChat = !isGlobal && p?.tier === 'silver';
  const openSparks = (!lastIsCrisis && !aiPaused && !isSilverChat && Array.isArray(state.sparks))
    ? state.sparks.filter((sp) => {
      if (!sp || sp.status !== 'open') return false;
      const owner = sp.personId ? state.people.find((x) => x.id === sp.personId) : null;
      if (owner && isSilverPerson(owner)) return false;
      if (isGlobal) return true;
      return Boolean(p && sp.personId === p.id);
    }).slice(0, isGlobal ? 3 : 2)
    : [];

  const aiPausedHtml = aiPaused ? `
    <div class="cupid-ai-paused-banner" id="cupidAiPausedBanner" role="status">
      <div class="cupid-ai-paused-head">
        <span class="cupid-ai-paused-title">✦ AI 陪伴与整理已暂停</span>
        <button class="cupid-spark-btn is-primary" id="btnCupidEnableAiConsent" type="button">前往设置开启</button>
      </div>
      <div class="cupid-ai-paused-desc">你的手帐、照片与边界留痕依然完整安全保存。如需继续和丘比特对话，随时可在「设置」中重新开启（永不用于模型训练）。</div>
    </div>
  ` : '';

  const sparksHtml = openSparks.length ? `
    <div class="cupid-sparks-strip" id="cupidSparksStrip" role="region" aria-label="轻触关怀火花">
      ${openSparks.map((sp) => {
        const owner = sp.personId ? state.people.find((x) => x.id === sp.personId) : null;
        const badge = owner ? owner.name : '友圈火花';
        return `
          <div class="cupid-spark-card" data-spark-id="${escapeHtml(sp.id)}">
            <div class="cupid-spark-head">
              <span>✦ ${escapeHtml(sp.title || '轻声提醒')}</span>
              <span class="cupid-spark-badge">${escapeHtml(badge)}</span>
            </div>
            <div class="cupid-spark-body">${escapeHtml(sp.body || '')}</div>
            <div class="cupid-spark-actions">
              <button class="cupid-spark-btn is-primary" data-spark-act="engage" data-spark-id="${escapeHtml(sp.id)}" type="button" ${isThisThinking ? 'disabled' : ''}>✦ 聊这个</button>
              <button class="cupid-spark-btn" data-spark-act="snooze" data-spark-id="${escapeHtml(sp.id)}" type="button">稍后</button>
              <button class="cupid-spark-btn" data-spark-act="dismiss" data-spark-id="${escapeHtml(sp.id)}" type="button">不再打扰</button>
            </div>
          </div>
        `;
      }).join('')}
    </div>
  ` : '';

  const actionCardMap = new Map();

  body.innerHTML = `
    <div class="cupid-meta-line">${escapeHtml(metaLine)}</div>

    ${aiPausedHtml}

    <div class="cupid-msg is-ai"><div class="cupid-msg-text is-markdown">${renderSafeCupidMarkdown(introLetter)}</div></div>

    ${sparksHtml}

    ${thread.map((m, mIdx) => {
      if (m.role === 'user') {
        const refLabel = m.refs || formatCupidRefLabels(p, m.referencedMaterialIds);
        return `<div class="cupid-msg is-user">${refLabel ? `<div class="cupid-ref-badge">📎 引用了 ${escapeHtml(refLabel)}</div>` : ''}${escapeHtml(m.text)}</div>`;
      }
      if (isCrisisMessage(m)) {
        return renderCupidCrisisCardHtml(m.crisis, m.safetyCategory || 'crisis', m.text || '');
      }
      const cits = (m.citations || []).map((ct) => {
        const mid = ct.materialId || ct.recordId || ct.targetId || '';
        const rawTitle = String(ct.title || ct.label || ct.snippet || '手帐原件');
        const alreadyHasPerson = Boolean(ct.personName && rawTitle.startsWith(ct.personName));
        const pPrefix = (isGlobal && ct.personName && !alreadyHasPerson) ? `${ct.personName} · ` : '';
        const lbl = `${pPrefix}${rawTitle}`;
        const cKey = `c_${citeSeq++}`;
        citeMap.set(cKey, ct);
        return `<button class="cupid-cite-chip" data-cite-peek="${cKey}" type="button" aria-label="查看引用原件：${escapeHtml(lbl)}"><span>${citeIcon(mid)}</span><span>${escapeHtml(lbl.slice(0, 22))}</span><span aria-hidden="true">👁️</span></button>`;
      }).join('');

      const wbList = Array.isArray(m.writebackFacts) ? m.writebackFacts : [];
      const wbHtml = wbList.length
        ? `<div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:8px;">
             ${wbList.map((wf) => {
               const who = wf.personName || p?.name || '档案';
               return `<span class="cupid-writeback-pill" role="status">✨ 已同步至「${escapeHtml(who)}」档案：${escapeHtml(String(wf.content || '').slice(0, 28))}</span>`;
             }).join('')}
           </div>`
        : '';

      const commKey = `${activeKey}:${m.id || mIdx}`;
      const commSteps = Array.isArray(m.commentarySteps) ? m.commentarySteps.filter(Boolean) : [];
      const isCommOpen = state.cupidCommentaryOpenByKey.has(commKey);
      const commHtml = commSteps.length
        ? `<div class="cupid-commentary-wrap">
             <button class="cupid-commentary-toggle" data-toggle-comm="${escapeHtml(commKey)}" type="button" aria-expanded="${isCommOpen ? 'true' : 'false'}">
               <span>✦ 丘比特查阅了 ${commSteps.length} 步记忆</span>
               <span aria-hidden="true">${isCommOpen ? '▴' : '▾'}</span>
             </button>
             ${isCommOpen ? `<div class="cupid-commentary-steps">${commSteps.map((st, idx) => `<div>${idx + 1}. ${escapeHtml(st)}</div>`).join('')}</div>` : ''}
           </div>`
        : '';

      const cardsList = Array.isArray(m.proposedCards) ? m.proposedCards : [];
      const cardsHtml = cardsList.length
        ? `<div class="cupid-action-cards-list">
             ${cardsList.map((card) => {
               const cid = String(card.cardId || card.card_id || '');
               if (!cid) return '';
               actionCardMap.set(cid, { msg: m, card });
               const applied = card.status === 'applied';
               const editing = !applied && state.cupidEditingCardIds.has(cid);
               const previewBody = String(card.previewBody || card.preview_body || '');
               return `
                 <div class="cupid-action-card ${applied ? 'is-applied' : ''}" data-action-card-id="${escapeHtml(cid)}">
                   <div class="cupid-action-card-head">
                     <span>${escapeHtml(card.title || '行动提案')}</span>
                     <span class="cupid-action-kind-chip">${escapeHtml(actionCardKindLabel(card.kind))}</span>
                   </div>
                   ${editing
                     ? `<textarea class="cupid-action-card-edit" data-card-edit-input="${escapeHtml(cid)}" rows="3" maxlength="4000" aria-label="微调提案内容">${escapeHtml(previewBody)}</textarea>`
                     : `<div class="cupid-action-card-body">${escapeHtml(previewBody)}</div>`
                   }
                   <div class="cupid-action-card-foot">
                     ${applied
                       ? '<span class="cupid-action-applied-pill" role="status">✓ 已确认应用</span>'
                       : `
                         <button class="cupid-spark-btn" data-toggle-edit-card="${escapeHtml(cid)}" type="button">${editing ? '取消微调' : '微调内容'}</button>
                         <button class="cupid-spark-btn is-primary" data-apply-card="${escapeHtml(cid)}" type="button">✓ 确认应用</button>
                       `
                     }
                   </div>
                 </div>
               `;
             }).join('')}
           </div>`
        : '';

      const perspKey = `${activeKey}:${m.id || mIdx}`;
      const isPerspOpen = state.cupidPerspectiveOpenByKey.has(perspKey);
      const perspHtml = !isGlobal && p?.tier === 'gold' && m.perspectives && m.perspectives.length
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
      const latestStep = commSteps.length ? commSteps[commSteps.length - 1] : '';
      const thinkingLabel = latestStep || (isGlobal ? '正在检索全部好友记忆…' : (p.tier === 'silver' ? '正在核对时间线…' : '正在翻阅手帐…'));
      return `<div class="cupid-msg is-ai"${streamAttr}>${showThinkingDots ? `<div class="cupid-thinking-dots" role="status" aria-label="${escapeHtml(thinkingLabel)}"><span></span><span></span><span></span><em class="cupid-thinking-label">${escapeHtml(thinkingLabel)}</em></div>` : ''}${!showThinkingDots ? commHtml : ''}<div class="cupid-msg-text is-markdown">${renderSafeCupidMarkdown(m.text)}</div>${cardsHtml}${wbHtml}${m.isFallback ? '<div class="cupid-fallback-badge">本地手帐检索摘要</div>' : ''}${cits ? `<div class="cupid-cites-row">${cits}</div>` : ''}${m.whisper ? `<div class="cupid-whisper-line">${escapeHtml(m.whisper)}</div>` : ''}${perspHtml}</div>`;
    }).join('')}

    ${!lastIsCrisis && (questionPrompts.length || actionTips.length) ? `
      <div class="cupid-prompts-strip">
        ${questionPrompts.map((q) => `<button class="cupid-prompt-chip" data-ask-q="${escapeHtml(q)}" type="button" ${isThisThinking ? 'disabled' : ''}>${escapeHtml(q)}</button>`).join('')}
        ${actionTips.map((tip) => `<button class="cupid-tip-chip" data-copy-tip="${escapeHtml(tip)}" type="button" title="轻点复制这条行动小建议">✦ 建议：${escapeHtml(tip)}</button>`).join('')}
      </div>
    ` : ''}

    ${!isThisThinking && !lastIsCrisis ? `
      <div class="cupid-thread-danger-bar">
        ${!state.cupidClearConfirmOpen ? `
          <button class="cupid-forget-btn" id="btnCupidForgetTopic" type="button" aria-label="彻底遗忘某段记忆">
            <span aria-hidden="true">🧹</span>
            <span>遗忘某段记忆</span>
          </button>
          ${thread.length ? `
            <button class="cupid-clear-danger-btn" id="btnClearCupidThread" type="button" aria-label="清空全部对话记录">
              <span aria-hidden="true">🗑</span>
              <span>清空对话</span>
            </button>
          ` : ''}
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

  body.querySelector('#btnCupidEnableAiConsent')?.addEventListener('click', () => {
    closeCupid();
    openSettingsSheet();
    setTimeout(() => {
      document.getElementById('settingsAiConsentMount')?.scrollIntoView({
        behavior: state.reduceMotion ? 'instant' : 'smooth',
        block: 'center',
      });
    }, 120);
  });

  // Wire Proactive Sparks feedback actions (`engage` | `snooze` | `dismiss`)
  body.querySelectorAll('[data-spark-act]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const sparkId = btn.dataset.sparkId;
      const action = btn.dataset.sparkAct;
      const spark = state.sparks.find((x) => x.id === sparkId);
      if (!spark || !action) return;
      btn.disabled = true;
      try {
        const resp = await apiJson(`/companion/sparks/${sparkId}/feedback`, {
          method: 'POST',
          body: { action },
        });
        if (typeof resp?.proactiveInterruptionBar === 'number') {
          state.sparksInterruptionBar = resp.proactiveInterruptionBar;
        }
        state.sparks = state.sparks.filter((x) => x.id !== sparkId);
        renderCupidChat({ preserveScroll: true });
        if (action === 'engage') {
          const prompt = spark.title ? `聊聊「${spark.title}」这件事吧：${spark.body || ''}`.slice(0, 180) : (spark.body || '帮我聊聊这个近况吧');
          if (!state.cupidThinking) {
            sendCupidQuestion(prompt);
          }
        } else if (action === 'snooze') {
          showToast('已延后提醒，丘比特会放慢打扰频率');
        } else {
          showToast('已收起，丘比特将减少同类打扰');
        }
      } catch (err) {
        btn.disabled = false;
        showToast(err.message || '处理火花反馈失败');
      }
    });
  });

  // Wire Commentary step trace toggles
  body.querySelectorAll('[data-toggle-comm]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const key = btn.dataset.toggleComm;
      if (state.cupidCommentaryOpenByKey.has(key)) state.cupidCommentaryOpenByKey.delete(key);
      else state.cupidCommentaryOpenByKey.add(key);
      renderCupidChat({ preserveScroll: true });
    });
  });

  // Wire Proposed Action Cards edit & apply (`POST /v1/companion/action-cards/{cardId}:apply`)
  body.querySelectorAll('[data-card-edit-input]').forEach((ta) => attachImeEnterGuard(ta));
  body.querySelectorAll('[data-toggle-edit-card]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const cid = btn.dataset.toggleEditCard;
      if (state.cupidEditingCardIds.has(cid)) state.cupidEditingCardIds.delete(cid);
      else state.cupidEditingCardIds.add(cid);
      renderCupidChat({ preserveScroll: true });
    });
  });
  body.querySelectorAll('[data-apply-card]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const cid = btn.dataset.applyCard;
      const entry = actionCardMap.get(cid);
      if (!entry || entry.card.status === 'applied') return;
      const editInput = body.querySelector(`[data-card-edit-input="${CSS.escape ? CSS.escape(cid) : cid}"]`);
      const editedBody = editInput ? (editInput.value || '').trim() : null;
      btn.disabled = true;
      try {
        const applied = await apiJson(`/companion/action-cards/${encodeURIComponent(cid)}:apply`, {
          method: 'POST',
          body: editedBody ? { editedBody } : {},
        });
        entry.card.status = applied?.status || 'applied';
        if (applied?.previewBody) entry.card.previewBody = applied.previewBody;
        state.cupidEditingCardIds.delete(cid);
        state.livingPagesByPerson.clear();
        await refreshBootstrap({ keepPersonId: true });
        renderCupidChat({ preserveScroll: true });
        triggerHaptic('selection');
        showToast('✓ 已确认并应用该提案');
      } catch (err) {
        btn.disabled = false;
        showToast(err.message || '应用提案失败');
      }
    });
  });

  body.querySelector('#btnCupidForgetTopic')?.addEventListener('click', () => {
    openForgetModal({
      personId: isGlobal ? null : p?.id,
      personName: isGlobal ? '' : (p?.name || ''),
    });
  });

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
  body.querySelectorAll('[data-cite-peek]').forEach((b) => b.addEventListener('click', () => {
    const ct = citeMap.get(b.dataset.citePeek);
    if (ct) openCitePeekDrawer(ct);
  }));
  body.querySelectorAll('[data-ask-q]').forEach((b) => b.addEventListener('click', () => {
    if (state.cupidThinking) return;
    markCupidPromptAsked(activeKey, b.dataset.askQ);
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
        if (isGlobal) {
          await apiJson('/companion/global/chat/messages', { method: 'DELETE' });
          state.globalCupidMessages = [];
          state.globalCupidAskedPrompts.clear();
        } else {
          await apiJson(`/persons/${p.id}/chat/messages`, { method: 'DELETE' });
          state.cupidMessages[p.id] = [];
          state.cupidAskedPromptsByPerson.delete(p.id);
        }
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
  if (state.cupidThinking) return false;
  const p = currentPerson();
  const isGlobal = state.cupidScope === 'global' || !p;
  if (!isGlobal && !p) return false;

  const requestKey = isGlobal ? GLOBAL_CUPID_THREAD_KEY : p.id;
  const requestPersonTier = isGlobal ? 'gold' : p.tier;
  const attachedRecs = [];
  for (const id of state.cupidAttachedIds) {
    if (!isGlobal && p) {
      const hit = (p.records || []).find((r) => r.id === id);
      if (hit) attachedRecs.push({ rec: hit, ownerName: '' });
    } else {
      for (const cand of state.people) {
        if (isSilverPerson(cand)) continue;
        const hit = (cand.records || []).find((r) => r.id === id);
        if (hit) {
          attachedRecs.push({ rec: hit, ownerName: cand.name || '' });
          break;
        }
      }
    }
  }
  const q = (qText || '').trim() || (attachedRecs.length ? `结合我引用的这${attachedRecs.length}条手帐，帮我出出主意吧？` : '');
  if (!q) return false;

  markCupidPromptAsked(requestKey, q);
  const threadList = isGlobal
    ? state.globalCupidMessages
    : (state.cupidMessages[requestKey] || (state.cupidMessages[requestKey] = []));

  const refStr = attachedRecs.map(({ rec: r, ownerName }) => {
    const cleanTag = normalizeConsumerTag(r.tag, '手帐');
    return ownerName ? `${ownerName} · ${r.date} ${cleanTag}` : `${r.date} ${cleanTag}`;
  }).join('、');
  const validMaterialIds = attachedRecs.map(({ rec: r }) => r.id).filter((id) => UUID_RE.test(id));
  const streamId = makeUuid();
  const controller = new AbortController();

  state.cupidClearConfirmOpen = false;
  const userMsg = {
    role: 'user',
    text: q,
    refs: refStr,
    referencedMaterialIds: validMaterialIds,
  };
  threadList.push(userMsg);
  const aiMsg = {
    role: 'ai',
    text: '',
    whisper: '',
    perspectives: [],
    citations: [],
    suggestions: [],
    commentarySteps: [],
    proposedCards: [],
    writebackFacts: [],
    safetyCategory: 'normal',
    crisis: null,
    isFallback: false,
    _streamId: streamId,
  };
  threadList.push(aiMsg);

  state.cupidAttachedIds.clear();
  closeMatDrawer();
  closeCitePeekDrawer();
  state.cupidThinking = true;
  state.cupidAbortController = controller;
  state.cupidActiveStreamPersonId = requestKey;
  state.cupidActiveStreamId = streamId;
  renderCupidChat({ forceScroll: true });

  const isStaleStream = () => (
    state.cupidActiveStreamId !== streamId || controller.signal.aborted
  );
  const isStillOnSameThread = () => (
    getActiveCupidThreadKey() === requestKey &&
    Boolean(document.getElementById('cupidFullscreen')?.classList.contains('is-open'))
  );

  const updateStreamTextInPlace = () => {
    if (!isStillOnSameThread()) return true;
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

  let didWriteback = false;
  const streamEndpoint = isGlobal
    ? '/companion/global/chat/stream'
    : `/persons/${requestKey}/chat/stream`;

  try {
    const resp = await apiFetch(streamEndpoint, {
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
      let errPayload = null;
      try {
        const errText = await resp.text();
        errPayload = errText ? JSON.parse(errText) : null;
      } catch (_) {
        errPayload = null;
      }
      const errCode = extractApiErrorCode(errPayload).toLowerCase();
      const rawDetail = (errPayload && (errPayload.error?.message || errPayload.detail || errPayload.title || errPayload.message)) || `HTTP ${resp.status}`;
      if (resp.status === 403 && (errCode === 'ai_consent_required' || /ai_consent_required/i.test(String(rawDetail)))) {
        state.aiConsent = { ...(state.aiConsent || {}), granted: false };
        const aiIdx = threadList.indexOf(aiMsg);
        if (aiIdx >= 0) threadList.splice(aiIdx, 1);
        const userIdx = threadList.indexOf(userMsg);
        if (userIdx >= 0) threadList.splice(userIdx, 1);
        return false;
      }
      const err = new Error(localizeApiError(rawDetail, resp.status, errCode));
      err.status = resp.status;
      err.errorCode = errCode;
      throw err;
    }

    const reader = resp.body.getReader();
    const decoder = new TextDecoder('utf-8');
    let buffer = '';

    const upsertProposedCard = (cardObj) => {
      if (!cardObj || typeof cardObj !== 'object') return;
      const cid = String(cardObj.cardId || cardObj.card_id || '');
      if (!cid) return;
      const idx = aiMsg.proposedCards.findIndex((x) => String(x.cardId || x.card_id || '') === cid);
      if (idx >= 0) aiMsg.proposedCards[idx] = cardObj;
      else aiMsg.proposedCards.push(cardObj);
    };

    const handleParsedEvent = ({ event: evName, data: payload, parseError }) => {
      if (isStaleStream()) return;
      if (parseError || !payload) {
        if (parseError) logDebugError('cupidSSE.parse', parseError);
        return;
      }

      if (evName === 'delta' && payload?.text) {
        aiMsg.text += payload.text;
        if (!updateStreamTextInPlace() && isStillOnSameThread()) {
          renderCupidChat();
        }
      } else if (evName === 'commentary' && payload?.text) {
        const stepTxt = String(payload.text).trim();
        if (stepTxt && !aiMsg.commentarySteps.includes(stepTxt)) {
          aiMsg.commentarySteps.push(stepTxt);
        }
        if (isStillOnSameThread() && !aiMsg.text) {
          const lbl = document.querySelector(`[data-cupid-stream-id="${streamId}"] .cupid-thinking-label`);
          if (lbl) lbl.textContent = stepTxt;
        }
      } else if (evName === 'action_card' && payload) {
        upsertProposedCard(payload);
        if (isStillOnSameThread()) renderCupidChat({ preserveScroll: true });
      } else if (evName === 'citation' && (payload?.materialId || payload?.recordId)) {
        const cid = payload.materialId || payload.recordId;
        if (!aiMsg.citations.some((c) => (c.materialId || c.recordId) === cid)) {
          aiMsg.citations.push(payload);
        }
      } else if (evName === 'whisper' && payload?.text) {
        aiMsg.whisper = payload.text;
      } else if (evName === 'perspective' && !isGlobal && requestPersonTier === 'gold' && Array.isArray(payload?.items)) {
        aiMsg.perspectives = payload.items;
      } else if (evName === 'suggestion' && Array.isArray(payload?.items)) {
        aiMsg.suggestions = payload.items;
      } else if (evName === 'writeback' && Array.isArray(payload?.items)) {
        aiMsg.writebackFacts = payload.items;
        if (payload.items.length) didWriteback = true;
      } else if (evName === 'crisis' && payload) {
        aiMsg.safetyCategory = payload.safetyCategory || (String(payload.templateId || '').includes('violence') ? 'violence_victim' : 'crisis');
        aiMsg.crisis = normalizeCrisisCard(payload, aiMsg.safetyCategory, aiMsg.text);
        if (isStillOnSameThread()) renderCupidChat();
      } else if (evName === 'done' && payload) {
        const doneCat = payload.safetyCategory || payload.safety_category || aiMsg.safetyCategory;
        if (doneCat) aiMsg.safetyCategory = doneCat;
        const doneCrisis = payload.crisisCard || payload.crisis_card || null;
        if (doneCrisis || doneCat === 'crisis' || doneCat === 'violence_victim') {
          aiMsg.crisis = normalizeCrisisCard(doneCrisis || aiMsg.crisis, doneCat, aiMsg.text);
        }
        if (payload.whisperNote && !aiMsg.whisper) aiMsg.whisper = payload.whisperNote;
        if (!isGlobal && requestPersonTier === 'gold' && Array.isArray(payload.perspectives) && payload.perspectives.length && !aiMsg.perspectives.length) {
          aiMsg.perspectives = payload.perspectives;
        }
        if (Array.isArray(payload.suggestions) && payload.suggestions.length && !aiMsg.suggestions.length) {
          aiMsg.suggestions = payload.suggestions;
        }
        if (Array.isArray(payload.citations) && payload.citations.length && !aiMsg.citations.length) {
          aiMsg.citations = payload.citations;
        }
        const doneSteps = Array.isArray(payload.commentarySteps)
          ? payload.commentarySteps
          : (Array.isArray(payload.commentary_steps) ? payload.commentary_steps : []);
        if (doneSteps.length && !aiMsg.commentarySteps.length) {
          aiMsg.commentarySteps = doneSteps;
        }
        const doneCards = Array.isArray(payload.proposedCards)
          ? payload.proposedCards
          : (Array.isArray(payload.proposed_cards) ? payload.proposed_cards : []);
        doneCards.forEach(upsertProposedCard);
        const wbDone = Array.isArray(payload.writebackFacts)
          ? payload.writebackFacts
          : (Array.isArray(payload.writeback_facts) ? payload.writeback_facts : []);
        if (wbDone.length) {
          aiMsg.writebackFacts = wbDone;
          didWriteback = true;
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
      if (done) {
        // Flush any remaining multi-byte UTF-8 sequence buffered by TextDecoder
        buffer += decoder.decode();
        break;
      }
      if (isStaleStream()) break;
      buffer += decoder.decode(value, { stream: true });
      const parsed = parseSseBlocks(buffer, { flush: false });
      buffer = parsed.remainder;
      for (const ev of parsed.events) {
        if (isStaleStream()) break;
        handleParsedEvent(ev);
      }
    }
    if (!isStaleStream() && buffer.trim()) {
      const flushed = parseSseBlocks(buffer, { flush: true });
      for (const ev of flushed.events) {
        if (isStaleStream()) break;
        handleParsedEvent(ev);
      }
    }
    if (!isStaleStream() && !aiMsg.text && !aiMsg.crisis) {
      aiMsg.text = '丘比特刚刚收到了你的话，正在整理思路，再发一次试试吧。';
    }
    if (didWriteback) {
      try {
        state.livingPagesByPerson.clear();
        await refreshBootstrap({ keepPersonId: true });
        if (document.getElementById('cupidFullscreen')?.classList.contains('is-open')) {
          syncCupidScopeHeaderUi();
        }
      } catch (err) {
        logDebugError('cupidWriteback.refreshBootstrap', err);
      }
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
        const idx = threadList.indexOf(aiMsg);
        if (idx >= 0) threadList.splice(idx, 1);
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
    if (isStillOnSameThread()) {
      renderCupidChat();
    } else {
      syncCupidComposerState();
    }
  }
}

/* ============================================================================
   8. LIQUID GLASS SHEETS & 21-MODAL FOCUS TRAP / INERT / RETURN-FOCUS MANAGER (MW-083)
   ============================================================================ */
const MODAL_STACK_ORDER = [
  'mwPolicyModal',
  'mwPinModal',
  'mwConfirmModal',
  'mwForgetModal',
  'stepUpOtpModal',
  'crisisModalOverlay',
  'authGateOverlay',
  'mwTicketModal',
  'lightboxOverlay',
  'spotlightOverlay',
  'voiceArcStage',
  'cupidCitePeekDrawer',
  'cupidMatDrawer',
  'cupidFullscreen',
  'mwDisputeLedgerModal',
  'mwCardActionSheet',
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

  if (topModal && topId !== prevTopModalId && !modalReturnFocusMap.has(topId)) {
    const opener = document.activeElement;
    if (opener && opener instanceof HTMLElement && opener !== document.body && !topModal.contains(opener)) {
      modalReturnFocusMap.set(topId, opener);
    }
  }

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
  for (const mid of [...modalReturnFocusMap.keys()]) {
    const mel = document.getElementById(mid);
    if (!mel || !mel.classList.contains('is-open')) {
      modalReturnFocusMap.delete(mid);
    }
  }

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

  // When Cupid Material Drawer or Citation Peek Drawer is active inside Cupid Fullscreen, inert sibling subtrees
  const drawerActive = topId === 'cupidMatDrawer' || topId === 'cupidCitePeekDrawer';
  const cupidEl = document.getElementById('cupidFullscreen');
  if (cupidEl) {
    ['.cupid-head', '#cupidScopeSwitch', '#cupidChatBody', '.cupid-foot'].forEach((sel) => {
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

  const modalOpen = Boolean(topModal);
  const dockEl = document.getElementById('glebTriDock');
  const layers = [
    document.querySelector('.top-bar'),
    document.getElementById('mainScroller'),
    dockEl,
    document.getElementById('offlineBanner'),
    document.getElementById('v15SimTopbar'),
  ];
  layers.forEach((el) => {
    if (!el) return;
    // Part II #8: NEVER set inert on #glebTriDock while physical press-and-hold gesture is active on #dockVoiceOrb
    // (setting inert on the active pointer target causes WebKit WKWebView to fire synthetic pointercancel!)
    if (el === dockEl && topId === 'voiceArcStage' && state.voiceArc.orbHoldActive) {
      el.removeAttribute('aria-hidden');
      setElementInert(el, false);
      return;
    }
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
  if (state.playingVoiceId) {
    stopVoicePlayback({ resetProgress: false });
  }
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
  state.livingPageEditOpen = false;
  state.wheelEditReminderId = null;
  state.cardActionTarget = null;
  state.inboxRevealedIds.clear();
  syncModalAriaState({ suppressReturnFocus });
}

/* Sheet 1: 人物档案口袋 (Full CRUD: Person, Living Page, Background Portrait, Reminders, Facts + Forget) */
function buildDossierLivingPageInnerHtml(p, dossierVeiled) {
  const livingPage = state.livingPagesByPerson.get(p.id) || null;
  const livingLoading = state.livingPageLoadingIds.has(p.id);
  const lpPins = Array.isArray(livingPage?.userPinnedOverrides) ? livingPage.userPinnedOverrides : [];
  const lpMilestones = Array.isArray(livingPage?.sharedMilestones) ? livingPage.sharedMilestones.slice(0, 4) : [];
  const lpNotes = Array.isArray(livingPage?.practicalNotes) ? livingPage.practicalNotes.slice(0, 4) : [];
  const lpGaps = (Array.isArray(livingPage?.epistemicGaps) ? livingPage.epistemicGaps : [])
    .map(formatLivingGapDisplay)
    .filter(Boolean)
    .slice(0, 3);
  const cleanArc = cleanLivingPageArcText(livingPage?.relationshipArc || '');
  return `
    <div class="s-label">
      <span>关系活页 · 自动沉淀</span>
      ${!dossierVeiled && livingPage ? `
        <button class="dossier-mini-btn" id="btnDossierEditLivingPage" type="button">${state.livingPageEditOpen ? '收起编辑' : '编辑置顶'}</button>
      ` : `<span>${livingLoading ? '整理中…' : (livingPage ? '自动更新' : '手帐同步')}</span>`}
    </div>
    ${dossierVeiled ? `
      <div class="fluted-veil-box is-veiled is-compact">
        <div class="fluted-raw-text">边界关系活页已收起</div>
        <div class="fluted-glass-overlay">
          <span style="font-size:12px;color:#243445;font-weight:500;">边界关系活页已收起 · 轻触展开档案</span>
          <button class="fluted-unveil-btn" id="btnDossierUnveilLiving" type="button">查看活页</button>
        </div>
      </div>
    ` : state.livingPageEditOpen && livingPage ? `
      <form class="dossier-inline-form" id="editLivingPageForm">
        <textarea class="dossier-inline-textarea living-page-textarea" id="editLivingArcInput" rows="3" maxlength="480" placeholder="关系近况与相处脉络（留空可清空）…" aria-label="关系活页近况摘要">${escapeHtml(cleanArc)}</textarea>
        <textarea class="dossier-inline-textarea living-page-textarea" id="editLivingPinsInput" rows="3" placeholder="置顶你的自定备注（每行一条，AI 永远优先尊重）…" aria-label="关系活页置顶备注">${escapeHtml(lpPins.join('\n'))}</textarea>
        <div style="display:flex;gap:8px;justify-content:flex-end;">
          <button class="s-pill" id="btnCancelLivingPageEdit" type="button">取消</button>
          <button class="s-btn-primary" id="btnSaveLivingPageEdit" type="submit" style="height:34px;padding:0 16px;font-size:12.5px;">保存活页</button>
        </div>
      </form>
    ` : livingPage ? `
      <div class="living-page-arc">${escapeHtml(cleanArc || `「${p.name}」的相处故事与偏好会随着日常手帐在这里温和沉淀。`)}</div>
      ${lpPins.length ? `
        <div class="living-page-pins">
          ${lpPins.map((pin) => `<span class="living-page-pin-chip">📌 ${escapeHtml(cleanJournalBodyText(pin))}</span>`).join('')}
        </div>
      ` : ''}
      ${lpMilestones.length ? `
        <div class="living-page-milestones">
          ${lpMilestones.map((ms) => `
            <div class="living-page-milestone-row">
              ${ms.happenedOn ? `<span class="living-page-date-tag">${escapeHtml(ms.happenedOn)}</span>` : ''}
              <span>${escapeHtml(cleanJournalBodyText(ms.summary || ''))}</span>
            </div>
          `).join('')}
        </div>
      ` : ''}
      ${lpNotes.length ? `
        <div class="living-page-notes-row">
          ${lpNotes.map((nt) => `<span class="living-page-note-chip">${escapeHtml(cleanJournalBodyText(nt))}</span>`).join('')}
        </div>
      ` : ''}
      ${lpGaps.length ? `
        <div class="living-page-gap-line">仍待了解：${escapeHtml(lpGaps.join('；'))}</div>
      ` : ''}
    ` : `
      <div style="font-size:12.5px;opacity:0.78;">${livingLoading ? '正在整理你们的共同记忆与相处脉络…' : '随着日常手帐累积，这里会自动沉淀你们的共同故事与置顶备注。'}</div>
    `}
  `;
}

async function toggleDossierVeilForPerson(p) {
  if (!p) return;
  const isVeiled = isSilverPerson(p) && !state.shieldGlobalOpen && !state.dossierRevealedIds.has(p.id);
  if (isVeiled) {
    if (!state.silverVaultUnlocked) {
      const ok = await ensureSilverPinUnlocked();
      if (!ok) return;
    }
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
}

function wireDossierLivingPageCard(card, p, onUnveil) {
  if (!card || !p) return;
  const resolvedUnveil = typeof onUnveil === 'function' ? onUnveil : () => toggleDossierVeilForPerson(p);
  attachImeEnterGuard(card.querySelector('#editLivingArcInput'));
  attachImeEnterGuard(card.querySelector('#editLivingPinsInput'));
  card.querySelector('#btnDossierUnveilLiving')?.addEventListener('click', () => {
    resolvedUnveil();
  });
  card.querySelector('#btnDossierEditLivingPage')?.addEventListener('click', () => {
    state.livingPageEditOpen = !state.livingPageEditOpen;
    renderDossierLivingPageCard(p, resolvedUnveil);
  });
  card.querySelector('#btnCancelLivingPageEdit')?.addEventListener('click', () => {
    state.livingPageEditOpen = false;
    renderDossierLivingPageCard(p, resolvedUnveil);
  });
  card.querySelector('#editLivingPageForm')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const arcVal = (card.querySelector('#editLivingArcInput')?.value || '').trim();
    const pinsRaw = card.querySelector('#editLivingPinsInput')?.value || '';
    const pinsList = pinsRaw.split(/\r?\n/).map((ln) => ln.trim()).filter(Boolean).slice(0, 12);
    const saveBtn = card.querySelector('#btnSaveLivingPageEdit');
    if (saveBtn) saveBtn.disabled = true;
    try {
      const patchBody = {
        relationshipArc: arcVal,
        userPinnedOverrides: pinsList,
      };
      const updated = await apiJson(`/persons/${p.id}/living-page`, {
        method: 'PATCH',
        body: patchBody,
      });
      if (updated && updated.personId) {
        state.livingPagesByPerson.set(p.id, updated);
      }
      state.livingPageEditOpen = false;
      renderDossierLivingPageCard(p, resolvedUnveil);
      showToast('✓ 已保存关系活页与置顶备注');
    } catch (err) {
      if (saveBtn) saveBtn.disabled = false;
      showToast(err.message || '保存关系活页失败');
    }
  });
}

function renderDossierLivingPageCard(p, onUnveil = null) {
  const card = document.getElementById('dossierLivingPageCard');
  if (!card || !p) return;
  const dossierVeiled = isSilverPerson(p) && !state.shieldGlobalOpen && !state.dossierRevealedIds.has(p.id);
  const resolvedUnveil = typeof onUnveil === 'function' ? onUnveil : () => toggleDossierVeilForPerson(p);
  card.innerHTML = buildDossierLivingPageInnerHtml(p, dossierVeiled);
  wireDossierLivingPageCard(card, p, resolvedUnveil);
}

function openDossierSheet() {
  if (state.playingVoiceId) {
    stopVoicePlayback({ resetProgress: false });
  }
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
  const livingPage = state.livingPagesByPerson.get(p.id) || null;
  const livingLoading = state.livingPageLoadingIds.has(p.id);
  const cleanShortMemo = cleanJournalBodyText(p.shortMemo || p.contextSub || '');
  const tierLbl = TIER_META[p.tier]?.label || '';
  const roleStr = normalizeConsumerRole(p.role);
  const dossierRoleLabel = roleStr
    ? (tierLbl && roleStr.includes(tierLbl) ? roleStr : (tierLbl ? `${tierLbl} · ${roleStr}` : roleStr))
    : (tierLbl || '朋友');

  body.innerHTML = `
    <div class="s-card">
      <div class="s-label">
        <span>${escapeHtml(dossierRoleLabel)}</span>
        <button class="dossier-mini-btn" id="btnDossierEditPerson" type="button">${state.dossierEditPersonOpen ? '收起编辑' : '编辑资料'}</button>
      </div>
      ${state.dossierEditPersonOpen ? `
        <form class="dossier-inline-form" id="editPersonForm">
          <input class="dossier-inline-input" id="editPersonName" type="text" maxlength="40" required placeholder="姓名" value="${escapeHtml(p.name)}" aria-label="人物姓名" />
          <input class="dossier-inline-input" id="editPersonRole" type="text" maxlength="40" placeholder="关系身份（如：朋友 / 家人 / 同事）" value="${escapeHtml(p.roleTag || '')}" aria-label="关系身份" />
          <textarea class="dossier-inline-textarea" id="editPersonMemo" maxlength="240" placeholder="写一句相处备注…" aria-label="相处备注">${escapeHtml(cleanShortMemo)}</textarea>
          <div style="display:flex;gap:8px;justify-content:flex-end;">
            <button class="s-pill" id="btnCancelPersonEdit" type="button">取消</button>
            <button class="s-btn-primary" id="btnSavePersonEdit" type="submit" style="height:34px;padding:0 16px;font-size:12.5px;">保存资料</button>
          </div>
        </form>
      ` : dossierVeiled ? `
        <div class="fluted-veil-box is-veiled is-compact">
          <div class="fluted-raw-text">边界留痕已收起 · 银箭档案默认遮蔽</div>
          <div class="fluted-glass-overlay">
            <span style="font-size:12px;color:#243445;font-weight:500;">边界留痕已收起 · 轻触展开档案</span>
            <button class="fluted-unveil-btn" id="btnDossierUnveilBrief" type="button">查看原文</button>
          </div>
        </div>
      ` : (!livingPage && cleanShortMemo ? `
        <div style="font-family:var(--font-serif);font-size:13.5px;line-height:1.65;opacity:0.9;">${escapeHtml(cleanShortMemo)}</div>
      ` : '')}
      <button class="s-btn-primary" id="btnDossierToCupid" type="button" style="width:fit-content;height:34px;font-size:12.5px;">让丘比特帮我准备 →</button>
    </div>

    <div class="s-card living-page-card" id="dossierLivingPageCard">
      ${buildDossierLivingPageInnerHtml(p, dossierVeiled)}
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
        ` : `<div style="font-size:12px;opacity:0.78;">上传一张人物相片或生活留影，页面会自动融入照片里的柔和光影。</div>`}
      </div>
    ` : `
      <div class="s-card">
        <div class="s-label">
          <span>银箭零照片隐私保护</span>
          <button class="s-pill ${dossierVeiled ? '' : 'is-active'}" id="btnToggleDossierVeil" type="button" style="height:24px;font-size:11px;">${dossierVeiled ? '临时查看档案' : '收起档案留痕'}</button>
        </div>
        <div style="font-size:12.5px;line-height:1.6;opacity:0.86;">银箭模式严格零照片以守护心理边界。本页不设背景摄影、不上传照片、不渲染彩墨流光，所有边界留痕与玉签默认由长虹玻璃幕布收起。</div>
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
        const isTaboo = isGenuineTabooFact(f);
        if (isEditingThis) {
          const curCat = factCategoryFromFact(f, p.tier);
          const editOpts = EDIT_FACT_CATEGORY_OPTIONS.filter(
            (opt) => FACT_CATEGORY_OPTIONS.some((base) => base.key === opt.key) || opt.key === curCat || ['event', 'wish', 'date', 'promise'].includes(opt.key),
          );
          return `
            <form class="dossier-inline-form dossier-fact-row" id="editFactForm" data-edit-fact-id="${escapeHtml(f.id)}" style="flex-direction:column;">
              <div class="fact-cat-picker" id="editFactCatRow" role="radiogroup" aria-label="玉签分类">
                ${editOpts.map((opt) => `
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
              <span class="fact-kind-badge ${isTaboo ? 'is-taboo' : ''}">${escapeHtml(f.kind)}</span>${escapeHtml(cleanJournalBodyText(f.text))}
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
        <div style="display:flex;flex-direction:column;gap:8px;">
          <button class="s-btn-ghost" id="btnDossierForgetTopic" type="button" style="min-height:40px;">🧹 彻底遗忘关于「${escapeHtml(p.name)}」的某段记忆…</button>
          <button class="s-btn-danger" id="btnDossierDeletePerson" type="button">删除「${escapeHtml(p.name)}」与手帐页</button>
        </div>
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

  body.querySelector('#btnDossierForgetTopic')?.addEventListener('click', () => {
    openForgetModal({ personId: p.id, personName: p.name });
  });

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
      state.livingPagesByPerson.delete(p.id);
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

  body.querySelector('#btnDossierToCupid').addEventListener('click', () => openCupid('person'));
  const toggleDossierVeil = () => toggleDossierVeilForPerson(p);
  body.querySelector('#btnToggleDossierVeil')?.addEventListener('click', toggleDossierVeil);
  body.querySelector('#btnDossierUnveilBrief')?.addEventListener('click', toggleDossierVeil);
  body.querySelector('#btnDossierUnveilFacts')?.addEventListener('click', toggleDossierVeil);
  wireDossierLivingPageCard(body.querySelector('#dossierLivingPageCard'), p, toggleDossierVeil);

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

  // Reminder Done / Lead / Edit / Delete (MW-072 & UX-P3-01: resolve ACTUAL target event date, never 7-day-early push timestamp!)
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
        const userTz = state.preferences?.timezone || 'Asia/Shanghai';
        const actualTargetIso = resolveReminderEventDate(updated, { userTz })
          || (updated.nextFireAt ? String(updated.nextFireAt).slice(0, 10) : '');
        showToast(actualTargetIso ? `✓ 本次已记完，循环提醒已推进至下一年（${actualTargetIso}）` : '✓ 本次已记完，循环提醒已顺延至下一年');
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
    const initialCatKey = targetFact ? factCategoryFromFact(targetFact, p.tier) : 'preference';
    let editCatKey = initialCatKey;
    let userChangedCat = false;
    editFactForm.querySelectorAll('[data-edit-fact-cat]').forEach((btn) => {
      btn.addEventListener('click', () => {
        editCatKey = btn.dataset.editFactCat;
        userChangedCat = true;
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
      const nextType = (!userChangedCat && targetFact.type) ? targetFact.type : spec.type;
      const nextPolarity = (!userChangedCat && targetFact.polarity) ? targetFact.polarity : spec.polarity;
      try {
        await apiJson(`/facts/${targetFact.id}`, {
          method: 'PATCH',
          headers: { 'If-Match': `"${targetFact.version}"` },
          body: { type: nextType, polarity: nextPolarity, content },
        });
        state.dossierEditFactId = null;
        await refreshBootstrap({ keepPersonId: true });
        openDossierSheet();
        showToast(`✓ 已更新为「${spec.label}」`);
      } catch (err) {
        showToast(err.message || '更新记忆条目失败');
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
      showToast('已淡忘此条记录（可在档案中撤销恢复）');
    } catch (err) { showToast(err.message || '淡忘失败'); }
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
      showToast('✓ 已撤销淡忘并恢复记录');
    } catch (err) {
      state.lastFadedFactByPerson.delete(p.id);
      showToast(err.message || '恢复失败');
    }
  });

  body.querySelectorAll('[data-fact-del]').forEach((b) => b.addEventListener('click', async () => {
    const f = p.facts.find((x) => x.id === b.dataset.factDel);
    if (!f) return;
    const ok = await openConfirmModal({
      title: '删除喜好与忌口',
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
      showToast('已删除该条喜好忌口');
    } catch (err) { showToast(err.message || '删除失败'); }
  }));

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
      state.livingPagesByPerson.delete(p.id);
      await refreshBootstrap({ keepPersonId: true });
      openDossierSheet();
      showToast(`✦ 已以「${spec.label}」加密记入档案`);
    } catch (err) { showToast(err.message || '添加失败'); }
  });

  if (!wasOpen) {
    openSheet('dossierSheet');
    body.scrollTop = 0;
    requestAnimationFrame(() => { body.scrollTop = 0; });
  } else {
    body.scrollTop = prevScrollTop;
  }

  if (!dossierVeiled && !livingPage && !livingLoading) {
    loadPersonLivingPage(p.id, { force: false });
  }
}

/* ============================================================================
   Sheet 2: `cmdk` 瞬跳人物名册 + 折叠收件箱 + 银箭隐身档案夹 (Decisions #2 & #3)
   ============================================================================ */
let _dirSilverPinPanelOpen = false;

function openDirectorySheet(focusNew = false) {
  if (focusNew) state.showNewPersonForm = true;
  state.dirSearchQuery = '';
  _dirSilverPinPanelOpen = false;
  renderDirectorySheet();
  openSheet('directorySheet');
  const body = document.getElementById('directorySheetBody');
  if (body) body.scrollTop = 0;
}

function personMatchesDirectoryQuery(p, rawQuery) {
  const q = String(rawQuery || '').trim().toLowerCase();
  if (!q) return true;
  const hay = `${p.name || ''} ${p.role || ''} ${p.roleTag || ''} ${p.shortMemo || ''} ${p.contextSub || ''} ${p.pinyinInitials || ''} ${p.pinyinFull || ''}`.toLowerCase();
  return hay.includes(q);
}

function renderDirectoryPersonRowsHtml() {
  // Decision #3: Silver Shield contacts NEVER appear in the open directory list!
  const nonSilverAll = state.people.filter((p) => !isSilverPerson(p));
  let filtered = nonSilverAll.filter((p) => {
    if (state.dirFilter === 'gold' && p.tier !== 'gold') return false;
    if (state.dirFilter === 'crystal' && p.tier !== 'crystal') return false;
    return personMatchesDirectoryQuery(p, state.dirSearchQuery);
  });

  filtered = [...filtered].sort((a, b) => {
    const diff = getPersonLatestActivityMs(b) - getPersonLatestActivityMs(a);
    if (diff !== 0) return diff;
    return String(a.azBucket || '#').localeCompare(String(b.azBucket || '#'));
  });

  if (!filtered.length) {
    return `
      <div class="s-card" style="text-align:center;padding:20px 14px;font-size:13px;opacity:0.78;">
        ${state.dirSearchQuery ? `未找到匹配「${escapeHtml(state.dirSearchQuery)}」的好友` : '当前筛选下暂无好友，轻点右上角「+ 新添好友」或底部「＋」直接随记建档。'}
      </div>
    `;
  }

  return filtered.map((p) => {
    const imgUrl = p.mainPhotoUrl ? sanitizeImageUrl(p.mainPhotoUrl) : '';
    const previewTxt = p.shortMemo || p.contextSub || (p.records.length ? `${p.records.length} 条手帐记录` : '新添好友 · 轻点记下第一笔');
    const isCurrent = state.scale !== 'moments' && p.id === state.personId;
    const pageCountLabel = p.records.length > 0 ? `${p.records.length} 页 ›` : '查看 ›';
    return `
      <button class="dir-person-row ${isCurrent ? 'is-active' : ''}" data-pick-person="${escapeHtml(p.id)}" type="button">
        <span class="dir-avatar">${imgUrl ? `<img src="${escapeHtml(imgUrl)}" alt="" />` : escapeHtml(p.initial || p.name.slice(0, 1))}</span>
        <span style="flex:1;min-width:0;">
          <div style="display:flex;align-items:center;gap:6px;">
            <strong style="font-size:14px;">${escapeHtml(p.name)}</strong>
            <span style="font-size:11px;opacity:0.78;">${escapeHtml(p.role)}</span>
          </div>
          <div style="font-size:11.5px;opacity:0.78;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:2px;">${escapeHtml(previewTxt)}</div>
        </span>
        <span style="font-size:11.5px;opacity:0.78;">${pageCountLabel}</span>
      </button>
    `;
  }).join('');
}

function wireDirectoryPersonRowClicks(container) {
  if (!container) return;
  container.querySelectorAll('[data-pick-person]').forEach((b) => {
    b.addEventListener('click', () => {
      selectPerson(b.dataset.pickPerson);
      closeAllSheets();
    });
  });
}

function renderDirectorySheet() {
  const body = document.getElementById('directorySheetBody');
  if (!body) return;
  if (state.dirFilter === 'silver') state.dirFilter = 'all';

  const nonSilverPeople = state.people.filter((p) => !isSilverPerson(p));
  const silverPeople = state.people.filter((p) => isSilverPerson(p));
  const mergeablePeople = state.people.filter((p) => !isSilverPerson(p) || state.silverVaultUnlocked);
  const coolingItems = state.inboxItems.filter((it) => it.kind === 'venting_hold');
  const pendingItems = state.inboxItems.filter((it) => it.kind !== 'venting_hold');
  const totalInboxItems = pendingItems.length + coolingItems.length;
  if (totalInboxItems === 0 && state.dirInboxExpanded) {
    state.dirInboxExpanded = false;
  }
  state.inboxExpanded = Boolean(state.dirInboxExpanded);
  const hasDemo = Boolean(state.authCapabilities?.devQuickLoginEnabled)
    && state.people.some((p) => p.isDemoSeed === true);

  const renderTierPickerHtml = (itemId) => {
    const chosen = state.inboxTierDraftById.get(itemId) || 'crystal';
    const opts = [
      { key: 'crystal', label: '水晶箭' },
      { key: 'gold', label: '金箭' },
      { key: 'silver', label: '银箭' },
    ];
    return `
      <div class="inbox-tier-picker" role="radiogroup" aria-label="选择新人物关系级别">
        <span class="inbox-tier-picker-label">建页级别：</span>
        ${opts.map((opt) => `
          <button class="s-pill inbox-tier-opt ${chosen === opt.key ? 'is-active' : ''}" data-inbox-tier-for="${escapeHtml(itemId)}" data-tier-val="${opt.key}" type="button" role="radio" aria-checked="${chosen === opt.key ? 'true' : 'false'}">${opt.label}</button>
        `).join('')}
      </div>
    `;
  };

  const renderInlineRenameAndMergeHtml = (it, defaultName) => {
    const renameOpen = state.inboxRenameOpenIds.has(it.id);
    const mergeOpen = state.inboxMergeOpenIds.has(it.id);
    const draftName = state.inboxRenameDraftById.has(it.id)
      ? state.inboxRenameDraftById.get(it.id)
      : defaultName;
    return `
      <div class="inbox-inline-actions">
        <button class="s-pill ${renameOpen ? 'is-active' : ''}" data-inbox-toggle-rename="${escapeHtml(it.id)}" type="button">${renameOpen ? '收起改名' : '✎ 改名'}</button>
        ${mergeablePeople.length ? `
          <button class="s-pill ${mergeOpen ? 'is-active' : ''}" data-inbox-toggle-merge="${escapeHtml(it.id)}" type="button">${mergeOpen ? '收起归并' : '↗ 归入已有好友'}</button>
        ` : ''}
      </div>
      ${renameOpen ? `
        <div style="display:flex;gap:6px;align-items:center;margin-top:6px;">
          <input class="s-field-input" data-inbox-rename-input="${escapeHtml(it.id)}" type="text" maxlength="40" value="${escapeHtml(draftName)}" placeholder="修改好友称呼或真名…" aria-label="修改新人物姓名" style="flex:1;font-size:16px;" />
        </div>
      ` : ''}
      ${mergeOpen && mergeablePeople.length ? `
        <div class="s-pill-row" role="group" aria-label="选择归入的已有好友" style="margin-top:6px;">
          ${mergeablePeople.slice(0, 8).map((mp) => {
            const mpTier = TIER_META[mp.tier]?.label || '';
            return `<button class="s-pill is-active" data-inbox-assign="${escapeHtml(it.id)}" data-target-pid="${escapeHtml(mp.id)}" data-target-name="${escapeHtml(mp.name)}" type="button">归入「${escapeHtml(mp.name)}」${mpTier ? ` · ${escapeHtml(mpTier)}` : ''}</button>`;
          }).join('')}
        </div>
      ` : ''}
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
    const labelTarget = it.personName || existingPerson?.name || it.mention || '新朋友';
    const hasNonSilverCand = candidates.some((c) => c.tier !== 'silver');
    const allCandsSilver = candidates.length > 0 && candidates.every((c) => c.tier === 'silver');
    const visibleCandidates = (isDisambig && !state.silverVaultUnlocked && hasNonSilverCand)
      ? candidates.filter((c) => c.tier !== 'silver')
      : candidates;
    const isSilverItem = Boolean(
      (existingPerson && isSilverPerson(existingPerson))
      || (!isDisambig && candidates.some((c) => c.tier === 'silver'))
      || (isDisambig && allCandsSilver),
    );
    const itemVeiled = isSilverItem && (!state.silverVaultUnlocked || (!state.shieldGlobalOpen && !state.inboxRevealedIds.has(it.id)));

    const renderInboxContentBlock = (fallbackText) => {
      if (itemVeiled) {
        return `
          <div class="fluted-veil-box is-veiled is-compact">
            <div class="fluted-raw-text">银箭边界待核对留痕 · 轻触展开查看</div>
            <div class="fluted-glass-overlay">
              <span style="font-size:12px;color:#243445;font-weight:500;">银箭边界待核对留痕 · 轻触展开查看</span>
              <button class="fluted-unveil-btn" data-inbox-unveil="${escapeHtml(it.id)}" type="button">展开查看</button>
            </div>
          </div>
        `;
      }
      const rawSummary = cleanJournalBodyText(it.summary || fallbackText || '');
      const isLongSummary = rawSummary.length > 56;
      const isSummaryExpanded = state.expandedInboxIds.has(it.id);
      const factsHtml = itemFacts.length
        ? `<div class="inbox-facts-preview">${itemFacts.map((f) => {
            const isTaboo = isGenuineTabooFact(f);
            return `<div class="inbox-fact-line"><span class="fact-kind-badge ${isTaboo ? 'is-taboo' : ''}">${escapeHtml(factDisplayLabel(f))}</span><span>${escapeHtml(cleanJournalBodyText(f.content || ''))}</span></div>`;
          }).join('')}</div>`
        : '';
      const reveilBtn = isSilverItem
        ? `<button class="s-pill" data-inbox-reveil="${escapeHtml(it.id)}" type="button" style="width:fit-content;">收起留痕</button>`
        : '';
      return `
        <div class="inbox-summary-text ${isLongSummary && !isSummaryExpanded ? 'is-clamped' : ''}" data-inbox-expand="${escapeHtml(it.id)}">${escapeHtml(rawSummary)}</div>
        ${isLongSummary ? `<button class="inbox-expand-link" data-inbox-expand="${escapeHtml(it.id)}" type="button" aria-expanded="${isSummaryExpanded ? 'true' : 'false'}">${isSummaryExpanded ? '收起全文 ▴' : '展开全文 ▾'}</button>` : ''}
        ${factsHtml}${reveilBtn}
      `;
    };

    if (isFactConfirm) {
      const heading = resolveInboxFactConfirmHeading(it, itemFacts, isConflict);
      return `
        <div class="s-card inbox-card ${isConflict ? 'is-conflict-card' : ''}" data-inbox-kind="${escapeHtml(it.kind)}">
          <div class="s-label">
            <span>${escapeHtml(heading)}</span>
            <span>${escapeHtml(labelTarget)}</span>
          </div>
          ${renderInboxContentBlock(isConflict ? '新记录与既有档案存在变动，请确认是否更新覆盖。' : '请核对以下提取内容是否记入档案。')}
          <div class="s-pill-row">
            <button class="s-pill is-active" data-inbox-confirm="${escapeHtml(it.id)}" data-inbox-person-id="${escapeHtml(it.personId || '')}" data-inbox-name="${escapeHtml(labelTarget)}" type="button">${isConflict ? '确认更新覆盖' : '确认入档'}</button>
            <button class="s-pill" data-inbox-keep="${escapeHtml(it.id)}" type="button">仅留作手帐</button>
            <button class="s-pill" data-inbox-discard="${escapeHtml(it.id)}" type="button">忽略</button>
          </div>
        </div>
      `;
    }

    if (isDisambig) {
      const rawMention = it.mention || labelTarget || '新朋友';
      const displayDraft = state.inboxRenameDraftById.get(it.id) || rawMention;
      return `
        <div class="s-card inbox-card is-disambig-card" data-inbox-kind="person_disambiguation">
          <div class="s-label"><span>同名好友 · 选择归属</span><span>${escapeHtml(displayDraft)}</span></div>
          ${renderInboxContentBlock('检测到多位同名或相近称呼朋友，请选择本次记录归属对象。')}
          ${visibleCandidates.length ? `
            <div class="s-pill-row" role="group" aria-label="候选人物列表">
              ${visibleCandidates.slice(0, 6).map((cand) => {
                const candTier = TIER_META[cand.tier]?.label || '';
                return `<button class="s-pill is-active" data-inbox-assign="${escapeHtml(it.id)}" data-target-pid="${escapeHtml(cand.personId)}" data-target-name="${escapeHtml(cand.displayName || '朋友')}" type="button">归属「${escapeHtml(cand.displayName || '朋友')}」${candTier ? ` · ${escapeHtml(candTier)}` : ''}</button>`;
              }).join('')}
            </div>
          ` : ''}
          ${renderInlineRenameAndMergeHtml(it, rawMention)}
          ${renderTierPickerHtml(it.id)}
          <div class="s-pill-row">
            <button class="s-pill" data-inbox-create="${escapeHtml(it.id)}" data-inbox-name="${escapeHtml(rawMention)}" type="button">新建人物并归档</button>
            <button class="s-pill" data-inbox-discard="${escapeHtml(it.id)}" type="button">暂不归档</button>
          </div>
        </div>
      `;
    }

    const rawNewName = it.mention || '新朋友';
    const effectiveNewName = state.inboxRenameDraftById.get(it.id) || rawNewName;
    return `
      <div class="s-card inbox-card is-new-person-card" data-inbox-kind="${escapeHtml(it.kind || 'new_person_confirm')}">
        <div class="s-label"><span>待确认新朋友</span><span>${escapeHtml(effectiveNewName)}</span></div>
        ${renderInboxContentBlock('')}
        ${renderInlineRenameAndMergeHtml(it, rawNewName)}
        ${renderTierPickerHtml(it.id)}
        <div class="s-pill-row">
          <button class="s-pill is-active" data-inbox-create="${escapeHtml(it.id)}" data-inbox-name="${escapeHtml(rawNewName)}" type="button">新建人物并归档</button>
          <button class="s-pill" data-inbox-discard="${escapeHtml(it.id)}" type="button">暂不归档</button>
        </div>
      </div>
    `;
  }).join('') : '';

  const coolingHtml = coolingItems.length ? `
    <div class="s-card" id="dirCoolingCard">
      <div class="s-label"><span>72 小时冷静区 · 金箭关系保护</span><span>${coolingItems.length} 条</span></div>
      ${coolingItems.map((cz) => {
        const remText = formatCoolingRemaining(cz.expiresAt, cz.createdAt);
        const czOwner = cz.personId
          ? state.people.find((x) => x.id === cz.personId)
          : (cz.personName ? state.people.find((x) => x.name === cz.personName) : null);
        const czVeiled = Boolean(czOwner && isSilverPerson(czOwner)) && (!state.silverVaultUnlocked || (!state.shieldGlobalOpen && !state.inboxRevealedIds.has(cz.id)));
        return `
          <div class="inbox-cooling-item" data-cooling-id="${escapeHtml(cz.id)}" style="font-size:12.5px;line-height:1.58;opacity:0.92;padding-top:6px;">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;font-size:11.5px;margin-bottom:4px;">
              <span style="opacity:0.80;">${escapeHtml(cz.personName || '金箭保护')} · 72 小时情绪缓冲</span>
              <span class="inbox-cooling-countdown" data-expires-at="${escapeHtml(cz.expiresAt || '')}">${escapeHtml(remText)}</span>
            </div>
            ${czVeiled ? `
              <div class="fluted-veil-box is-veiled is-compact">
                <div class="fluted-raw-text">银箭边界待核对留痕 · 轻触展开查看</div>
                <div class="fluted-glass-overlay">
                  <span style="font-size:12px;color:#243445;font-weight:500;">银箭边界待核对留痕 · 轻触展开查看</span>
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
      }).join('')}
    </div>
  ` : '';

  body.innerHTML = `
    ${state.showNewPersonForm ? `
      <form class="s-card" id="newPersonForm">
        <div class="s-label"><span>新添一页手帐好友</span><button type="button" id="btnCancelNewP" aria-label="收起新建人物表单" style="opacity:0.78;">收起</button></div>
        <input class="s-field-input" id="newPName" type="text" aria-label="人物姓名" placeholder="输入朋友称呼或姓名…" required style="font-size:16px;" />
        <input class="s-field-input" id="newPRole" type="text" aria-label="关系身份" placeholder="关系身份（选填，如：朋友 / 家人 / 同事）" style="font-size:16px;" />
        <input class="s-field-input" id="newPMemo" type="text" aria-label="初印象或小习惯" placeholder="一句初印象或小习惯（选填）" style="font-size:16px;" />
        <div class="s-pill-row" id="newPTierRow" role="radiogroup" aria-label="选择关系分层级别">
          <button class="s-pill is-active" data-new-tier="crystal" type="button" role="radio" aria-checked="true">水晶箭 · 记友</button>
          <button class="s-pill" data-new-tier="gold" type="button" role="radio" aria-checked="false">金箭 · 记爱</button>
          <button class="s-pill" data-new-tier="silver" type="button" role="radio" aria-checked="false">银箭 · 边界</button>
        </div>
        <div id="newPSilverPinWrap" hidden style="display:none;flex-direction:column;gap:4px;">
          <label for="newPSilverPinInput" style="font-size:12px;opacity:0.84;">🔒 设置银箭独立保护密码（4–6 位纯数字）</label>
          <input class="s-field-input dir-silver-pin-input" id="newPSilverPinInput" type="password" inputmode="numeric" maxlength="6" placeholder="设置 4–6 位数字保护密码" aria-label="设置银箭独立保护密码" style="font-size:16px;letter-spacing:0.12em;" />
        </div>
        <button class="s-btn-primary" type="submit">添入名册并建页</button>
      </form>
    ` : ''}

    <!-- cmdk Instant Search Bar (16px font-size prevents iOS Safari auto-zoom! Supports Chinese + Pinyin initials) -->
    <div class="dir-search-sticky-dock">
      <div class="dir-search-wrap dir-search-bar">
        <input class="s-field-input dir-search-input" id="dirSearchInput" type="search" value="${escapeHtml(state.dirSearchQuery)}" placeholder="搜索姓名、拼音首字母或身份…" aria-label="搜索好友姓名或拼音首字母" autocomplete="off" style="font-size:16px;" />
      </div>
    </div>

    <!-- Filter Chips (No plaintext Silver chip — Silver lives inside Stealth Vault folder below!) -->
    <div class="s-pill-row dir-filter-chips" role="tablist" aria-label="好友分组筛选">
      <button class="s-pill dir-filter-chip ${state.dirFilter === 'all' ? 'is-active' : ''}" data-df="all" role="tab" aria-selected="${state.dirFilter === 'all' ? 'true' : 'false'}" type="button">全部 (${nonSilverPeople.length})</button>
      <button class="s-pill dir-filter-chip ${state.dirFilter === 'gold' ? 'is-active' : ''}" data-df="gold" role="tab" aria-selected="${state.dirFilter === 'gold' ? 'true' : 'false'}" type="button">金箭 (${nonSilverPeople.filter((x) => x.tier === 'gold').length})</button>
      <button class="s-pill dir-filter-chip ${state.dirFilter === 'crystal' ? 'is-active' : ''}" data-df="crystal" role="tab" aria-selected="${state.dirFilter === 'crystal' ? 'true' : 'false'}" type="button">水晶箭 (${nonSilverPeople.filter((x) => x.tier === 'crystal').length})</button>
      <button class="s-pill dir-filter-chip ${state.dirFilter === 'recent' ? 'is-active' : ''}" data-df="recent" role="tab" aria-selected="${state.dirFilter === 'recent' ? 'true' : 'false'}" type="button">最近互动</button>
    </div>

    <!-- UX-P0-06: Collapsed <= 52px Compact Inbox Banner so friends ALWAYS appear immediately above the fold! -->
    <div id="dirInboxAnchor"></div>
    ${totalInboxItems > 0 ? `
      <button class="dir-inbox-compact-banner ${state.dirInboxExpanded ? 'is-expanded' : ''}" id="btnToggleDirInboxBanner" type="button" aria-expanded="${state.dirInboxExpanded ? 'true' : 'false'}">
        <span>📬 待确认分拣 ${pendingItems.length} 项${coolingItems.length ? ` · 冷静区 ${coolingItems.length} 项` : ''}</span>
        <span class="season-tile-toggle">${state.dirInboxExpanded ? '收起 ▴' : '展开 ▾'}</span>
      </button>
      <div class="dir-inbox-drawer" id="dirInboxDrawer" ${state.dirInboxExpanded ? '' : 'hidden'} style="display:${state.dirInboxExpanded ? 'flex' : 'none'};flex-direction:column;gap:10px;">
        ${pendingInboxHtml}
        ${coolingHtml}
      </div>
    ` : ''}

    <!-- Live Filtered Non-Silver Contact List (Updated in-place on keystroke without losing input focus!) -->
    <div id="dirPersonResultsMount" class="dir-person-list" style="display:flex;flex-direction:column;gap:8px;">
      ${renderDirectoryPersonRowsHtml()}
    </div>

    <!-- Organ-2: Collapsible Friend Circles Living Story Pages (Non-Silver Contacts Only) -->
    <div class="s-card" id="dirCirclesSection" style="margin-top:8px;">
      <button class="dir-person-row" id="btnToggleDirCircles" type="button" aria-expanded="${state.dirCirclesExpanded ? 'true' : 'false'}" style="min-height:44px;">
        <span class="dir-avatar" style="background:rgba(230,190,134,0.20);">✦</span>
        <span style="flex:1;min-width:0;text-align:left;">
          <strong style="font-size:13.5px;">友圈故事页${state.circlesLoaded ? ` (${state.circles.length})` : ''}</strong>
          <div style="font-size:11.5px;opacity:0.74;">多人聚会记忆与小圈子动态活页</div>
        </span>
        <span class="season-tile-toggle" style="font-size:12px;opacity:0.78;">${state.dirCirclesExpanded ? '收起 ▴' : '展开 ▾'}</span>
      </button>
      ${state.dirCirclesExpanded ? `
        <div class="dir-circles-drawer" id="dirCirclesDrawer">
          <div class="s-label" style="margin-top:4px;">
            <span>已沉淀友圈</span>
            <button class="s-pill ${state.dirCircleCreateOpen ? 'is-active' : ''}" id="btnToggleCreateCircle" type="button" style="height:26px;font-size:11px;">${state.dirCircleCreateOpen ? '收起新建' : '+ 新建友圈'}</button>
          </div>
          ${state.dirCircleCreateOpen ? `
            <form class="dossier-inline-form" id="createCircleForm">
              <input class="s-field-input" id="newCircleNameInput" type="text" maxlength="80" required placeholder="友圈名称（如：周末火锅搭子）" aria-label="友圈名称" style="font-size:16px;" />
              <input class="s-field-input" id="newCircleVibeInput" type="text" maxlength="400" placeholder="一句圈子氛围（选填，如：轻松不催酒的深夜饭局）" aria-label="友圈氛围" style="font-size:16px;" />
              ${nonSilverPeople.length ? `
                <div class="s-pill-row" id="newCircleMembersRow" role="group" aria-label="选择友圈成员">
                  ${nonSilverPeople.slice(0, 12).map((np) => `
                    <button class="s-pill" data-circle-pick-member="${escapeHtml(np.id)}" type="button" aria-pressed="false">${escapeHtml(np.name)}</button>
                  `).join('')}
                </div>
              ` : ''}
              <button class="s-btn-primary" id="btnSubmitCreateCircle" type="submit" style="min-height:38px;">创建友圈故事页</button>
            </form>
          ` : ''}
          ${!state.circlesLoaded ? `
            <div style="font-size:12px;opacity:0.76;">正在整理你的多人聚会与友圈活页…</div>
          ` : state.circles.length ? state.circles.map((c) => {
            const memberNames = (Array.isArray(c.memberPersonIds) ? c.memberPersonIds : [])
              .map((pid) => state.people.find((x) => x.id === pid))
              .filter((x) => x && !isSilverPerson(x))
              .map((x) => x.name);
            const episodes = Array.isArray(c.sharedEpisodes) ? c.sharedEpisodes.slice(0, 3) : [];
            const isEditing = state.dirCircleEditId === c.circleId;
            return `
              <div class="s-card dir-circle-card" data-circle-id="${escapeHtml(c.circleId)}">
                <div class="s-label">
                  <span>${escapeHtml(c.displayName || '友圈')}</span>
                  <button class="dossier-mini-btn" data-circle-edit="${escapeHtml(c.circleId)}" type="button">${isEditing ? '收起' : '编辑'}</button>
                </div>
                ${isEditing ? `
                  <form class="dossier-inline-form" data-circle-edit-form="${escapeHtml(c.circleId)}">
                    <input class="s-field-input" name="displayName" type="text" maxlength="80" required value="${escapeHtml(c.displayName || '')}" aria-label="编辑友圈名称" style="font-size:16px;" />
                    <textarea class="dossier-inline-textarea living-page-textarea" name="circleVibe" rows="2" maxlength="400" placeholder="圈子氛围描述…" aria-label="编辑友圈氛围">${escapeHtml(c.circleVibe || '')}</textarea>
                    <div style="display:flex;gap:8px;justify-content:flex-end;">
                      <button class="s-pill" data-circle-edit-cancel type="button">取消</button>
                      <button class="s-btn-primary" type="submit" style="height:32px;padding:0 14px;font-size:12px;">保存</button>
                    </div>
                  </form>
                ` : `
                  ${memberNames.length ? `<div class="dir-circle-members">${memberNames.map((nm) => `<span class="dir-circle-member-chip">${escapeHtml(nm)}</span>`).join('')}</div>` : ''}
                  <div class="living-page-arc" style="font-size:12.5px;">${escapeHtml(c.circleVibe || '一起留下的日常点滴正在汇总中。')}</div>
                  ${episodes.length ? `
                    <div class="living-page-milestones">
                      ${episodes.map((ep) => `
                        <div class="living-page-milestone-row">
                          ${ep.happenedOn ? `<span class="living-page-date-tag">${escapeHtml(ep.happenedOn)}</span>` : ''}
                          <span>${escapeHtml(ep.summary || '')}</span>
                        </div>
                      `).join('')}
                    </div>
                  ` : ''}
                `}
              </div>
            `;
          }).join('') : `
            <div style="font-size:12px;opacity:0.76;">暂无友圈故事页，点击右上角「+ 新建友圈」或多人语音记一笔后会自动沉淀。</div>
          `}
        </div>
      ` : ''}
    </div>

    <!-- Decision #3: Discreet Stealth Silver Vault 2.0 Folder at Very Bottom (Zero Plaintext Silver Names Until PIN Unlocked!) -->
    <div class="s-card dir-silver-vault-folder" id="dirSilverVaultFolder" style="margin-top:8px;">
      ${!state.silverVaultUnlocked ? `
        <div style="display:flex;align-items:center;gap:8px;">
          <button class="dir-person-row" id="btnToggleSilverVault" type="button" aria-expanded="${_dirSilverPinPanelOpen ? 'true' : 'false'}" style="flex:1;min-height:48px;">
            <span class="dir-avatar" style="background:rgba(56,74,94,0.16);color:#33485E;">🔒</span>
            <span style="flex:1;min-width:0;text-align:left;">
              <strong style="font-size:13.5px;">银箭 · 边界档案夹 (${silverPeople.length})</strong>
              <div style="font-size:11.5px;opacity:0.74;">${state.silverPinConfigured ? '隐身保护中 · 需输入密码展开' : '隐身保护中 · 首次查看需设密码'}</div>
            </span>
            <span class="dir-silver-folder-toggle" style="font-size:12px;opacity:0.82;">${_dirSilverPinPanelOpen ? '收起 ▴' : '展开 ▾'}</span>
          </button>
          ${!state.silverPinConfigured ? `<button class="s-pill" id="btnDirSetupSilverPin" type="button" style="flex-shrink:0;">设密码</button>` : ''}
        </div>
        ${_dirSilverPinPanelOpen ? `
          <form class="dir-silver-pin-box silver-pin-box" id="dirSilverPinForm" style="display:flex;gap:8px;align-items:center;margin-top:8px;">
            <input class="s-field-input dir-silver-pin-input silver-pin-input" id="dirSilverPinInput" type="password" inputmode="numeric" maxlength="6" placeholder="${state.silverPinConfigured ? '输入 4–6 位隐私密码' : '设置 4–6 位银箭独立保护密码'}" aria-label="${state.silverPinConfigured ? '输入边界档案夹密码' : '设置银箭独立保护密码'}" style="flex:1;font-size:16px;letter-spacing:0.18em;font-variant-numeric:tabular-nums;" />
            <button class="s-btn-primary" type="submit" style="min-height:44px;padding:0 16px;">${state.silverPinConfigured ? '解锁' : '设置并解锁'}</button>
          </form>
          <div id="dirSilverPinErr" role="status" style="font-size:12px;color:#D64844;"></div>
        ` : ''}
      ` : `
        <div class="s-label" style="align-items:center;">
          <span>🔓 银箭 · 边界档案夹（已临时解锁 · 离开可一键锁定）</span>
          <div style="display:inline-flex;gap:6px;">
            <button class="s-pill" id="btnToggleChangeSilverPin" type="button">${state.silverChangePinMode ? '取消' : (state.silverPinConfigured ? '改密码' : '设密码')}</button>
            <button class="s-pill is-active dir-silver-lock-btn" id="btnLockSilverVault" type="button">🔒 立即隐身锁定</button>
          </div>
        </div>
        ${state.silverChangePinMode ? `
          <form id="dirChangeSilverPinForm" style="display:flex;gap:8px;align-items:center;margin:6px 0;">
            <input class="s-field-input dir-silver-pin-input" id="dirNewSilverPinInput" type="password" inputmode="numeric" maxlength="6" placeholder="${state.silverPinConfigured ? '设置新 4–6 位数字密码' : '设置银箭独立保护密码（4–6 位数字）'}" aria-label="新隐私密码" style="flex:1;font-size:16px;" />
            <button class="s-btn-primary" type="submit" style="min-height:44px;padding:0 14px;">保存密码</button>
          </form>
        ` : ''}
        <div class="dir-silver-vault-list" style="display:flex;flex-direction:column;gap:8px;margin-top:6px;">
          ${silverPeople.length ? silverPeople.map((sp) => `
            <button class="dir-person-row ${sp.id === state.personId ? 'is-active' : ''}" data-pick-person="${escapeHtml(sp.id)}" type="button">
              <span class="dir-avatar" style="background:rgba(56,74,94,0.18);color:#2D4156;">${escapeHtml(sp.initial || '银')}</span>
              <span style="flex:1;min-width:0;text-align:left;">
                <div style="display:flex;align-items:center;gap:6px;">
                  <strong style="font-size:14px;">${escapeHtml(sp.name)}</strong>
                  <span style="font-size:11px;opacity:0.78;">${escapeHtml(sp.role)}</span>
                </div>
                <div style="font-size:11.5px;opacity:0.75;">${sp.records.length} 条加密边界留痕与凭证</div>
              </span>
              <span style="font-size:11.5px;opacity:0.78;">查看 ›</span>
            </button>
          `).join('') : `<div style="font-size:12.5px;opacity:0.75;padding:6px 2px;">当前边界档案夹为空。</div>`}
        </div>
      `}
    </div>

    ${hasDemo ? `
      <div style="display:flex;justify-content:center;padding:8px 0 4px;">
        <button class="s-btn-ghost" id="btnDirClearDemo" type="button" style="width:100%;min-height:44px;">🧹 清空示范数据（一键移除示范人物）</button>
      </div>
    ` : ''}
  `;

  // Live 0ms in-place search without destroying #dirSearchInput focus or IME state!
  const searchInp = body.querySelector('#dirSearchInput');
  const resultsMount = body.querySelector('#dirPersonResultsMount');
  if (searchInp && resultsMount) {
    attachImeEnterGuard(searchInp, (e) => {
      e.preventDefault();
      resultsMount.querySelector('[data-pick-person]')?.click();
    });
    searchInp.addEventListener('input', () => {
      state.dirSearchQuery = searchInp.value || '';
      resultsMount.innerHTML = renderDirectoryPersonRowsHtml();
      wireDirectoryPersonRowClicks(resultsMount);
    });
  }

  wireDirectoryPersonRowClicks(body);

  body.querySelectorAll('[data-df]').forEach((b) => b.addEventListener('click', () => {
    state.dirFilter = b.dataset.df;
    renderDirectorySheet();
  }));
  body.querySelector('#btnToggleDirInboxBanner')?.addEventListener('click', () => {
    state.dirInboxExpanded = !state.dirInboxExpanded;
    state.inboxExpanded = state.dirInboxExpanded;
    renderDirectorySheet();
  });

  // Wire Organ-2 Friend Circles drawer (`GET/POST /v1/circles`, `PATCH /v1/circles/{id}`)
  body.querySelector('#btnToggleDirCircles')?.addEventListener('click', () => {
    state.dirCirclesExpanded = !state.dirCirclesExpanded;
    renderDirectorySheet();
    if (state.dirCirclesExpanded && !state.circlesLoaded) {
      loadFriendCircles({ discover: true, force: false });
    }
  });
  body.querySelector('#btnToggleCreateCircle')?.addEventListener('click', () => {
    state.dirCircleCreateOpen = !state.dirCircleCreateOpen;
    renderDirectorySheet();
  });
  const createCircleForm = body.querySelector('#createCircleForm');
  if (createCircleForm) {
    attachImeEnterGuard(createCircleForm.querySelector('#newCircleNameInput'));
    attachImeEnterGuard(createCircleForm.querySelector('#newCircleVibeInput'));
    const pickedMembers = new Set();
    createCircleForm.querySelectorAll('[data-circle-pick-member]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const pid = btn.dataset.circlePickMember;
        if (pickedMembers.has(pid)) pickedMembers.delete(pid);
        else pickedMembers.add(pid);
        const act = pickedMembers.has(pid);
        btn.classList.toggle('is-active', act);
        btn.setAttribute('aria-pressed', act ? 'true' : 'false');
      });
    });
    createCircleForm.addEventListener('submit', async (e) => {
      e.preventDefault();
      const displayName = (createCircleForm.querySelector('#newCircleNameInput')?.value || '').trim();
      const circleVibe = (createCircleForm.querySelector('#newCircleVibeInput')?.value || '').trim();
      if (!displayName) return;
      const submitBtn = createCircleForm.querySelector('#btnSubmitCreateCircle');
      if (submitBtn) submitBtn.disabled = true;
      try {
        const payload = { displayName, memberPersonIds: [...pickedMembers] };
        if (circleVibe) payload.circleVibe = circleVibe;
        const created = await apiJson('/circles', { method: 'POST', body: payload });
        if (created && created.circleId) {
          state.circles = [created, ...state.circles.filter((x) => x.circleId !== created.circleId)];
          state.circlesLoaded = true;
        }
        state.dirCircleCreateOpen = false;
        renderDirectorySheet();
        showToast(`✦ 已创建友圈「${displayName}」`);
      } catch (err) {
        if (submitBtn) submitBtn.disabled = false;
        showToast(err.message || '创建友圈失败');
      }
    });
  }
  body.querySelectorAll('[data-circle-edit]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const cid = btn.dataset.circleEdit;
      state.dirCircleEditId = state.dirCircleEditId === cid ? null : cid;
      renderDirectorySheet();
    });
  });
  body.querySelectorAll('[data-circle-edit-cancel]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.dirCircleEditId = null;
      renderDirectorySheet();
    });
  });
  body.querySelectorAll('[data-circle-edit-form]').forEach((form) => {
    attachImeEnterGuard(form.querySelector('input[name="displayName"]'));
    attachImeEnterGuard(form.querySelector('textarea[name="circleVibe"]'));
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const cid = form.dataset.circleEditForm;
      const displayName = (form.querySelector('input[name="displayName"]')?.value || '').trim();
      const circleVibe = (form.querySelector('textarea[name="circleVibe"]')?.value || '').trim();
      if (!displayName) return;
      try {
        const patchBody = { displayName, circleVibe };
        const updated = await apiJson(`/circles/${cid}`, { method: 'PATCH', body: patchBody });
        if (updated && updated.circleId) {
          state.circles = state.circles.map((x) => (x.circleId === cid ? updated : x));
        }
        state.dirCircleEditId = null;
        renderDirectorySheet();
        showToast('✓ 已更新友圈故事页');
      } catch (err) {
        showToast(err.message || '更新友圈失败');
      }
    });
  });

  body.querySelector('#btnToggleSilverVault')?.addEventListener('click', () => {
    _dirSilverPinPanelOpen = !_dirSilverPinPanelOpen;
    renderDirectorySheet();
  });
  body.querySelector('#btnDirSetupSilverPin')?.addEventListener('click', async () => {
    const ok = await openSilverPinSetupModal({ unlockAfterSetup: false });
    if (ok) {
      renderDirectorySheet();
      showToast('✓ 已设置银箭独立保护密码');
    }
  });
  const pinForm = body.querySelector('#dirSilverPinForm');
  if (pinForm) {
    const pinInp = pinForm.querySelector('#dirSilverPinInput');
    attachImeEnterGuard(pinInp);
    pinForm.addEventListener('submit', (e) => {
      e.preventDefault();
      const val = (pinInp?.value || '').trim();
      const errEl = body.querySelector('#dirSilverPinErr');
      if (!state.silverPinConfigured) {
        if (!persistConfiguredSilverPin(val)) {
          if (errEl) errEl.textContent = '请输入 4 至 6 位纯数字作为银箭独立保护密码';
          return;
        }
        markSilverVaultUnlocked();
        _dirSilverPinPanelOpen = false;
        triggerHaptic('selection');
        renderDirectorySheet();
        showToast('🔓 已设置银箭保护密码并临时解锁边界档案夹');
        return;
      }
      if (val === state.silverPin) {
        markSilverVaultUnlocked();
        _dirSilverPinPanelOpen = false;
        triggerHaptic('selection');
        renderDirectorySheet();
        showToast('🔓 已临时解锁银箭边界档案夹');
      } else if (errEl) {
        errEl.textContent = '密码不正确，请核对后重试';
      }
    });
  }
  body.querySelector('#btnLockSilverVault')?.addEventListener('click', () => lockSilverVaultNow());
  body.querySelector('#btnToggleChangeSilverPin')?.addEventListener('click', () => {
    state.silverChangePinMode = !state.silverChangePinMode;
    renderDirectorySheet();
  });
  body.querySelector('#dirChangeSilverPinForm')?.addEventListener('submit', (e) => {
    e.preventDefault();
    const nextPin = (body.querySelector('#dirNewSilverPinInput')?.value || '').trim();
    if (!persistConfiguredSilverPin(nextPin)) {
      showToast('请输入 4 至 6 位纯数字密码');
      return;
    }
    state.silverChangePinMode = false;
    renderDirectorySheet();
    showToast('✓ 已保存银箭独立保护密码');
  });
  body.querySelector('#btnDirClearDemo')?.addEventListener('click', clearDemoDataFromBackend);

  body.querySelectorAll('[data-inbox-expand]').forEach((el) => el.addEventListener('click', () => {
    const iid = el.dataset.inboxExpand;
    if (state.expandedInboxIds.has(iid)) state.expandedInboxIds.delete(iid);
    else state.expandedInboxIds.add(iid);
    renderDirectorySheet();
  }));
  body.querySelectorAll('[data-inbox-toggle-rename]').forEach((b) => b.addEventListener('click', () => {
    const iid = b.dataset.inboxToggleRename;
    if (state.inboxRenameOpenIds.has(iid)) state.inboxRenameOpenIds.delete(iid);
    else state.inboxRenameOpenIds.add(iid);
    renderDirectorySheet();
  }));
  body.querySelectorAll('[data-inbox-toggle-merge]').forEach((b) => b.addEventListener('click', () => {
    const iid = b.dataset.inboxToggleMerge;
    if (state.inboxMergeOpenIds.has(iid)) state.inboxMergeOpenIds.delete(iid);
    else state.inboxMergeOpenIds.add(iid);
    renderDirectorySheet();
  }));
  body.querySelectorAll('[data-inbox-rename-input]').forEach((inp) => {
    attachImeEnterGuard(inp, (e) => {
      e.preventDefault();
      const iid = inp.dataset.inboxRenameInput;
      const val = (inp.value || '').trim();
      if (val) state.inboxRenameDraftById.set(iid, val);
      const safeId = CSS.escape ? CSS.escape(iid) : iid;
      body.querySelector(`[data-inbox-create="${safeId}"]`)?.click();
    });
    inp.addEventListener('input', () => {
      const iid = inp.dataset.inboxRenameInput;
      state.inboxRenameDraftById.set(iid, inp.value || '');
    });
  });
  body.querySelectorAll('[data-inbox-unveil]').forEach((b) => b.addEventListener('click', async () => {
    if (!state.silverVaultUnlocked) {
      const ok = await ensureSilverPinUnlocked();
      if (!ok) return;
    }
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
    const iid = b.dataset.inboxDiscard;
    try {
      await apiJson(`/inbox/${iid}:resolve`, { method: 'POST', body: { action: 'discard' } });
      state.inboxTierDraftById.delete(iid);
      state.inboxRenameDraftById.delete(iid);
      state.inboxRenameOpenIds.delete(iid);
      state.inboxMergeOpenIds.delete(iid);
      await refreshBootstrap({ keepPersonId: true });
      renderDirectorySheet();
      showToast('已释怀移除');
    } catch (err) { showToast(err.message || '操作失败'); }
  }));
  body.querySelectorAll('[data-inbox-keep]').forEach((b) => b.addEventListener('click', async () => {
    const iid = b.dataset.inboxKeep;
    try {
      await apiJson(`/inbox/${iid}:resolve`, { method: 'POST', body: { action: 'keep_as_note' } });
      state.inboxTierDraftById.delete(iid);
      state.inboxRenameDraftById.delete(iid);
      state.inboxRenameOpenIds.delete(iid);
      state.inboxMergeOpenIds.delete(iid);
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
    const iid = b.dataset.inboxAssign;
    try {
      await apiJson(`/inbox/${iid}:resolve`, {
        method: 'POST',
        body: { action: 'assign_person', targetPersonId: b.dataset.targetPid },
      });
      state.inboxTierDraftById.delete(iid);
      state.inboxRenameDraftById.delete(iid);
      state.inboxRenameOpenIds.delete(iid);
      state.inboxMergeOpenIds.delete(iid);
      await refreshBootstrap({ keepPersonId: true });
      renderDirectorySheet();
      showToast(`✓ 已归入「${b.dataset.targetName || '好友手帐'}」`);
    } catch (err) { showToast(err.message || '归属失败'); }
  }));
  body.querySelectorAll('[data-inbox-create]').forEach((b) => b.addEventListener('click', async () => {
    const iid = b.dataset.inboxCreate;
    const chosenTier = state.inboxTierDraftById.get(iid) || 'crystal';
    const safeId = CSS.escape ? CSS.escape(iid) : iid;
    const renameInp = body.querySelector(`[data-inbox-rename-input="${safeId}"]`);
    const editedName = (renameInp ? renameInp.value : (state.inboxRenameDraftById.get(iid) || '')).trim();
    const finalDisplayName = editedName || b.dataset.inboxName || '新朋友';
    try {
      await apiJson(`/inbox/${iid}:resolve`, {
        method: 'POST',
        body: { action: 'create_person', displayName: finalDisplayName, tier: chosenTier },
      });
      state.inboxTierDraftById.delete(iid);
      state.inboxRenameDraftById.delete(iid);
      state.inboxRenameOpenIds.delete(iid);
      state.inboxMergeOpenIds.delete(iid);
      await refreshBootstrap({ keepPersonId: false });
      renderDirectorySheet();
      showToast(`已以「${TIER_META[chosenTier]?.label || '水晶箭'}」为「${finalDisplayName}」建页并归档`);
    } catch (err) { showToast(err.message || '建页失败'); }
  }));

  const form = body.querySelector('#newPersonForm');
  if (form) {
    let chosenTier = 'crystal';
    const silverPinWrap = form.querySelector('#newPSilverPinWrap');
    const silverPinInp = form.querySelector('#newPSilverPinInput');
    attachImeEnterGuard(form.querySelector('#newPName'));
    attachImeEnterGuard(form.querySelector('#newPRole'));
    attachImeEnterGuard(form.querySelector('#newPMemo'));
    attachImeEnterGuard(silverPinInp);
    const syncNewPersonSilverPinUi = () => {
      if (!silverPinWrap) return;
      const showPinSetup = chosenTier === 'silver' && !state.silverPinConfigured;
      silverPinWrap.hidden = !showPinSetup;
      silverPinWrap.style.display = showPinSetup ? 'flex' : 'none';
    };
    syncNewPersonSilverPinUi();
    form.querySelector('#btnCancelNewP').addEventListener('click', () => { state.showNewPersonForm = false; renderDirectorySheet(); });
    form.querySelectorAll('[data-new-tier]').forEach((tb) => tb.addEventListener('click', () => {
      chosenTier = tb.dataset.newTier;
      form.querySelectorAll('[data-new-tier]').forEach((x) => {
        const act = x === tb;
        x.classList.toggle('is-active', act);
        x.setAttribute('aria-checked', act ? 'true' : 'false');
      });
      syncNewPersonSilverPinUi();
    }));
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const nm = form.querySelector('#newPName').value.trim();
      const rl = form.querySelector('#newPRole').value.trim();
      const mm = form.querySelector('#newPMemo').value.trim();
      const rawPin = (silverPinInp?.value || '').trim();
      if (!nm) return;
      if (chosenTier === 'silver' && !state.silverPinConfigured && rawPin) {
        if (!persistConfiguredSilverPin(rawPin)) {
          showToast('请输入 4 至 6 位纯数字作为银箭独立保护密码');
          return;
        }
      }
      try {
        const created = await apiJson('/persons', {
          method: 'POST',
          body: { nameCn: nm, roleTag: rl || '朋友', shortMemo: mm, tier: chosenTier },
        });
        state.showNewPersonForm = false;
        // Part II #30: NEVER auto-call markSilverVaultUnlocked() on Silver creation!
        await refreshBootstrap({ keepPersonId: false });
        if (created?.id) selectPerson(created.id);
        closeAllSheets();
        if (chosenTier === 'silver' && !state.silverPinConfigured) {
          const configured = await openSilverPinSetupModal({ unlockAfterSetup: false });
          showToast(
            configured
              ? `🛡 已为「${nm}」建好银箭边界页并启用独立保护密码`
              : `🛡 已为「${nm}」建好银箭边界页 · 首次查看原文前须先设密码`,
          );
        } else {
          showToast(`✦ 已为「${nm}」建好专属手帐页`);
        }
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

let capPreviewAudioEl = null;
let capPreviewObjectUrl = null;

function stopCaptureVoicePreviewAudio() {
  state.capVoice.previewPlaying = false;
  if (capPreviewAudioEl) {
    try {
      capPreviewAudioEl.pause();
      capPreviewAudioEl.currentTime = 0;
    } catch (err) {
      logDebugError('stopCaptureVoicePreviewAudio', err);
    }
  }
  if (capPreviewObjectUrl) {
    try { URL.revokeObjectURL(capPreviewObjectUrl); } catch (_) {}
    state.objectUrls.delete(capPreviewObjectUrl);
    capPreviewObjectUrl = null;
  }
}

function syncDockVoiceOrbRecordingClasses() {
  const orb = document.getElementById('dockVoiceOrb');
  if (!orb) return;
  const cv = state.capVoice;
  const va = state.voiceArc;
  const activeRec = Boolean(
    (cv.recording && cv.speechReady && !cv.paused)
    || (va.open && va.speechReady && !va.paused && !va.submitting && (va.mode === 'ios_native' || va.mode === 'web_asr')),
  );
  const hasStoppedDraft = Boolean(
    !activeRec && (cv.hasDraft || cv.recordedBlob || cv.audioBlob || cv.nativeAudioUrl),
  );
  orb.classList.toggle('is-recording', activeRec);
  orb.classList.toggle('has-draft', hasStoppedDraft);
}

async function toggleCaptureVoicePreview() {
  const cvState = state.capVoice;
  if (cvState.previewPlaying) {
    stopCaptureVoicePreviewAudio();
    syncCaptureVoiceUi();
    return;
  }
  let srcUrl = '';
  if (cvState.nativeAudioUrl) {
    srcUrl = withNativeAudioToken(cvState.nativeAudioUrl);
  } else if (cvState.recordedBlob || cvState.audioBlob) {
    const blob = cvState.recordedBlob || cvState.audioBlob;
    try {
      capPreviewObjectUrl = URL.createObjectURL(blob);
      state.objectUrls.add(capPreviewObjectUrl);
      srcUrl = capPreviewObjectUrl;
    } catch (err) {
      logDebugError('toggleCaptureVoicePreview.objectUrl', err);
    }
  }
  if (!srcUrl) {
    showToast('录音正在封存中，请稍候再试听');
    return;
  }
  if (!capPreviewAudioEl) {
    capPreviewAudioEl = new Audio();
    capPreviewAudioEl.addEventListener('ended', () => {
      state.capVoice.previewPlaying = false;
      syncCaptureVoiceUi();
    });
    capPreviewAudioEl.addEventListener('error', () => {
      state.capVoice.previewPlaying = false;
      syncCaptureVoiceUi();
      showToast('当前环境暂无法播放本地录音预览，可直接保存转写');
    });
  }
  if (isNativeIos()) {
    setNativeAudioMode('playback').catch((err) => logDebugError('capPreview.audioMode', err));
  }
  capPreviewAudioEl.src = srcUrl;
  cvState.previewPlaying = true;
  syncCaptureVoiceUi();
  try {
    await capPreviewAudioEl.play();
  } catch (err) {
    logDebugError('toggleCaptureVoicePreview.play', err);
    cvState.previewPlaying = false;
    syncCaptureVoiceUi();
  }
}

function rerecordCaptureVoice() {
  stopCaptureVoicePreviewAudio();
  stopCaptureVoice({ keepBlob: false });
  state.captureTranscriptUserEdited = false;
  const ta = document.getElementById('capTextarea');
  if (ta) ta.value = '';
  startCaptureVoice();
}

function ensureCapVoicePreviewControlsDom(statusEl, showControls, submitting) {
  if (!statusEl || !statusEl.parentElement) return;
  let wrap = document.getElementById('capVoicePreviewActions');
  if (!showControls) {
    if (wrap) wrap.hidden = true;
    return;
  }
  if (!wrap) {
    wrap = document.createElement('div');
    wrap.id = 'capVoicePreviewActions';
    wrap.className = 'cap-voice-preview-actions';
    wrap.innerHTML = `
      <button class="s-pill" id="btnCapVoicePreview" type="button">▶ 试听</button>
      <button class="s-pill" id="btnCapVoiceRerecord" type="button">重录</button>
    `;
    statusEl.insertAdjacentElement('afterend', wrap);
    wrap.querySelector('#btnCapVoicePreview')?.addEventListener('click', () => {
      toggleCaptureVoicePreview();
    });
    wrap.querySelector('#btnCapVoiceRerecord')?.addEventListener('click', () => {
      rerecordCaptureVoice();
    });
  }
  wrap.hidden = false;
  const prevBtn = wrap.querySelector('#btnCapVoicePreview');
  const rerecBtn = wrap.querySelector('#btnCapVoiceRerecord');
  if (prevBtn) {
    prevBtn.disabled = Boolean(submitting);
    prevBtn.textContent = state.capVoice.previewPlaying ? '⏹ 停止试听' : '▶ 试听';
    prevBtn.classList.toggle('is-active', Boolean(state.capVoice.previewPlaying));
  }
  if (rerecBtn) {
    rerecBtn.disabled = Boolean(submitting);
  }
}

function syncCaptureVoiceUi(customStatus = '') {
  const cvState = state.capVoice;
  const btn = document.getElementById('btnCapVoiceToggle');
  const pauseBtn = document.getElementById('btnCapVoicePause');
  const statusEl = document.getElementById('capVoiceStatus');
  const isPreparing = Boolean(cvState.preparing && !cvState.recording);
  const isRecording = Boolean(cvState.recording);
  const hasDraft = Boolean(
    !isPreparing
    && !isRecording
    && (cvState.hasDraft || cvState.recordedBlob || cvState.audioBlob || cvState.nativeAudioUrl),
  );

  if (btn) {
    btn.disabled = Boolean(state.captureSubmitting);
    btn.classList.toggle('is-active', isRecording || isPreparing);
    btn.classList.toggle('is-recording', Boolean(isRecording && cvState.speechReady && !cvState.paused));
    btn.textContent = isPreparing
      ? '⏳ 正在准备…'
      : (isRecording ? '■ 结束录音' : '🎙 开始录音');
    btn.setAttribute('aria-pressed', (isRecording || isPreparing) ? 'true' : 'false');
  }
  if (pauseBtn) {
    pauseBtn.hidden = !isRecording || cvState.mode === 'ios_native' || isNativeIos();
    pauseBtn.textContent = cvState.paused ? '▶ 继续' : '⏸ 暂停';
  }
  if (statusEl) {
    if (customStatus) {
      statusEl.textContent = customStatus;
    } else if (state.captureSubmitting && (hasDraft || cvState.recordedDurationSec > 0)) {
      const durLabel = formatClockSeconds(Math.max(1, cvState.recordedDurationSec || 1));
      statusEl.textContent = `已录好语音 ${durLabel} · 正在转写与整理手帐…`;
    } else if (isPreparing) {
      statusEl.textContent = '正在准备麦克风…';
    } else if (isRecording) {
      const activeMs = cvState.paused
        ? cvState.pausedElapsedMs
        : (cvState.pausedElapsedMs + (cvState.startedAt ? Math.max(0, Date.now() - cvState.startedAt) : 0));
      const elapsed = Math.floor(activeMs / 1000);
      statusEl.textContent = cvState.paused
        ? `已暂停 ${formatClockSeconds(elapsed)} · 点下方按钮即可记入手帐`
        : `正在录音 ${formatClockSeconds(elapsed)} · 说完轻点结束，AI 自动转写分拣`;
    } else if (hasDraft) {
      const durLabel = formatClockSeconds(Math.max(1, cvState.recordedDurationSec || 1));
      statusEl.textContent = `✓ 已录好语音 ${durLabel}`;
    } else {
      statusEl.textContent = '轻点开始录音，说完由 AI 自动转写分拣；也可直接下方键入';
    }
    ensureCapVoicePreviewControlsDom(statusEl, hasDraft, state.captureSubmitting);
  }
  syncDockVoiceOrbRecordingClasses();
}

function markCaptureVoiceReady(mode = null) {
  const cvState = state.capVoice;
  if (mode) cvState.mode = mode;
  cvState.preparing = false;
  cvState.speechReady = true;
  cvState.recording = true;
  if (!cvState.startedAt) {
    cvState.startedAt = Date.now();
  }
  if (!cvState.timerIv) {
    cvState.timerIv = setInterval(() => {
      if (cvState.recording) syncCaptureVoiceUi();
    }, 500);
  }
  syncCaptureVoiceUi();
  startCaptureWave();
}

function togglePauseCaptureVoice() {
  const cvState = state.capVoice;
  if (!cvState.recording) return;
  if (!cvState.paused) {
    cvState.paused = true;
    if (cvState.startedAt) {
      cvState.pausedElapsedMs += Math.max(0, Date.now() - cvState.startedAt);
      cvState.startedAt = 0;
    }
    cvState.committedText = (document.getElementById('capTextarea')?.value || cvState.committedText || '').trim();
    if (cvState.mediaRecorder && cvState.mediaRecorder.state === 'recording') {
      try { cvState.mediaRecorder.pause(); } catch (err) { logDebugError('pauseCaptureVoice.mr', err); }
    }
    if (cvState.speechRec) {
      try { cvState.speechRec.stop(); } catch (err) { logDebugError('pauseCaptureVoice.sr', err); }
    }
    cvState.rms = 0;
    stopCaptureWave();
    drawCaptureWaveIdle();
    syncCaptureVoiceUi();
  } else {
    cvState.paused = false;
    cvState.startedAt = Date.now();
    if (cvState.mediaRecorder && cvState.mediaRecorder.state === 'paused') {
      try { cvState.mediaRecorder.resume(); } catch (err) { logDebugError('resumeCaptureVoice.mr', err); }
    }
    if (cvState.speechRec) {
      try { cvState.speechRec.start(); } catch (err) { logDebugError('resumeCaptureVoice.sr', err); }
    }
    startCaptureWave();
    syncCaptureVoiceUi();
  }
}

function stopCaptureVoice({ keepBlob = false, skipCancelBridge = false } = {}) {
  const cvState = state.capVoice;
  const prevSessionId = cvState.sessionId;
  const wasNative = cvState.mode === 'ios_native';
  const wasRecordingOrPaused = Boolean(cvState.recording || cvState.paused);
  const elapsedMs = cvState.paused
    ? cvState.pausedElapsedMs
    : (cvState.pausedElapsedMs + (cvState.startedAt ? Math.max(0, Date.now() - cvState.startedAt) : 0));

  if (!keepBlob) {
    stopCaptureVoicePreviewAudio();
  }
  cvState.preparing = false;
  cvState.speechReady = false;
  cvState.recording = false;
  cvState.paused = false;
  cvState.pausedElapsedMs = 0;
  cvState.startedAt = 0;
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
  if (keepBlob) {
    if (wasRecordingOrPaused || elapsedMs > 0) {
      cvState.recordedDurationSec = Math.max(1, Math.round(elapsedMs / 1000));
      cvState.hasDraft = true;
    }
  } else {
    cvState.mode = 'idle';
    cvState.sessionId = null;
    cvState.hasDraft = false;
    cvState.recordedDurationSec = 0;
    cvState.recordedChunks = [];
    cvState.recordedBlob = null;
    cvState.audioBlob = null;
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
  state.captureTranscriptUserEdited = false;
  const cvState = state.capVoice;
  cvState.preparing = true;
  cvState.speechReady = false;
  cvState.recording = false;
  cvState.paused = false;
  cvState.pausedElapsedMs = 0;
  cvState.startedAt = 0;
  cvState.hasDraft = false;
  cvState.recordedDurationSec = 0;
  cvState.sessionId = makeUuid();
  cvState.committedText = (document.getElementById('capTextarea')?.value || '').trim();
  cvState.recordedChunks = [];
  cvState.recordedBlob = null;
  cvState.audioBlob = null;
  cvState.nativeAudioUrl = null;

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
      liveSpeechRecognition: false,
      maxDurationSec: 120,
      preferOnDevice: true,
    });
    if (!ok) {
      stopCaptureVoice({ keepBlob: false });
      syncCaptureVoiceUi('麦克风暂不可用，请直接在下方键入随记');
      return;
    }
    // Part II #2: Stay in "正在准备麦克风…" with 0:00 until speech.ready fires!
    syncCaptureVoiceUi();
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
      let sessionFinal = '';
      rec.onstart = () => {
        if (!cvState.sessionId) return;
        markCaptureVoiceReady('web_asr');
      };
      rec.onresult = (event) => {
        if (!cvState.recording || cvState.paused) return;
        let interimSeg = '';
        for (let i = event.resultIndex; i < event.results.length; i += 1) {
          const chunk = event.results[i]?.[0]?.transcript || '';
          if (event.results[i].isFinal) sessionFinal += chunk;
          else interimSeg += chunk;
        }
        const basePrefix = cvState.committedText ? `${cvState.committedText} ` : '';
        const ta = document.getElementById('capTextarea');
        const combined = `${basePrefix}${sessionFinal}${interimSeg}`.trim();
        if (ta && combined && !state.captureTranscriptUserEdited) {
          ta.value = combined;
          updateCapturePreview();
        }
        cvState.rms = Math.min(1, 0.35 + (interimSeg ? 0.55 : 0.25));
      };
      rec.onerror = () => {
        if ((!cvState.recording && !cvState.preparing) || cvState.paused) return;
        if (!cvState.mediaRecorder) {
          stopCaptureVoice({ keepBlob: false });
          syncCaptureVoiceUi('当前浏览器未授权语音，已切回下方手动键入');
        }
      };
      rec.onend = () => {
        cvState.rms = 0;
        if (cvState.paused) {
          sessionFinal = '';
          return;
        }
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
      if (!cvState.sessionId) {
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
          const blob = new Blob(cvState.recordedChunks, { type: mr.mimeType || chosenMime || 'audio/webm' });
          cvState.recordedBlob = blob;
          cvState.audioBlob = blob;
          cvState.hasDraft = true;
          updateCapturePreview();
          syncCaptureVoiceUi();
        }
      };
      mr.start(250);
      markCaptureVoiceReady('web_asr');
    }).catch((err) => {
      logDebugError('startCaptureVoice.getUserMedia', err);
      if (!startedAny) {
        stopCaptureVoice({ keepBlob: false });
        syncCaptureVoiceUi('当前环境无可用麦克风，请直接在下方键入随记');
      }
    });
  } else if (!startedAny) {
    stopCaptureVoice({ keepBlob: false });
    syncCaptureVoiceUi('当前浏览器暂不支持录音，请直接在下方键入随记');
    return;
  }

  syncCaptureVoiceUi();
}

function toggleCaptureVoice() {
  const cv = state.capVoice;
  if (cv.preparing && !cv.recording) {
    stopCaptureVoice({ keepBlob: false });
    return;
  }
  if (cv.recording) {
    const sid = cv.sessionId;
    const wasNative = cv.mode === 'ios_native';
    stopCaptureVoice({ keepBlob: true, skipCancelBridge: true });
    if (wasNative && sid) {
      stopNativeSpeech(sid);
    }
    updateCapturePreview();
  } else {
    startCaptureVoice();
  }
}

function clearCapturePhotoBatch({ resetInput = true } = {}) {
  (state.capPhotoPreviewUrls || []).forEach((u) => {
    try { URL.revokeObjectURL(u); } catch (err) { logDebugError('clearCapturePhotoBatch.revoke', err); }
    state.objectUrls.delete(u);
  });
  state.capPhotoPreviewUrls = [];
  state.capPhotoFiles = [];
  state.capNativePhotoFile = null;
  if (resetInput) {
    const inp = document.getElementById('capPhotoFile');
    if (inp) inp.value = '';
  }
  const ocrCb = document.getElementById('capPhotoAsWechatOcr');
  if (ocrCb) ocrCb.checked = false;
  const grid = document.getElementById('capPhotoBatchGrid');
  if (grid) {
    grid.innerHTML = '';
    grid.hidden = true;
  }
  const nameEl = document.getElementById('capPhotoName');
  if (nameEl) nameEl.textContent = '支持一次多选至多 9 张生活相片（自动抹除拍摄位置隐私）';
}

function setCapturePhotoBatch(fileList) {
  // WebKit P0 fix: Snapshot live input.files FileList BEFORE clearing prior state (clearing inp.value empties live FileList!)
  const files = Array.from(fileList || []).filter(Boolean).slice(0, 9);
  clearCapturePhotoBatch({ resetInput: false });
  if (!files.length) {
    updateCapturePreview();
    return;
  }
  state.capPhotoFiles = files;
  state.capNativePhotoFile = files[0];
  const nameEl = document.getElementById('capPhotoName');
  if (nameEl) {
    nameEl.textContent = files.length === 1
      ? `✓ 已选相片：${files[0].name || 'capture.jpg'}`
      : `✓ 已选 ${files.length} 张相片（自动抹除拍摄位置隐私）`;
  }
  const grid = document.getElementById('capPhotoBatchGrid');
  if (grid) {
    const urls = files.map((f) => {
      try {
        const u = URL.createObjectURL(f);
        state.capPhotoPreviewUrls.push(u);
        state.objectUrls.add(u);
        return u;
      } catch (_) {
        return '';
      }
    }).filter(Boolean);
    if (urls.length) {
      grid.hidden = false;
      grid.style.display = 'flex';
      grid.style.gap = '6px';
      grid.style.flexWrap = 'wrap';
      grid.innerHTML = urls.map((u, idx) => (
        `<img class="cap-photo-thumb" src="${escapeHtml(u)}" alt="已选照片 ${idx + 1}" style="width:44px;height:44px;object-fit:cover;border-radius:8px;" />`
      )).join('');
    }
  }
  updateCapturePreview();
}

function clearCaptureWechatFile({ resetInput = true } = {}) {
  if (state.capWechatPreviewUrl) {
    try { URL.revokeObjectURL(state.capWechatPreviewUrl); } catch (err) { logDebugError('clearCaptureWechatFile.revoke', err); }
    state.objectUrls.delete(state.capWechatPreviewUrl);
    state.capWechatPreviewUrl = null;
  }
  state.capWechatFile = null;
  state.capWechatFiles = [];
  if (resetInput) {
    const inp = document.getElementById('capWechatFileInput');
    if (inp) inp.value = '';
  }
  const img = document.getElementById('capWechatPreviewImg');
  if (img) {
    img.removeAttribute('src');
    img.hidden = true;
  }
  const nameEl = document.getElementById('capWechatFileName');
  if (nameEl) nameEl.textContent = '可上传微信聊天截图（自动识别拆解对话），或直接在下方粘贴文字';
  const clearBtn = document.getElementById('btnClearWechatFile');
  if (clearBtn) clearBtn.hidden = true;
}

function setCaptureWechatFile(fileOrFiles) {
  // WebKit P0 fix: Snapshot live input.files FileList BEFORE clearing prior state!
  const list = Array.isArray(fileOrFiles)
    ? fileOrFiles.filter(Boolean).slice(0, 9)
    : (fileOrFiles && typeof fileOrFiles.length === 'number'
      ? Array.from(fileOrFiles).filter(Boolean).slice(0, 9)
      : (fileOrFiles ? [fileOrFiles] : []));
  clearCaptureWechatFile({ resetInput: false });
  if (!list.length) {
    updateCapturePreview();
    return;
  }
  state.capWechatFiles = list;
  state.capWechatFile = list[0];
  const nameEl = document.getElementById('capWechatFileName');
  if (nameEl) {
    nameEl.textContent = list.length > 1
      ? `✓ 已选 ${list.length} 张微信截图`
      : `✓ 已选微信截图：${list[0].name || 'wechat_screenshot.jpg'}`;
  }
  const clearBtn = document.getElementById('btnClearWechatFile');
  if (clearBtn) clearBtn.hidden = false;
  try {
    const objUrl = URL.createObjectURL(list[0]);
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

function resolveCaptureEffectiveRouting(rawText = '') {
  const p = (state.scale === 'moments') ? null : currentPerson();
  const txt = String(rawText || '').trim();
  const sortedByLen = [...state.people].sort((a, b) => (b.name?.length || 0) - (a.name?.length || 0));
  const hits = sortedByLen.filter((x) => x.name && txt.includes(x.name));
  const mentionsOtherPerson = Boolean(
    hits.length >= 2
    || (hits.length === 1 && (!p || hits[0].id !== p.id))
    || /(?:刚认识的|新认识的)/.test(txt),
  );

  let targetMode = state.capTargetMode || 'global';
  if (!p) {
    targetMode = 'global';
  } else if (!state.capTargetManualOverride) {
    // Part II #32: When viewing a Silver Arrow boundary page, ALWAYS default to locked current Silver person (never global auto-route)!
    targetMode = isSilverPerson(p) ? 'current' : 'global';
  }
  return {
    person: p,
    hits,
    mentionsOtherPerson,
    targetMode,
  };
}

function updateCapturePreview() {
  const p = (state.scale === 'moments') ? null : currentPerson();
  const isSilver = Boolean(p && isSilverPerson(p));
  const photoModeBtn = document.querySelector('#captureSheet [data-cap-mode="photo"]');
  const silverNotice = document.getElementById('capSilverPhotoNotice');
  if (photoModeBtn) {
    const disablePhoto = isSilver || !p;
    photoModeBtn.disabled = disablePhoto;
    photoModeBtn.setAttribute('aria-disabled', disablePhoto ? 'true' : 'false');
    photoModeBtn.title = isSilver
      ? '银箭模式不存生活人像'
      : (!p ? '请先进入具体好友手帐页再上传生活相纸' : '');
  }
  if (silverNotice) {
    silverNotice.hidden = !isSilver;
  }
  if ((isSilver || !p) && state.capMode === 'photo') {
    state.capMode = 'voice';
  }

  document.querySelectorAll('#captureSheet [data-cap-mode]').forEach((x) => {
    const act = x.dataset.capMode === state.capMode;
    x.classList.toggle('is-active', act);
    x.setAttribute('aria-selected', act ? 'true' : 'false');
  });

  const voicePanel = document.getElementById('capVoicePanel');
  const wechatDrop = document.getElementById('capWechatDrop');
  const carePanel = document.getElementById('capCarePanel');
  const photoDrop = document.getElementById('capPhotoDrop');

  if (state.capMode !== 'voice') {
    if (state.capVoice.recording || state.capVoice.preparing) stopCaptureVoice({ keepBlob: false });
    stopCaptureWave();
  }
  if (voicePanel) voicePanel.hidden = state.capMode !== 'voice';
  if (wechatDrop) wechatDrop.hidden = state.capMode !== 'wechat';
  if (carePanel) carePanel.hidden = state.capMode !== 'care';
  if (photoDrop) photoDrop.classList.toggle('is-show', Boolean(p && !isSilver && state.capMode === 'photo'));

  if (state.capMode === 'voice') {
    if (state.capVoice.recording && state.capVoice.speechReady && !state.capVoice.paused) startCaptureWave();
    else drawCaptureWaveIdle();
    syncCaptureVoiceUi();
  }

  const capTa = document.getElementById('capTextarea');
  if (capTa) {
    capTa.placeholder = state.capMode === 'photo'
      ? '为这组照片写一段背面文字（正面留白，翻转照片即可阅读）…'
      : (isSilver
        ? `记录与「${p.name}」沟通的时间、原话或书面留痕要点…`
        : (!state.people.length
          ? '随口说一段刚和朋友发生的小事，会自动为你识别姓名并建页…'
          : '随口说一句、粘贴一段微信聊天，或记下多人聚会小事…'));
  }

  const txt = (capTa?.value || '').trim();
  if (state.capMode === 'care') {
    syncCaptureCareDateFromText(txt);
  }

  const routing = resolveCaptureEffectiveRouting(txt);
  state.capTargetMode = routing.targetMode;

  const titleEl = document.getElementById('capSheetTitle');
  if (titleEl) {
    titleEl.textContent = (state.capMode === 'photo' || routing.targetMode === 'current') && p
      ? `随口记一笔 · ${p.name}`
      : '随口记一笔 · 智能识别人物';
  }

  const btnGlobal = document.getElementById('btnCapTargetGlobal');
  const btnLocked = document.getElementById('btnCapTargetLocked');
  if (btnGlobal) {
    const isGlob = routing.targetMode === 'global';
    btnGlobal.classList.toggle('is-active', isGlob);
    btnGlobal.setAttribute('aria-checked', isGlob ? 'true' : 'false');
  }
  if (btnLocked) {
    btnLocked.hidden = !p;
    btnLocked.disabled = !p;
    const isLock = Boolean(p && routing.targetMode === 'current');
    btnLocked.classList.toggle('is-active', isLock);
    btnLocked.setAttribute('aria-checked', isLock ? 'true' : 'false');
    if (p) btnLocked.textContent = `📌 锁定：${p.name.slice(0, 8)}`;
  }

  const pv = document.getElementById('capAiRoutePreview');
  const cvState = state.capVoice;
  const isVoiceActive = Boolean(
    cvState.nativeAudioUrl
    || cvState.audioBlob
    || cvState.recordedBlob
    || cvState.hasDraft
    || cvState.recording
    || cvState.preparing
    || state.capMode === 'voice',
  );
  const wechatInput = document.getElementById('capWechatFileInput');
  const hasWechatShot = Boolean(state.capWechatFiles.length || state.capWechatFile || (wechatInput && wechatInput.files && wechatInput.files[0]));

  const modeLbl =
    isVoiceActive ? '语音随记'
      : state.capMode === 'wechat' ? (hasWechatShot ? '微信截图智能拆解' : '微信对话卡')
        : state.capMode === 'photo' ? '留影票根（文字存背面）'
          : `记挂提醒（${document.getElementById('capReminderDate')?.value || formatLocalIsoDate(getDefaultFutureSolarDate(1))}）`;

  if (pv) {
    if (state.capMode !== 'photo' && routing.targetMode === 'global') {
      if (routing.hits.length >= 2) {
        pv.textContent = `多人智能分拣 → 「${routing.hits.map((h) => h.name).join('」+「')}」· ${modeLbl}`;
      } else if (routing.hits.length === 1) {
        pv.textContent = `智能识别归入 → 「${routing.hits[0].name}」· ${modeLbl}（不串入其他手帐）`;
      } else {
        pv.textContent = `全局智能识别 → 自动匹配或新建好友手帐 · ${modeLbl}`;
      }
    } else if (p) {
      pv.textContent = p.tier === 'silver'
        ? `锁定归入 →「${p.name}」· 银箭边界留痕 · ${modeLbl}`
        : `锁定归入 →「${p.name}」· ${modeLbl}`;
    }
  }

  setCaptureSubmittingUi(state.captureSubmitting);
}

function openCaptureSheet(initialMode = null, { autoStartVoice = false, forceGlobal = false } = {}) {
  const p = (state.scale === 'moments' || forceGlobal) ? null : currentPerson();
  if (initialMode && ['voice', 'wechat', 'photo', 'care'].includes(initialMode)) {
    state.capMode = (initialMode === 'photo' && (!p || isSilverPerson(p))) ? 'voice' : initialMode;
  } else if (!p && state.capMode === 'photo') {
    state.capMode = 'voice';
  }
  state.capTargetManualOverride = false;
  state.capTargetMode = (p && isSilverPerson(p)) ? 'current' : 'global';
  state.capReminderDateManual = false;
  state.captureTranscriptUserEdited = false;
  const dateInp = document.getElementById('capReminderDate');
  if (dateInp) {
    dateInp.value = formatLocalIsoDate(getDefaultFutureSolarDate(1));
  }
  updateCapturePreview();
  openSheet('captureSheet');
  if (autoStartVoice && state.capMode === 'voice' && !state.capVoice.recording && !state.capVoice.preparing) {
    startCaptureVoice();
  }
}

function setCaptureSubmittingUi(submitting) {
  state.captureSubmitting = Boolean(submitting);
  const btnDirect = document.getElementById('btnCapSaveDirect');
  const txt = (document.getElementById('capTextarea')?.value || '').trim();
  const routing = resolveCaptureEffectiveRouting(txt);
  const p = routing.person;
  const cvState = state.capVoice;
  const isVoiceCapture = Boolean(
    state.capMode === 'voice'
    || cvState.hasDraft
    || cvState.recordedBlob
    || cvState.audioBlob
    || cvState.nativeAudioUrl,
  );

  if (btnDirect) {
    btnDirect.disabled = state.captureSubmitting;
    if (state.captureSubmitting) {
      btnDirect.textContent = isVoiceCapture ? '正在转写与整理手帐…' : '正在整理手帐…';
    } else if (state.capMode === 'photo' && p) {
      const cnt = state.capPhotoFiles.length || (state.capNativePhotoFile ? 1 : 0);
      btnDirect.textContent = cnt > 1 ? `记下来 · 存 ${cnt} 张留影` : `记下来 · 存给「${p.name}」`;
    } else if (routing.targetMode === 'global' || !p) {
      if (routing.hits.length >= 2) {
        btnDirect.textContent = `记下来 · 分给 ${routing.hits.length} 位好友`;
      } else if (routing.hits.length === 1) {
        btnDirect.textContent = `记下来 · 存给「${routing.hits[0].name}」`;
      } else {
        btnDirect.textContent = '记下来';
      }
    } else {
      btnDirect.textContent = `记下来 · 存给「${p.name}」`;
    }
  }
  if (state.capMode === 'voice') {
    syncCaptureVoiceUi();
  }
}

function inferColdStartFriendNames(rawText) {
  const s = String(rawText || '').trim();
  if (!s) return [];
  const stopWords = new Set(['今天', '明天', '周末', '下周', '刚才', '昨晚', '今晚', '我们', '自己', '那个', '大家', '朋友', '同事', '同学', '室友']);
  const found = [];
  const addCand = (rawCand) => {
    const c = String(rawCand || '').trim();
    if (!c || c.length > 6 || stopWords.has(c) || found.includes(c) || isPhantomNonPersonDescriptor(c)) return;
    found.push(c);
  };

  // Multi-friend colloquial intro: "刚跟阿哲还有小鹿从...", "和老周、大壮一起..."
  const pairMatch = s.match(/(?:和|跟|陪|约了|约好和)([\u4e00-\u9fa5A-Za-z]{2,4})(?:还有|和|跟|以及|、)([\u4e00-\u9fa5A-Za-z]{2,4})(?=从|去|在|一起|吃|喝|聊|看|出来|商量|，|,)/);
  if (pairMatch) {
    addCand(pairMatch[1]);
    addCand(pairMatch[2]);
  }
  const patterns = [
    /(?:刚认识的|新认识的|朋友|同事|同学|室友)([\u4e00-\u9fa5A-Za-z0-9]{1,6}?)(?=不吃|喜欢|最爱|讨厌|对|过敏|忌口|约好|约了|说|聊|今天|明天|下周|周末|生日|，|,|。)/g,
    /(?:和|跟|陪|约了|约好和)([\u4e00-\u9fa5A-Za-z0-9]{2,4}?)(?=从|一起|吃|喝|聊|去|看|通了|不吃|喜欢|对|约好|，|,)/g,
    /(?:^|[，,。！？!?\s])([\u4e00-\u9fa5]{2,3})(?=最近|不吃|喜欢|最爱|讨厌|把.{1,10}借我|生日|对.{1,8}过敏|约好)/g,
  ];
  for (const re of patterns) {
    for (const m of s.matchAll(re)) {
      if (m && m[1]) addCand(m[1]);
    }
  }
  return found;
}

function inferFirstFriendNameFromColdStartText(rawText) {
  const names = inferColdStartFriendNames(rawText);
  return names[0] || '新朋友';
}

async function autoPromoteColdStartFirstPerson(finalRaw, captureResp) {
  // Part II #3 & UX-P1-01: On a 0-person account, Stream-First capture (including PROVISIONAL splits + pure-.m4a backend ASR)
  // MUST auto-promote real named friends while rejecting phantom non-person descriptors (e.g. "复古胶片相机的主人")!
  const resolvedRaw = String(finalRaw || captureResp?.transcript || '').trim();
  const inboxPage = await apiJson('/inbox?status=open&limit=20', { skipClearOffline: true }).catch(() => ({ items: [] }));
  const openItems = Array.isArray(inboxPage?.items) ? inboxPage.items : [];
  const allNewPersonItems = openItems.filter(
    (it) => it && (it.kind === 'new_person_confirm' || it.kind === 'provisional_person') && it.mention,
  );
  const newPersonItems = allNewPersonItems.filter((it) => !isPhantomNonPersonDescriptor(it.mention));
  const phantomPersonItems = allNewPersonItems.filter((it) => isPhantomNonPersonDescriptor(it.mention));

  for (const ph of phantomPersonItems) {
    try {
      await apiJson(`/inbox/${ph.id}:resolve`, { method: 'POST', body: { action: 'discard' } });
    } catch (err) {
      logDebugError('autoPromoteColdStartFirstPerson.discardPhantom', err);
    }
  }

  const createdPersonIds = [];
  if (newPersonItems.length) {
    const summaryByMention = new Map();
    for (const it of newPersonItems) {
      const cleanName = String(it.mention).trim();
      if (cleanName && it.summary) summaryByMention.set(cleanName, String(it.summary).trim());
      const summaryText = String(it.summary || '');
      const mentionText = `${cleanName} ${summaryText}`;
      const isExplicitSilverAdversary = /(?:总监|主管|经理|科长|处长|老板|领导|房东|催收)$/.test(cleanName)
        && /(?:违约|推翻|甩锅|抢功|欠款|催款|押金|留痕|抄送|维权)/.test(summaryText);
      const inferredTier = isExplicitSilverAdversary
        ? 'silver'
        : (/(女朋友|男朋友|老婆|老公|伴侣|对象|喜欢的人|纪念日)/.test(mentionText) ? 'gold' : 'crystal');
      try {
        await apiJson(`/inbox/${it.id}:resolve`, {
          method: 'POST',
          body: { action: 'create_person', displayName: cleanName, tier: inferredTier },
        });
        // Part II #30: NEVER call markSilverVaultUnlocked() on cold-start Silver creation!
      } catch (err) {
        logDebugError('autoPromoteColdStartFirstPerson.resolveInbox', err);
      }
    }
    // Also auto-confirm any initial `fact_confirm` inbox items generated during 0-friend cold-start creation
    const followInbox = await apiJson('/inbox?status=open&limit=20', { skipClearOffline: true }).catch(() => ({ items: [] }));
    const confirmFactItems = (Array.isArray(followInbox?.items) ? followInbox.items : []).filter(
      (it) => it && it.kind === 'fact_confirm',
    );
    for (const fit of confirmFactItems) {
      try {
        const body = { action: 'confirm' };
        if (fit.personId) body.targetPersonId = fit.personId;
        await apiJson(`/inbox/${fit.id}:resolve`, { method: 'POST', body });
      } catch (err) {
        logDebugError('autoPromoteColdStartFirstPerson.confirmFact', err);
      }
    }
    await refreshBootstrap({ keepPersonId: false });
    if (state.people.length) {
      const snapshotIds = state.people.map((sp) => sp.id);
      return {
        promoted: true,
        splits: state.people.map((sp) => ({
          personId: sp.id,
          personName: sp.name,
          tier: sp.tier,
          recordId: sp.records?.[0]?.id || null,
          body: cleanJournalBodyText(
            sp.records?.[0]?.summary
            || sp.records?.[0]?.text
            || summaryByMention.get(sp.name)
            || resolvedRaw
            || '已建页归档',
          ),
        })),
        cleanupUndo: async () => {
          if (captureResp?.captureId) {
            await apiJson(`/captures/${captureResp.captureId}:undo`, { method: 'POST', body: {} }).catch(() => {});
          }
          await Promise.allSettled(
            snapshotIds.map((pid) => apiJson(`/persons/${pid}`, { method: 'DELETE' })),
          );
        },
      };
    }
  }

  // If backend already created active confirmed splits directly (without pending new_person_confirm inbox items), avoid duplicate POST /persons!
  if (Array.isArray(captureResp?.splits) && captureResp.splits.length > 0) {
    await refreshBootstrap({ keepPersonId: false });
    if (state.people.length > 0) {
      return { promoted: false, splits: captureResp.splits, cleanupUndo: null };
    }
  }

  if (!resolvedRaw) {
    return { promoted: false, splits: [], cleanupUndo: null };
  }

  // Fallback direct creation when LLM extractor had 0 existing names to match against
  const friendNames = inferColdStartFriendNames(resolvedRaw);
  const targetNames = friendNames.length ? friendNames.slice(0, 3) : ['新朋友'];
  const splits = [];
  for (const friendName of targetNames) {
    const createdPerson = await apiJson('/persons', {
      method: 'POST',
      body: {
        nameCn: friendName,
        roleTag: '朋友',
        shortMemo: resolvedRaw.slice(0, 120),
        tier: 'crystal',
      },
    });
    if (createdPerson?.id) {
      createdPersonIds.push(createdPerson.id);
      const mat = await apiJson(`/persons/${createdPerson.id}/materials`, {
        method: 'POST',
        body: {
          kind: 'note',
          title: '随手记',
          body: resolvedRaw,
          happenedOn: formatLocalIsoDate(new Date()),
        },
      });
      if (TABOO_KEYWORD_RE.test(resolvedRaw) || /(喜欢|爱吃|爱喝|偏好)/.test(resolvedRaw)) {
        const catKey = detectFactCategoryKey(resolvedRaw, 'crystal');
        const spec = getFactCategorySpec(catKey);
        await apiJson(`/persons/${createdPerson.id}/facts`, {
          method: 'POST',
          body: {
            type: spec.type,
            polarity: spec.polarity,
            content: resolvedRaw.slice(0, 140),
          },
        }).catch((err) => logDebugError('autoPromoteColdStart.fact', err));
      }
      splits.push({
        personId: createdPerson.id,
        personName: friendName,
        tier: 'crystal',
        recordId: mat?.id || null,
        body: resolvedRaw,
      });
    }
  }
  if (splits.length) {
    return {
      promoted: true,
      splits,
      cleanupUndo: async () => {
        if (captureResp?.captureId) {
          await apiJson(`/captures/${captureResp.captureId}:undo`, { method: 'POST', body: {} }).catch(() => {});
        }
        await Promise.allSettled(
          createdPersonIds.map((pid) => apiJson(`/persons/${pid}`, { method: 'DELETE' })),
        );
      },
    };
  }
  return { promoted: false, splits: [], cleanupUndo: null };
}

async function commitSmartCapture(text, explicitAutoMulti = null, options = {}) {
  // MW-074: Strict in-flight guard preventing double-tap duplicate captures!
  if (state.captureSubmitting) return false;

  const raw = (text || '').trim();
  const hadZeroPeopleBefore = state.people.length === 0;
  const routing = resolveCaptureEffectiveRouting(raw);
  const p = options.fromVoiceArc ? currentPerson() : routing.person;
  const autoMulti = explicitAutoMulti !== null
    ? Boolean(explicitAutoMulti)
    : (routing.targetMode === 'global' || !p);
  const userEditedTranscript = Boolean(
    options.fromVoiceArc ? state.voiceArc.userEdited : state.captureTranscriptUserEdited,
  );

  const fileInput = document.getElementById('capPhotoFile');
  const chosenPhotoFiles = state.capPhotoFiles.length
    ? state.capPhotoFiles
    : (state.capNativePhotoFile
      ? [state.capNativePhotoFile]
      : (fileInput && fileInput.files && fileInput.files.length ? Array.from(fileInput.files).slice(0, 9) : []));
  const photoAsWechatOcr = Boolean(document.getElementById('capPhotoAsWechatOcr')?.checked);

  const wechatInput = document.getElementById('capWechatFileInput');
  const chosenWechatFiles = state.capWechatFiles.length
    ? state.capWechatFiles
    : (state.capWechatFile
      ? [state.capWechatFile]
      : (wechatInput && wechatInput.files && wechatInput.files.length ? Array.from(wechatInput.files).slice(0, 9) : []));

  // UX-P1-04 & UX-P0-04: Multi-photo batch upload (up to 9 photos) OR 1-tap WeChat Screenshot from Photo tab!
  if (state.capMode === 'photo' && !options.fromVoiceArc && !photoAsWechatOcr) {
    const targetP = p || currentPerson();
    if (!targetP) {
      showToast('请先选择一位好友再归档生活留影');
      return false;
    }
    if (isSilverPerson(targetP)) {
      showToast('银箭模式不存生活人像；请使用主页「📎 添加凭证截图」上传账单回单');
      return false;
    }
    if (!chosenPhotoFiles.length) {
      showToast('请先挑选至少一张照片（最多支持 9 张）');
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
      const baseTitle = firstClause || '生活留影';
      const createdMatIds = [];

      const tasks = chosenPhotoFiles.map((file, idx) => async () => {
        const photoTitle = chosenPhotoFiles.length > 1 ? `${baseTitle} (${idx + 1}/${chosenPhotoFiles.length})` : baseTitle;
        const fd = new FormData();
        fd.append('photo', file, file.name || `photo_${idx + 1}.jpg`);
        fd.append('kind', 'photo');
        fd.append('title', photoTitle);
        fd.append('body', raw || '生活留影');
        fd.append('happenedOn', nowIso);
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
        const created = await apiJson(`/persons/${targetP.id}/materials`, { method: 'POST', body: fd });
        if (created?.id) createdMatIds.push(created.id);
      });
      await runWithConcurrency(tasks, 3);

      await refreshBootstrap({ keepPersonId: true }).catch((err) => logDebugError('commitSmartCapture.photoRefresh', err));
      clearCapturePhotoBatch();
      const taEl = document.getElementById('capTextarea');
      if (taEl) taEl.value = '';
      state.captureTranscriptUserEdited = false;
      closeAllSheets();
      showDispatchReceipt({
        captureId: createdMatIds[0] || makeUuid(),
        receiptTitle: `✓ 已归档 ${createdMatIds.length} 张留影票根`,
        splits: [
          {
            personId: targetP.id,
            personName: targetP.name,
            tier: targetP.tier,
            recordId: createdMatIds[0] || null,
            body: raw || `共 ${createdMatIds.length} 张生活相片`,
          },
        ],
        undoDeadline: new Date(Date.now() + 6000).toISOString(),
        customUndo: async () => {
          await Promise.allSettled(
            createdMatIds.map((mid) => apiJson(`/materials/${mid}`, { method: 'DELETE' })),
          );
        },
      }, { draftText: raw });
      return true;
    } catch (err) {
      showToast(err.message || '相片上传失败');
      return false;
    } finally {
      setCaptureSubmittingUi(false);
    }
  }

  // Gather any live or just-stopped Capture Sheet voice recording before submission
  let audioBlob = options.audioBlob || null;
  let audioFilename = options.audioFilename || null;
  let speechSessionId = options.speechSessionId || null;

  const cvState = state.capVoice;
  const hasVoiceSessionInFlight = !options.fromVoiceArc
    && state.capMode === 'voice'
    && Boolean(
      cvState.recording
      || cvState.preparing
      || cvState.hasDraft
      || cvState.recordedBlob
      || cvState.audioBlob
      || cvState.nativeAudioUrl
      || (cvState.mode === 'ios_native' && cvState.sessionId),
    );

  // Part II #9 & #29: Freeze recording timer immediately and display "正在转写与整理手帐…" before awaiting final flush/upload!
  if (hasVoiceSessionInFlight) {
    stopCaptureVoicePreviewAudio();
    if (cvState.timerIv) {
      clearInterval(cvState.timerIv);
      cvState.timerIv = null;
    }
    if (cvState.recording || cvState.paused) {
      const elapsedMs = cvState.paused
        ? cvState.pausedElapsedMs
        : (cvState.pausedElapsedMs + (cvState.startedAt ? Math.max(0, Date.now() - cvState.startedAt) : 0));
      cvState.recordedDurationSec = Math.max(1, Math.round(elapsedMs / 1000));
      cvState.hasDraft = true;
    }
    stopCaptureWave();
    drawCaptureWaveIdle();
    setCaptureSubmittingUi(true);
    syncCaptureVoiceUi('正在转写与整理手帐…');
  }

  try {
    if (!options.fromVoiceArc && state.capMode === 'voice') {
      if (cvState.mode === 'ios_native' && (cvState.sessionId || cvState.nativeAudioUrl)) {
        const sid = cvState.sessionId;
        if (sid) speechSessionId = sid;
        if (cvState.recording && sid) {
          cvState.recording = false;
          cvState.preparing = false;
          const waitFinal = new Promise((resolve) => {
            if (cvState.nativeAudioUrl) { resolve({ audioUrl: cvState.nativeAudioUrl }); return; }
            const t = setTimeout(() => { cvState.finalResolver = null; resolve(null); }, 3000);
            cvState.finalResolver = (ev) => { clearTimeout(t); resolve(ev); };
          });
          stopNativeSpeech(sid);
          setNativeIdleTimer(false);
          await waitFinal;
        } else if (!cvState.nativeAudioUrl && sid) {
          // User tapped "结束录音" moments earlier; wait briefly if speech.final .m4a flush is still arriving
          await new Promise((resolve) => {
            if (cvState.nativeAudioUrl) { resolve({ audioUrl: cvState.nativeAudioUrl }); return; }
            const t = setTimeout(() => { cvState.finalResolver = null; resolve(null); }, 2500);
            cvState.finalResolver = (ev) => { clearTimeout(t); resolve(ev); };
          });
        }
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
                audioFilename = `voice_${(sid || 'cap').slice(0, 8)}.m4a`;
              }
            }
          } catch (err) {
            logDebugError('commitSmartCapture.fetchNativeAudio', err);
          }
        }
      } else if (cvState.recording && cvState.mediaRecorder && cvState.mediaRecorder.state !== 'inactive') {
        cvState.recording = false;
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
      const fallbackBlob = cvState.recordedBlob || cvState.audioBlob;
      if (!audioBlob && fallbackBlob && fallbackBlob.size > 64) {
        audioBlob = fallbackBlob;
        audioFilename = String(audioBlob.type || '').includes('mp4') ? 'voice.m4a' : 'voice.webm';
      }
    }

    const finalRaw = ((document.getElementById('capTextarea')?.value || '') && !options.fromVoiceArc
      ? document.getElementById('capTextarea').value
      : raw).trim() || raw;
    const hasAudioBlob = Boolean(audioBlob && audioBlob.size > 64);
    const effectiveWechatFiles = (!options.fromVoiceArc && state.capMode === 'photo' && photoAsWechatOcr)
      ? chosenPhotoFiles
      : (!options.fromVoiceArc && state.capMode === 'wechat' ? chosenWechatFiles : []);
    const hasWechatShot = effectiveWechatFiles.length > 0;

    if (!finalRaw && !hasAudioBlob && !hasWechatShot) {
      setCaptureSubmittingUi(false);
      showToast('先说一句、选择截图或键入内容后再存入');
      return false;
    }

    // Reminder mode (`记挂待办`)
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

        const sortedByLen = [...state.people].sort((a, b) => (b.name?.length || 0) - (a.name?.length || 0));
        const matched = sortedByLen.filter((x) => x.name && finalRaw.includes(x.name));
        let targetPersons = [];
        if (autoMulti && matched.length) {
          targetPersons = matched;
        } else if (p) {
          targetPersons = [p];
        } else if (matched.length) {
          targetPersons = matched;
        }

        if (!targetPersons.length) {
          const fname = inferFirstFriendNameFromColdStartText(finalRaw);
          const createdP = await apiJson('/persons', {
            method: 'POST',
            body: { nameCn: fname, roleTag: '朋友', shortMemo: finalRaw.slice(0, 120), tier: 'crystal' },
          });
          if (createdP?.id) {
            targetPersons = [{ id: createdP.id, name: fname, tier: 'crystal' }];
          }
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
            recordId: mat?.id || null,
            body: `${targetDate} · ${finalRaw}`,
          });
        }

        await refreshBootstrap({ keepPersonId: !hadZeroPeopleBefore }).catch((err) => logDebugError('commitSmartCapture.careRefresh', err));
        const taEl = document.getElementById('capTextarea');
        if (taEl) taEl.value = '';
        state.capReminderDateManual = false;
        state.captureTranscriptUserEdited = false;
        closeAllSheets();
        showDispatchReceipt({
          captureId: createdRemIds[0] || createdMatIds[0] || makeUuid(),
          splits,
          undoDeadline: new Date(Date.now() + 6000).toISOString(),
          customUndo: async () => {
            await Promise.allSettled([
              ...createdRemIds.map((rid) => apiJson(`/reminders/${rid}`, { method: 'DELETE' })),
              ...createdMatIds.map((mid) => apiJson(`/materials/${mid}`, { method: 'DELETE' })),
            ]);
          },
        }, { draftText: finalRaw });
        return true;
      } catch (err) {
        showToast(err.message || '创建记挂失败');
        return false;
      } finally {
        setCaptureSubmittingUi(false);
      }
    }

    // UX-P0-01 & Part II #32: Eliminate activePersonId pollution while honoring Silver locked default!
    const finalRouting = resolveCaptureEffectiveRouting(finalRaw);
    const isSilverLocked = Boolean(p && isSilverPerson(p) && !state.capTargetManualOverride && explicitAutoMulti !== true);
    const useGlobalRoute = Boolean(
      !isSilverLocked
      && (
        autoMulti
        || !p
        || (!state.capTargetManualOverride && finalRouting.mentionsOtherPerson)
      ),
    );
    const routeMode = useGlobalRoute ? 'global' : 'current';
    const lockedActivePersonId = (!useGlobalRoute && p) ? p.id : null;

    setCaptureSubmittingUi(true);
    if (hasAudioBlob && !options.fromVoiceArc) {
      syncCaptureVoiceUi('正在转写与整理手帐…');
    }

    let res = null;
    if (hasWechatShot) {
      const keepOrig = photoAsWechatOcr
        ? true
        : Boolean(document.getElementById('capWechatKeepOrig')?.checked ?? true);
      let combinedSplits = [];
      let lastResp = null;
      for (const shotFile of effectiveWechatFiles) {
        const fd = new FormData();
        fd.append('image', shotFile, shotFile.name || 'wechat_screenshot.jpg');
        fd.append('source', 'image');
        fd.append('routeMode', routeMode);
        if (lockedActivePersonId) fd.append('activePersonId', lockedActivePersonId);
        fd.append('keepOriginalMedia', keepOrig ? 'true' : 'false');
        fd.append('userEditedTranscript', userEditedTranscript ? 'true' : 'false');
        if (finalRaw) fd.append('text', finalRaw);
        lastResp = await apiJson('/captures?sync=true', { method: 'POST', body: fd });
        if (Array.isArray(lastResp?.splits)) combinedSplits = combinedSplits.concat(lastResp.splits);
      }
      res = lastResp ? { ...lastResp, splits: combinedSplits } : null;
      clearCaptureWechatFile();
      if (photoAsWechatOcr) clearCapturePhotoBatch();
    } else if (hasAudioBlob) {
      const fd = new FormData();
      const fname = audioFilename || (String(audioBlob.type || '').includes('mp4') ? 'voice.m4a' : 'voice.webm');
      fd.append('audio', audioBlob, fname);
      fd.append('source', 'voice');
      fd.append('routeMode', routeMode);
      if (lockedActivePersonId) fd.append('activePersonId', lockedActivePersonId);
      fd.append('keepOriginalMedia', 'true');
      fd.append('userEditedTranscript', userEditedTranscript ? 'true' : 'false');
      if (finalRaw && userEditedTranscript) {
        fd.append('text', finalRaw);
      }
      try {
        res = await apiJson('/captures?sync=true', { method: 'POST', body: fd });
      } catch (audioErr) {
        logDebugError('commitSmartCapture.audioFallback', audioErr);
        if (!finalRaw) throw audioErr;
        const jsonBody = { source: 'text', routeMode, text: finalRaw, userEditedTranscript };
        if (lockedActivePersonId) jsonBody.activePersonId = lockedActivePersonId;
        res = await apiJson('/captures?sync=true', { method: 'POST', body: jsonBody });
      }
    } else {
      const source = !options.fromVoiceArc && state.capMode === 'wechat' ? 'chat' : 'text';
      const jsonBody = { source, routeMode, text: finalRaw, userEditedTranscript };
      if (lockedActivePersonId) jsonBody.activePersonId = lockedActivePersonId;
      res = await apiJson('/captures?sync=true', {
        method: 'POST',
        body: jsonBody,
      });
    }

    const resolvedCaptureText = finalRaw || String(res?.transcript || '').trim();
    const hasPendingColdStartInbox = Boolean(
      (Array.isArray(res?.inboxItemIds) && res.inboxItemIds.length > 0)
      || Number(res?.pendingCount || 0) > 0,
    );

    // Part II #3: On 0-friend cold-start, ALWAYS run autoPromoteColdStartFirstPerson even when res.splits has PROVISIONAL splits!
    let alreadyRefreshedInPromotion = false;
    if (
      hadZeroPeopleBefore
      && (resolvedCaptureText || hasPendingColdStartInbox)
    ) {
      const promoted = await autoPromoteColdStartFirstPerson(resolvedCaptureText, res);
      if (promoted.promoted) {
        alreadyRefreshedInPromotion = true;
        res = {
          ...(res || {}),
          captureId: res?.captureId || makeUuid(),
          splits: promoted.splits,
          customUndo: promoted.cleanupUndo,
        };
      }
    }

    if (speechSessionId && isNativeIos()) {
      acknowledgeSpeechDraftUploaded(speechSessionId);
    }

    // Part II #22: Await refreshBootstrap BEFORE closing capture sheet/stage so the new card/friend is ALREADY painted (zero stale 0 页 flash)!
    const keepCurrent = !hadZeroPeopleBefore;
    if (!alreadyRefreshedInPromotion) {
      await refreshBootstrap({ keepPersonId: keepCurrent }).catch((err) => logDebugError('commitSmartCapture.refresh', err));
    }

    if (!options.fromVoiceArc && state.capMode === 'voice') {
      stopCaptureVoice({ keepBlob: false, skipCancelBridge: Boolean(speechSessionId) });
    }
    const hapticTier = p?.tier || 'gold';
    triggerHaptic(hapticTier === 'silver' ? 'memorySealSilver' : 'memorySeal', { tier: hapticTier });
    const taEl = document.getElementById('capTextarea');
    if (taEl) taEl.value = '';
    state.captureTranscriptUserEdited = false;
    closeAllSheets();
    closeVoiceArc({ clearDraft: true, skipCancelBridge: Boolean(speechSessionId) });
    showDispatchReceipt(res, { draftText: resolvedCaptureText });
    return true;
  } catch (err) {
    const isAiConsentBlocked = Boolean(
      err && (
        err.errorCode === 'ai_consent_required'
        || (err.status === 403 && /ai_consent_required/i.test(String(err.rawMessage || '')))
      ),
    );
    if (isAiConsentBlocked) {
      state.aiConsent = { ...(state.aiConsent || {}), granted: false };
      showToast('AI 智能整理已暂停，可在「设置」重新开启');
    } else {
      showToast(err.message || '归档失败');
    }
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

function restoreCaptureDraftOnUndo(draftText) {
  const clean = String(draftText || '').trim();
  if (!clean) return;
  const capTa = document.getElementById('capTextarea');
  if (capTa && !capTa.value.trim()) {
    capTa.value = clean;
    updateCapturePreview();
  }
  const vaInp = document.getElementById('voiceArcInput');
  if (vaInp && !vaInp.value.trim()) {
    vaInp.value = clean;
  }
}

function showDispatchReceipt(captureResp, { draftText = '' } = {}) {
  const box = document.getElementById('dispatchReceipt');
  if (!box) return;
  if (captureResp && captureResp.crisisCard) {
    openCrisisModal(captureResp.crisisCard, captureResp.safetyCategory || 'crisis');
    return;
  }
  const splits = (captureResp && Array.isArray(captureResp.splits)) ? captureResp.splits : [];
  const captureId = (captureResp && (captureResp.captureId || captureResp.jobId)) || null;
  const customUndo = typeof captureResp?.customUndo === 'function' ? captureResp.customUndo : null;
  const isInboxFallback = !splits.length;

  // UX-P0-03 & UX-P2-03: ALWAYS show interactive Sonner receipt with 6s Undo (even on Inbox fallback when splits=[])!
  if (isInboxFallback && !captureId && !customUndo) {
    showToast('已记录入待整理收件箱');
    return;
  }

  const uid = makeUuid();
  while (state.receiptQueue.length >= 3) {
    const oldest = state.receiptQueue[state.receiptQueue.length - 1];
    removeReceiptSlot(oldest);
  }

  const prevPrimary = box.querySelector('#btnUndoDispatch');
  if (prevPrimary) prevPrimary.removeAttribute('id');

  const headerTitle = captureResp?.receiptTitle
    || (isInboxFallback
      ? '✓ 已暂存至待确认分拣收件箱'
      : `✓ 已落墨拆入 ${splits.length} 条手帐`);

  const reassignCandidates = state.people.filter((x) => !isSilverPerson(x) || state.silverVaultUnlocked);

  const cardEl = document.createElement('div');
  cardEl.className = 'receipt-card mw-sonner-toast';
  cardEl.dataset.receiptUid = uid;
  cardEl.innerHTML = `
    <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:6px;">
      <strong style="font-size:13px;">${escapeHtml(headerTitle)}</strong>
      ${(captureId || customUndo) ? `<button class="s-pill receipt-undo-btn mw-sonner-undo-btn" id="btnUndoDispatch" data-undo-receipt="${escapeHtml(uid)}" aria-label="撤销本次分拣" type="button" style="min-width:68px;justify-content:center;font-size:11.5px;font-variant-numeric:tabular-nums;">撤销 6s</button>` : ''}
    </div>
    ${isInboxFallback ? `
      <div class="receipt-row mw-sonner-row">
        <div style="min-width:0;flex:1;font-size:12px;opacity:0.82;">${escapeHtml((draftText || '新朋友或待核对内容已进入收件箱').slice(0, 46))}</div>
        <button class="s-pill" data-open-inbox-from-receipt="1" type="button">去确认 ›</button>
      </div>
    ` : splits.map((sp, spIdx) => {
      const target = state.people.find((x) => x.id === sp.personId);
      const isTargetSilver = Boolean((target && isSilverPerson(target)) || sp.tier === 'silver');
      const tLabel = target ? TIER_META[target.tier]?.label || '' : (sp.tier ? TIER_META[sp.tier]?.label || '' : '');
      const snippet = isTargetSilver
        ? '边界留痕已收起 · 银箭隐私加密归档'
        : cleanJournalBodyText(sp.body || sp.summary || '已记入手帐');
      const matId = sp.recordId || sp.materialId || '';
      const canReassign = Boolean(matId && UUID_RE.test(String(matId)) && reassignCandidates.length > 1);
      return `
        <div class="receipt-row mw-sonner-row" style="flex-wrap:wrap;">
          <div style="min-width:0;flex:1;">
            <strong style="margin-right:6px;" data-receipt-owner-lbl="${spIdx}">${escapeHtml(sp.personName || target?.name || '手帐')} ${tLabel ? `· ${tLabel}` : ''}</strong>
            <div style="font-size:11.5px;opacity:0.74;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${escapeHtml(snippet)}</div>
          </div>
          <div style="display:inline-flex;align-items:center;gap:6px;">
            ${canReassign ? `<button class="s-pill receipt-reassign-btn mw-sonner-reassign-btn" data-toggle-reassign="${spIdx}" type="button">改归属 ▾</button>` : ''}
            ${sp.personId ? `<button class="s-pill" data-jump-person="${escapeHtml(sp.personId)}" type="button">去看 ›</button>` : ''}
          </div>
          ${canReassign ? `
            <div class="mw-sonner-reassign-picker" data-reassign-picker="${spIdx}" hidden style="width:100%;display:none;flex-wrap:wrap;gap:6px;margin-top:6px;">
              ${reassignCandidates.filter((c) => c.id !== sp.personId).slice(0, 6).map((c) => `
                <button class="s-pill" data-quick-reassign-mat="${escapeHtml(matId)}" data-quick-reassign-pid="${escapeHtml(c.id)}" data-quick-reassign-idx="${spIdx}" type="button">→ ${escapeHtml(c.name)}</button>
              `).join('')}
            </div>
          ` : ''}
        </div>
      `;
    }).join('')}
  `;

  box.prepend(cardEl);
  box.classList.add('is-open');

  const entry = {
    uid,
    captureId,
    draftText,
    cardEl,
    undoIv: null,
    dismissT: null,
    undoing: false,
  };
  state.receiptQueue.unshift(entry);

  const undoBtn = cardEl.querySelector(`[data-undo-receipt="${uid}"]`);
  if (undoBtn && (captureId || customUndo)) {
    const parsedDeadline = captureResp?.undoDeadline ? Date.parse(captureResp.undoDeadline) : NaN;
    const deadlineMs = Number.isFinite(parsedDeadline) ? Math.max(parsedDeadline, Date.now() + 5500) : (Date.now() + 5800);
    const syncCountdown = () => {
      const remMs = deadlineMs - Date.now();
      if (remMs <= 0) {
        clearInterval(entry.undoIv);
        entry.undoIv = null;
        // iOS Redline #5: NEVER .remove() undo button mid-countdown — disable + '已记入' at 0s!
        undoBtn.disabled = true;
        if (undoBtn.textContent !== '已记入') undoBtn.textContent = '已记入';
        undoBtn.setAttribute('aria-label', '已记入');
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
        } else if (captureId) {
          await apiJson(`/captures/${captureId}:undo`, { method: 'POST', body: {} });
        }
        removeReceiptSlot(entry);
        restoreCaptureDraftOnUndo(draftText);
        await refreshBootstrap({ keepPersonId: true });
        showToast(draftText ? '✓ 已撤销归档，原草稿文字已无损恢复至输入框' : '已撤回刚刚的分拣记录');
      } catch (err) {
        undoBtn.disabled = true;
        undoBtn.textContent = '已记入';
        undoBtn.style.opacity = '0.48';
        showToast(err.message || '撤销窗口已过');
      }
    });
  }

  cardEl.querySelector('[data-open-inbox-from-receipt]')?.addEventListener('click', () => {
    removeReceiptSlot(entry);
    state.dirInboxExpanded = true;
    state.inboxExpanded = true;
    openDirectorySheet(false);
  });

  cardEl.querySelectorAll('[data-toggle-reassign]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const idx = btn.dataset.toggleReassign;
      const picker = cardEl.querySelector(`[data-reassign-picker="${idx}"]`);
      if (!picker) return;
      const nextShow = picker.hidden;
      picker.hidden = !nextShow;
      picker.style.display = nextShow ? 'flex' : 'none';
      if (nextShow && entry.dismissT) {
        clearTimeout(entry.dismissT);
        entry.dismissT = setTimeout(() => removeReceiptSlot(entry), 12000);
      }
    });
  });

  cardEl.querySelectorAll('[data-quick-reassign-mat]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const matId = btn.dataset.quickReassignMat;
      const targetPid = btn.dataset.quickReassignPid;
      const rowIdx = btn.dataset.quickReassignIdx;
      const targetPerson = state.people.find((x) => x.id === targetPid);
      if (!matId || !targetPid || !targetPerson) return;
      btn.disabled = true;
      try {
        await apiJson(`/materials/${matId}`, {
          method: 'PATCH',
          body: { personId: targetPid },
        });
        const lbl = cardEl.querySelector(`[data-receipt-owner-lbl="${rowIdx}"]`);
        if (lbl) lbl.textContent = `${targetPerson.name} · 已改归属`;
        const picker = cardEl.querySelector(`[data-reassign-picker="${rowIdx}"]`);
        if (picker) {
          picker.hidden = true;
          picker.style.display = 'none';
        }
        await refreshBootstrap({ keepPersonId: true });
        showToast(`✓ 已改归属至「${targetPerson.name}」`);
      } catch (err) {
        btn.disabled = false;
        showToast(err.message || '改归属失败');
      }
    });
  });

  cardEl.querySelectorAll('[data-jump-person]').forEach((b) => b.addEventListener('click', () => {
    removeReceiptSlot(entry);
    selectPerson(b.dataset.jumpPerson);
  }));

  entry.dismissT = setTimeout(() => {
    removeReceiptSlot(entry);
  }, 9000);
}

/* ============================================================================
   SPLIT-ARC VOICE STAGE (Slide-Left Cancel + Slide-Up Hands-Free Lock + Pause/Resume)
   ============================================================================ */
function updateVoiceArcTimerText() {
  const va = state.voiceArc;
  const timerEl = document.getElementById('voiceArcTimer');
  const dotEl = document.getElementById('voiceArcDot');
  const levelEl = document.getElementById('voiceArcLevelFill');
  const pauseBtn = document.getElementById('btnVoiceArcPause');
  const hintEl = document.getElementById('voiceArcGestureHint');
  if (!timerEl) return;

  const activeMs = va.paused
    ? va.pausedElapsedMs
    : (va.pausedElapsedMs + (va.startedAt ? Math.max(0, Date.now() - va.startedAt) : 0));
  const elapsedSec = Math.floor(activeMs / 1000);
  const clock = formatClockSeconds(elapsedSec);
  let nextText = '正在准备麦克风…';
  if (va.submitting) {
    nextText = '正在转写与整理手帐…';
  } else if (va.preparing && !va.speechReady && va.mode !== 'manual') {
    nextText = '正在准备麦克风…';
  } else if (va.paused) {
    nextText = `已暂停 ${clock}`;
  } else if (va.mode === 'ios_native' || va.mode === 'web_asr') {
    nextText = va.lockedHandsFree ? `🔒 免提录音中 ${clock}` : `正在录音 ${clock}`;
  } else if (va.mode === 'manual') {
    nextText = `手动速记 · 可直接输入或粘贴 ${clock}`;
  }
  if (timerEl.textContent !== nextText) {
    timerEl.textContent = nextText;
  }
  if (pauseBtn) {
    pauseBtn.hidden = Boolean(va.submitting || va.preparing || va.mode === 'manual' || va.mode === 'ios_native' || isNativeIos());
    pauseBtn.textContent = va.paused ? '▶ 继续' : '⏸ 暂停';
  }
  if (hintEl) {
    if (va.submitting) {
      hintEl.textContent = '请稍候，正在识别语音并整理归档…';
    } else if (va.lockedHandsFree) {
      hintEl.textContent = '🔒 已锁定免提 · 说完点下方按钮分拣';
    } else {
      hintEl.textContent = '松手自动分拣 · 上滑免提锁定 · 左滑取消';
    }
  }
  if (dotEl) {
    const isInactiveDot = Boolean(va.submitting || va.preparing || !va.speechReady || va.mode === 'manual' || va.paused);
    dotEl.classList.toggle('is-manual', isInactiveDot);
    const scale = isInactiveDot || state.reduceMotion ? 1 : (1 + Math.min(0.6, va.rms * 0.6));
    const nextTransform = `scale(${scale.toFixed(2)})`;
    if (dotEl.style.transform !== nextTransform) {
      dotEl.style.transform = nextTransform;
    }
  }
  if (levelEl) {
    const pct = (va.submitting || va.preparing || !va.speechReady || va.mode === 'manual' || va.paused)
      ? 10
      : Math.max(8, Math.min(100, Math.round(10 + va.rms * 90)));
    const nextWidth = `${pct}%`;
    if (levelEl.style.width !== nextWidth) {
      levelEl.style.width = nextWidth;
    }
  }
  syncDockVoiceOrbRecordingClasses();
}

function markVoiceArcReady(mode = null) {
  const va = state.voiceArc;
  if (!va.open) return;
  if (mode) va.mode = mode;
  va.preparing = false;
  va.speechReady = true;
  if (!va.startedAt) {
    va.startedAt = Date.now();
  }
  if (!va.timerIv) {
    va.timerIv = setInterval(updateVoiceArcTimerText, 250);
  }
  updateVoiceArcTimerText();
}

function togglePauseVoiceArc() {
  const va = state.voiceArc;
  if (!va.open || va.submitting) return;
  if (!va.paused) {
    va.paused = true;
    if (va.startedAt) {
      va.pausedElapsedMs += Math.max(0, Date.now() - va.startedAt);
      va.startedAt = 0;
    }
    va.committedText = (document.getElementById('voiceArcInput')?.value || va.committedText || '').trim();
    if (va.mediaRecorder && va.mediaRecorder.state === 'recording') {
      try { va.mediaRecorder.pause(); } catch (err) { logDebugError('togglePauseVoiceArc.pauseMr', err); }
    }
    if (va.speechRec) {
      try { va.speechRec.stop(); } catch (err) { logDebugError('togglePauseVoiceArc.stopSr', err); }
    }
    va.rms = 0;
    updateVoiceArcTimerText();
  } else {
    va.paused = false;
    va.startedAt = Date.now();
    if (va.mediaRecorder && va.mediaRecorder.state === 'paused') {
      try { va.mediaRecorder.resume(); } catch (err) { logDebugError('togglePauseVoiceArc.resumeMr', err); }
    }
    if (va.speechRec) {
      try { va.speechRec.start(); } catch (err) { logDebugError('togglePauseVoiceArc.startSr', err); }
    }
    updateVoiceArcTimerText();
  }
}

function setVoiceArcRouteHighlight(route) {
  const va = state.voiceArc;
  if (va.activeRoute !== route && route) {
    triggerHaptic(route === 'cancel' ? 'voiceCancelCliff' : 'selection');
  }
  va.activeRoute = route;
  document.getElementById('btnRouteAuto')?.classList.toggle('is-gesture-hot', route === 'auto' || route === 'lock');
  document.getElementById('btnRouteCurrent')?.classList.toggle('is-gesture-hot', route === 'current');
  document.getElementById('btnRouteCancel')?.classList.toggle('is-gesture-hot', route === 'cancel');

  const knob = document.getElementById('voiceArcKnob');
  if (knob) {
    if (route === 'auto' || route === 'lock') {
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
  va.preparing = false;
  va.speechReady = false;
  va.mode = 'manual';
  va.rms = 0;
  if (!va.startedAt) va.startedAt = Date.now();
  if (!va.timerIv) va.timerIv = setInterval(updateVoiceArcTimerText, 500);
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
        markVoiceArcReady('web_asr');
      };
      rec.onresult = (event) => {
        if (!va.open || va.userEdited || va.paused) return;
        let finalSeg = '';
        let interimSeg = '';
        for (let i = event.resultIndex; i < event.results.length; i += 1) {
          const chunk = event.results[i]?.[0]?.transcript || '';
          if (event.results[i].isFinal) finalSeg += chunk;
          else interimSeg += chunk;
        }
        if (finalSeg) va.committedText = `${va.committedText} ${finalSeg}`.trim();
        const combined = `${va.committedText}${interimSeg ? ` ${interimSeg}` : ''}`.trim();
        const inp = document.getElementById('voiceArcInput');
        if (inp && combined) {
          inp.value = combined;
        }
        va.rms = Math.min(1, 0.25 + (interimSeg ? 0.55 : 0.2));
        updateVoiceArcTimerText();
      };
      rec.onerror = () => {
        if (!va.open || va.paused) return;
        if (!va.mediaRecorder) {
          enterVoiceArcManualMode('语音通道未授权，可直接键入或粘贴随记…');
        }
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
      markVoiceArcReady('web_asr');
    }).catch((err) => {
      logDebugError('startWebVoiceCapture.getUserMedia', err);
      if (!startedAny && va.open) {
        enterVoiceArcManualMode('未检测到可用麦克风权限，已切换为手动速记，可直接键入或粘贴…');
      }
    });
  } else if (!startedAny) {
    enterVoiceArcManualMode('当前浏览器暂不支持录音，已切换为手动速记，可直接键入或粘贴…');
  }
  updateVoiceArcTimerText();
}

function handleNativeSpeechEvent(ev) {
  if (!ev || typeof ev !== 'object') return;

  const cupV = state.cupidVoice;
  if (cupV.sessionId && ev.sessionId && ev.sessionId === cupV.sessionId) {
    if (ev.type === 'speech.ready') {
      cupV.mode = 'ios_native';
      triggerHaptic('voiceArm');
      markCupidVoiceReady();
      return;
    }
    if (ev.type === 'speech.level') {
      return;
    }
    if (ev.type === 'speech.partial') {
      if (!cupV.recording) return;
      const text = [ev.transcript || '', ev.volatileTail || ''].filter(Boolean).join('').trim();
      const inp = document.getElementById('cupidChatInput');
      if (inp && text) {
        const prefix = cupV.baseText ? `${cupV.baseText} ` : '';
        populateCupidInputFromDictation(inp, `${prefix}${text}`.trim());
      }
      return;
    }
    if (ev.type === 'speech.final') {
      cupV.nativeAudioUrl = ev.audioUrl || null;
      const finalTranscript = String(ev.transcript || '').trim();
      const inp = document.getElementById('cupidChatInput');
      if (inp && finalTranscript) {
        const prefix = cupV.baseText ? `${cupV.baseText} ` : '';
        populateCupidInputFromDictation(inp, `${prefix}${finalTranscript}`.trim());
      }
      if (typeof cupV.finalResolver === 'function') {
        const done = cupV.finalResolver;
        cupV.finalResolver = null;
        done(ev);
      }
      return;
    }
    if (ev.type === 'speech.error' || ev.type === 'audio.interrupted') {
      const fatalAudio = ev.type === 'audio.interrupted' || ev.fatal === true || ev.audioStopped === true;
      if (!fatalAudio && (cupV.recording || cupV.preparing)) {
        return;
      }
      setNativeIdleTimer(false);
      if (typeof cupV.finalResolver === 'function') {
        const done = cupV.finalResolver;
        cupV.finalResolver = null;
        done(null);
      }
      stopCupidVoiceDictation({ skipCancelBridge: true });
      return;
    }
  }

  const cv = state.capVoice;
  if (cv.sessionId && ev.sessionId && ev.sessionId === cv.sessionId) {
    if (ev.type === 'speech.ready') {
      if (!cv.preparing && !cv.recording) return;
      triggerHaptic('voiceArm');
      markCaptureVoiceReady('ios_native');
      return;
    }
    if (ev.type === 'speech.level') {
      if (!cv.recording) return;
      cv.rms = Math.max(0, Math.min(1, Number(ev.rms) || 0));
      return;
    }
    if (ev.type === 'speech.partial') {
      if (!cv.recording || state.captureTranscriptUserEdited) return;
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
      if (Number(ev.durationMs || 0) > 0) {
        cv.recordedDurationSec = Math.max(1, Math.round(Number(ev.durationMs) / 1000));
      }
      if (cv.nativeAudioUrl) {
        cv.hasDraft = true;
      }
      const finalTranscript = String(ev.transcript || '').trim();
      const ta = document.getElementById('capTextarea');
      if (ta && finalTranscript && !state.captureTranscriptUserEdited) {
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
      const fatalAudio = ev.type === 'audio.interrupted' || ev.fatal === true || ev.audioStopped === true;
      if (!fatalAudio && (cv.recording || cv.preparing)) {
        return;
      }
      setNativeIdleTimer(false);
      if (typeof cv.finalResolver === 'function') {
        const done = cv.finalResolver;
        cv.finalResolver = null;
        done(null);
      }
      stopCaptureVoice({ keepBlob: false, skipCancelBridge: true });
      syncCaptureVoiceUi(ev.message || '录音已中断，请重试或直接下方键入');
      return;
    }
  }

  const va = state.voiceArc;
  if (va.sessionId && ev.sessionId && ev.sessionId !== va.sessionId) return;

  if (ev.type === 'speech.ready') {
    if (!va.open) return;
    va.isIosNativeSession = true;
    triggerHaptic('voiceArm');
    markVoiceArcReady('ios_native');
    return;
  }
  if (ev.type === 'speech.level') {
    if (!va.open || va.submitting) return;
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
    const partial = String(ev.partialTranscript || '').trim();
    const inp = document.getElementById('voiceArcInput');
    if (inp && partial && !inp.value.trim()) {
      inp.value = partial;
    }
    const fatalAudio = ev.type === 'audio.interrupted' || ev.fatal === true || ev.audioStopped === true;
    if (!fatalAudio && va.open && va.isIosNativeSession) {
      return;
    }
    setNativeIdleTimer(false);
    va.isIosNativeSession = false;
    if (typeof va.finalResolver === 'function') {
      const done = va.finalResolver;
      va.finalResolver = null;
      done(null);
    }
    if (va.open) {
      enterVoiceArcManualMode(ev.message || '录音已中断，可直接编辑或键入随记…');
    }
  }
}

function openVoiceArc({ fromOrbHold = false } = {}) {
  const p = (state.scale === 'moments') ? null : currentPerson();
  const isSilver = Boolean(p && isSilverPerson(p));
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
  va.orbHoldActive = Boolean(fromOrbHold);
  va.openedAt = Date.now();
  va.preparing = true;
  va.speechReady = false;
  va.submitting = false;
  va.paused = false;
  va.pausedElapsedMs = 0;
  va.lockedHandsFree = false;
  va.userEdited = false;
  va.committedText = '';
  va.rms = 0;
  va.activeRoute = null;
  va.recordedChunks = [];
  va.recordedBlob = null;
  va.nativeAudioUrl = null;
  va.nativeDurationMs = 0;
  va.isIosNativeSession = false;
  va.finalResolver = null;
  va.sessionId = makeUuid();
  va.startedAt = 0;
  va.mode = 'preparing';

  const inp = document.getElementById('voiceArcInput');
  if (inp) {
    inp.value = '';
    inp.placeholder = '直接开口说即可，松手或点下方按钮后由 AI 自动转写分拣…';
  }
  const autoBtn = document.getElementById('btnRouteAuto');
  const curBtn = document.getElementById('btnRouteCurrent');
  const curLbl = document.getElementById('routeCurrentLabel');
  if (curBtn) {
    curBtn.hidden = !p;
    curBtn.classList.toggle('is-primary', isSilver);
  }
  if (autoBtn) {
    autoBtn.classList.toggle('is-primary', !isSilver);
  }
  if (curLbl && p) curLbl.textContent = isSilver ? `📌 锁定归入「${p.name}」` : `→ 默认此人（${p.name}）`;
  setVoiceArcRouteHighlight(isSilver ? 'current' : null);

  document.getElementById('voiceArcStage').classList.add('is-open');
  syncModalAriaState();
  syncNativeStatusBar();
  updateVoiceArcTimerText();

  if (isNativeIos() && hasNativeChannel('mwSpeech')) {
    va.isIosNativeSession = true;
    setNativeIdleTimer(true);
    const contextualStrings = state.people.map((x) => x.name).filter(Boolean).slice(0, 60);
    const started = startNativeSpeech({
      sessionId: va.sessionId,
      mode: 'capture',
      locale: 'zh-CN',
      contextualStrings,
      recordAudio: true,
      liveSpeechRecognition: false,
      maxDurationSec: 120,
      preferOnDevice: true,
    });
    if (!started) {
      va.isIosNativeSession = false;
      setNativeIdleTimer(false);
      enterVoiceArcManualMode('原生麦克风暂不可用，可直接键入或粘贴随记…');
    }
    updateVoiceArcTimerText();
  } else {
    startWebVoiceCapture();
  }
}

function closeVoiceArc({ clearDraft = true, skipCancelBridge = false } = {}) {
  const va = state.voiceArc;
  const prevSessionId = va.sessionId;
  const wasIosNative = va.mode === 'ios_native' || va.isIosNativeSession;

  va.open = false;
  va.orbHoldActive = false;
  va.openedAt = 0;
  va.preparing = false;
  va.speechReady = false;
  va.mode = 'idle';
  va.isIosNativeSession = false;
  va.submitting = false;
  va.paused = false;
  va.pausedElapsedMs = 0;
  va.lockedHandsFree = false;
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
  if (timerEl) timerEl.textContent = '正在准备麦克风…';

  document.getElementById('voiceArcStage')?.classList.remove('is-open');
  syncDockVoiceOrbRecordingClasses();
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
  va.orbHoldActive = false;
  if (va.timerIv) {
    clearInterval(va.timerIv);
    va.timerIv = null;
  }
  updateVoiceArcTimerText();
  triggerHaptic('voiceRelease');

  const btnAuto = document.getElementById('btnRouteAuto');
  const btnCur = document.getElementById('btnRouteCurrent');
  if (btnAuto) btnAuto.disabled = true;
  if (btnCur) btnCur.disabled = true;

  try {
    let audioBlob = null;
    let audioFilename = 'voice.m4a';
    const sessionId = va.sessionId;

    if ((va.mode === 'ios_native' || va.isIosNativeSession) && sessionId) {
      const waitFinal = new Promise((resolve) => {
        if (va.nativeAudioUrl) {
          resolve({ audioUrl: va.nativeAudioUrl });
          return;
        }
        const t = setTimeout(() => {
          va.finalResolver = null;
          resolve(null);
        }, 3000);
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
      updateVoiceArcTimerText();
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
      updateVoiceArcTimerText();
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
    ctx.devOtpCode = (ch?.devOtpCode && state.authCapabilities?.devQuickLoginEnabled) ? ch.devOtpCode : null;
    if (ctx.devOtpCode) {
      if (devText) devText.textContent = `测试环境验证码：${ctx.devOtpCode}`;
      if (devHint) devHint.hidden = false;
      if (inp) inp.value = ctx.devOtpCode;
      if (statusEl) statusEl.textContent = '已填入测试验证码，轻点下方按钮完成验证。';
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
  if (statusEl) statusEl.textContent = '正在核验安全验证码…';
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
      throw new Error('安全验证未完成，请重新发送验证码');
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

/* Privacy Consent Management Helpers */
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
  // Keep `ai_processing` managed exclusively by the unified AI switch above (`#settingsAiConsentMount`)
  const nonAiCatalog = PIPL_CONSENT_CATALOG.filter((spec) => spec.kind !== 'ai_processing');
  container.innerHTML = nonAiCatalog.map((spec) => {
    const rec = map.get(spec.kind);
    const granted = Boolean(rec && rec.granted && !rec.revokedAt);
    const tsStr = rec ? formatShortDate(rec.revokedAt || rec.grantedAt) : '';
    const statusLabel = rec ? (granted ? `已同意 · ${tsStr}` : `已撤回 · ${tsStr}`) : '尚未授权';
    const badgeCls = granted ? 'is-readonly-badge' : 'is-active';
    return `
      <div class="consent-row">
        <div style="min-width:0;flex:1;">
          <div style="font-size:13px;font-weight:600;">${escapeHtml(spec.title)}</div>
          <div style="font-size:11.5px;opacity:0.74;margin-top:2px;">${escapeHtml(spec.desc)}</div>
          <div style="font-size:11px;opacity:0.62;margin-top:2px;">${escapeHtml(statusLabel)}</div>
        </div>
        <button class="s-pill ${badgeCls}" data-consent-kind="${escapeHtml(spec.kind)}" data-consent-granted="${granted ? '1' : '0'}" type="button" aria-pressed="${granted ? 'true' : 'false'}">${granted ? '已同意' : '重新同意'}</button>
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
  const epoch = state.sessionEpoch;
  try {
    const resp = await apiJson('/me/consents');
    if (epoch !== state.sessionEpoch) return;
    state.consents = (resp && Array.isArray(resp.items)) ? resp.items : [];
    renderSettingsConsentsList(container, state.consents);
  } catch (err) {
    if (epoch !== state.sessionEpoch) return;
    container.innerHTML = `<div style="font-size:12px;opacity:0.72;">暂无法载入同意记录：${escapeHtml(err.message || '请稍后重试')}</div>`;
  }
}

function renderSettingsAiConsentBox(container, consentsContainer, aiConsent) {
  if (!container) return;
  const granted = Boolean(aiConsent && aiConsent.granted);
  const verLabel = aiConsent?.policyVersion || PIPL_POLICY_VERSION;
  const noTrain = aiConsent?.trainAiOptOut !== false;
  container.innerHTML = `
    <div class="settings-ai-consent-box ${granted ? '' : 'is-paused'}" id="settingsAiConsentBox">
      <div style="min-width:0;flex:1;">
        <div style="font-size:13.5px;font-weight:600;">${granted ? 'AI 陪伴与智能整理' : 'AI 陪伴与整理已暂停'}</div>
        <div style="font-size:11.5px;opacity:0.80;margin-top:3px;line-height:1.5;">
          ${granted
            ? `丘比特陪伴与智能整理仅在你主动使用时开启，${noTrain ? '默认永不用于任何 AI 模型训练' : '严格遵守隐私协议保护'}。`
            : '已暂停丘比特对话与智能整理；你的私人手帐仍可正常浏览与手动记录，随时可重新开启。'}
        </div>
      </div>
      <button class="s-pill ${granted ? 'is-active' : ''}" id="btnToggleAiConsent" type="button" aria-pressed="${granted ? 'true' : 'false'}">${granted ? '已开启' : '已暂停'}</button>
    </div>
  `;
  const toggleBtn = container.querySelector('#btnToggleAiConsent');
  if (toggleBtn) {
    toggleBtn.addEventListener('click', async () => {
      const nextGranted = !granted;
      toggleBtn.disabled = true;
      try {
        const updated = await apiJson('/me/ai-consent', {
          method: 'PUT',
          body: {
            granted: nextGranted,
            policyVersion: verLabel,
          },
        });
        state.aiConsent = updated;
        renderSettingsAiConsentBox(container, consentsContainer, updated);
        if (consentsContainer) loadAndRenderConsents(consentsContainer);
        if (document.getElementById('cupidFullscreen')?.classList.contains('is-open')) {
          renderCupidChat({ preserveScroll: true });
        }
        showToast(nextGranted ? '✓ 已开启 AI 陪伴与整理（永不用于模型训练）' : '已暂停 AI 处理，你的手帐仍安全保留');
      } catch (err) {
        toggleBtn.disabled = false;
        showToast(err.message || '更新 AI 处理授权失败');
      }
    });
  }
}

async function loadAndRenderAiConsent(container, consentsContainer = null) {
  if (!container) return;
  const epoch = state.sessionEpoch;
  try {
    const resp = await apiJson('/me/ai-consent');
    if (epoch !== state.sessionEpoch) return;
    state.aiConsent = resp || null;
    renderSettingsAiConsentBox(container, consentsContainer, state.aiConsent);
  } catch (err) {
    if (epoch !== state.sessionEpoch) return;
    logDebugError('loadAndRenderAiConsent', err);
    container.innerHTML = '';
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
  { value: 'Asia/Shanghai', label: '北京时间' },
  { value: 'Asia/Hong_Kong', label: '香港时间' },
  { value: 'Asia/Taipei', label: '台北时间' },
  { value: 'Asia/Singapore', label: '新加坡时间' },
  { value: 'Asia/Tokyo', label: '东京时间' },
  { value: 'Europe/London', label: '伦敦时间' },
  { value: 'America/New_York', label: '纽约时间' },
  { value: 'America/Los_Angeles', label: '洛杉矶时间' },
  { value: 'UTC', label: '标准世界时间' },
];

function renderExportHistoryList(container, items) {
  if (!container) return;
  if (!Array.isArray(items) || !items.length) {
    container.innerHTML = '<div style="font-size:11.5px;opacity:0.78;">暂未导出过手帐备份，需要时可随时打包保存。</div>';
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
    const sha = item.sha256Hex ? `校验码 ${String(item.sha256Hex).slice(0, 8)}…` : '';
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
  const epoch = state.sessionEpoch;
  try {
    const resp = await apiJson('/me/exports');
    if (epoch !== state.sessionEpoch) return;
    state.exportHistory = (resp && Array.isArray(resp.items)) ? resp.items : [];
    renderExportHistoryList(container, state.exportHistory);
  } catch (err) {
    if (epoch !== state.sessionEpoch) return;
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

/* Sheet 4: 设置与隐私安全 */
function openSettingsSheet() {
  if (state.playingVoiceId) {
    stopVoicePlayback({ resetProgress: false });
  }
  const body = document.getElementById('settingsSheetBody');
  const email = state.session?.email || '当前私密会话';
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

  const hasDemoInSettings = Boolean(state.authCapabilities?.devQuickLoginEnabled)
    && state.people.some((p) => p.isDemoSeed === true);

  body.innerHTML = `
    <div class="s-card">
      <div class="s-label"><span>光影与琉璃氛围</span><span>实时切换</span></div>
      <div class="s-pill-row">
        <button class="s-pill ${state.lighting === 'daylight' ? 'is-active' : ''}" data-set-light="daylight" type="button">晨光通透（浅色特调）</button>
        <button class="s-pill ${state.lighting === 'evening' ? 'is-active' : ''}" data-set-light="evening" type="button">暮色深琉璃</button>
      </div>
    </div>

    <div class="s-card">
      <div class="s-label"><span>隐私与账户安全</span><span>专属私密空间</span></div>
      <div style="font-size:12.5px;opacity:0.82;">已登录：${escapeHtml(email)}</div>
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;">
        <div>
          <div id="faceIdTitle" style="font-size:13.5px;font-weight:600;">${escapeHtml(nativeBio ? `${state.biometrics.labelCn || '面容 ID'} 锁屏保护` : '面容 ID 锁屏保护')}</div>
          <div id="faceIdDesc" style="font-size:11.5px;opacity:0.78;margin-top:2px;">${nativeBio ? '正在读取系统锁屏状态…' : '浏览器端暂不支持系统面容 ID 锁屏，请在心络 iOS 客户端中开启'}</div>
        </div>
        <button class="s-pill" id="btnToggleFaceId" type="button" ${nativeBio ? '' : 'disabled aria-disabled="true"'}>${nativeBio ? (state.biometrics.enabled ? '已开启' : '已关闭') : '仅 iOS 客户端可用'}</button>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:4px;">
        ${state.silverVaultUnlocked ? `<button class="s-pill is-active" id="btnSettingsLockSilver" type="button">🔒 立即锁定银箭档案夹</button>` : ''}
        ${hasDemoInSettings ? `<button class="s-pill" id="btnSettingsClearDemo" type="button">🧹 清空示范数据</button>` : ''}
        <button class="s-pill" id="btnSettingsLogout" type="button">退出当前账号</button>
      </div>
    </div>

    <div class="s-card">
      <div class="s-label"><span>手帐导出与备份</span><span>完整归你所有</span></div>
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;">
        <div>
          <div style="font-size:13px;font-weight:600;">打包导出全部私人手帐</div>
          <div style="font-size:11.5px;opacity:0.78;">需通过邮箱安全验证，包含全部手帐原文、相片、喜好忌口与提醒</div>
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
      <div class="settings-pref-row is-tz-row">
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
      <div class="s-label"><span>隐私与 AI 权限管理</span><span>可随时开关</span></div>
      <div id="settingsAiConsentMount"></div>
      <div id="settingsConsentsList" style="display:flex;flex-direction:column;gap:4px;">
        <div style="font-size:12px;opacity:0.78;">正在读取你的隐私同意记录…</div>
      </div>
    </div>

    <div class="s-card is-danger-card">
      <div class="s-label"><span>永久注销账号</span><span>不可恢复</span></div>
      <div style="font-size:12px;line-height:1.58;opacity:0.86;">注销账号将立即永久销毁你的专属加密密钥并清空全部手帐、相片、语音与聊天记录，无法找回。</div>
      <button class="s-btn-danger" id="btnDeleteAccount" type="button">永久注销账号并清空全部数据</button>
      <div class="delete-confirm-box" id="deleteAccountConfirmBox" hidden>
        <strong>确认永久注销账号？</strong>
        <span>点击下方按钮后将发送 6 位邮箱安全验证码核验身份，验证通过后立即彻底清空数据。</span>
        <div style="display:flex;gap:8px;margin-top:2px;">
          <button class="s-btn-danger" id="btnConfirmDeleteProceed" type="button" style="flex:1;">确认并发送验证码</button>
          <button class="s-pill" id="btnCancelDeleteProceed" type="button">暂不注销</button>
        </div>
      </div>
      <div id="deleteResultLine" style="font-size:11.5px;opacity:0.82;"></div>
    </div>

    <div class="s-card">
      <div class="s-label"><span>双层生命安全保护通道</span><span>随时守候</span></div>
      <div style="font-size:12px;line-height:1.62;opacity:0.82;">任何关系层级下，若识别到极端情绪或人身安全危机，立即固定提供 12356 / 400-161-9995 / 120 / 110 / 12338 求助通道与 12110 无声短信报警指引，永不诱导病态情感依赖。</div>
    </div>
  `;

  renderBiometricsSettingsRow(body);

  body.querySelectorAll('[data-set-light]').forEach((b) => b.addEventListener('click', () => {
    applyLightingTheme(b.dataset.setLight, { persistLocal: true, syncBackend: true });
    openSettingsSheet();
  }));
  body.querySelector('#btnSettingsLockSilver')?.addEventListener('click', () => {
    lockSilverVaultNow();
    openSettingsSheet();
  });
  body.querySelector('#btnSettingsClearDemo')?.addEventListener('click', clearDemoDataFromBackend);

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
      resetAllAccountState({ skipNativePurge: true });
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
  const consentsListEl = body.querySelector('#settingsConsentsList');
  loadAndRenderAiConsent(body.querySelector('#settingsAiConsentMount'), consentsListEl);
  loadAndRenderConsents(consentsListEl);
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
    title: '邮箱安全验证 · 导出全部手帐',
    description: '为保护你的私人手帐不被他人导出，打包前请输入邮箱收到的 6 位安全验证码。',
    confirmLabel: '验证并导出',
    danger: false,
  });
  if (!reauthToken) {
    if (statusEl) statusEl.textContent = '已取消数据导出';
    return;
  }
  if (statusEl) statusEl.textContent = '验证已通过，正在打包手帐备份…';
  try {
    const exp = await apiJson('/me/exports', {
      method: 'POST',
      headers: { 'X-Reauth-Token': reauthToken },
      body: { asyncMode: false },
    });
    let dlResp = null;
    if (exp.exportId && exp.downloadToken) {
      dlResp = await apiFetch(`/me/exports/${exp.exportId}/download`, {
        headers: { 'X-Export-Token': exp.downloadToken },
        timeoutMs: 60000,
      });
    }
    if ((!dlResp || !dlResp.ok) && exp.downloadPath) {
      const normalizedPath = String(exp.downloadPath).startsWith(`${API_BASE}/`)
        ? String(exp.downloadPath).slice(API_BASE.length)
        : String(exp.downloadPath);
      if (normalizedPath.startsWith('/')) {
        dlResp = await apiFetch(normalizedPath, { timeoutMs: 60000 });
      }
    }
    if (!dlResp || !dlResp.ok) {
      throw new Error(localizeApiError(`HTTP ${dlResp ? dlResp.status : 'network'}`, dlResp?.status || 0));
    }

    const blob = await dlResp.blob();
    const kbText = ` · ${Math.max(1, Math.round(blob.size / 1024))} KB`;
    const filename = `mindweave_export_${String(exp.exportId || 'archive').slice(0, 8)}.zip`;
    const shaShort = (exp.sha256Hex || '').slice(0, 16);

    if (isNativeIos() && hasNativeChannel('mwShare')) {
      if (statusEl) statusEl.textContent = `归档已就绪${kbText}，正在唤起系统分享保存…`;
      const base64Data = await blobToBase64(blob);
      const shareRes = await shareNativeFile({
        filename,
        mimeType: 'application/zip',
        base64Data,
        title: '心络 MindWeave 手帐完整备份包',
      });
      if (!shareRes || !shareRes.ok) {
        const reason = shareRes?.error || '系统分享面板调用失败';
        if (statusEl) statusEl.textContent = `导出包交付未成功：${reason}`;
        showToast(`分享保存未完成：${reason}`);
        return;
      }
      if (shareRes.completed) {
        triggerHaptic('success');
        if (statusEl) statusEl.textContent = `✓ 已通过系统分享保存${kbText}${shaShort ? ` · 校验码 ${shaShort}…` : ''}`;
        showToast('✓ 已通过系统分享保存完整手帐备份包');
      } else {
        if (statusEl) statusEl.textContent = `已关闭系统分享面板（未保存）${kbText}${shaShort ? ` · 校验码 ${shaShort}…` : ''}`;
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
      const revokeTimer = setTimeout(() => {
        state.objectUrlTimers.delete(revokeTimer);
        try { URL.revokeObjectURL(url); } catch (err) { logDebugError('piplExport.revokeUrl', err); }
        state.objectUrls.delete(url);
      }, 60000);
      state.objectUrlTimers.add(revokeTimer);
      if (statusEl) statusEl.textContent = `✓ 导出包已开始下载${kbText}${shaShort ? ` · 校验码 ${shaShort}…` : ''}`;
      showToast('✓ 已生成完整手帐备份包');
    }

    if (statusEl && exp.sha256Hex) {
      const copyBtn = document.createElement('button');
      copyBtn.type = 'button';
      copyBtn.className = 's-pill';
      copyBtn.style.marginLeft = '8px';
      copyBtn.textContent = '复制校验码';
      copyBtn.addEventListener('click', async () => {
        const res = await copyToClipboard(exp.sha256Hex, { localOnly: false });
        if (res?.ok) showToast('✓ 已复制备份包防篡改校验码');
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
    title: '最终安全验证 · 永久注销账号',
    description: '此操作不可恢复：验证通过后将立即永久销毁你的专属加密密钥并清空全部手帐数据。',
    confirmLabel: '确认永久注销',
    danger: true,
  });
  if (!reauthToken) {
    if (statusEl) statusEl.textContent = '已取消账号注销';
    return;
  }
  if (statusEl) statusEl.textContent = '正在永久清空数据并注销账号…';
  try {
    await apiJson('/me', {
      method: 'DELETE',
      headers: { 'X-Reauth-Token': reauthToken },
    });
    await purgeAllNativeData();
    resetAllAccountState({ skipNativePurge: true });
    openAuthGate();
    showToast('✓ 账号已永久注销，全部手帐数据已彻底清空');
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
   9. SPOTLIGHT ⌘K (UNIFIED PERSON + PINYIN + MEMORY SEARCH) & TICKET MODAL 2.0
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
  const curP = state.scale === 'moments' ? null : currentPerson();
  const box = document.getElementById('spotResults');
  if (!box) return;

  if (!curP && !state.people.length) {
    box.innerHTML = `
      <div class="spot-empty-state">
        <div>还没有建立人物手帐</div>
        <div class="spot-empty-sub">随口记下第一条朋友小事后，就能在这里随时按姓名或记忆检索。</div>
      </div>
    `;
    return;
  }
  const items = [];

  // Decision #3: Strictly exclude locked Silver Shield contacts from Spotlight to prevent shoulder-surfing leaks!
  const searchablePeople = state.people.filter((p) => !isSilverPerson(p) || state.silverVaultUnlocked);
  const orderedPeople = curP && searchablePeople.some((x) => x.id === curP.id)
    ? [curP, ...searchablePeople.filter((x) => x.id !== curP.id)]
    : [...searchablePeople];

  // 1. Direct person switch hits (supports Chinese + Pinyin initials e.g. "mz" -> 满子, "lz" -> 老周!)
  if (state.spotFilter === 'all') {
    orderedPeople.forEach((o) => {
      if (!q && o.id === curP?.id) return;
      const hay = `${o.name || ''} ${o.role || ''} ${o.roleTag || ''} ${o.shortMemo || ''} ${o.pinyinInitials || ''} ${o.pinyinFull || ''}`.toLowerCase();
      if (!ql || hay.includes(ql)) {
        if (!ql && items.length >= 4) return;
        const isSilverO = isSilverPerson(o);
        items.push({
          icon: isSilverO ? '🛡' : '👤',
          title: `切换至「${o.name}」`,
          sub: `${o.role} · ${o.records.length} 页手帐`,
          go: () => { closeSpotlight({ suppressReturnFocus: true }); selectPerson(o.id); },
        });
      }
    });
  }

  // 2. Scan ALL Reminders
  if (state.spotFilter === 'all' || state.spotFilter === 'reminder') {
    orderedPeople.forEach((person) => {
      const isSilverP = isSilverPerson(person);
      const veiledP = isSilverP && isSilverPersonVeiled(person);
      (person.care_days || []).forEach((cd) => {
        const hay = `${person.name || ''} ${person.pinyinInitials || ''} ${cd.title || ''} ${cd.date_label || ''} ${cd.lunar_label || ''} ${cd.eventDate || ''}`.toLowerCase();
        if (!ql || hay.includes(ql)) {
          items.push({
            icon: veiledP ? '🛡' : '🔔',
            title: veiledP ? `${person.name} · 银箭边界提醒（已收起）` : `${person.name} · ${cd.title}`,
            sub: veiledP
              ? '银箭边界留痕 · 轻触进入档案查看'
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

  // 3. Scan ALL Facts (喜好与忌口)
  if (state.spotFilter === 'all' || state.spotFilter === 'fact') {
    orderedPeople.forEach((person) => {
      const isSilverP = isSilverPerson(person);
      const factsVeiled = isSilverP && isSilverPersonVeiled(person);
      (person.facts || []).forEach((f) => {
        const hay = `${person.name || ''} ${person.pinyinInitials || ''} ${f.kind || ''} ${f.text || ''}`.toLowerCase();
        if (!ql || hay.includes(ql)) {
          items.push({
            icon: factsVeiled ? '🛡' : '✦',
            title: factsVeiled ? `${person.name} · 银箭边界记录（已收起）` : `${f.kind} · ${f.text}`,
            sub: factsVeiled ? '银箭边界留痕 · 轻触进入查看' : `${person.name} · 喜好与忌口`,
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

  // 4. Scan ALL Materials (indexing r.messages bubbles, r.location, and r.backText!)
  if (state.spotFilter !== 'fact' && state.spotFilter !== 'reminder') {
    orderedPeople.forEach((person) => {
      (person.records || []).forEach((r) => {
        const cat = r.type === 'shield-log' ? 'shield' : r.type;
        if (state.spotFilter !== 'all' && state.spotFilter !== cat) return;
        const msgList = Array.isArray(r.messages) ? r.messages : [];
        const messagesText = msgList.map((m) => `${m.from || m.sender || ''} ${m.text || ''}`).join(' ');
        const locText = String(r.location || r.ticketMeta?.location || r.scene_label || '').trim();
        const body = r.backText || r.caption || (r.segments && r.segments.join('')) || r.summary || r.text || '';
        const hay = `${person.name || ''} ${person.pinyinInitials || ''} ${r.card_title || ''} ${r.tag || ''} ${r.date || ''} ${locText} ${body} ${r.text || ''} ${r.summary || ''} ${messagesText}`.toLowerCase();
        if (!ql || hay.includes(ql)) {
          const veiled = isSilverRecordVeiled(person, r.id);
          const icon = veiled ? '🛡' : (r.type === 'voice' ? '🎙' : r.type === 'photo' ? '🖼' : r.type === 'chat' ? '💬' : r.type === 'shield-log' ? '🛡' : r.type === 'draft' ? '✎' : '✦');
          const prefix = person.id !== curP?.id ? `${person.name} · ` : '';
          const matchedMsg = ql && msgList.length
            ? msgList.find((m) => String(m.text || '').toLowerCase().includes(ql) || String(m.from || '').toLowerCase().includes(ql))
            : null;
          const backHit = Boolean(ql && r.type === 'photo' && r.backText && r.backText.toLowerCase().includes(ql));
          const frontHit = Boolean(ql && `${r.card_title || ''} ${r.tag || ''} ${locText}`.toLowerCase().includes(ql));
          const snippetPreview = matchedMsg
            ? `${matchedMsg.from || person.name}：${matchedMsg.text}`
            : (backHit ? r.backText : (locText && ql && locText.toLowerCase().includes(ql) ? `${locText} · ${body}` : body));
          items.push({
            icon,
            title: veiled
              ? `${person.name} · 边界留痕已收起（${r.date || ''}）`
              : `${prefix}${r.card_title || r.tag || r.date}`,
            sub: veiled
              ? '银箭边界留痕 · 轻触进入查看'
              : `${person.name} · ${r.date}${locText ? ` · ${locText}` : ''} · ${String(snippetPreview || '').slice(0, 56)}`,
            go: () => {
              if (!veiled && r.type === 'photo' && r.img) {
                closeSpotlight({ suppressReturnFocus: true });
                if (person.id !== state.personId || state.scale === 'moments') selectPerson(person.id);
                openTicketModalById(r.id);
                if (backHit && !frontHit) {
                  setTicketFlipped(true);
                }
                return;
              }
              if (matchedMsg) {
                state.expandedChatIds.add(r.id);
              }
              jumpToRecord(r.id, person.id);
            },
          });
        }
      });
    });
  }

  if (!items.length) {
    if (!q) {
      box.innerHTML = `
        <div class="spot-empty-state">
          <div>${state.spotFilter === 'all' ? '输入人名、拼音首字母、忌口或关键词检索' : '当前分类下暂无记录'}</div>
          <div class="spot-empty-sub">${state.spotFilter === 'all' ? '支持搜索好友姓名、拼音首字母、微信对话、喜好忌口与记挂日程。' : '可切换上方「全部」标签，或回到主页随手记一笔。'}</div>
        </div>
      `;
    } else {
      box.innerHTML = `<div class="spot-empty-state">未在人物档案中找到含「${escapeHtml(q)}」的记录</div>`;
    }
    return;
  }

  const visibleItems = items.slice(0, 60);
  const hintBarHtml = !q
    ? '<div class="spot-hint-bar">输入人名、拼音首字母、喜好忌口或对话关键词</div>'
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

function stopTicketVideoPlayback() {
  if (state.ticketVideoTimer) {
    clearInterval(state.ticketVideoTimer);
    state.ticketVideoTimer = null;
  }
  state.ticketVideoPlaying = false;
  state.ticketVideoElapsed = 0;
  const videoEl = document.getElementById('mwTicketVideo');
  if (videoEl) {
    try { videoEl.pause(); videoEl.currentTime = 0; } catch (_) {}
    videoEl.hidden = true;
  }
  const frontEl = document.getElementById('mwTicketFaceFront');
  const cardEl = document.getElementById('mwTicketCard3d');
  frontEl?.classList.remove('is-video-playing');
  cardEl?.classList.remove('is-video-playing');
  const rec = state.ticketPhotos[state.ticketIndex];
  const vidPill = document.getElementById('btnTicketVideoToggle');
  if (vidPill && rec) {
    const td = getPhotoTicketData(rec);
    if (td.mediaType === 'video_clip') {
      vidPill.textContent = `▶ ${td.duration || '00:08'}`;
      vidPill.setAttribute('aria-pressed', 'false');
    }
  }
}

function toggleTicketVideoPlayback(e = null) {
  if (e) {
    e.preventDefault();
    e.stopPropagation();
  }
  const rec = state.ticketPhotos[state.ticketIndex];
  if (!rec) return;
  const td = getPhotoTicketData(rec);
  if (td.mediaType !== 'video_clip') return;

  if (state.ticketVideoPlaying) {
    stopTicketVideoPlayback();
    return;
  }

  if (state.ticketFlipped) {
    setTicketFlipped(false);
  }
  state.ticketVideoPlaying = true;
  state.ticketVideoElapsed = 0;
  const frontEl = document.getElementById('mwTicketFaceFront');
  const cardEl = document.getElementById('mwTicketCard3d');
  const vidPill = document.getElementById('btnTicketVideoToggle');
  const videoEl = document.getElementById('mwTicketVideo');
  frontEl?.classList.add('is-video-playing');
  cardEl?.classList.add('is-video-playing');
  if (vidPill) vidPill.setAttribute('aria-pressed', 'true');

  const realVideoSrc = rec.videoUrl || (/\.(mp4|webm|mov)(\?|$)/i.test(String(rec.img || '')) ? rec.img : '');
  if (videoEl && realVideoSrc) {
    videoEl.src = sanitizeImageUrl(realVideoSrc);
    videoEl.hidden = false;
    videoEl.onended = () => stopTicketVideoPlayback();
    videoEl.play().catch((err) => {
      logDebugError('toggleTicketVideoPlayback.videoEl', err);
      videoEl.hidden = true;
    });
  }

  const totalSec = Math.max(3, parseSeedDurationSeconds(td.duration || '00:08'));
  const fmtMMSS = (s) => `00:${String(Math.max(0, Math.min(59, s))).padStart(2, '0')}`;
  if (vidPill) vidPill.textContent = `❚❚ 00:00 / ${fmtMMSS(totalSec)}`;

  state.ticketVideoTimer = setInterval(() => {
    if (!state.ticketVideoPlaying) {
      stopTicketVideoPlayback();
      return;
    }
    state.ticketVideoElapsed += 1;
    if (state.ticketVideoElapsed >= totalSec) {
      stopTicketVideoPlayback();
      return;
    }
    if (vidPill) {
      vidPill.textContent = `❚❚ ${fmtMMSS(state.ticketVideoElapsed)} / ${fmtMMSS(totalSec)}`;
    }
  }, 1000);
}

function setTicketFlipped(nextFlipped) {
  const card = document.getElementById('mwTicketCard3d');
  const hint = document.getElementById('mwTicketHint');
  const flipped = Boolean(nextFlipped);
  if (flipped && state.ticketVideoPlaying) {
    stopTicketVideoPlayback();
  }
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
  const titleInp = document.getElementById('mwTicketEditTitleInput');
  const taEl = document.getElementById('mwTicketEditTextarea');
  const editBtn = document.getElementById('btnTicketEditBack');
  state.ticketEditing = true;
  if (!state.ticketFlipped) setTicketFlipped(true);
  if (textEl) textEl.hidden = true;
  if (editorEl) editorEl.hidden = false;
  if (editBtn) editBtn.hidden = true;
  if (titleInp) {
    titleInp.value = td.title || '';
  }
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
  const titleInp = document.getElementById('mwTicketEditTitleInput');
  const taEl = document.getElementById('mwTicketEditTextarea');
  const saveBtn = document.getElementById('btnTicketEditSave');
  if (!p || !rec || !taEl) return;

  const td = getPhotoTicketData(rec);
  const nextTitle = (titleInp ? titleInp.value.trim() : '') || td.title || '生活留影';
  const nextText = taEl.value.trim();
  const prevTitle = rec.card_title;
  const prevBack = rec.backText;
  const prevCaption = rec.caption;
  const prevCardMeta = { ...(rec.cardMeta || {}) };
  const nextSource = rec.backSource || (rec.mediaType === 'video_clip' ? '短视频配文' : '随手拍配文');
  const nextCardMeta = {
    ...prevCardMeta,
    title: nextTitle,
    backText: nextText,
    back_text: nextText,
    backSource: nextSource,
  };

  state.ticketSaving = true;
  if (saveBtn) {
    saveBtn.disabled = true;
    saveBtn.textContent = '保存中…';
  }

  rec.card_title = nextTitle;
  rec.tag = nextTitle;
  rec.backText = nextText;
  rec.backSource = nextSource;
  rec.cardMeta = nextCardMeta;
  if (nextText) {
    rec.caption = nextText;
    rec.text = nextText;
  }

  try {
    if (state.session?.accessToken && UUID_RE.test(String(rec.id || ''))) {
      const patchBody = {
        title: nextTitle.slice(0, 120),
        cardMeta: nextCardMeta,
      };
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
    showToast('✓ 已保存票根标题与背面故事');
  } catch (err) {
    rec.card_title = prevTitle;
    rec.backText = prevBack;
    rec.caption = prevCaption;
    rec.cardMeta = prevCardMeta;
    showToast(err.message || '保存照片详情失败');
  } finally {
    state.ticketSaving = false;
    if (saveBtn) {
      saveBtn.disabled = false;
      saveBtn.textContent = '保存';
    }
  }
}

function withInstantTicketSwitch(fn) {
  const card = document.getElementById('mwTicketCard3d');
  if (card) card.classList.add('is-switching');
  fn();
  if (card) {
    void card.offsetWidth;
    requestAnimationFrame(() => card.classList.remove('is-switching'));
  }
}

function stepTicketModal(delta) {
  if (!state.ticketPhotos.length) return;
  stopTicketVideoPlayback();
  withInstantTicketSwitch(() => {
    state.ticketEditing = false;
    state.ticketFlipped = false;
    state.ticketIndex = (state.ticketIndex + delta + state.ticketPhotos.length) % state.ticketPhotos.length;
    renderTicketModal();
  });
}

function openTicketModalById(recId) {
  if (state.playingVoiceId) {
    stopVoicePlayback({ resetProgress: false });
  }
  const p = currentPerson();
  if (!p || isSilverPerson(p)) return;
  const photos = sortRecordsChronologically(p.records || []).filter((r) => r.type === 'photo' && r.img);
  if (!photos.length) return;
  closeArrowPopover();
  stopTicketVideoPlayback();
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
  stopTicketVideoPlayback();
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

  hydrateTicketElementOklab([modal, card], imgEl, rec.palette);

  const vidPill = document.getElementById('btnTicketVideoToggle');
  if (vidPill) {
    vidPill.hidden = td.mediaType !== 'video_clip';
    if (td.mediaType === 'video_clip' && !state.ticketVideoPlaying) {
      vidPill.textContent = `▶ ${td.duration || '00:08'}`;
      vidPill.setAttribute('aria-pressed', 'false');
    }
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
    editBtn.textContent = td.hasBack ? '✎ 编辑标题与背面' : '✎ 补记背面';
    editBtn.hidden = Boolean(state.ticketEditing);
  }

  const backTextEl = document.getElementById('mwTicketBackText');
  const backEditorEl = document.getElementById('mwTicketBackEditor');
  if (backTextEl) {
    backTextEl.hidden = Boolean(state.ticketEditing);
    backTextEl.classList.toggle('mw-ticket-back-empty', !td.hasBack);
    backTextEl.textContent = td.hasBack
      ? td.backText
      : '照片背面暂未落字，轻触右上角「补记背面」即可修改标题或写下这一刻的故事。';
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
            stopTicketVideoPlayback();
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
  if (track) {
    track.hidden = false;
    track.classList.add('is-active');
  }
  if (lbl) lbl.hidden = false;

  try {
    fill.style.width = '6%';
    lbl.textContent = '正在载入示范手帐清单…';
    const bundleResp = await fetch('/assets/v16/seed_bundle.json');
    const rawBundle = await bundleResp.json();
    const bundle = formatRelativeSeedBundleDates(rawBundle, new Date());
    const personas = bundle.personas || [];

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
      const shortMemo = stripMachinePrefixes(src.persona_description?.summary || src.cupid_context?.summary || src.vibe_line || '');
      const contextSub = stripMachinePrefixes(src.stage_cue || src.vibe_line || '');

      const personDto = await apiJson('/persons', {
        method: 'POST',
        body: {
          nameCn: src.name,
          roleTag: (src.role || '').split('·').pop().trim() || '朋友',
          contextSub: String(contextSub).slice(0, 120),
          shortMemo: String(shortMemo).slice(0, 240),
          traits: rawFacts.slice(0, 4).map((f) => String(f.text || '').slice(0, 180)).filter(Boolean),
          tier: isSrcSilver ? 'silver' : (src.tier || 'gold'),
          visualTokens: isSrcSilver
            ? { isDemoSeed: true, cupidPromptsCsv: prompts.join('|').slice(0, 240) }
            : {
                isDemoSeed: true,
                faceZone: heroPrint?.faceZone || 'center',
                deskFocus: heroPrint?.deskFocus || '54% 24%',
                phoneFocus: heroPrint?.phoneFocus || '54% 24%',
                cupidPromptsCsv: prompts.join('|').slice(0, 240),
              },
        },
      });
      seededEntries.push({ idx: i, src, isSrcSilver, rawFacts, pid: personDto.id, heroPrint });
    }

    const childTasks = [];
    const factTasks = [];
    const seededMatsByPerson = new Map();
    const trackSeededMat = (pid, matId, sourceCaptureId = null) => {
      if (!pid || !matId) return;
      let bucket = seededMatsByPerson.get(pid);
      if (!bucket) {
        bucket = { firstId: matId, byCaptureId: new Map() };
        seededMatsByPerson.set(pid, bucket);
      }
      if (!bucket.firstId) bucket.firstId = matId;
      if (sourceCaptureId) bucket.byCaptureId.set(String(sourceCaptureId), matId);
    };

    for (const entry of seededEntries) {
      const { idx: i, src, isSrcSilver, rawFacts, pid, heroPrint } = entry;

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
              isDemoSeed: true,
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

      for (const v of (src.voice_memos || [])) {
        const segs = Array.isArray(v.segments) && v.segments.length
          ? v.segments
          : String(v.transcript || '').split(/(?<=[。！？!?])\s*/).map((s) => s.trim()).filter(Boolean);
        const bodyTxt = String(v.transcript || segs.join('') || v.title || '语音速记').trim();
        const voiceIso = v._shiftedIso || parseRecordIsoDate({ date: v.date });
        childTasks.push(async () => {
          const created = await apiJson(`/persons/${pid}/materials`, {
            method: 'POST',
            body: {
              kind: 'voice',
              title: v.card_title || v.title || v.tag || '语音速记',
              body: bodyTxt,
              ...(voiceIso ? { happenedOn: voiceIso } : {}),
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
          });
          trackSeededMat(pid, created?.id, v.source_capture_id);
        });
      }

      for (const c of (src.chat_records || [])) {
        const msgs = (c.messages || []).slice(0, 24).map((m) => {
          const isMe = m.side === 'me' || m.sender === 'me' || m.sender === '我' || m.from === '我' || m.is_target === false;
          return {
            from: isMe ? '我' : (m.from || m.sender || src.name),
            sender: isMe ? 'me' : 'them',
            time: m.time || '',
            text: m.text,
          };
        });
        const chatIso = c._shiftedIso || parseRecordIsoDate({ date: c.date });
        childTasks.push(async () => {
          const created = await apiJson(`/persons/${pid}/materials`, {
            method: 'POST',
            body: {
              kind: 'chat',
              title: c.card_title || c.title || c.tag || '微信片段',
              body: c.distilled || c.summary || msgs.map((m) => `${m.from}：${m.text}`).join('\n') || '微信对话记录',
              snippet: (c.takeaway || c.summary || '').slice(0, 120),
              ...(chatIso ? { happenedOn: chatIso } : {}),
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
          });
          trackSeededMat(pid, created?.id, c.source_capture_id);
        });
      }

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
            const happenedOn = ph._shiftedIso
              || (tm && tm.year && tm.month && tm.day
                ? `${String(tm.year).padStart(4, '20')}-${String(tm.month).padStart(2, '0')}-${String(tm.day).padStart(2, '0')}`
                : parseRecordIsoDate({ date: ph.date }));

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
            const created = await apiJson(`/persons/${pid}/materials`, { method: 'POST', body: fd });
            trackSeededMat(pid, created?.id, ph.source_capture_id);
          });
        }
      }

      for (const sl of (src.shield_logs || [])) {
        const logText = sl.text || [sl.fact, sl.countermeasure ? `应对：${sl.countermeasure}` : ''].filter(Boolean).join('\n') || '边界留痕';
        const shieldIso = sl._shiftedIso || parseRecordIsoDate({ date: sl.date });
        childTasks.push(async () => {
          const created = await apiJson(`/persons/${pid}/materials`, {
            method: 'POST',
            body: {
              kind: 'note',
              title: sl.title || sl.tag || '边界留痕',
              body: logText,
              ...(shieldIso ? { happenedOn: shieldIso } : {}),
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
          });
          trackSeededMat(pid, created?.id, sl.source_capture_id);
        });
      }

      if (src.draft_slip) {
        const dr = src.draft_slip;
        const draftIso = dr._shiftedIso || parseRecordIsoDate({ date: dr.date });
        childTasks.push(async () => {
          const created = await apiJson(`/persons/${pid}/materials`, {
            method: 'POST',
            body: {
              kind: 'draft',
              title: dr.tag || '待核对日期',
              body: dr.text || '',
              ...(draftIso ? { happenedOn: draftIso } : {}),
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
          trackSeededMat(pid, created?.id, null);
        });
      }

      const firstCare = (src.care_days && src.care_days[0]) || null;
      if (firstCare && firstCare.title) {
        const soonDate = firstCare._shiftedOnceDate
          || new Date(Date.now() + 86400000 * (4 + i)).toISOString().slice(0, 10);
        childTasks.push(() => apiJson('/reminders', {
          method: 'POST',
          body: { personId: pid, title: firstCare.title, rule: 'once', onceDate: soonDate, leadDays: [1, 0] },
        }));
      }

      for (const f of rawFacts.slice(0, 4)) {
        const text = String(f.text || f.label || '').trim();
        if (!text) continue;
        const mapped = LABEL_TO_FACT_TYPE[f.kind]
          || TRAIT_KIND_TO_FACT_TYPE[String(f.kind || '').toLowerCase()]
          || { type: isSrcSilver ? 'taboo' : 'preference', polarity: isSrcSilver ? 'negative' : 'positive' };
        const srcCapId = f.source_capture_id || null;
        factTasks.push(() => {
          const bucket = seededMatsByPerson.get(pid);
          const linkedRecordId = (srcCapId && bucket?.byCaptureId?.get(String(srcCapId))) || bucket?.firstId || null;
          return apiJson(`/persons/${pid}/facts`, {
            method: 'POST',
            body: {
              type: mapped.type,
              polarity: mapped.polarity,
              content: text,
              ...(linkedRecordId ? { recordId: linkedRecordId } : {}),
            },
          });
        });
      }
    }

    let doneCount = 0;
    const totalTasks = Math.max(1, childTasks.length + factTasks.length);
    lbl.textContent = `正在并发加密写入 ${totalTasks} 项手帐与留影…`;
    const wrapTask = (fn) => async () => {
      await fn();
      doneCount += 1;
      const pct = Math.min(98, Math.round(24 + (doneCount / totalTasks) * 74));
      fill.style.width = `${pct}%`;
      if (doneCount % 6 === 0 || doneCount === totalTasks) {
        lbl.textContent = `正在并发加密写入手帐（${doneCount}/${totalTasks}）…`;
      }
    };
    await runWithConcurrency(childTasks.map(wrapTask), 5);
    await runWithConcurrency(factTasks.map(wrapTask), 5);

    fill.style.width = '100%';
    lbl.textContent = `✓ 全部 ${personas.length} 位示范人物已加密备妥，正在开启手帐…`;
    await refreshBootstrap({ keepPersonId: false });
    showToast(`✦ 已载入 ${personas.length} 位心络日常示范人物（随时可一键清空）`);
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

function clearAuthOtpResendCooldown() {
  if (state.otpCooldownTimer) {
    clearInterval(state.otpCooldownTimer);
    state.otpCooldownTimer = null;
  }
  state.otpCooldownUntil = 0;
}

function getAuthOtpCooldownRemainingSec() {
  if (!state.otpCooldownUntil) return 0;
  const rem = Math.ceil((state.otpCooldownUntil - Date.now()) / 1000);
  return rem > 0 ? rem : 0;
}

function isAuthOtpRowVisible() {
  const otpRow = document.getElementById('authOtpRow');
  return Boolean(otpRow && otpRow.style.display !== 'none' && !otpRow.hidden);
}

function syncAuthOtpCtaStates() {
  const emailVal = (document.getElementById('authEmailInput')?.value || '').trim();
  const otpVal = (document.getElementById('authOtpInput')?.value || '').trim();
  const consentChecked = Boolean(document.getElementById('authConsentCheckbox')?.checked ?? true);
  const otpVisible = isAuthOtpRowVisible();
  const remSec = getAuthOtpCooldownRemainingSec();
  const emailValid = Boolean(emailVal && /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(emailVal));
  const codeReady = /^\d{6}$/.test(otpVal);

  const reqBtns = [
    document.getElementById('btnRequestOtp'),
    document.getElementById('btnAuthRequestOtp'),
    document.getElementById('btnAuthOtpResend'),
  ].filter(Boolean);
  reqBtns.forEach((b) => {
    const cooling = otpVisible && remSec > 0;
    b.disabled = Boolean(state.otpRequesting || cooling);
    b.classList.toggle('is-ready', Boolean(emailValid && consentChecked && !cooling && !state.otpRequesting));
  });

  const verifyBtns = [
    document.getElementById('btnVerifyOtp'),
    document.getElementById('btnAuthVerifyOtp'),
  ].filter(Boolean);
  verifyBtns.forEach((vb) => {
    vb.disabled = Boolean(state.otpVerifying || (otpVisible && !codeReady));
    vb.classList.toggle('is-ready', Boolean(codeReady && consentChecked && !state.otpVerifying));
  });
}

function syncAuthOtpRequestBtnUi(otpRowVisible) {
  const reqBtn = document.getElementById('btnRequestOtp');
  const resendAlias = document.getElementById('btnAuthOtpResend');
  const remSec = getAuthOtpCooldownRemainingSec();
  if (reqBtn) {
    if (otpRowVisible) {
      reqBtn.textContent = remSec > 0 ? `重新发送 (${remSec}s)` : '重新发送';
      reqBtn.classList.remove('s-btn-primary');
      reqBtn.classList.add('s-btn-ghost', 'is-secondary');
    } else {
      reqBtn.textContent = '发送验证码';
      reqBtn.classList.remove('s-btn-ghost');
      reqBtn.classList.add('s-btn-primary');
      const caps = state.authCapabilities || {};
      const hasPrimaryAbove = Boolean(
        caps.devQuickLoginEnabled
        || (caps.appleSignInEnabled && isNativeIos() && hasNativeChannel('mwAuth')),
      );
      reqBtn.classList.toggle('is-secondary', hasPrimaryAbove);
    }
  }
  if (resendAlias) {
    resendAlias.textContent = remSec > 0 ? `重新发送 (${remSec}s)` : '重新发送';
  }
  syncAuthOtpCtaStates();
}

function startAuthOtpResendCooldown(seconds = 60) {
  clearAuthOtpResendCooldown();
  state.otpCooldownUntil = Date.now() + Math.max(1, Number(seconds) || 60) * 1000;
  syncAuthOtpRequestBtnUi(true);
  state.otpCooldownTimer = setInterval(() => {
    const rem = getAuthOtpCooldownRemainingSec();
    if (rem <= 0) {
      clearAuthOtpResendCooldown();
      syncAuthOtpRequestBtnUi(isAuthOtpRowVisible());
      return;
    }
    syncAuthOtpRequestBtnUi(isAuthOtpRowVisible());
  }, 1000);
}

function resetAuthGateUi() {
  clearAuthOtpResendCooldown();
  state.otpChallenge = null;
  state.otpRequesting = false;
  state.otpVerifying = false;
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
  syncAuthOtpRequestBtnUi(false);
  if (hint) hint.textContent = '';
  if (consentBox) consentBox.classList.remove('is-error');
  if (consentCheck) consentCheck.checked = false;
  if (briefEl) briefEl.hidden = true;
  if (briefBtn) {
    briefBtn.setAttribute('aria-expanded', 'false');
    briefBtn.textContent = '查看隐私要点 ▾';
  }
  syncAuthOtpCtaStates();
}

function resetAllAccountState({ skipNativePurge = false } = {}) {
  bumpSessionEpoch();
  clearAuthOtpResendCooldown();
  abortCupidStream('logout');
  saveSession(null);
  clearAccountStorage(
    typeof localStorage !== 'undefined' ? localStorage : null,
    (key, err) => logDebugError(`reset.remove:${key}`, err),
  );
  try { localStorage.removeItem(STORAGE_SILVER_PIN_KEY); } catch (err) { logDebugError('reset.removeSilverPin', err); }
  clearAccountCaches([
    typeof signedUrlCache !== 'undefined' ? signedUrlCache : null,
    typeof amTextureCache !== 'undefined' ? amTextureCache : null,
    typeof heroPhotoPromiseCache !== 'undefined' ? heroPhotoPromiseCache : null,
    typeof ticketOklabCache !== 'undefined' ? ticketOklabCache : null,
    typeof modalReturnFocusMap !== 'undefined' ? modalReturnFocusMap : null,
  ]);
  prevTopModalId = null;
  setOfflineState(false);
  state.people = [];
  state.personId = null;
  state.inboxItems = [];
  state.inboxCount = 0;
  state.scale = 'folio';
  state.heroCollapseMode = 'default';
  state.heroManualExpanded = false;
  state.folioFilter = 'all';
  state.seasonExpandedIds.clear();
  state.dirFilter = 'all';
  state.dirSearchQuery = '';
  state.dirInboxExpanded = false;
  state.inboxExpanded = false;
  state.showNewPersonForm = false;
  state.capMode = 'voice';
  state.capTargetMode = 'global';
  state.capTargetManualOverride = false;
  state.shieldGlobalOpen = false;
  clearSilverVaultAutoRelock();
  state.silverVaultUnlocked = false;
  state.silverPin = '';
  state.silverPinConfigured = false;
  state.silverChangePinMode = false;
  state.unveiledIds.clear();
  state.dossierRevealedIds.clear();
  state.consents = [];
  state.exportHistory = [];
  state.selectedRingId = null;
  state.cupidScope = 'person';
  state.globalCupidMessages = [];
  state.globalCupidAskedPrompts.clear();
  state.cupidMessages = {};
  state.cupidLoaded.clear();
  state.cupidAttachedIds.clear();
  state.cupidThinking = false;
  state.cupidTraceOpen = false;
  state.cupidTraceOpenByPerson.clear();
  state.cupidClearConfirmOpen = false;
  state.cupidPerspectiveOpen = false;
  state.cupidPerspectiveOpenByKey.clear();
  state.cupidCommentaryOpenByKey.clear();
  state.cupidEditingCardIds.clear();
  state.cupidAskedPromptsByPerson.clear();
  state.livingPagesByPerson.clear();
  state.livingPageLoadingIds.clear();
  state.livingPageEditOpen = false;
  state.sparks = [];
  state.sparksInterruptionBar = 0.55;
  state.sparksLoaded = false;
  state.circles = [];
  state.circlesLoaded = false;
  state.dirCirclesExpanded = false;
  state.dirCircleCreateOpen = false;
  state.dirActiveCircleId = null;
  state.dirCircleEditId = null;
  state.aiConsent = null;
  state.forgetModalState = null;
  state.dossierEditPersonOpen = false;
  state.dossierEditFactId = null;
  state.dossierDeletePersonConfirm = false;
  state.wheelEditReminderId = null;
  state.cardActionTarget = null;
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
  state.captureTranscriptUserEdited = false;
  state.capReminderDateManual = false;
  state.folioFactsExpandedByPerson.clear();
  state.expandedRecordIds.clear();
  state.expandedChatIds.clear();
  state.expandedInboxIds.clear();
  state.careRibbonExpanded = false;
  state.lastFadedFactByPerson.clear();
  state.inboxTierDraftById.clear();
  state.inboxRenameDraftById.clear();
  state.inboxRenameOpenIds.clear();
  state.inboxMergeOpenIds.clear();
  state.inboxRevealedIds.clear();
  stopCaptureVoice({ keepBlob: false, skipCancelBridge: false });
  stopCupidVoiceDictation();
  clearCapturePhotoBatch();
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
  if (!skipNativePurge) {
    purgeAllNativeData().catch((err) => logDebugError('reset.purgeNative', err));
  }
  state.lighting = 'daylight';
  document.documentElement.setAttribute('data-lighting', 'daylight');
  document.documentElement.setAttribute('data-tier', 'gold');
  document.documentElement.setAttribute('data-has-photo', 'false');
  document.documentElement.classList.remove('is-scrolled', 'mw-ticket-open', 'is-hero-collapsed', 'is-hero-expanded');
  closeArrowPopover();
  closeAllSheets({ suppressReturnFocus: true });
  closeCupid();
  closeVoiceArc({ clearDraft: true, skipCancelBridge: false });
  closeSpotlight({ suppressReturnFocus: true });
  closeTicketModal();
  closeLightbox();
  closeCrisisModal();
  closeStepUpModal(null);
  closeForgetModal();
  closeConfirmModal(false);
  closeSilverPinModal(false);
  closePolicyModal();
  renderDirectoryBadge();
  // Wipe all text & file inputs to prevent cross-account draft / photo leakage (MW-080)
  document.querySelectorAll('input[type="file"]').forEach((inp) => {
    try { inp.value = ''; } catch (err) { logDebugError('reset.clearFileInput', err); }
  });
  const capPhotoName = document.getElementById('capPhotoName');
  if (capPhotoName) capPhotoName.textContent = '支持一次多选至多 9 张生活相片（自动抹除拍摄位置隐私）';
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

const POLICY_DOCUMENTS = {
  privacy: {
    title: '《心络隐私政策》',
    sections: [
      {
        heading: '1. 你的记忆只属于你',
        body: '你在心络中写下的朋友手帐、语音转写、生活相片与银箭边界记录，均保存在你专属的加密私人空间中。他人无法查看，平台也不会向第三方出售或共享你的个人记录。',
      },
      {
        heading: '2. AI 陪伴零训练承诺',
        body: '丘比特仅在你主动发起对话或整理随记时读取与当前问题相关的手帐片段，永不将你的私人手帐与对话内容用于任何通用大模型训练。你可随时在「设置」中一键暂停 AI 陪伴与整理。',
      },
      {
        heading: '3. 随时带走或彻底清空',
        body: '你可以随时在「设置」中管理隐私授权、通过邮箱安全验证打包导出完整手帐备份包、使用「彻底遗忘」抹除指定话题，或永久注销账号并清空全部数据。',
      },
    ],
  },
  terms: {
    title: '《心络用户协议》',
    sections: [
      {
        heading: '1. 服务定位',
        body: '心络（MindWeave）是一款面向个人的关系手帐与轻盈 AI 伴侣工具，帮助你珍藏重要朋友的相处细节，并在需要时维护健康的社交边界。',
      },
      {
        heading: '2. 边界与安全守则',
        body: '请勿将心络用于违法违规或侵害他人合法权益的用途。当你或身边的人面临情绪危机或人身安全风险时，AI 无法替代专业帮助，请第一时间拨打 12356 / 110 / 120 等 24 小时专业援助热线。',
      },
      {
        heading: '3. 账号与数据控制权',
        body: '请妥善保管登录邮箱与边界隐私密码。你对你记录的全部原创手帐内容拥有完整权利，并可随时导出或彻底删除。',
      },
    ],
  },
};

function openPolicyModal(kind = 'privacy') {
  const modal = document.getElementById('mwPolicyModal');
  const titleEl = document.getElementById('mwPolicyTitle');
  const bodyEl = document.getElementById('mwPolicyBody');
  if (!modal || !bodyEl) return;
  const doc = POLICY_DOCUMENTS[kind] || POLICY_DOCUMENTS.privacy;
  if (titleEl) titleEl.textContent = doc.title;
  bodyEl.innerHTML = doc.sections
    .map((sec) => `<h3>${escapeHtml(sec.heading)}</h3><p>${escapeHtml(sec.body)}</p>`)
    .join('');
  modal.classList.add('is-open');
  modal.setAttribute('aria-hidden', 'false');
  syncModalAriaState();
  syncNativeStatusBar();
}

function closePolicyModal() {
  const modal = document.getElementById('mwPolicyModal');
  if (!modal) return;
  modal.classList.remove('is-open');
  modal.setAttribute('aria-hidden', 'true');
  syncModalAriaState();
  syncNativeStatusBar();
}

function isLocalDevHost() {
  try {
    const h = window.location?.hostname || '';
    return h === '127.0.0.1' || h === 'localhost' || h === '::1';
  } catch (_) {
    return false;
  }
}

function applyAuthCapabilitiesToUi() {
  const caps = state.authCapabilities || {
    devQuickLoginEnabled: false,
    emailOtpEnabled: true,
    appleSignInEnabled: false,
  };
  const showQuick = Boolean(caps.devQuickLoginEnabled);
  const showApple = Boolean(caps.appleSignInEnabled && isNativeIos() && hasNativeChannel('mwAuth'));
  const showEmail = caps.emailOtpEnabled !== false;

  const quickBtn = document.getElementById('btnQuickGuestLogin');
  const guestNote = document.getElementById('authGuestNote');
  const demoBtn = document.getElementById('btnLoadDemoPack');
  const seedTrack = document.getElementById('seedProgressTrack');
  const seedLabel = document.getElementById('seedProgressLabel');
  const appleBtn = document.getElementById('btnAppleSignIn');
  const divider = document.getElementById('authDivider');
  const otpForm = document.getElementById('authOtpForm');
  const reqBtn = document.getElementById('btnRequestOtp');

  if (quickBtn) quickBtn.hidden = !showQuick;
  if (guestNote) guestNote.hidden = !showQuick;
  if (demoBtn) demoBtn.hidden = !showQuick;
  if (seedTrack && !state.seeding) seedTrack.hidden = !showQuick;
  if (seedLabel && !state.seeding) seedLabel.hidden = !showQuick;
  if (appleBtn) appleBtn.hidden = !showApple;
  if (otpForm) otpForm.hidden = !showEmail;
  if (divider) divider.hidden = !((showQuick || showApple) && showEmail);
  if (reqBtn && !isAuthOtpRowVisible()) {
    reqBtn.classList.toggle('is-secondary', showQuick || showApple);
  }
  syncAuthOtpCtaStates();
}

async function loadAuthCapabilities() {
  const epoch = state.sessionEpoch;
  try {
    const resp = await apiFetch('/auth/capabilities', { method: 'GET', timeoutMs: 5000, skipClearOffline: true }, false);
    if (epoch !== state.sessionEpoch) return state.authCapabilities;
    if (resp.ok) {
      const data = await resp.json().catch(() => null);
      if (data && typeof data === 'object') {
        state.authCapabilities = {
          loaded: true,
          devQuickLoginEnabled: Boolean(data.devQuickLoginEnabled ?? data.dev_quick_login_enabled),
          emailOtpEnabled: data.emailOtpEnabled !== false && data.email_otp_enabled !== false,
          appleSignInEnabled: Boolean(data.appleSignInEnabled ?? data.apple_sign_in_enabled),
        };
        applyAuthCapabilitiesToUi();
        return state.authCapabilities;
      }
    }
  } catch (err) {
    logDebugError('loadAuthCapabilities', err);
  }
  if (epoch !== state.sessionEpoch) return state.authCapabilities;
  if (state.authCapabilities?.loaded) {
    applyAuthCapabilitiesToUi();
    return state.authCapabilities;
  }
  // Graceful fallback for older servers without `/v1/auth/capabilities`:
  // only expose quick local try on localhost/127.0.0.1, NEVER trap remote prod users!
  state.authCapabilities = {
    loaded: true,
    devQuickLoginEnabled: isLocalDevHost(),
    emailOtpEnabled: true,
    appleSignInEnabled: false,
  };
  applyAuthCapabilitiesToUi();
  return state.authCapabilities;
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
  if (hint) hint.textContent = '请先勾选同意《隐私政策》与《用户协议》后再继续';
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
  const gateEl = document.getElementById('authGateOverlay');
  const alreadyOpen = Boolean(gateEl?.classList.contains('is-open'));
  if (!alreadyOpen) {
    resetAuthGateUi();
  }
  applyAuthCapabilitiesToUi();
  if (gateEl) gateEl.classList.add('is-open');
  syncModalAriaState();
  syncNativeStatusBar();
  loadAuthCapabilities().catch((err) => logDebugError('openAuthGate.capabilities', err));
}
function closeAuthGate() {
  document.getElementById('authGateOverlay').classList.remove('is-open');
  closePolicyModal();
  resetAuthGateUi();
  resetSeedProgressUi();
  syncModalAriaState();
  syncNativeStatusBar();
  flushDeferredNativeIntents();
}

async function handleAppleSignIn() {
  if (!ensureAuthConsentChecked()) return;
  const btn = document.getElementById('btnAppleSignIn');
  const hint = document.getElementById('authHint');
  if (btn) btn.disabled = true;
  if (hint) hint.textContent = '正在通过 Apple 账号安全登录…';
  try {
    const nativeRes = await signInWithApple();
    if (!nativeRes || !nativeRes.ok || !nativeRes.identityToken) {
      if (hint) hint.textContent = nativeRes?.cancelled ? '已取消 Apple 登录' : (nativeRes?.error || '暂无法拉起 Apple 登录，请使用邮箱验证码登录');
      return;
    }
    const displayEmail = String(nativeRes.displayEmail || nativeRes.email || '').trim();
    const applePayload = {
      identityToken: nativeRes.identityToken,
    };
    if (nativeRes.authorizationCode) {
      applePayload.authorizationCode = nativeRes.authorizationCode;
    }
    if (displayEmail) {
      applePayload.displayEmail = displayEmail;
    }
    const verified = await apiJson('/auth/apple', {
      method: 'POST',
      body: applePayload,
    });
    saveSession({
      userId: verified.userId,
      email: verified.email || displayEmail || 'Apple 账号',
      accessToken: verified.accessToken,
      refreshToken: verified.refreshToken,
    });
    await recordInitialAuthConsents();
    await refreshBootstrap({ keepPersonId: false });
    closeAuthGate();
  } catch (err) {
    if (hint) hint.textContent = err.message || 'Apple 登录失败，请稍后重试';
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function handleQuickGuestLogin() {
  if (!ensureAuthConsentChecked()) return;
  const btn = document.getElementById('btnQuickGuestLogin');
  const hint = document.getElementById('authHint');
  if (btn) btn.disabled = true;
  if (hint) hint.textContent = '正在为你准备私人手帐空间…';
  try {
    const email = getOrCreateGuestEmail();
    const ch = await apiJson('/auth/email/otp:request', {
      method: 'POST',
      body: { email, purpose: 'login' },
    });
    if (!ch || !ch.devOtpCode) {
      // NEVER trap real production users in a fake `@mindweave.app` email OTP challenge!
      state.authCapabilities = { ...state.authCapabilities, devQuickLoginEnabled: false };
      applyAuthCapabilitiesToUi();
      if (hint) hint.textContent = '当前环境已关闭一键体验，请使用下方真实邮箱验证码登录';
      document.getElementById('authEmailInput')?.focus();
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
    if (hint) hint.textContent = err.message || '登录稍忙，请重试';
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function handleManualRequestOtp() {
  if (!ensureAuthConsentChecked()) return;
  if (state.otpRequesting) return;
  const otpVisible = isAuthOtpRowVisible();
  const remCooldown = getAuthOtpCooldownRemainingSec();
  if (otpVisible && remCooldown > 0) {
    const hint = document.getElementById('authHint');
    if (hint) hint.textContent = `验证码已发出，请 ${remCooldown} 秒后再重新发送`;
    return;
  }
  const email = (document.getElementById('authEmailInput').value || '').trim().toLowerCase();
  const hint = document.getElementById('authHint');
  if (!email || !email.includes('@')) {
    hint.textContent = '请输入有效邮箱地址';
    return;
  }
  state.otpRequesting = true;
  syncAuthOtpCtaStates();
  hint.textContent = '正在发送验证码…';
  try {
    const ch = await apiJson('/auth/email/otp:request', {
      method: 'POST',
      body: { email, purpose: 'login' },
    });
    state.otpChallenge = { challengeId: ch.challengeId, email };
    document.getElementById('authOtpRow').style.display = 'flex';
    startAuthOtpResendCooldown(60);
    if (ch.devOtpCode && state.authCapabilities?.devQuickLoginEnabled) {
      document.getElementById('authOtpInput').value = ch.devOtpCode;
      hint.textContent = '测试验证码已自动填入，轻点登录即可';
    } else {
      hint.textContent = '验证码已发送，请查收邮箱并输入 6 位验证码';
      document.getElementById('authOtpInput').focus();
    }
    syncAuthOtpCtaStates();
  } catch (err) {
    hint.textContent = err.message || '发送失败';
  } finally {
    state.otpRequesting = false;
    syncAuthOtpCtaStates();
  }
}

async function handleManualVerifyOtp(e) {
  if (e && typeof e.preventDefault === 'function') e.preventDefault();
  if (state.otpVerifying) return;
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
    clearAuthOtpResendCooldown();
    state.otpChallenge = null;
    if (otpInput) otpInput.value = '';
    if (otpRow) otpRow.style.display = 'none';
    syncAuthOtpRequestBtnUi(false);
    if (hint) hint.textContent = '邮箱地址已修改，旧验证码已作废，请重新点击「发送验证码」';
    return;
  }
  if (!state.otpChallenge || !code) {
    await handleManualRequestOtp();
    return;
  }
  if (!ensureAuthConsentChecked()) return;
  state.otpVerifying = true;
  syncAuthOtpCtaStates();
  hint.textContent = '正在核验并开启你的手帐…';
  try {
    const verified = await apiJson('/auth/email/otp:verify', {
      method: 'POST',
      body: { challengeId: state.otpChallenge.challengeId, email: currentEmail, code },
    });
    clearAuthOtpResendCooldown();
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
  } finally {
    state.otpVerifying = false;
    syncAuthOtpCtaStates();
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

  onNativeEvent('biometrics.passcodeFallback', (ev) => {
    resetAllAccountState();
    openAuthGate();
    showToast(ev?.notice || '设备密码已关闭，请重新验证身份');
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

  // MW-114 & Decision #3: Hibernate orb animation, stop audio & auto-relock Silver Stealth Vault on app/tab hide
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      if (state.playingVoiceId) {
        stopVoicePlayback({ resetProgress: false });
      }
      if (state.silverVaultUnlocked) {
        lockSilverVaultNow({ silent: true });
      }
    }
    syncOrbAnimationLifecycle({ paintStatic: true });
  });
  ['pointerdown', 'keydown'].forEach((evName) => {
    document.addEventListener(evName, () => {
      if (state.silverVaultUnlocked) armSilverVaultAutoRelock();
    }, { passive: true });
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

  // Auth Gate, Apple Sign-In, Policy Modals & PIPL Consent + IME guards (MW-096 & Part II #5/#7)
  document.getElementById('btnQuickGuestLogin')?.addEventListener('click', handleQuickGuestLogin);
  document.getElementById('btnAppleSignIn')?.addEventListener('click', handleAppleSignIn);
  document.getElementById('btnRequestOtp')?.addEventListener('click', handleManualRequestOtp);
  document.getElementById('btnAuthRequestOtp')?.addEventListener('click', handleManualRequestOtp);
  document.getElementById('btnAuthOtpResend')?.addEventListener('click', handleManualRequestOtp);
  document.getElementById('btnAuthVerifyOtp')?.addEventListener('click', handleManualVerifyOtp);
  document.getElementById('authOtpForm')?.addEventListener('submit', handleManualVerifyOtp);
  document.querySelectorAll('[data-open-policy]').forEach((btn) => {
    btn.addEventListener('click', (e) => {
      e.preventDefault();
      e.stopPropagation();
      openPolicyModal(btn.dataset.openPolicy || 'privacy');
    });
  });
  document.getElementById('btnPolicyModalClose')?.addEventListener('click', closePolicyModal);
  document.getElementById('btnPolicyModalOk')?.addEventListener('click', closePolicyModal);
  document.getElementById('mwPolicyModal')?.addEventListener('click', (e) => {
    if (e.target === e.currentTarget) closePolicyModal();
  });
  const authEmailEl = document.getElementById('authEmailInput');
  const authOtpEl = document.getElementById('authOtpInput');
  attachImeEnterGuard(authEmailEl);
  attachImeEnterGuard(authOtpEl, (e) => {
    e.preventDefault();
    handleManualVerifyOtp(e);
  });
  attachImeEnterGuard(document.getElementById('stepUpOtpInput'));
  if (authEmailEl) {
    authEmailEl.addEventListener('input', () => {
      syncAuthOtpCtaStates();
      if (!state.otpChallenge) return;
      const cur = (authEmailEl.value || '').trim().toLowerCase();
      if (cur !== state.otpChallenge.email) {
        clearAuthOtpResendCooldown();
        state.otpChallenge = null;
        const otpRow = document.getElementById('authOtpRow');
        const hint = document.getElementById('authHint');
        if (authOtpEl) authOtpEl.value = '';
        if (otpRow) otpRow.style.display = 'none';
        syncAuthOtpRequestBtnUi(false);
        if (hint) hint.textContent = '邮箱已更改，请重新点击「发送验证码」';
      }
    });
  }
  if (authOtpEl) {
    authOtpEl.addEventListener('input', () => {
      syncAuthOtpCtaStates();
    });
  }
  const consentCb = document.getElementById('authConsentCheckbox');
  if (consentCb) {
    consentCb.addEventListener('change', () => {
      if (consentCb.checked) {
        document.getElementById('authConsentBox')?.classList.remove('is-error');
      }
      syncAuthOtpCtaStates();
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
      toggleBriefBtn.textContent = nextOpen ? '收起隐私要点 ▴' : '查看隐私要点 ▾';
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

  // Reusable In-App True Cryptographic Forget Modal (Organ-2 — dry-run preview + permanent scrub)
  const forgetForm = document.getElementById('mwForgetForm');
  const forgetTopicEl = document.getElementById('mwForgetTopicInput');
  attachImeEnterGuard(forgetTopicEl);
  const resetForgetPreviewUi = () => {
    const previewBtn = document.getElementById('btnForgetPreview');
    const execBtn = document.getElementById('btnForgetExecute');
    const previewBox = document.getElementById('mwForgetPreviewBox');
    if (previewBtn) previewBtn.hidden = false;
    if (execBtn) execBtn.hidden = true;
    if (previewBox) previewBox.hidden = true;
  };
  forgetTopicEl?.addEventListener('input', resetForgetPreviewUi);
  document.getElementById('mwForgetDeleteChatCheck')?.addEventListener('change', resetForgetPreviewUi);
  forgetForm?.addEventListener('submit', (e) => {
    e.preventDefault();
    runForgetWorkflow({ dryRun: true });
  });
  document.getElementById('btnForgetExecute')?.addEventListener('click', () => {
    runForgetWorkflow({ dryRun: false });
  });
  document.getElementById('btnForgetCancel')?.addEventListener('click', closeForgetModal);
  document.getElementById('btnForgetModalClose')?.addEventListener('click', closeForgetModal);
  document.getElementById('mwForgetModal')?.addEventListener('click', (e) => {
    if (e.target === e.currentTarget) closeForgetModal();
  });

  // Reusable Silver Vault 4–6 Digit PIN Setup & Verification Modal (Part II #30)
  const pinForm = document.getElementById('mwPinModalForm');
  const pinInputEl = document.getElementById('mwPinModalInput');
  attachImeEnterGuard(pinInputEl);
  pinForm?.addEventListener('submit', (e) => {
    e.preventDefault();
    const val = (pinInputEl?.value || '').trim();
    const st = document.getElementById('mwPinModalStatus');
    const modalMode = state.pinModalState?.mode || (state.silverPinConfigured ? 'verify' : 'setup');
    const shouldUnlock = state.pinModalState ? state.pinModalState.unlockOnSuccess !== false : true;
    if (modalMode === 'setup' || !state.silverPinConfigured) {
      if (!persistConfiguredSilverPin(val)) {
        if (st) st.textContent = '请输入 4 至 6 位纯数字作为银箭独立保护密码';
        return;
      }
      if (shouldUnlock) {
        markSilverVaultUnlocked();
      }
      triggerHaptic('selection');
      closeSilverPinModal(true);
      return;
    }
    if (val === state.silverPin) {
      if (shouldUnlock) {
        markSilverVaultUnlocked();
      }
      triggerHaptic('selection');
      closeSilverPinModal(true);
    } else if (st) {
      st.textContent = '密码不正确，请核对后重试';
    }
  });
  document.getElementById('btnPinModalCancel')?.addEventListener('click', () => closeSilverPinModal(false));
  document.getElementById('mwPinModal')?.addEventListener('click', (e) => {
    if (e.target === e.currentTarget) closeSilverPinModal(false);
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

  // Empty welcome actions (Stream-First primary quick capture + optional demo pack)
  document.getElementById('btnWelcomeQuickCapture')?.addEventListener('click', () => {
    openCaptureSheet('voice', { forceGlobal: true });
  });
  document.getElementById('btnLoadDemoPack')?.addEventListener('click', seedDemoPackIntoBackend);
  document.getElementById('btnWelcomeCreateFirst')?.addEventListener('click', () => openDirectorySheet(true));

  // Direct hero photo upload input & Silver documentary evidence file input
  document.getElementById('dossierBgUploadInput')?.addEventListener('change', (e) => {
    const f = e.target.files && e.target.files[0];
    if (f) uploadDirectHeroPhoto(currentPerson(), f);
    e.target.value = '';
  });
  document.getElementById('silverEvidenceFileInput')?.addEventListener('change', async (e) => {
    const files = e.target.files;
    if (files && files.length) {
      await uploadSilverEvidenceFiles(currentPerson(), files);
    }
    e.target.value = '';
  });

  // Top bar & Hero Expand/Collapse Toggle
  document.getElementById('btnOpenSettings').addEventListener('click', openSettingsSheet);
  document.getElementById('btnOpenSpotlight').addEventListener('click', () => {
    if (state.playingVoiceId) stopVoicePlayback({ resetProgress: false });
    openSpotlight();
  });
  document.getElementById('btnHeroExpandToggle')?.addEventListener('click', () => {
    state.heroManualExpanded = !state.heroManualExpanded;
    if (state.heroManualExpanded) state.heroCollapseMode = 'expanded';
    else state.heroCollapseMode = 'default';
    syncHeroCollapseClasses();
  });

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

  // Masthead, Care Ribbon expand-on-truncation & Binary Time Scales (纸页 | 拾光)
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
  const scaleTabs = [...document.querySelectorAll('.scale-tab')].filter((t) => !t.hidden && t.dataset.scale !== 'rings');
  scaleTabs.forEach((t, idx) => {
    t.addEventListener('click', () => {
      setScale(t.dataset.scale);
    });
    t.addEventListener('keydown', (e) => {
      if (isImeComposing(e)) return;
      if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') {
        e.preventDefault();
        const nextIdx = (idx + (e.key === 'ArrowRight' ? 1 : -1) + scaleTabs.length) % scaleTabs.length;
        const nextTab = scaleTabs[nextIdx];
        if (nextTab) {
          setScale(nextTab.dataset.scale);
          nextTab.focus();
        }
      }
    });
  });
  document.getElementById('btnScaleRightAction').addEventListener('click', async () => {
    const p = currentPerson();
    if (!p) return;
    if (isSilverPerson(p)) {
      if (state.scale !== 'folio') return;
      const anyOpen = state.shieldGlobalOpen || p.records.some((r) => state.unveiledIds.has(r.id));
      if (anyOpen) {
        lockSilverVaultNow();
      } else {
        const ok = await ensureSilverPinUnlocked();
        if (!ok) return;
        state.shieldGlobalOpen = true;
        renderFeed();
      }
    } else {
      openDossierSheet();
    }
  });

  // Hybrid Dock: 🌐 近况 Global Cross-Friend Moments Stream toggle
  document.getElementById('btnDockMoments')?.addEventListener('click', () => {
    if (state.scale === 'moments') {
      setScale('folio');
    } else {
      setScale('moments');
      scrollMainToTop(false);
    }
  });

  // Hybrid Dock Voice Orb (Part II #8 & UX-P1-03: Bulletproof iOS Press-and-Hold-to-Release + Slide-Left Cancel + Slide-Up Lock + Quick Tap)
  const voiceOrb = document.getElementById('dockVoiceOrb');
  let holdTimer = null;
  let didHold = false;
  let orbGestureActive = false;
  let activeOrbTouchId = null;
  let orbPressStartedAt = 0;
  let startX = 0;
  let startY = 0;
  const clearHold = () => { if (holdTimer) { clearTimeout(holdTimer); holdTimer = null; } };
  const resolveSlideRoute = (dx, dy) => {
    if (dx < -52 && Math.abs(dx) >= Math.abs(dy) * 0.75) return 'cancel';
    if (dy < -52 && Math.abs(dy) >= Math.abs(dx) * 0.75) return 'lock';
    if (dx > 52 && dx >= Math.abs(dy) * 0.75) return 'current';
    return null;
  };
  const updateOrbSlideCoordinates = (clientX, clientY) => {
    if (!orbGestureActive || !state.voiceArc.open) return;
    const dx = (clientX || 0) - startX;
    const dy = (clientY || 0) - startY;
    setVoiceArcRouteHighlight(resolveSlideRoute(dx, dy));
  };
  const onOrbWindowMove = (e) => {
    updateOrbSlideCoordinates(e.clientX, e.clientY);
  };
  const onOrbWindowTouchMove = (e) => {
    if (!orbGestureActive || activeOrbTouchId === null) return;
    const touch = Array.from(e.touches || []).find((t) => t.identifier === activeOrbTouchId);
    if (touch) {
      updateOrbSlideCoordinates(touch.clientX, touch.clientY);
    }
  };
  const finishOrbHoldRelease = () => {
    if (!orbGestureActive) return;
    orbGestureActive = false;
    activeOrbTouchId = null;
    window.removeEventListener('pointermove', onOrbWindowMove);
    window.removeEventListener('pointerup', onOrbPointerFinish);
    window.removeEventListener('pointercancel', onOrbPointerFinish);
    window.removeEventListener('touchmove', onOrbWindowTouchMove);
    window.removeEventListener('touchend', onOrbTouchFinish);
    window.removeEventListener('touchcancel', onOrbTouchFinish);
    state.voiceArc.orbHoldActive = false;
    syncModalAriaState();

    const chosenRoute = state.voiceArc.activeRoute;
    setVoiceArcRouteHighlight(null);
    if (!state.voiceArc.open) return;
    if (chosenRoute === 'cancel') {
      cancelVoiceArc();
      return;
    }
    if (chosenRoute === 'lock') {
      state.voiceArc.lockedHandsFree = true;
      triggerHaptic('selection');
      updateVoiceArcTimerText();
      return;
    }
    const txt = (document.getElementById('voiceArcInput')?.value || '').trim();
    const hasRec = Boolean(
      state.voiceArc.nativeAudioUrl
      || state.voiceArc.recordedChunks.length
      || state.voiceArc.mediaRecorder
      || state.voiceArc.mode === 'ios_native'
      || state.voiceArc.isIosNativeSession,
    );
    const holdElapsedMs = Math.max(
      state.voiceArc.openedAt ? (Date.now() - state.voiceArc.openedAt) : 0,
      orbPressStartedAt ? (Date.now() - orbPressStartedAt) : 0,
    );
    const activeP = state.scale === 'moments' ? null : currentPerson();
    const defaultAutoMulti = !(activeP && isSilverPerson(activeP));

    if (chosenRoute === 'current' && (txt || hasRec)) {
      submitVoiceArc(false);
    } else if (!state.voiceArc.lockedHandsFree && (chosenRoute === 'auto' || chosenRoute === null)) {
      if (txt || (hasRec && holdElapsedMs >= 1200)) {
        submitVoiceArc(chosenRoute === 'auto' ? true : defaultAutoMulti);
      } else {
        state.voiceArc.lockedHandsFree = true;
        updateVoiceArcTimerText();
      }
    }
  };
  function onOrbPointerFinish(e) {
    // Part II #8: Ignore synthetic WebKit pointercancel while physical touch finger is still pressed!
    if (e && e.type === 'pointercancel' && activeOrbTouchId !== null) {
      return;
    }
    finishOrbHoldRelease();
  }
  function onOrbTouchFinish(e) {
    if (activeOrbTouchId !== null && e && e.changedTouches) {
      const ended = Array.from(e.changedTouches).some((t) => t.identifier === activeOrbTouchId);
      if (!ended) return;
    }
    activeOrbTouchId = null;
    clearHold();
    finishOrbHoldRelease();
  }

  voiceOrb.addEventListener('touchstart', (e) => {
    // Prevent iOS Safari long-press text selection / callout / synthetic pointercancel!
    if (e.cancelable) e.preventDefault();
    if (e.changedTouches && e.changedTouches[0]) {
      activeOrbTouchId = e.changedTouches[0].identifier;
      startX = e.changedTouches[0].clientX || 0;
      startY = e.changedTouches[0].clientY || 0;
    }
    if (!orbPressStartedAt) orbPressStartedAt = Date.now();
    if (!didHold && !holdTimer && !orbGestureActive) {
      holdTimer = setTimeout(() => {
        didHold = true;
        holdTimer = null;
        orbGestureActive = true;
        openVoiceArc({ fromOrbHold: true });
        window.addEventListener('pointermove', onOrbWindowMove);
        window.addEventListener('pointerup', onOrbPointerFinish);
        window.addEventListener('pointercancel', onOrbPointerFinish);
        window.addEventListener('touchmove', onOrbWindowTouchMove, { passive: true });
        window.addEventListener('touchend', onOrbTouchFinish);
        window.addEventListener('touchcancel', onOrbTouchFinish);
      }, 320);
    }
  }, { passive: false });
  voiceOrb.addEventListener('touchend', (e) => {
    if (activeOrbTouchId !== null && e.changedTouches) {
      const ended = Array.from(e.changedTouches).some((t) => t.identifier === activeOrbTouchId);
      if (!ended) return;
    }
    const wasQuickTouchTap = Boolean(!didHold && !orbGestureActive);
    activeOrbTouchId = null;
    orbPressStartedAt = 0;
    clearHold();
    if (orbGestureActive) {
      finishOrbHoldRelease();
    } else if (wasQuickTouchTap) {
      if (e.cancelable) e.preventDefault();
      openCaptureSheet('voice', { autoStartVoice: true });
    }
  });
  voiceOrb.addEventListener('touchcancel', () => {
    activeOrbTouchId = null;
    orbPressStartedAt = 0;
    clearHold();
    if (orbGestureActive) finishOrbHoldRelease();
  });
  voiceOrb.addEventListener('pointerdown', (e) => {
    if (e.pointerType === 'mouse' && e.button !== 0) return;
    didHold = false;
    orbGestureActive = false;
    orbPressStartedAt = Date.now();
    startX = e.clientX || 0;
    startY = e.clientY || 0;
    if (typeof voiceOrb.setPointerCapture === 'function' && e.pointerId !== undefined) {
      try { voiceOrb.setPointerCapture(e.pointerId); } catch (_) {}
    }
    clearHold();
    holdTimer = setTimeout(() => {
      didHold = true;
      holdTimer = null;
      orbGestureActive = true;
      openVoiceArc({ fromOrbHold: true });
      window.addEventListener('pointermove', onOrbWindowMove);
      window.addEventListener('pointerup', onOrbPointerFinish);
      window.addEventListener('pointercancel', onOrbPointerFinish);
      window.addEventListener('touchmove', onOrbWindowTouchMove, { passive: true });
      window.addEventListener('touchend', onOrbTouchFinish);
      window.addEventListener('touchcancel', onOrbTouchFinish);
    }, 320);
  });
  voiceOrb.addEventListener('pointermove', (e) => {
    if (holdTimer && Math.hypot((e.clientX || 0) - startX, (e.clientY || 0) - startY) > 16) {
      clearHold();
    }
  });
  voiceOrb.addEventListener('pointerup', () => {
    orbPressStartedAt = 0;
    clearHold();
  });
  voiceOrb.addEventListener('pointercancel', (e) => {
    if (activeOrbTouchId !== null && e.pointerType === 'touch') return;
    orbPressStartedAt = 0;
    clearHold();
  });
  voiceOrb.addEventListener('contextmenu', (e) => e.preventDefault());
  voiceOrb.addEventListener('selectstart', (e) => e.preventDefault());
  voiceOrb.addEventListener('click', (e) => {
    clearHold();
    orbPressStartedAt = 0;
    if (didHold) {
      e.preventDefault();
      e.stopPropagation();
      didHold = false;
      return;
    }
    openCaptureSheet('voice', { autoStartVoice: true });
  });

  // Dedicated Quick-Capture `+` button inside Hybrid Dock
  document.getElementById('dockQuickAddBtn')?.addEventListener('click', () => {
    openCaptureSheet();
  });

  // Split-Arc Voice Stage (Pause/Resume + Tap buttons + direct swipe gestures)
  const voiceStage = document.getElementById('voiceArcStage');
  const voiceArcInput = document.getElementById('voiceArcInput');
  if (voiceArcInput) {
    attachImeEnterGuard(voiceArcInput);
    voiceArcInput.addEventListener('input', () => {
      const va = state.voiceArc;
      va.userEdited = true;
      if (
        va.open &&
        (va.mode === 'ios_native' || va.isIosNativeSession) &&
        va.sessionId &&
        !va.committedText &&
        voiceArcInput.value.trim()
      ) {
        const sid = va.sessionId;
        va.sessionId = null;
        va.isIosNativeSession = false;
        cancelNativeSpeech(sid);
        setNativeIdleTimer(false);
        enterVoiceArcManualMode('已切换为手动文字编辑 · 点下方按钮立即分拣');
      }
    });
  }
  if (voiceStage) {
    voiceStage.addEventListener('contextmenu', (e) => {
      if (!e.target?.closest?.('textarea, input')) e.preventDefault();
    });
    voiceStage.addEventListener('selectstart', (e) => {
      if (!e.target?.closest?.('textarea, input')) e.preventDefault();
    });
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
      if ((dy > 86 && dy > Math.abs(dx)) || (dx < -56 && Math.abs(dx) > Math.abs(dy))) {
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
      } else if (route === 'lock') {
        state.voiceArc.lockedHandsFree = true;
        updateVoiceArcTimerText();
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

  document.getElementById('btnVoiceArcPause')?.addEventListener('click', togglePauseVoiceArc);
  document.getElementById('btnLaunchSplitArc')?.addEventListener('click', () => openVoiceArc({ fromOrbHold: false }));
  document.getElementById('btnRouteAuto')?.addEventListener('click', () => submitVoiceArc(true));
  document.getElementById('btnRouteCurrent')?.addEventListener('click', () => submitVoiceArc(false));
  document.getElementById('btnRouteCancel')?.addEventListener('click', cancelVoiceArc);

  // Hybrid Dock Directory & Dual-Scope Cupid
  document.getElementById('btnOpenDirectory').addEventListener('click', () => openDirectorySheet(false));
  document.getElementById('btnToggleNewPersonForm').addEventListener('click', () => {
    state.showNewPersonForm = !state.showNewPersonForm;
    renderDirectorySheet();
  });
  document.getElementById('dockCupidOrb').addEventListener('click', () => {
    const defaultScope = (!currentPerson() || state.scale === 'moments') ? 'global' : 'person';
    openCupid(defaultScope);
  });

  // Cupid Full-Screen Controls + Dual-Scope Switcher + Citation Peek Drawer
  document.getElementById('btnCloseCupid').addEventListener('click', closeCupid);
  document.getElementById('btnCupidScopePerson')?.addEventListener('click', () => setCupidScope('person'));
  document.getElementById('btnCupidScopeGlobal')?.addEventListener('click', () => setCupidScope('global'));
  document.getElementById('btnToggleMatDrawer').addEventListener('click', openMatDrawer);
  document.getElementById('btnCupidPlusMat').addEventListener('click', openMatDrawer);
  document.getElementById('btnCloseMatDrawer').addEventListener('click', closeMatDrawer);
  document.getElementById('cupidMatScrim').addEventListener('click', closeMatDrawer);
  document.getElementById('btnCloseCitePeek')?.addEventListener('click', closeCitePeekDrawer);
  document.getElementById('cupidCitePeekScrim')?.addEventListener('click', closeCitePeekDrawer);
  document.getElementById('btnCupidVoice')?.addEventListener('click', () => {
    toggleCupidVoiceDictation();
  });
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
    if (state.cupidVoice.recording || state.cupidVoice.preparing) {
      stopCupidVoiceDictation();
    }
    const inp = document.getElementById('cupidChatInput');
    if (state.cupidThinking) {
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

  // Capture Sheet (Target Mode Switcher + Voice Pause/Resume + Multi-Photo Batch + WeChat OCR Keep-Original)
  document.getElementById('btnCapTargetGlobal')?.addEventListener('click', () => {
    state.capTargetManualOverride = true;
    state.capTargetMode = 'global';
    updateCapturePreview();
  });
  document.getElementById('btnCapTargetLocked')?.addEventListener('click', () => {
    if (!currentPerson() || state.scale === 'moments') return;
    state.capTargetManualOverride = true;
    state.capTargetMode = 'current';
    updateCapturePreview();
  });

  document.querySelectorAll('[data-cap-mode]').forEach((b) => b.addEventListener('click', () => {
    const p = state.scale === 'moments' ? null : currentPerson();
    if (b.dataset.capMode === 'photo' && (!p || isSilverPerson(p))) {
      showToast(!p ? '请先进入一位好友的手帐页再归档生活相纸' : '银箭模式不存生活人像；请使用主页「📎 添加凭证截图」');
      return;
    }
    state.capMode = b.dataset.capMode;
    updateCapturePreview();
  }));
  document.getElementById('btnCapVoiceToggle')?.addEventListener('click', toggleCaptureVoice);
  document.getElementById('btnCapVoicePause')?.addEventListener('click', togglePauseCaptureVoice);

  const capWechatLabel = document.getElementById('capWechatPickLabel');
  if (capWechatLabel) {
    capWechatLabel.addEventListener('click', async (e) => {
      if (!isNativeIos() || !hasNativeChannel('mwNativeUI')) return;
      e.preventDefault();
      const res = await pickNativePhoto({ tier: 'crystal', maxCount: 9, maxPixelSize: 1600 });
      if (res && res.ok && !res.cancelled && Array.isArray(res.images) && res.images.length) {
        const files = res.images.map((img, i) => {
          const blob = base64ToBlob(img.base64, img.mimeType || 'image/jpeg');
          return new File([blob], `wechat_screenshot_${i + 1}.jpg`, { type: img.mimeType || 'image/jpeg' });
        });
        setCaptureWechatFile(files);
      } else if (res && res.unavailable) {
        document.getElementById('capWechatFileInput')?.click();
      }
    });
  }
  document.getElementById('capWechatFileInput')?.addEventListener('change', (e) => {
    setCaptureWechatFile(e.target.files || null);
  });
  document.getElementById('btnClearWechatFile')?.addEventListener('click', () => {
    clearCaptureWechatFile();
    updateCapturePreview();
  });
  document.getElementById('capWechatKeepOrig')?.addEventListener('change', updateCapturePreview);
  document.getElementById('capReminderDate')?.addEventListener('change', (e) => {
    state.capReminderDateManual = Boolean(e.target.value);
    updateCapturePreview();
  });

  const capPhotoLabel = document.getElementById('capPhotoPickLabel') || document.querySelector('#capPhotoDrop label');
  if (capPhotoLabel) {
    capPhotoLabel.addEventListener('click', async (e) => {
      const p = currentPerson();
      if (isSilverPerson(p)) {
        e.preventDefault();
        showToast('银箭模式不存生活人像');
        return;
      }
      if (!isNativeIos() || !hasNativeChannel('mwNativeUI')) return;
      e.preventDefault();
      const res = await pickNativePhoto({ tier: p?.tier || 'gold', maxCount: 9, maxPixelSize: 1600 });
      if (res && res.ok && !res.cancelled && Array.isArray(res.images) && res.images.length) {
        const files = res.images.map((img, i) => {
          const blob = base64ToBlob(img.base64, img.mimeType || 'image/jpeg');
          return new File([blob], `capture_${i + 1}.jpg`, { type: img.mimeType || 'image/jpeg' });
        });
        setCapturePhotoBatch(files);
      } else if (res && res.error && !res.unavailable) {
        showToast(res.error);
      } else if (res && res.unavailable) {
        document.getElementById('capPhotoFile')?.click();
      }
    });
  }
  document.getElementById('capPhotoFile')?.addEventListener('change', (e) => {
    setCapturePhotoBatch(e.target.files || []);
  });
  document.getElementById('capPhotoAsWechatOcr')?.addEventListener('change', updateCapturePreview);

  const capTextareaEl = document.getElementById('capTextarea');
  attachImeEnterGuard(capTextareaEl);
  capTextareaEl.addEventListener('input', () => {
    state.captureTranscriptUserEdited = true;
    updateCapturePreview();
  });
  capTextareaEl.addEventListener('paste', () => {
    state.captureTranscriptUserEdited = true;
  });
  document.getElementById('btnCapSaveDirect')?.addEventListener('click', () => commitSmartCapture(document.getElementById('capTextarea').value, null));

  // Sheets close (debounced against iOS touch ghost-clicks right after openSheet)
  document.getElementById('sheetBackdrop').addEventListener('click', () => {
    if (Date.now() - state.sheetOpenedAt < 260) return;
    closeAllSheets();
  });
  document.querySelectorAll('[data-close-sheet]').forEach((b) => b.addEventListener('click', closeAllSheets));

  // Spotlight + Backdrop + IME Enter guard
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

  // Lightbox + Touch Swipe Left/Right + Double-Tap/Double-Click 1x <-> 2x Zoom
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

  // 「在目 / Frame」 Ticket-Stub Photo 3D Flip Detail Modal (#mwTicketModal 2.0)
  const ticketModal = document.getElementById('mwTicketModal');
  const ticketCard3d = document.getElementById('mwTicketCard3d');
  const ticketEditTitleInp = document.getElementById('mwTicketEditTitleInput');
  const ticketEditTa = document.getElementById('mwTicketEditTextarea');
  if (ticketEditTitleInp) attachImeEnterGuard(ticketEditTitleInp);
  if (ticketEditTa) attachImeEnterGuard(ticketEditTa);

  let ticketTouchStartX = 0;
  let ticketTouchStartY = 0;
  let ticketPointerDownX = 0;
  let ticketPointerDownY = 0;
  let ticketSuppressClickUntil = 0;

  document.getElementById('btnTicketClose')?.addEventListener('click', closeTicketModal);
  document.getElementById('btnTicketPrev')?.addEventListener('click', () => stepTicketModal(-1));
  document.getElementById('btnTicketNext')?.addEventListener('click', () => stepTicketModal(1));
  document.getElementById('btnTicketVideoToggle')?.addEventListener('click', toggleTicketVideoPlayback);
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
      if (e.target?.closest?.('.mw-ticket-back-editor, textarea, input, button, video')) return;
      ticketTouchStartX = e.touches[0].clientX;
      ticketTouchStartY = e.touches[0].clientY;
    }, { passive: true });
    ticketModal.addEventListener('touchend', (e) => {
      if (!e.changedTouches.length || state.ticketEditing) return;
      if (e.target?.closest?.('.mw-ticket-back-editor, textarea, input, button, video')) return;
      const dx = e.changedTouches[0].clientX - ticketTouchStartX;
      const dy = e.changedTouches[0].clientY - ticketTouchStartY;
      if (state.ticketPhotos.length > 1 && Math.abs(dx) > 48 && Math.abs(dx) > Math.abs(dy) * 1.25) {
        ticketSuppressClickUntil = Date.now() + 360;
        stepTicketModal(dx < 0 ? 1 : -1);
      } else if (Math.abs(dy) > 22) {
        ticketSuppressClickUntil = Date.now() + 260;
      }
    }, { passive: true });
  }

  if (ticketCard3d) {
    ticketCard3d.addEventListener('pointerdown', (e) => {
      ticketPointerDownX = e.clientX || 0;
      ticketPointerDownY = e.clientY || 0;
    });
    ticketCard3d.addEventListener('pointerup', (e) => {
      const dist = Math.hypot((e.clientX || 0) - ticketPointerDownX, (e.clientY || 0) - ticketPointerDownY);
      if (dist > 12) {
        ticketSuppressClickUntil = Date.now() + 260;
      }
    });
    const handleTicketFlipTrigger = (e) => {
      if (Date.now() < ticketSuppressClickUntil) return;
      if (state.ticketEditing) return;
      if (typeof window !== 'undefined' && window.getSelection && String(window.getSelection()).trim().length > 0) return;
      if (e?.target?.closest?.('button, textarea, input, a, video, .mw-ticket-back-editor')) return;
      setTicketFlipped(!state.ticketFlipped);
    };
    ticketCard3d.addEventListener('click', handleTicketFlipTrigger);
    makeKeyboardActivatable(ticketCard3d, handleTicketFlipTrigger);
  }

  // Complete Keyboard Navigation — Tab Focus Trap, Ctrl/Cmd+K Guard, LIFO Escape Stack, Lightbox/Ticket Arrows
  window.addEventListener('keydown', (e) => {
    if (isImeComposing(e)) return;

    if (e.key === 'Tab') {
      trapTabInActiveModal(e);
      return;
    }

    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
      const blockedByModal = Boolean(
        document.getElementById('authGateOverlay')?.classList.contains('is-open')
        || document.getElementById('mwPinModal')?.classList.contains('is-open')
        || document.getElementById('cupidFullscreen')?.classList.contains('is-open')
        || document.getElementById('crisisModalOverlay')?.classList.contains('is-open')
        || document.getElementById('stepUpOtpModal')?.classList.contains('is-open')
        || document.getElementById('mwForgetModal')?.classList.contains('is-open')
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
      if (document.getElementById('mwPolicyModal')?.classList.contains('is-open')) {
        e.preventDefault();
        closePolicyModal();
        return;
      }
      if (state.pinModalState || document.getElementById('mwPinModal')?.classList.contains('is-open')) {
        e.preventDefault();
        closeSilverPinModal(false);
        return;
      }
      if (state.confirmModalState || document.getElementById('mwConfirmModal')?.classList.contains('is-open')) {
        e.preventDefault();
        closeConfirmModal(false);
        return;
      }
      if (state.forgetModalState || document.getElementById('mwForgetModal')?.classList.contains('is-open')) {
        e.preventDefault();
        closeForgetModal();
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
      if (document.getElementById('cupidCitePeekDrawer')?.classList.contains('is-open')) {
        e.preventDefault();
        closeCitePeekDrawer();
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

  // Progressive backdrop softening (.is-scrolled) + Scroll-driven 64px sticky hero collapse + 120ms debounced resize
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
    let nextCollapseMode = state.heroCollapseMode;
    if (state.heroCollapseMode === 'collapsed') {
      if (top < 20) {
        nextCollapseMode = state.heroManualExpanded ? 'expanded' : 'default';
      }
    } else if (top > 64) {
      nextCollapseMode = 'collapsed';
    } else {
      nextCollapseMode = state.heroManualExpanded ? 'expanded' : 'default';
    }
    if (state.heroCollapseMode !== nextCollapseMode) {
      state.heroCollapseMode = nextCollapseMode;
      syncHeroCollapseClasses();
    }
    if (max > 0) {
      lastKnownScrollRatio = Math.min(1, Math.max(0, top / max));
    } else {
      lastKnownScrollRatio = 0;
    }
  };
  let scrollOrbResumeTimer = null;
  const onAnyScroll = () => {
    stopOrbAnimation();
    if (scrollOrbResumeTimer) clearTimeout(scrollOrbResumeTimer);
    scrollOrbResumeTimer = setTimeout(() => {
      scrollOrbResumeTimer = null;
      syncOrbAnimationLifecycle({ paintStatic: false });
    }, 220);
    syncScrollAtmosphere();
  };
  window.addEventListener('scroll', onAnyScroll, { passive: true });
  mainScrollerEl?.addEventListener('scroll', onAnyScroll, { passive: true });

  // Vaul drag-to-dismiss wired on every .glass-sheet .sheet-handle
  document.querySelectorAll('.glass-sheet .sheet-handle').forEach((handle) => {
    const sheet = handle.closest('.glass-sheet');
    if (!sheet) return;
    let dragging = false;
    let dragStartY = 0;
    let dragStartAt = 0;
    let lastDy = 0;
    let activePointerId = null;

    const endDrag = (shouldEvaluate) => {
      if (!dragging) return;
      dragging = false;
      sheet.classList.remove('is-dragging');
      sheet.style.transform = '';
      if (activePointerId !== null && typeof handle.releasePointerCapture === 'function') {
        try { handle.releasePointerCapture(activePointerId); } catch (_) {}
      }
      activePointerId = null;
      if (shouldEvaluate) {
        const dt = Math.max(1, Date.now() - dragStartAt);
        const velocity = lastDy / dt;
        if (lastDy > 90 || (lastDy > 42 && velocity > 0.45)) {
          closeAllSheets();
        }
      }
      lastDy = 0;
    };

    handle.addEventListener('pointerdown', (e) => {
      if (!sheet.classList.contains('is-open')) return;
      if (e.pointerType === 'mouse' && e.button !== 0) return;
      dragging = true;
      dragStartY = e.clientY || 0;
      dragStartAt = Date.now();
      lastDy = 0;
      activePointerId = e.pointerId;
      sheet.classList.add('is-dragging');
      if (typeof handle.setPointerCapture === 'function') {
        try { handle.setPointerCapture(e.pointerId); } catch (_) {}
      }
    });
    handle.addEventListener('pointermove', (e) => {
      if (!dragging) return;
      const dy = Math.max(0, (e.clientY || 0) - dragStartY);
      lastDy = dy;
      sheet.style.transform = dy > 0 ? `translateY(${Math.round(dy)}px)` : '';
    });
    handle.addEventListener('pointerup', () => endDrag(true));
    handle.addEventListener('pointercancel', () => endDrag(false));
  });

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

  applyAuthCapabilitiesToUi();

  // Part II #1: Frame-0 immediate Auth Gate reveal when no saved session token exists (NEVER wait on network!)
  if (!state.session || !state.session.accessToken) {
    openAuthGate();
    document.documentElement.classList.remove('mw-booting');
    syncNativeStatusBar();
    syncOrbAnimationLifecycle({ paintStatic: true });
    return;
  }

  try {
    loadAuthCapabilities().catch((err) => logDebugError('boot.capabilities', err));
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
  } finally {
    document.documentElement.classList.remove('mw-booting');
    syncNativeStatusBar();
    syncOrbAnimationLifecycle({ paintStatic: true });
  }
}

if (typeof window !== 'undefined' && typeof document !== 'undefined') {
  boot();
}

export {
  cleanJournalBodyText,
  cleanLivingPageArcText,
  clampVoicePlaybackClock,
  deStutterReminderTitle,
  factCategoryFromFact,
  factDisplayLabel,
  isGenuinePrefOrTabooFact,
  isGenuineTabooFact,
  isPhantomNonPersonDescriptor,
  mapBootstrapPerson,
  matchStoryExtractedFacts,
  parseMmSsToSeconds,
  resolveInboxFactConfirmHeading,
};

