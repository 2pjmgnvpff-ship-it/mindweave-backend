/**
 * MindWeave (心络) Session Epoch & Account Reset Manifest (`state_epoch.mjs`)
 * Prevents logout/re-login async resurrection races and guarantees complete
 * cross-account localStorage & in-memory cache isolation (including Silver PIN).
 */

export const STORAGE_SESSION_KEY = 'mw_v16_session';
export const STORAGE_GUEST_EMAIL_KEY = 'mw_v16_guest_email';
export const STORAGE_LIGHTING_KEY = 'mw_v16_lighting';
export const STORAGE_FACEID_KEY = 'mw_v16_faceid_lock';
export const STORAGE_SILVER_PIN_KEY = 'mw_v17_silver_pin';

export const ACCOUNT_STORAGE_KEYS = Object.freeze([
  STORAGE_SESSION_KEY,
  STORAGE_GUEST_EMAIL_KEY,
  STORAGE_LIGHTING_KEY,
  STORAGE_FACEID_KEY,
  STORAGE_SILVER_PIN_KEY,
]);

/**
 * Monotonic session epoch controller.
 * Any in-flight async operation (`tryRefreshTokens`, `refreshBootstrap`, Organ-2 loaders)
 * captures `const epoch = controller.current()` before awaiting and bails out if
 * `!controller.isCurrent(epoch)` after logout or account switch.
 */
export function createSessionEpochController(initialEpoch = 0) {
  let epoch = Number.isFinite(Number(initialEpoch)) ? Math.max(0, Math.trunc(Number(initialEpoch))) : 0;
  return {
    current() {
      return epoch;
    },
    bump() {
      epoch += 1;
      return epoch;
    },
    isCurrent(capturedEpoch) {
      return capturedEpoch === epoch;
    },
    async runGuarded(asyncTask, onResolved) {
      const captured = epoch;
      const result = await asyncTask();
      if (captured !== epoch) {
        return { stale: true, result: undefined };
      }
      if (typeof onResolved === 'function') {
        onResolved(result);
      }
      return { stale: false, result };
    },
  };
}

/**
 * Wipe every per-account localStorage key (including `STORAGE_SILVER_PIN_KEY`) on logout /
 * passcodeFallback / account deletion so Account B never inherits Account A's PIN or theme.
 */
export function clearAccountStorage(storage = globalThis.localStorage, onError = null) {
  if (!storage || typeof storage.removeItem !== 'function') return [];
  const cleared = [];
  for (const key of ACCOUNT_STORAGE_KEYS) {
    try {
      storage.removeItem(key);
      cleared.push(key);
    } catch (err) {
      if (typeof onError === 'function') onError(key, err);
    }
  }
  return cleared;
}

/**
 * Clear a collection of Map/Set caches cleanly (signed URLs, Apple Music textures,
 * OKLab ticket themes, modal return-focus references, hero photo promises).
 */
export function clearAccountCaches(caches = []) {
  let clearedCount = 0;
  for (const cache of caches) {
    if (cache && typeof cache.clear === 'function') {
      cache.clear();
      clearedCount += 1;
    }
  }
  return clearedCount;
}
