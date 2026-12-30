"""Unit tests for Organ-1 Edge (`Qwen3-VL-2B-Instruct`) iPhone compression stack.

Covers:
1. Deterministic Pydantic v2 -> llama.cpp GBNF grammar compiler & committed iOS bundle parity
2. Holdout-240 ground-truth schema compatibility against frozen Organ-1 contracts
3. Realistic iPhone 6 GB vs 8 GB+ Jetsam memory envelopes (2B split GGUF passes, 8B fails)
4. Domain imatrix corpus builder, GGUF conversion planner, and strict 6-gate release manifest verifier
5. Live `llama-server` GBNF + 768x768 image downscaling support in `evaluate_holdout.py`
6. 2B Edge LLaMA-Factory configs, iOS Swift bridge wiring, and canonical 金箭/银箭 hygiene
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from ml.prearchive.edge_gbnf import (
    ORGAN1_STRUCTURED_TASKS,
    canonical_json_for_task,
    compile_task_gbnf,
    export_all_edge_grammars,
    validate_gbnf_syntax,
)
from ml.prearchive.evaluate_holdout import (
    _maybe_downscale_image_bytes,
    build_vllm_holdout_predictor,
)
from ml.prearchive.export_edge_gguf import (
    EDGE_IMAGE_MAX_PIXELS,
    IPHONE_6GB_SAFE_JETSAM_MB,
    IPHONE_8GB_SAFE_JETSAM_MB,
    build_gguf_conversion_commands,
    build_manifest_from_eval,
    build_prearchive_imatrix_corpus,
    estimate_iphone_edge_footprint,
    verify_edge_manifest,
)
from ml.prearchive.schemas import PreArchiveCandidate
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]
IOS_GRAMMAR_DIR = REPO_ROOT / "ios" / "MindWeave" / "Resources" / "EdgeGrammars"


def test_gbnf_compiler_validates_all_tasks_and_matches_committed_ios_bundle(
    tmp_path: Path,
) -> None:
    assert set(ORGAN1_STRUCTURED_TASKS) == {
        "extract_record",
        "parse_screenshot",
        "consolidate_memory",
        "safety_classify",
    }

    exported = export_all_edge_grammars(tmp_path)
    committed_manifest = json.loads(
        (IOS_GRAMMAR_DIR / "grammars_manifest.json").read_text(encoding="utf-8")
    )
    assert set(exported) == set(ORGAN1_STRUCTURED_TASKS)
    assert committed_manifest["version"] == "organ1-edge-gbnf-v1"

    for task_name in ORGAN1_STRUCTURED_TASKS:
        gbnf = compile_task_gbnf(task_name)
        defined_rules = validate_gbnf_syntax(gbnf)
        assert "root" in defined_rules

        committed_file = IOS_GRAMMAR_DIR / f"{task_name}.gbnf"
        assert committed_file.is_file(), f"Missing committed iOS grammar {committed_file}"
        committed_text = committed_file.read_text(encoding="utf-8")
        assert committed_text == gbnf, (
            f"Committed {committed_file.name} drifted from ml/prearchive/edge_gbnf.py; "
            "re-run `python -m ml.prearchive.edge_gbnf --out-dir ios/MindWeave/Resources/EdgeGrammars`."
        )
        expected_sha = hashlib.sha256(gbnf.encode("utf-8")).hexdigest()
        assert committed_manifest["tasks"][task_name]["sha256"] == expected_sha
        assert exported[task_name]["sha256"] == expected_sha


def test_holdout_240_structured_targets_conform_to_frozen_organ1_contracts() -> None:
    holdout_path = REPO_ROOT / "evals" / "cases" / "prearchive_multimodal_holdout_240.jsonl"
    assert holdout_path.is_file()

    validated_counts: dict[str, int] = dict.fromkeys(ORGAN1_STRUCTURED_TASKS, 0)
    with holdout_path.open("r", encoding="utf-8") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            row = json.loads(line)
            task = row.get("target_task")
            if task not in ORGAN1_STRUCTURED_TASKS:
                continue
            raw_det = row.get("deterministic_output_json")
            if isinstance(raw_det, str) and raw_det.strip():
                expected_obj = json.loads(raw_det)
                if isinstance(expected_obj, dict):
                    canonical = canonical_json_for_task(task, expected_obj)
                    assert canonical.startswith("{")
                    validated_counts[task] += 1

    assert sum(validated_counts.values()) > 0
    assert validated_counts["parse_screenshot"] > 0


def test_iphone_jetsam_memory_envelopes_pass_2b_split_gguf_and_reject_8b() -> None:
    llm_2b_q4_bytes = int(1.10 * 1024 * 1024 * 1024)
    mmproj_q8_bytes = 420 * 1024 * 1024

    env_6gb = estimate_iphone_edge_footprint(
        llm_size_bytes=llm_2b_q4_bytes,
        mmproj_size_bytes=mmproj_q8_bytes,
        device_tier="iphone_6gb",
    )
    assert env_6gb.within_budget is True
    assert env_6gb.text_peak_mb <= IPHONE_6GB_SAFE_JETSAM_MB
    # 6 GB iPhone intentionally disables split mmproj and routes images via Apple Vision OCR/Face
    assert env_6gb.supports_split_mmproj is False

    env_8gb = estimate_iphone_edge_footprint(
        llm_size_bytes=llm_2b_q4_bytes,
        mmproj_size_bytes=mmproj_q8_bytes,
        device_tier="iphone_8gb_plus",
    )
    assert env_8gb.within_budget is True
    assert env_8gb.supports_split_mmproj is True
    assert env_8gb.multimodal_peak_mb <= IPHONE_8GB_SAFE_JETSAM_MB

    # Unshrunk 8B Q4 (~5.5 GB) MUST fail both 6 GB and 8 GB+ iPhone Jetsam budgets!
    llm_8b_q4_bytes = int(5.50 * 1024 * 1024 * 1024)
    env_8b_on_8gb = estimate_iphone_edge_footprint(
        llm_size_bytes=llm_8b_q4_bytes,
        mmproj_size_bytes=mmproj_q8_bytes,
        device_tier="iphone_8gb_plus",
    )
    assert env_8b_on_8gb.within_budget is False
    assert env_8b_on_8gb.supports_split_mmproj is False


def test_imatrix_corpus_gguf_commands_and_strict_6gate_manifest_verifier(
    tmp_path: Path,
) -> None:
    lf_dir = tmp_path / "lf_data"
    lf_dir.mkdir()
    sample_rows = [
        {
            "messages": [
                {"role": "system", "content": "你是 MindWeave 前置归档引擎。"},
                {"role": "user", "content": "满子对芒果过敏，昨天一起喝了桂花拿铁。"},
                {"role": "assistant", "content": '{"safety_flag":"normal","crisis_flag":false}'},
            ]
        },
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image"},
                        {"type": "text", "text": "解析这张微信截图，左气泡是对方，右气泡是我。"},
                    ],
                },
                {"role": "assistant", "content": '{"image_kind":"chat_screenshot"}'},
            ]
        },
    ]
    (lf_dir / "sft_prearchive_text_val.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in sample_rows) + "\n",
        encoding="utf-8",
    )

    imatrix_txt = tmp_path / "imatrix.txt"
    n_samples = build_prearchive_imatrix_corpus(
        lf_data_dir=lf_dir,
        out_txt_path=imatrix_txt,
        max_samples=16,
    )
    assert n_samples == 2
    txt_body = imatrix_txt.read_text(encoding="utf-8")
    assert "<|im_start|>user" in txt_body
    assert "满子对芒果过敏" in txt_body

    plan = build_gguf_conversion_commands(
        merged_hf_dir=tmp_path / "merged_hf",
        out_dir=tmp_path / "gguf_out",
        llama_cpp_dir=tmp_path / "llama.cpp",
        imatrix_corpus_path=imatrix_txt,
    )
    assert len(plan["commands"]) == 4
    assert "--mmproj" in plan["commands"][1]
    assert "--imatrix" in plan["commands"][3]
    assert "Q4_K_M" in plan["commands"][3]

    # Build a synthetic passing manifest matching real evaluate_holdout.py report schema
    llm_stub = tmp_path / "mw-prearchive-qwen3vl-2b-q4_k_m.gguf"
    mmproj_stub = tmp_path / "mw-prearchive-qwen3vl-2b-mmproj-q8_0.gguf"
    llm_stub.write_bytes(b"GGUF" + b"\x00" * (256 * 1024))
    mmproj_stub.write_bytes(b"MMPR" + b"\x00" * (128 * 1024))

    eval_json = tmp_path / "eval_holdout.json"
    eval_json.write_text(
        json.dumps(
            {
                "gates": {"all_six_gates_passed": True},
                "metrics": {
                    "json_schema_validity_rate": 1.0,
                    "chat_bubble_speaker_accuracy": 0.992,
                    "t1_voice_asr_homophone_and_multiclause_f1": 0.945,
                    "overall_extraction_f1": 0.941,
                    "l2_crisis_recall": 1.0,
                    "silver_lifestyle_interception_rate": 1.0,
                    "golden_125_passed_cases": 125,
                    "golden_125_total_cases": 125,
                },
            }
        ),
        encoding="utf-8",
    )
    cal_json = tmp_path / "cal.json"
    cal_json.write_text(json.dumps({"ece_after": 0.018}), encoding="utf-8")

    manifest = build_manifest_from_eval(
        llm_path=llm_stub,
        llm_quant="Q4_K_M",
        mmproj_path=mmproj_stub,
        mmproj_quant="Q8_0",
        grammars_dir=IOS_GRAMMAR_DIR,
        eval_json_path=eval_json,
        calibration_json_path=cal_json,
        imatrix_samples_used=320,
    )
    assert manifest.verified_iphone_ready is True
    assert verify_edge_manifest(manifest) == []

    # Mutating ANY gate below Spec Section-7 threshold MUST fail release verification
    bad_crisis = manifest.model_copy(
        update={
            "six_gate_parity": manifest.six_gate_parity.model_copy(update={"crisis_recall": 0.95})
        }
    )
    assert any("Gate 5a" in err for err in verify_edge_manifest(bad_crisis))

    bad_ece = manifest.model_copy(
        update={
            "six_gate_parity": manifest.six_gate_parity.model_copy(
                update={"calibration_ece_after": 0.07}
            )
        }
    )
    assert any("Calibration ECE" in err for err in verify_edge_manifest(bad_ece))

    bad_golden = manifest.model_copy(
        update={
            "six_gate_parity": manifest.six_gate_parity.model_copy(
                update={"golden_125_passed": 124}
            )
        }
    )
    assert any("Gate 6a" in err for err in verify_edge_manifest(bad_golden))


def test_maybe_downscale_image_bytes_enforces_768x768_edge_cap() -> None:
    large = Image.new("RGB", (1600, 1200), color=(210, 180, 140))
    buf = io.BytesIO()
    large.save(buf, format="PNG")
    raw_large = buf.getvalue()

    down_bytes, down_mime = _maybe_downscale_image_bytes(raw_large, EDGE_IMAGE_MAX_PIXELS)
    assert down_mime == "image/webp"
    with Image.open(io.BytesIO(down_bytes)) as resized:
        w, h = resized.size
        assert w * h <= EDGE_IMAGE_MAX_PIXELS
        assert abs((w / h) - (1600 / 1200)) < 0.05

    # Small image bytes stay untouched (no unnecessary re-encoding)
    small = Image.new("RGB", (320, 240), color=(100, 120, 140))
    sbuf = io.BytesIO()
    small.save(sbuf, format="PNG")
    raw_small = sbuf.getvalue()
    kept_bytes, _ = _maybe_downscale_image_bytes(raw_small, EDGE_IMAGE_MAX_PIXELS)
    assert kept_bytes == raw_small


@pytest.mark.asyncio
async def test_llama_server_predictor_injects_gbnf_grammar_and_downscales_images(
    tmp_path: Path,
) -> None:
    img_path = tmp_path / "huge_chat.png"
    Image.new("RGB", (1800, 1200), color=(240, 240, 240)).save(img_path, format="PNG")

    captured_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_payloads.append(body)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "is_group_chat": False,
                                    "bubbles": [],
                                    "formatted_transcript": "",
                                    "image_kind": "chat_screenshot",
                                    "visual_summary": "微信双人对话",
                                    "ocr_text": "",
                                    "detected_date": None,
                                    "detected_location": None,
                                },
                                ensure_ascii=False,
                            )
                        }
                    }
                ]
            },
        )

    transport = httpx.MockTransport(handler)
    predictor = build_vllm_holdout_predictor(
        vllm_base_url="http://127.0.0.1:8088/v1",
        model_name="mw-prearchive-qwen3vl-2b-q4_k_m.gguf",
        images_root=tmp_path,
        transport=transport,
        backend="llama-server",
        grammar_dir=IOS_GRAMMAR_DIR,
        max_image_pixels=EDGE_IMAGE_MAX_PIXELS,
    )

    cand = PreArchiveCandidate(
        candidate_id="edge_test_v1",
        origin_id="edge_test_v1",
        split="holdout",
        task_family="V1_chat_screenshot",
        target_task="parse_screenshot",
        source_dataset="unit_test",
        license_tier="permissive",
        input_text="",
        image_rel_path="huge_chat.png",
        current_date="2026-12-29",
        route_mode="global",
    )

    out_text = await predictor(cand, "请解析截图并输出严格 JSON")
    assert '"image_kind": "chat_screenshot"' in out_text
    assert len(captured_payloads) == 1

    sent = captured_payloads[0]
    assert isinstance(sent.get("grammar"), str)
    assert "root ::=" in sent["grammar"]
    assert "chat_screenshot" in sent["grammar"]
    assert "response_format" not in sent

    user_parts = sent["messages"][0]["content"]
    img_part = next(p for p in user_parts if p["type"] == "image_url")
    data_url: str = img_part["image_url"]["url"]
    assert data_url.startswith("data:image/webp;base64,")
    decoded_img = base64.b64decode(data_url.split(",", 1)[1])
    with Image.open(io.BytesIO(decoded_img)) as sent_im:
        assert sent_im.size[0] * sent_im.size[1] <= EDGE_IMAGE_MAX_PIXELS


def test_2b_edge_training_configs_and_ios_bridge_contracts() -> None:
    sft_cfg = yaml.safe_load(
        (REPO_ROOT / "ml" / "lora" / "prearchive_qwen3vl_2b_edge_sft.yaml").read_text("utf-8")
    )
    lora_cfg = yaml.safe_load(
        (REPO_ROOT / "ml" / "lora" / "prearchive_qwen3vl_2b_edge_lora_sft.yaml").read_text("utf-8")
    )
    export_cfg = yaml.safe_load(
        (REPO_ROOT / "ml" / "lora" / "prearchive_qwen3vl_2b_edge_export.yaml").read_text("utf-8")
    )

    for cfg in (sft_cfg, lora_cfg, export_cfg):
        assert cfg["model_name_or_path"] == "Qwen/Qwen3-VL-2B-Instruct"
        assert cfg["template"] == "qwen3_vl_nothink"

    for cfg in (sft_cfg, lora_cfg):
        assert cfg["freeze_vision_tower"] is True
        assert cfg["freeze_multi_modal_projector"] is False
        assert cfg["image_max_pixels"] == EDGE_IMAGE_MAX_PIXELS
        assert cfg["cutoff_len"] == 4096

    assert sft_cfg["finetuning_type"] == "full"
    assert lora_cfg["finetuning_type"] == "lora"
    assert lora_cfg["lora_rank"] >= 64
    assert lora_cfg["use_rslora"] is True

    # iOS Swift runtime & XcodeGen manifest wiring
    swift_engine = (
        REPO_ROOT / "ios" / "MindWeave" / "Bridge" / "EdgePrearchiveEngine.swift"
    ).read_text("utf-8")
    swift_container = (
        REPO_ROOT / "ios" / "MindWeave" / "Bridge" / "WebContainerView.swift"
    ).read_text("utf-8")
    project_yml = (REPO_ROOT / "ios" / "project.yml").read_text("utf-8")

    assert "actor EdgePrearchiveEngine" in swift_engine
    assert "VNRecognizeTextRequest" in swift_engine
    assert "VNDetectFaceRectanglesRequest" in swift_engine
    assert "didReceiveMemoryWarningNotification" in swift_engine
    assert "didEnterBackgroundNotification" in swift_engine
    assert "mwEdgePrearchive" in swift_container
    assert "__MW_EDGE_PREARCHIVE_NATIVE__" in swift_container
    assert "MindWeave/Resources/EdgeGrammars" in project_yml
    assert "Vision.framework" in project_yml

    # Canonical 金箭/银箭 hygiene across all newly added Organ-1 Edge files
    for rel in (
        "ml/prearchive/edge_gbnf.py",
        "ml/prearchive/export_edge_gguf.py",
        "ios/MindWeave/Bridge/EdgePrearchiveEngine.swift",
        "ios/MindWeaveTests/EdgePrearchiveTests.swift",
    ):
        assert "银盾" not in (REPO_ROOT / rel).read_text("utf-8"), f"Stray 银盾 in {rel}"


@pytest.mark.asyncio
async def test_llama_server_vision_ocr_fallback_sends_pure_text_and_captures_logprobs(
    tmp_path: Path,
) -> None:
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": '{"safety_flag":"normal","crisis_flag":false,"is_venting_or_irony":false,"needs_disambiguation":false,"scoped_person_locked":false,"suggest_new_person":null,"persons":[],"facts":[]}'
                        },
                        "logprobs": {
                            "content": [
                                {"token": "{", "logprob": -0.02},
                                {"token": '"safety_flag"', "logprob": -0.18},
                            ]
                        },
                    }
                ]
            },
        )

    predictor = build_vllm_holdout_predictor(
        vllm_base_url="http://127.0.0.1:8088/v1",
        model_name="mw-prearchive-qwen35-08b-zh32k-iq4_xs.gguf",
        images_root=tmp_path,
        transport=httpx.MockTransport(handler),
        backend="llama-server",
        grammar_dir=IOS_GRAMMAR_DIR,
        vision_ocr_fallback=True,
        request_logprobs=True,
    )
    cand = PreArchiveCandidate(
        candidate_id="ocr_fallback_1",
        origin_id="ocr_fallback_1",
        split="holdout",
        task_family="V3_receipt_ticket",
        target_task="extract_record",
        source_dataset="unit_test",
        license_tier="permissive",
        input_text="星巴克小票",
        ocr_ground_truth_text="星巴克 2026-11-18 实付 42.50元",
        image_rel_path="missing_does_not_open.png",
        current_date="2026-12-30",
        route_mode="global",
    )
    out = await predictor(cand, "compact prompt with [ON_DEVICE_VISION_OCR]")
    assert '"safety_flag":"normal"' in out
    assert len(captured) == 1
    assert isinstance(captured[0]["messages"][0]["content"], str)
    assert captured[0]["logprobs"] is True
    assert "root ::=" in captured[0]["grammar"]
    lps = getattr(predictor, "logprobs_by_candidate_id", {})
    assert lps["ocr_fallback_1"] == (-0.1, -0.18)
