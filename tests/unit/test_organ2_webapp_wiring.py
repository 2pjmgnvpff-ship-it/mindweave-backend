"""Unit contract tests verifying Organ-2 webapp wiring & v16 / iOS WebKit redlines."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
WEBAPP_DIR = REPO_ROOT / "src" / "mindweave" / "webapp"
INDEX_HTML = WEBAPP_DIR / "index.html"
APP_MJS = WEBAPP_DIR / "scripts" / "app.mjs"
APP_CSS = WEBAPP_DIR / "styles" / "app.css"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_organ2_all_six_backend_apis_wired_in_webapp() -> None:
    """Verify all 6 Organ-2 capabilities are wired into the single-source-of-truth webapp."""
    js = _read(APP_MJS)
    html = _read(INDEX_HTML)

    # 1. Person Living Page (`GET/PATCH /v1/persons/{id}/living-page`)
    assert "/persons/${personId}/living-page" in js
    assert "/persons/${p.id}/living-page" in js
    assert "editLivingPageForm" in js
    assert "userPinnedOverrides" in js
    assert "relationshipArc" in js

    # 2. Proactive Sparks (`GET /v1/companion/sparks`, `POST /v1/companion/sparks/{id}/feedback`)
    assert "/companion/sparks?status=open" in js
    assert "/companion/sparks/${sparkId}/feedback" in js
    assert 'data-spark-act="engage"' in js
    assert 'data-spark-act="snooze"' in js
    assert 'data-spark-act="dismiss"' in js

    # 3. In-Chat Commentary Steps & Proposed Action Cards (`POST /v1/companion/action-cards/{id}:apply`)
    assert "evName === 'commentary'" in js
    assert "evName === 'action_card'" in js
    assert "payload.commentarySteps" in js
    assert "payload.proposedCards" in js
    assert "/companion/action-cards/${encodeURIComponent(cid)}:apply" in js
    assert "data-apply-card=" in js

    # 4. True Cryptographic Forget (`POST /v1/companion/forget`, dry-run preview + permanent scrub)
    assert 'id="mwForgetModal"' in html
    assert 'id="mwForgetTopicInput"' in html
    assert 'id="btnForgetExecute"' in html
    assert "/companion/forget" in js
    assert "dryRun: true" in js
    assert "dryRun: false" in js
    assert "btnCupidForgetTopic" in js
    assert "btnDossierForgetTopic" in js

    # 5. Friend Circles (`GET/POST /v1/circles`, `PATCH /v1/circles/{id}`)
    assert "/circles?discover=" in js
    assert "apiJson('/circles', { method: 'POST'" in js
    assert "/circles/${cid}" in js
    assert "dirCirclesSection" in js

    # 6. AI Processing Zero-Training Consent (`GET/PUT /v1/me/ai-consent`)
    assert "apiJson('/me/ai-consent')" in js
    assert "apiJson('/me/ai-consent', {" in js
    assert "method: 'PUT'" in js
    assert "btnToggleAiConsent" in js
    assert "GB 45438-2025" in js


def test_organ2_silver_shield_zero_leak_and_modal_lifecycle_invariants() -> None:
    """Verify Organ-2 UI obeys Silver Shield veiling, modal stack, status bar, orb pause, and logout wipe."""
    js = _read(APP_MJS)

    # Zero native blocking dialogs
    assert "window.confirm(" not in js
    assert "window.prompt(" not in js
    assert "window.alert(" not in js

    # Silver Shield veil guards Living Page inside Dossier & async fetch updates in-place
    lp_block = js.split("function buildDossierLivingPageInnerHtml(", 1)[1][:1500]
    assert "dossierVeiled ?" in lp_block
    assert "边界关系活页已收起" in lp_block
    assert "renderDossierLivingPageCard(cur)" in js

    # Silver Shield guards Proactive Sparks & Friend Circles
    sparks_block = js.split("const isSilverChat =", 1)[1][:500]
    assert "isSilverPerson(owner)" in sparks_block
    assert "!isSilverChat" in sparks_block
    circles_block = js.split('id="dirCirclesSection"', 1)[1][:2600]
    assert "!isSilverPerson(x)" in circles_block

    # `#mwForgetModal` integrated into modal stack, status bar, orb pause, Escape & logout reset
    modal_stack = js.split("const MODAL_STACK_ORDER = [", 1)[1].split("];", 1)[0]
    assert "'mwForgetModal'" in modal_stack
    assert js.count("getElementById('mwForgetModal')") >= 5

    reset_block = js.split("function resetAllAccountState()", 1)[1].split("\n}\n", 1)[0]
    for expected_reset in (
        "state.livingPagesByPerson.clear()",
        "state.sparks = []",
        "state.circles = []",
        "state.aiConsent = null",
        "closeForgetModal()",
    ):
        assert expected_reset in reset_block, f"resetAllAccountState missing {expected_reset}"


def test_organ2_css_mobile_ios_redlines_and_cache_version_bump() -> None:
    """Verify Organ-2 CSS honors 16px iOS input zoom prevention and hover media-query gating."""
    html = _read(INDEX_HTML)
    css = _read(APP_CSS)

    # Cache-bust query versions match across CSS & JS
    css_ver = re.search(r"/styles/app\.css\?v=(\d+)", html)
    js_ver = re.search(r"/scripts/app\.mjs\?v=(\d+)", html)
    assert css_ver is not None and js_ver is not None
    assert css_ver.group(1) == js_ver.group(1)
    assert int(css_ver.group(1)) >= 24

    # Organ-2 section CSS checks: 16px inputs, hover gated by `@media (hover: hover) and (pointer: fine)`
    organ2_css = css.split("Organ-2: Living Pages, Proactive Sparks", 1)[1]
    assert ".living-page-textarea" in organ2_css
    assert ".cupid-action-card-edit" in organ2_css
    assert ".mw-forget-input" in organ2_css
    assert "font-size: 16px;" in organ2_css
    assert "translateX(-50%)" not in organ2_css

    # Every `:hover` in the Organ-2 CSS block must live inside `@media (hover: hover) and (pointer: fine)`
    before_hover_mq = organ2_css.split("@media (hover: hover) and (pointer: fine)", 1)[0]
    assert ":hover" not in before_hover_mq
