#!/usr/bin/env python3
"""Standalone Live Organ-2 WebKit E2E Verification Gate (PG16 FORCE RLS).

Verifies all 6 Organ-2 features + P0/P1 UI regressions in real mobile WebKit (393x852):
  1. WebKit `.voice-seg` computed WCAG contrast check (>= 4.5:1, prevents white-on-cream P0-09)
  2. Person Living Page GET + PATCH persistence across page reload
  3. Proactive Sparks render + snooze feedback (`POST /v1/companion/sparks/{id}/feedback` -> 200)
  4. Cupid streaming SSE commentary / action-card & zero taboo pollution on user questions
  5. Two-step Cryptographic Forget (`dryRun: true` preview + `dryRun: false` scrub + reload absence)
  6. Rapid Chinese Friend Circle creation after `GET /v1/circles?discover=true` (HTTP 201, ZERO 409)
  7. AI Processing Consent revoke (`PUT /v1/me/ai-consent` -> 403 `ai_consent_required`) & re-enable (200)
  8. Silver Shield Dispute Ledger accurate sum (`¥2,112.00`, zero 3.48x overcount) via Stealth PIN
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import secrets
import sys
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from playwright.sync_api import Browser, BrowserContext, Page, Response

IOS_SAFARI_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_6 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.6 Mobile/15E148 Safari/604.1"
)


@dataclass
class Organ2AuditState:
    base_url: str
    out_dir: pathlib.Path
    findings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    allowed_4xx_prefixes: list[str] = field(default_factory=list)

    def finding(self, severity: str, check: str, msg: str) -> None:
        line = f"[{severity}] [Organ2:{check}] {msg}"
        self.findings.append(line)
        print(line, flush=True)

    def error(self, check: str, msg: str) -> None:
        line = f"[ERROR] [Organ2:{check}] {msg}"
        self.errors.append(line)
        print(line, flush=True)

    def ok(self, check: str, msg: str) -> None:
        print(f"[PASS] [Organ2:{check}] {msg}", flush=True)


def new_mobile_context(browser: Browser) -> BrowserContext:
    return browser.new_context(
        viewport={"width": 393, "height": 852},
        device_scale_factor=2,
        is_mobile=True,
        has_touch=True,
        user_agent=IOS_SAFARI_UA,
        locale="zh-CN",
    )


def attach_collectors(page: Page, state: Organ2AuditState) -> None:
    def on_console(msg: Any) -> None:
        if msg.type == "error":
            text = str(msg.text or "")
            if any(prefix in text for prefix in state.allowed_4xx_prefixes):
                return
            state.error("console", f"console.error: {text}")

    def on_pageerror(exc: Any) -> None:
        state.error("pageerror", f"uncaught pageerror: {exc}")

    def on_requestfailed(req: Any) -> None:
        failure = str(getattr(req, "failure", None) or "unknown")
        if "cancelled" in failure.lower() or "aborted" in failure.lower():
            return
        state.error("network", f"requestfailed: {req.method} {req.url} ({failure})")

    def on_response(resp: Response) -> None:
        if resp.status >= 500:
            state.error("http", f"HTTP {resp.status} {resp.request.method} {resp.url}")
        elif resp.status >= 400:
            if any(prefix in resp.url for prefix in state.allowed_4xx_prefixes):
                return
            state.error("http", f"Unexpected HTTP {resp.status} {resp.request.method} {resp.url}")

    page.on("console", on_console)
    page.on("pageerror", on_pageerror)
    page.on("requestfailed", on_requestfailed)
    page.on("response", on_response)


def get_access_token(page: Page) -> str:
    raw = page.evaluate(
        "() => window.localStorage.getItem('mw_v16_session') || window.localStorage.getItem('mw.session') || ''"
    )
    if not raw:
        return ""
    try:
        parsed = json.loads(raw)
        return str(parsed.get("accessToken") or "") if isinstance(parsed, dict) else ""
    except json.JSONDecodeError:
        return ""


def api_call(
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
    base = page.url.split("/#")[0].split("?")[0].rstrip("/")
    resp = page.request.fetch(
        f"{base}{path}",
        method=method,
        headers=headers,
        data=json.dumps(payload) if payload is not None else None,
    )
    try:
        body = resp.json()
    except Exception:
        body = resp.text()
    return resp.status, body


def unlock_silver_pin_if_open(page: Page, pin: str = "0000") -> bool:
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
    page.wait_for_function(
        "() => !document.getElementById('mwPinModal')?.classList.contains('is-open')",
        timeout=6000,
    )
    return True


def check_voice_seg_contrast(page: Page, state: Organ2AuditState, screen: str) -> None:
    """Measure real WebKit computed contrast ratio on visible `.voice-seg` / `.voice-transcript`."""
    results = page.evaluate(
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
          const checked = [];
          for (const el of nodes) {
            const r = el.getBoundingClientRect();
            if (r.width < 8 || r.height < 8) continue;
            if (!(el.textContent || '').trim()) continue;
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
            checked.push({
              text: (el.textContent || '').trim().slice(0, 28),
              fg: cs.color,
              ratio: Number(contrast(effFg, effBg).toFixed(2)),
              luma: document.documentElement.getAttribute('data-photo-luma') || '',
              transition: cs.transitionProperty || '',
            });
          }
          return checked;
        }"""
    )
    if not results:
        state.finding(
            "HIGH",
            "voice_contrast",
            f"[{screen}] No visible .voice-seg/.voice-transcript found to measure",
        )
        return
    min_item = min(results, key=lambda x: x["ratio"])
    if min_item["ratio"] < 4.5:
        state.finding(
            "CRITICAL",
            "voice_contrast",
            f"[{screen}] Low WebKit .voice-seg contrast ({min_item['ratio']}:1 < 4.5:1) on {min_item!r}",
        )
    else:
        state.ok(
            "voice_contrast",
            f"[{screen}] {len(results)} voice text elements verified (min contrast {min_item['ratio']}:1, luma={min_item['luma']!r})",
        )


def run_organ2_verification(
    page: Page, state: Organ2AuditState, *, already_seeded: bool = False
) -> None:
    """Execute full Organ-2 E2E verification against an authenticated session seeded with youth demo pack."""
    if not already_seeded:
        email = f"organ2.e2e.{secrets.token_hex(4)}@mindweave.app"
        page.goto(state.base_url, wait_until="networkidle")
        page.wait_for_selector("#authGateOverlay.is-open", timeout=12000)
        consent = page.locator("#authConsentCheckbox")
        if not consent.is_checked():
            consent.check()
        page.fill("#authEmailInput", email)
        page.locator("#btnRequestOtp").tap()
        page.wait_for_function(
            "() => (document.getElementById('authOtpInput')?.value || '').length === 6",
            timeout=12000,
        )
        page.locator("#btnVerifyOtp").tap()
        page.wait_for_selector("#emptyWelcomeStage.is-show", timeout=15000)
        page.locator("#btnLoadDemoPack").tap()
        page.wait_for_function(
            "() => document.getElementById('personNameTitle')?.textContent?.trim() === '满子' "
            "&& !document.getElementById('emptyWelcomeStage')?.classList.contains('is-show')",
            timeout=110000,
        )

    token = get_access_token(page)
    if not token:
        state.finding("CRITICAL", "auth", "Missing accessToken in localStorage")
        return

    # Ensure feed and bright-photo luma analysis settled before measuring contrast
    page.wait_for_selector("#feedViewport .slip-shell", timeout=10000)
    check_voice_seg_contrast(page, state, "manzi_home")

    # 1. Living Page GET + PATCH + reload persistence
    unique_pin = f"活页置顶核验_{secrets.token_hex(3)}"
    unique_arc = f"满子最近状态轻松舒展，周末准备一起逛展（{unique_pin}）。"
    page.locator("#btnOpenDossier").tap()
    page.wait_for_selector("#dossierSheet.is-open", timeout=8000)
    page.wait_for_selector("#btnDossierEditLivingPage", timeout=10000)
    page.locator("#btnDossierEditLivingPage").tap()
    page.wait_for_selector("#editLivingPageForm", timeout=6000)
    page.fill("#editLivingArcInput", unique_arc)
    page.fill("#editLivingPinsInput", unique_pin)
    with page.expect_response(
        lambda r: "/living-page" in r.url and r.request.method == "PATCH",
        timeout=12000,
    ) as lp_resp_info:
        page.locator("#btnSaveLivingPageEdit").tap()
    lp_resp = lp_resp_info.value
    if lp_resp.status != 200:
        state.finding(
            "CRITICAL", "living_page", f"PATCH /living-page returned HTTP {lp_resp.status}"
        )
    else:
        page.wait_for_function(
            "(marker) => (document.getElementById('dossierLivingPageCard')?.textContent || '').includes(marker)",
            arg=unique_pin,
            timeout=8000,
        )
        page.locator("#dossierSheet [data-close-sheet]").tap()
        page.wait_for_function(
            "() => !document.getElementById('dossierSheet')?.classList.contains('is-open')",
            timeout=6000,
        )
        page.reload(wait_until="networkidle")
        page.wait_for_function(
            "() => document.getElementById('personNameTitle')?.textContent?.trim() === '满子'",
            timeout=15000,
        )
        page.locator("#btnOpenDossier").tap()
        page.wait_for_selector("#dossierSheet.is-open", timeout=8000)
        try:
            page.wait_for_function(
                "(marker) => (document.getElementById('dossierLivingPageCard')?.textContent || '').includes(marker)",
                arg=unique_pin,
                timeout=10000,
            )
            state.ok(
                "living_page", f"PATCH /living-page persisted cleanly across reload ({unique_pin})"
            )
        except Exception:
            card_txt = page.locator("#dossierLivingPageCard").text_content() or ""
            state.finding(
                "HIGH",
                "living_page",
                f"Living Page PATCH did NOT persist after reload! card={card_txt[:140]!r}",
            )
        page.locator("#dossierSheet [data-close-sheet]").tap()
        page.wait_for_function(
            "() => !document.getElementById('dossierSheet')?.classList.contains('is-open')",
            timeout=6000,
        )

    # 2. Chinese Friend Circle creation (assert 201, ZERO 409!) immediately after discover=true
    page.locator("#btnOpenDirectory").tap()
    page.wait_for_selector("#directorySheet.is-open", timeout=8000)
    with page.expect_response(
        lambda r: "/v1/circles" in r.url and r.request.method == "GET",
        timeout=12000,
    ) as disc_resp_info:
        page.locator("#btnToggleDirCircles").tap()
    if disc_resp_info.value.status != 200:
        state.finding(
            "HIGH",
            "circles",
            f"GET /v1/circles?discover=true returned {disc_resp_info.value.status}",
        )

    for idx, circle_name in enumerate(("周末探店搭子", "深夜火锅小分队"), start=1):
        page.wait_for_selector("#btnToggleCreateCircle", timeout=8000)
        page.locator("#btnToggleCreateCircle").tap()
        page.wait_for_selector("#createCircleForm", timeout=6000)
        page.fill("#newCircleNameInput", circle_name)
        page.fill("#newCircleVibeInput", f"轻松不催酒的年轻人聚会圈 #{idx}")
        member_pills = page.locator("#newCircleMembersRow [data-circle-pick-member]")
        for m_idx in range(min(2, member_pills.count())):
            member_pills.nth(m_idx).tap()
        with page.expect_response(
            lambda r: r.url.rstrip("/").endswith("/v1/circles") and r.request.method == "POST",
            timeout=12000,
        ) as circle_resp_info:
            page.locator("#btnSubmitCreateCircle").tap()
        c_status = circle_resp_info.value.status
        if c_status != 201:
            state.finding(
                "CRITICAL",
                "circles",
                f"Chinese circle '{circle_name}' creation returned HTTP {c_status}, expected 201 (409 slug collision!)",
            )
        else:
            page.wait_for_function(
                "(nm) => (document.getElementById('dirCirclesDrawer')?.textContent || '').includes(nm)",
                arg=circle_name,
                timeout=8000,
            )
    state.ok("circles", "Rapid Chinese Friend Circle creation verified (2x HTTP 201, ZERO 409)")

    # 3. Silver Dispute Ledger accurate sum (`¥2,112.00`, NEVER `¥7,345.00`) on 室友赵凯
    page.locator("#btnToggleSilverVault").scroll_into_view_if_needed()
    page.locator("#btnToggleSilverVault").tap()
    if not unlock_silver_pin_if_open(page, pin="0000"):
        pin_inp = page.locator("#dirSilverPinInput")
        pin_inp.wait_for(state="visible", timeout=6000)
        pin_inp.fill("0000")
        page.locator("#dirSilverPinForm button[type='submit']").tap()
    page.wait_for_selector(".dir-silver-vault-list [data-pick-person]", timeout=8000)
    zhaokai_row = page.locator(".dir-silver-vault-list [data-pick-person]", has_text="赵凯").first
    if zhaokai_row.count() == 0:
        state.finding(
            "HIGH", "dispute_ledger", "Seeded Silver persona '室友赵凯' not found in Silver Vault"
        )
    else:
        zhaokai_row.tap()
        page.wait_for_function(
            "() => (document.getElementById('personNameTitle')?.textContent || '').includes('赵凯')",
            timeout=12000,
        )
        page.wait_for_selector("#btnSilverDisputeLedger", timeout=8000)
        with page.expect_response(
            lambda r: "/dispute-ledger" in r.url and r.request.method == "GET",
            timeout=12000,
        ) as ledger_resp_info:
            page.locator("#btnSilverDisputeLedger").tap()
        page.wait_for_selector("#mwDisputeLedgerModal.is-open", timeout=8000)
        page.wait_for_function(
            "() => (document.getElementById('disputeLedgerBody')?.textContent || '').includes('¥')",
            timeout=8000,
        )
        ledger_txt = page.locator("#disputeLedgerBody").text_content() or ""
        if ledger_resp_info.value.status != 200:
            state.finding(
                "HIGH",
                "dispute_ledger",
                f"GET /dispute-ledger returned {ledger_resp_info.value.status}",
            )
        elif "2,112.00" not in ledger_txt and "2112.00" not in ledger_txt:
            state.finding(
                "CRITICAL",
                "dispute_ledger",
                f"Silver Dispute Ledger sum inaccurate! Expected ¥2,112.00, got: {ledger_txt[:220]!r}",
            )
        elif "7,345" in ledger_txt or "7345" in ledger_txt:
            state.finding(
                "CRITICAL", "dispute_ledger", "Silver Dispute Ledger still overcounting to ¥7,345!"
            )
        elif "银盾" in ledger_txt:
            state.finding(
                "HIGH",
                "dispute_ledger",
                "Stray legacy '银盾' copy in Silver Dispute Ledger (must be canonical '银箭')",
            )
        else:
            state.ok("dispute_ledger", "Silver Dispute Ledger accurate sum verified (¥2,112.00)")
        page.locator("#mwDisputeLedgerModal [data-close-sheet]").tap()
        page.wait_for_function(
            "() => !document.getElementById('mwDisputeLedgerModal')?.classList.contains('is-open')",
            timeout=6000,
        )

    # Return to Gold persona 满子 for Sparks, Cupid Streaming, Forget, and AI Consent checks
    page.locator("#btnOpenDirectory").tap()
    page.wait_for_selector("#directorySheet.is-open", timeout=8000)
    page.locator("#dirPersonResultsMount [data-pick-person]", has_text="满子").first.tap()
    page.wait_for_function(
        "() => document.getElementById('personNameTitle')?.textContent?.trim() === '满子'",
        timeout=12000,
    )

    # 4. Proactive Sparks render & snooze (pick a daytime IANA timezone so CI never hits quiet hours 22:30-08:30,
    #    and seed a Gold contact whose latest life-story record is 5 days old -> deterministic `story_followup` spark!)
    from zoneinfo import ZoneInfo

    daytime_tz = "Asia/Shanghai"
    utc_now = dt.datetime.now(dt.UTC)
    for tz_cand in (
        "Asia/Shanghai",
        "Europe/London",
        "America/New_York",
        "America/Los_Angeles",
        "Pacific/Auckland",
    ):
        local_h = utc_now.astimezone(ZoneInfo(tz_cand)).hour
        if 10 <= local_h <= 20:
            daytime_tz = tz_cand
            break
    api_call(page, "PATCH", "/v1/me/preferences", token=token, payload={"timezone": daytime_tz})

    sp_status, sp_body = api_call(page, "GET", "/v1/companion/sparks?status=open", token=token)
    existing_sparks = sp_body.get("items", []) if isinstance(sp_body, dict) else []
    spark_target_name = "满子"
    if sp_status != 200 or not existing_sparks:
        p_status, p_body = api_call(
            page,
            "POST",
            "/v1/persons",
            token=token,
            extra_headers={"Idempotency-Key": f"organ2-spark-person-{secrets.token_hex(5)}"},
            payload={
                "nameCn": "小禾",
                "roleTag": "大学好友",
                "tier": "gold",
                "shortMemo": "一起逛展看独立电影的好朋友",
            },
        )
        if p_status in (200, 201) and isinstance(p_body, dict) and p_body.get("id"):
            xiaohe_id = str(p_body["id"])
            five_days_ago = (dt.date.today() - dt.timedelta(days=5)).isoformat()
            api_call(
                page,
                "POST",
                f"/v1/persons/{xiaohe_id}/materials",
                token=token,
                extra_headers={"Idempotency-Key": f"organ2-spark-mat-{secrets.token_hex(5)}"},
                payload={
                    "kind": "note",
                    "title": "小禾筹备插画个展",
                    "body": "小禾说她下周要交插画个展的最终布展方案，最近每天都在画室熬夜打磨灯光。",
                    "happenedOn": five_days_ago,
                },
            )
            spark_target_name = "小禾"
            page.reload(wait_until="networkidle")
            page.locator("#btnOpenDirectory").tap()
            page.wait_for_selector("#directorySheet.is-open", timeout=8000)
            page.locator(
                "#dirPersonResultsMount [data-pick-person]", has_text=spark_target_name
            ).first.tap()
            page.wait_for_function(
                "(nm) => document.getElementById('personNameTitle')?.textContent?.trim() === nm",
                arg=spark_target_name,
                timeout=12000,
            )

    page.locator("#dockCupidOrb").tap()
    page.wait_for_selector("#cupidFullscreen.is-open", timeout=8000)
    # Switch to Global Cupid scope (`🌐 全局友圈`) so ALL open non-Silver sparks render in `#cupidSparksStrip`
    global_tab = page.locator("#btnCupidScopeGlobal")
    if global_tab.is_visible():
        global_tab.tap()
        page.wait_for_function(
            "() => document.getElementById('cupidFullscreen')?.getAttribute('data-cupid-scope') === 'global'",
            timeout=6000,
        )
    try:
        page.wait_for_selector(".cupid-spark-card", timeout=10000)
        sparks_before = page.locator(".cupid-spark-card").count()
        with page.expect_response(
            lambda r: (
                "/companion/sparks/" in r.url
                and "/feedback" in r.url
                and r.request.method == "POST"
            ),
            timeout=10000,
        ) as spark_fb_info:
            page.locator(".cupid-spark-card [data-spark-act='snooze']").first.tap()
        if spark_fb_info.value.status != 200:
            state.finding(
                "HIGH",
                "sparks",
                f"Spark snooze feedback returned HTTP {spark_fb_info.value.status}",
            )
        else:
            page.wait_for_function(
                "(before) => document.querySelectorAll('.cupid-spark-card').length < before",
                arg=sparks_before,
                timeout=8000,
            )
            state.ok(
                "sparks",
                f"Proactive Sparks rendered ({sparks_before}, tz={daytime_tz}) and snooze returned HTTP 200",
            )
    except Exception as exc:
        state.finding("HIGH", "sparks", f"Proactive Sparks failed to render/snooze in Cupid: {exc}")

    # Return to single-person Cupid scope (`当前好友`) on 满子
    person_tab = page.locator("#btnCupidScopePerson")
    if person_tab.is_visible():
        person_tab.tap()
        page.wait_for_function(
            "() => document.getElementById('cupidFullscreen')?.getAttribute('data-cupid-scope') === 'person'",
            timeout=6000,
        )
    if spark_target_name != "满子":
        page.locator("#btnCloseCupid").tap()
        page.wait_for_function(
            "() => !document.getElementById('cupidFullscreen')?.classList.contains('is-open')",
            timeout=6000,
        )
        page.locator("#btnOpenDirectory").tap()
        page.wait_for_selector("#directorySheet.is-open", timeout=8000)
        page.locator("#dirPersonResultsMount [data-pick-person]", has_text="满子").first.tap()
        page.wait_for_function(
            "() => document.getElementById('personNameTitle')?.textContent?.trim() === '满子'",
            timeout=12000,
        )
        page.locator("#dockCupidOrb").tap()
        page.wait_for_selector("#cupidFullscreen.is-open", timeout=8000)

    # 5. Cupid streaming SSE contract (`delta` + `done` with `commentarySteps`/`proposedCards` + warm non-slop prose)
    sse_events: list[str] = []
    done_payloads: list[dict[str, Any]] = []

    def _capture_sse(resp: Response) -> None:
        if "/chat/stream" in resp.url and resp.status == 200:
            try:
                body_txt = resp.text()
                cur_ev = ""
                for line in body_txt.splitlines():
                    if line.startswith("event:"):
                        cur_ev = line.split(":", 1)[1].strip()
                        sse_events.append(cur_ev)
                    elif line.startswith("data:") and cur_ev == "done":
                        raw_d = line.split(":", 1)[1].strip()
                        parsed_d = json.loads(raw_d)
                        if isinstance(parsed_d, dict):
                            done_payloads.append(parsed_d)
            except Exception as exc:
                print(f"[Organ2:cupid_stream] SSE body read note: {exc}", flush=True)

    page.on("response", _capture_sse)
    before_ai_cnt = page.locator("#cupidChatBody .cupid-msg.is-ai").count()
    page.fill("#cupidChatInput", "帮我记一下满子最近很喜欢喝无糖桂花乌龙，下次见面带一杯。")
    page.locator("#cupidChatForm button[type='submit']").tap()
    page.wait_for_function(
        "(prev) => document.querySelectorAll('#cupidChatBody .cupid-msg.is-ai').length > prev "
        "&& !document.getElementById('cupidShimmerShell')?.classList.contains('is-thinking')",
        arg=before_ai_cnt,
        timeout=20000,
    )
    ai_bubbles = page.locator("#cupidChatBody .cupid-msg.is-ai")
    last_reply_txt = (ai_bubbles.nth(ai_bubbles.count() - 1).text_content() or "").strip()
    has_done_contract = bool(
        done_payloads
        and isinstance(done_payloads[-1].get("commentarySteps"), list)
        and isinstance(done_payloads[-1].get("proposedCards"), list)
    )
    if page.locator("#cupidChatBody [data-apply-card]").count() > 0:
        with page.expect_response(
            lambda r: "/companion/action-cards/" in r.url and ":apply" in r.url,
            timeout=10000,
        ) as apply_resp_info:
            page.locator("#cupidChatBody [data-apply-card]").first.tap()
        if apply_resp_info.value.status != 200:
            state.finding(
                "HIGH",
                "cupid_stream",
                f"Action card :apply returned HTTP {apply_resp_info.value.status}",
            )
        else:
            state.ok(
                "cupid_stream",
                f"Cupid SSE commentary/action_card streamed & applied (events={sorted(set(sse_events))})",
            )
    elif (
        "delta" in sse_events
        and "done" in sse_events
        and has_done_contract
        and len(last_reply_txt) >= 8
    ):
        if any(slop in last_reply_txt for slop in ("🎯 速览：", "💡 建议：", "📌 依据：")):
            state.finding(
                "HIGH",
                "cupid_stream",
                f"Robotic template slop in Cupid SSE reply: {last_reply_txt[:80]!r}",
            )
        else:
            state.ok(
                "cupid_stream",
                f"Cupid SSE streamed cleanly with Organ-2 done schema (events={sorted(set(sse_events))})",
            )
    else:
        state.finding(
            "HIGH",
            "cupid_stream",
            f"Cupid SSE missing delta/done Organ-2 schema (events={sorted(set(sse_events))}, done_ok={has_done_contract})",
        )

    # Also verify pure question does NOT pollute red taboos
    question_marker = f"这周末想约满子吃饭她有哪些忌口_{secrets.token_hex(2)}"
    before_q_cnt = page.locator("#cupidChatBody .cupid-msg.is-ai").count()
    page.fill("#cupidChatInput", f"{question_marker}？")
    page.locator("#cupidChatForm button[type='submit']").tap()
    page.wait_for_function(
        "(prev) => document.querySelectorAll('#cupidChatBody .cupid-msg.is-ai').length > prev "
        "&& !document.getElementById('cupidShimmerShell')?.classList.contains('is-thinking')",
        arg=before_q_cnt,
        timeout=20000,
    )
    page.locator("#btnCloseCupid").tap()
    page.wait_for_function(
        "() => !document.getElementById('cupidFullscreen')?.classList.contains('is-open')",
        timeout=6000,
    )
    home_txt = page.locator("#journalColumn").text_content() or ""
    if question_marker in home_txt:
        state.finding(
            "CRITICAL",
            "cupid_writeback",
            "User Cupid question polluted friend journal/taboo strip!",
        )
    else:
        state.ok("cupid_writeback", "Cupid question did NOT pollute friend journal or taboos")

    # 6. Two-step Cryptographic Forget (`dryRun: true` preview -> `dryRun: false` execute -> reload absent)
    forget_token = f"蓝莓焦糖布丁_{secrets.token_hex(3)}"
    page.locator("#dockQuickAddBtn").tap()
    page.wait_for_selector("#captureSheet.is-open", timeout=6000)
    page.locator("#btnCapTargetLocked").tap()
    page.fill("#capTextarea", f"今天下午和满子在安福路吃了{forget_token}，味道超级惊艳。")
    with page.expect_response(
        lambda r: "/v1/captures" in r.url and r.request.method == "POST",
        timeout=12000,
    ):
        page.locator("#btnCapSaveDirect").tap()
    page.wait_for_function(
        "(tok) => (document.getElementById('feedViewport')?.textContent || '').includes(tok)",
        arg=forget_token,
        timeout=12000,
    )

    page.locator("#btnOpenDossier").tap()
    page.wait_for_selector("#dossierSheet.is-open", timeout=8000)
    page.locator("#btnDossierForgetTopic").scroll_into_view_if_needed()
    page.locator("#btnDossierForgetTopic").tap()
    page.wait_for_selector("#mwForgetModal.is-open", timeout=8000)
    page.fill("#mwForgetTopicInput", forget_token)
    with page.expect_response(
        lambda r: "/v1/companion/forget" in r.url and r.request.method == "POST",
        timeout=12000,
    ) as dry_resp_info:
        page.locator("#btnForgetPreview").tap()
    if dry_resp_info.value.status != 200:
        state.finding(
            "CRITICAL", "forget", f"Forget dryRun returned HTTP {dry_resp_info.value.status}"
        )
    else:
        page.wait_for_selector("#mwForgetPreviewBox:visible", timeout=8000)
        page.wait_for_selector("#btnForgetExecute:visible", timeout=8000)
        with page.expect_response(
            lambda r: "/v1/companion/forget" in r.url and r.request.method == "POST",
            timeout=12000,
        ) as exec_resp_info:
            page.locator("#btnForgetExecute").tap()
        if exec_resp_info.value.status != 200:
            state.finding(
                "CRITICAL", "forget", f"Forget execute returned HTTP {exec_resp_info.value.status}"
            )
        else:
            page.wait_for_function(
                "() => !document.getElementById('mwForgetModal')?.classList.contains('is-open')",
                timeout=12000,
            )
            if page.locator("#dossierSheet.is-open").is_visible():
                page.locator("#dossierSheet [data-close-sheet]").tap()
            page.reload(wait_until="networkidle")
            page.wait_for_function(
                "() => document.getElementById('personNameTitle')?.textContent?.trim() === '满子'",
                timeout=15000,
            )
            after_feed = page.locator("#feedViewport").text_content() or ""
            if forget_token in after_feed:
                state.finding(
                    "CRITICAL",
                    "forget",
                    f"Forgotten topic {forget_token!r} reappeared after reload!",
                )
            else:
                state.ok(
                    "forget",
                    f"Two-step Forget dry-run + execute scrubbed {forget_token!r} across reload",
                )

    # 7. AI Processing Consent revoke -> 403 `ai_consent_required` + #cupidAiPausedBanner -> re-enable -> 200
    page.locator("#btnOpenSettings").tap()
    page.wait_for_selector("#settingsSheet.is-open", timeout=8000)
    page.locator("#btnToggleAiConsent").scroll_into_view_if_needed()
    with page.expect_response(
        lambda r: "/v1/me/ai-consent" in r.url and r.request.method == "PUT",
        timeout=10000,
    ) as revoke_resp_info:
        page.locator("#btnToggleAiConsent").tap()
    if revoke_resp_info.value.status != 200:
        state.finding(
            "CRITICAL",
            "ai_consent",
            f"PUT /v1/me/ai-consent revoke returned {revoke_resp_info.value.status}",
        )
    else:
        page.locator("#settingsSheet [data-close-sheet]").tap()
        page.wait_for_function(
            "() => !document.getElementById('settingsSheet')?.classList.contains('is-open')",
            timeout=6000,
        )
        state.allowed_4xx_prefixes.extend(
            ["/chat/stream", "/chat/messages", "/companion/sparks", "403"]
        )
        try:
            page.locator("#dockCupidOrb").tap()
            page.wait_for_selector("#cupidFullscreen.is-open", timeout=8000)
            page.wait_for_selector("#cupidAiPausedBanner", timeout=6000)
            b_status, boot = api_call(page, "GET", "/v1/bootstrap", token=token)
            manzi_id = ""
            if b_status == 200 and isinstance(boot, dict):
                people_map = boot.get("people") or {}
                if isinstance(people_map, dict):
                    for p in people_map.values():
                        if isinstance(p, dict) and (p.get("nameCn") or p.get("name")) == "满子":
                            manzi_id = str(p.get("id") or "")
                            break
            c_status, c_body = api_call(
                page,
                "POST",
                f"/v1/persons/{manzi_id}/chat/messages"
                if manzi_id
                else "/v1/companion/chat/messages",
                token=token,
                extra_headers={"Idempotency-Key": f"consent-check-{secrets.token_hex(4)}"},
                payload={"content": "现在撤回 AI 同意测试"},
            )
            sp_revoked_status, sp_revoked_body = api_call(
                page, "GET", "/v1/companion/sparks?status=open", token=token
            )
            body_str = json.dumps(c_body, ensure_ascii=False)
            sp_body_str = json.dumps(sp_revoked_body, ensure_ascii=False)
            if c_status != 403 or "ai_consent_required" not in body_str:
                state.finding(
                    "CRITICAL",
                    "ai_consent",
                    f"AI chat was NOT blocked after revoking AI consent! status={c_status} body={body_str[:180]}",
                )
            elif sp_revoked_status != 403 or "ai_consent_required" not in sp_body_str:
                state.finding(
                    "CRITICAL",
                    "ai_consent",
                    f"Sparks route was NOT blocked after revoking AI consent! status={sp_revoked_status}",
                )
            else:
                state.ok(
                    "ai_consent",
                    "Revoked AI consent enforced HTTP 403 ai_consent_required (chat + sparks) & rendered #cupidAiPausedBanner",
                )
            page.locator("#btnCloseCupid").tap()
            page.wait_for_function(
                "() => !document.getElementById('cupidFullscreen')?.classList.contains('is-open')",
                timeout=6000,
            )
        finally:
            state.allowed_4xx_prefixes.clear()

        # Re-enable AI consent and confirm Cupid works (HTTP 200) again
        page.locator("#btnOpenSettings").tap()
        page.wait_for_selector("#settingsSheet.is-open", timeout=8000)
        page.locator("#btnToggleAiConsent").scroll_into_view_if_needed()
        with page.expect_response(
            lambda r: "/v1/me/ai-consent" in r.url and r.request.method == "PUT",
            timeout=10000,
        ) as reenable_resp_info:
            page.locator("#btnToggleAiConsent").tap()
        if reenable_resp_info.value.status != 200:
            state.finding(
                "HIGH",
                "ai_consent",
                f"Re-enabling AI consent returned {reenable_resp_info.value.status}",
            )
        page.locator("#settingsSheet [data-close-sheet]").tap()
        page.wait_for_function(
            "() => !document.getElementById('settingsSheet')?.classList.contains('is-open')",
            timeout=6000,
        )
        page.locator("#dockCupidOrb").tap()
        page.wait_for_selector("#cupidFullscreen.is-open", timeout=8000)
        before_re_cnt = page.locator("#cupidChatBody .cupid-msg.is-ai").count()
        page.fill("#cupidChatInput", "周末给满子带点什么小零食好？")
        with page.expect_response(
            lambda r: "/chat/stream" in r.url and r.request.method == "POST",
            timeout=20000,
        ) as stream_ok_info:
            page.locator("#cupidChatForm button[type='submit']").tap()
        if stream_ok_info.value.status != 200:
            state.finding(
                "HIGH",
                "ai_consent",
                f"Cupid stream after re-enabling AI consent returned {stream_ok_info.value.status}",
            )
        else:
            page.wait_for_function(
                "(prev) => document.querySelectorAll('#cupidChatBody .cupid-msg.is-ai').length > prev "
                "&& !document.getElementById('cupidShimmerShell')?.classList.contains('is-thinking')",
                arg=before_re_cnt,
                timeout=20000,
            )
            state.ok("ai_consent", "Re-enabling AI consent restored Cupid SSE HTTP 200 cleanly")
        page.locator("#btnCloseCupid").tap()
        page.wait_for_function(
            "() => !document.getElementById('cupidFullscreen')?.classList.contains('is-open')",
            timeout=6000,
        )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="MindWeave Organ-2 Live WebKit E2E Verifier")
    parser.add_argument(
        "--base-url",
        default=os.environ.get("MINDWEAVE_BASE_URL", "http://127.0.0.1:18103"),
        help="Running MindWeave backend base URL",
    )
    parser.add_argument(
        "--out-dir",
        default=os.environ.get("MINDWEAVE_ORGAN2_OUT_DIR", "/tmp/mindweave_organ2_e2e"),  # noqa: S108
        help="Output directory for Organ-2 WebKit E2E summary JSON",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    out_dir = pathlib.Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    state = Organ2AuditState(base_url=str(args.base_url).rstrip("/"), out_dir=out_dir)

    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.webkit.launch(headless=True)
        ctx = new_mobile_context(browser)
        page = ctx.new_page()
        attach_collectors(page, state)
        try:
            run_organ2_verification(page, state, already_seeded=False)
        finally:
            ctx.close()
            browser.close()

    summary = {
        "baseUrl": state.base_url,
        "runDate": dt.date.today().isoformat(),
        "errorCount": len(state.errors),
        "findingCount": len(state.findings),
        "errors": state.errors,
        "findings": state.findings,
    }
    (out_dir / "organ2_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print("\n================ ORGAN-2 WEBKIT E2E SUMMARY ================", flush=True)
    print(f"Errors: {len(state.errors)} | Findings: {len(state.findings)}", flush=True)
    for err in state.errors:
        print(" ", err, flush=True)
    for finding in state.findings:
        print(" ", finding, flush=True)
    return 1 if (state.errors or state.findings) else 0


if __name__ == "__main__":
    sys.exit(main())
