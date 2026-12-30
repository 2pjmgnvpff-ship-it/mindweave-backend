/**
 * MindWeave (心络) iOS WKURLSchemeHandler Multipart Serializer & Signed URL Stabilizer (Zero-Build ESM)
 */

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

export {
  inferUploadMime,
  serializeFormDataForIos,
  signedUrlCache,
  stabilizeSignedUrl,
};
