"""Comprehensive regression & product-design UX guardrail tests for holistic optimizations."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from typing import Any
from uuid import uuid4

import httpx
import pytest
from ml.lora.export_cupid_4bit_g4 import (
    _build_atem_stopping_criteria_list,
    truncate_atem_first_turn_output,
)

from mindweave.ai.adapters.openai_compatible import OpenAICompatibleAdapter
from mindweave.ai.gateway import ModelGateway
from mindweave.ai.schemas.contracts import (
    CompanionChatInput,
    ContextFactItem,
)
from mindweave.core.clock import SystemClock
from mindweave.core.config import Settings
from mindweave.core.crypto import (
    CryptoError,
    EnvelopeCipher,
    EnvKekProvider,
    RotatingKekProvider,
)
from mindweave.core.dependencies import AppContainer, enforce_route_rate_limit
from mindweave.core.errors import NotFoundError, RateLimitedError
from mindweave.core.ratelimit import (
    PostgresDistributedRateLimiter,
    TokenBucketRateLimiter,
    anonymize_rate_limit_subject,
)
from mindweave.core.storage import S3CompatibleEncryptedBlobStore
from mindweave.modules.companion.domain.atem_protocol import AtemStreamingParser
from mindweave.modules.companion.domain.output_guard import sanitize_text
from mindweave.modules.memory.domain.forget_matcher import ForgetScrubMatcher
from mindweave.shared.enums import FactType, Tier
from mindweave.shared.scopes import UserScope

REPO_ROOT = Path(__file__).resolve().parents[2]
WEBAPP_DIR = REPO_ROOT / "src" / "mindweave" / "webapp"


@pytest.mark.asyncio
async def test_gateway_ephemeral_payload_sandbox_resolves_spontaneous_lora_tool_calls() -> None:
    """Verify `generate_companion_reply` resolves spontaneous Organ-2 ATEM tool calls in RAM."""
    captured_bodies: list[dict[str, Any]] = []
    rec_id = uuid4()
    person_id = uuid4()

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_bodies.append(body)
        turn_idx = len(captured_bodies)
        if turn_idx == 1:
            atem_call = (
                "<|channel|>self\n先查阿宁的饮食忌口记录。<|end|>\n"
                "<|channel|>commentary\n我去翻翻你们记在手帐里的忌口细节…<|end|>\n"
                '<atem:function_calls>[{"id":"c1","name":"memory.search",'
                '"arguments":{"query":"芒果 过敏 忌口"}}]</atem:function_calls>'
            )
            return httpx.Response(
                200,
                json={
                    "model": "mw-cupid-dpo-lora",
                    "choices": [{"message": {"role": "assistant", "content": atem_call}}],
                    "usage": {"prompt_tokens": 120, "completion_tokens": 42},
                },
            )

        msgs_dump = json.dumps(body.get("messages", []), ensure_ascii=False)
        assert str(rec_id) in msgs_dump
        final_json = json.dumps(
            {
                "safety_flag": "normal",
                "reply_text": f"千万别点芒果甜品，阿宁对芒果严重过敏 [rec_{rec_id}]。",
                "whisper_note": "忌口已核对无误。",
                "cited_record_ids": [str(rec_id)],
                "has_unrecorded_gap": False,
                "alternative_perspectives": [],
                "actionable_suggestions": ["改点清润的椰奶冻"],
                "disclaimer": None,
            },
            ensure_ascii=False,
        )
        return httpx.Response(
            200,
            json={
                "model": "mw-cupid-dpo-lora",
                "choices": [{"message": {"role": "assistant", "content": final_json}}],
                "usage": {"prompt_tokens": 190, "completion_tokens": 68},
            },
        )

    settings = Settings(
        _env_file=None,
        environment="test",
        ai_primary_provider="lora",
        ai_fallback_provider="none",
        lora_base_url="http://mock-organ2-8009/v1",
        lora_cupid_model="mw-cupid-dpo-lora",
        lora_api_key="EMPTY",
    )
    adapter = OpenAICompatibleAdapter(
        provider_name="lora",
        api_key="EMPTY",
        base_url="http://mock-organ2-8009/v1",
        default_model="mw-cupid-dpo-lora",
        transport=httpx.MockTransport(_mock_handler),
    )
    gw = ModelGateway(settings, adapters={"lora": adapter})
    out, _, profile = await gw.generate_companion_reply(
        scope=UserScope(uuid4()),
        payload=CompanionChatInput(
            person_id=person_id,
            person_name="阿宁",
            tier=Tier.GOLD,
            confirmed_facts=[
                ContextFactItem(
                    record_id=rec_id,
                    fact_id=uuid4(),
                    fact_type=FactType.TABOO,
                    content="对芒果严重过敏，沾一点都会起疹子",
                    happened_on="2026-11-20",
                )
            ],
            user_message="今晚请阿宁吃火锅甜品能点芒果冰吗？",
        ),
    )
    assert len(captured_bodies) == 2
    assert "response_format" not in captured_bodies[0]
    assert captured_bodies[0]["chat_template_kwargs"]["tools"] == []
    assert captured_bodies[1]["response_format"]["type"] == "json_schema"
    assert profile == "lora:mw-cupid-dpo-lora"
    assert "芒果" in out.reply_text
    assert f"[rec_{rec_id}]" in out.reply_text
    assert out.cited_record_ids == [rec_id]


def test_w4a16_atem_first_turn_truncation_and_stopping_criteria() -> None:
    """Verify Turn-5 style 512-token runaway continuation is cleanly truncated at Round-1 closure."""
    runaway_raw = (
        "<|channel|>self\n先查室友饮食忌口并锁定发言归属。<|end|>\n"
        "<|channel|>commentary\n我去翻翻你们上次记在手帐里的那页细节…<|end|>\n"
        '<atem:function_calls>[{"id":"call_1","name":"memory.trace_provenance",'
        '"arguments":{"query":"花生 过敏"}}]</atem:function_calls>\n'
        "<|channel|>self\n模拟第二轮未闭合截断...\n<atem:function_cal"
    )
    clipped = truncate_atem_first_turn_output(runaway_raw)
    parser = AtemStreamingParser()
    parser.feed(clipped)
    parsed = parser.finalize()
    assert parser.has_malformed_tool_call is False
    assert len(parsed.tool_calls) == 1
    assert parsed.tool_calls[0].name == "memory.trace_provenance"

    class _DummyTokenizer:
        def decode(self, ids: list[int], skip_special_tokens: bool = False) -> str:
            table = {
                1: "<|channel|>self\n思考<|end|>",
                2: '<atem:function_calls>[{"name":"memory.search","arguments":{}}]',
                3: "</atem:function_calls>",
                4: "<atem:function_cal",
            }
            return "".join(table.get(i, "") for i in ids)

    class _DummyTf:
        StoppingCriteria = object
        StoppingCriteriaList = list

    criteria = _build_atem_stopping_criteria_list(_DummyTf, _DummyTokenizer(), prompt_len=2)
    assert criteria[0]([[99, 98, 1, 2]], None) is False
    assert criteria[0]([[99, 98, 1, 2, 3]], None) is True


def test_chat_minimal_anti_slop_strips_bot_openers_but_preserves_warm_friend_tone() -> None:
    """Verify `chat:minimal` anti-slop removes customer-service bot headers without hurting warmth."""
    slop_1 = sanitize_text("好的，收到你的消息啦！听起来今天排练真挺累的，今晚早点歇着别硬撑。")
    assert slop_1.cleaned_text == "听起来今天排练真挺累的，今晚早点歇着别硬撑。"

    slop_2 = sanitize_text("作为一个AI助手，我建议你先把当时的聊天截图按时间线保存下来。")
    assert slop_2.cleaned_text == "我建议你先把当时的聊天截图按时间线保存下来。"

    warm_ok = sanitize_text("收到啦，今晚好好睡一觉，明天我们再一起捋这件事。")
    assert warm_ok.cleaned_text == "收到啦，今晚好好睡一觉，明天我们再一起捋这件事。"


def test_envelope_cipher_cached_blind_subkey_zeroization_and_kek_rotation() -> None:
    """Verify O(1) cached blind subkey parity, byte-level zeroization on shred, and KEK rotation."""
    kek_v1 = EnvKekProvider(kek_hex="11" * 32, kek_id="kek-v1")
    kek_v2 = EnvKekProvider(kek_hex="22" * 32, kek_id="kek-v2")
    uid = uuid4()

    cipher_v1 = EnvelopeCipher(kek_v1)
    wrapped_v1, kid_v1 = cipher_v1.generate_wrapped_dek(uid)
    assert kid_v1 == "kek-v1"
    dek = cipher_v1.load_dek(user_id=uid, wrapped_dek=wrapped_v1, kek_id=kid_v1)

    cached_entry = cipher_v1._cache[uid]
    assert isinstance(cached_entry.dek, bytearray)
    assert isinstance(cached_entry.blind_subkey, bytearray)
    dek_buf_ref = cached_entry.dek
    subkey_buf_ref = cached_entry.blind_subkey
    assert any(b != 0 for b in subkey_buf_ref)

    h_fast = cipher_v1.compute_user_blind_index(
        user_id=uid,
        dek=dek,
        domain="alias",
        normalized_value="满子",
    )
    h_static = EnvelopeCipher.compute_blind_index(
        dek,
        user_id=uid,
        domain="alias",
        normalized_value="满子",
    )
    assert h_fast == h_static

    cipher_v1.evict_user_dek(uid)
    assert all(b == 0 for b in dek_buf_ref)
    assert all(b == 0 for b in subkey_buf_ref)

    rotating = RotatingKekProvider(primary=kek_v2, historical=(kek_v1,))
    cipher_rot = EnvelopeCipher(rotating)
    assert cipher_rot.kek_id == "kek-v2"
    unwrapped_legacy = cipher_rot.load_dek(user_id=uid, wrapped_dek=wrapped_v1, kek_id="kek-v1")
    assert unwrapped_legacy == dek

    uid_new = uuid4()
    wrapped_v2, kid_v2 = cipher_rot.generate_wrapped_dek(uid_new)
    assert kid_v2 == "kek-v2"
    with pytest.raises(CryptoError, match="Unknown KEK id"):
        cipher_rot.load_dek(user_id=uid_new, wrapped_dek=wrapped_v2, kek_id="kek-unknown")


@pytest.mark.asyncio
async def test_s3_compatible_encrypted_blob_store_sigv4_aead_and_prefix_purge() -> None:
    """Verify zero-SDK SigV4 S3 store encrypts before upload, binds AAD, and purges user prefixes."""
    bucket_objects: dict[str, tuple[bytes, dict[str, str]]] = {}

    def _s3_mock(req: httpx.Request) -> httpx.Response:
        auth = req.headers.get("authorization", "")
        assert auth.startswith("AWS4-HMAC-SHA256 Credential=AKIA_TEST/")
        assert "x-amz-content-sha256" in req.headers
        assert "x-amz-date" in req.headers

        path = req.url.path
        if req.method == "GET" and req.url.params.get("list-type") == "2":
            prefix = req.url.params.get("prefix", "")
            matched = sorted(k for k in bucket_objects if k.startswith(prefix))
            items_xml = "".join(f"<Contents><Key>{k}</Key></Contents>" for k in matched)
            xml_body = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                f"<ListBucketResult><IsTruncated>false</IsTruncated>{items_xml}</ListBucketResult>"
            )
            return httpx.Response(200, text=xml_body, headers={"content-type": "application/xml"})

        assert path.startswith("/mw-vault/")
        obj_key = path[len("/mw-vault/") :]
        if req.method == "PUT":
            bucket_objects[obj_key] = (req.content, dict(req.headers))
            return httpx.Response(200)
        if req.method == "GET":
            if obj_key not in bucket_objects:
                return httpx.Response(404)
            raw_bytes, hdrs = bucket_objects[obj_key]
            return httpx.Response(
                200,
                content=raw_bytes,
                headers={
                    "content-type": "application/octet-stream",
                    "x-amz-meta-mw-content-type": hdrs.get(
                        "x-amz-meta-mw-content-type",
                        "application/octet-stream",
                    ),
                },
            )
        if req.method == "DELETE":
            bucket_objects.pop(obj_key, None)
            return httpx.Response(204)
        return httpx.Response(405)

    cipher = EnvelopeCipher(EnvKekProvider(kek_hex="33" * 32, kek_id="kek-s3"))
    store = S3CompatibleEncryptedBlobStore(
        endpoint_url="https://s3.ap-east-1.example.com",
        bucket="mw-vault",
        access_key_id="AKIA_TEST",
        secret_access_key="SECRET_TEST_KEY",
        cipher=cipher,
        region="ap-east-1",
        key_prefix="prod",
        transport=httpx.MockTransport(_s3_mock),
    )

    u1 = uuid4()
    u2 = uuid4()
    dek1 = os.urandom(32)
    dek2 = os.urandom(32)
    secret_voice = b"MINDWEAVE_PRIVATE_VOICE_MEMO_PAYLOAD_2026"

    await store.put_encrypted(
        user_id=u1,
        dek=dek1,
        object_key=f"{u1}/audio/memo1.m4a",
        plaintext=secret_voice,
        content_type="audio/mp4",
    )
    await store.put_encrypted(
        user_id=u1,
        dek=dek1,
        object_key=f"{u1}/photos/p1.webp",
        plaintext=b"WEBP_SECRET",
        content_type="image/webp",
    )
    await store.put_encrypted(
        user_id=u2,
        dek=dek2,
        object_key=f"{u2}/audio/other.m4a",
        plaintext=b"USER2_VOICE",
        content_type="audio/mp4",
    )

    stored_raw, stored_hdrs = bucket_objects[f"prod/{u1}/audio/memo1.m4a"]
    assert secret_voice not in stored_raw
    assert stored_hdrs["content-type"] == "application/octet-stream"

    pt, ctype = await store.get_decrypted(
        user_id=u1,
        dek=dek1,
        object_key=f"{u1}/audio/memo1.m4a",
    )
    assert pt == secret_voice
    assert ctype == "audio/mp4"

    with pytest.raises(CryptoError):
        await store.get_decrypted(
            user_id=u2,
            dek=dek1,
            object_key=f"{u1}/audio/memo1.m4a",
        )

    purged = await store.delete_user_prefix(user_id=u1)
    assert purged == 2
    with pytest.raises(NotFoundError):
        await store.get_decrypted(user_id=u1, dek=dek1, object_key=f"{u1}/audio/memo1.m4a")
    pt2, _ = await store.get_decrypted(user_id=u2, dek=dek2, object_key=f"{u2}/audio/other.m4a")
    assert pt2 == b"USER2_VOICE"


@pytest.mark.asyncio
async def test_rate_limiter_zero_pii_ip_anonymization_lru_and_offline_insurance() -> None:
    """Verify zero-PII IP hashing in route rate limiters, idle bucket pruning, and PG fallback."""
    settings = Settings(_env_file=None, environment="test")
    container = AppContainer.build(settings, clock=SystemClock())
    try:
        raw_ip = "203.0.113.88"
        enforce_route_rate_limit(
            container,
            bucket="chat",
            user_id=uuid4(),
            client_ip=raw_ip,
            prod_capacity=5,
            dev_capacity=5,
            window_seconds=60.0,
        )
        all_keys = list(container.rate_limiter._buckets.keys())
        assert all(raw_ip not in k for k in all_keys)
        expected_digest = anonymize_rate_limit_subject(raw_ip)
        assert any(expected_digest in k for k in all_keys)
    finally:
        await container.db.dispose()

    dist_limiter = PostgresDistributedRateLimiter(fallback=TokenBucketRateLimiter(max_buckets=16))
    await dist_limiter.check_async(None, "rl:test:u1", capacity=2, refill_per_second=0.01)
    await dist_limiter.check_async(None, "rl:test:u1", capacity=2, refill_per_second=0.01)
    with pytest.raises(RateLimitedError):
        await dist_limiter.check_async(None, "rl:test:u1", capacity=2, refill_per_second=0.01)


def test_verify_live_openapi_accepts_cloudrun_gfe_healthz_404_when_readyz_healthy() -> None:
    """Verify `verify_live_openapi.sh` passes on Cloud Run GFE `/healthz` HTML 404 + `/readyz` 200."""
    verify_script = REPO_ROOT / "scripts" / "verify_live_openapi.sh"
    bash_bin = shutil.which("bash") or "/bin/bash"
    html_body = (WEBAPP_DIR / "index.html").read_text(encoding="utf-8")
    openapi_bytes = (REPO_ROOT / "openapi" / "openapi.json").read_bytes()
    gfe_404_html = (
        b"<!DOCTYPE html><html lang=en><title>Error 404 (Not Found)!!1</title>"
        b"<p><b>404.</b> That's an error. The requested URL <code>/healthz</code> "
        b"was not found on this server. Google</p></html>"
    )

    class _GfeHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/healthz":
                self.send_response(404)
                self.send_header("Content-Type", "text/html; charset=UTF-8")
                self.end_headers()
                self.wfile.write(gfe_404_html)
            elif self.path == "/readyz":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"status":"ready","database":"ok"}')
            elif self.path == "/":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(html_body.encode("utf-8"))
            elif self.path == "/scripts/app.mjs":
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript")
                self.end_headers()
                self.wfile.write(b"export const READY = true;\n")
            elif self.path == "/openapi.json":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(openapi_bytes)
            else:
                self.send_response(404)
                self.end_headers()

    server = HTTPServer(("127.0.0.1", 0), _GfeHandler)
    port = server.server_address[1]
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        res = subprocess.run(
            [bash_bin, str(verify_script), f"http://127.0.0.1:{port}"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"Expected GFE 404 pass, got:\n{res.stdout}\n{res.stderr}"
        assert "Google Cloud Run GFE reserved path" in res.stdout
    finally:
        server.shutdown()
        server.server_close()


def test_pure_domain_forget_matcher_and_product_ios26_ux_guardrails() -> None:
    """Verify pure domain `ForgetScrubMatcher`, zero-build ESM modules, CSS `@layer` & iOS UX gates."""
    matcher = ForgetScrubMatcher.from_phrases(explicit_phrases=["2026年11月15日的漏水"])
    assert matcher.matches_text("2026-11-15 满子说卫生间漏水明早物业来看") is True
    assert matcher.matches_text("2026-11-15 和老周去吃烧烤") is False

    mjs_files = sorted((WEBAPP_DIR / "scripts").rglob("*.mjs"))
    assert len(mjs_files) >= 6
    for mjs in mjs_files:
        src = mjs.read_text(encoding="utf-8")
        assert "window.alert(" not in src, f"Blocking alert() in {mjs}"
        assert "window.confirm(" not in src, f"Blocking confirm() in {mjs}"
        assert "window.prompt(" not in src, f"Blocking prompt() in {mjs}"

    css_raw = (WEBAPP_DIR / "styles" / "app.css").read_text(encoding="utf-8")
    assert "@layer reset, tokens, base, layout, components, sheets, modals, utilities;" in css_raw

    css_no_comments = re.sub(r"/\*.*?\*/", "", css_raw, flags=re.DOTALL)
    depth = 0
    in_hover_mq = False
    hover_mq_depth = -1
    for idx, ln in enumerate(css_no_comments.splitlines(), 1):
        if "@media" in ln and "hover" in ln:
            in_hover_mq = True
            hover_mq_depth = depth
        if ":hover" in ln and "@media" not in ln:
            assert in_hover_mq, f"Unguarded sticky-touch :hover at line {idx}: {ln}"
        depth += ln.count("{") - ln.count("}")
        if in_hover_mq and depth <= hover_mq_depth:
            in_hover_mq = False
            hover_mq_depth = -1

    swift_sheet = (REPO_ROOT / "ios" / "MindWeave" / "Views" / "ServerConfigSheet.swift").read_text(
        encoding="utf-8"
    )
    assert "mindweave://app/readyz" in swift_sheet
    assert "正在检测 /healthz" not in swift_sheet
