#!/usr/bin/env python3
# ruff: noqa: S103, S108, S606, S607
"""Bootstrap and serve the MindWeave Colab GPU (G4 96GB / A100 80GB) bridge + Cloudflare tunnel.

Compatible 1:1 with `ml.prearchive.a100_bridge_client.A100BridgeClient`:
- `GET /health`
- `POST /exec`
- `POST /bg/start`, `GET /bg/status`, `POST /bg/kill`
- `POST /fs/upload?path=...&append=0|1` (verifies & echoes `X-Sha256-Chunk`)
- `GET /fs/download?path=...&offset=...&length=...` (emits `X-Total-Size` & `X-Sha256-Chunk`)

Usage inside a Colab GPU cell or Linux shell:
    !curl -fsSL https://raw.githubusercontent.com/2pjmgnvpff-ship-it/mindweave-backend/fix/launch-52-defects-remediation/scripts/colab_gpu_bridge.py | python3 -
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

BRIDGE_DIR = Path(os.environ.get("MW_BRIDGE_DIR", "/tmp/mw_colab_bridge"))
JOBS_DIR = BRIDGE_DIR / "jobs"
DEFAULT_PORT = int(os.environ.get("MW_BRIDGE_PORT", "18765"))
START_TS = time.time()
PROCS: dict[str, dict[str, Any]] = {}


def _gpu_summary() -> str:
    try:
        return subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.used,memory.free,memory.total,utilization.gpu",
                "--format=csv,noheader",
            ],
            text=True,
            timeout=5,
        ).strip()
    except Exception as exc:
        return f"unavailable ({exc})"


def _read_tail(path: Path, tail_bytes: int) -> tuple[str, int]:
    if not path.is_file():
        return "", 0
    size = path.stat().st_size
    with path.open("rb") as fh:
        if size > tail_bytes:
            fh.seek(size - tail_bytes)
        raw = fh.read()
    return raw.decode("utf-8", errors="replace"), size


def make_handler(expected_token: str) -> type[BaseHTTPRequestHandler]:
    class BridgeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, fmt: str, *args: object) -> None:
            return

        def _drain_body(self) -> bytes:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return b""
            chunks: list[bytes] = []
            remaining = length
            while remaining > 0:
                piece = self.rfile.read(min(remaining, 1048576))
                if not piece:
                    break
                chunks.append(piece)
                remaining -= len(piece)
            return b"".join(chunks)

        def _send_bytes(
            self,
            code: int,
            payload: bytes,
            *,
            content_type: str = "application/octet-stream",
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            if extra_headers:
                for hk, hv in extra_headers.items():
                    self.send_header(hk, hv)
            self.end_headers()
            self.wfile.write(payload)

        def _send_json(
            self,
            code: int,
            obj: dict[str, Any],
            *,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_bytes(
                code,
                raw,
                content_type="application/json; charset=utf-8",
                extra_headers=extra_headers,
            )

        def _authorized(self, query: dict[str, list[str]]) -> bool:
            auth = (self.headers.get("Authorization") or "").strip()
            cand = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
            if not cand:
                cand = (
                    self.headers.get("X-Bridge-Token") or self.headers.get("X-Auth-Token") or ""
                ).strip()
            if not cand and query.get("token"):
                cand = query["token"][0].strip()
            return bool(
                expected_token
                and cand
                and hmac.compare_digest(cand.encode("utf-8"), expected_token.encode("utf-8"))
            )

        def _require_auth(self, query: dict[str, list[str]]) -> bool:
            if not self._authorized(query):
                _ = self._drain_body()
                self._send_json(401, {"ok": False, "status": "unauthorized"})
                return False
            return True

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query)
            path = parsed.path.rstrip("/") or "/"

            if path == "/health":
                if not self._authorized(query):
                    self._send_json(
                        200,
                        {"ok": True, "status": "ok", "auth_required": True},
                    )
                    return
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "status": "ok",
                        "gpu": _gpu_summary(),
                        "uptime_sec": round(time.time() - START_TS, 1),
                    },
                )
                return

            if not self._require_auth(query):
                return

            if path == "/bg/status" or path.startswith("/bg/"):
                jid = (
                    (query.get("job_id") or [""])[0].strip()
                    if path == "/bg/status"
                    else Path(path.split("/", 2)[2]).name
                )
                tail_bytes = max(1, int((query.get("tail_bytes") or ["8192"])[0]))
                jdir = JOBS_DIR / jid
                meta = PROCS.get(jid)
                if not jid or (meta is None and not jdir.is_dir()):
                    self._send_json(404, {"ok": False, "error": f"job not found: {jid}"})
                    return
                proc: subprocess.Popen[bytes] | None = meta["proc"] if meta else None
                log_path = Path(meta["log_path"]) if meta else (jdir / "job.log")
                rc = proc.poll() if proc is not None else None
                rc_file = jdir / "exit_code"
                if rc is None and rc_file.is_file():
                    try:
                        rc = int(rc_file.read_text(encoding="utf-8").strip())
                    except Exception:
                        rc = None
                running = bool(proc is not None and proc.poll() is None)
                tail_txt, total_sz = _read_tail(log_path, tail_bytes)
                self._send_json(
                    200,
                    {
                        "job_id": jid,
                        "pid": proc.pid if proc is not None else None,
                        "running": running,
                        "exit_code": rc,
                        "log_path": str(log_path),
                        "log_tail": tail_txt,
                        "total_size": total_sz,
                    },
                )
                return

            if path == "/fs/download":
                fpath = (query.get("path") or [""])[0].strip()
                if not fpath:
                    self._send_json(400, {"ok": False, "error": "missing path"})
                    return
                target = Path(fpath)
                if not target.is_file():
                    self._send_json(404, {"ok": False, "error": f"not found: {target}"})
                    return
                offset = max(0, int((query.get("offset") or ["0"])[0]))
                length = max(1, int((query.get("length") or ["16777216"])[0]))
                total_sz = target.stat().st_size
                with target.open("rb") as fh:
                    fh.seek(offset)
                    chunk = fh.read(length)
                chunk_sha = hashlib.sha256(chunk).hexdigest()
                self._send_bytes(
                    200,
                    chunk,
                    content_type="application/octet-stream",
                    extra_headers={
                        "X-Total-Size": str(total_sz),
                        "X-Sha256-Chunk": chunk_sha,
                    },
                )
                return

            self._send_json(404, {"ok": False, "error": f"unknown GET endpoint: {path}"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query)
            path = parsed.path.rstrip("/") or "/"
            if not self._require_auth(query):
                return

            raw_body = self._drain_body()

            if path == "/fs/upload":
                fpath = (query.get("path") or [""])[0].strip()
                if not fpath:
                    self._send_json(400, {"ok": False, "error": "missing path"})
                    return
                append_flag = (query.get("append") or ["0"])[0].strip() in {"1", "true", "yes"}
                expected_sha = (self.headers.get("X-Sha256-Chunk") or "").strip().lower()
                actual_sha = hashlib.sha256(raw_body).hexdigest()
                if expected_sha and expected_sha != actual_sha:
                    self._send_json(
                        400,
                        {
                            "ok": False,
                            "error": f"sha256 mismatch: expected {expected_sha}, got {actual_sha}",
                        },
                    )
                    return
                target = Path(fpath)
                target.parent.mkdir(parents=True, exist_ok=True)
                mode = "ab" if append_flag else "wb"
                with target.open(mode) as fh:
                    fh.write(raw_body)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "path": str(target),
                        "bytes_written": len(raw_body),
                        "sha256_chunk": actual_sha,
                    },
                    extra_headers={"X-Sha256-Chunk": actual_sha},
                )
                return

            try:
                body = json.loads(raw_body.decode("utf-8")) if raw_body.strip() else {}
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": f"invalid json: {exc}"})
                return

            if path == "/exec":
                cmd = str(body.get("cmd") or body.get("command") or "").strip()
                if not cmd:
                    self._send_json(400, {"ok": False, "error": "missing cmd"})
                    return
                cwd = str(body.get("cwd") or "/content")
                if not Path(cwd).is_dir():
                    cwd = "/tmp"
                timeout = max(
                    1.0, min(900.0, float(body.get("timeout_sec") or body.get("timeout") or 300.0))
                )
                env = os.environ.copy()
                if isinstance(body.get("env"), dict):
                    for ek, ev in body["env"].items():
                        env[str(ek)] = str(ev)
                t0 = time.perf_counter()
                try:
                    res = subprocess.run(
                        ["bash", "-lc", cmd],
                        cwd=cwd,
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=timeout,
                    )
                    self._send_json(
                        200,
                        {
                            "exit_code": res.returncode,
                            "stdout": res.stdout[-250000:],
                            "stderr": res.stderr[-150000:],
                            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                        },
                    )
                except subprocess.TimeoutExpired as exc:
                    self._send_json(
                        200,
                        {
                            "exit_code": 124,
                            "stdout": exc.stdout if isinstance(exc.stdout, str) else "",
                            "stderr": f"timeout after {timeout}s\n"
                            + (exc.stderr if isinstance(exc.stderr, str) else ""),
                            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                        },
                    )
                return

            if path == "/bg/start":
                cmd = str(body.get("cmd") or body.get("command") or "").strip()
                if not cmd:
                    self._send_json(400, {"ok": False, "error": "missing cmd"})
                    return
                jid = Path(
                    str(body.get("job_id") or f"mw_job_{int(time.time())}_{secrets.token_hex(3)}")
                ).name
                jdir = JOBS_DIR / jid
                jdir.mkdir(parents=True, exist_ok=True)
                rc_file = jdir / "exit_code"
                if rc_file.exists():
                    rc_file.unlink()
                log_path = Path(str(body.get("log_path") or (jdir / "job.log")))
                log_path.parent.mkdir(parents=True, exist_ok=True)
                cwd = str(body.get("cwd") or "/content")
                if not Path(cwd).is_dir():
                    cwd = "/tmp"
                env = os.environ.copy()
                if isinstance(body.get("env"), dict):
                    for ek, ev in body["env"].items():
                        env[str(ek)] = str(ev)
                wrapped = f"({cmd}); RC=$?; echo $RC > {rc_file}; exit $RC"
                lf = log_path.open("ab")
                proc = subprocess.Popen(
                    ["bash", "-lc", wrapped],
                    cwd=cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=lf,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
                lf.close()
                PROCS[jid] = {"proc": proc, "log_path": str(log_path)}
                self._send_json(
                    200,
                    {
                        "job_id": jid,
                        "pid": proc.pid,
                        "running": True,
                        "exit_code": None,
                        "log_path": str(log_path),
                    },
                )
                return

            if path == "/bg/kill":
                jid = Path(str(body.get("job_id") or (query.get("job_id") or [""])[0]).strip()).name
                sig = int(body.get("sig") or body.get("signal") or signal.SIGTERM)
                meta = PROCS.get(jid)
                if not meta:
                    self._send_json(404, {"ok": False, "error": f"job not found: {jid}"})
                    return
                proc = meta["proc"]
                try:
                    if proc.poll() is None:
                        os.killpg(os.getpgid(proc.pid), sig)
                    self._send_json(200, {"ok": True, "job_id": jid, "signal": sig})
                except Exception as exc:
                    self._send_json(200, {"ok": False, "job_id": jid, "error": str(exc)})
                return

            self._send_json(404, {"ok": False, "error": f"unknown POST endpoint: {path}"})

    return BridgeHandler


def serve_forever(port: int, token: str) -> None:
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(token))
    print(f"[mw_colab_bridge] listening on 127.0.0.1:{port}", flush=True)
    srv.serve_forever()


def bootstrap_daemon_and_tunnel(port: int) -> int:
    BRIDGE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(BRIDGE_DIR, 0o700)
    JOBS_DIR.mkdir(parents=True, exist_ok=True)

    server_script = BRIDGE_DIR / "colab_gpu_bridge.py"
    server_script.write_text(
        Path(__file__).read_text(encoding="utf-8")
        if "__file__" in globals() and Path(__file__).is_file()
        else _SELF_SOURCE,
        encoding="utf-8",
    )
    os.chmod(server_script, 0o700)

    cf_bin = shutil.which("cloudflared") or str(BRIDGE_DIR / "cloudflared")
    if not Path(cf_bin).is_file():
        subprocess.run(
            [
                "curl",
                "-fsSL",
                "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64",
                "-o",
                cf_bin,
            ],
            check=True,
        )
        os.chmod(cf_bin, 0o755)

    subprocess.run(["pkill", "-f", f"{server_script} --serve"], check=False)
    subprocess.run(
        ["pkill", "-f", f"cloudflared tunnel --url http://127.0.0.1:{port}"],
        check=False,
    )
    time.sleep(0.5)

    token = secrets.token_hex(24)
    env = os.environ.copy()
    env["MW_BRIDGE_TOKEN"] = token
    env["MW_BRIDGE_PORT"] = str(port)

    srv_log_path = BRIDGE_DIR / "server.log"
    with srv_log_path.open("wb") as slf:
        subprocess.Popen(
            [sys.executable, "-u", str(server_script), "--serve", "--port", str(port)],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=slf,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )

    tun_log_path = BRIDGE_DIR / "tunnel.log"
    with tun_log_path.open("wb") as tlf:
        subprocess.Popen(
            [
                cf_bin,
                "tunnel",
                "--url",
                f"http://127.0.0.1:{port}",
                "--no-autoupdate",
                "--protocol",
                "http2",
                "--edge-ip-version",
                "4",
            ],
            stdin=subprocess.DEVNULL,
            stdout=tlf,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )

    url = ""
    for _ in range(40):
        if tun_log_path.is_file():
            m = re.search(
                r"https://[-a-z0-9.]+\.trycloudflare\.com",
                tun_log_path.read_text(errors="ignore"),
            )
            if m:
                url = m.group(0)
                break
        time.sleep(1.0)

    print("=" * 72, flush=True)
    print(f"GPU            : {_gpu_summary()}", flush=True)
    print(f"MW_A100_URL    : {url}", flush=True)
    print(f"MW_A100_TOKEN  : {token}", flush=True)
    print("=" * 72, flush=True)
    if not url:
        print(
            "ERROR: Failed to obtain trycloudflare.com URL. Check /tmp/mw_colab_bridge/tunnel.log",
            flush=True,
        )
        return 1
    print("Paste MW_A100_URL and MW_A100_TOKEN back to Antigravity!", flush=True)
    return 0


_SELF_SOURCE = ""


def main() -> int:
    parser = argparse.ArgumentParser(description="MindWeave Colab GPU Bridge")
    parser.add_argument("--serve", action="store_true", help="Run HTTP bridge server in foreground")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()

    if args.serve:
        tok = os.environ.get("MW_BRIDGE_TOKEN", "").strip()
        if not tok:
            raise RuntimeError("Missing MW_BRIDGE_TOKEN for --serve")
        serve_forever(args.port, tok)
        return 0
    return bootstrap_daemon_and_tunnel(args.port)


if __name__ == "__main__":
    if "__file__" not in globals() or not Path(globals().get("__file__", "")).is_file():
        # Executed via `curl ... | python3 -`: download canonical script to BRIDGE_DIR first
        BRIDGE_DIR.mkdir(parents=True, exist_ok=True)
        script_dst = BRIDGE_DIR / "colab_gpu_bridge.py"
        src_url = os.environ.get(
            "MW_BRIDGE_SELF_URL",
            "https://raw.githubusercontent.com/2pjmgnvpff-ship-it/mindweave-backend/fix/launch-52-defects-remediation/scripts/colab_gpu_bridge.py",
        )
        subprocess.run(["curl", "-fsSL", src_url, "-o", str(script_dst)], check=True)
        os.chmod(script_dst, 0o700)
        os.execv(sys.executable, [sys.executable, "-u", str(script_dst)])
    sys.exit(main())
