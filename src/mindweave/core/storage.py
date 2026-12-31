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
import ipaddress
import re
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol
from urllib.parse import parse_qsl, quote, unquote, urlparse, urlsplit
from uuid import UUID

import httpx

from mindweave.core.crypto import EnvelopeCipher
from mindweave.core.errors import AppError, NotFoundError

_CONTENT_TYPE_RE = re.compile(
    r"^[A-Za-z0-9!#$&^_.+-]{1,64}/[A-Za-z0-9!#$&^_.+-]{1,64}"
    r"(?:\s*;\s*[A-Za-z0-9!#$&^_.+-]{1,32}=(?:[A-Za-z0-9!#$&^_.+-]{1,64}|\"[A-Za-z0-9!#$&^_.+\s-]{1,64}\"))*$"
)
_VIRTUAL_HOST_DOMAINS: tuple[str, ...] = ("aliyuncs.com", "amazonaws.com")
_MAX_LIST_PAGES = 10_000


class BlobStorageError(AppError, RuntimeError):
    """Raised when an encrypted object storage operation fails (PUT/GET/DELETE/LIST)."""

    status_code = 502
    error_code = "blob_storage_error"
    title = "Object Storage Unavailable"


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


def validate_content_type(content_type: str) -> str:
    """Validate and normalize a MIME Content-Type value, blocking CRLF/header injection."""
    if not isinstance(content_type, str):
        raise ValueError("content_type must be a string")
    if any(ch in content_type for ch in ("\r", "\n", "\x00")):
        raise ValueError("Invalid control character in content_type")
    cleaned = content_type.strip()
    if not cleaned or len(cleaned) > 128 or not _CONTENT_TYPE_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid MIME content_type: {content_type!r}")
    return cleaned


def _sanitize_returned_content_type(raw_ct: str | None) -> str:
    if not raw_ct:
        return "application/octet-stream"
    try:
        return validate_content_type(raw_ct)
    except ValueError:
        return "application/octet-stream"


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
        safe_ct = validate_content_type(content_type)
        aad = self._cipher.blob_aad(user_id=user_id, object_key=object_key)
        ciphertext = self._cipher.encrypt_bytes(dek, plaintext, aad=aad)
        blob_path, meta_path = self._paths(object_key)

        def _write() -> None:
            blob_path.parent.mkdir(parents=True, exist_ok=True)
            blob_path.write_bytes(ciphertext)
            meta_path.write_text(safe_ct, encoding="utf-8")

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
        return plaintext, _sanitize_returned_content_type(content_type)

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

    async def aclose(self) -> None:
        return None


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _derive_sigv4_signing_key(secret_access_key: str, datestamp: str, region: str) -> bytes:
    k_date = _hmac_sha256(f"AWS4{secret_access_key}".encode(), datestamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, "s3")
    return _hmac_sha256(k_service, "aws4_request")


def normalize_sigv4_host(host: str, *, scheme: str = "https") -> str:
    """Normalize HTTP Host header for AWS SigV4 (lowercase; strip default :443 / :80 port)."""
    cleaned = host.strip().lower()
    if not cleaned:
        raise ValueError("SigV4 host must be non-empty")
    norm_scheme = scheme.strip().lower()
    default_port = 443 if norm_scheme == "https" else (80 if norm_scheme == "http" else None)

    if cleaned.startswith("["):
        bracket_end = cleaned.find("]")
        if bracket_end == -1:
            raise ValueError(f"Malformed IPv6 host: {host!r}")
        hostname = cleaned[: bracket_end + 1]
        port_part = cleaned[bracket_end + 1 :]
        if port_part.startswith(":"):
            port_str = port_part[1:]
            if port_str.isdigit() and default_port is not None and int(port_str) == default_port:
                return hostname
        return cleaned

    if ":" in cleaned:
        hostname, port_str = cleaned.rsplit(":", 1)
        if port_str.isdigit() and default_port is not None and int(port_str) == default_port:
            return hostname
    return cleaned


def _encode_sigv4_query(
    query_params: Mapping[str, str] | Sequence[tuple[str, str]] | None,
) -> str:
    if not query_params:
        return ""
    items = list(query_params.items()) if isinstance(query_params, Mapping) else list(query_params)
    encoded_pairs = [(quote(str(k), safe="-_.~"), quote(str(v), safe="-_.~")) for k, v in items]
    encoded_pairs.sort(key=lambda pair: (pair[0], pair[1]))
    return "&".join(f"{ek}={ev}" for ek, ev in encoded_pairs)


def sign_s3_sigv4_headers(
    *,
    method: str,
    host: str,
    canonical_uri: str,
    query_params: Mapping[str, str] | Sequence[tuple[str, str]] | None,
    body: bytes,
    access_key_id: str,
    secret_access_key: str,
    region: str,
    scheme: str = "https",
    session_token: str | None = None,
    extra_headers: Mapping[str, str] | None = None,
    now_utc: datetime | None = None,
) -> dict[str, str]:
    """Compute bit-exact AWS Signature Version 4 headers for S3 / OSS / R2 / MinIO / Supabase."""
    ts = (now_utc or datetime.now(UTC)).astimezone(UTC)
    amz_date = ts.strftime("%Y%m%dT%H%M%SZ")
    datestamp = ts.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(body).hexdigest()
    norm_host = normalize_sigv4_host(host, scheme=scheme)

    headers_lower: dict[str, str] = {
        "host": norm_host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    if session_token and session_token.strip():
        headers_lower["x-amz-security-token"] = " ".join(session_token.strip().split())
    if extra_headers:
        for k, v in extra_headers.items():
            headers_lower[k.strip().lower()] = " ".join(str(v).strip().split())

    sorted_header_keys = sorted(headers_lower.keys())
    canonical_headers = "".join(f"{k}:{headers_lower[k]}\n" for k in sorted_header_keys)
    signed_headers = ";".join(sorted_header_keys)
    canonical_querystring = _encode_sigv4_query(query_params)

    canonical_request = "\n".join(
        [
            method.upper(),
            canonical_uri or "/",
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


def _sigv4_sign_headers(
    *,
    method: str,
    url: str,
    query: str,
    payload: bytes,
    region: str,
    access_key: str,
    secret_key: str,
    session_token: str | None = None,
    extra_headers: dict[str, str] | None = None,
    now_utc: datetime | None = None,
) -> dict[str, str]:
    """Compatibility wrapper building AWS SigV4 headers directly from a full URL + query string."""
    parsed = urlsplit(url)
    canonical_uri = quote(unquote(parsed.path or "/"), safe="/-_.~")
    parsed_q = parse_qsl(query, keep_blank_values=True) if query else None
    return sign_s3_sigv4_headers(
        method=method,
        host=parsed.netloc,
        canonical_uri=canonical_uri,
        query_params=parsed_q,
        body=payload,
        access_key_id=access_key,
        secret_access_key=secret_key,
        region=region,
        scheme=parsed.scheme or "https",
        session_token=session_token,
        extra_headers=extra_headers,
        now_utc=now_utc,
    )


def _is_ip_literal(hostname: str) -> bool:
    bare = hostname.strip().strip("[]")
    try:
        ipaddress.ip_address(bare)
    except ValueError:
        return False
    return True


def _resolve_virtual_hosted_style(
    *,
    hostname: str,
    bucket: str,
    addressing_style: Literal["auto", "virtual", "path"],
) -> bool:
    if addressing_style == "path":
        return False
    bare_host = hostname.strip().lower().rstrip(".")
    is_local_or_ip = (
        bare_host == "localhost" or bare_host.endswith(".localhost") or _is_ip_literal(bare_host)
    )
    if addressing_style == "virtual":
        if is_local_or_ip:
            raise ValueError(
                f"s3_addressing_style='virtual' cannot be used with IP/localhost endpoint {hostname!r}"
            )
        return True
    if is_local_or_ip or "." in bucket:
        return False
    return any(bare_host == dom or bare_host.endswith(f".{dom}") for dom in _VIRTUAL_HOST_DOMAINS)


def _local_xml_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _parse_list_objects_v2_xml(xml_text: str) -> tuple[list[str], bool, str | None]:
    """Parse S3 ListObjectsV2 XML cleanly across namespaces without brittle regexes."""
    upper_head = xml_text[:4096].upper()
    if "<!DOCTYPE" in upper_head or "<!ENTITY" in upper_head:
        raise BlobStorageError("Rejected ListObjectsV2 XML containing forbidden DTD/ENTITY")
    try:
        # Authenticated S3 ListObjectsV2 response with DTD/ENTITY pre-rejected above.
        root = ET.fromstring(xml_text)  # noqa: S314
    except ET.ParseError as exc:
        raise BlobStorageError("Malformed ListObjectsV2 XML response from object storage") from exc

    keys: list[str] = []
    has_contents = False
    is_truncated = False
    next_token: str | None = None

    for child in root:
        lname = _local_xml_tag(child.tag)
        if lname == "Contents":
            has_contents = True
            for sub in child:
                if _local_xml_tag(sub.tag) == "Key" and sub.text:
                    cleaned = sub.text.strip()
                    if cleaned:
                        keys.append(cleaned)
        elif lname == "IsTruncated" and child.text:
            is_truncated = child.text.strip().lower() == "true"
        elif lname == "NextContinuationToken" and child.text:
            tok = child.text.strip()
            if tok:
                next_token = tok

    if not has_contents:
        for child in root:
            if _local_xml_tag(child.tag) == "Key" and child.text:
                cleaned = child.text.strip()
                if cleaned:
                    keys.append(cleaned)

    return keys, is_truncated, next_token


class S3EncryptedBlobStore:
    """Pooled async S3 / Aliyun OSS / Cloudflare R2 / MinIO / Supabase encrypted blob store.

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
        session_token: str = "",
        addressing_style: Literal["auto", "virtual", "path"] = "auto",
        timeout_seconds: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        clean_endpoint = endpoint_url.strip().rstrip("/")
        parsed = urlparse(clean_endpoint)
        if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
            raise ValueError(f"Invalid S3 endpoint_url: {endpoint_url!r}")
        clean_bucket = bucket.strip().strip("/")
        if not clean_bucket:
            raise ValueError("S3 bucket must be non-empty")
        if not access_key_id.strip() or not secret_access_key.strip():
            raise ValueError("S3 access_key_id and secret_access_key are required")
        if addressing_style not in ("auto", "virtual", "path"):
            raise ValueError(f"Unsupported s3_addressing_style: {addressing_style!r}")

        self._scheme = parsed.scheme.lower()
        self._base_path = parsed.path.rstrip("/")
        self._bucket = clean_bucket
        self._region = region.strip() or "us-east-1"
        self._access_key = access_key_id.strip()
        self._secret_key = secret_access_key.strip()
        self._session_token = session_token.strip()
        self._cipher = cipher
        self._prefix = key_prefix.strip().strip("/")
        self._addressing_style = addressing_style
        self._use_virtual_host = _resolve_virtual_hosted_style(
            hostname=parsed.hostname,
            bucket=clean_bucket,
            addressing_style=addressing_style,
        )

        normalized_netloc = normalize_sigv4_host(parsed.netloc, scheme=self._scheme)
        if self._use_virtual_host:
            bucket_prefix = f"{clean_bucket.lower()}."
            if not normalized_netloc.startswith(bucket_prefix):
                self._host = f"{clean_bucket}.{normalized_netloc}"
            else:
                self._host = normalized_netloc
        else:
            self._host = normalized_netloc

        self._timeout = httpx.Timeout(timeout_seconds, connect=min(10.0, timeout_seconds))
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    @property
    def use_virtual_host(self) -> bool:
        return self._use_virtual_host

    @property
    def effective_host(self) -> str:
        return self._host

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            if self._transport is not None:
                self._client = httpx.AsyncClient(
                    timeout=self._timeout,
                    transport=self._transport,
                    follow_redirects=False,
                )
            else:
                self._client = httpx.AsyncClient(
                    timeout=self._timeout,
                    limits=httpx.Limits(max_connections=50, max_keepalive_connections=20),
                    follow_redirects=False,
                )
        return self._client

    async def aclose(self) -> None:
        client = self._client
        self._client = None
        if client is not None and not client.is_closed:
            await client.aclose()

    def _full_key(self, object_key: str) -> str:
        rel = _safe_rel_key(object_key).as_posix()
        return f"{self._prefix}/{rel}" if self._prefix else rel

    def _bucket_uri(self) -> str:
        if self._use_virtual_host:
            return self._base_path or "/"
        base = f"{self._base_path}/" if self._base_path else "/"
        return f"{base}{quote(self._bucket, safe='-_.~')}"

    def _object_uri(self, full_key: str) -> str:
        encoded_key = "/".join(quote(seg, safe="-_.~") for seg in full_key.split("/"))
        if self._use_virtual_host:
            prefix = self._base_path.rstrip("/")
            return f"{prefix}/{encoded_key}" if prefix else f"/{encoded_key}"
        return f"{self._bucket_uri()}/{encoded_key}"

    def _url_for_uri(
        self,
        canonical_uri: str,
        query_params: Mapping[str, str] | Sequence[tuple[str, str]] | None = None,
    ) -> str:
        origin = f"{self._scheme}://{self._host}"
        qs = _encode_sigv4_query(query_params)
        if not qs:
            return f"{origin}{canonical_uri}"
        return f"{origin}{canonical_uri}?{qs}"

    async def _request(
        self,
        method: str,
        canonical_uri: str,
        *,
        query_params: Mapping[str, str] | Sequence[tuple[str, str]] | None = None,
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
            scheme=self._scheme,
            session_token=self._session_token or None,
            extra_headers=extra_headers,
        )
        url = self._url_for_uri(canonical_uri, query_params)
        client = self._get_client()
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
        safe_ct = validate_content_type(content_type)
        aad = self._cipher.blob_aad(user_id=user_id, object_key=object_key)
        ciphertext = self._cipher.encrypt_bytes(dek, plaintext, aad=aad)
        full_key = self._full_key(object_key)
        resp = await self._request(
            "PUT",
            self._object_uri(full_key),
            body=ciphertext,
            extra_headers={
                "content-type": "application/octet-stream",
                "x-amz-meta-mw-content-type": safe_ct,
            },
        )
        if resp.status_code not in (200, 201, 204):
            raise BlobStorageError(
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
        full_key = self._full_key(object_key)
        resp = await self._request("GET", self._object_uri(full_key))
        if resp.status_code == 404:
            raise NotFoundError("Media object not found")
        if resp.status_code != 200:
            raise BlobStorageError(
                f"Object storage GET failed with HTTP {resp.status_code}",
                extensions={"statusCode": resp.status_code},
            )
        content_type = _sanitize_returned_content_type(
            resp.headers.get("x-amz-meta-mw-content-type") or resp.headers.get("content-type")
        )
        aad = self._cipher.blob_aad(user_id=user_id, object_key=object_key)
        plaintext = self._cipher.decrypt_bytes(dek, resp.content, aad=aad)
        return plaintext, content_type

    async def delete_object(self, *, object_key: str) -> None:
        full_key = self._full_key(object_key)
        resp = await self._request("DELETE", self._object_uri(full_key))
        if resp.status_code not in (200, 202, 204, 404):
            raise BlobStorageError(
                f"Object storage DELETE failed with HTTP {resp.status_code}",
                extensions={"statusCode": resp.status_code},
            )

    async def delete_user_prefix(self, *, user_id: UUID) -> int:
        prefix = f"{self._prefix}/{user_id}/" if self._prefix else f"{user_id}/"
        deleted_count = 0
        continuation: str | None = None
        seen_tokens: set[str] = set()
        pages = 0

        while True:
            pages += 1
            if pages > _MAX_LIST_PAGES:
                raise BlobStorageError("Object storage ListObjectsV2 exceeded maximum page budget")

            params: dict[str, str] = {"list-type": "2", "prefix": prefix}
            if continuation:
                params["continuation-token"] = continuation

            resp = await self._request("GET", self._bucket_uri(), query_params=params)
            if resp.status_code == 404:
                break
            if resp.status_code != 200:
                raise BlobStorageError(
                    f"Object storage ListObjectsV2 failed with HTTP {resp.status_code}",
                    extensions={"statusCode": resp.status_code},
                )

            keys, is_trunc, next_token = _parse_list_objects_v2_xml(resp.text)
            for key in keys:
                if not key.startswith(prefix):
                    continue
                dresp = await self._request("DELETE", self._object_uri(key))
                if dresp.status_code in (200, 202, 204):
                    deleted_count += 1
                elif dresp.status_code == 404:
                    continue
                else:
                    raise BlobStorageError(
                        f"Object storage prefix DELETE failed with HTTP {dresp.status_code}",
                        extensions={"statusCode": dresp.status_code},
                    )

            if not is_trunc or not next_token:
                break
            if next_token in seen_tokens:
                raise BlobStorageError(
                    "Detected repeated NextContinuationToken in ListObjectsV2 pagination"
                )
            seen_tokens.add(next_token)
            continuation = next_token

        return deleted_count


S3CompatibleEncryptedBlobStore = S3EncryptedBlobStore
