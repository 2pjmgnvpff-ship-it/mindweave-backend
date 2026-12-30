/**
 * MindWeave (心络) iOS Native Bridge Client (`native_bridge.mjs`)
 * Unified ES module matching Swift `WebContainerView.swift`, `NativeUICoordinator.swift`,
 * `NativeSpeechEngine.swift`, `BiometricLockManager.swift`, `HapticsAndAudio.swift`,
 * and `NativeAudioStore.swift` across all 7 WKScriptMessageHandler channels:
 *   mwShare, mwBiometrics, mwSpeech, mwAudio, mwClipboard, mwHaptic, mwNativeUI.
 */

const CHANNEL_NAMES = Object.freeze([
  'mwShare',
  'mwBiometrics',
  'mwSpeech',
  'mwAudio',
  'mwClipboard',
  'mwHaptic',
  'mwNativeUI',
  'mwAuth',
  'mwEdgePrearchive',
]);

let reqSeq = 0;
const pendingRequests = new Map(); // reqId -> { resolve, timer }
const eventListeners = new Map(); // eventType | '*' -> Set<fn>
let dispatcherInstalled = false;

export function isNativeIos() {
  if (typeof window === 'undefined') return false;
  return Boolean(
    window.__MW_NATIVE_IOS__
    || window.__MW_IOS_NATIVE__
    || window.webkit?.messageHandlers?.mwNativeUI
    || window.webkit?.messageHandlers?.mwBiometrics
    || window.webkit?.messageHandlers?.mwSpeech,
  );
}

export function hasNativeChannel(channelName) {
  if (typeof window === 'undefined') return false;
  const handler = window.webkit?.messageHandlers?.[channelName];
  return Boolean(handler && typeof handler.postMessage === 'function');
}

export function getAvailableNativeChannels() {
  return CHANNEL_NAMES.filter((ch) => hasNativeChannel(ch));
}

export function getNativeAudioToken() {
  if (typeof window === 'undefined') return '';
  return typeof window.__MW_NATIVE_AUDIO_TOKEN === 'string' ? window.__MW_NATIVE_AUDIO_TOKEN : '';
}

export function withNativeAudioToken(url) {
  if (!url || typeof url !== 'string') return url;
  const token = getNativeAudioToken();
  if (!token) return url;
  const isNativeAudioPath =
    url.startsWith('/__native_audio/')
    || url.startsWith('mindweave://app/__native_audio/');
  if (!isNativeAudioPath) return url;
  if (/[?&]token=/.test(url)) return url;
  const sep = url.includes('?') ? '&' : '?';
  return `${url}${sep}token=${encodeURIComponent(token)}`;
}

function nextReqId(prefix = 'mw') {
  reqSeq += 1;
  return `${prefix}_${Date.now().toString(36)}_${reqSeq}`;
}

function logBridgeDebug(context, err) {
  if (typeof console !== 'undefined' && typeof console.debug === 'function') {
    console.debug('[MindWeaveBridge]', context, err?.message || err || '');
  }
}

export function dispatchNativeEvent(ev) {
  if (!ev || typeof ev !== 'object') return;
  const reqId = typeof ev.reqId === 'string' && ev.reqId ? ev.reqId : null;
  if (reqId && pendingRequests.has(reqId)) {
    const entry = pendingRequests.get(reqId);
    pendingRequests.delete(reqId);
    if (entry.timer) clearTimeout(entry.timer);
    try {
      entry.resolve(ev);
    } catch (err) {
      logBridgeDebug('dispatchNativeEvent.resolve', err);
    }
  }

  const type = typeof ev.type === 'string' ? ev.type : '';
  const typedSet = type ? eventListeners.get(type) : null;
  if (typedSet && typedSet.size) {
    for (const fn of [...typedSet]) {
      try {
        fn(ev);
      } catch (err) {
        logBridgeDebug(`dispatchNativeEvent.listener:${type}`, err);
      }
    }
  }
  const wildcardSet = eventListeners.get('*');
  if (wildcardSet && wildcardSet.size) {
    for (const fn of [...wildcardSet]) {
      try {
        fn(ev);
      } catch (err) {
        logBridgeDebug('dispatchNativeEvent.wildcard', err);
      }
    }
  }
}

export function installNativeEventDispatcher() {
  if (typeof window === 'undefined') return;
  if (!dispatcherInstalled || window.__mwNativeEvent !== dispatchNativeEvent) {
    window.__mwNativeEvent = dispatchNativeEvent;
    window.__mwOnNetworkPathReady = () => {
      dispatchNativeEvent({ type: 'network.ready', interface: 'other' });
    };
    dispatcherInstalled = true;
  }
}

export function onNativeEvent(eventType, handler) {
  installNativeEventDispatcher();
  if (typeof handler !== 'function') return () => {};
  const key = String(eventType || '*');
  let bucket = eventListeners.get(key);
  if (!bucket) {
    bucket = new Set();
    eventListeners.set(key, bucket);
  }
  bucket.add(handler);
  return () => {
    bucket.delete(handler);
    if (bucket.size === 0) eventListeners.delete(key);
  };
}

export function postNativeChannel(channelName, payload) {
  installNativeEventDispatcher();
  if (!hasNativeChannel(channelName)) return false;
  try {
    window.webkit.messageHandlers[channelName].postMessage(payload);
    return true;
  } catch (err) {
    logBridgeDebug(`postNativeChannel:${channelName}`, err);
    return false;
  }
}

export function invokeNativeChannel(
  channelName,
  payload = {},
  { timeoutMs = 15000, fallback = null } = {},
) {
  installNativeEventDispatcher();
  const reqId = (payload && typeof payload.reqId === 'string' && payload.reqId)
    ? payload.reqId
    : nextReqId(channelName);
  const makeUnavailable = (reason) => ({
    ...(fallback && typeof fallback === 'object' ? fallback : {}),
    reqId,
    ok: false,
    unavailable: reason === 'unavailable',
    timedOut: reason === 'timeout',
    error: reason,
  });

  if (!hasNativeChannel(channelName)) {
    return Promise.resolve(makeUnavailable('unavailable'));
  }

  return new Promise((resolve) => {
    const timer = setTimeout(() => {
      if (!pendingRequests.has(reqId)) return;
      pendingRequests.delete(reqId);
      resolve(makeUnavailable('timeout'));
    }, Math.max(500, timeoutMs));

    pendingRequests.set(reqId, { resolve, timer });
    const sent = postNativeChannel(channelName, { ...payload, reqId });
    if (!sent) {
      clearTimeout(timer);
      pendingRequests.delete(reqId);
      resolve(makeUnavailable('post_failed'));
    }
  });
}

/* ============================================================================
   BINARY HELPERS (Safe Chunked Base64 Encoding / Decoding for ZIP & PHPicker)
   ============================================================================ */
export async function blobToBase64(blob) {
  const ab = await blob.arrayBuffer();
  const bytes = new Uint8Array(ab);
  const CHUNK = 0x8000;
  const parts = [];
  for (let i = 0; i < bytes.length; i += CHUNK) {
    const slice = bytes.subarray(i, Math.min(bytes.length, i + CHUNK));
    parts.push(String.fromCharCode.apply(null, slice));
  }
  return btoa(parts.join(''));
}

export function base64ToBlob(base64Str, mimeType = 'application/octet-stream') {
  const binStr = atob(String(base64Str || ''));
  const len = binStr.length;
  const bytes = new Uint8Array(len);
  for (let i = 0; i < len; i += 1) {
    bytes[i] = binStr.charCodeAt(i);
  }
  return new Blob([bytes], { type: mimeType });
}

/* ============================================================================
   1. `mwHaptic` — CoreHaptics Tactile Engine
   ============================================================================ */
export function triggerHaptic(style = 'light', opts = null) {
  if (!hasNativeChannel('mwHaptic')) return false;
  if (opts && typeof opts === 'object') {
    return postNativeChannel('mwHaptic', { style, ...opts });
  }
  return postNativeChannel('mwHaptic', style);
}

export function prepareHaptic(style = 'medium') {
  return postNativeChannel('mwHaptic', { style, prepare: true, action: 'prepare' });
}

/* ============================================================================
   2. `mwShare` — Binary File & Text Share Sheet (`UIActivityViewController`)
   ============================================================================ */
export function shareNativeFile({
  filename,
  mimeType = 'application/zip',
  base64Data,
  title = '',
  text = '',
  url = '',
} = {}) {
  const payload = {
    action: 'shareFile',
    filename,
    mimeType,
    base64Data,
  };
  if (title) payload.title = title;
  if (text) payload.text = text;
  if (url) payload.url = url;
  return invokeNativeChannel('mwShare', payload, {
    timeoutMs: 180000,
    fallback: { type: 'share.result', completed: false },
  });
}

export function shareNativeText({ title = '', text = '', url = '' } = {}) {
  const payload = { action: 'share' };
  if (title) payload.title = title;
  if (text) payload.text = text;
  if (url) payload.url = url;
  return invokeNativeChannel('mwShare', payload, {
    timeoutMs: 180000,
    fallback: { type: 'share.result', completed: false },
  });
}

/* ============================================================================
   3. `mwBiometrics` — Face ID / Touch ID / Optic ID Privacy Veil Lock
   ============================================================================ */
export function getBiometricsState() {
  return invokeNativeChannel('mwBiometrics', { action: 'getState' }, {
    timeoutMs: 6000,
    fallback: {
      type: 'biometrics.result',
      available: false,
      enabled: false,
      isEnabled: false,
      locked: false,
      biometryKind: 'none',
      biometryType: 'none',
      labelCn: '面容 ID',
      graceSeconds: 0,
    },
  });
}

export function setBiometricsEnabled(enabled) {
  return invokeNativeChannel('mwBiometrics', {
    action: 'setEnabled',
    enabled: Boolean(enabled),
  }, {
    timeoutMs: 45000,
    fallback: {
      type: 'biometrics.result',
      available: false,
      enabled: false,
      isEnabled: false,
    },
  });
}

export function setBiometricsGrace(graceSeconds = 0) {
  return invokeNativeChannel('mwBiometrics', {
    action: 'setGrace',
    graceSeconds: Number(graceSeconds) || 0,
  }, {
    timeoutMs: 6000,
    fallback: { type: 'biometrics.result', graceSeconds: 0 },
  });
}

export function unlockBiometrics() {
  return postNativeChannel('mwBiometrics', { action: 'unlock' });
}

/* ============================================================================
   4. `mwAudio` — AVAudioSession Modes & Secure Local Audio Purge
   ============================================================================ */
export function setNativeAudioMode(action = 'playback') {
  return invokeNativeChannel('mwAudio', { action }, {
    timeoutMs: 6000,
    fallback: { type: 'audio.result', action },
  });
}

export function deleteNativeAudioDraft(sessionId) {
  return invokeNativeChannel('mwAudio', { action: 'delete', sessionId }, {
    timeoutMs: 6000,
    fallback: { type: 'audio.result', action: 'delete', sessionId },
  });
}

export function purgeAllNativeAudio() {
  return invokeNativeChannel('mwAudio', { action: 'purgeAll' }, {
    timeoutMs: 10000,
    fallback: { type: 'audio.result', action: 'purgeAll', deletedCount: 0 },
  });
}

/* ============================================================================
   5. `mwSpeech` — Native On-Device ASR + Class-A `.m4a` Recorder
   ============================================================================ */
export function checkNativeSpeechPermissions() {
  return invokeNativeChannel('mwSpeech', { action: 'checkPermissions' }, {
    timeoutMs: 15000,
    fallback: { type: 'speech.permission', granted: false },
  });
}

export function warmNativeSpeech({ locale = 'zh-CN', contextualStrings = [] } = {}) {
  return postNativeChannel('mwSpeech', {
    action: 'warm',
    locale,
    contextualStrings: Array.isArray(contextualStrings) ? contextualStrings.slice(0, 80) : [],
  });
}

export function startNativeSpeech({
  sessionId,
  mode = 'capture',
  locale = 'zh-CN',
  contextualStrings = [],
  recordAudio = true,
  maxDurationSec = 120,
  preferOnDevice = true,
} = {}) {
  return postNativeChannel('mwSpeech', {
    action: 'start',
    sessionId,
    mode,
    locale,
    contextualStrings: Array.isArray(contextualStrings) ? contextualStrings.slice(0, 80) : [],
    recordAudio: Boolean(recordAudio),
    maxDurationSec: Number(maxDurationSec) || 120,
    preferOnDevice: Boolean(preferOnDevice),
  });
}

export function stopNativeSpeech(sessionId) {
  const payload = { action: 'stop' };
  if (sessionId) payload.sessionId = sessionId;
  return postNativeChannel('mwSpeech', payload);
}

export function cancelNativeSpeech(sessionId) {
  const payload = { action: 'cancel' };
  if (sessionId) payload.sessionId = sessionId;
  return postNativeChannel('mwSpeech', payload);
}

export function acknowledgeSpeechDraftUploaded(sessionId) {
  if (!sessionId) return false;
  return postNativeChannel('mwSpeech', {
    action: 'acknowledgeDraftUploaded',
    sessionId,
  });
}

export function purgeNativeSpeech() {
  return invokeNativeChannel('mwSpeech', { action: 'purgeAll' }, {
    timeoutMs: 8000,
    fallback: { type: 'speech.purged', deletedCount: 0 },
  });
}

/* ============================================================================
   6. `mwClipboard` — Standard & Expiring Local-Only Sensitive Copy
   ============================================================================ */
export async function copyToClipboard(text, { localOnly = false, ttlSeconds = 300 } = {}) {
  const value = String(text ?? '');
  if (!value) return { ok: false, error: 'empty' };

  if (hasNativeChannel('mwClipboard')) {
    const payload = { text: value, localOnly: Boolean(localOnly) };
    if (localOnly) payload.ttlSeconds = Number(ttlSeconds) || 300;
    return invokeNativeChannel('mwClipboard', payload, {
      timeoutMs: 6000,
      fallback: { ok: false, localOnly: Boolean(localOnly) },
    });
  }

  try {
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(value);
      return { ok: true, localOnly: false };
    }
  } catch (err) {
    logBridgeDebug('copyToClipboard.navigator', err);
  }

  try {
    if (typeof document !== 'undefined') {
      const ta = document.createElement('textarea');
      ta.value = value;
      ta.setAttribute('readonly', 'true');
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      ta.style.pointerEvents = 'none';
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand('copy');
      ta.remove();
      return { ok: Boolean(ok), localOnly: false };
    }
  } catch (err) {
    logBridgeDebug('copyToClipboard.execCommand', err);
  }
  return { ok: false, error: 'clipboard_unavailable' };
}

/* ============================================================================
   7. `mwNativeUI` — Apple First-Party Native UI & System Lifecycle Coordinator
   ============================================================================ */
export function notifyNativeReady() {
  return postNativeChannel('mwNativeUI', { action: 'ready' });
}

export function setNativeStatusBarStyle(style = 'auto') {
  const normalized = style === 'light' || style === 'dark' ? style : 'auto';
  return postNativeChannel('mwNativeUI', {
    action: 'setStatusBarStyle',
    style: normalized,
  });
}

export function setNativeIdleTimer(disabled) {
  return postNativeChannel('mwNativeUI', {
    action: 'setIdleTimer',
    disabled: Boolean(disabled),
  });
}

export function pickNativePhoto({
  tier = 'gold',
  purpose = '',
  maxCount = 1,
  maxPixelSize = 1600,
} = {}) {
  const payload = {
    action: 'pickPhoto',
    tier,
    maxCount,
    maxPixelSize,
  };
  if (purpose) payload.purpose = String(purpose);
  return invokeNativeChannel('mwNativeUI', payload, {
    timeoutMs: 180000,
    fallback: { type: 'nativeUI.photoResult', cancelled: true, images: [] },
  });
}

export function signInWithApple({ nonce = '' } = {}) {
  const payload = { action: 'signInWithApple' };
  if (nonce) payload.nonce = String(nonce);
  return invokeNativeChannel('mwAuth', payload, {
    timeoutMs: 60000,
    fallback: { type: 'auth.appleResult', ok: false, cancelled: true },
  });
}

export function previewNativeMedia({ url, title = '', tier = 'gold', authorization = '' } = {}) {
  const payload = { action: 'previewMedia', url, tier };
  if (title) payload.title = title;
  if (authorization) payload.authorization = authorization;
  return invokeNativeChannel('mwNativeUI', payload, {
    timeoutMs: 30000,
    fallback: { type: 'nativeUI.previewResult' },
  });
}

export function openNativeSafari(url) {
  return invokeNativeChannel('mwNativeUI', { action: 'openSafari', url }, {
    timeoutMs: 10000,
    fallback: { type: 'nativeUI.safariResult' },
  });
}

export function showNativeSheet({
  style = 'actionSheet',
  title = '',
  message = '',
  items = [],
} = {}) {
  return invokeNativeChannel('mwNativeUI', {
    action: 'showSheet',
    style,
    title,
    message,
    items,
  }, {
    timeoutMs: 180000,
    fallback: { type: 'nativeUI.sheetResult', selectedId: null, cancelled: true },
  });
}

export function showNativeContextMenu({
  tier = 'gold',
  previewText = '',
  items = [],
} = {}) {
  return invokeNativeChannel('mwNativeUI', {
    action: 'showContextMenu',
    tier,
    previewText,
    items,
  }, {
    timeoutMs: 180000,
    fallback: { type: 'nativeUI.contextMenuResult', selectedId: null, cancelled: true },
  });
}

export function copySensitiveNative(text, ttlSeconds = 300) {
  return invokeNativeChannel('mwNativeUI', {
    action: 'copySensitive',
    text: String(text ?? ''),
    ttlSeconds: Number(ttlSeconds) || 300,
  }, {
    timeoutMs: 6000,
    fallback: { type: 'nativeUI.copyResult', localOnly: true },
  });
}

export function requestNativeNotificationPermission() {
  return invokeNativeChannel('mwNativeUI', { action: 'requestNotificationPermission' }, {
    timeoutMs: 45000,
    fallback: { type: 'nativeUI.remindersResult', authorized: false },
  });
}

export function syncNativeReminders(items = []) {
  return invokeNativeChannel('mwNativeUI', {
    action: 'syncReminders',
    items: Array.isArray(items) ? items : [],
  }, {
    timeoutMs: 12000,
    fallback: { type: 'nativeUI.remindersResult', authorized: false, scheduledCount: 0 },
  });
}

export function purgeNativeLocalData() {
  return invokeNativeChannel('mwNativeUI', { action: 'purgeLocalData' }, {
    timeoutMs: 10000,
    fallback: { type: 'nativeUI.purgeResult', deletedCount: 0 },
  });
}

export function getEdgePrearchiveStatus({
  llmFilename = 'mw-prearchive-qwen35-08b-zh32k-iq4_xs.gguf',
  mmprojFilename = 'mw-prearchive-qwen3vl-2b-mmproj-q8_0.gguf',
} = {}) {
  return invokeNativeChannel('mwEdgePrearchive', {
    action: 'status',
    llmFilename,
    mmprojFilename,
  }, {
    timeoutMs: 4000,
    fallback: {
      type: 'edgePrearchive.result',
      ok: false,
      ready: false,
      deviceTier: 'cloud_fallback_only',
    },
  });
}

export function runEdgePrearchive({
  task = 'extract_record',
  prompt = '',
  text = '',
  imageBase64 = null,
  scopedTier = null,
  isEvidence = false,
} = {}) {
  return invokeNativeChannel('mwEdgePrearchive', {
    action: 'run',
    task,
    prompt: String(prompt ?? ''),
    text: String(text ?? prompt ?? ''),
    imageBase64: imageBase64 || null,
    scopedTier: scopedTier || null,
    isEvidence: Boolean(isEvidence),
  }, {
    timeoutMs: 25000,
    fallback: {
      type: 'edgePrearchive.result',
      ok: false,
      fallbackToCloud: true,
      error: 'edge_bridge_unavailable',
    },
  });
}

export function unloadEdgePrearchive() {
  if (!hasNativeChannel('mwEdgePrearchive')) {
    return Promise.resolve({ ok: true, skipped: true });
  }
  return invokeNativeChannel('mwEdgePrearchive', { action: 'unload' }, {
    timeoutMs: 4000,
    fallback: { type: 'edgePrearchive.result', ok: true, unloaded: false },
  });
}

export function downloadEdgePrearchiveModel({
  url,
  filename = 'mw-prearchive-qwen35-08b-zh32k-iq4_xs.gguf',
  sha256 = '',
} = {}) {
  return invokeNativeChannel('mwEdgePrearchive', {
    action: 'download',
    url: String(url || ''),
    filename: String(filename || 'mw-prearchive-qwen35-08b-zh32k-iq4_xs.gguf'),
    sha256: String(sha256 || ''),
  }, {
    timeoutMs: 600000,
    fallback: { type: 'edgePrearchive.result', ok: false, error: 'edge_bridge_unavailable' },
  });
}

export function cancelEdgePrearchiveDownload() {
  return invokeNativeChannel('mwEdgePrearchive', { action: 'cancelDownload' }, {
    timeoutMs: 5000,
    fallback: { type: 'edgePrearchive.result', ok: false, cancelled: false },
  });
}

export function deleteEdgePrearchiveModel(filename = 'mw-prearchive-qwen35-08b-zh32k-iq4_xs.gguf') {
  return invokeNativeChannel('mwEdgePrearchive', {
    action: 'deleteModel',
    filename: String(filename || 'mw-prearchive-qwen35-08b-zh32k-iq4_xs.gguf'),
  }, {
    timeoutMs: 10000,
    fallback: { type: 'edgePrearchive.result', ok: false, deleted: false },
  });
}

/**
 * Mandatory logout & account-deletion local cleanup (`MW-010`):
 * cancels active speech, wipes Class-A local `.m4a`/`.json` audio drafts, QuickLook temps,
 * session cookies, WKWebsiteDataStore caches, and unloads Organ-1 Edge GGUF memory.
 */
export async function purgeAllNativeData() {
  if (!isNativeIos()) return { ok: true, skipped: true };
  try {
    cancelNativeSpeech();
    setNativeIdleTimer(false);
  } catch (err) {
    logBridgeDebug('purgeAllNativeData.cancel', err);
  }
  const [audioRes, uiRes, edgeRes] = await Promise.allSettled([
    purgeAllNativeAudio(),
    purgeNativeLocalData(),
    unloadEdgePrearchive(),
  ]);
  return {
    ok: true,
    audio: audioRes.status === 'fulfilled' ? audioRes.value : null,
    nativeUI: uiRes.status === 'fulfilled' ? uiRes.value : null,
    edgePrearchive: edgeRes.status === 'fulfilled' ? edgeRes.value : null,
  };
}

// Immediately mount window.__mwNativeEvent on ES module load so early Swift push events are never dropped.
installNativeEventDispatcher();
