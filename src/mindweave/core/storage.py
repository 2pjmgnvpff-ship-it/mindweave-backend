"""Encrypted Object Storage Port & Adapters (Invariant I12).

All user media (voice recordings, kept screenshots, custom wallpapers, export ZIPs)
are encrypted in-memory with the user's DEK + AAD (`{user_id}:blob:{object_key}`)
BEFORE being written to storage, ensuring zero plaintext media at rest and instant
cryptographic destruction when the user's DEK is shredded.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID

from mindweave.core.crypto import EnvelopeCipher
from mindweave.core.errors import NotFoundError


class ObjectStoragePort(Protocol):
    async def put_encrypted(
        self,
        *,
        user_id: UUID,
        dek: bytes,
        object_key: str,
        plaintext: bytes,
        content_type: str,
    ) -> None: ...

    async def get_decrypted(
        self,
        *,
        user_id: UUID,
        dek: bytes,
        object_key: str,
    ) -> tuple[bytes, str]: ...

    async def delete_object(self, *, object_key: str) -> None: ...

    async def delete_user_prefix(self, *, user_id: UUID) -> int: ...


def _safe_rel_key(object_key: str) -> Path:
    cleaned = object_key.strip().lstrip("/")
    rel = Path(cleaned)
    if not cleaned or ".." in rel.parts:
        raise ValueError(f"Unsafe object_key: {object_key!r}")
    return rel


class LocalEncryptedBlobStore:
    """Filesystem-backed encrypted blob store (dev/test/single-node)."""

    def __init__(self, root_dir: Path, cipher: EnvelopeCipher) -> None:
        self._root = root_dir.resolve()
        self._cipher = cipher
        self._root.mkdir(parents=True, exist_ok=True)

    def _paths(self, object_key: str) -> tuple[Path, Path]:
        rel = _safe_rel_key(object_key)
        blob_path = (self._root / rel).resolve()
        if blob_path == self._root or not blob_path.is_relative_to(self._root):
            raise ValueError("Path traversal blocked")
        meta_path = blob_path.with_name(blob_path.name + ".ct")
        if not meta_path.is_relative_to(self._root):
            raise ValueError("Path traversal blocked")
        return blob_path, meta_path

    async def put_encrypted(
        self,
        *,
        user_id: UUID,
        dek: bytes,
        object_key: str,
        plaintext: bytes,
        content_type: str,
    ) -> None:
        aad = self._cipher.blob_aad(user_id=user_id, object_key=object_key)
        ciphertext = self._cipher.encrypt_bytes(dek, plaintext, aad=aad)
        blob_path, meta_path = self._paths(object_key)

        def _write() -> None:
            blob_path.parent.mkdir(parents=True, exist_ok=True)
            blob_path.write_bytes(ciphertext)
            meta_path.write_text(content_type, encoding="utf-8")

        await asyncio.to_thread(_write)

    async def get_decrypted(
        self,
        *,
        user_id: UUID,
        dek: bytes,
        object_key: str,
    ) -> tuple[bytes, str]:
        blob_path, meta_path = self._paths(object_key)

        def _read() -> tuple[bytes, str]:
            if not blob_path.exists():
                raise NotFoundError("Media object not found")
            ct = blob_path.read_bytes()
            ctype = (
                meta_path.read_text(encoding="utf-8").strip()
                if meta_path.exists()
                else "application/octet-stream"
            )
            return ct, ctype

        ciphertext, content_type = await asyncio.to_thread(_read)
        aad = self._cipher.blob_aad(user_id=user_id, object_key=object_key)
        plaintext = self._cipher.decrypt_bytes(dek, ciphertext, aad=aad)
        return plaintext, content_type

    async def delete_object(self, *, object_key: str) -> None:
        blob_path, meta_path = self._paths(object_key)

        def _rm() -> None:
            blob_path.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)

        await asyncio.to_thread(_rm)

    async def delete_user_prefix(self, *, user_id: UUID) -> int:
        user_dir = (self._root / str(user_id)).resolve()
        if (
            user_dir == self._root
            or not user_dir.is_relative_to(self._root)
            or not user_dir.exists()
        ):
            return 0

        def _purge() -> int:
            count = 0
            for p in sorted(user_dir.rglob("*"), reverse=True):
                if p.is_file():
                    p.unlink(missing_ok=True)
                    if not p.name.endswith(".ct"):
                        count += 1
                elif p.is_dir():
                    try:
                        p.rmdir()
                    except OSError:
                        pass
            try:
                user_dir.rmdir()
            except OSError:
                pass
            return count

        return await asyncio.to_thread(_purge)


def _sigv4_sign_headers(
    *,
    method: str,
    url: str,
    query: str,
    payload: bytes,
    region: str,
    access_key: str,
    secret_key: str,
    extra_headers: dict[str, str] | None = None,
    now_utc: datetime | None = None,
) -> dict[str, str]:
    """Build AWS Signature Version 4 headers compatible with S3, Aliyun OSS, Cloudflare R2, and MinIO."""
    import hmac
    from datetime import UTC
    from datetime import datetime as _dt
    from hashlib import sha256
    from urllib.parse import quote, unquote, urlsplit

    ts = now_utc or _dt.now(UTC)
    amz_date = ts.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = ts.strftime("%Y%m%d")
    parsed = urlsplit(url)
    host = parsed.netloc
    canonical_uri = quote(unquote(parsed.path or "/"), safe="/-_.~")
    payload_hash = sha256(payload).hexdigest()

    headers: dict[str, str] = {
        "host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    if extra_headers:
        for k, v in extra_headers.items():
            headers[k.lower()] = v.strip()

    signed_keys = sorted(headers.keys())
    canonical_headers = "".join(f"{k}:{headers[k]}\n" for k in signed_keys)
    signed_headers = ";".join(signed_keys)
    canonical_request = "\n".join(
        [method.upper(), canonical_uri, query, canonical_headers, signed_headers, payload_hash]
    )

    credential_scope = f"{date_stamp}/{region}/s3/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )

    def _sign(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode(), sha256).digest()

    k_date = _sign(f"AWS4{secret_key}".encode(), date_stamp)
    k_region = _sign(k_date, region)
    k_service = _sign(k_region, "s3")
    k_signing = _sign(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), sha256).hexdigest()

    out = dict(headers)
    out["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    return out


class S3EncryptedBlobStore:
    """S3 / Aliyun OSS / Cloudflare R2 / MinIO encrypted blob store implementing `ObjectStoragePort`.

    All bytes are encrypted client-side with the user's DEK + AAD (`{user_id}:blob:{object_key}`)
    before upload, guaranteeing zero plaintext at rest and instant crypto-shredding.
    """

    def __init__(
        self,
        *,
        bucket: str,
        endpoint_url: str,
        region: str,
        access_key_id: str,
        secret_access_key: str,
        cipher: EnvelopeCipher,
        key_prefix: str = "mindweave",
        timeout_seconds: float = 15.0,
        transport: Any | None = None,
    ) -> None:
        self._bucket = bucket.strip().strip("/")
        self._endpoint = endpoint_url.strip().rstrip("/")
        self._region = region.strip() or "us-east-1"
        self._access_key = access_key_id.strip()
        self._secret_key = secret_access_key.strip()
        self._cipher = cipher
        self._prefix = key_prefix.strip().strip("/")
        self._timeout = timeout_seconds
        self._transport = transport

    def _full_key(self, object_key: str) -> str:
        rel = _safe_rel_key(object_key).as_posix()
        return f"{self._prefix}/{rel}" if self._prefix else rel

    def _object_url(self, full_key: str) -> str:
        from urllib.parse import quote

        return f"{self._endpoint}/{self._bucket}/{quote(full_key, safe='/')}"

    async def put_encrypted(
        self,
        *,
        user_id: UUID,
        dek: bytes,
        object_key: str,
        plaintext: bytes,
        content_type: str,
    ) -> None:
        import httpx

        aad = self._cipher.blob_aad(user_id=user_id, object_key=object_key)
        ciphertext = self._cipher.encrypt_bytes(dek, plaintext, aad=aad)
        full_key = self._full_key(object_key)
        url = self._object_url(full_key)
        headers = _sigv4_sign_headers(
            method="PUT",
            url=url,
            query="",
            payload=ciphertext,
            region=self._region,
            access_key=self._access_key,
            secret_key=self._secret_key,
            extra_headers={
                "content-type": "application/octet-stream",
                "x-amz-meta-mw-content-type": content_type,
            },
        )
        async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as client:
            resp = await client.put(url, content=ciphertext, headers=headers)
            resp.raise_for_status()

    async def get_decrypted(
        self,
        *,
        user_id: UUID,
        dek: bytes,
        object_key: str,
    ) -> tuple[bytes, str]:
        import httpx

        full_key = self._full_key(object_key)
        url = self._object_url(full_key)
        headers = _sigv4_sign_headers(
            method="GET",
            url=url,
            query="",
            payload=b"",
            region=self._region,
            access_key=self._access_key,
            secret_key=self._secret_key,
        )
        async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code == 404:
                raise NotFoundError("Media object not found")
            resp.raise_for_status()
            ciphertext = resp.content
            content_type = (
                resp.headers.get("x-amz-meta-mw-content-type")
                or resp.headers.get("content-type")
                or "application/octet-stream"
            )
        aad = self._cipher.blob_aad(user_id=user_id, object_key=object_key)
        plaintext = self._cipher.decrypt_bytes(dek, ciphertext, aad=aad)
        return plaintext, content_type

    async def delete_object(self, *, object_key: str) -> None:
        import httpx

        full_key = self._full_key(object_key)
        url = self._object_url(full_key)
        headers = _sigv4_sign_headers(
            method="DELETE",
            url=url,
            query="",
            payload=b"",
            region=self._region,
            access_key=self._access_key,
            secret_key=self._secret_key,
        )
        async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as client:
            resp = await client.delete(url, headers=headers)
            if resp.status_code not in (200, 204, 404):
                resp.raise_for_status()

    async def delete_user_prefix(self, *, user_id: UUID) -> int:
        import html
        import re
        from urllib.parse import quote

        import httpx

        prefix = f"{self._prefix}/{user_id}/" if self._prefix else f"{user_id}/"
        bucket_url = f"{self._endpoint}/{self._bucket}"
        deleted_count = 0
        continuation: str | None = None

        async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as client:
            while True:
                params = [("list-type", "2"), ("prefix", prefix)]
                if continuation:
                    params.append(("continuation-token", continuation))
                params.sort(key=lambda kv: kv[0])
                query = "&".join(f"{quote(k, safe='')}={quote(v, safe='~')}" for k, v in params)
                headers = _sigv4_sign_headers(
                    method="GET",
                    url=bucket_url,
                    query=query,
                    payload=b"",
                    region=self._region,
                    access_key=self._access_key,
                    secret_key=self._secret_key,
                )
                resp = await client.get(f"{bucket_url}?{query}", headers=headers)
                if resp.status_code == 404:
                    break
                resp.raise_for_status()
                body_xml = resp.text
                keys = [html.unescape(k) for k in re.findall(r"<Key>([^<]+)</Key>", body_xml)]
                for key in keys:
                    del_url = self._object_url(key)
                    del_headers = _sigv4_sign_headers(
                        method="DELETE",
                        url=del_url,
                        query="",
                        payload=b"",
                        region=self._region,
                        access_key=self._access_key,
                        secret_key=self._secret_key,
                    )
                    dresp = await client.delete(del_url, headers=del_headers)
                    if dresp.status_code in (200, 204):
                        deleted_count += 1
                trunc_m = re.search(r"<IsTruncated>([^<]+)</IsTruncated>", body_xml)
                is_trunc = bool(trunc_m and trunc_m.group(1).strip().lower() == "true")
                token_m = re.search(
                    r"<NextContinuationToken>([^<]+)</NextContinuationToken>", body_xml
                )
                continuation = html.unescape(token_m.group(1)) if token_m else None
                if not is_trunc or not continuation:
                    break
        return deleted_count
