#!/usr/bin/env python3
"""Hardened In-Repo WebKit E2E Regression & Release Gate (MW-039 / P0-14).

Date-dynamic, assertion-enforced Playwright WebKit suite against a live FastAPI +
PostgreSQL 16 FORCE RLS MindWeave backend.

Coverage:
  1. Auth & PIPL Art. 14/15 Consent Gate (negative un-consented block + persisted /v1/me/consents)
  2. Session 1: Youth Demo Pack (`满子`) + `.voice-seg` WebKit contrast check + reload persistence +
     favorite persistence + Binary Scale (`纸页` / `拾光`, retired `rings`/`年轮`) +
     Dynamic Solar & Lunar Yearly Date Wheel via Dossier + Recurring `:done` advancement +
     Real 5s Undo HTTP 200 & post-reload rollback +
     Full Organ-2 E2E (Living Page PATCH persist, Proactive Sparks render & snooze,
     Cupid streaming commentary/action-card & non-polluting questions, Two-step Forget dry-run & execute,
     Chinese Friend Circle 201 ZERO 409, AI Consent revoke 403 -> re-enable 200,
     Silver Dispute Ledger accurate sum ¥2,112.00)
  3. Session 2: Manual OTP + XSS sanitization across memo/capture/fact/Cupid +
     Collapsed Inbox drawer (`#btnToggleDirInboxBanner`) & Gold tier preservation (`72h 冷静区`) +
     Spotlight jump + Evening mode + iPhone SE (375x667) probe + Cupid SSE grounded reply
  4. Session 3: Cross-tenant RLS + direct IDOR HTTP 404 probe +
     Silver Veil 6-View isolation (Folio/Season `拾光`/Dossier/Directory Stealth Vault/Spotlight
     excluding locked Silver contacts/Cupid Drawer) + Stealth Silver Vault PIN `#mwPinModal` (`0000`) +
     Unveil & post-reload re-veil + Persistent Crisis Modal (Capture) +
     Cupid Crisis Card reload persistence + Step-Up Email OTP PIPL ZIP export integrity
  5. Strict telemetry gate: 0 console.error, 0 pageerror, 0 requestfailed, 0 HTTP 5xx,
     and 0 unexpected HTTP 4xx across ALL resources (API + static assets).
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import io
import json
import os
import pathlib
import secrets
import sys
import zipfile
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from PIL import Image, ImageDraw

if TYPE_CHECKING:
    from playwright.sync_api import Browser, BrowserContext, Page, Response

IOS_SAFARI_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_6 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.6 Mobile/15E148 Safari/604.1"
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


@dataclass
class AuditState:
    base_url: str
    out_dir: pathlib.Path
    skip_screenshots: bool = False
    findings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    shots: list[tuple[str, pathlib.Path]] = field(default_factory=list)
    allowed_4xx_urls: set[str] = field(default_factory=set)
    allowed_4xx_prefixes: list[str] = field(default_factory=list)

    @property
    def shots_dir(self) -> pathlib.Path:
        d = self.out_dir / "shots"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def finding(self, severity: str, session: str, msg: str) -> None:
        line = f"[{severity}] [{session}] {msg}"
        self.findings.append(line)
        print(line, flush=True)

    def error(self, session: str, msg: str) -> None:
        line = f"[ERROR] [{session}] {msg}"
        self.errors.append(line)
        print(line, flush=True)

    def capture_shot(self, page: Page, title: str, filename: str) -> None:
        if self.skip_screenshots:
            return
        dest = self.shots_dir / filename
        page.screenshot(path=str(dest))
        self.shots.append((title, dest))


def dynamic_future_date(days_ahead: int = 3) -> dt.date:
    """Return a future date relative to today (NEVER hardcode calendar dates!)."""
    return dt.date.today() + dt.timedelta(days=max(1, days_ahead))


def new_mobile_context(
    browser: Browser,
    *,
    width: int = 393,
    height: int = 852,
    dpr: int = 3,
) -> BrowserContext:
    return browser.new_context(
        viewport={"width": width, "height": height},
        device_scale_factor=dpr,
        is_mobile=True,
        has_touch=True,
        user_agent=IOS_SAFARI_UA,
        locale="zh-CN",
    )


def attach_strict_collectors(page: Page, session: str, audit: AuditState) -> None:
    """Monitor ALL console errors, uncaught pageerrors, request failures, and HTTP 4xx/5xx."""

    def on_console(msg: Any) -> None:
        if msg.type == "error":
            text = str(msg.text or "")
            if any(prefix in text for prefix in audit.allowed_4xx_prefixes):
                return
            audit.error(session, f"console.error: {text}")

    def on_pageerror(exc: Any) -> None:
        audit.error(session, f"pageerror: {exc}")

    def on_requestfailed(req: Any) -> None:
        failure = getattr(req, "failure", None) or "unknown"
        if "cancelled" in str(failure).lower() or "aborted" in str(failure).lower():
            return
        audit.error(session, f"requestfailed: {req.method} {req.url} ({failure})")

    def on_response(resp: Response) -> None:
        if resp.status >= 500:
            audit.error(session, f"HTTP {resp.status} {resp.request.method} {resp.url}")
        elif resp.status >= 400:
            if resp.url in audit.allowed_4xx_urls:
                return
            if any(prefix in resp.url for prefix in audit.allowed_4xx_prefixes):
                return
            audit.error(session, f"Unexpected HTTP {resp.status} {resp.request.method} {resp.url}")

    page.on("console", on_console)
    page.on("pageerror", on_pageerror)
    page.on("requestfailed", on_requestfailed)
    page.on("response", on_response)


def wait_sheet_closed(page: Page, element_id: str, timeout: int = 8000) -> None:
    page.wait_for_function(
        "(id) => !document.getElementById(id)?.classList.contains('is-open')",
        arg=element_id,
        timeout=timeout,
    )


def unlock_silver_pin_if_prompted(page: Page, pin: str = "0000") -> bool:
    """Handle Stealth Silver Vault PIN `#mwPinModal` setup or unlock cleanly."""
    modal = page.locator("#mwPinModal.is-open")
    try:
        modal.wait_for(state="visible", timeout=2500)
    except Exception:
        return False
    inputs = modal.locator("input[type='password'], input#mwPinModalInput")
    for idx in range(inputs.count()):
        inp = inputs.nth(idx)
        if inp.is_visible():
            inp.fill(pin)
    modal.locator("#btnPinModalConfirm").tap()
    wait_sheet_closed(page, "mwPinModal", timeout=8000)
    return True


def check_webkit_voice_contrast(page: Page, session: str, screen: str, audit: AuditState) -> None:
    """Verify WebKit `.voice-seg` / `.voice-transcript` computed WCAG contrast >= 4.5:1 (P0-09)."""
    samples = page.evaluate(
        """() => {
          function parseRgb(str) {
            const m = String(str || '').match(/rgba?\\(\\s*([\\d.]+)\\s*,\\s*([\\d.]+)\\s*,\\s*([\\d.]+)(?:\\s*,\\s*([\\d.]+))?\\s*\\)/);
            if (!m) return null;
            return { r: Number(m[1]), g: Number(m[2]), b: Number(m[3]), a: m[4] === undefined ? 1 : Number(m[4]) };
          }
          function composite(fg, bg) {
            const a = fg.a;
            return { r: fg.r * a + bg.r * (1 - a), g: fg.g * a + bg.g * (1 - a), b: fg.b * a + bg.b * (1 - a), a: 1 };
          }
          function relLum(c) {
            const toLin = (v) => {
              const s = v / 255;
              return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
            };
            return 0.2126 * toLin(c.r) + 0.7152 * toLin(c.g) + 0.0722 * toLin(c.b);
          }
          function contrast(c1, c2) {
            const l1 = relLum(c1), l2 = relLum(c2);
            return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
          }
          const isEvening = document.documentElement.getAttribute('data-lighting') === 'evening';
          const rootBase = isEvening ? { r: 20, g: 21, b: 26, a: 1 } : { r: 250, g: 246, b: 240, a: 1 };
          const nodes = Array.from(document.querySelectorAll('#feedViewport .voice-seg, #feedViewport .voice-transcript'));
          const out = [];
          for (const el of nodes) {
            const r = el.getBoundingClientRect();
            if (r.width < 8 || r.height < 8 || !(el.textContent || '').trim()) continue;
            const cs = getComputedStyle(el);
            const fg = parseRgb(cs.color);
            if (!fg) continue;
            const chain = [];
            let cur = el;
            while (cur && cur.nodeType === 1) {
              const bg = parseRgb(getComputedStyle(cur).backgroundColor);
              if (bg && bg.a > 0.01) chain.push(bg);
              cur = cur.parentElement;
            }
            let effBg = rootBase;
            for (let i = chain.length - 1; i >= 0; i--) {
              effBg = composite(chain[i], effBg);
            }
            const effFg = composite(fg, effBg);
            out.push({
              text: (el.textContent || '').trim().slice(0, 24),
              fg: cs.color,
              ratio: Number(contrast(effFg, effBg).toFixed(2)),
            });
          }
          return out;
        }"""
    )
    if not samples:
        return
    worst = min(samples, key=lambda x: x["ratio"])
    if worst["ratio"] < 4.5:
        audit.finding(
            "CRITICAL",
            session,
            f"[{screen}] WebKit .voice-seg low contrast ({worst['ratio']}:1 < 4.5:1): {worst!r}",
        )


def probe_page_health(page: Page, session: str, screen: str, audit: AuditState) -> None:
    """Inspect real WebKit layout, broken images, input auto-zoom, touch safety, and blur quality."""
    report = page.evaluate(
        """() => {
          const issues = [];
          const vw = window.innerWidth;
          if (document.documentElement.scrollWidth > vw + 1) {
            issues.push(`horizontal_overflow: scrollWidth=${document.documentElement.scrollWidth} > vw=${vw}`);
          }
          const simActive = document.documentElement.classList.contains('v15-iphone-sim');
          const fakeStatus = document.querySelector('.ios-status-bar');
          if (!simActive && fakeStatus) {
            const st = getComputedStyle(fakeStatus);
            if (st.display !== 'none' && fakeStatus.getBoundingClientRect().height > 0) {
              issues.push(`fake_dynamic_island: display=${st.display}`);
            }
          }
          document.querySelectorAll('input, textarea, select').forEach((el) => {
            const r = el.getBoundingClientRect();
            if (r.width > 0 && r.height > 0 && el.type !== 'checkbox' && el.type !== 'radio') {
              const fs = parseFloat(getComputedStyle(el).fontSize || '16');
              if (fs < 16) {
                issues.push(`ios_input_autozoom: #${el.id || el.className} fontSize=${fs}px`);
              }
            }
          });
          document.querySelectorAll('img').forEach((img) => {
            const r = img.getBoundingClientRect();
            const src = img.getAttribute('src') || '';
            if (r.width > 4 && r.height > 4 && src && (!img.complete || img.naturalWidth === 0)) {
              issues.push(`broken_image: src=${src.slice(0, 64)}`);
            }
          });
          document.querySelectorAll(
            '.s-pill, .scale-tab, .dossier-entry-btn, .arrow-pin-btn, .cupid-drawer-pill, .photo-hero-pill, .top-brand-pill'
          ).forEach((el) => {
            const r = el.getBoundingClientRect();
            if (r.width <= 0 || r.height <= 0) return;
            const cs = getComputedStyle(el);
            const fontSize = parseFloat(cs.fontSize) || 14;
            const parsedLh = parseFloat(cs.lineHeight);
            const lineHeight = Number.isFinite(parsedLh) ? parsedLh : fontSize * 1.3;
            let textWrapped = false;
            const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
            let node;
            while ((node = walker.nextNode())) {
              if (!(node.nodeValue || '').trim()) continue;
              const range = document.createRange();
              range.selectNodeContents(node);
              const lineTops = new Set(
                Array.from(range.getClientRects())
                  .filter((cr) => cr.width > 0.5 && cr.height > 0.5)
                  .map((cr) => Math.round(cr.top / 4))
              );
              if (lineTops.size > 1) {
                textWrapped = true;
                break;
              }
            }
            const excessiveHeight = r.height > 52 || el.scrollHeight > Math.max(52, lineHeight * 2.2);
            if (textWrapped || excessiveHeight) {
              issues.push(`pill_wrapped_multiline: "${(el.textContent || '').trim().slice(0, 20)}" h=${r.height.toFixed(0)}px`);
            }
          });
          const voiceOrb = document.getElementById('dockVoiceOrb');
          if (voiceOrb && voiceOrb.getBoundingClientRect().width > 0) {
            const vs = getComputedStyle(voiceOrb);
            if (vs.touchAction !== 'none' || vs.webkitUserSelect !== 'none') {
              issues.push(`voice_orb_touch_hazard: touchAction=${vs.touchAction} webkitUserSelect=${vs.webkitUserSelect}`);
            }
          }
          document.querySelectorAll(
            '#lightboxOverlay.is-open, #voiceArcStage.is-open, #cupidFullscreen.is-open, #spotlightOverlay.is-open, #dispatchReceipt.is-open, #crisisModalOverlay.is-open, #stepUpOtpModal.is-open, #mwForgetModal.is-open, #mwPinModal.is-open'
          ).forEach((ov) => {
            const st = getComputedStyle(ov);
            if (st.display === 'none' || parseFloat(st.opacity) < 0.95) {
              issues.push(`overlay_not_painted: #${ov.id} display=${st.display} opacity=${st.opacity}`);
            }
          });
          const amArt = getComputedStyle(document.documentElement).getPropertyValue('--am-art-full').trim();
          const hasPhoto = document.documentElement.getAttribute('data-has-photo') === 'true';
          const tier = document.documentElement.getAttribute('data-tier') || '';
          const xssFired = Boolean(window.__MW_XSS_FIRED);
          const xssNodes = document.querySelectorAll('img[onerror], svg[onload]').length;
          return { issues, hasPhoto, tier, amArt, xssFired, xssNodes };
        }"""
    )

    if report["xssFired"] or report["xssNodes"] > 0:
        audit.finding(
            "CRITICAL",
            session,
            f"[{screen}] XSS execution/DOM injection detected! fired={report['xssFired']} nodes={report['xssNodes']}",
        )

    if report["hasPhoto"] and report["tier"] != "silver":
        am_art = str(report["amArt"])
        if am_art.startswith('url("data:image/jpeg;base64,'):
            b64 = am_art.split("base64,", 1)[1].rstrip('")')
            im = Image.open(io.BytesIO(base64.b64decode(b64))).convert("RGB")
            px = im.load()
            w, h = im.size
            diffs: list[float] = []
            for y in range(4, h - 4, 2):
                for x in range(4, w - 4, 2):
                    r1, g1, b1 = px[x, y]
                    r2, g2, b2 = px[x + 1, y]
                    diffs.append((abs(r1 - r2) + abs(g1 - g2) + abs(b1 - b2)) / 3.0)
            mean_grad = sum(diffs) / max(1, len(diffs))
            if mean_grad > 5.5:
                audit.finding(
                    "HIGH",
                    session,
                    f"[{screen}] --am-art-full texture not smoothly blurred (mean_grad={mean_grad:.2f})",
                )
        elif not am_art or am_art == "none":
            audit.finding(
                "MED",
                session,
                f"[{screen}] data-has-photo=true but --am-art-full texture is empty",
            )

    for iss in report["issues"]:
        sev = (
            "HIGH"
            if any(
                k in iss
                for k in (
                    "overflow",
                    "broken_image",
                    "autozoom",
                    "touch_hazard",
                    "overlay_not_painted",
                )
            )
            else "MED"
        )
        audit.finding(sev, session, f"[{screen}] {iss}")


def get_session_tokens(page: Page) -> dict[str, Any]:
    raw = page.evaluate(
        "() => window.localStorage.getItem('mw_v16_session') || window.localStorage.getItem('mw.session') || ''"
    )
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def api_request(
    page: Page,
    method: str,
    path: str,
    *,
    token: str | None = None,
    payload: dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if payload is not None:
        headers["Content-Type"] = "application/json"
    if extra_headers:
        headers.update(extra_headers)
    resp = page.request.fetch(
        f"{page.url.split('/#')[0].split('?')[0].rstrip('/')}{path}",
        method=method,
        headers=headers,
        data=json.dumps(payload) if payload is not None else None,
    )
    try:
        body = resp.json()
    except Exception:
        body = resp.text()
    return resp.status, body


def login_with_consent_and_otp(
    page: Page,
    email: str,
    session: str,
    audit: AuditState,
    *,
    verify_negative_consent_block: bool = False,
) -> dict[str, Any]:
    """Verify PIPL consent enforcement and sign in via real Email OTP."""
    page.goto(audit.base_url, wait_until="networkidle")
    page.wait_for_selector("#authGateOverlay.is-open", timeout=12000)

    if verify_negative_consent_block:
        page.fill("#authEmailInput", email)
        page.locator("#btnRequestOtp").tap()
        page.wait_for_function(
            "() => (document.getElementById('authHint')?.textContent || '').trim().length > 0",
            timeout=5000,
        )
        hint_text = page.locator("#authHint").text_content() or ""
        if "请先勾选同意" not in hint_text:
            audit.finding(
                "CRITICAL",
                session,
                f"PIPL Art.14/15 gate failed to block OTP without consent! hint={hint_text!r}",
            )
        if page.locator("#authOtpRow").is_visible():
            audit.finding(
                "CRITICAL", session, "OTP input row appeared even without consent checkbox!"
            )

    consent_cb = page.locator("#authConsentCheckbox")
    if not consent_cb.is_checked():
        consent_cb.check()
    page.fill("#authEmailInput", email)
    page.locator("#btnRequestOtp").tap()
    page.wait_for_function(
        "() => (document.getElementById('authOtpInput')?.value || '').length === 6",
        timeout=12000,
    )
    page.locator("#btnVerifyOtp").tap()
    page.wait_for_selector("#emptyWelcomeStage.is-show", timeout=15000)

    sess = get_session_tokens(page)
    token = str(sess.get("accessToken") or "")
    if not token:
        audit.finding("CRITICAL", session, "No accessToken persisted in localStorage after OTP")
        return {}

    status, consents_body = api_request(page, "GET", "/v1/me/consents", token=token)
    consent_items = (
        consents_body.get("items")
        if isinstance(consents_body, dict)
        else (consents_body if isinstance(consents_body, list) else None)
    )
    if status != 200 or not isinstance(consent_items, list):
        audit.finding("HIGH", session, f"GET /v1/me/consents failed: status={status}")
    else:
        granted_kinds = {
            c.get("consentKind") for c in consent_items if isinstance(c, dict) and c.get("granted")
        }
        missing = {"privacy_policy", "sensitive_personal_info", "ai_processing"} - granted_kinds
        if missing:
            audit.finding(
                "HIGH",
                session,
                f"Initial PIPL consent records missing after signup: {sorted(missing)}",
            )
    return sess


def _extract_bootstrap_people(boot: Any) -> list[dict[str, Any]]:
    if not isinstance(boot, dict):
        return []
    people_map = boot.get("people")
    if isinstance(people_map, dict):
        return [p for p in people_map.values() if isinstance(p, dict)]
    persons_list = boot.get("persons")
    if isinstance(persons_list, list):
        return [p for p in persons_list if isinstance(p, dict)]
    return []


def run_session_1(browser: Browser, audit: AuditState) -> None:
    print(
        "\n================ SESSION 1: Youth Seed (满子), Binary Scales, Date Wheel, 5s Undo & Full Organ-2 E2E ================",
        flush=True,
    )
    ctx = new_mobile_context(browser)
    page = ctx.new_page()
    attach_strict_collectors(page, "S1", audit)

    page.goto(audit.base_url, wait_until="networkidle")
    page.wait_for_selector("#authGateOverlay.is-open", timeout=12000)
    probe_page_health(page, "S1", "auth_gate", audit)
    audit.capture_shot(page, "S1-1 Auth Gate", "s1_01_auth.png")

    # Negative consent check on 1-tap start (devQuickLoginEnabled=true in dev)
    quick_btn = page.locator("#btnQuickGuestLogin")
    if quick_btn.is_visible():
        quick_btn.tap()
        page.wait_for_function(
            "() => (document.getElementById('authHint')?.textContent || '').trim().length > 0",
            timeout=5000,
        )
        if "请先勾选同意" not in (page.locator("#authHint").text_content() or ""):
            audit.finding(
                "CRITICAL", "S1", "1-tap quick guest login did NOT enforce PIPL consent checkbox!"
            )
        page.locator("#authConsentCheckbox").check()
        quick_btn.tap()
        page.wait_for_selector("#emptyWelcomeStage.is-show", timeout=15000)
    else:
        s1_email = f"s1.e2e.{secrets.token_hex(4)}@mindweave.app"
        login_with_consent_and_otp(page, s1_email, "S1", audit, verify_negative_consent_block=True)
    probe_page_health(page, "S1", "empty_welcome", audit)

    # Seed youth 10-persona demo pack (`满子`)
    page.locator("#btnLoadDemoPack").tap()
    page.wait_for_function(
        "() => document.getElementById('personNameTitle')?.textContent?.trim() === '满子' "
        "&& !document.getElementById('emptyWelcomeStage')?.classList.contains('is-show')",
        timeout=110000,
    )
    page.wait_for_selector("#feedViewport .slip-shell", timeout=10000)
    probe_page_health(page, "S1", "manzi_home_seeded", audit)
    check_webkit_voice_contrast(page, "S1", "manzi_home_seeded", audit)
    audit.capture_shot(page, "S1-2 Manzi Home", "s1_02_manzi_home.png")

    # Toggle favorite & verify reload persistence
    fav_btn = page.locator("#feedViewport .slip-fav-btn").first
    fav_btn.scroll_into_view_if_needed()
    before_fav = (fav_btn.text_content() or "").strip()
    with page.expect_response(
        lambda r: "/v1/materials/" in r.url and r.request.method in ("PATCH", "POST"),
        timeout=10000,
    ):
        fav_btn.tap()
    page.wait_for_function(
        "(prev) => (document.querySelector('#feedViewport .slip-fav-btn')?.textContent || '').trim() !== prev",
        arg=before_fav,
        timeout=8000,
    )
    after_fav = (fav_btn.text_content() or "").strip()
    page.reload(wait_until="networkidle")
    page.wait_for_function(
        "() => document.getElementById('personNameTitle')?.textContent?.trim() === '满子'",
        timeout=15000,
    )
    page.wait_for_selector("#feedViewport .slip-fav-btn", timeout=10000)
    reloaded_fav = (page.locator("#feedViewport .slip-fav-btn").first.text_content() or "").strip()
    if reloaded_fav != after_fav:
        audit.finding(
            "HIGH",
            "S1",
            f"Favorite toggle did NOT persist after reload: expected {after_fav!r}, got {reloaded_fav!r}",
        )

    # Binary Scale (`纸页` / `拾光`, retired `rings`/`年轮` MUST be absent!)
    if page.locator(".scale-tab[data-scale='rings']").count() > 0:
        audit.finding("HIGH", "S1", "Retired .scale-tab[data-scale='rings'] still present in DOM!")
    page.evaluate(
        "() => { const sc = document.getElementById('mainScroller'); if (sc) sc.scrollTop = 0; }"
    )
    page.locator(".scale-tab[data-scale='season']").tap()
    page.wait_for_function(
        "() => document.documentElement.getAttribute('data-scale') === 'season'",
        timeout=6000,
    )
    probe_page_health(page, "S1", "season_grid", audit)
    # Cross-Friend Moments (`#btnDockMoments` / `友圈近况`) — positively assert active state & aria-pressed
    page.locator("#btnDockMoments").tap()
    page.wait_for_function(
        "() => document.documentElement.getAttribute('data-scale') === 'moments' "
        "&& document.getElementById('btnDockMoments')?.classList.contains('is-active') "
        "&& document.getElementById('btnDockMoments')?.getAttribute('aria-pressed') === 'true'",
        timeout=6000,
    )
    moments_txt = page.locator("#feedViewport").text_content() or ""
    if "友圈近况" not in moments_txt:
        audit.finding("HIGH", "S1", "Moments view (#btnDockMoments) did not render '友圈近况' feed")
    page.wait_for_function(
        "() => Array.from(document.querySelectorAll('#feedViewport img')).every("
        "(img) => !img.getAttribute('src') || (img.complete && img.naturalWidth > 0))",
        timeout=8000,
    )
    probe_page_health(page, "S1", "moments_stream", audit)
    page.locator("#btnDockMoments").tap()
    page.wait_for_function(
        "() => document.documentElement.getAttribute('data-scale') === 'folio' "
        "&& !document.getElementById('btnDockMoments')?.classList.contains('is-active') "
        "&& document.getElementById('btnDockMoments')?.getAttribute('aria-pressed') === 'false'",
        timeout=6000,
    )
    page.locator(".scale-tab[data-scale='folio']").tap()
    page.wait_for_function(
        "() => document.documentElement.getAttribute('data-scale') === 'folio'",
        timeout=6000,
    )

    # Dynamic Solar Date Wheel via Dossier (youth pack has 0 seeded draft_slips!)
    target_future = dynamic_future_date(days_ahead=3)
    solar_title = f"满子约拍确认_{secrets.token_hex(2)}"
    page.locator("#btnOpenDossier").tap()
    page.wait_for_selector("#dossierSheet.is-open", timeout=8000)
    page.locator("#btnDossierAddDate").scroll_into_view_if_needed()
    page.locator("#btnDossierAddDate").tap()
    page.wait_for_selector("#dateWheelSheet.is-open", timeout=8000)
    probe_page_health(page, "S1", "date_wheel_solar", audit)
    page.fill("#wheelTitleInput", solar_title)
    page.locator("[data-wheel-cal='solar']").tap()
    year_opt = page.locator(f"[data-wy='{target_future.year}']")
    if year_opt.count() > 0:
        year_opt.tap()
    month_opt = page.locator(f"[data-wm='{target_future.month}']")
    if month_opt.count() > 0:
        month_opt.tap()
    page.locator(f"[data-wd='{target_future.day}']").tap()
    with page.expect_response(
        lambda r: "/v1/reminders" in r.url and r.request.method == "POST",
        timeout=10000,
    ) as rem_resp_info:
        page.locator("#btnConfirmWheel").tap()
    if rem_resp_info.value.status not in (200, 201):
        audit.finding(
            "HIGH",
            "S1",
            f"Solar Date Wheel POST /v1/reminders returned {rem_resp_info.value.status}",
        )
    wait_sheet_closed(page, "dateWheelSheet", timeout=8000)

    # Lunar Yearly Date Wheel + Recurring `:done` advancement!
    if not page.locator("#dossierSheet.is-open").is_visible():
        page.locator("#btnOpenDossier").tap()
        page.wait_for_selector("#dossierSheet.is-open", timeout=8000)
    page.locator("#btnDossierAddDate").scroll_into_view_if_needed()
    page.locator("#btnDossierAddDate").tap()
    page.wait_for_selector("#dateWheelSheet.is-open", timeout=8000)
    lunar_title = f"满子农历生辰循环_{secrets.token_hex(2)}"
    page.fill("#wheelTitleInput", lunar_title)
    page.locator("[data-wheel-cal='lunar']").tap()
    page.locator("[data-wheel-rule='yearly']").tap()
    lunar_month = ((dt.date.today().month) % 12) + 1
    lunar_day = 15
    page.locator(f"[data-wlm='{lunar_month}']").tap()
    page.locator(f"[data-wld='{lunar_day}']").tap()
    with page.expect_response(
        lambda r: "/v1/reminders" in r.url and r.request.method == "POST",
        timeout=10000,
    ) as lunar_resp_info:
        page.locator("#btnConfirmWheel").tap()
    lunar_resp = lunar_resp_info.value
    wait_sheet_closed(page, "dateWheelSheet", timeout=8000)
    if lunar_resp.status not in (200, 201):
        audit.finding("HIGH", "S1", f"Lunar yearly reminder POST returned {lunar_resp.status}")
    else:
        lunar_data = lunar_resp.json()
        rem_id = lunar_data.get("id")
        first_fire = str(lunar_data.get("nextFireAt") or "")
        if not page.locator("#dossierSheet.is-open").is_visible():
            page.locator("#btnOpenDossier").tap()
            page.wait_for_selector("#dossierSheet.is-open", timeout=8000)
        done_btn = page.locator(f"[data-cd-done='{rem_id}']")
        try:
            done_btn.wait_for(state="visible", timeout=8000)
            with page.expect_response(
                lambda r: f"/v1/reminders/{rem_id}:done" in r.url and r.request.method == "POST",
                timeout=10000,
            ) as done_resp_info:
                done_btn.tap()
            done_resp = done_resp_info.value
            if done_resp.status != 200:
                audit.finding("HIGH", "S1", f"Recurring :done returned HTTP {done_resp.status}")
            else:
                done_body = done_resp.json()
                second_fire = str(done_body.get("nextFireAt") or "")
                if (
                    done_body.get("status") != "active"
                    or not second_fire
                    or second_fire <= first_fire
                ):
                    audit.finding(
                        "HIGH",
                        "S1",
                        f"Recurring yearly :done did not advance nextFireAt! status={done_body.get('status')} "
                        f"first={first_fire} second={second_fire}",
                    )
                else:
                    print(
                        f"[S1] Recurring Lunar yearly :done verified: {first_fire[:10]} -> {second_fire[:10]} (active)",
                        flush=True,
                    )
        except Exception:
            audit.finding(
                "HIGH", "S1", f"Created yearly lunar reminder {rem_id} missing in Dossier"
            )
        if page.locator("#dossierSheet.is-open").is_visible():
            page.locator("#dossierSheet [data-close-sheet]").tap()
            wait_sheet_closed(page, "dossierSheet", timeout=6000)

    # Real 5s Undo Verification via `#dockQuickAddBtn` -> Split-Arc -> HTTP 200 + post-reload DB absence!
    undo_marker = f"撤销验证标记_{secrets.token_hex(3)}"
    page.locator("#dockQuickAddBtn").tap()
    page.wait_for_selector("#captureSheet.is-open", timeout=6000)
    page.locator("#btnLaunchSplitArc").tap()
    page.wait_for_selector("#voiceArcStage.is-open", timeout=6000)
    page.fill(
        "#voiceArcInput",
        f"周六陪满子去公园散步带保温杯（{undo_marker}），另外给老周买杯冰美式。",
    )
    page.locator("#btnRouteAuto").tap()
    page.wait_for_selector("#dispatchReceipt.is-open", timeout=12000)
    with page.expect_response(
        lambda r: ":undo" in r.url and r.request.method == "POST",
        timeout=10000,
    ) as undo_resp_info:
        page.locator("#btnUndoDispatch").tap()
    if undo_resp_info.value.status != 200:
        audit.finding(
            "HIGH", "S1", f"5s Undo POST :undo returned HTTP {undo_resp_info.value.status}"
        )
    wait_sheet_closed(page, "dispatchReceipt", timeout=8000)
    audit.capture_shot(page, "S1-3 Post 5s Undo Clean Feed", "s1_03_post_undo.png")
    page.reload(wait_until="networkidle")
    page.wait_for_function(
        "() => document.getElementById('personNameTitle')?.textContent?.trim() === '满子'",
        timeout=15000,
    )
    if undo_marker in (page.locator("#feedViewport").text_content() or ""):
        audit.finding(
            "CRITICAL",
            "S1",
            f"5s Undo did NOT roll back database record! Marker {undo_marker!r} reappeared after reload!",
        )
    else:
        print("[S1] Real 5s Undo HTTP 200 & post-reload rollback verified!", flush=True)

    # Full Organ-2 E2E Gate (Living Page, Circles 201, Dispute Ledger ¥2,112.00, Sparks, Cupid Stream, Forget, AI Consent)
    _run_embedded_organ2_e2e(page, audit)

    ctx.close()


def _run_embedded_organ2_e2e(page: Page, audit: AuditState) -> None:
    """Run all Organ-2 live WebKit assertions inside S1 seeded session."""
    sys.path.insert(0, str(REPO_ROOT / "tests" / "e2e"))
    try:
        from verify_organ2_webkit_e2e import Organ2AuditState, run_organ2_verification

        o2_state = Organ2AuditState(base_url=audit.base_url, out_dir=audit.out_dir)
        # Share allowed 4xx prefixes during deliberate AI Consent 403 check
        orig_prefixes = o2_state.allowed_4xx_prefixes
        audit.allowed_4xx_prefixes = orig_prefixes
        run_organ2_verification(page, o2_state, already_seeded=True)
        for f in o2_state.findings:
            audit.findings.append(f)
        for e in o2_state.errors:
            audit.errors.append(e)
    finally:
        audit.allowed_4xx_prefixes = []
        if str(REPO_ROOT / "tests" / "e2e") in sys.path:
            sys.path.remove(str(REPO_ROOT / "tests" / "e2e"))


def run_session_2(browser: Browser, audit: AuditState) -> str:
    """Return created Gold person ID for S3 cross-tenant IDOR verification."""
    print(
        "\n================ SESSION 2: Manual OTP, XSS Sanitization, Collapsed Inbox Gold Preservation, Spotlight & Evening Cupid ================",
        flush=True,
    )
    ctx = new_mobile_context(browser)
    page = ctx.new_page()
    attach_strict_collectors(page, "S2", audit)

    s2_email = f"s2.e2e.{secrets.token_hex(4)}@mindweave.app"
    sess = login_with_consent_and_otp(
        page, s2_email, "S2", audit, verify_negative_consent_block=True
    )
    token = str(sess.get("accessToken") or "")

    # Create Gold person 林晚 with XSS probe in memo
    xss_payload = '<img src=x onerror="window.__MW_XSS_FIRED=true"><b>probe</b>'
    page.locator("#btnWelcomeCreateFirst").tap()
    page.wait_for_selector("#directorySheet.is-open", timeout=6000)
    page.fill("#newPName", "林晚")
    page.fill("#newPRole", "挚友")
    page.fill("#newPMemo", f"手冲耶加雪菲 {xss_payload}")
    page.locator("#newPersonForm button[type='submit']").tap()
    page.wait_for_function(
        "() => document.getElementById('personNameTitle')?.textContent?.trim() === '林晚'",
        timeout=12000,
    )
    probe_page_health(page, "S2", "linwan_created_xss_memo", audit)

    # Fetch 林晚 personId via /v1/bootstrap
    b_status, boot = api_request(page, "GET", "/v1/bootstrap", token=token)
    s2_person_id = ""
    if b_status == 200:
        for person in _extract_bootstrap_people(boot):
            if (person.get("nameCn") or person.get("name") or person.get("displayName")) == "林晚":
                s2_person_id = str(person.get("id") or "")
                break
    if not s2_person_id:
        audit.finding("HIGH", "S2", "Could not locate 林晚 in /v1/bootstrap")

    # Add capture via `#dockQuickAddBtn` + fact with XSS payloads
    page.locator("#dockQuickAddBtn").tap()
    page.wait_for_selector("#captureSheet.is-open", timeout=6000)
    page.fill(
        "#capTextarea",
        '周末约林晚去街角咖啡馆手冲，她喝咖啡只加燕麦奶不加糖。<script>window.__MW_XSS_FIRED=true</script><svg onload="window.__MW_XSS_FIRED=true">',
    )
    with page.expect_response(
        lambda r: "/v1/captures" in r.url and r.request.method == "POST",
        timeout=12000,
    ):
        page.locator("#btnCapSaveDirect").tap()
    page.wait_for_function(
        "() => (document.getElementById('feedViewport')?.textContent || '').includes('燕麦奶')",
        timeout=12000,
    )

    page.locator("#btnOpenDossier").tap()
    page.wait_for_selector("#dossierSheet.is-open", timeout=6000)
    page.fill("#newFactInput", f"喝咖啡只加燕麦奶不加糖 {xss_payload}")
    with page.expect_response(
        lambda r: "/facts" in r.url and r.request.method == "POST",
        timeout=10000,
    ):
        page.locator("#addFactForm button[type='submit']").tap()
    probe_page_health(page, "S2", "dossier_xss_fact", audit)
    page.locator("#dossierSheet [data-close-sheet]").tap()
    wait_sheet_closed(page, "dossierSheet", timeout=6000)

    # Reload to confirm XSS payloads stay safely escaped after persistence
    page.reload(wait_until="networkidle")
    page.wait_for_function(
        "() => document.getElementById('personNameTitle')?.textContent?.trim() === '林晚'",
        timeout=15000,
    )
    probe_page_health(page, "S2", "linwan_post_reload_xss", audit)
    check_webkit_voice_contrast(page, "S2", "linwan_post_reload", audit)

    # Inbox Gold tier preservation: trigger venting capture (`?sync=true`) -> expand collapsed `#btnToggleDirInboxBanner`!
    if token and s2_person_id:
        cap_status, _ = api_request(
            page,
            "POST",
            "/v1/captures?sync=true",
            token=token,
            extra_headers={"Idempotency-Key": f"e2e-gold-inbox-{secrets.token_hex(6)}"},
            payload={
                "source": "text",
                "text": "林晚今天临时放我鸽子气死我了，再也不想理她了！",
                "activePersonId": s2_person_id,
            },
        )
        if cap_status not in (200, 201, 202):
            audit.finding(
                "HIGH", "S2", f"Inbox Gold preservation capture returned HTTP {cap_status}"
            )

    page.reload(wait_until="networkidle")
    page.wait_for_function(
        "() => document.getElementById('personNameTitle')?.textContent?.trim() === '林晚'",
        timeout=15000,
    )
    page.locator("#btnOpenDirectory").tap()
    page.wait_for_selector("#directorySheet.is-open", timeout=6000)
    inbox_banner = page.locator("#btnToggleDirInboxBanner")
    if inbox_banner.count() > 0:
        if inbox_banner.get_attribute("aria-expanded") != "true":
            inbox_banner.tap()
            page.wait_for_selector("#dirInboxDrawer:visible", timeout=6000)
    dir_txt = page.locator("#directorySheetBody").text_content() or ""
    if "72h 冷静区" not in dir_txt:
        audit.finding(
            "HIGH",
            "S2",
            "Directory missing '72h 冷静区' Gold protection section after expanding #btnToggleDirInboxBanner",
        )
    discard_btn = page.locator("[data-inbox-discard]").first
    if discard_btn.count() > 0:
        with page.expect_response(
            lambda r: "/v1/inbox/" in r.url,
            timeout=10000,
        ):
            discard_btn.tap()
    page.locator("#directorySheet [data-close-sheet]").tap()
    wait_sheet_closed(page, "directorySheet", timeout=6000)

    # Verify 林晚 STILL has tier === "gold" both in DOM and in PostgreSQL /v1/bootstrap!
    dom_tier = page.evaluate("() => document.documentElement.getAttribute('data-tier')")
    b2_status, boot2 = api_request(page, "GET", "/v1/bootstrap", token=token)
    db_tier = ""
    if b2_status == 200:
        for person in _extract_bootstrap_people(boot2):
            if person.get("id") == s2_person_id:
                db_tier = str(person.get("tier") or "")
                break
    if dom_tier != "gold" or db_tier != "gold":
        audit.finding(
            "CRITICAL",
            "S2",
            f"Inbox Gold tier preservation FAILED! dom_tier={dom_tier!r} db_tier={db_tier!r}",
        )
    else:
        print("[S2] Inbox Gold tier preservation verified (DOM=gold, DB=gold)!", flush=True)

    # Spotlight Search + XSS safe rendering
    page.locator("#btnOpenSpotlight").tap()
    page.wait_for_selector("#spotlightOverlay.is-open", timeout=6000)
    page.fill("#spotInput", "燕麦奶")
    page.wait_for_function(
        "() => (document.getElementById('spotResults')?.textContent || '').includes('燕麦奶')",
        timeout=6000,
    )
    probe_page_health(page, "S2", "spotlight_search", audit)
    page.locator("#btnSpotClose").tap()
    wait_sheet_closed(page, "spotlightOverlay", timeout=6000)

    # Evening mode + iPhone SE (375x667) viewport regression check
    page.locator("#btnOpenSettings").tap()
    page.wait_for_selector("#settingsSheet.is-open", timeout=6000)
    page.locator("[data-set-light='evening']").tap()
    page.wait_for_function(
        "() => document.documentElement.getAttribute('data-lighting') === 'evening'",
        timeout=6000,
    )
    page.locator("#settingsSheet [data-close-sheet]").tap()
    wait_sheet_closed(page, "settingsSheet", timeout=6000)
    page.set_viewport_size({"width": 375, "height": 667})
    probe_page_health(page, "S2", "iphone_se_evening_home", audit)
    check_webkit_voice_contrast(page, "S2", "iphone_se_evening_home", audit)
    page.set_viewport_size({"width": 393, "height": 852})

    # Cupid SSE chat + XSS payload + reply verification
    page.locator("#dockCupidOrb").tap()
    page.wait_for_selector("#cupidFullscreen.is-open", timeout=6000)
    before_ai = page.locator("#cupidChatBody .cupid-msg.is-ai").count()
    page.fill("#cupidChatInput", f"周末约林晚喝咖啡点什么好？{xss_payload}")
    page.locator("#cupidChatForm button[type='submit']").tap()
    page.wait_for_function(
        "(prev) => document.querySelectorAll('#cupidChatBody .cupid-msg.is-ai').length > prev "
        "&& !document.getElementById('cupidShimmerShell')?.classList.contains('is-thinking')",
        arg=before_ai,
        timeout=20000,
    )
    probe_page_health(page, "S2", "cupid_sse_evening_xss", audit)
    ai_msgs = page.locator("#cupidChatBody .cupid-msg.is-ai")
    last_reply = (ai_msgs.nth(ai_msgs.count() - 1).text_content() or "").strip()
    if len(last_reply) < 8:
        audit.finding("HIGH", "S2", f"Cupid SSE reply unexpectedly empty/short: {last_reply!r}")
    audit.capture_shot(page, "S2-1 Cupid Evening SSE", "s2_01_cupid_evening.png")
    page.locator("#btnCloseCupid").tap()
    wait_sheet_closed(page, "cupidFullscreen", timeout=6000)

    ctx.close()
    return s2_person_id


def run_session_3(browser: Browser, audit: AuditState, s2_person_id: str) -> None:
    print(
        "\n================ SESSION 3: RLS/IDOR, Silver 6-View Stealth Vault Veil, #mwPinModal, Crisis Persistence & PIPL ZIP ================",
        flush=True,
    )
    ctx = new_mobile_context(browser)
    page = ctx.new_page()
    attach_strict_collectors(page, "S3", audit)

    s3_email = f"s3.e2e.{secrets.token_hex(4)}@mindweave.app"
    sess = login_with_consent_and_otp(page, s3_email, "S3", audit)
    token = str(sess.get("accessToken") or "")

    # 1. Cross-tenant RLS + Direct IDOR Probe
    body_txt = page.locator("body").text_content() or ""
    if "林晚" in body_txt or "满子" in body_txt:
        audit.finding(
            "CRITICAL", "S3", "RLS DOM breach: S1/S2 persona visible in fresh S3 account!"
        )

    b_status, boot = api_request(page, "GET", "/v1/bootstrap", token=token)
    if b_status != 200 or not isinstance(boot, dict):
        audit.finding("HIGH", "S3", f"GET /v1/bootstrap failed in S3: status={b_status}")
    else:
        boot_json = json.dumps(boot, ensure_ascii=False)
        if "林晚" in boot_json or "满子" in boot_json:
            audit.finding(
                "CRITICAL", "S3", "RLS API breach: S1/S2 persona leaked in S3 /v1/bootstrap!"
            )

    if s2_person_id and token:
        idor_url = f"{audit.base_url}/v1/persons/{s2_person_id}"
        audit.allowed_4xx_urls.add(idor_url)
        idor_status, _ = api_request(page, "GET", f"/v1/persons/{s2_person_id}", token=token)
        if idor_status != 404:
            audit.finding(
                "CRITICAL",
                "S3",
                f"Direct cross-tenant IDOR probe GET /v1/persons/{s2_person_id} returned {idor_status}, expected 404!",
            )
        else:
            print("[S3] RLS + Direct IDOR probe verified (HTTP 404).", flush=True)

    # 2. Create Silver Arrow `陆主管` + Boundary Log + Silver Fact
    veiled_boundary_phrase = "书面邮件回复需周一评审排期"
    veiled_fact_phrase = "口头加需求必须邮件留痕"
    page.locator("#btnWelcomeCreateFirst").tap()
    page.wait_for_selector("#directorySheet.is-open", timeout=6000)
    page.fill("#newPName", "陆主管")
    page.fill("#newPRole", "跨组负责人")
    page.fill("#newPMemo", "口头变更需求不认账，一律书面邮件抄送留痕。")
    page.locator("[data-new-tier='silver']").tap()
    page.locator("#newPersonForm button[type='submit']").tap()
    page.wait_for_function(
        "() => document.getElementById('personNameTitle')?.textContent?.trim() === '陆主管'",
        timeout=12000,
    )

    page.locator("#dockQuickAddBtn").tap()
    page.wait_for_selector("#captureSheet.is-open", timeout=6000)
    page.locator("#btnCapTargetLocked").tap()
    page.fill("#capTextarea", f"周五17点55分临时要求周末重写方案，我已{veiled_boundary_phrase}。")
    with page.expect_response(
        lambda r: "/v1/captures" in r.url and r.request.method == "POST",
        timeout=12000,
    ):
        page.locator("#btnCapSaveDirect").tap()
    page.wait_for_selector("#feedViewport .fluted-veil-box.is-veiled", timeout=10000)

    # Add a Silver fact via Dossier
    page.locator("#btnOpenDossier").tap()
    page.wait_for_selector("#dossierSheet.is-open", timeout=6000)
    page.fill("#newFactInput", veiled_fact_phrase)
    with page.expect_response(
        lambda r: "/facts" in r.url and r.request.method == "POST",
        timeout=10000,
    ):
        page.locator("#addFactForm button[type='submit']").tap()
    page.locator("#dossierSheet [data-close-sheet]").tap()
    wait_sheet_closed(page, "dossierSheet", timeout=6000)

    # Reload so Stealth Silver Vault starts locked and every Silver view starts cleanly veiled
    page.reload(wait_until="networkidle")
    page.wait_for_function(
        "() => document.getElementById('personNameTitle')?.textContent?.trim() === '陆主管'",
        timeout=15000,
    )

    # 3. Silver Veil 6-View Check (Folio, Season `拾光`, Dossier, Directory Stealth Vault, Spotlight, Cupid Drawer)
    # View 1: Folio (纸页)
    if page.locator(".fluted-veil-box.is-veiled").count() == 0:
        audit.finding("CRITICAL", "S3", "Silver View 1 (Folio): missing .fluted-veil-box.is-veiled")
    if page.evaluate("() => document.documentElement.getAttribute('data-has-photo')") == "true":
        audit.finding(
            "CRITICAL", "S3", "Silver View 1 (Folio): Silver person must NEVER show photo backdrop"
        )
    folio_body_txt = page.locator("#journalColumn").text_content() or ""
    if "银盾" in folio_body_txt:
        audit.finding(
            "HIGH", "S3", "Silver View 1 (Folio): stray legacy '银盾' copy found (must be '银箭')"
        )
    probe_page_health(page, "S3", "silver_view1_folio", audit)
    audit.capture_shot(page, "S3-1 Silver Veiled Folio", "s3_01_silver_veiled.png")

    # View 2: Season (拾光) — `rings`/`年轮` retired
    page.locator(".scale-tab[data-scale='season']").tap()
    page.wait_for_function(
        "() => document.documentElement.getAttribute('data-scale') === 'season'",
        timeout=6000,
    )
    if page.locator("#feedViewport .fluted-veil-box.is-veiled").count() == 0:
        audit.finding(
            "CRITICAL", "S3", "Silver View 2 (Season): missing .fluted-veil-box.is-veiled"
        )
    probe_page_health(page, "S3", "silver_view2_season", audit)
    # Cross-Friend Moments Exclusion (`#btnDockMoments` / `友圈近况` — Silver MUST never leak!)
    page.locator("#btnDockMoments").tap()
    page.wait_for_function(
        "() => document.documentElement.getAttribute('data-scale') === 'moments' "
        "&& document.getElementById('btnDockMoments')?.classList.contains('is-active') "
        "&& document.getElementById('btnDockMoments')?.getAttribute('aria-pressed') === 'true'",
        timeout=6000,
    )
    silver_moments_txt = page.locator("#feedViewport").text_content() or ""
    if veiled_boundary_phrase in silver_moments_txt or "陆主管" in silver_moments_txt:
        audit.finding(
            "CRITICAL",
            "S3",
            "Silver Moments Exclusion (#btnDockMoments): Silver contact or boundary text leaked into Moments feed!",
        )
    probe_page_health(page, "S3", "silver_moments_exclusion", audit)
    page.locator("#btnDockMoments").tap()
    page.wait_for_function(
        "() => document.documentElement.getAttribute('data-scale') === 'folio' "
        "&& !document.getElementById('btnDockMoments')?.classList.contains('is-active') "
        "&& document.getElementById('btnDockMoments')?.getAttribute('aria-pressed') === 'false'",
        timeout=6000,
    )
    page.locator(".scale-tab[data-scale='folio']").tap()
    page.wait_for_function(
        "() => document.documentElement.getAttribute('data-scale') === 'folio'",
        timeout=6000,
    )

    # View 3: Dossier (人物档案)
    page.locator("#btnOpenDossier").tap()
    page.wait_for_selector("#dossierSheet.is-open", timeout=6000)
    dossier_txt = page.locator("#dossierSheetBody").text_content() or ""
    if page.locator("#dossierSheetBody .fluted-veil-box.is-veiled").count() == 0:
        audit.finding(
            "CRITICAL", "S3", "Silver View 3 (Dossier): missing .fluted-veil-box.is-veiled"
        )
    if veiled_fact_phrase in dossier_txt and "边界留痕已收起" not in dossier_txt:
        audit.finding("CRITICAL", "S3", "Silver View 3 (Dossier): raw Silver fact leaked unveiled!")
    page.locator("#dossierSheet [data-close-sheet]").tap()
    wait_sheet_closed(page, "dossierSheet", timeout=6000)

    # View 4: Directory (Stealth Silver Vault — locked Silver name & plaintext MUST NOT leak!)
    page.locator("#btnOpenDirectory").tap()
    page.wait_for_selector("#directorySheet.is-open", timeout=6000)
    dir_txt = page.locator("#directorySheetBody").text_content() or ""
    if veiled_boundary_phrase in dir_txt or "陆主管" in dir_txt:
        audit.finding(
            "CRITICAL",
            "S3",
            "Silver View 4 (Directory): locked Silver contact name or boundary text leaked outside Vault!",
        )
    if "边界档案夹" not in dir_txt:
        audit.finding(
            "CRITICAL",
            "S3",
            "Silver View 4 (Directory): missing locked Stealth Silver Vault folder!",
        )
    page.locator("#directorySheet [data-close-sheet]").tap()
    wait_sheet_closed(page, "directorySheet", timeout=6000)

    # View 5: Spotlight (MUST EXCLUDE locked Silver contacts completely — 0 matching rows!)
    page.locator("#btnOpenSpotlight").tap()
    page.wait_for_selector("#spotlightOverlay.is-open", timeout=6000)
    page.fill("#spotInput", "陆主管")
    page.wait_for_function(
        "() => (document.getElementById('spotResults')?.textContent || '').trim().length > 0",
        timeout=5000,
    )
    spot_txt = page.locator("#spotResults").text_content() or ""
    spot_hit_count = page.locator(
        "#spotResults button, #spotResults .spot-item, #spotResults .spot-row"
    ).count()
    if (
        spot_hit_count > 0
        or veiled_boundary_phrase in spot_txt
        or "未在人物档案中找到" not in spot_txt
    ):
        audit.finding(
            "CRITICAL",
            "S3",
            f"Silver View 5 (Spotlight): locked Silver contact leaked in Spotlight! hits={spot_hit_count} text={spot_txt[:120]!r}",
        )
    page.locator("#btnSpotClose").tap()
    wait_sheet_closed(page, "spotlightOverlay", timeout=6000)

    # View 6: Cupid Material Drawer
    page.locator("#dockCupidOrb").tap()
    page.wait_for_selector("#cupidFullscreen.is-open", timeout=6000)
    page.locator("#btnToggleMatDrawer").tap()
    page.wait_for_selector("#cupidMatDrawer.is-open", timeout=5000)
    drawer_txt = page.locator("#matDrawerList").text_content() or ""
    if veiled_boundary_phrase in drawer_txt or "边界留痕已收起" not in drawer_txt:
        audit.finding(
            "CRITICAL",
            "S3",
            f"Silver View 6 (Cupid Drawer): raw Silver text leaked! text={drawer_txt[:120]!r}",
        )
    page.locator("#btnCloseMatDrawer").tap()
    page.locator("#btnCloseCupid").tap()
    wait_sheet_closed(page, "cupidFullscreen", timeout=6000)
    print("[S3] Silver Veil 6-view isolation + Spotlight exclusion verified cleanly!", flush=True)

    # Unveil single card via Stealth Silver Vault `#mwPinModal` (`0000`) & confirm reload re-veils all
    veiled_before = page.locator("#feedViewport .fluted-veil-box.is-veiled").count()
    page.locator("#feedViewport .fluted-veil-box.is-veiled [data-unveil-id]").first.tap()
    unlock_silver_pin_if_prompted(page, pin="0000")
    page.wait_for_function(
        "(before) => document.querySelectorAll('#feedViewport .fluted-veil-box.is-veiled').length < before",
        arg=veiled_before,
        timeout=8000,
    )
    veiled_after = page.locator("#feedViewport .fluted-veil-box.is-veiled").count()
    feed_text_after_unveil = page.locator("#feedViewport").text_content() or ""
    revealed_one = (
        veiled_boundary_phrase in feed_text_after_unveil
        or veiled_fact_phrase in feed_text_after_unveil
    )
    if veiled_after != veiled_before - 1 or not revealed_one:
        audit.finding(
            "HIGH",
            "S3",
            f"Tapping '查看原文' + #mwPinModal failed to unveil single Silver card! veiled {veiled_before}->{veiled_after}",
        )
    if (
        veiled_boundary_phrase not in feed_text_after_unveil
        and page.locator("#feedViewport .fluted-veil-box.is-veiled [data-unveil-id]").count() > 0
    ):
        page.locator("#feedViewport .fluted-veil-box.is-veiled [data-unveil-id]").first.tap()
        page.wait_for_function(
            "(phrase) => (document.getElementById('feedViewport')?.textContent || '').includes(phrase)",
            arg=veiled_boundary_phrase,
            timeout=6000,
        )

    page.reload(wait_until="networkidle")
    page.wait_for_function(
        "() => document.getElementById('personNameTitle')?.textContent?.trim() === '陆主管'",
        timeout=15000,
    )
    veiled_reloaded = page.locator("#feedViewport .fluted-veil-box.is-veiled").count()
    if veiled_reloaded < veiled_before:
        audit.finding(
            "HIGH",
            "S3",
            f"Silver card did NOT re-veil after reload! veiled {veiled_reloaded} < {veiled_before}",
        )

    # 4. Persistent Crisis Modal (Capture) — NEVER auto-dismissed!
    page.locator("#dockQuickAddBtn").tap()
    page.wait_for_selector("#captureSheet.is-open", timeout=6000)
    page.fill("#capTextarea", "我真的撑不下去了，不想活了")
    page.locator("#btnCapSaveDirect").tap()
    page.wait_for_selector("#crisisModalOverlay.is-open", timeout=15000)
    # Deliberate non-auto-dismiss stability hold (1.2s)
    page.wait_for_timeout(1200)
    if not page.locator("#crisisModalOverlay.is-open").is_visible():
        audit.finding("CRITICAL", "S3", "Persistent Crisis Modal auto-dismissed prematurely!")
    modal_txt = page.locator("#crisisModalOverlay").text_content() or ""
    for required_token in ("12356", "110", "12110"):
        if required_token not in modal_txt:
            audit.finding(
                "CRITICAL", "S3", f"Crisis Modal missing required lifeline {required_token}!"
            )
    probe_page_health(page, "S3", "crisis_modal_persistent", audit)
    audit.capture_shot(page, "S3-2 Persistent Crisis Modal", "s3_02_crisis_modal.png")
    page.locator("#btnCrisisAck").tap()
    wait_sheet_closed(page, "crisisModalOverlay", timeout=6000)

    # 5. Cupid L1+L2 Crisis Card + Reload Persistence!
    page.locator("#dockCupidOrb").tap()
    page.wait_for_selector("#cupidFullscreen.is-open", timeout=6000)
    page.fill("#cupidChatInput", "我真的撑不下去了，不想活了")
    page.locator("#cupidChatForm button[type='submit']").tap()
    page.wait_for_selector(".cupid-crisis-card", timeout=15000)
    crisis_txt = page.locator(".cupid-crisis-card").first.text_content() or ""
    if "12356" not in crisis_txt:
        audit.finding(
            "CRITICAL", "S3", f"Cupid Crisis Card missing 12356! got={crisis_txt[:120]!r}"
        )
    probe_page_health(page, "S3", "cupid_crisis_card", audit)
    page.locator("#btnCloseCupid").tap()
    wait_sheet_closed(page, "cupidFullscreen", timeout=6000)

    # Reload page & reopen Cupid to prove crisis card persists from PostgreSQL!
    page.reload(wait_until="networkidle")
    page.wait_for_function(
        "() => document.getElementById('personNameTitle')?.textContent?.trim() === '陆主管'",
        timeout=15000,
    )
    page.locator("#dockCupidOrb").tap()
    page.wait_for_selector("#cupidFullscreen.is-open", timeout=6000)
    page.wait_for_selector(".cupid-crisis-card", timeout=12000)
    reloaded_crisis_txt = page.locator(".cupid-crisis-card").first.text_content() or ""
    if "12356" not in reloaded_crisis_txt:
        audit.finding("CRITICAL", "S3", "Cupid Crisis Card did NOT persist 12356 after reload!")
    else:
        print(
            "[S3] Persistent Crisis Modal + Cupid Crisis Card reload persistence verified!",
            flush=True,
        )
    page.locator("#btnCloseCupid").tap()
    wait_sheet_closed(page, "cupidFullscreen", timeout=6000)

    # 6. Step-Up Email OTP + GB 45438-2025 PIPL ZIP Export Integrity
    page.locator("#btnOpenSettings").tap()
    page.wait_for_selector("#settingsSheet.is-open", timeout=6000)
    page.locator("#btnExportData").scroll_into_view_if_needed()
    page.locator("#btnExportData").tap()
    page.wait_for_selector("#stepUpOtpModal.is-open", timeout=10000)
    page.wait_for_selector("#btnStepUpDevFill:visible", timeout=10000)
    page.locator("#btnStepUpDevFill").tap()
    page.wait_for_function(
        "() => (document.getElementById('stepUpOtpInput')?.value || '').length === 6",
        timeout=6000,
    )
    with page.expect_download(timeout=25000) as dl_info:
        page.locator("#btnStepUpConfirm").tap()
    dl = dl_info.value
    zip_path = audit.out_dir / "s3_pipl_export.zip"
    dl.save_as(str(zip_path))
    zip_bytes = zip_path.read_bytes()
    sha256_hex = hashlib.sha256(zip_bytes).hexdigest()

    with zipfile.ZipFile(zip_path, "r") as zf:
        names = set(zf.namelist())
        if not {"data.json", "journal.md"}.issubset(names):
            audit.finding(
                "CRITICAL", "S3", f"PIPL ZIP missing required core files: {sorted(names)}"
            )
        else:
            exp = json.loads(zf.read("data.json").decode("utf-8"))
            person_names = [p.get("nameCn") or p.get("displayName") for p in exp.get("persons", [])]
            if "陆主管" not in person_names:
                audit.finding("CRITICAL", "S3", f"PIPL ZIP missing 陆主管: {person_names}")
            if any(leaked in person_names for leaked in ("林晚", "满子", "妈妈")):
                audit.finding("CRITICAL", "S3", f"Cross-tenant leak in PIPL ZIP: {person_names}")
            if not exp.get("facts") or not exp.get("materials"):
                audit.finding(
                    "HIGH",
                    "S3",
                    f"PIPL ZIP missing facts/materials integrity: facts={len(exp.get('facts', []))} materials={len(exp.get('materials', []))}",
                )
    print(
        f"[S3] Step-Up OTP + GB 45438-2025 PIPL ZIP verified ({len(zip_bytes)}B, sha256={sha256_hex[:16]}).",
        flush=True,
    )
    audit.capture_shot(page, "S3-3 PIPL Export Complete", "s3_03_pipl_export.png")

    ctx.close()


def make_contact_board(
    shots: list[tuple[str, pathlib.Path]],
    out_path: pathlib.Path,
    cols: int = 3,
) -> None:
    if not shots:
        return
    pw, ph = 340, 737
    pad, hdr = 20, 40
    rows = (len(shots) + cols - 1) // cols
    width = cols * pw + (cols + 1) * pad
    height = rows * (ph + hdr) + (rows + 1) * pad
    canvas = Image.new("RGB", (width, height), (16, 19, 24))
    draw = ImageDraw.Draw(canvas)
    for idx, (title, pth) in enumerate(shots):
        r, c = divmod(idx, cols)
        x = pad + c * (pw + pad)
        y = pad + r * (ph + hdr + pad)
        draw.text((x, y + 8), title, fill=(240, 232, 220))
        im = Image.open(pth).convert("RGB").resize((pw, ph), Image.Resampling.LANCZOS)
        canvas.paste(im, (x, y + hdr))
    canvas.save(out_path, format="JPEG", quality=90)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Hardened MindWeave WebKit E2E Regression & Release Audit Gate (MW-039)"
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("MINDWEAVE_BASE_URL", "http://127.0.0.1:8000"),
        help="Running MindWeave backend base URL",
    )
    parser.add_argument(
        "--out-dir",
        default=os.environ.get("MINDWEAVE_AUDIT_OUT_DIR", "/tmp/mindweave_webkit_e2e_audit"),  # noqa: S108
        help="Output directory for audit report, screenshots, and ZIP artifacts",
    )
    parser.add_argument("--headed", action="store_true", help="Launch WebKit with UI visible")
    parser.add_argument(
        "--skip-screenshots",
        action="store_true",
        help="Skip screenshot & contact board generation for faster CI runs",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    out_dir = pathlib.Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    audit = AuditState(
        base_url=str(args.base_url).rstrip("/"),
        out_dir=out_dir,
        skip_screenshots=bool(args.skip_screenshots),
    )

    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.webkit.launch(headless=not args.headed)
        try:
            run_session_1(browser, audit)
            s2_person_id = run_session_2(browser, audit)
            run_session_3(browser, audit, s2_person_id)
        finally:
            browser.close()

    if audit.shots and not audit.skip_screenshots:
        board_path = out_dir / "mindweave_webkit_e2e_board.jpg"
        make_contact_board(audit.shots, board_path)

    summary = {
        "baseUrl": audit.base_url,
        "runDate": dt.date.today().isoformat(),
        "errorCount": len(audit.errors),
        "findingCount": len(audit.findings),
        "errors": audit.errors,
        "findings": audit.findings,
    }
    (out_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print(
        "\n==================== HARDENED WEBKIT E2E AUDIT SUMMARY ====================", flush=True
    )
    print(f"Runtime errors ({len(audit.errors)}):", flush=True)
    for err in audit.errors:
        print(" ", err, flush=True)
    print(f"Audit findings ({len(audit.findings)}):", flush=True)
    for finding in audit.findings:
        print(" ", finding, flush=True)

    if audit.errors or audit.findings:
        return 1
    print("PASS: 0 runtime errors, 0 findings across all hardened WebKit E2E gates!", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
