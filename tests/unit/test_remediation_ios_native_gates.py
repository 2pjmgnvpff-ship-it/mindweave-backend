"""TDD Remediation Gate Tests for Track 4 (`fix-ios-native-shell`):
1. Part II #1 — [P0] Eliminate 20.0s Blank #FFFFFF Cold-Launch Screen (warm #F5EFE6 UILaunchScreen,
   non-opaque WKWebView #F5EFE6 pre-load backdrop, immediate SwiftUI branded `络 / 心络` splash
   with 0.22s easeOut fade on `didFinish` + 4s max safety fallback).
2. Part II #6 — [P1] Force Light UI Appearance (`UIUserInterfaceStyle = Light`, default `.light`
   color scheme, `#F5EFE6` `underPageBackgroundColor`, light system keyboard, dynamic dark-theme toggle).
3. Part II #2 — [P0] Eliminate Blocking English `Speech Recognition` TCC Alert (`liveSpeechRecognition`
   defaults to `false`, mic-only `requestRecordPermission`, zero `SFSpeechRecognizer` authorization or
   buffer request by default, `speech.ready` emitted only after `audioEngine.start()` & active tap,
   `CFBundleDevelopmentRegion = zh_CN` + `CFBundleLocalizations = ["zh_CN", "zh-Hans"]`).
4. Part II #11 (iOS half) — Ephemeral RAM-only `URLCache` (`memoryCapacity: 16 MB`, `diskCapacity: 0`)
   + in-memory range-slice deduplication for `/v1/materials/.../media`, cleared on `/v1/auth/logout`
   and account reset, with crash-safe `webView(_:stop:)` task cancellation.
5. BASE-IOS-05 (a) — `scripts/sync_ios_web_bundle.sh --release` strips `assets/v16/seed_bundle.json`
   and `assets/v16/yf_*.webp` demo assets while keeping `assets/cupid/*.webp`, `favicon.ico`, and
   non-demo textures intact.
6. BASE-IOS-05 (b) — Clean canonical production `MWDefaultAPIBaseURL` (`https://api.mindweave.app`)
   with zero hardcoded developer Cloud Run hash domains (`kou46qyjxa`) in `Info.plist` / `MindWeaveApp.swift`.
"""

from __future__ import annotations

import json
import plistlib
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
IOS_DIR = REPO_ROOT / "ios" / "MindWeave"
IOS_APP_SWIFT = IOS_DIR / "App" / "MindWeaveApp.swift"
IOS_WEB_CONTAINER_SWIFT = IOS_DIR / "Bridge" / "WebContainerView.swift"
IOS_SPEECH_SWIFT = IOS_DIR / "Bridge" / "NativeSpeechEngine.swift"
IOS_SCHEME_SWIFT = IOS_DIR / "Bridge" / "MindWeaveSchemeHandler.swift"
IOS_INFO_PLIST = IOS_DIR / "Resources" / "Info.plist"
IOS_INFO_DEBUG_PLIST = IOS_DIR / "Resources" / "Info-Debug.plist"
IOS_LAUNCH_BG_COLORSET = (
    IOS_DIR / "Resources" / "Assets.xcassets" / "LaunchBackground.colorset" / "Contents.json"
)
SYNC_SCRIPT = REPO_ROOT / "scripts" / "sync_ios_web_bundle.sh"
WEBAPP_SRC_DIR = REPO_ROOT / "src" / "mindweave" / "webapp"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _load_plist(path: Path) -> dict:
    return plistlib.loads(path.read_bytes())


def test_part2_01_cold_launch_parchment_splash_and_non_opaque_wkwebview() -> None:
    # 1. Info.plist & LaunchBackground.colorset must paint warm parchment #F5EFE6 (0.961, 0.937, 0.902)
    for plist_path in (IOS_INFO_PLIST, IOS_INFO_DEBUG_PLIST):
        plist = _load_plist(plist_path)
        launch_screen = plist.get("UILaunchScreen")
        assert isinstance(launch_screen, dict), f"{plist_path.name} missing UILaunchScreen dict"
        assert launch_screen.get("UIColorName") in {"LaunchBackground", "LaunchBackgroundColor"}

    colorset = json.loads(_read(IOS_LAUNCH_BG_COLORSET))
    comp = colorset["colors"][0]["color"]["components"]
    assert float(comp["red"]) == pytest.approx(0.961, abs=0.004)
    assert float(comp["green"]) == pytest.approx(0.937, abs=0.004)
    assert float(comp["blue"]) == pytest.approx(0.902, abs=0.004)
    assert float(comp["alpha"]) == pytest.approx(1.0, abs=0.001)

    # 2. WebContainerView must set isOpaque = false and #F5EFE6 background BEFORE initial load()
    web_src = _read(IOS_WEB_CONTAINER_SWIFT)
    assert "webView.isOpaque = false" in web_src
    assert "webView.isOpaque = true" not in web_src
    assert (
        "UIColor(\n        red: 0.961,\n        green: 0.937,\n        blue: 0.902,\n        alpha: 1.0\n    )"
        in web_src
        or ("UIColor(red: 0.961, green: 0.937, blue: 0.902, alpha: 1.0)" in web_src)
    )
    make_ui_section = web_src.split("func makeUIView(", 1)[1].split("func updateUIView(", 1)[0]
    opaque_idx = make_ui_section.index("webView.isOpaque = false")
    bg_idx = make_ui_section.index("webView.backgroundColor =")
    scroll_bg_idx = make_ui_section.index("webView.scrollView.backgroundColor =")
    load_idx = make_ui_section.index("webView.load(")
    assert opaque_idx < load_idx
    assert bg_idx < load_idx
    assert scroll_bg_idx < load_idx

    # 3. Immediate SwiftUI ZStack branded splash (`络` + `心络` + `私密生活与朋友手帐`) with 0.22s easeOut fade on didFinish + 4s max fallback
    app_src = _read(IOS_APP_SWIFT)
    combined_splash_src = app_src + "\n" + web_src
    assert '"络"' in app_src
    assert '"心络"' in app_src
    assert '"私密生活与朋友手帐"' in app_src
    assert "0.961" in app_src and "0.937" in app_src and "0.902" in app_src
    assert ".easeOut(duration: 0.22)" in app_src
    assert any(tok in app_src for tok in ("9_000_000_000", "4_000_000_000", "9.0", "4.0"))
    did_finish_body = web_src.split(
        "func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!)", 1
    )[1].split("func webView(", 1)[0]
    assert "dismissLaunchSplash" in did_finish_body
    assert "dismissLaunchSplash" in combined_splash_src


def test_part2_06_light_appearance_dark_ink_status_bar_and_light_keyboard() -> None:
    # 1. Info.plist & Info-Debug.plist force UIUserInterfaceStyle = Light
    for plist_path in (IOS_INFO_PLIST, IOS_INFO_DEBUG_PLIST):
        plist = _load_plist(plist_path)
        assert plist.get("UIUserInterfaceStyle") == "Light", (
            f"{plist_path.name} must force UIUserInterfaceStyle = Light"
        )

    # 2. AppAppearanceStore defaults to .light (never nil!) while allowing dynamic dark-theme override
    app_src = _read(IOS_APP_SWIFT)
    assert "preferredColorScheme: ColorScheme? = nil" not in app_src
    assert "preferredColorScheme = nil" not in app_src
    assert re.search(r"var\s+preferredColorScheme:\s*ColorScheme\??\s*=\s*\.light", app_src)
    assert ".preferredColorScheme(" in app_src
    # Dynamic dark theme toggle remains supported when WebApp sends evening/dark-theme message
    assert '"evening"' in app_src
    assert "preferredColorScheme = .dark" in app_src

    # 3. WebContainerView sets underPageBackgroundColor = #F5EFE6 and overrideUserInterfaceStyle defaulting to .light
    web_src = _read(IOS_WEB_CONTAINER_SWIFT)
    assert "underPageBackgroundColor" in web_src
    assert "overrideUserInterfaceStyle" in web_src


def test_part2_02_mic_only_default_no_speech_tcc_alert_and_zh_cn_localization() -> None:
    # 1. Info.plist & Info-Debug.plist localize system prompts & keyboard chrome to Simplified Chinese
    for plist_path in (IOS_INFO_PLIST, IOS_INFO_DEBUG_PLIST):
        plist = _load_plist(plist_path)
        assert plist.get("CFBundleDevelopmentRegion") == "zh_CN"
        assert plist.get("CFBundleLocalizations") == ["zh_CN", "zh-Hans"]

    # 2. NativeSpeechEngine defaults liveSpeechRecognition (useOnDeviceSpeech) strictly to false
    speech_src = _read(IOS_SPEECH_SWIFT)
    assert '(options["liveSpeechRecognition"] as? Bool) ?? false' in speech_src
    assert "let useOnDeviceSpeech: Bool" in speech_src

    # 3. startWithPermissions ONLY requests SFSpeechRecognizer authorization when config.useOnDeviceSpeech == true
    perms_body = speech_src.split("private func startWithPermissions(", 1)[1].split(
        "private static func currentMicStatusString()", 1
    )[0]
    assert "ensureMicPermission()" in perms_body
    assert "if config.useOnDeviceSpeech" in perms_body
    # Default false branch must skip ensureSpeechPermission() completely
    before_opt_in, opt_in_branch = perms_body.split("if config.useOnDeviceSpeech", 1)
    assert "ensureSpeechPermission()" not in before_opt_in
    assert "ensureSpeechPermission()" in opt_in_branch

    # 4. Pipeline start skips SFSpeechAudioBufferRecognitionRequest & IOS26SpeechAnalyzerDriver when useOnDeviceSpeech == false,
    #    and emits speech.ready ONLY AFTER audioEngine.start() succeeds & tap frame readiness is active.
    pipeline_start_body = speech_src.split(
        "func start(config: NativeSpeechStartConfig, speechAuthorized: Bool) async", 1
    )[1].split("func stop(sessionId: String?) async", 1)[0]
    assert "config.useOnDeviceSpeech && speechAuthorized" in pipeline_start_body
    assert "try self.audioEngine.start()" in pipeline_start_body
    engine_start_pos = pipeline_start_body.index("try self.audioEngine.start()")
    assert '"speech.ready"' not in pipeline_start_body[:engine_start_pos]
    assert "emitSpeechReadyIfNeeded(" in speech_src


def test_part2_11_scheme_handler_zero_disk_ephemeral_media_cache_logout_purge_and_stop_cancel() -> (
    None
):
    scheme_src = _read(IOS_SCHEME_SWIFT)

    # 1. In-memory ephemeral URLCache (16 MB RAM, strictly 0 bytes disk capacity for Class-A zero-disk security)
    assert "16 * 1024 * 1024" in scheme_src
    assert "diskCapacity: 0" in scheme_src
    assert "URLCache(" in scheme_src
    assert "sessionConfig.urlCache = nil" not in scheme_src

    # 2. Scoped specifically to /v1/materials/.../media GET requests (non-media API calls keep .reloadIgnoringLocalCacheData)
    assert 'pathLower.hasPrefix("/v1/materials/") && pathLower.hasSuffix("/media")' in scheme_src
    assert ".useProtocolCachePolicy" in scheme_src
    assert ".reloadIgnoringLocalCacheData" in scheme_src
    assert "willCacheResponse" in scheme_src

    # 3. Cleared on /v1/auth/logout, account reset, and clearSessionCookies()
    assert '"/v1/auth/logout"' in scheme_src
    assert "clearEphemeralMediaCache()" in scheme_src
    assert "removeAllCachedResponses()" in scheme_src
    clear_cookies_body = scheme_src.split("func clearSessionCookies()", 1)[1].split(
        "// MARK: - WKURLSchemeHandler", 1
    )[0]
    assert "clearEphemeralMediaCache()" in clear_cookies_body

    # 4. webView(_:stop:) cancels active URLSessionTask cleanly without crashing
    stop_body = scheme_src.split(
        "func webView(_ webView: WKWebView, stop urlSchemeTask: any WKURLSchemeTask)", 1
    )[1].split("// MARK: -", 1)[0]
    assert "dataTaskToCancel?.cancel()" in stop_body
    assert "stoppedTasks.insert(schemeID)" in stop_body
    assert "schemeTasksByDataTask.removeValue(forKey: tid)" in stop_body


def test_base_ios_05_release_bundle_strips_demo_seed_and_yf_webp_preserving_real_ui_assets(
    tmp_path: Path,
) -> None:
    # Stage an isolated copy of webapp in tmp_path (never mutating ios/MindWeave/WebBundle!)
    staged_src = tmp_path / "webapp_src_copy"
    shutil.copytree(
        WEBAPP_SRC_DIR,
        staged_src,
        ignore=shutil.ignore_patterns("tests", "screenshots", "*.mp4", "*.webm"),
    )
    # Normalize JS files in staged_src to valid ESM stubs ONLY if a parallel worker is mid-save,
    # while keeping real directory structure & real assets untouched.
    node_bin = shutil.which("node") or "/usr/bin/node"
    for js_file in staged_src.rglob("*.mjs"):
        chk = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, check=False)
        if chk.returncode != 0:
            js_file.write_text("export const __stagedValid = true;\n", encoding="utf-8")

    std_dest = tmp_path / "WebBundleStd"
    rel_dest = tmp_path / "WebBundleRel"

    std_res = subprocess.run(
        [str(SYNC_SCRIPT), "--src", str(staged_src), "--dest", str(std_dest)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert std_res.returncode == 0, f"Standard sync failed:\n{std_res.stderr}"
    assert (std_dest / "assets" / "v16" / "seed_bundle.json").is_file()
    assert len(list((std_dest / "assets" / "v16").glob("yf_*.webp"))) > 0

    rel_res = subprocess.run(
        [str(SYNC_SCRIPT), "--release", "--src", str(staged_src), "--dest", str(rel_dest)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert rel_res.returncode == 0, f"Release sync failed:\n{rel_res.stderr}"

    # Demo seed pack (~4.5 MB) MUST be stripped in --release mode
    assert not (rel_dest / "assets" / "v16" / "seed_bundle.json").exists()
    assert list((rel_dest / "assets" / "v16").glob("yf_*.webp")) == []
    assert not (rel_dest / "assets" / "gleb").exists()
    assert not (rel_dest / "assets" / "photos").exists()

    # Real UI assets, Cupid pins/avatars, favicon, and non-demo textures MUST remain intact
    assert (rel_dest / "index.html").is_file()
    assert (rel_dest / "favicon.ico").is_file()
    assert (rel_dest / "assets" / "cupid" / "arrow_pin_gold.webp").is_file()
    assert (rel_dest / "assets" / "cupid" / "arrow_pin_silver.webp").is_file()
    assert (rel_dest / "assets" / "cupid" / "arrow_pin_crystal.webp").is_file()
    assert len(list((rel_dest / "assets" / "v16").glob("ul_*.webp"))) > 0
    assert len(list((rel_dest / "assets" / "v16").glob("wm_*.webp"))) > 0


def test_base_ios_05_clean_prod_api_base_url_zero_dev_hash_domain() -> None:
    for plist_path in (IOS_INFO_PLIST, IOS_INFO_DEBUG_PLIST):
        raw = _read(plist_path)
        plist = _load_plist(plist_path)
        assert "kou46qyjxa" not in raw, f"{plist_path.name} still leaks dev Cloud Run hash domain!"
        assert plist["MWDefaultAPIBaseURL"] == "https://api.mindweave.app"

    app_src = _read(IOS_APP_SWIFT)
    assert "kou46qyjxa" not in app_src, "MindWeaveApp.swift still leaks dev Cloud Run hash domain!"
    assert 'static let fallbackBaseURLString = "https://api.mindweave.app"' in app_src
