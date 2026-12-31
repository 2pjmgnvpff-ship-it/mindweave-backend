"""Wave 2A Gate Tests: iOS Native Shell P1 Hardening, Simulator Anti-Blindness,
CI Workflow Parity & Hardened WebKit E2E Audit Script (MW-039..MW-049).
"""

from __future__ import annotations

import ast
import datetime as dt
import importlib.util
import plistlib
import re
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
IOS_BRIDGE_DIR = REPO_ROOT / "ios" / "MindWeave" / "Bridge"
IOS_VIEWS_DIR = REPO_ROOT / "ios" / "MindWeave" / "Views"
IOS_APP_DIR = REPO_ROOT / "ios" / "MindWeave" / "App"
IOS_UITESTS_DIR = REPO_ROOT / "ios" / "MindWeaveUITests"
IOS_TESTS_DIR = REPO_ROOT / "ios" / "MindWeaveTests"
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _check_swift_delimiters(source: str, filename: str) -> None:
    """Validate balanced `{}`, `()`, `[]` across Swift source while respecting comments,
    single-line strings, multi-line strings, and `\\(...)` interpolations.
    """
    stack: list[tuple[str, int]] = []
    pairs = {"}": "{", ")": "(", "]": "["}
    i = 0
    n = len(source)
    line = 1
    in_line_comment = False
    block_comment_depth = 0
    # Track nested string contexts; each entry is (is_multiline, interp_paren_depth)
    string_stack: list[tuple[bool, int]] = []

    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        tri = source[i : i + 3]

        if ch == "\n":
            line += 1
            in_line_comment = False
            i += 1
            continue

        if in_line_comment:
            i += 1
            continue

        if block_comment_depth > 0:
            if ch == "/" and nxt == "*":
                block_comment_depth += 1
                i += 2
            elif ch == "*" and nxt == "/":
                block_comment_depth -= 1
                i += 2
            else:
                i += 1
            continue

        in_string_literal = bool(string_stack and string_stack[-1][1] == 0)
        if in_string_literal:
            is_multiline, _ = string_stack[-1]
            if ch == "\\":
                if nxt == "(":
                    string_stack[-1] = (is_multiline, 1)
                    stack.append(("(", line))
                    i += 2
                    continue
                i += 2
                continue
            if is_multiline and tri == '"""':
                string_stack.pop()
                i += 3
                continue
            if not is_multiline and ch == '"':
                string_stack.pop()
                i += 1
                continue
            i += 1
            continue

        # Normal Swift code (or inside string interpolation `\(...)`)
        if ch == "/" and nxt == "/":
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            block_comment_depth += 1
            i += 2
            continue
        if tri == '"""':
            string_stack.append((True, 0))
            i += 3
            continue
        if ch == '"':
            string_stack.append((False, 0))
            i += 1
            continue

        if ch in "{([":
            stack.append((ch, line))
            if ch == "(" and string_stack and string_stack[-1][1] > 0:
                ml, depth = string_stack[-1]
                string_stack[-1] = (ml, depth + 1)
        elif ch in "})]":
            assert stack, f"{filename}:{line}: unmatched closing '{ch}'"
            open_ch, open_line = stack.pop()
            assert open_ch == pairs[ch], (
                f"{filename}:{line}: mismatched '{ch}' closing '{open_ch}' from line {open_line}"
            )
            if ch == ")" and string_stack and string_stack[-1][1] > 0:
                ml, depth = string_stack[-1]
                string_stack[-1] = (ml, depth - 1)
        i += 1

    assert not string_stack, f"{filename}: unclosed string literal"
    assert block_comment_depth == 0, f"{filename}: unclosed block comment"
    assert not stack, f"{filename}: unclosed delimiters remaining: {stack[-5:]}"


# =============================================================================
# 1. Swift 4-Matrix Delimiter, Syntax, Concurrency & Target Invariants
# =============================================================================


@pytest.mark.parametrize(
    "swift_file",
    sorted(
        [
            *IOS_APP_DIR.glob("*.swift"),
            *IOS_BRIDGE_DIR.glob("*.swift"),
            *IOS_VIEWS_DIR.glob("*.swift"),
            *IOS_TESTS_DIR.glob("*.swift"),
            *IOS_UITESTS_DIR.glob("*.swift"),
        ]
    ),
    ids=lambda p: p.name,
)
def test_swift_files_delimiter_and_ios16_concurrency_invariants(swift_file: Path) -> None:
    src = _read(swift_file)
    _check_swift_delimiters(src, swift_file.name)
    # Deployment target is iOS 16.0: @Observable macro (iOS 17+) is strictly forbidden in code.
    assert not re.search(r"^\s*@Observable\b", src, re.MULTILINE), (
        f"{swift_file.name} uses iOS 17+ @Observable!"
    )
    # App Store Guideline 2.5.1: zero private ObjC runtime swizzling.
    assert "method_exchangeImplementations" not in src
    assert 'NSClassFromString("WKContentView")' not in src


def test_ios_project_and_plist_invariants() -> None:
    project_cfg = yaml.safe_load(_read(REPO_ROOT / "ios" / "project.yml"))
    base_settings = project_cfg["settings"]["base"]
    assert str(base_settings["SWIFT_VERSION"]) == "6.0"
    assert base_settings["SWIFT_STRICT_CONCURRENCY"] == "complete"
    assert str(base_settings["IPHONEOS_DEPLOYMENT_TARGET"]) == "16.0"

    targets = project_cfg["targets"]
    assert "MindWeaveTests" in targets
    assert targets["MindWeaveTests"]["type"] == "bundle.unit-test"
    assert (IOS_TESTS_DIR / "MindWeaveBridgeTests.swift").is_file()
    app_deps = [
        d.get("sdk") for d in targets["MindWeave"].get("dependencies", []) if isinstance(d, dict)
    ]
    assert "AuthenticationServices.framework" in app_deps
    scheme_test_targets = project_cfg["schemes"]["MindWeave"]["test"]["targets"]
    assert "MindWeaveTests" in scheme_test_targets

    entitlements = plistlib.loads(
        (REPO_ROOT / "ios" / "MindWeave" / "MindWeave.entitlements").read_bytes()
    )
    assert (
        entitlements.get("com.apple.developer.default-data-protection")
        == "NSFileProtectionComplete"
    )
    assert entitlements.get("com.apple.developer.applesignin") == ["Default"]

    plist_data = plistlib.loads(
        (REPO_ROOT / "ios" / "MindWeave" / "Resources" / "Info.plist").read_bytes()
    )
    assert plist_data["MWDefaultAPIBaseURL"].startswith("https://")
    assert plist_data["ITSAppUsesNonExemptEncryption"] is False
    assert "NSFaceIDUsageDescription" in plist_data
    assert "NSMicrophoneUsageDescription" in plist_data
    assert "NSSpeechRecognitionUsageDescription" in plist_data


# =============================================================================
# 2. MW-041, MW-042 & MW-046: MindWeaveSchemeHandler & NativeAudioStore
# =============================================================================


def test_scheme_handler_sse_isolation_and_redirect_guard_mw041() -> None:
    src = _read(IOS_BRIDGE_DIR / "MindWeaveSchemeHandler.swift")
    # Swift 6 complete concurrency: static constants accessed from nonisolated helpers MUST be nonisolated
    assert 'nonisolated static let scheme = "mindweave"' in src
    assert 'nonisolated static let appHost = "app"' in src
    assert 'nonisolated static let entryURL = URL(string: "mindweave://app/")!' in src
    # Ephemeral cookie isolation (no shared .default cookie jar)
    assert "URLSessionConfiguration.default" not in src
    assert src.count("URLSessionConfiguration.ephemeral") >= 2
    # Dedicated SSE session vs standard JSON timeouts
    assert "var sseSession: URLSession?" in src
    assert "sessionConfig.timeoutIntervalForRequest = 60" in src
    assert "sseConfig.timeoutIntervalForRequest = 300" in src
    assert "sseConfig.timeoutIntervalForResource = 3600" in src
    assert "sseSession?.invalidateAndCancel()" in src
    # Immediate cancel on stopURLSchemeTask while retaining taskID mapping until didComplete
    assert "dataTaskToCancel?.cancel()" in src
    assert "Keep `schemeTaskIDsByDataTask[tid]` until `handleDidComplete`" in src
    # Same-origin redirect blocking
    assert "willPerformHTTPRedirection" in src
    assert "isSameOrigin" in src
    # Exact SSE endpoint classification (never bare "/chat")
    assert 'pathLower.hasSuffix("/chat/stream")' in src
    assert 'pathLower.hasSuffix("/chat")' not in src


def test_scheme_handler_bounded_streaming_upload_mw042() -> None:
    scheme_src = _read(IOS_BRIDGE_DIR / "MindWeaveSchemeHandler.swift")
    audio_store_src = _read(IOS_BRIDGE_DIR / "NativeAudioStore.swift")
    # Never use stream.hasBytesAvailable as loop condition
    assert "while stream.hasBytesAvailable" not in scheme_src
    assert "stream.read(buffer, maxLength: chunkSize)" in scheme_src
    # Bounded in-memory threshold + disk spill via uploadTask(with:fromFile:)
    assert "maxInMemoryBodyBytes" in scheme_src
    assert "maxUploadBodyBytes" in scheme_src
    assert "uploadTask(with: builtRequest.request, fromFile: uploadFileURL)" in scheme_src
    assert "uploadTempFilesByDataTask" in scheme_src
    assert "FileProtectionType.complete" in scheme_src
    assert 'name.hasPrefix("mw-upload-")' in audio_store_src


def test_scheme_handler_rfc9110_range_206_local_and_proxied_mw046() -> None:
    src = _read(IOS_BRIDGE_DIR / "MindWeaveSchemeHandler.swift")
    # Local bundled asset Range support with FileHandle.seek (zero full-file RAM loading on probes)
    assert 'let rangeHeader = urlSchemeTask.request.value(forHTTPHeaderField: "Range")' in src
    assert "private static func readFileSlice(" in src
    assert "try handle.seek(toOffset: UInt64(offset))" in src
    assert '"Accept-Ranges": "bytes"' in src
    assert "statusCode: 206" in src
    assert "statusCode: 416" in src
    # Proxied API audio & Range identity encoding preservation
    assert 'upstream.setValue("identity", forHTTPHeaderField: "Accept-Encoding")' in src
    assert 'pathLower.hasSuffix("/media")' in src
    assert 'pathLower.hasSuffix("/wallpaper")' in src
    assert 'pathLower.hasSuffix("/photo")' in src


# =============================================================================
# 3. MW-044: BiometricLockManager & PorcelainLockCurtainView
# =============================================================================


def test_biometric_lock_passcode_recovery_and_modal_anti_bypass_mw044() -> None:
    mgr = _read(IOS_BRIDGE_DIR / "BiometricLockManager.swift")
    curtain = _read(IOS_VIEWS_DIR / "PorcelainLockCurtainView.swift")
    haptics = _read(IOS_BRIDGE_DIR / "HapticsAndAudio.swift")

    # Swift 6 complete concurrency guards (caught on Xcode CI / deep audit)
    assert "OSAllocatedUnfairLock<[NSObjectProtocol]>" not in mgr
    assert "if let tempDirURL {" not in haptics
    assert "let shouldCover = lockManager.shouldCoverContent" in curtain

    # Passcode-off graceful fallback (no permanent bricking)
    assert "case passcodeUnavailable(String)" in mgr
    assert ".passcodeNotSet" in mgr
    assert ".biometryNotAvailable" in mgr
    assert "func recoverFromUnavailablePasscode()" in mgr
    assert "func openSystemSettings()" in mgr
    assert "onPasscodeDisabledFallback" in mgr
    assert "UIApplication.openSettingsURLString" in mgr

    # Close 10s modal bypass: background ALWAYS revokes suppression & locks on return
    assert "maxTransientInactiveSuppression" in mgr
    assert "suppressInactiveUntilUptime = 0" in mgr
    assert "UIApplication.willResignActiveNotification" in mgr
    assert "UIApplication.didEnterBackgroundNotification" in mgr
    assert "tx.disablesAnimations = true" in mgr
    # Default grace aligns with Settings copy ("立即" = 0)
    assert "(userDefaults.object(forKey: Self.graceStorageKey) as? Int) ?? 0" in mgr

    # Instant 0ms curtain appear + VoiceOver modal containment + recovery UI
    assert ".animation(nil, value: shouldCover)" in curtain
    assert ".accessibilityAddTraits(.isModal)" in curtain
    assert ".accessibilityElement(children: .contain)" in curtain
    assert "lockManager.recoverFromUnavailablePasscode()" in curtain
    assert "lockManager.openSystemSettings()" in curtain


# =============================================================================
# 4. MW-045: WebContainerView Keyboard Dismiss, iPad Floating Keyboard & Status Bar
# =============================================================================


def test_web_container_keyboard_and_status_bar_hardening_mw045() -> None:
    src = _read(IOS_BRIDGE_DIR / "WebContainerView.swift")
    # Real iPhone lightweight '完成' keyboard dismiss toolbar (no inputAccessoryView=nil trap)
    assert "dismissAccessoryToolbar" in src
    assert 'title: "完成"' in src
    assert 'doneButton.accessibilityIdentifier = "mindweave.keyboardDone"' in src
    assert "UIScreen.main" not in src
    # Unique scrollsToTop enforcement so status-bar tap reliably emits statusbar.tap
    assert "func enforceUniqueStatusBarScrollProxy()" in src
    assert "disableCompetingScrollsToTop" in src
    assert 'emitNativeEventDict(["type": "statusbar.tap"])' in src
    # iPad floating / undocked keyboard -> inset 0
    assert "isUndockedFromScreenBottom" in src
    assert "isFloatingWidth" in src
    assert "screen.bounds" in src
    # Biometric fallback event + navigation error recovery
    assert "biometrics.passcodeFallback" in src
    assert "didFailProvisionalNavigation" in src


# =============================================================================
# 5. MW-047 & MW-048: NativeSpeechEngine & NativeUICoordinator
# =============================================================================


def test_native_speech_and_audio_interruption_hfp_teardown_mw047() -> None:
    speech = _read(IOS_BRIDGE_DIR / "NativeSpeechEngine.swift")
    haptics = _read(IOS_BRIDGE_DIR / "HapticsAndAudio.swift")

    assert "static func restorePlaybackAndDeactivate()" in haptics
    assert "NativeAudioSession.restorePlaybackAndDeactivate()" in speech
    assert "cancelAllEpoch" in speech
    assert "st.recognitionGeneration &+= 1" in speech
    assert "media_services_reset" in speech
    assert "NativeAudioStore.shared.discard(sessionId: snapshot.0)" in speech
    assert 'granted = (micStatus == "granted") && (speechStatus == "granted")' in speech


def test_native_ui_coordinator_no_dead_uimenu_and_guaranteed_reqid_settlement_mw048() -> None:
    src = _read(IOS_BRIDGE_DIR / "NativeUICoordinator.swift")
    # Zero dead UIMenu builder or unused anchor button
    assert "UIMenu" not in src
    assert "_ = rootMenu" not in src
    assert "contextMenuAnchorButton" not in src
    # SFSafariViewControllerDelegate + busy presenter guards
    assert "SFSafariViewControllerDelegate" in src
    assert "func safariViewControllerDidFinish(" in src
    assert "presenter.presentedViewController == nil" in src
    # Guaranteed reqId timeout watchdog & settlement
    assert "func armRequestWatchdog(" in src
    assert "func settleRequest(" in src
    assert '"error": "unsupported_action"' in src
    # Truthful UNUserNotificationCenter.add awaiting (DispatchGroup, not fire-and-forget nil completion!)
    assert "activeCenter.add(request, withCompletionHandler: nil)" not in src
    assert "let group = DispatchGroup()" in src
    assert "activeCenter.add(request) { error in" in src


# =============================================================================
# 6. MW-040 & MW-049: CI Workflows & Simulator XCUITest Anti-Blindness
# =============================================================================


def test_github_workflows_yaml_validity_and_mw040_gates() -> None:
    sim_path = WORKFLOWS_DIR / "ios-simulator-eval.yml"
    ci_path = WORKFLOWS_DIR / "ci.yml"
    ipa_path = WORKFLOWS_DIR / "build-ios-ipa.yml"
    sim_raw = _read(sim_path)
    ci_raw = _read(ci_path)
    ipa_raw = _read(ipa_path)

    sim_doc = yaml.safe_load(sim_raw)
    ci_doc = yaml.safe_load(ci_raw)
    ipa_doc = yaml.safe_load(ipa_raw)
    assert isinstance(sim_doc, dict)
    assert isinstance(ci_doc, dict)
    assert isinstance(ipa_doc, dict)

    # PyYAML parses bare `on:` as boolean True
    sim_on = sim_doc.get("on", sim_doc.get(True))
    assert isinstance(sim_on, dict)
    assert "pull_request" in sim_on, "ios-simulator-eval.yml must trigger on pull_request!"
    pr_paths = sim_on["pull_request"]["paths"]
    for required_path in (
        "ios/**",
        "src/mindweave/webapp/**",
        "src/mindweave/modules/**",
        "src/mindweave/core/**",
        "src/mindweave/ai/**",
        "src/mindweave/shared/**",
        "src/mindweave/main.py",
        "migrations/**",
        "prompts/**",
        "pyproject.toml",
        "uv.lock",
        "tests/e2e/verify_organ2_webkit_e2e.py",
    ):
        assert required_path in pr_paths, (
            f"ios-simulator-eval.yml missing PR trigger path {required_path!r}"
        )

    # PostgreSQL 16 parity across BOTH workflows (zero PG15 skew!) + ON_ERROR_STOP + DEFAULT PRIVILEGES
    assert "postgresql@15" not in sim_raw
    assert "postgresql@16" in sim_raw
    assert "postgres:16-alpine" in sim_raw
    assert "postgres:16-alpine" in ci_raw
    assert "psql -v ON_ERROR_STOP=1" in sim_raw
    assert "ALTER DEFAULT PRIVILEGES FOR ROLE mindweave_owner" in sim_raw

    # Dead/non-existent env vars removed
    assert "MINDWEAVE_EMAIL_PROVIDER" not in sim_raw
    assert "MINDWEAVE_OTP_RESEND_COOLDOWN_SECONDS" not in sim_raw

    # Locked Playwright & backend install (zero unlocked `uv pip install playwright` or `|| uv sync`)
    assert "|| uv sync" not in sim_raw
    assert "uv pip install --python .venv/bin/python playwright" not in sim_raw
    assert "uv sync --frozen --extra ml" in sim_raw
    assert "uv sync --frozen --no-dev" in sim_raw
    assert "/readyz" in sim_raw

    # Real non-zero 4xx/5xx failure gate (never `grep ... || echo "ZERO..."`)
    assert '|| echo "ZERO 4xx/5xx' not in sim_raw
    assert "HTTP_ERROR_STATUS=1" in sim_raw
    assert "exit 1" in sim_raw

    # CI workflow compiles audit + Organ-2 E2E scripts, runs node --test, and labels offline smoke honestly
    assert "py_compile scripts/audit_webkit_e2e.py tests/e2e/verify_organ2_webkit_e2e.py" in ci_raw
    assert "uv sync --frozen --extra dev" in ci_raw
    assert "node --test tests/js/*.test.mjs" in ci_raw
    assert "verify_organ2_webkit_e2e.py" in ci_raw
    assert "FakeAdapter heuristic smoke" in ci_raw

    # build-ios-ipa.yml runs real Swift XCTest unit suite MindWeaveTests
    assert "-only-testing:MindWeaveTests" in ipa_raw


def test_simulator_xcuitest_anti_blindness_mw049() -> None:
    src = _read(IOS_UITESTS_DIR / "MindWeaveSimulatorEvalTests.swift")
    assert "continueAfterFailure = false" in src
    assert "continueAfterFailure = true" not in src
    # Never hardcode calendar dates
    assert "2026-12-16" not in src
    assert "2026-12-17" not in src
    assert '"17日"' not in src
    assert "Calendar(identifier: .gregorian)" in src
    # Zero silent skips on critical P0/P1 flows
    assert "if scrollUntilButtonVisible(" not in src
    assert "if undoBtn.exists" not in src
    assert 'if tapButtonExpecting("寻句检索"' not in src
    assert 'if tapButtonExpecting("设置与数据主权"' not in src
    assert 'if tapButtonExpecting("打开手帐抽屉"' not in src
    # Youth seed & binary scale alignment (drop retired 月册 / 年轮) + canonical #btnQuickGuestLogin & Silver confirm
    assert '"立即体验示范手帐"' in src
    assert '"立即开启我的私人手帐"' not in src
    assert '"载入示范手帐"' in src
    assert '"满子"' in src
    assert '"拾光"' in src
    assert '"友圈近况"' in src
    assert '"新添好友"' in src
    assert '"确认切入银箭"' in src
    assert 'if firstButton(containing: "确认切入' not in src
    assert 'tapButton(containing: "月册"' not in src
    assert 'tapButton(containing: "年轮"' not in src
    # Required assertions: consent, Silver veil multi-view, Stealth PIN #mwPinModal, Crisis reload persistence, Inbox Gold preservation, Step-Up OTP
    assert "acceptAuthConsent()" in src
    assert "S3: Silver veiled text MUST NOT leak in 拾光" in src
    assert "S3: Silver veiled text MUST NOT leak in 友圈近况" in src
    assert "unlockSilverPinModalIfPresented" in src
    assert "#mwPinModal" in src
    assert "app.terminate()" in src
    assert "Crisis 12356 safety card MUST persist after app reload!" in src
    assert "MUST preserve Gold (金箭) tier" in src
    assert "Step-Up Email OTP modal MUST appear for PIPL export" in src


# =============================================================================
# 7. MW-039 & P0-14: Hardened WebKit E2E & Standalone Organ-2 E2E Gates
# =============================================================================


def test_hardened_webkit_e2e_script_syntax_and_coverage_mw039() -> None:
    script_path = REPO_ROOT / "scripts" / "audit_webkit_e2e.py"
    organ2_path = REPO_ROOT / "tests" / "e2e" / "verify_organ2_webkit_e2e.py"
    assert script_path.is_file(), "scripts/audit_webkit_e2e.py must exist!"
    assert organ2_path.is_file(), "tests/e2e/verify_organ2_webkit_e2e.py must exist!"
    src = _read(script_path)
    organ2_src = _read(organ2_path)

    # Valid Python AST & bytecode compilation
    for path, content in ((script_path, src), (organ2_path, organ2_src)):
        tree = ast.parse(content, filename=str(path))
        compile(tree, str(path), "exec")

    # Zero hardcoded calendar dates and zero retired rings tab taps
    assert "2026-12-16" not in src
    assert "2026-12-17" not in src
    assert not re.search(r"2026·12·1[67]", src)
    assert "Silver View 3 (Rings)" not in src
    assert ".scale-tab[data-scale='rings']\").tap()" not in src

    # Verify required audit coverage & strict exit-code gate
    for required_marker in (
        "authConsentCheckbox",
        "/v1/me/consents",
        "'满子'",
        "#btnDockMoments",
        "aria-pressed",
        "#dockQuickAddBtn",
        "#btnToggleDirInboxBanner",
        "#mwPinModal",
        "Silver View 1 (Folio)",
        "Silver View 2 (Season)",
        "Silver Moments Exclusion (#btnDockMoments)",
        "Silver View 3 (Dossier)",
        "Silver View 4 (Directory)",
        "Silver View 5 (Spotlight)",
        "Silver View 6 (Cupid Drawer)",
        "crisisModalOverlay.is-open",
        "btnCrisisAck",
        "cupid-crisis-card",
        "did NOT persist 12356 after reload",
        "data-wheel-cal='lunar'",
        "data-wheel-rule='yearly'",
        ":done",
        "Inbox Gold tier preservation",
        "__MW_XSS_FIRED",
        "console.error",
        "pageerror",
        "requestfailed",
        "stepUpOtpModal.is-open",
        "verify_organ2_webkit_e2e",
        "return 1",
    ):
        assert required_marker in src, f"scripts/audit_webkit_e2e.py missing {required_marker!r}"

    # Verify Organ-2 E2E script covers all 7 Organ-2 + P0/P1 WebKit assertions
    for o2_marker in (
        "/living-page",
        "/companion/sparks/",
        "/chat/stream",
        "/v1/companion/forget",
        "/v1/circles",
        "/v1/me/ai-consent",
        "ai_consent_required",
        "/dispute-ledger",
        "2,112.00",
        ".voice-seg",
        "4.5",
    ):
        assert o2_marker in organ2_src, f"verify_organ2_webkit_e2e.py missing {o2_marker!r}"

    # Dynamically import pure helper `dynamic_future_date` and confirm it always yields a future date
    spec = importlib.util.spec_from_file_location("audit_webkit_e2e", script_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
        future = mod.dynamic_future_date(3)
        assert isinstance(future, dt.date)
        assert future == dt.date.today() + dt.timedelta(days=3)
    finally:
        sys.modules.pop(spec.name, None)


# =============================================================================
# 8. P0-12 / P1 / P2 iOS Bridge Hardening & WebApp Cross-Layer Gates
# =============================================================================


def test_ios_native_shell_csp_nocache_readyz_passcode_and_silver_evidence_hardening() -> None:
    scheme_src = _read(IOS_BRIDGE_DIR / "MindWeaveSchemeHandler.swift")
    server_sheet_src = _read(IOS_VIEWS_DIR / "ServerConfigSheet.swift")
    bio_src = _read(IOS_BRIDGE_DIR / "BiometricLockManager.swift")
    web_src = _read(IOS_BRIDGE_DIR / "WebContainerView.swift")
    ui_src = _read(IOS_BRIDGE_DIR / "NativeUICoordinator.swift")
    auth_src = _read(IOS_BRIDGE_DIR / "NativeAuthCoordinator.swift")
    webapp_scripts_dir = REPO_ROOT / "src" / "mindweave" / "webapp" / "scripts"
    app_mjs = _read(webapp_scripts_dir / "app.mjs")

    # 1. MindWeaveSchemeHandler: zero 1-year immutable trap, 2 MB RAM cache, strict CSP, app-origin ACAO
    assert "max-age=31536000" not in scheme_src
    assert ", immutable" not in scheme_src
    assert 'let cacheControl = "no-cache"' in scheme_src
    assert "maxCachedAssetBytes = 2 * 1024 * 1024" in scheme_src
    assert 'allowOrigin: "*"' not in scheme_src
    assert '"Access-Control-Allow-Origin": "*"' not in scheme_src
    assert "Content-Security-Policy" in scheme_src
    assert "default-src 'self'" in scheme_src
    assert "frame-ancestors 'none'" in scheme_src
    assert "func healthProbeURLs(for baseURL: URL)" in scheme_src
    assert "func shouldFallbackToHealthz(" in scheme_src

    # 2. ServerConfigSheet probes /readyz first (Cloud Run GFE safe) with zero /healthz UI jargon
    assert "MindWeaveSchemeHandler.healthProbeURLs(for: baseURL)" in server_sheet_src
    assert "正在检测 /readyz" in server_sheet_src
    assert "shouldFallbackToHealthz(" in server_sheet_src
    non_comment_sheet = "\n".join(
        line for line in server_sheet_src.splitlines() if not line.lstrip().startswith("//")
    )
    assert "/healthz" not in non_comment_sheet, (
        "ServerConfigSheet.swift must not expose /healthz jargon in user-facing UI strings!"
    )

    # 3. BiometricLockManager + WebContainerView: fail-closed passcodeFallback + crash-window safe persistence + JS listener
    assert "isAwaitingReauthFallback" in bio_src
    assert "func completePasscodeFallbackAfterReauthReady()" in bio_src
    assert "NativeAudioStore.shared.purgeAllLocalAudio()" in bio_src
    recover_body = bio_src.split("func recoverFromUnavailablePasscode()", 1)[1].split(
        "func completePasscodeFallbackAfterReauthReady()", 1
    )[0]
    complete_body = bio_src.split("func completePasscodeFallbackAfterReauthReady()", 1)[1].split(
        "func openSystemSettings()", 1
    )[0]
    assert "userDefaults.set(false, forKey: Self.storageKey)" not in recover_body
    assert "userDefaults.set(false, forKey: Self.storageKey)" in complete_body
    assert "handlePasscodeDisabledFallback(" in web_src
    assert "schemeHandler.clearSessionCookies()" in web_src
    assert "biometrics.passcodeFallback" in app_mjs, (
        "WebApp must listen for biometrics.passcodeFallback!"
    )

    # 4. Single-fired network.ready (zero duplicate __mwOnNetworkPathReady call)
    assert "__mwOnNetworkPathReady" not in web_src
    assert '"type": "network.ready"' in web_src

    # 5. NativeUICoordinator explicit silver_evidence support + WebApp mwShare base64Data fix
    assert 'normalizedPurpose == "silver_evidence"' in ui_src
    assert "func allowsPhotoPicker(" in ui_src
    assert "silver_evidence" in app_mjs
    assert "hasNativeChannel('mwShare')" in app_mjs
    assert re.search(r"shareNativeFile\(\{[^}]*\bbase64Data\b", app_mjs, re.DOTALL)
    assert "shareNativeFile({ filename, mimeType: 'text/markdown', base64:" not in app_mjs

    # 6. Sign in with Apple bridge wired on mwAuth & matches AppleAuthRequest(displayEmail)
    assert 'case auth = "mwAuth"' in web_src
    assert "NativeAuthCoordinator" in web_src
    assert "ASAuthorizationAppleIDProvider" in auth_src
    assert '"signinwithapple"' in auth_src
    assert "buildAppleAuthResultPayload(" in auth_src
    apple_section = app_mjs.split("async function handleAppleSignIn()", 1)[1][:1200]
    assert "nativeRes.displayEmail" in apple_section
    assert "applePayload.displayEmail" in apple_section
    assert "fullName:" not in apple_section
    assert "email: nativeRes.email" not in apple_section

    # 7. Canonical 金箭 / 银箭 product naming (zero stray 银盾 in user-facing iOS/WebApp copy & all ESM modules)
    index_html = _read(REPO_ROOT / "src" / "mindweave" / "webapp" / "index.html")
    seed_json = _read(
        REPO_ROOT / "src" / "mindweave" / "webapp" / "assets" / "v16" / "seed_bundle.json"
    )
    assert "银盾" not in ui_src
    assert "银盾" not in index_html
    assert "银盾" not in seed_json
    for mjs_file in sorted(webapp_scripts_dir.rglob("*.mjs")):
        assert "银盾" not in _read(mjs_file), f"Stray 银盾 in {mjs_file.relative_to(REPO_ROOT)}"
    assert "银箭" in ui_src
    assert "银箭" in index_html


# =============================================================================
# 9. Real iPhone Simulator S2 Cupid SSE & WebKit CPU Starvation Regression Gates
# =============================================================================


def test_cupid_sse_scheme_handler_asgi_and_animation_guards() -> None:
    scheme_src = _read(IOS_BRIDGE_DIR / "MindWeaveSchemeHandler.swift")
    main_src = _read(REPO_ROOT / "src" / "mindweave" / "main.py")
    svc_src = _read(
        REPO_ROOT / "src" / "mindweave" / "modules" / "companion" / "application" / "service.py"
    )
    css_src = _read(REPO_ROOT / "src" / "mindweave" / "webapp" / "styles" / "app.css")
    js_src = _read(REPO_ROOT / "src" / "mindweave" / "webapp" / "scripts" / "app.mjs")

    # 1. MindWeaveSchemeHandler keys URLSession tasks by (ObjectIdentifier(session), taskIdentifier)
    assert "struct SessionTaskKey: Hashable, Sendable" in scheme_src
    assert "activeTaskKeys: [ObjectIdentifier: SessionTaskKey]" in scheme_src
    assert "schemeTasksByDataTask: [SessionTaskKey: any WKURLSchemeTask]" in scheme_src

    # 2. FastAPI app uses pure ASGI middleware (never Starlette BaseHTTPMiddleware @app.middleware("http"))
    assert "class _RequestContextAndAccessLogMiddleware:" in main_src
    assert '@app.middleware("http")' not in main_src

    # 3. Companion SSE streaming never wraps `stream_companion_reply` in an open DB transaction
    sse_section = svc_src.split("async def prepare_sse_stream", 1)[1]
    assert "session=None," in sse_section
    assert "meter_obj.persist_record" in sse_section

    # 4. Cupid thinking animations avoid 60–90fps software conic-gradient re-rasterization & nonstop rAF
    assert "@keyframes cupidSpin" not in css_src
    assert "animation: cupidSpin" not in css_src
    orb_section = js_src.split("function animateOrbs()", 1)[1][:700]
    assert "setTimeout(animateOrbs" in orb_section
    assert "requestAnimationFrame(animateOrbs" not in orb_section
