"""Typed `httpx` client and CLI for the remote `A100 80GB` execution & chunked file bridge.

Supports:
- `health`: `GET /health` GPU / VRAM / scratch status check;
- `exec`: `POST /exec` synchronous remote command execution;
- `bg-start`, `bg-status`, `bg-kill`: background job lifecycle management;
- `upload`: `16 MB` chunked `POST /fs/upload?path=...&append=0|1` with `X-Sha256-Chunk`;
- `download`: `16 MB` chunked `GET /fs/download?path=...&offset=...&length=...` verifying
  both `X-Total-Size` and per-chunk `X-Sha256-Chunk` before atomic rename.

Reads `$MW_A100_URL` and `$MW_A100_TOKEN` from `os.environ` and strictly redacts token values
across `repr()`, error messages, and CLI output.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import signal
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict

DEFAULT_BRIDGE_CHUNK_BYTES = 16 * 1024 * 1024  # 16 MiB


class BridgeClientError(RuntimeError):
    """Base error raised by `A100BridgeClient` (guaranteed token-scrubbed)."""


class BridgeHttpError(BridgeClientError):
    """HTTP status or transport failure returned by the remote A100 bridge."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(f"HTTP {status_code}: {message}")
        self.status_code = status_code


class BridgeIntegrityError(BridgeClientError):
    """SHA-256 chunk digest or total byte count mismatch during chunked file transfer."""


class BridgeHealthResponse(BaseModel):
    """Typed `/health` payload preserving any extra GPU/system telemetry fields."""

    model_config = ConfigDict(extra="allow")

    ok: bool = True
    status: str = "ok"
    gpu: str | None = None


class BridgeExecResponse(BaseModel):
    """Typed `/exec` synchronous command result."""

    model_config = ConfigDict(extra="allow")

    exit_code: int = 0
    stdout: str = ""
    stderr: str = ""
    duration_ms: float | None = None


class BridgeBgJobStatus(BaseModel):
    """Typed `/bg/{start,status}` background job descriptor."""

    model_config = ConfigDict(extra="allow")

    job_id: str
    pid: int | None = None
    running: bool = True
    exit_code: int | None = None
    log_path: str | None = None
    log_tail: str | None = None


class BridgeTransferReceipt(BaseModel):
    """Cryptographically verified multi-chunk upload or download receipt."""

    model_config = ConfigDict(extra="forbid")

    direction: str
    local_path: str
    remote_path: str
    total_bytes: int
    chunks: int
    sha256: str


class A100BridgeClient:
    """Async `httpx` client for the `A100 80GB` tunnel with 16 MiB SHA-256 chunk verification."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        token: str | None = None,
        timeout_seconds: float = 300.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        resolved_url = (
            base_url if base_url is not None else os.environ.get("MW_A100_URL", "")
        ).strip()
        if not resolved_url:
            raise BridgeClientError("Missing A100 bridge URL (pass base_url or set MW_A100_URL)")
        resolved_token = (
            token if token is not None else os.environ.get("MW_A100_TOKEN", "")
        ).strip()
        if not resolved_token:
            raise BridgeClientError(
                "Missing A100 bridge token (pass token or set MW_A100_TOKEN in environment)"
            )
        self._base_url = resolved_url.rstrip("/")
        self._token = resolved_token
        self._timeout_seconds = timeout_seconds
        self._transport = transport

    def __repr__(self) -> str:
        return f"A100BridgeClient(base_url={self._base_url!r}, token='<redacted>')"

    def _scrub(self, text: str) -> str:
        if self._token and self._token in text:
            return text.replace(self._token, "<redacted_token>")
        return text

    def _auth_headers(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        headers: dict[str, str] = {
            "Authorization": f"Bearer {self._token}",
            "X-Bridge-Token": self._token,
        }
        if extra:
            headers.update(extra)
        return headers

    def _make_client(self, *, timeout: float | None = None) -> httpx.AsyncClient:
        eff_timeout = timeout if timeout is not None else self._timeout_seconds
        return httpx.AsyncClient(
            base_url=self._base_url,
            timeout=httpx.Timeout(eff_timeout, connect=min(30.0, eff_timeout)),
            transport=self._transport,
        )

    def _raise_for_bad_response(self, resp: httpx.Response, context: str) -> None:
        if 200 <= resp.status_code < 300:
            return
        body_preview = self._scrub(resp.text[:400].strip())
        raise BridgeHttpError(resp.status_code, f"{context} failed: {body_preview}")

    async def health(self) -> BridgeHealthResponse:
        async with self._make_client(timeout=30.0) as client:
            try:
                resp = await client.get("/health", headers=self._auth_headers())
            except httpx.HTTPError as exc:
                raise BridgeClientError(
                    self._scrub(f"Health probe transport error: {exc}")
                ) from exc
        self._raise_for_bad_response(resp, "GET /health")
        payload = resp.json()
        if not isinstance(payload, dict):
            raise BridgeClientError("GET /health did not return a JSON object")
        return BridgeHealthResponse.model_validate(payload)

    async def exec_cmd(
        self,
        cmd: str,
        *,
        cwd: str | None = None,
        timeout_sec: float = 300.0,
        env: Mapping[str, str] | None = None,
    ) -> BridgeExecResponse:
        body: dict[str, Any] = {
            "cmd": cmd,
            "timeout": timeout_sec,
            "timeout_sec": timeout_sec,
        }
        if cwd is not None:
            body["cwd"] = cwd
        if env:
            body["env"] = dict(env)
        async with self._make_client(timeout=max(30.0, timeout_sec + 15.0)) as client:
            try:
                resp = await client.post("/exec", headers=self._auth_headers(), json=body)
            except httpx.HTTPError as exc:
                raise BridgeClientError(self._scrub(f"POST /exec error: {exc}")) from exc
        self._raise_for_bad_response(resp, "POST /exec")
        data = resp.json()
        if isinstance(data, dict) and "exit_code" not in data and "returncode" in data:
            data = {**data, "exit_code": int(data["returncode"])}
        return BridgeExecResponse.model_validate(data)

    async def bg_start(
        self,
        cmd: str,
        *,
        cwd: str | None = None,
        log_path: str | None = None,
        job_id: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> BridgeBgJobStatus:
        effective_job_id = (
            job_id.strip()
            if (job_id is not None and job_id.strip())
            else f"mw_job_{int(time.time())}"
        )
        body: dict[str, Any] = {"cmd": cmd, "job_id": effective_job_id}
        if cwd is not None:
            body["cwd"] = cwd
        if log_path is not None:
            body["log_path"] = log_path
        if env:
            body["env"] = dict(env)
        async with self._make_client(timeout=30.0) as client:
            try:
                resp = await client.post("/bg/start", headers=self._auth_headers(), json=body)
            except httpx.HTTPError as exc:
                raise BridgeClientError(self._scrub(f"POST /bg/start error: {exc}")) from exc
        self._raise_for_bad_response(resp, "POST /bg/start")
        data = resp.json()
        if isinstance(data, dict) and "job_id" not in data:
            data = {**data, "job_id": effective_job_id}
        return BridgeBgJobStatus.model_validate(data)

    async def bg_status(
        self,
        job_id: str,
        *,
        tail_bytes: int = 8192,
    ) -> BridgeBgJobStatus:
        eff_tail = max(1, int(tail_bytes))
        async with self._make_client(timeout=30.0) as client:
            try:
                resp = await client.get(
                    "/bg/status",
                    params={
                        "job_id": job_id,
                        "offset": 0,
                        "max_bytes": eff_tail,
                        "tail_bytes": eff_tail,
                    },
                    headers=self._auth_headers(),
                )
                if resp.status_code == 404:
                    resp = await client.get(
                        f"/bg/{job_id}",
                        params={"tail_bytes": eff_tail},
                        headers=self._auth_headers(),
                    )
                self._raise_for_bad_response(resp, "GET /bg/status")
                data = resp.json()
                if isinstance(data, dict) and "log_tail" not in data:
                    total_size = int(data.get("total_size") or 0)
                    if total_size > eff_tail:
                        resp_tail = await client.get(
                            "/bg/status",
                            params={
                                "job_id": job_id,
                                "offset": total_size - eff_tail,
                                "max_bytes": eff_tail,
                                "tail_bytes": eff_tail,
                            },
                            headers=self._auth_headers(),
                        )
                        self._raise_for_bad_response(resp_tail, "GET /bg/status (tail seek)")
                        tail_data = resp_tail.json()
                        if isinstance(tail_data, dict):
                            data = tail_data
                    if "log_chunk" in data:
                        data = {**data, "log_tail": str(data.get("log_chunk") or "")}
            except httpx.HTTPError as exc:
                raise BridgeClientError(self._scrub(f"GET /bg/status error: {exc}")) from exc
        if isinstance(data, dict):
            if "job_id" not in data:
                data = {**data, "job_id": job_id}
            if "running" not in data and "status" in data:
                data = {**data, "running": str(data["status"]).lower() in {"running", "active"}}
        return BridgeBgJobStatus.model_validate(data)

    async def bg_kill(
        self,
        job_id: str,
        *,
        sig: int = int(signal.SIGTERM),
    ) -> dict[str, Any]:
        async with self._make_client(timeout=30.0) as client:
            try:
                resp = await client.post(
                    "/bg/kill",
                    params={"job_id": job_id},
                    json={"job_id": job_id, "sig": sig, "signal": sig},
                    headers=self._auth_headers(),
                )
            except httpx.HTTPError as exc:
                raise BridgeClientError(self._scrub(f"POST /bg/kill error: {exc}")) from exc
        self._raise_for_bad_response(resp, "POST /bg/kill")
        out = resp.json()
        return dict(out) if isinstance(out, dict) else {"ok": True, "job_id": job_id}

    async def upload_file(
        self,
        local_path: Path,
        remote_path: str,
        *,
        chunk_size: int = DEFAULT_BRIDGE_CHUNK_BYTES,
    ) -> BridgeTransferReceipt:
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        exists = await asyncio.to_thread(local_path.is_file)
        if not exists:
            raise FileNotFoundError(f"Local upload source missing: {local_path}")

        full_hasher = hashlib.sha256()
        total_bytes = 0
        chunks_sent = 0
        read_offset = 0

        def _read_slice(off: int) -> bytes:
            with local_path.open("rb") as fh:
                fh.seek(off)
                return fh.read(chunk_size)

        async with self._make_client(timeout=max(120.0, self._timeout_seconds)) as client:
            while True:
                piece = await asyncio.to_thread(_read_slice, read_offset)
                if not piece and chunks_sent > 0:
                    break
                read_offset += len(piece)
                chunk_sha = hashlib.sha256(piece).hexdigest()
                full_hasher.update(piece)
                append_flag = 0 if chunks_sent == 0 else 1
                headers = self._auth_headers(
                    {
                        "Content-Type": "application/octet-stream",
                        "X-Sha256-Chunk": chunk_sha,
                    }
                )
                try:
                    resp = await client.post(
                        "/fs/upload",
                        params={"path": remote_path, "append": append_flag},
                        headers=headers,
                        content=piece,
                    )
                except httpx.HTTPError as exc:
                    raise BridgeClientError(
                        self._scrub(f"Upload chunk {chunks_sent} transport error: {exc}")
                    ) from exc
                self._raise_for_bad_response(resp, f"POST /fs/upload chunk={chunks_sent}")

                echoed_hdr = resp.headers.get("X-Sha256-Chunk", "").strip().lower()
                if echoed_hdr and echoed_hdr != chunk_sha:
                    raise BridgeIntegrityError(
                        f"Upload chunk {chunks_sent} X-Sha256-Chunk mismatch: "
                        f"sent {chunk_sha}, remote echoed {echoed_hdr}"
                    )
                if resp.headers.get("content-type", "").startswith("application/json"):
                    rjson = resp.json()
                    if isinstance(rjson, dict):
                        remote_sha = (
                            str(
                                rjson.get("sha256_chunk")
                                or rjson.get("chunk_sha256")
                                or rjson.get("sha256")
                                or ""
                            )
                            .strip()
                            .lower()
                        )
                        if remote_sha and remote_sha != chunk_sha:
                            raise BridgeIntegrityError(
                                f"Upload chunk {chunks_sent} JSON sha256 mismatch: "
                                f"sent {chunk_sha}, remote returned {remote_sha}"
                            )

                total_bytes += len(piece)
                chunks_sent += 1
                if not piece:
                    break

        return BridgeTransferReceipt(
            direction="upload",
            local_path=str(local_path),
            remote_path=remote_path,
            total_bytes=total_bytes,
            chunks=chunks_sent,
            sha256=full_hasher.hexdigest(),
        )

    async def download_file(
        self,
        remote_path: str,
        local_path: Path,
        *,
        chunk_size: int = DEFAULT_BRIDGE_CHUNK_BYTES,
    ) -> BridgeTransferReceipt:
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")

        part_path = local_path.with_suffix(local_path.suffix + ".part")

        def _init_part() -> None:
            local_path.parent.mkdir(parents=True, exist_ok=True)
            part_path.write_bytes(b"")

        def _append_part(data: bytes) -> None:
            with part_path.open("ab") as fh:
                fh.write(data)

        def _finalize_part() -> None:
            part_path.replace(local_path)

        def _cleanup_part() -> None:
            if part_path.exists():
                part_path.unlink(missing_ok=True)

        await asyncio.to_thread(_init_part)
        full_hasher = hashlib.sha256()
        offset = 0
        chunks_rcvd = 0
        expected_total: int | None = None

        try:
            async with self._make_client(timeout=max(120.0, self._timeout_seconds)) as client:
                while True:
                    try:
                        resp = await client.get(
                            "/fs/download",
                            params={
                                "path": remote_path,
                                "offset": offset,
                                "length": chunk_size,
                            },
                            headers=self._auth_headers(),
                        )
                    except httpx.HTTPError as exc:
                        raise BridgeClientError(
                            self._scrub(f"Download chunk {chunks_rcvd} transport error: {exc}")
                        ) from exc
                    self._raise_for_bad_response(resp, f"GET /fs/download offset={offset}")

                    total_hdr = resp.headers.get("X-Total-Size")
                    chunk_sha_hdr = resp.headers.get("X-Sha256-Chunk", "").strip().lower()
                    if total_hdr is None:
                        raise BridgeIntegrityError(
                            "GET /fs/download missing required X-Total-Size header"
                        )
                    if not chunk_sha_hdr:
                        raise BridgeIntegrityError(
                            "GET /fs/download missing required X-Sha256-Chunk header"
                        )
                    remote_total = int(total_hdr)
                    if expected_total is None:
                        expected_total = remote_total
                    elif remote_total != expected_total:
                        raise BridgeIntegrityError(
                            f"Remote X-Total-Size changed mid-download: "
                            f"{expected_total} -> {remote_total}"
                        )

                    piece = resp.content
                    actual_chunk_sha = hashlib.sha256(piece).hexdigest()
                    if actual_chunk_sha != chunk_sha_hdr:
                        raise BridgeIntegrityError(
                            f"Download chunk {chunks_rcvd} SHA-256 mismatch at offset={offset}: "
                            f"header={chunk_sha_hdr}, actual={actual_chunk_sha}"
                        )

                    if piece:
                        await asyncio.to_thread(_append_part, piece)
                        full_hasher.update(piece)
                        offset += len(piece)
                    chunks_rcvd += 1

                    if offset >= expected_total:
                        break
                    if not piece:
                        raise BridgeIntegrityError(
                            f"Unexpected 0-byte chunk at offset={offset} < X-Total-Size={expected_total}"
                        )

            if expected_total is None or offset != expected_total:
                raise BridgeIntegrityError(
                    f"Downloaded byte count {offset} != X-Total-Size {expected_total}"
                )
            await asyncio.to_thread(_finalize_part)
        except Exception:
            await asyncio.to_thread(_cleanup_part)
            raise

        return BridgeTransferReceipt(
            direction="download",
            local_path=str(local_path),
            remote_path=remote_path,
            total_bytes=offset,
            chunks=chunks_rcvd,
            sha256=full_hasher.hexdigest(),
        )


async def _async_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="MindWeave A100 80GB HTTP Bridge Client (16 MiB SHA-256 chunked I/O)."
    )
    parser.add_argument(
        "--url",
        default=None,
        help="Bridge base URL (defaults to $MW_A100_URL)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=300.0,
        help="HTTP request timeout in seconds (default 300)",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    sub.add_parser("health", help="Probe remote A100 health & GPU status")

    p_exec = sub.add_parser("exec", help="Execute synchronous shell command on A100")
    p_exec.add_argument("cmd", help="Shell command string")
    p_exec.add_argument("--cwd", default=None)
    p_exec.add_argument("--timeout-sec", type=float, default=300.0)

    p_bgs = sub.add_parser("bg-start", help="Launch background job on A100")
    p_bgs.add_argument("cmd", help="Background shell command string")
    p_bgs.add_argument("--cwd", default=None)
    p_bgs.add_argument("--log-path", default=None)
    p_bgs.add_argument("--job-id", default=None)

    p_bgst = sub.add_parser("bg-status", help="Inspect background job status & log tail")
    p_bgst.add_argument("job_id")
    p_bgst.add_argument("--tail-bytes", type=int, default=8192)

    p_bgk = sub.add_parser("bg-kill", help="Terminate background job on A100")
    p_bgk.add_argument("job_id")
    p_bgk.add_argument("--signal", type=int, default=int(signal.SIGTERM))

    p_up = sub.add_parser("upload", help="Chunk-upload local file to A100 with SHA-256 checks")
    p_up.add_argument("local_path", type=Path)
    p_up.add_argument("remote_path")
    p_up.add_argument("--chunk-mb", type=int, default=16)

    p_dl = sub.add_parser(
        "download", help="Chunk-download remote file from A100 with SHA-256 checks"
    )
    p_dl.add_argument("remote_path")
    p_dl.add_argument("local_path", type=Path)
    p_dl.add_argument("--chunk-mb", type=int, default=16)

    args = parser.parse_args(argv)
    client = A100BridgeClient(base_url=args.url, timeout_seconds=args.timeout)

    if args.subcommand == "health":
        res = await client.health()
        print(json.dumps(res.model_dump(), ensure_ascii=False, indent=2))
        return 0 if res.ok else 1

    if args.subcommand == "exec":
        exec_res = await client.exec_cmd(
            args.cmd,
            cwd=args.cwd,
            timeout_sec=args.timeout_sec,
        )
        print(json.dumps(exec_res.model_dump(), ensure_ascii=False, indent=2))
        return int(exec_res.exit_code)

    if args.subcommand == "bg-start":
        bg_res = await client.bg_start(
            args.cmd,
            cwd=args.cwd,
            log_path=args.log_path,
            job_id=args.job_id,
        )
        print(json.dumps(bg_res.model_dump(), ensure_ascii=False, indent=2))
        return 0

    if args.subcommand == "bg-status":
        st_res = await client.bg_status(args.job_id, tail_bytes=args.tail_bytes)
        print(json.dumps(st_res.model_dump(), ensure_ascii=False, indent=2))
        return 0

    if args.subcommand == "bg-kill":
        kill_res = await client.bg_kill(args.job_id, sig=args.signal)
        print(json.dumps(kill_res, ensure_ascii=False, indent=2))
        return 0

    if args.subcommand == "upload":
        up_res = await client.upload_file(
            args.local_path,
            args.remote_path,
            chunk_size=max(1, args.chunk_mb) * 1024 * 1024,
        )
        print(json.dumps(up_res.model_dump(), ensure_ascii=False, indent=2))
        return 0

    if args.subcommand == "download":
        dl_res = await client.download_file(
            args.remote_path,
            args.local_path,
            chunk_size=max(1, args.chunk_mb) * 1024 * 1024,
        )
        print(json.dumps(dl_res.model_dump(), ensure_ascii=False, indent=2))
        return 0

    return 1


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_async_main(argv))


if __name__ == "__main__":
    raise SystemExit(main())
