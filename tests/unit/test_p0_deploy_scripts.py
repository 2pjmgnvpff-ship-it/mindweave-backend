"""Wave 1A P0 deployment, container, entrypoint, log privacy, and OpenAPI smoke-gate tests.

Covers audit findings:
- MW-001: Live Cloud Run OpenAPI & v16 Lumina HTML alignment smoke-check (`verify_live_openapi.sh`)
- MW-002: Fail-closed production defaults in `deploy_cloudrun.sh` & `entrypoint.sh`
- MW-003: Persistent storage defaults in `Dockerfile` & `.dockerignore` build hygiene
- MW-006: Uvicorn `--no-access-log` preventing raw query token/signature leakage
"""

from __future__ import annotations

import copy
import http.server
import json
import os
import shutil
import signal
import socketserver
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from mindweave.core.config import DEFAULT_DEV_JWT_SECRET, DEFAULT_DEV_KEK_HEX

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE_PATH = REPO_ROOT / "Dockerfile"
DOCKERIGNORE_PATH = REPO_ROOT / ".dockerignore"
ENTRYPOINT_SCRIPT = REPO_ROOT / "scripts" / "entrypoint.sh"
DEPLOY_SCRIPT = REPO_ROOT / "scripts" / "deploy_cloudrun.sh"
VERIFY_SCRIPT = REPO_ROOT / "scripts" / "verify_live_openapi.sh"
REPO_OPENAPI_PATH = REPO_ROOT / "openapi" / "openapi.json"
WEBAPP_INDEX_PATH = REPO_ROOT / "src" / "mindweave" / "webapp" / "index.html"

BASH_BIN = shutil.which("bash") or "/bin/bash"
STRONG_TEST_KEK = "a1b2c3d4" * 8
STRONG_TEST_JWT = "prod-strong-jwt-secret-with-more-than-32-bytes-entropy!"
PROD_APP_DB = "postgresql+asyncpg://prod_app:secret@db.internal:5432/mindweave"
PROD_SYS_DB = "postgresql+asyncpg://prod_sys:secret@db.internal:5432/mindweave"
VOLATILE_TMPFS_BLOB_DIR = "/" + "tmp/mindweave-blobs"


def _minimal_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return a clean baseline environment with system PATH only."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/root"),
        "LC_ALL": "C.UTF-8",
    }
    if extra:
        env.update(extra)
    return env


def _write_executable(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


@contextmanager
def _disk_backed_dir() -> Iterator[Path]:
    """Create a temporary directory outside `/tmp` tmpfs under gitignored `.data/`."""
    base = REPO_ROOT / ".data"
    base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=base, prefix="mw_p0_blobs_") as td:
        yield Path(td)


@contextmanager
def _mock_mindweave_server(
    *,
    root_html: str | None = None,
    openapi_spec: dict[str, Any] | None = None,
    openapi_status: int = 200,
    healthz_status: int = 200,
    healthz_body: bytes | None = None,
    healthz_content_type: str = "application/json",
    readyz_status: int = 200,
    bg_post_status: int = 401,
    stale_captures_get_status: int = 405,
    app_mjs_body: str = "export const LUMINA = true;\n",
) -> Iterator[str]:
    """Spin up a lightweight local HTTP server simulating a deployed MindWeave instance."""
    resolved_html = (
        root_html if root_html is not None else WEBAPP_INDEX_PATH.read_text(encoding="utf-8")
    )
    resolved_spec = (
        openapi_spec
        if openapi_spec is not None
        else json.loads(REPO_OPENAPI_PATH.read_text(encoding="utf-8"))
    )

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path == "/healthz":
                payload = (
                    healthz_body
                    if healthz_body is not None
                    else json.dumps({"status": "ok", "service": "mindweave-backend"}).encode()
                )
                self._send_bytes(healthz_status, payload, healthz_content_type)
            elif self.path == "/readyz":
                payload = json.dumps({"status": "ready", "database": "ok"}).encode()
                self._send_bytes(readyz_status, payload, "application/json")
            elif self.path == "/":
                self._send_bytes(200, resolved_html.encode("utf-8"), "text/html; charset=utf-8")
            elif self.path == "/scripts/app.mjs":
                self._send_bytes(200, app_mjs_body.encode("utf-8"), "text/javascript")
            elif self.path == "/openapi.json":
                body = (
                    json.dumps(resolved_spec).encode("utf-8")
                    if openapi_status == 200
                    else b'{"detail":"Not Found"}'
                )
                self._send_bytes(openapi_status, body, "application/json")
            elif self.path == "/v1/captures":
                self._send_bytes(
                    stale_captures_get_status,
                    b'{"detail":"Method Not Allowed"}',
                    "application/json",
                )
            else:
                self._send_bytes(404, b'{"detail":"Not Found"}', "application/json")

        def do_POST(self) -> None:
            if self.path.endswith("/background:from-material"):
                self._send_bytes(bg_post_status, b'{"detail":"Unauthorized"}', "application/json")
            else:
                self._send_bytes(404, b'{"detail":"Not Found"}', "application/json")

    class ReusableTCPServer(socketserver.TCPServer):
        allow_reuse_address = True

    with ReusableTCPServer(("127.0.0.1", 0), Handler) as httpd:
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{port}"
        finally:
            httpd.shutdown()
            thread.join(timeout=5)


# ---------------------------------------------------------------------------
# 1. Shell syntax & Docker packaging hygiene (MW-003, BE-17, BE-30)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "script_path",
    [ENTRYPOINT_SCRIPT, DEPLOY_SCRIPT, VERIFY_SCRIPT],
    ids=["entrypoint.sh", "deploy_cloudrun.sh", "verify_live_openapi.sh"],
)
def test_shell_scripts_executable_and_valid_bash_syntax(script_path: Path) -> None:
    assert script_path.is_file(), f"Missing script: {script_path}"
    assert os.access(script_path, os.X_OK), f"Script must be executable: {script_path}"
    res = subprocess.run(
        [BASH_BIN, "-n", str(script_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"bash -n failed for {script_path}:\n{res.stderr}"


def test_dockerignore_excludes_non_runtime_directories() -> None:
    raw_lines = [
        line.strip()
        for line in DOCKERIGNORE_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    normalized = {line.rstrip("/") for line in raw_lines}
    for required_exclusion in ("ios", "tests", "evals", ".git", ".venv", ".env"):
        assert required_exclusion in normalized, (
            f".dockerignore must exclude {required_exclusion}/ from Cloud Build context"
        )


def test_dockerfile_persistent_blob_default_and_no_evals() -> None:
    content = DOCKERFILE_PATH.read_text(encoding="utf-8")
    assert 'MINDWEAVE_BLOB_STORAGE_DIR="/var/lib/mindweave/blobs"' in content
    assert VOLATILE_TMPFS_BLOB_DIR not in content
    assert 'MINDWEAVE_ALLOW_EPHEMERAL_DEMO="false"' in content
    assert 'MINDWEAVE_EXPOSE_DEV_OTP_IN_RESPONSE="false"' in content
    assert 'MINDWEAVE_ALLOW_DEV_MOCK_APPLE_AUTH="false"' in content
    assert "COPY evals" not in content
    assert "/app/evals" not in content
    assert "/readyz" in content


# ---------------------------------------------------------------------------
# 2. entrypoint.sh fail-closed production mode & log redaction (MW-002/003/006)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("extra_env", "expected_error_fragment"),
    [
        ({}, "MINDWEAVE_APP_DATABASE_URL"),
        ({"MINDWEAVE_ENVIRONMENT": "dev"}, "MINDWEAVE_APP_DATABASE_URL"),
        (
            {
                "MINDWEAVE_ENVIRONMENT": "staging",
                "MINDWEAVE_ALLOW_EPHEMERAL_DEMO": "true",
            },
            "MINDWEAVE_ALLOW_EPHEMERAL_DEMO",
        ),
        (
            {
                "MINDWEAVE_ENVIRONMENT": "prod_cn",
                "MINDWEAVE_APP_DATABASE_URL": PROD_APP_DB,
            },
            "MINDWEAVE_SYSTEM_DATABASE_URL",
        ),
        (
            {
                "MINDWEAVE_ENVIRONMENT": "prod_cn",
                "MINDWEAVE_APP_DATABASE_URL": PROD_APP_DB,
                "MINDWEAVE_SYSTEM_DATABASE_URL": PROD_SYS_DB,
            },
            "MINDWEAVE_KEK_HEX",
        ),
        (
            {
                "MINDWEAVE_ENVIRONMENT": "prod_cn",
                "MINDWEAVE_APP_DATABASE_URL": PROD_APP_DB,
                "MINDWEAVE_SYSTEM_DATABASE_URL": PROD_SYS_DB,
                "MINDWEAVE_KEK_HEX": DEFAULT_DEV_KEK_HEX,
                "MINDWEAVE_JWT_SECRET": STRONG_TEST_JWT,
            },
            "DEFAULT_DEV_KEK_HEX",
        ),
        (
            {
                "MINDWEAVE_ENVIRONMENT": "prod_cn",
                "MINDWEAVE_APP_DATABASE_URL": PROD_APP_DB,
                "MINDWEAVE_SYSTEM_DATABASE_URL": PROD_SYS_DB,
                "MINDWEAVE_KEK_HEX": STRONG_TEST_KEK,
                "MINDWEAVE_JWT_SECRET": DEFAULT_DEV_JWT_SECRET,
            },
            "DEFAULT_DEV_JWT_SECRET",
        ),
        (
            {
                "MINDWEAVE_ENVIRONMENT": "staging",
                "MINDWEAVE_APP_DATABASE_URL": PROD_APP_DB,
                "MINDWEAVE_SYSTEM_DATABASE_URL": PROD_SYS_DB,
                "MINDWEAVE_KEK_HEX": STRONG_TEST_KEK,
                "MINDWEAVE_JWT_SECRET": STRONG_TEST_JWT,
                "MINDWEAVE_EXPOSE_DEV_OTP_IN_RESPONSE": "true",
            },
            "MINDWEAVE_EXPOSE_DEV_OTP_IN_RESPONSE",
        ),
        (
            {
                "MINDWEAVE_ENVIRONMENT": "staging",
                "MINDWEAVE_APP_DATABASE_URL": PROD_APP_DB,
                "MINDWEAVE_SYSTEM_DATABASE_URL": PROD_SYS_DB,
                "MINDWEAVE_KEK_HEX": STRONG_TEST_KEK,
                "MINDWEAVE_JWT_SECRET": STRONG_TEST_JWT,
                "MINDWEAVE_ALLOW_DEV_MOCK_APPLE_AUTH": "true",
            },
            "MINDWEAVE_ALLOW_DEV_MOCK_APPLE_AUTH",
        ),
        (
            {
                "MINDWEAVE_ENVIRONMENT": "staging",
                "MINDWEAVE_APP_DATABASE_URL": PROD_APP_DB,
                "MINDWEAVE_SYSTEM_DATABASE_URL": PROD_SYS_DB,
                "MINDWEAVE_KEK_HEX": STRONG_TEST_KEK,
                "MINDWEAVE_JWT_SECRET": STRONG_TEST_JWT,
                "MINDWEAVE_CORS_ORIGINS": '["*"]',
            },
            "MINDWEAVE_CORS_ORIGINS",
        ),
        (
            {
                "MINDWEAVE_ENVIRONMENT": "staging",
                "MINDWEAVE_APP_DATABASE_URL": PROD_APP_DB,
                "MINDWEAVE_SYSTEM_DATABASE_URL": PROD_SYS_DB,
                "MINDWEAVE_KEK_HEX": STRONG_TEST_KEK,
                "MINDWEAVE_JWT_SECRET": STRONG_TEST_JWT,
                "MINDWEAVE_BLOB_STORAGE_DIR": VOLATILE_TMPFS_BLOB_DIR,
            },
            "tmpfs",
        ),
        (
            {
                "MINDWEAVE_ENVIRONMENT": "dev",
                "MINDWEAVE_APP_DATABASE_URL": PROD_APP_DB,
                "MINDWEAVE_SYSTEM_DATABASE_URL": PROD_SYS_DB,
                "MINDWEAVE_KEK_HEX": DEFAULT_DEV_KEK_HEX,
                "MINDWEAVE_JWT_SECRET": STRONG_TEST_JWT,
            },
            "DEFAULT_DEV_KEK_HEX",
        ),
    ],
)
def test_entrypoint_refuses_unsafe_production_config(
    extra_env: dict[str, str],
    expected_error_fragment: str,
) -> None:
    res = subprocess.run(
        [BASH_BIN, str(ENTRYPOINT_SCRIPT)],
        env=_minimal_env(extra_env),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0, (
        f"entrypoint.sh unexpectedly succeeded with env={extra_env!r}\nstdout={res.stdout}"
    )
    assert expected_error_fragment in res.stderr, (
        f"Expected {expected_error_fragment!r} in stderr, got:\n{res.stderr}"
    )


def test_entrypoint_prod_mode_uses_no_access_log_and_no_silent_ai_forging(
    tmp_path: Path,
) -> None:
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    capture_file = tmp_path / "uvicorn_capture.json"

    _write_executable(
        stub_bin / "uvicorn",
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        f"out = {str(capture_file)!r}\n"
        "with open(out, 'w', encoding='utf-8') as f:\n"
        "    json.dump({'argv': sys.argv[1:], 'env': dict(os.environ)}, f)\n",
    )

    with _disk_backed_dir() as blob_dir:
        env = _minimal_env(
            {
                "PATH": f"{stub_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "MINDWEAVE_ENVIRONMENT": "staging",
                "MINDWEAVE_APP_DATABASE_URL": PROD_APP_DB,
                "MINDWEAVE_SYSTEM_DATABASE_URL": PROD_SYS_DB,
                "MINDWEAVE_KEK_HEX": STRONG_TEST_KEK,
                "MINDWEAVE_JWT_SECRET": STRONG_TEST_JWT,
                "MINDWEAVE_CORS_ORIGINS": '["https://mindweave.example.com"]',
                "MINDWEAVE_BLOB_STORAGE_DIR": str(blob_dir),
                "MINDWEAVE_GEMINI_API_KEY": "test-key-must-not-forge-paid-tier",
                "PORT": "8088",
            }
        )
        res = subprocess.run(
            [BASH_BIN, str(ENTRYPOINT_SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"entrypoint.sh failed in valid prod mode:\n{res.stderr}"

    captured = json.loads(capture_file.read_text(encoding="utf-8"))
    assert "--no-access-log" in captured["argv"]
    assert "--port" in captured["argv"]
    assert "8088" in captured["argv"]
    assert captured["env"]["MINDWEAVE_EXPOSE_DEV_OTP_IN_RESPONSE"] == "false"
    assert captured["env"]["MINDWEAVE_ALLOW_DEV_MOCK_APPLE_AUTH"] == "false"
    assert captured["env"].get("MINDWEAVE_GEMINI_PAID_TIER_ACKNOWLEDGED") != "true"
    assert captured["env"].get("MINDWEAVE_AI_FALLBACK_PROVIDER") != "fake"


def test_entrypoint_ephemeral_demo_mode_warns_generates_secrets_and_traps_sigterm(
    tmp_path: Path,
) -> None:
    pg_bin = tmp_path / "pgbin"
    pg_bin.mkdir()
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    pg_log = tmp_path / "pg_events.log"
    uvicorn_ready = tmp_path / "uvicorn.ready"
    uvicorn_capture = tmp_path / "uvicorn_demo.json"

    _write_executable(pg_bin / "pg_isready", "#!/usr/bin/env bash\nexit 1\n")
    _write_executable(
        pg_bin / "initdb",
        "#!/usr/bin/env bash\n"
        "for ((i=1; i<=$#; i++)); do\n"
        '  if [[ "${!i}" == "-D" ]]; then next=$((i+1)); mkdir -p "${!next}"; echo 15 > "${!next}/PG_VERSION"; fi\n'
        "done\n"
        f'echo "initdb:$*" >> {str(pg_log)!r}\n',
    )
    _write_executable(pg_bin / "postgres", "#!/usr/bin/env bash\nexit 0\n")
    _write_executable(
        pg_bin / "pg_ctl",
        f'#!/usr/bin/env bash\necho "pg_ctl:$*" >> {str(pg_log)!r}\nexit 0\n',
    )
    _write_executable(stub_bin / "psql", "#!/usr/bin/env bash\ncat >/dev/null\nexit 0\n")
    _write_executable(
        stub_bin / "alembic",
        f'#!/usr/bin/env bash\necho "alembic:$*" >> {str(pg_log)!r}\nexit 0\n',
    )
    _write_executable(
        stub_bin / "uvicorn",
        "#!/usr/bin/env python3\n"
        "import json, os, signal, sys, time\n"
        f"with open({str(uvicorn_capture)!r}, 'w', encoding='utf-8') as f:\n"
        "    json.dump({'argv': sys.argv[1:], 'env': dict(os.environ)}, f)\n"
        f"open({str(uvicorn_ready)!r}, 'w').write('ready')\n"
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        "time.sleep(30)\n",
    )

    with _disk_backed_dir() as blob_dir:
        pgdata = tmp_path / "pgdata"
        env = _minimal_env(
            {
                "PATH": f"{stub_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "MINDWEAVE_ENVIRONMENT": "dev",
                "MINDWEAVE_ALLOW_EPHEMERAL_DEMO": "true",
                "MINDWEAVE_PG_BIN_DIR": str(pg_bin),
                "MINDWEAVE_LOCAL_PGDATA": str(pgdata),
                "MINDWEAVE_BLOB_STORAGE_DIR": str(blob_dir),
            }
        )
        proc = subprocess.Popen(
            [BASH_BIN, str(ENTRYPOINT_SCRIPT)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 10.0
            while not uvicorn_ready.exists() and time.monotonic() < deadline:
                assert proc.poll() is None, (
                    f"entrypoint exited early: {proc.stderr.read() if proc.stderr else ''}"
                )
                time.sleep(0.05)
            assert uvicorn_ready.exists(), "Demo mode uvicorn did not reach ready state"
            proc.send_signal(signal.SIGTERM)
            _stdout, stderr = proc.communicate(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    assert "EPHEMERAL DEMO MODE" in stderr
    events = pg_log.read_text(encoding="utf-8")
    assert "pg_ctl:" in events and "start" in events
    assert "-m fast" in events and "stop" in events, (
        f"Expected graceful pg_ctl stop on SIGTERM:\n{events}"
    )
    assert "alembic:upgrade head" in events

    captured = json.loads(uvicorn_capture.read_text(encoding="utf-8"))
    assert "--no-access-log" in captured["argv"]
    assert captured["env"]["MINDWEAVE_KEK_HEX"] != DEFAULT_DEV_KEK_HEX
    assert len(captured["env"]["MINDWEAVE_KEK_HEX"]) == 64
    assert captured["env"]["MINDWEAVE_JWT_SECRET"] != DEFAULT_DEV_JWT_SECRET
    assert len(captured["env"]["MINDWEAVE_JWT_SECRET"]) >= 32
    assert captured["env"]["MINDWEAVE_ALLOW_DEV_MOCK_APPLE_AUTH"] == "false"


# ---------------------------------------------------------------------------
# 3. deploy_cloudrun.sh fail-closed prod mode & demo opt-in (MW-001/002/003)
# ---------------------------------------------------------------------------


def test_deploy_script_uses_update_env_vars_and_never_set_env_vars() -> None:
    content = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    assert "--update-env-vars" in content
    assert "--set-env-vars" not in content
    assert "--set-secrets" in content
    assert "verify_live_openapi.sh" in content


@pytest.mark.parametrize(
    ("extra_env", "expected_error_fragment"),
    [
        ({}, "MINDWEAVE_APP_DATABASE_URL"),
        ({"DEPLOY_MODE": "invalid"}, "Unsupported DEPLOY_MODE"),
        ({"MINDWEAVE_ENVIRONMENT": "dev"}, "DEPLOY_MODE=prod forbids"),
        (
            {
                "MINDWEAVE_APP_DATABASE_URL": PROD_APP_DB,
                "MINDWEAVE_SYSTEM_DATABASE_URL": PROD_SYS_DB,
                "MINDWEAVE_KEK_HEX": DEFAULT_DEV_KEK_HEX,
                "MINDWEAVE_JWT_SECRET": STRONG_TEST_JWT,
                "CORS_ORIGINS": '["https://mindweave.example.com"]',
            },
            "DEFAULT_DEV_KEK_HEX",
        ),
        (
            {
                "MINDWEAVE_APP_DATABASE_URL": PROD_APP_DB,
                "MINDWEAVE_SYSTEM_DATABASE_URL": PROD_SYS_DB,
                "MINDWEAVE_KEK_HEX": STRONG_TEST_KEK,
                "MINDWEAVE_JWT_SECRET": DEFAULT_DEV_JWT_SECRET,
                "CORS_ORIGINS": '["https://mindweave.example.com"]',
            },
            "DEFAULT_DEV_JWT_SECRET",
        ),
        (
            {
                "MINDWEAVE_APP_DATABASE_URL": PROD_APP_DB,
                "MINDWEAVE_SYSTEM_DATABASE_URL": PROD_SYS_DB,
                "MINDWEAVE_KEK_HEX": STRONG_TEST_KEK,
                "MINDWEAVE_JWT_SECRET": STRONG_TEST_JWT,
            },
            "CORS_ORIGINS",
        ),
        (
            {
                "MINDWEAVE_APP_DATABASE_URL": PROD_APP_DB,
                "MINDWEAVE_SYSTEM_DATABASE_URL": PROD_SYS_DB,
                "MINDWEAVE_KEK_HEX": STRONG_TEST_KEK,
                "MINDWEAVE_JWT_SECRET": STRONG_TEST_JWT,
                "CORS_ORIGINS": '["*"]',
            },
            "wildcard",
        ),
        (
            {
                "MINDWEAVE_APP_DATABASE_URL": PROD_APP_DB,
                "MINDWEAVE_SYSTEM_DATABASE_URL": PROD_SYS_DB,
                "MINDWEAVE_KEK_HEX": STRONG_TEST_KEK,
                "MINDWEAVE_JWT_SECRET": STRONG_TEST_JWT,
                "CORS_ORIGINS": '["https://mindweave.example.com"]',
                "MINDWEAVE_EXPOSE_DEV_OTP_IN_RESPONSE": "true",
            },
            "MINDWEAVE_EXPOSE_DEV_OTP_IN_RESPONSE",
        ),
        (
            {
                "MINDWEAVE_APP_DATABASE_URL": PROD_APP_DB,
                "MINDWEAVE_SYSTEM_DATABASE_URL": PROD_SYS_DB,
                "MINDWEAVE_KEK_HEX": STRONG_TEST_KEK,
                "MINDWEAVE_JWT_SECRET": STRONG_TEST_JWT,
                "CORS_ORIGINS": '["https://mindweave.example.com"]',
                "MINDWEAVE_ALLOW_DEV_MOCK_APPLE_AUTH": "true",
            },
            "MINDWEAVE_ALLOW_DEV_MOCK_APPLE_AUTH",
        ),
        (
            {
                "MINDWEAVE_APP_DATABASE_URL": PROD_APP_DB,
                "MINDWEAVE_SYSTEM_DATABASE_URL": PROD_SYS_DB,
                "MINDWEAVE_KEK_HEX": STRONG_TEST_KEK,
                "MINDWEAVE_JWT_SECRET": STRONG_TEST_JWT,
                "CORS_ORIGINS": '["https://mindweave.example.com"]',
                "GEMINI_API_KEY": "plaintext-key-must-fail",
            },
            "Secret Manager",
        ),
        (
            {
                "MINDWEAVE_APP_DATABASE_URL": PROD_APP_DB,
                "MINDWEAVE_SYSTEM_DATABASE_URL": PROD_SYS_DB,
                "MINDWEAVE_KEK_HEX": STRONG_TEST_KEK,
                "MINDWEAVE_JWT_SECRET": STRONG_TEST_JWT,
                "CORS_ORIGINS": '["https://mindweave.example.com"]',
                "MINDWEAVE_BLOB_STORAGE_DIR": VOLATILE_TMPFS_BLOB_DIR,
            },
            "tmpfs",
        ),
        (
            {
                "DEPLOY_MODE": "demo",
                "MINDWEAVE_KEK_HEX": DEFAULT_DEV_KEK_HEX,
            },
            "DEFAULT_DEV_KEK_HEX",
        ),
    ],
)
def test_deploy_cloudrun_fails_closed_before_gcloud(
    extra_env: dict[str, str],
    expected_error_fragment: str,
) -> None:
    res = subprocess.run(
        [BASH_BIN, str(DEPLOY_SCRIPT)],
        env=_minimal_env(extra_env),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0, f"deploy_cloudrun.sh unexpectedly succeeded for {extra_env!r}"
    assert expected_error_fragment.lower() in res.stderr.lower(), (
        f"Expected {expected_error_fragment!r} in stderr, got:\n{res.stderr}"
    )


def _install_fake_gcloud(stub_bin: Path, log_file: Path, service_url: str) -> None:
    _write_executable(
        stub_bin / "gcloud",
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        f"with open({str(log_file)!r}, 'a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps(args) + '\\n')\n"
        "if args[:3] == ['run', 'services', 'describe']:\n"
        f"    print({service_url!r})\n"
        "elif args[:2] == ['config', 'get-value']:\n"
        "    print('mw-test-project')\n",
    )


def test_deploy_cloudrun_prod_uses_secrets_update_env_and_smoke_gate(tmp_path: Path) -> None:
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    gcloud_log = tmp_path / "gcloud_calls.jsonl"

    with _mock_mindweave_server() as mock_url:
        _install_fake_gcloud(stub_bin, gcloud_log, mock_url)
        cors = '["https://app.mindweave.cn","https://admin.mindweave.cn"]'
        env = _minimal_env(
            {
                "PATH": f"{stub_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "PROJECT_ID": "mw-prod-project",
                "MINDWEAVE_ENVIRONMENT": "prod_cn",
                "MINDWEAVE_APP_DATABASE_URL_SECRET": "mw-app-db:latest",
                "MINDWEAVE_SYSTEM_DATABASE_URL_SECRET": "mw-sys-db:latest",
                "MINDWEAVE_KEK_HEX_SECRET": "mw-kek:latest",
                "MINDWEAVE_JWT_SECRET_SECRET": "mw-jwt:latest",
                "MINDWEAVE_BLOB_STORAGE_BACKEND": "s3",
                "MINDWEAVE_S3_BUCKET": "mw-prod-blobs",
                "MINDWEAVE_S3_ENDPOINT_URL": "https://oss-cn-shanghai.aliyuncs.com",
                "MINDWEAVE_S3_ACCESS_KEY_ID_SECRET": "mw-s3-ak:latest",
                "MINDWEAVE_S3_SECRET_ACCESS_KEY_SECRET": "mw-s3-sk:latest",
                "CORS_ORIGINS": cors,
            }
        )
        res = subprocess.run(
            [BASH_BIN, str(DEPLOY_SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"Prod deploy failed:\nstdout={res.stdout}\nstderr={res.stderr}"

    calls = [json.loads(line) for line in gcloud_log.read_text(encoding="utf-8").splitlines()]
    deploy_calls = [c for c in calls if c[:2] == ["run", "deploy"]]
    assert len(deploy_calls) == 2, f"Expected API + dedicated worker deploy, got {deploy_calls}"
    deploy_call = deploy_calls[0]
    worker_call = deploy_calls[1]
    assert "--update-env-vars" in deploy_call
    assert "--set-env-vars" not in deploy_call
    assert "--set-secrets" in deploy_call
    assert "--timeout" in deploy_call

    env_arg = deploy_call[deploy_call.index("--update-env-vars") + 1]
    assert env_arg.startswith("^|^")
    assert "MINDWEAVE_ENVIRONMENT=prod_cn" in env_arg
    assert "MINDWEAVE_ALLOW_EPHEMERAL_DEMO=false" in env_arg
    assert "MINDWEAVE_EXPOSE_DEV_OTP_IN_RESPONSE=false" in env_arg
    assert "MINDWEAVE_ALLOW_DEV_MOCK_APPLE_AUTH=false" in env_arg
    assert "MINDWEAVE_BLOB_STORAGE_BACKEND=s3" in env_arg
    assert "MINDWEAVE_S3_BUCKET=mw-prod-blobs" in env_arg
    assert "MINDWEAVE_BLOB_STORAGE_DIR=/var/lib/mindweave/blobs" in env_arg
    assert f"MINDWEAVE_CORS_ORIGINS={cors}" in env_arg

    secrets_arg = deploy_call[deploy_call.index("--set-secrets") + 1]
    assert "MINDWEAVE_KEK_HEX=mw-kek:latest" in secrets_arg
    assert "MINDWEAVE_JWT_SECRET=mw-jwt:latest" in secrets_arg
    assert "MINDWEAVE_S3_ACCESS_KEY_ID=mw-s3-ak:latest" in secrets_arg
    assert "MINDWEAVE_S3_SECRET_ACCESS_KEY=mw-s3-sk:latest" in secrets_arg

    # Dedicated prod background worker runs python -m mindweave.workers with --no-allow-unauthenticated
    assert worker_call[2].endswith("-worker")
    assert "--no-allow-unauthenticated" in worker_call
    assert "--no-cpu-throttling" in worker_call
    assert "-m,mindweave.workers" in worker_call
    assert "All live alignment checks PASSED" in res.stdout


def test_deploy_cloudrun_demo_mode_generates_random_secrets_and_fails_on_drift(
    tmp_path: Path,
) -> None:
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    gcloud_log = tmp_path / "gcloud_demo.jsonl"

    # 1. Passing demo deploy with aligned mock server
    with _mock_mindweave_server() as mock_url:
        _install_fake_gcloud(stub_bin, gcloud_log, mock_url)
        env = _minimal_env(
            {
                "PATH": f"{stub_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "PROJECT_ID": "mw-demo-project",
                "DEPLOY_MODE": "demo",
            }
        )
        res = subprocess.run(
            [BASH_BIN, str(DEPLOY_SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"Demo deploy failed:\nstdout={res.stdout}\nstderr={res.stderr}"

    assert "EPHEMERAL STAGING / DEMO" in res.stderr
    calls = [json.loads(line) for line in gcloud_log.read_text(encoding="utf-8").splitlines()]
    deploy_call = next(c for c in calls if c[:2] == ["run", "deploy"])
    env_arg = deploy_call[deploy_call.index("--update-env-vars") + 1]
    assert "MINDWEAVE_ALLOW_EPHEMERAL_DEMO=true" in env_arg
    assert "MINDWEAVE_ALLOW_DEV_MOCK_APPLE_AUTH=false" in env_arg
    assert "MINDWEAVE_BLOB_STORAGE_DIR=/var/lib/mindweave/blobs" in env_arg
    assert DEFAULT_DEV_KEK_HEX not in env_arg
    assert DEFAULT_DEV_JWT_SECRET not in env_arg

    # 2. Post-deploy smoke gate MUST abort deploy when deployed server serves drifted legacy HTML
    gcloud_log.unlink()
    legacy_html = (
        '<html data-journal-edition="cotton"><script src="./scripts/main.js"></script></html>'
    )
    with _mock_mindweave_server(root_html=legacy_html) as drifted_url:
        _install_fake_gcloud(stub_bin, gcloud_log, drifted_url)
        res_drift = subprocess.run(
            [BASH_BIN, str(DEPLOY_SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
    assert res_drift.returncode != 0, "Deploy must fail when verify_live_openapi.sh detects drift"


# ---------------------------------------------------------------------------
# 4. verify_live_openapi.sh drift detection (MW-001)
# ---------------------------------------------------------------------------


def test_verify_live_openapi_passes_on_aligned_v16_server() -> None:
    with _mock_mindweave_server() as mock_url:
        res = subprocess.run(
            [BASH_BIN, str(VERIFY_SCRIPT), mock_url],
            env=_minimal_env(),
            capture_output=True,
            text=True,
            check=False,
        )
    assert res.returncode == 0, f"Expected pass, got:\nstdout={res.stdout}\nstderr={res.stderr}"
    assert "All live alignment checks PASSED" in res.stdout


def test_verify_live_openapi_detects_legacy_html_drift() -> None:
    legacy_html = (
        '<html data-journal-edition="cotton"><script src="./scripts/main.js"></script></html>'
    )
    with _mock_mindweave_server(root_html=legacy_html) as mock_url:
        res = subprocess.run(
            [BASH_BIN, str(VERIFY_SCRIPT), mock_url],
            env=_minimal_env(),
            capture_output=True,
            text=True,
            check=False,
        )
    assert res.returncode != 0
    assert "drifted" in res.stderr.lower() or "missing v16 lumina" in res.stderr.lower()


@pytest.mark.parametrize(
    "mutator",
    [
        lambda spec: spec["paths"].pop("/v1/persons/{person_id}/background:from-material"),
        lambda spec: spec["components"]["schemas"]["MaterialPatchRequest"]["properties"].pop(
            "isFavorite"
        ),
        lambda spec: spec["components"]["schemas"]["MaterialPatchRequest"]["properties"].pop(
            "cardMeta"
        ),
        lambda spec: spec["components"]["schemas"]["Edition"]["enum"].remove("lumina"),
        lambda spec: spec["paths"]["/v1/captures"].__setitem__("get", {"responses": {"200": {}}}),
    ],
    ids=[
        "missing_background_from_material",
        "missing_isFavorite",
        "missing_cardMeta",
        "missing_lumina_edition",
        "extra_stale_get_captures_route",
    ],
)
def test_verify_live_openapi_detects_openapi_contract_drift(mutator: Any) -> None:
    drifted = copy.deepcopy(json.loads(REPO_OPENAPI_PATH.read_text(encoding="utf-8")))
    mutator(drifted)
    with _mock_mindweave_server(openapi_spec=drifted) as mock_url:
        res = subprocess.run(
            [BASH_BIN, str(VERIFY_SCRIPT), mock_url],
            env=_minimal_env(),
            capture_output=True,
            text=True,
            check=False,
        )
    assert res.returncode != 0, f"Expected drift failure, got stdout:\n{res.stdout}"
    assert "drifted" in res.stderr.lower()


def test_verify_live_openapi_handles_hardened_prod_404_openapi_fallback() -> None:
    # Hardened prod with /openapi.json disabled (404), but v16 route returns 401 -> PASS
    with _mock_mindweave_server(openapi_status=404, bg_post_status=401) as ok_url:
        res_ok = subprocess.run(
            [BASH_BIN, str(VERIFY_SCRIPT), ok_url],
            env=_minimal_env(),
            capture_output=True,
            text=True,
            check=False,
        )
    assert res_ok.returncode == 0, f"Hardened prod fallback should pass:\n{res_ok.stderr}"

    # Hardened prod with /openapi.json disabled (404) AND missing v16 route (404) -> FAIL
    with _mock_mindweave_server(openapi_status=404, bg_post_status=404) as stale_url:
        res_fail = subprocess.run(
            [BASH_BIN, str(VERIFY_SCRIPT), stale_url],
            env=_minimal_env(),
            capture_output=True,
            text=True,
            check=False,
        )
    assert res_fail.returncode != 0
    assert "background:from-material" in res_fail.stderr


@pytest.mark.parametrize(
    ("secret_env", "expected_fragment"),
    [
        ({"MINDWEAVE_KEK_HEX": DEFAULT_DEV_KEK_HEX}, "DEFAULT_DEV_KEK_HEX"),
        ({"MINDWEAVE_JWT_SECRET": DEFAULT_DEV_JWT_SECRET}, "DEFAULT_DEV_JWT_SECRET"),
    ],
    ids=["demo_rejects_default_kek", "demo_rejects_default_jwt"],
)
def test_entrypoint_demo_mode_rejects_repo_default_secrets(
    tmp_path: Path,
    secret_env: dict[str, str],
    expected_fragment: str,
) -> None:
    pg_bin = tmp_path / "pgbin"
    pg_bin.mkdir()
    for tool in ("initdb", "postgres", "pg_ctl", "pg_isready"):
        _write_executable(pg_bin / tool, "#!/usr/bin/env bash\nexit 0\n")

    with _disk_backed_dir() as blob_dir:
        env = _minimal_env(
            {
                "MINDWEAVE_ENVIRONMENT": "dev",
                "MINDWEAVE_ALLOW_EPHEMERAL_DEMO": "true",
                "MINDWEAVE_PG_BIN_DIR": str(pg_bin),
                "MINDWEAVE_BLOB_STORAGE_DIR": str(blob_dir),
                **secret_env,
            }
        )
        res = subprocess.run(
            [BASH_BIN, str(ENTRYPOINT_SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
    assert res.returncode != 0
    assert expected_fragment in res.stderr


def test_verify_live_openapi_accepts_gfe_healthz_404_only_when_readyz_is_200() -> None:
    gfe_404_html = (
        b"<!DOCTYPE html><html lang=en><title>Error 404 (Not Found)!!1</title>"
        b"<p><b>404.</b> That's an error. The requested URL <code>/healthz</code> "
        b"was not found on this server. Google.</p></html>"
    )
    # 1. /readyz=200 + Google GFE HTML 404 on /healthz -> PASS
    with _mock_mindweave_server(
        healthz_status=404,
        healthz_body=gfe_404_html,
        healthz_content_type="text/html; charset=utf-8",
        readyz_status=200,
    ) as gfe_url:
        res_ok = subprocess.run(
            [BASH_BIN, str(VERIFY_SCRIPT), gfe_url],
            env=_minimal_env(),
            capture_output=True,
            text=True,
            check=False,
        )
    assert res_ok.returncode == 0, (
        f"GFE /healthz 404 should pass:\n{res_ok.stdout}\n{res_ok.stderr}"
    )
    assert "Google Cloud Run GFE reserved path" in res_ok.stdout

    # 2. /readyz=200 + non-GFE JSON 404 on /healthz -> FAIL
    with _mock_mindweave_server(
        healthz_status=404,
        healthz_body=b'{"detail":"Not Found"}',
        healthz_content_type="application/json",
        readyz_status=200,
    ) as non_gfe_url:
        res_non_gfe = subprocess.run(
            [BASH_BIN, str(VERIFY_SCRIPT), non_gfe_url],
            env=_minimal_env(),
            capture_output=True,
            text=True,
            check=False,
        )
    assert res_non_gfe.returncode != 0

    # 3. /readyz=503 + GFE HTML 404 on /healthz -> FAIL
    with _mock_mindweave_server(
        healthz_status=404,
        healthz_body=gfe_404_html,
        healthz_content_type="text/html; charset=utf-8",
        readyz_status=503,
    ) as unready_url:
        res_unready = subprocess.run(
            [BASH_BIN, str(VERIFY_SCRIPT), unready_url],
            env=_minimal_env(),
            capture_output=True,
            text=True,
            check=False,
        )
    assert res_unready.returncode != 0

    # 4. /readyz=200 + HTTP 500 on /healthz -> FAIL
    with _mock_mindweave_server(healthz_status=500, readyz_status=200) as err_url:
        res_500 = subprocess.run(
            [BASH_BIN, str(VERIFY_SCRIPT), err_url],
            env=_minimal_env(),
            capture_output=True,
            text=True,
            check=False,
        )
    assert res_500.returncode != 0


def test_deploy_cloudrun_forwards_validated_vars_and_rejects_plaintext_s3_secret(
    tmp_path: Path,
) -> None:
    # 1. Plaintext MINDWEAVE_S3_SECRET_ACCESS_KEY CLI injection fails closed in prod
    bad_env = _minimal_env(
        {
            "MINDWEAVE_ENVIRONMENT": "prod",
            "MINDWEAVE_APP_DATABASE_URL_SECRET": "app-db:latest",
            "MINDWEAVE_SYSTEM_DATABASE_URL_SECRET": "sys-db:latest",
            "MINDWEAVE_KEK_HEX_SECRET": "kek:latest",
            "MINDWEAVE_JWT_SECRET_SECRET": "jwt:latest",
            "CORS_ORIGINS": '["https://app.mindweave.example"]',
            "MINDWEAVE_STORAGE_BACKEND": "s3",
            "MINDWEAVE_S3_BUCKET": "mw-prod-blobs",
            "MINDWEAVE_S3_ENDPOINT": "https://oss-cn-shanghai.aliyuncs.com",
            "MINDWEAVE_S3_ACCESS_KEY_ID": "ak-public",
            "MINDWEAVE_S3_SECRET_ACCESS_KEY": "plaintext-s3-secret-must-fail",
        }
    )
    res_bad = subprocess.run(
        [BASH_BIN, str(DEPLOY_SCRIPT)],
        env=bad_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_bad.returncode != 0
    assert "MINDWEAVE_S3_SECRET_ACCESS_KEY" in res_bad.stderr

    # 2. Valid prod config forwards Gemini ack, S3 alias/style/prefix, KEK, LoRA, APNs/VAPID & worker --port
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    gcloud_log = tmp_path / "gcloud_forward.jsonl"
    with _mock_mindweave_server() as mock_url:
        _install_fake_gcloud(stub_bin, gcloud_log, mock_url)
        ok_env = _minimal_env(
            {
                "PATH": f"{stub_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "PROJECT_ID": "mw-prod-project",
                "MINDWEAVE_ENVIRONMENT": "prod",
                "MINDWEAVE_APP_DATABASE_URL_SECRET": "app-db:latest",
                "MINDWEAVE_SYSTEM_DATABASE_URL_SECRET": "sys-db:latest",
                "MINDWEAVE_KEK_HEX_SECRET": "kek:latest",
                "MINDWEAVE_KEK_KEYRING_SECRET": "kek-ring:latest",
                "MINDWEAVE_KEK_ID": "kek-prod-v2",
                "MINDWEAVE_JWT_SECRET_SECRET": "jwt:latest",
                "MINDWEAVE_STORAGE_BACKEND": "s3",
                "MINDWEAVE_S3_BUCKET": "mw-prod-blobs",
                "MINDWEAVE_S3_ENDPOINT": "https://oss-cn-shanghai.aliyuncs.com",
                "MINDWEAVE_S3_REGION": "cn-shanghai",
                "MINDWEAVE_S3_KEY_PREFIX": "mw-v2",
                "MINDWEAVE_S3_ADDRESSING_STYLE": "virtual",
                "MINDWEAVE_S3_ACCESS_KEY_ID_SECRET": "s3-ak:latest",
                "MINDWEAVE_S3_SECRET_ACCESS_KEY_SECRET": "s3-sk:latest",
                "MINDWEAVE_S3_SESSION_TOKEN_SECRET": "s3-sts:latest",
                "MINDWEAVE_GEMINI_PAID_TIER_ACKNOWLEDGED": "true",
                "MINDWEAVE_LORA_BASE_URL": "https://lora.internal.example/v1",
                "MINDWEAVE_LORA_EXTRACT_BASE_URL": "https://lora-ext.internal.example/v1",
                "MINDWEAVE_LORA_API_KEY_SECRET": "lora-key:latest",
                "MINDWEAVE_APNS_KEY_ID": "KEY1234567",
                "MINDWEAVE_APNS_TEAM_ID": "TEAM123456",
                "MINDWEAVE_APNS_BUNDLE_ID": "app.mindweave.ios",
                "MINDWEAVE_APNS_USE_SANDBOX": "false",
                "MINDWEAVE_WEB_PUSH_VAPID_PUBLIC_KEY": "BPubKeyProd",
                "MINDWEAVE_WEB_PUSH_VAPID_SUBJECT": "mailto:push@mindweave.app",
                "CORS_ORIGINS": '["https://app.mindweave.example"]',
            }
        )
        res_ok = subprocess.run(
            [BASH_BIN, str(DEPLOY_SCRIPT)],
            env=ok_env,
            capture_output=True,
            text=True,
            check=False,
        )
    assert res_ok.returncode == 0, (
        f"Prod forward failed:\nstdout={res_ok.stdout}\nstderr={res_ok.stderr}"
    )
    calls = [json.loads(line) for line in gcloud_log.read_text(encoding="utf-8").splitlines()]
    deploy_calls = [c for c in calls if c[:2] == ["run", "deploy"]]
    assert len(deploy_calls) == 2
    api_env = deploy_calls[0][deploy_calls[0].index("--update-env-vars") + 1]
    api_secrets = deploy_calls[0][deploy_calls[0].index("--set-secrets") + 1]
    for expected in (
        "MINDWEAVE_GEMINI_PAID_TIER_ACKNOWLEDGED=true",
        "MINDWEAVE_STORAGE_BACKEND=s3",
        "MINDWEAVE_BLOB_STORAGE_BACKEND=s3",
        "MINDWEAVE_S3_ENDPOINT_URL=https://oss-cn-shanghai.aliyuncs.com",
        "MINDWEAVE_S3_KEY_PREFIX=mw-v2",
        "MINDWEAVE_S3_ADDRESSING_STYLE=virtual",
        "MINDWEAVE_KEK_ID=kek-prod-v2",
        "MINDWEAVE_LORA_BASE_URL=https://lora.internal.example/v1",
        "MINDWEAVE_LORA_EXTRACT_BASE_URL=https://lora-ext.internal.example/v1",
        "MINDWEAVE_APNS_KEY_ID=KEY1234567",
        "MINDWEAVE_APNS_TEAM_ID=TEAM123456",
        "MINDWEAVE_APNS_BUNDLE_ID=app.mindweave.ios",
        "MINDWEAVE_APNS_USE_SANDBOX=false",
        "MINDWEAVE_WEB_PUSH_VAPID_PUBLIC_KEY=BPubKeyProd",
        "MINDWEAVE_WEB_PUSH_VAPID_SUBJECT=mailto:push@mindweave.app",
    ):
        assert expected in api_env, f"Missing {expected!r} in {api_env!r}"
    for expected_secret in (
        "MINDWEAVE_KEK_KEYRING=kek-ring:latest",
        "MINDWEAVE_LORA_API_KEY=lora-key:latest",
        "MINDWEAVE_S3_SESSION_TOKEN=s3-sts:latest",
    ):
        assert expected_secret in api_secrets

    worker_call = deploy_calls[1]
    assert "--port" in worker_call
    assert worker_call[worker_call.index("--port") + 1] == "8080"


def test_entrypoint_advisory_lock_uses_statement_cache_zero_lock_timeout_and_scheme_norm() -> None:
    content = ENTRYPOINT_SCRIPT.read_text(encoding="utf-8")
    assert "statement_cache_size=0" in content
    assert "SET lock_timeout = '30s'" in content
    assert "postgresql+psycopg://" in content
    assert "postgresql+psycopg2://" in content
    assert "postgresql+asyncpg://" in content
