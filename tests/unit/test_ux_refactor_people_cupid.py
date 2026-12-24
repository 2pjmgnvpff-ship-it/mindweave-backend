"""Unit & live PostgreSQL RLS verification for People, Silver Vault 2.0, Material Reassignment, and Global Cupid (`UX-P0-02`, `UX-P0-03`, `UX-P0-05`, `UX-P0-09`, `UX-P2-01`)."""

from __future__ import annotations

import hashlib
import io
import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest
from PIL import Image

from mindweave.core.clock import ManualClock
from mindweave.core.dependencies import AppContainer
from mindweave.core.ids import new_id
from mindweave.core.orm import UserKeyRow, UserPreferenceRow, UserRow
from mindweave.main import create_app
from mindweave.modules.people.domain.copy_policy import derive_monogram
from mindweave.modules.people.domain.dispute_ledger import extract_cny_amounts
from mindweave.modules.people.domain.tier_transition import (
    PersonRankEntry,
    partition_dock_and_vault_ids,
)
from mindweave.shared.enums import PersonState, Tier
from mindweave.shared.scopes import UserScope


def _make_png_bytes(color: tuple[int, int, int] = (218, 142, 96)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (96, 96), color=color)
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_jpeg_with_gps_exif() -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (96, 96), color=(190, 200, 210))
    exif = img.getexif()
    exif[0x010E] = "WeChat Transfer Receipt 1800"
    exif[0x8825] = {1: "N", 2: (31.0, 14.0, 0.0)}
    img.save(buf, format="JPEG", exif=exif.tobytes())
    return buf.getvalue()


def _parse_sse_frames(raw_body: str) -> list[tuple[str, dict[str, Any]]]:
    frames: list[tuple[str, dict[str, Any]]] = []
    for block in raw_body.strip().split("\n\n"):
        if not block.strip():
            continue
        event_name = "message"
        data_str = "{}"
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line.removeprefix("event:").strip()
            elif line.startswith("data:"):
                data_str = line.removeprefix("data:").strip()
        frames.append((event_name, json.loads(data_str)))
    return frames


async def _provision_user(container: AppContainer) -> tuple[UUID, str]:
    if isinstance(container.clock, ManualClock):
        container.clock.set(datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC))
    user_id = new_id()
    wrapped_dek, kek_id = container.cipher.generate_wrapped_dek(user_id)
    now = container.clock.now()
    async with container.db.system_session() as sys_sess:
        sys_sess.add(UserRow(id=user_id, status="active", created_at=now, updated_at=now))

    scope = UserScope(user_id)
    async with container.db.user_session(scope) as sess:
        sess.add(
            UserKeyRow(
                user_id=user_id,
                wrapped_dek=wrapped_dek,
                kek_id=kek_id,
                created_at=now,
            )
        )
        sess.add(
            UserPreferenceRow(
                user_id=user_id,
                timezone="Asia/Shanghai",
                updated_at=now,
            )
        )
    access_token, _ = container.tokens.create_access_token(user_id=user_id, now=now)
    return user_id, access_token


def _auth(
    token: str,
    *,
    idem: str | None = None,
    if_match: str | int | None = None,
) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if idem is not None:
        headers["Idempotency-Key"] = idem
    if if_match is not None:
        headers["If-Match"] = f'"{if_match}"' if isinstance(if_match, int) else if_match
    return headers


def test_monogram_prefix_stripping_and_dock_vault_partition() -> None:
    """Verify UX-P0-05 monogram prefix stripping and dock/Silver vault separation."""
    assert derive_monogram("室友赵凯") == "赵"
    assert derive_monogram("阿K") == "K"
    assert derive_monogram("房东王姐") == "王"
    assert derive_monogram("主管陆明") == "陆"
    assert derive_monogram("同事林溪") == "林"
    assert derive_monogram("前任陈某") == "陈"
    assert derive_monogram("学长周叙白") == "周"
    assert derive_monogram("学姐苏晚晴") == "苏"
    assert derive_monogram("老板") == "老"
    assert derive_monogram("沈清秋") == "沈"
    assert derive_monogram("kevin chen") == "K"

    p_gold = new_id()
    p_silver = new_id()
    p_crystal = new_id()
    entries = [
        PersonRankEntry(p_gold, Tier.GOLD, "a0", PersonState.ACTIVE),
        PersonRankEntry(p_silver, Tier.SILVER, "a1", PersonState.ACTIVE),
        PersonRankEntry(p_crystal, Tier.CRYSTAL, "a0", PersonState.ACTIVE),
    ]
    dock_ids, vault_ids = partition_dock_and_vault_ids(entries)
    assert dock_ids == [p_gold, p_crystal]
    assert vault_ids == [p_silver]

    assert extract_cny_amounts("2026-08-19 借款 ¥1,800，另少转水电差额 312元") == [1800.0, 312.0]


@pytest.mark.asyncio
async def test_ux_p0_02_silver_tier_soft_vault_and_lossless_hero_photo_restore(
    db_container: AppContainer,
) -> None:
    """Switching Gold -> Silver soft-vaults hero/avatar photos & chroma; Silver -> Gold restores 100% intact."""
    user_id, token = await _provision_user(db_container)
    app = create_app(container=db_container)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        c_res = await client.post(
            "/v1/persons",
            headers=_auth(token, idem="create-chenyu"),
            json={"nameCn": "陈屿", "roleTag": "大学挚友", "tier": "gold"},
        )
        assert c_res.status_code == 201
        pid = c_res.json()["id"]

        hero_png = _make_png_bytes((214, 136, 88))
        avatar_png = _make_png_bytes((92, 148, 210))

        up_main = await client.post(
            f"/v1/persons/{pid}/photos/main",
            headers=_auth(token, idem="up-main"),
            files={"file": ("hero.png", hero_png, "image/png")},
        )
        assert up_main.status_code == 200
        orig_main_bytes = (await client.get(up_main.json()["mainPhotoUrl"])).content
        orig_warm_token = up_main.json()["visualTokens"].get("realWarm")
        assert orig_warm_token

        up_av = await client.post(
            f"/v1/persons/{pid}/photos/avatar",
            headers=_auth(token, idem="up-av"),
            files={"file": ("avatar.png", avatar_png, "image/png")},
        )
        assert up_av.status_code == 200
        old_main_url = up_av.json()["mainPhotoUrl"]
        old_av_url = up_av.json()["avatarUrl"]

        # 1. Switch Gold -> Silver (default purgeMedia=False -> soft-vault!)
        to_silver = await client.patch(
            f"/v1/persons/{pid}/tier",
            headers=_auth(token, idem="to-silver-1"),
            json={"tier": "silver"},
        )
        assert to_silver.status_code == 200

        s_person = (await client.get(f"/v1/persons/{pid}", headers=_auth(token))).json()
        assert s_person["hasPhoto"] is False
        assert s_person["mainPhotoUrl"] is None
        assert s_person["avatarUrl"] is None
        assert "_silver_vault" not in s_person["visualTokens"]
        assert "realWarm" not in s_person["visualTokens"]
        assert (await client.get(old_main_url)).status_code == 404
        assert (await client.get(old_av_url)).status_code == 404

        active_dir = db_container.settings.blob_storage_dir / str(user_id) / "persons" / pid
        vault_dir = (
            db_container.settings.blob_storage_dir / str(user_id) / "vault" / "persons" / pid
        )
        assert (list(active_dir.glob("*")) if active_dir.exists() else []) == []
        assert len(list(vault_dir.glob("*"))) >= 4

        # Direct portrait upload while in Silver returns "银盾" (zero "银箭" leak!)
        blocked_up = await client.post(
            f"/v1/persons/{pid}/photos/main",
            headers=_auth(token, idem="blocked-silver-up"),
            files={"file": ("hero.png", hero_png, "image/png")},
        )
        assert blocked_up.status_code == 422
        assert "银盾" in blocked_up.json()["detail"]
        assert "银箭" not in blocked_up.json()["detail"]

        # 2. Switch Silver -> Gold -> hero & avatar photos + perceptual chroma restore intact!
        back_gold = await client.patch(
            f"/v1/persons/{pid}/tier",
            headers=_auth(token, idem="back-gold-1"),
            json={"tier": "gold"},
        )
        assert back_gold.status_code == 200

        restored = (await client.get(f"/v1/persons/{pid}", headers=_auth(token))).json()
        assert restored["hasPhoto"] is True
        assert restored["mainPhotoUrl"] is not None
        assert restored["avatarUrl"] is not None
        assert restored["visualTokens"].get("realWarm") == orig_warm_token
        restored_main_resp = await client.get(restored["mainPhotoUrl"])
        assert restored_main_resp.status_code == 200
        assert restored_main_resp.content == orig_main_bytes

        # 3. Opt-in `purgeMedia=True` permanently destroys portraits
        purge_silver = await client.patch(
            f"/v1/persons/{pid}/tier",
            headers=_auth(token, idem="purge-silver"),
            json={"tier": "silver", "purgeMedia": True},
        )
        assert purge_silver.status_code == 200
        back_gold_2 = await client.patch(
            f"/v1/persons/{pid}/tier",
            headers=_auth(token, idem="back-gold-after-purge"),
            json={"tier": "gold"},
        )
        assert back_gold_2.status_code == 200
        after_purge = (await client.get(f"/v1/persons/{pid}", headers=_auth(token))).json()
        assert after_purge["hasPhoto"] is False
        assert after_purge["mainPhotoUrl"] is None


@pytest.mark.asyncio
async def test_ux_p0_05_silver_documentary_evidence_exif_strip_and_dispute_ledger_export(
    db_container: AppContainer,
) -> None:
    """Verify Silver Shield blocks casual photos, allows GPS-stripped documentary receipts, and exports summed ledger."""
    _user_id, token = await _provision_user(db_container)
    app = create_app(container=db_container)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        zk = await client.post(
            "/v1/persons",
            headers=_auth(token, idem="create-zhaokai"),
            json={"nameCn": "室友赵凯", "roleTag": "合租室友", "tier": "silver"},
        )
        assert zk.status_code == 201
        assert zk.json()["monogram"] == "赵"
        zk_id = zk.json()["id"]

        # 1. Casual non-evidence photo on Silver -> 422 silver_tier_photo_forbidden ("银盾")
        casual_img = _make_png_bytes((240, 180, 120))
        casual_res = await client.post(
            f"/v1/persons/{zk_id}/materials",
            headers=_auth(token, idem="zk-casual-photo"),
            data={"kind": "photo", "title": "聚餐合照", "body": "普通生活照"},
            files={"photo": ("dinner.png", casual_img, "image/png")},
        )
        assert casual_res.status_code == 422
        assert casual_res.json()["code"] == "silver_tier_photo_forbidden"
        assert "银盾" in casual_res.json()["detail"]
        assert "银箭" not in casual_res.json()["detail"]

        # 2. Documentary evidence receipt with GPS EXIF -> 201 Created, GPS stripped, SHA-256 + UTC recorded!
        receipt_jpeg = _make_jpeg_with_gps_exif()
        expected_sha256 = hashlib.sha256(receipt_jpeg).hexdigest()
        ev_res = await client.post(
            f"/v1/persons/{zk_id}/materials",
            headers=_auth(token, idem="zk-ev-1"),
            data={
                "kind": "evidence",
                "isEvidence": "true",
                "evidenceKind": "transfer_receipt",
                "happenedOn": "2026-08-19",
                "title": "周转借款电子回单",
                "body": "室友赵凯周转借款 ¥1,800，约定发薪日归还（已存微信转账电子回单）",
            },
            files={"photo": ("receipt_1800.jpg", receipt_jpeg, "image/jpeg")},
        )
        assert ev_res.status_code == 201, ev_res.text
        ev_body = ev_res.json()
        assert ev_body["kind"] == "note"
        assert ev_body["hasMedia"] is True
        assert ev_body["mediaUrl"] is not None
        assert ev_body["cardMeta"]["isEvidence"] is True
        assert ev_body["cardMeta"]["recordKind"] == "evidence"
        assert ev_body["cardMeta"]["evidenceKind"] == "transfer_receipt"
        assert ev_body["cardMeta"]["evidenceSha256"] == expected_sha256
        assert ev_body["cardMeta"]["evidenceIngestedAt"]

        # Stream back decrypted evidence image and verify raw GPS EXIF IFD (0x8825) was stripped!
        dl_ev = await client.get(ev_body["mediaUrl"])
        assert dl_ev.status_code == 200
        with Image.open(io.BytesIO(dl_ev.content)) as stripped_img:
            assert 0x8825 not in stripped_img.getexif()

        # Verify `/v1/bootstrap` ALSO exposes `mediaUrl` for Silver documentary evidence (zero hero portrait!)
        boot = (await client.get("/v1/bootstrap", headers=_auth(token))).json()
        zk_boot = boot["people"][zk_id]
        assert zk_boot["hasPhoto"] is False
        assert zk_boot["mainPhotoUrl"] is None
        assert zk_boot["materials"][0]["mediaUrl"] is not None

        # Add a second utility bill log (`¥312`)
        bill_res = await client.post(
            f"/v1/persons/{zk_id}/materials",
            headers=_auth(token, idem="zk-bill-2"),
            json={
                "kind": "note",
                "happenedOn": "2026-10-05",
                "title": "水电燃差额留痕",
                "body": "8至9月累计少转公摊水电差额 ¥312，已发账单截图书面留痕待退租结清。",
                "cardMeta": {"countermeasure": "退租押金结算时一并扣除"},
            },
        )
        assert bill_res.status_code == 201

        # 3. Export Dispute Timeline & Ledger (`GET /v1/persons/{id}/dispute-ledger`)
        ledger_res = await client.get(
            f"/v1/persons/{zk_id}/dispute-ledger",
            headers=_auth(token),
        )
        assert ledger_res.status_code == 200
        ledger = ledger_res.json()
        assert ledger["personName"] == "室友赵凯"
        assert ledger["totalAmount"] == 2112.0
        assert ledger["formattedTotalAmount"] == "¥2,112.00"
        assert ledger["entryCount"] == 2
        assert ledger["evidenceCount"] == 1
        assert [e["happenedOn"] for e in ledger["entries"]] == ["2026-08-19", "2026-10-05"]
        assert ledger["evidenceManifest"][0]["evidenceSha256"] == expected_sha256
        assert "¥2,112.00" in ledger["markdown"]
        assert expected_sha256 in ledger["markdown"]
        assert "¥2,112.00" in ledger["plainText"]


@pytest.mark.asyncio
async def test_ux_p0_03_material_edit_and_cross_person_reassignment(
    db_container: AppContainer,
) -> None:
    """Verify PATCH /v1/materials/{id} edits body/cardMeta and reassigns personId + linked facts."""
    _user_id, token = await _provision_user(db_container)
    app = create_app(container=db_container)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        manzi = (
            await client.post(
                "/v1/persons",
                headers=_auth(token, idem="p-manzi"),
                json={"nameCn": "满子", "tier": "gold"},
            )
        ).json()
        laozhou = (
            await client.post(
                "/v1/persons",
                headers=_auth(token, idem="p-laozhou"),
                json={"nameCn": "老周", "tier": "gold"},
            )
        ).json()
        zhaokai = (
            await client.post(
                "/v1/persons",
                headers=_auth(token, idem="p-zk"),
                json={"nameCn": "室友赵凯", "tier": "silver"},
            )
        ).json()

        mat = (
            await client.post(
                f"/v1/persons/{manzi['id']}/materials",
                headers=_auth(token, idem="m-misrouted"),
                json={
                    "kind": "note",
                    "title": "体检忌口便签",
                    "body": "体检转氨酶偏高，最近三个月戒酒",
                },
            )
        ).json()
        fact = (
            await client.post(
                f"/v1/persons/{manzi['id']}/facts",
                headers=_auth(token, idem="f-misrouted"),
                json={
                    "recordId": mat["id"],
                    "type": "taboo",
                    "polarity": "negative",
                    "content": "体检转氨酶高戒酒三个月",
                },
            )
        ).json()
        assert fact["personId"] == manzi["id"]

        patched = await client.patch(
            f"/v1/materials/{mat['id']}",
            headers=_auth(token, idem="patch-move-laozhou"),
            json={
                "personId": laozhou["id"],
                "title": "老周体检戒酒",
                "body": "老周体检转氨酶偏高，接下来三个月严格戒酒",
                "cardMeta": {"backText": "聚餐记得帮老周点热茶"},
            },
        )
        assert patched.status_code == 200, patched.text
        p_json = patched.json()
        assert p_json["personId"] == laozhou["id"]
        assert p_json["title"] == "老周体检戒酒"
        assert p_json["cardMeta"]["backText"] == "聚餐记得帮老周点热茶"

        manzi_facts = (
            await client.get(f"/v1/persons/{manzi['id']}/facts", headers=_auth(token))
        ).json()["items"]
        laozhou_facts = (
            await client.get(f"/v1/persons/{laozhou['id']}/facts", headers=_auth(token))
        ).json()["items"]
        assert all(f["id"] != fact["id"] for f in manzi_facts)
        assert any(f["id"] == fact["id"] for f in laozhou_facts)

        # Moving a non-evidence photo card onto Silver contact is guarded with 422
        photo_mat = (
            await client.post(
                f"/v1/persons/{manzi['id']}/materials",
                headers=_auth(token, idem="m-photo-manzi"),
                data={"kind": "photo", "title": "海边留影", "body": "周末海边胶片"},
                files={"photo": ("sea.png", _make_png_bytes(), "image/png")},
            )
        ).json()
        bad_move = await client.patch(
            f"/v1/materials/{photo_mat['id']}",
            headers=_auth(token, idem="move-photo-to-silver", if_match=1),
            json={"personId": zhaokai["id"]},
        )
        assert bad_move.status_code == 422
        assert bad_move.json()["code"] == "silver_tier_photo_forbidden"


@pytest.mark.asyncio
async def test_ux_p0_09_global_cross_friend_cupid_and_synchronous_writeback_receipt(
    db_container: AppContainer,
) -> None:
    """Verify Global Cross-Friend Cupid citations + synchronous inline writeback_facts in JSON & SSE done."""
    _user_id, token = await _provision_user(db_container)
    app = create_app(container=db_container)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        aning = (
            await client.post(
                "/v1/persons",
                headers=_auth(token, idem="g-aning"),
                json={"nameCn": "阿宁", "roleTag": "乐队好友", "tier": "gold"},
            )
        ).json()
        laozhou = (
            await client.post(
                "/v1/persons",
                headers=_auth(token, idem="g-laozhou"),
                json={"nameCn": "老周", "roleTag": "前同事饭搭子", "tier": "gold"},
            )
        ).json()
        zhaokai = (
            await client.post(
                "/v1/persons",
                headers=_auth(token, idem="g-zhaokai"),
                json={"nameCn": "室友赵凯", "roleTag": "合租室友", "tier": "silver"},
            )
        ).json()

        aning_fact = (
            await client.post(
                f"/v1/persons/{aning['id']}/facts",
                headers=_auth(token, idem="f-aning-mango"),
                json={
                    "type": "taboo",
                    "polarity": "negative",
                    "content": "对芒果轻微过敏，吃芒果喉咙会痒",
                },
            )
        ).json()
        laozhou_fact = (
            await client.post(
                f"/v1/persons/{laozhou['id']}/facts",
                headers=_auth(token, idem="f-laozhou-wine"),
                json={
                    "type": "taboo",
                    "polarity": "negative",
                    "content": "体检转氨酶偏高，最近戒酒三个月",
                },
            )
        ).json()
        zk_rec = (
            await client.post(
                f"/v1/persons/{zhaokai['id']}/materials",
                headers=_auth(token, idem="m-zk-1800"),
                json={
                    "kind": "note",
                    "title": "借款与退租留痕",
                    "body": "室友赵凯周转借款 ¥1,800 未还，本月底到期退租搬家前必须结清。",
                },
            )
        ).json()

        # 1. Global Cupid JSON query: allergies & non-drinking friend
        g_resp = await client.post(
            "/v1/companion/global/chat",
            headers=_auth(token, idem="global-q-1"),
            json={"message": "谁对芒果过敏？周末约不喝酒的朋友叫谁？"},
        )
        assert g_resp.status_code == 200, g_resp.text
        g_body = g_resp.json()
        reply_text = g_body["assistantMessage"]["content"]
        assert "阿宁" in reply_text and "芒果" in reply_text
        assert "老周" in reply_text
        cits = g_body["assistantMessage"]["citations"]
        cited_person_names = {c["personName"] for c in cits}
        cited_rec_ids = {c["recordId"] for c in cits}
        assert {"阿宁", "老周"}.issubset(cited_person_names)
        assert str(aning_fact["recordId"]) in cited_rec_ids
        assert str(laozhou_fact["recordId"]) in cited_rec_ids

        # 2. Global Cupid SSE stream query: move-out / ¥1,800 debt
        g_sse = await client.post(
            "/v1/companion/global/chat/stream",
            headers=_auth(token, idem="global-q-2"),
            json={"message": "这个月谁搬家或欠我1800块？"},
        )
        assert g_sse.status_code == 200
        sse_frames = _parse_sse_frames(g_sse.text)
        sse_text = "".join(p["text"] for n, p in sse_frames if n == "delta")
        assert "室友赵凯" in sse_text
        sse_cits = [p for n, p in sse_frames if n == "citation"]
        assert any(
            c["personId"] == zhaokai["id"]
            and c["personName"] == "室友赵凯"
            and c["materialId"] == zk_rec["id"]
            for c in sse_cits
        )

        # Global hidden anchor person MUST NOT leak into `/v1/persons` or `/v1/bootstrap`!
        persons_list = (await client.get("/v1/persons", headers=_auth(token))).json()
        assert len(persons_list["items"]) == 3
        boot_people = (await client.get("/v1/bootstrap", headers=_auth(token))).json()["people"]
        assert len(boot_people) == 3

        # 3. Synchronous Inline Writeback Receipt in Single-Person SSE (`embed_worker_in_api=False`!)
        wb_sse = await client.post(
            f"/v1/persons/{aning['id']}/chat/stream",
            headers=_auth(token, idem="aning-inline-wb-1"),
            json={"message": "顺便记一下：阿宁对花生严重过敏，一点花生酱都不能碰。"},
        )
        assert wb_sse.status_code == 200
        wb_frames = _parse_sse_frames(wb_sse.text)
        done_data = [p for n, p in wb_frames if n == "done"][-1]
        assert len(done_data["writeback_facts"]) >= 1
        assert done_data["writebackFacts"] == done_data["writeback_facts"]
        wb_item = done_data["writeback_facts"][0]
        assert wb_item["person_id"] == aning["id"]
        assert wb_item["personId"] == aning["id"]
        assert "花生" in wb_item["content"]
        assert wb_item["kind"] == "taboo"

        # Fact is ALREADY persisted in DB without running a background worker!
        aning_facts_after = (
            await client.get(f"/v1/persons/{aning['id']}/facts", headers=_auth(token))
        ).json()["items"]
        assert any("花生" in f["content"] for f in aning_facts_after)
