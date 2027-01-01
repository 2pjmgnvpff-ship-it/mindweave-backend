"""Wave 3A Gate Tests: Ops/CI Hygiene, Non-Dirtying `make eval`, Atomic iOS WebBundle Sync,
Supabase Least-Privilege SQL Roles & iOS Scheme/Bridge P2 Fixes
(MW-092, MW-093, MW-094 [SQL], MW-095, MW-096, MW-126).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from evals import __main__ as evals_cli
from evals import runner as evals_runner

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
IOS_BRIDGE_DIR = REPO_ROOT / "ios" / "MindWeave" / "Bridge"
MAKEFILE_PATH = REPO_ROOT / "Makefile"
SUPABASE_ROLES_SQL = SCRIPTS_DIR / "init_supabase_roles.sql"
SYNC_SCRIPT = SCRIPTS_DIR / "sync_ios_web_bundle.sh"
WEBAPP_SRC_DIR = REPO_ROOT / "src" / "mindweave" / "webapp"
BASH_BIN = shutil.which("bash") or "/bin/bash"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# =============================================================================
# 1. MW-094: Supabase / Managed PostgreSQL Least-Privilege Roles & Grants SQL
# =============================================================================


def test_init_supabase_roles_sql_least_privilege_grants_mw094() -> None:
    sql = _read(SUPABASE_ROLES_SQL)

    # All 3 roles created idempotently with exact least-privilege RLS attributes
    assert "CREATE ROLE mindweave_owner LOGIN PASSWORD" in sql
    assert (
        "CREATE ROLE mindweave_app LOGIN PASSWORD 'CHANGE_ME_APP_PASSWORD' NOSUPERUSER NOBYPASSRLS;"
        in sql
    )
    assert (
        "CREATE ROLE mindweave_system LOGIN PASSWORD 'CHANGE_ME_SYSTEM_PASSWORD' NOSUPERUSER BYPASSRLS;"
        in sql
    )

    # Schema-level grants & least-privilege revoke
    assert "GRANT USAGE, CREATE ON SCHEMA public TO mindweave_owner;" in sql
    assert "GRANT USAGE ON SCHEMA public TO mindweave_app, mindweave_system;" in sql
    assert "REVOKE CREATE ON SCHEMA public FROM mindweave_app, mindweave_system;" in sql

    # Existing table & sequence DML grants (blanket ALL TABLES strictly restricted to mindweave_system)
    assert (
        "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO mindweave_system;"
        in sql
    )
    assert "ON ALL TABLES IN SCHEMA public TO mindweave_app" not in sql
    assert (
        "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO mindweave_app, mindweave_system;"
        in sql
    )

    # Default privileges for future Alembic migrations authored by mindweave_owner
    normalized = re.sub(r"\s+", " ", sql)
    assert (
        "ALTER DEFAULT PRIVILEGES FOR ROLE mindweave_owner IN SCHEMA public "
        "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO mindweave_system;"
    ) in normalized
    assert (
        "ALTER DEFAULT PRIVILEGES FOR ROLE mindweave_owner IN SCHEMA public "
        "GRANT USAGE, SELECT ON SEQUENCES TO mindweave_app, mindweave_system;"
    ) in normalized

    # Comments document migrations 0001..0005 and RLS separation accurately
    assert "0001_baseline" in sql
    assert "0002_v16_card_meta_and_favorites" in sql
    assert "0003_p0_auth_revocation" in sql
    assert "0005_harden_app_role_privileges" in sql
    assert "consumed_reauth_jtis" in sql

    # P0-02 least-privilege hardening: revoke mindweave_app DML on all 7 non-RLS tables
    # and scope mindweave_app DML grants strictly to relrowsecurity=true tables
    assert "REVOKE ALL ON TABLES FROM mindweave_app" in normalized
    assert "REVOKE ALL PRIVILEGES ON TABLE public.%I FROM mindweave_app" in sql
    assert "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.%I TO mindweave_app" in sql
    assert "rec.relrowsecurity" in sql
    for non_rls_table in (
        "users",
        "auth_identities",
        "refresh_tokens",
        "email_otp_challenges",
        "background_jobs",
        "audit_log",
        "alembic_version",
    ):
        assert f"'{non_rls_table}'" in sql, (
            f"init_supabase_roles.sql missing REVOKE for {non_rls_table}"
        )


# =============================================================================
# 2. MW-096: Atomic `scripts/sync_ios_web_bundle.sh` + `--release` Mode
# =============================================================================


def test_sync_ios_web_bundle_syntax_and_atomic_structure_mw096() -> None:
    assert SYNC_SCRIPT.is_file()
    assert os.access(SYNC_SCRIPT, os.X_OK)

    res = subprocess.run(
        [BASH_BIN, "-n", str(SYNC_SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"bash -n failed:\n{res.stderr}"

    src = _read(SYNC_SCRIPT)
    # Must NEVER delete DEST_DIR prior to copy & verification
    assert 'rm -rf "${DEST_DIR}"' not in src
    # Sibling atomic staging + backup swap + EXIT cleanup trap
    assert ".staging.$$" in src
    assert ".old.$$" in src
    assert "trap cleanup EXIT" in src
    assert "--release" in src
    assert "assets/gleb/" in src
    assert "assets/photos/" in src
    assert 'node --check "${js_file}"' in src
    # Stale legacy asset pin removed; new youth seed, ESM modules & favicon pinned
    assert "pt_mom_garden.webp" not in src
    assert "assets/v16/yf_manzi_hero.webp" in src
    assert "scripts/dom_safe.mjs" in src
    assert "scripts/state_epoch.mjs" in src
    assert "scripts/native_bridge.mjs" in src
    assert "scripts/modules/pinyin_and_text.mjs" in src
    assert "scripts/modules/dates_and_lunar.mjs" in src
    assert "scripts/modules/ios_multipart.mjs" in src
    assert "scripts/modules/chroma_and_oklab.mjs" in src
    assert "favicon.ico" in src


def test_sync_ios_web_bundle_atomic_preserves_existing_on_js_syntax_error_mw096(
    tmp_path: Path,
) -> None:
    fake_src = tmp_path / "webapp_broken"
    shutil.copytree(WEBAPP_SRC_DIR, fake_src)
    # Inject broken syntax into a staged JS file
    (fake_src / "scripts" / "broken_syntax.mjs").write_text(
        "export const broken = {{{;\n",
        encoding="utf-8",
    )

    dest = tmp_path / "WebBundle"
    dest.mkdir()
    sentinel = dest / "index.html"
    sentinel.write_text("<!-- SENTINEL_PREVIOUS_BUNDLE -->\n", encoding="utf-8")

    res = subprocess.run(
        [str(SYNC_SCRIPT), "--src", str(fake_src), "--dest", str(dest)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0, "Broken JS syntax must abort sync before swapping WebBundle"
    assert "JS syntax check failed" in res.stderr
    # Previous WebBundle MUST stay completely intact
    assert sentinel.read_text(encoding="utf-8") == "<!-- SENTINEL_PREVIOUS_BUNDLE -->\n"
    # EXIT trap MUST clean up sibling staging & backup directories
    leftovers = [p.name for p in tmp_path.iterdir() if ".staging." in p.name or ".old." in p.name]
    assert leftovers == [], f"Staging/backup dirs leaked after failed sync: {leftovers}"


def test_sync_ios_web_bundle_standard_vs_release_mode_mw096(tmp_path: Path) -> None:
    std_dest = tmp_path / "WebBundleStandard"
    rel_dest = tmp_path / "WebBundleRelease"

    std_res = subprocess.run(
        [str(SYNC_SCRIPT), "--dest", str(std_dest)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert std_res.returncode == 0, f"Standard sync failed:\n{std_res.stderr}"
    assert (std_dest / "index.html").is_file()
    assert (std_dest / "favicon.ico").is_file()
    assert (std_dest / "scripts" / "app.mjs").is_file()
    assert (std_dest / "scripts" / "native_bridge.mjs").is_file()
    assert (std_dest / "scripts" / "dom_safe.mjs").is_file()
    assert (std_dest / "scripts" / "state_epoch.mjs").is_file()
    for mod_name in (
        "pinyin_and_text.mjs",
        "dates_and_lunar.mjs",
        "ios_multipart.mjs",
        "chroma_and_oklab.mjs",
    ):
        assert (std_dest / "scripts" / "modules" / mod_name).is_file()
    assert (std_dest / "assets" / "v16" / "seed_bundle.json").is_file()
    assert (std_dest / "assets" / "v16" / "yf_manzi_hero.webp").is_file()

    rel_res = subprocess.run(
        [str(SYNC_SCRIPT), "--release", "--dest", str(rel_dest)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert rel_res.returncode == 0, f"Release sync failed:\n{rel_res.stderr}"
    assert (rel_dest / "index.html").is_file()
    assert (rel_dest / "favicon.ico").is_file()
    assert (rel_dest / "scripts" / "app.mjs").is_file()
    assert (rel_dest / "scripts" / "dom_safe.mjs").is_file()
    assert (rel_dest / "scripts" / "state_epoch.mjs").is_file()
    for mod_name in (
        "pinyin_and_text.mjs",
        "dates_and_lunar.mjs",
        "ios_multipart.mjs",
        "chroma_and_oklab.mjs",
    ):
        assert (rel_dest / "scripts" / "modules" / mod_name).is_file()
    assert not (rel_dest / "assets" / "v16" / "seed_bundle.json").exists()
    assert list((rel_dest / "assets" / "v16").glob("yf_*.webp")) == []
    assert not (rel_dest / "assets" / "gleb").exists()
    assert not (rel_dest / "assets" / "photos").exists()
    assert not (rel_dest / "tests").exists()
    assert not (rel_dest / "screenshots").exists()

    std_bytes = sum(p.stat().st_size for p in std_dest.rglob("*") if p.is_file())
    rel_bytes = sum(p.stat().st_size for p in rel_dest.rglob("*") if p.is_file())
    assert rel_bytes < std_bytes, "--release bundle must exclude unused demo asset directories"

    leftovers = [p.name for p in tmp_path.iterdir() if ".staging." in p.name or ".old." in p.name]
    assert leftovers == []


# =============================================================================
# 3. MW-092 & MW-126: GitHub Workflows & Makefile Hygiene
# =============================================================================


@pytest.mark.parametrize(
    "workflow_name",
    ["ci.yml", "build-ios-ipa.yml", "ios-simulator-eval.yml"],
)
def test_all_workflows_valid_yaml_and_standardized_setup_uv_v5_mw092_mw126(
    workflow_name: str,
) -> None:
    wf_path = WORKFLOWS_DIR / workflow_name
    raw = _read(wf_path)
    doc = yaml.safe_load(raw)
    assert isinstance(doc, dict)
    assert "jobs" in doc and isinstance(doc["jobs"], dict)

    # Every workflow must standardize on astral-sh/setup-uv@v5 (never @v4)
    assert "astral-sh/setup-uv@v5" in raw
    assert "astral-sh/setup-uv@v4" not in raw
    # Least-privilege top-level contents: read across all workflows
    assert doc.get("permissions", {}).get("contents") == "read"


def test_ci_workflow_hygiene_and_smoke_gates_mw092_mw126() -> None:
    ci_raw = _read(WORKFLOWS_DIR / "ci.yml")
    # Dead env var removed
    assert "MINDWEAVE_TEST_DB_NAME" not in ci_raw
    # iOS WebBundle sync & deployment/Docker script checks wired into CI
    assert "./scripts/sync_ios_web_bundle.sh" in ci_raw
    assert "./scripts/sync_ios_web_bundle.sh --release" in ci_raw
    assert "bash -n scripts/entrypoint.sh" in ci_raw
    assert "bash -n scripts/deploy_cloudrun.sh" in ci_raw
    assert "Dockerfile" in ci_raw
    assert "git diff --exit-code evals/reports/" in ci_raw


def test_build_ios_ipa_workflow_release_bundle_and_least_privilege_mw092_mw096() -> None:
    ipa_raw = _read(WORKFLOWS_DIR / "build-ios-ipa.yml")
    ipa_doc = yaml.safe_load(ipa_raw)
    assert ipa_doc["permissions"] == {"contents": "read"}
    assert "contents: write" not in ipa_raw
    assert "./scripts/sync_ios_web_bundle.sh --release" in ipa_raw
    assert 'test ! -d "${APP_DIR}/WebBundle/assets/gleb"' in ipa_raw
    assert 'test ! -d "${APP_DIR}/WebBundle/assets/photos"' in ipa_raw
    assert "pip install --quiet --break-system-packages" not in ipa_raw


def test_makefile_targets_and_no_dead_test_db_env_mw126() -> None:
    mk = _read(MAKEFILE_PATH)
    assert "MINDWEAVE_TEST_DB_NAME" not in mk
    assert re.search(r"^\.PHONY:.*\bsync-ios\b", mk, re.MULTILINE)
    assert re.search(r"^sync-ios:\n\t\./scripts/sync_ios_web_bundle\.sh\b", mk, re.MULTILINE)
    assert re.search(r"^eval:\n\t\$\(UV\) run python -m evals --mode offline\b", mk, re.MULTILINE)


# =============================================================================
# 4. MW-093: Non-Dirtying `make eval` / `python -m evals --mode offline`
# =============================================================================


def test_evals_cli_argument_defaults_and_overrides_mw093(tmp_path: Path) -> None:
    default_args = evals_cli._parse_args(["--mode", "offline"])
    assert default_args.mode == "offline"
    assert default_args.report is None
    assert default_args.write_tracked_report is False

    custom_out = tmp_path / "custom_eval.md"
    custom_args = evals_cli._parse_args(["--report-out", str(custom_out)])
    assert custom_args.report == custom_out
    assert custom_args.write_tracked_report is False

    tracked_args = evals_cli._parse_args(["--write-tracked-report"])
    assert tracked_args.report is None
    assert tracked_args.write_tracked_report is True


def test_evals_write_report_routing_mw093(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_temp = tmp_path / "mindweave_latest_eval_report.md"
    fake_tracked = tmp_path / "tracked" / "latest_eval_report.md"
    fake_tracked.parent.mkdir(parents=True, exist_ok=True)
    fake_tracked.write_text("ORIGINAL_TRACKED_SNAPSHOT\n", encoding="utf-8")

    monkeypatch.setattr(evals_runner, "DEFAULT_TEMP_REPORT_PATH", fake_temp)
    monkeypatch.setattr(evals_runner, "TRACKED_REPORT_PATH", fake_tracked)

    # Default run writes to temp path and leaves tracked report untouched
    default_out = evals_runner._write_report_file(None, "# Default Temp Run\n")
    assert default_out == fake_temp
    assert fake_temp.read_text(encoding="utf-8") == "# Default Temp Run\n"
    assert fake_tracked.read_text(encoding="utf-8") == "ORIGINAL_TRACKED_SNAPSHOT\n"

    # Explicit custom path writes to custom path and leaves tracked report untouched
    custom_path = tmp_path / "custom" / "report.md"
    custom_out = evals_runner._write_report_file(custom_path, "# Custom Out\n")
    assert custom_out == custom_path
    assert custom_path.read_text(encoding="utf-8") == "# Custom Out\n"
    assert fake_tracked.read_text(encoding="utf-8") == "ORIGINAL_TRACKED_SNAPSHOT\n"

    # Explicit write_tracked_report=True overwrites tracked snapshot
    tracked_out = evals_runner._write_report_file(
        None,
        "# Updated Tracked Snapshot\n",
        write_tracked_report=True,
    )
    assert tracked_out == fake_tracked
    assert fake_tracked.read_text(encoding="utf-8") == "# Updated Tracked Snapshot\n"


@pytest.mark.asyncio
async def test_evals_offline_run_does_not_dirty_tracked_report_mw093() -> None:
    tracked_path = evals_runner.TRACKED_REPORT_PATH
    before_bytes = tracked_path.read_bytes()

    report = await evals_runner.run_evaluation(mode="offline")

    assert report.report_path == evals_runner.DEFAULT_TEMP_REPORT_PATH
    assert report.report_path.is_file()
    assert report.metrics.all_veto_gates_passed is True
    assert tracked_path.read_bytes() == before_bytes


# =============================================================================
# 5. MW-095: iOS `MindWeaveSchemeHandler` & `WebContainerView` P2 Hardening
# =============================================================================


def test_scheme_handler_symlink_directory_and_mime_hardening_mw095() -> None:
    src = _read(IOS_BRIDGE_DIR / "MindWeaveSchemeHandler.swift")

    # Dedicated symlink-safe + directory-safe asset resolver
    assert "enum ResolvedAssetOutcome: Sendable" in src
    assert "nonisolated static func resolveBundledAssetURL(" in src
    assert ".resolvingSymlinksInPath()" in src
    assert (
        "FileManager.default.fileExists(atPath: candidateURL.path, isDirectory: &isDirectory)"
        in src
    )
    # Non-root directory returns .notFound (404), index.html allowed ONLY on root `/`
    assert "guard candidateURL.path == resolvedRoot.path else {" in src
    assert (
        "FileManager.default.fileExists(atPath: rootIndexURL.path, isDirectory: &indexIsDirectory)"
        in src
    )
    assert "!indexIsDirectory.boolValue" in src

    # Comprehensive RFC 9239 & media MIME table
    expected_mime_pairs = [
        ('case "js", "mjs":', 'return "text/javascript; charset=utf-8"'),
        ('case "html", "htm":', 'return "text/html; charset=utf-8"'),
        ('case "css":', 'return "text/css; charset=utf-8"'),
        ('case "json":', 'return "application/json; charset=utf-8"'),
        ('case "svg":', 'return "image/svg+xml"'),
        ('case "webp":', 'return "image/webp"'),
        ('case "woff2":', 'return "font/woff2"'),
        ('case "m4a":', 'return "audio/mp4"'),
        ('case "mp3":', 'return "audio/mpeg"'),
        ('case "mp4":', 'return "video/mp4"'),
    ]
    for case_line, return_line in expected_mime_pairs:
        assert case_line in src, f"Missing MIME case {case_line}"
        assert return_line in src, f"Missing MIME return {return_line}"
    assert "application/javascript" not in src


def test_web_container_js_error_logging_ready_shortcut_queue_and_ipad_tel_mw095() -> None:
    src = _read(IOS_BRIDGE_DIR / "WebContainerView.swift")

    # Zero silent evaluateJavaScript(..., completionHandler: nil) calls anywhere
    assert not re.search(r"evaluateJavaScript\([^)]*completionHandler:\s*nil", src, re.DOTALL)
    # Centralized non-PII JS evaluation helper using os.Logger
    assert (
        "private func evaluateJS(_ script: String, context: String, in targetWebView: WKWebView? = nil)"
        in src
    )
    assert "evaluateJavaScript(\\(context, privacy: .public)) failed:" in src
    assert "evaluateJavaScript(keyboardDoneBlur) failed:" in src

    # Deterministic cold-start shortcut queue gated on `mwNativeUI({ action: "ready" })`
    assert "private var isWebAppReady: Bool = false" in src
    assert "private var pendingShortcutQueue: [String] = []" in src
    assert "private func handleWebAppReady()" in src
    assert "private func enqueueOrEmitShortcut(_ shortcutType: String)" in src
    assert "self?.handleWebAppReady()" in src
    assert "self?.enqueueOrEmitShortcut(shortcutType)" in src
    assert "guard isWebAppReady, !pendingShortcutQueue.isEmpty else { return }" in src
    # Removed premature didFinish JS-typeof probe that raced ES module initialization
    assert "typeof window.__mwNativeEvent === 'function'" not in src

    # iPad / Wi-Fi-only `tel:` crisis hotline fallback alert (Swift 6 complete concurrency safe)
    assert "private func presentDialFallbackAlert(for url: URL)" in src
    assert "UIPasteboard.general.string = rawNumber" in src
    assert "!(presenter is UIAlertController)" in src
    assert "Task { @MainActor [weak self] in" in src
    assert "self?.presentDialFallbackAlert(for: url)" in src


# =============================================================================
# 6. XCUITest & WebKit E2E Semantic Label Anti-Drift Contract (MW-100, MW-118)
# =============================================================================


def test_simulator_xcuitest_semantic_labels_and_deprecated_selector_guard() -> None:
    xcui_path = REPO_ROOT / "ios" / "MindWeaveUITests" / "MindWeaveSimulatorEvalTests.swift"
    src = _read(xcui_path)

    # All current canonical 金箭 / 银箭 semantic accessibility labels must be used
    required_labels = (
        '"立即体验示范手帐"',
        '"记一笔"',
        '"打开丘比特关系伴侣"',
        '"关闭人物档案面板"',
        '"关闭人物名册面板"',
        '"关闭设置面板"',
        '"全部人物名册"',
        '"友圈近况"',
        '"断弧分拣"',
        '"寻句检索"',
        '"设置与数据主权"',
        '"打开手帐抽屉"',
        '"关闭手帐抽屉"',
        '"返回手帐"',
        '"银箭 · 边界"',
        '"确认切入银箭"',
        '"银箭"',
        '"人物名册"',
    )
    for token in required_labels:
        assert token in src, f"MindWeaveSimulatorEvalTests.swift missing required selector {token}"

    # Cupid multiline `<textarea>` + `<input>` dual compatibility (MW-100)
    assert "func findCupidChatInput(" in src
    assert "app.textViews.matching(" in src
    assert "app.textFields.matching(" in src
    assert "findCupidChatInput(timeout: 10)" in src

    # Zero deprecated / drifted selectors (including retired 银盾 & stale guest CTA) may re-enter XCUITest
    deprecated_tokens = (
        "立即开启我的私人手帐",
        "按住断弧语音或轻点随记",
        "进入丘比特全屏对话",
        '"关闭面板"',
        "人物名册与记繁琐",
        "全部人物与记繁琐名册",
        "银箭 · 记恨",
        "银盾",
    )
    for bad in deprecated_tokens:
        assert bad not in src, (
            f"MindWeaveSimulatorEvalTests.swift still references deprecated selector {bad}"
        )


def test_webkit_e2e_audit_script_zero_deprecated_labels() -> None:
    src = _read(SCRIPTS_DIR / "audit_webkit_e2e.py")
    for bad in (
        "银箭 · 记恨",
        "银盾 · 边界",
        "银盾边界",
        "人物名册与记繁琐",
        "全部人物与记繁琐名册",
        "进入丘比特全屏对话",
        "按住断弧语音或轻点随记",
        '"关闭面板"',
    ):
        assert bad not in src, (
            f"scripts/audit_webkit_e2e.py still references deprecated copy/selector {bad}"
        )
    # `#cupidChatInput` uses page.fill(), which works identically for <textarea> (MW-100) and <input>
    assert 'page.fill("#cupidChatInput"' in src
    # MW-104: Must not false-alarm on single-line 44px Apple HIG pills
    assert "r.height > 42" not in src
    assert "getClientRects()" in src


def test_xcuitest_labels_cross_checked_against_live_webapp_sources() -> None:
    """Cross-layer contract: every key XCUITest button label MUST exist in live index.html or app.mjs."""
    xcui_src = _read(REPO_ROOT / "ios" / "MindWeaveUITests" / "MindWeaveSimulatorEvalTests.swift")
    webapp_combined = "\n".join(
        [
            _read(WEBAPP_SRC_DIR / "index.html"),
            _read(WEBAPP_SRC_DIR / "scripts" / "app.mjs"),
        ]
    )

    cross_checked_labels = (
        "立即体验示范手帐",
        "记一笔",
        "断弧分拣",
        "打开丘比特关系伴侣",
        "关闭人物档案面板",
        "关闭人物名册面板",
        "关闭设置面板",
        "全部人物名册",
        "友圈近况",
        "银箭 · 边界",
        "确认切入银箭",
        "金箭 · 记爱",
        "寻句检索",
        "设置与数据主权",
        "打开手帐抽屉",
        "关闭手帐抽屉",
        "返回手帐",
    )
    for label in cross_checked_labels:
        assert f'"{label}"' in xcui_src, (
            f"MindWeaveSimulatorEvalTests.swift missing expected label {label!r}"
        )
        assert label in webapp_combined, (
            f"Live webapp (index.html / app.mjs) missing XCUITest label {label!r}!"
        )
    assert "Opening Date Wheel sheet MUST NOT auto-pop software keyboard" in xcui_src
    assert 'waitForButtonToDisappear(containing: "确认落墨", timeout: 15)' in xcui_src
    assert 'waitForButtonToDisappear(containing: "撤销", timeout: 10)' in xcui_src
    assert "S1: Date Wheel sheet MUST dismiss after 确认落墨" in xcui_src
    assert 'XCTAssertFalse(\n            firstButton(containing: "确认落墨"' not in xcui_src


def test_modal_focus_trap_never_auto_focuses_generic_inputs_on_ios() -> None:
    """Prevent iOS WKWebView soft keyboard from auto-popping and obscuring modal sheets."""
    app_mjs = _read(WEBAPP_SRC_DIR / "scripts" / "app.mjs")

    focus_match = re.search(
        r"function focusFirstElementInModal\([^)]*\)\s*\{(?P<body>.*?)\n\}",
        app_mjs,
        re.DOTALL,
    )
    assert focus_match is not None, "focusFirstElementInModal() not found in app.mjs"
    focus_body = focus_match.group("body")
    assert "input:not([disabled])" not in focus_body, (
        "focusFirstElementInModal() MUST NOT auto-focus generic <input> elements (pops iOS keyboard)"
    )
    assert "textarea:not([disabled])" not in focus_body, (
        "focusFirstElementInModal() MUST NOT auto-focus generic <textarea> elements (pops iOS keyboard)"
    )
    assert "tabindex" in focus_body

    dev_fill_match = re.search(
        r"getElementById\(['\"]btnStepUpDevFill['\"]\)(?P<body>.{0,500})",
        app_mjs,
        re.DOTALL,
    )
    assert dev_fill_match is not None, "btnStepUpDevFill handler not found in app.mjs"
    dev_fill_body = dev_fill_match.group("body")
    assert "inp.focus(" not in dev_fill_body, (
        "btnStepUpDevFill MUST NOT call inp.focus() (pops iOS keyboard over '验证并导出')"
    )


def test_date_wheel_scroll_centering_is_offset_parent_safe() -> None:
    """Prevent .wheel-col scroll centering from overshooting via non-positioned offsetParent."""
    app_css = _read(WEBAPP_SRC_DIR / "styles" / "app.css")
    wheel_col_blocks = re.findall(r"(?:^|\n)\.wheel-col\s*\{([^}]*)\}", app_css, re.DOTALL)
    assert wheel_col_blocks, ".wheel-col CSS rule not found in app.css"
    assert any(re.search(r"position\s*:\s*relative\s*;", block) for block in wheel_col_blocks), (
        ".wheel-col in app.css MUST declare `position: relative;` for offsetParent safety"
    )

    app_mjs = _read(WEBAPP_SRC_DIR / "scripts" / "app.mjs")
    wheel_fn_match = re.search(
        r"function updateDateWheelPickerDom\([^)]*\)\s*\{(?P<body>.*?)\n\}",
        app_mjs,
        re.DOTALL,
    )
    assert wheel_fn_match is not None, "updateDateWheelPickerDom() not found in app.mjs"
    wheel_body = wheel_fn_match.group("body")
    assert "sel.offsetTop" not in wheel_body, (
        "updateDateWheelPickerDom() MUST NOT use raw sel.offsetTop to compute col.scrollTop"
    )
    assert "getBoundingClientRect()" in wheel_body, (
        "updateDateWheelPickerDom() MUST compute relative wheel scroll via getBoundingClientRect()"
    )
    assert "col.scrollTop" in wheel_body


def test_capture_mode_bar_never_clips_split_arc_horizontally() -> None:
    """Prevent .capture-mode-bar nowrap overflow from pushing #btnLaunchSplitArc off-screen."""
    app_css = _read(WEBAPP_SRC_DIR / "styles" / "app.css")

    capture_rule_blocks = re.findall(
        r"([^{}\n]*(?:\.capture-mode-bar|\.cap-modes|#captureSheet\s+\.sheet-scroll\s*>\s*div:first-child)[^{}]*)\{([^}]*)\}",
        app_css,
        re.DOTALL,
    )
    assert capture_rule_blocks, ".capture-mode-bar CSS rule not found in app.css"
    for selector, body in capture_rule_blocks:
        assert not re.search(r"flex-wrap\s*:\s*nowrap", body), (
            f"Capture mode bar rule ({selector.strip()!r}) MUST NOT use `flex-wrap: nowrap` "
            f"(clips #btnLaunchSplitArc past 402pt iPhone right edge)"
        )
    assert any(re.search(r"flex-wrap\s*:\s*wrap", body) for _, body in capture_rule_blocks), (
        ".capture-mode-bar in app.css MUST wrap onto multiple rows cleanly (`flex-wrap: wrap`)"
    )

    # XCUITest `isOnScreen` must also enforce horizontal bounds (never silently tap off-right)
    xcui_src = _read(REPO_ROOT / "ios" / "MindWeaveUITests" / "MindWeaveSimulatorEvalTests.swift")
    assert "let screenW = max(app.frame.width, 375)" in xcui_src
    assert "frame.midX >= 4" in xcui_src
    assert "frame.midX <= (screenW - 4)" in xcui_src


def test_capture_sheet_keyboard_open_compacts_chrome_and_scrolls_focused_input() -> None:
    """Prevent Silver #captureSheet keyboard-open chrome from squeezing #capTextarea behind iOS keyboard."""
    app_css = _read(WEBAPP_SRC_DIR / "styles" / "app.css")
    assert "html.is-kb-open #captureSheet" in app_css
    assert "html.is-kb-open #captureSheet .cap-wave-cv" in app_css
    assert "html.is-kb-open #captureSheet .cap-route-bar" in app_css

    app_mjs = _read(WEBAPP_SRC_DIR / "scripts" / "app.mjs")
    assert "focusin" in app_mjs
    assert ".glass-sheet" in app_mjs
    assert "scrollIntoView" in app_mjs

    xcui_src = _read(REPO_ROOT / "ios" / "MindWeaveUITests" / "MindWeaveSimulatorEvalTests.swift")
    assert "CGVector(dx: 0.28, dy: 0.32)" in xcui_src
    assert 'firstStaticText(containing: "银箭", timeout: 3)' in xcui_src


def test_voice_arc_and_undo_receipt_prevent_ios_ax_flood() -> None:
    """Prevent 30fps speech.level IPC flood & countdown AX label churn from stalling 5s Undo."""
    speech_swift = _read(REPO_ROOT / "ios" / "MindWeave" / "Bridge" / "NativeSpeechEngine.swift")
    assert "lastRmsEmitUptime >= 0.033" not in speech_swift, (
        "NativeSpeechEngine must throttle speech.level below 30fps to avoid flooding WKWebView IPC"
    )
    assert "lastRmsEmitUptime >= 0.12" in speech_swift

    app_mjs = _read(WEBAPP_SRC_DIR / "scripts" / "app.mjs")
    assert 'aria-label="撤销本次分拣"' in app_mjs
    assert "if (undoBtn.textContent !== nextLabel)" in app_mjs
    assert "if (timerEl.textContent !== nextText)" in app_mjs
    assert "enterVoiceArcManualMode('已切换为手动文字编辑 · 点下方按钮立即分拣')" in app_mjs

    xcui_src = _read(REPO_ROOT / "ios" / "MindWeaveUITests" / "MindWeaveSimulatorEvalTests.swift")
    assert "matches.count" not in xcui_src, (
        "XCUITest firstButton() must NEVER call matches.count (can time out on complex WKWebView AX trees)"
    )
    assert "undoBtn.waitForExistence(timeout: 28)" not in xcui_src
    assert "undoBtn.waitForExistence(timeout: 2.0)" in xcui_src
    assert "undoBtn.tap()" in xcui_src
    assert 'firstStaticText(containing: "归档已就绪", timeout: 14)' in xcui_src
