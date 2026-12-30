"""Encrypted Object Storage Port & Adapters (Invariant I12).

All user media (voice recordings, kept screenshots, custom wallpapers, export ZIPs)
are encrypted in-memory with the user's DEK + AAD (`{user_id}:blob:{object_key}`)
BEFORE being written to storage, ensuring zero plaintext media at rest and instant
cryptographic destruction when the user's DEK is shredded.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol
from urllib.parse import quote, urlparse
from uuid import UUID

import httpx

from mindweave.core.crypto import EnvelopeCipher
from mindweave.core.errors import NotFoundError, UpstreamAIError

_S3_XML_KEY_RE = re.compile(r"<Key>(.*?)</Key>", re.DOTALL)
_S3_XML_TRUNCATED_RE = re.compile(r"<IsTruncated>\s*true\s*</IsTruncated>", re.IGNORECASE)
_S3_XML_NEXT_TOKEN_RE = re.compile(
    r"<NextContinuationToken>(.*?)</NextContinuationToken>",
    re.DOTALL,
)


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


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _derive_sigv4_signing_key(secret_access_key: str, datestamp: str, region: str) -> bytes:
    k_date = _hmac_sha256(f"AWS4{secret_access_key}".encode(), datestamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, "s3")
    return _hmac_sha256(k_service, "aws4_request")


def sign_s3_sigv4_headers(
    *,
    method: str,
    host: str,
    canonical_uri: str,
    query_params: Mapping[str, str] | None,
    body: bytes,
    access_key_id: str,
    secret_access_key: str,
    region: str,
    extra_headers: Mapping[str, str] | None = None,
    now_utc: datetime | None = None,
) -> dict[str, str]:
    """Compute deterministic AWS Signature Version 4 headers for S3-compatible requests."""
    ts = (now_utc or datetime.now(UTC)).astimezone(UTC)
    amz_date = ts.strftime("%Y%m%dT%H%M%SZ")
    datestamp = ts.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(body).hexdigest()

    headers_lower: dict[str, str] = {
        "host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    if extra_headers:
        for k, v in extra_headers.items():
            headers_lower[k.strip().lower()] = " ".join(v.strip().split())

    sorted_header_keys = sorted(headers_lower.keys())
    canonical_headers = "".join(f"{k}:{headers_lower[k]}\n" for k in sorted_header_keys)
    signed_headers = ";".join(sorted_header_keys)

    sorted_q: list[str] = []
    if query_params:
        for qk in sorted(query_params.keys()):
            qv = query_params[qk]
            sorted_q.append(f"{quote(qk, safe='-_.~')}={quote(qv, safe='-_.~')}")
    canonical_querystring = "&".join(sorted_q)

    canonical_request = "\n".join(
        [
            method.upper(),
            canonical_uri,
            canonical_querystring,
            canonical_headers,
            signed_headers,
            payload_hash,
        ]
    )
    credential_scope = f"{datestamp}/{region}/s3/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )
    signing_key = _derive_sigv4_signing_key(secret_access_key, datestamp, region)
    signature = hmac.new(
        signing_key,
        string_to_sign.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    out_headers = dict(headers_lower)
    out_headers["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={access_key_id}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    return out_headers


class S3CompatibleEncryptedBlobStore:
    """Stateless async S3-compatible client-side AEAD encrypted blob store (GCS / Supabase / OSS)."""

    def __init__(
        self,
        *,
        endpoint_url: str,
        bucket: str,
        access_key_id: str,
        secret_access_key: str,
        cipher: EnvelopeCipher,
        region: str = "auto",
        key_prefix: str = "",
        timeout_seconds: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        clean_endpoint = endpoint_url.strip().rstrip("/")
        parsed = urlparse(clean_endpoint)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"Invalid S3 endpoint_url: {endpoint_url!r}")
        clean_bucket = bucket.strip().strip("/")
        if not clean_bucket:
            raise ValueError("S3 bucket must be non-empty")
        if not access_key_id.strip() or not secret_access_key.strip():
            raise ValueError("S3 access_key_id and secret_access_key are required")

        self._endpoint_url = clean_endpoint
        self._host = parsed.netloc
        self._base_path = parsed.path.rstrip("/")
        self._bucket = clean_bucket
        self._access_key = access_key_id.strip()
        self._secret_key = secret_access_key.strip()
        self._region = region.strip() or "auto"
        self._prefix = key_prefix.strip().strip("/")
        self._cipher = cipher
        self._timeout = httpx.Timeout(timeout_seconds, connect=min(10.0, timeout_seconds))
        self._transport = transport

    def _full_storage_key(self, object_key: str) -> str:
        rel = _safe_rel_key(object_key).as_posix()
        return f"{self._prefix}/{rel}" if self._prefix else rel

    def _bucket_uri(self) -> str:
        base = f"{self._base_path}/" if self._base_path else "/"
        return f"{base}{quote(self._bucket, safe='-_.~')}"

    def _object_uri(self, storage_key: str) -> str:
        encoded_key = "/".join(quote(seg, safe="-_.~") for seg in storage_key.split("/"))
        return f"{self._bucket_uri()}/{encoded_key}"

    def _url_for_uri(
        self,
        canonical_uri: str,
        query_params: Mapping[str, str] | None = None,
    ) -> str:
        origin = f"{urlparse(self._endpoint_url).scheme}://{self._host}"
        if not query_params:
            return f"{origin}{canonical_uri}"
        qs = "&".join(
            f"{quote(k, safe='-_.~')}={quote(query_params[k], safe='-_.~')}"
            for k in sorted(query_params.keys())
        )
        return f"{origin}{canonical_uri}?{qs}"

    async def _request(
        self,
        method: str,
        canonical_uri: str,
        *,
        query_params: Mapping[str, str] | None = None,
        body: bytes = b"",
        extra_headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        signed = sign_s3_sigv4_headers(
            method=method,
            host=self._host,
            canonical_uri=canonical_uri,
            query_params=query_params,
            body=body,
            access_key_id=self._access_key,
            secret_access_key=self._secret_key,
            region=self._region,
            extra_headers=extra_headers,
        )
        url = self._url_for_uri(canonical_uri, query_params)
        async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as client:
            return await client.request(method.upper(), url, content=body, headers=signed)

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
        storage_key = self._full_storage_key(object_key)
        safe_ct = content_type.strip() or "application/octet-stream"
        resp = await self._request(
            "PUT",
            self._object_uri(storage_key),
            body=ciphertext,
            extra_headers={
                "content-type": "application/octet-stream",
                "x-amz-meta-mw-content-type": safe_ct,
            },
        )
        if resp.status_code not in (200, 201, 204):
            raise UpstreamAIError(
                f"Object storage PUT failed with HTTP {resp.status_code}",
                extensions={"statusCode": resp.status_code},
            )

    async def get_decrypted(
        self,
        *,
        user_id: UUID,
        dek: bytes,
        object_key: str,
    ) -> tuple[bytes, str]:
        storage_key = self._full_storage_key(object_key)
        resp = await self._request("GET", self._object_uri(storage_key))
        if resp.status_code == 404:
            raise NotFoundError("Media object not found")
        if resp.status_code != 200:
            raise UpstreamAIError(
                f"Object storage GET failed with HTTP {resp.status_code}",
                extensions={"statusCode": resp.status_code},
            )
        content_type = (
            resp.headers.get("x-amz-meta-mw-content-type")
            or resp.headers.get("content-type")
            or "application/octet-stream"
        ).strip()
        aad = self._cipher.blob_aad(user_id=user_id, object_key=object_key)
        plaintext = self._cipher.decrypt_bytes(dek, resp.content, aad=aad)
        return plaintext, content_type

    async def delete_object(self, *, object_key: str) -> None:
        storage_key = self._full_storage_key(object_key)
        resp = await self._request("DELETE", self._object_uri(storage_key))
        if resp.status_code not in (200, 202, 204, 404):
            raise UpstreamAIError(
                f"Object storage DELETE failed with HTTP {resp.status_code}",
                extensions={"statusCode": resp.status_code},
            )

    async def delete_user_prefix(self, *, user_id: UUID) -> int:
        user_rel_prefix = f"{user_id}/"
        full_prefix = f"{self._prefix}/{user_rel_prefix}" if self._prefix else user_rel_prefix
        deleted_total = 0
        continuation_token: str | None = None

        while True:
            q_params: dict[str, str] = {
                "list-type": "2",
                "prefix": full_prefix,
            }
            if continuation_token:
                q_params["continuation-token"] = continuation_token

            list_resp = await self._request("GET", self._bucket_uri(), query_params=q_params)
            if list_resp.status_code == 404:
                break
            if list_resp.status_code != 200:
                raise UpstreamAIError(
                    f"Object storage ListObjectsV2 failed with HTTP {list_resp.status_code}",
                    extensions={"statusCode": list_resp.status_code},
                )

            xml_text = list_resp.text
            keys = [html.unescape(m.strip()) for m in _S3_XML_KEY_RE.findall(xml_text) if m.strip()]
            for storage_key in keys:
                if not storage_key.startswith(full_prefix):
                    continue
                del_resp = await self._request("DELETE", self._object_uri(storage_key))
                if del_resp.status_code in (200, 202, 204, 404):
                    deleted_total += 1

            if not _S3_XML_TRUNCATED_RE.search(xml_text):
                break
            tok_match = _S3_XML_NEXT_TOKEN_RE.search(xml_text)
            if tok_match is None or not tok_match.group(1).strip():
                break
            continuation_token = html.unescape(tok_match.group(1).strip())

        return deleted_total
