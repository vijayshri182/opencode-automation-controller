"""Tests for PUBLIC_READ_ONLY MCP mode (isolated, no execution components)."""

import json
import logging
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from opencode_bridge.mcp_server import (
    MCPServer,
    MCPServerHTTP,
    PUBLIC_TOOL_DEFINITIONS,
    TOOL_DEFINITIONS,
)
from opencode_bridge.public_mcp_cli import build_public_server, PUBLIC_ALLOWED_TOOLS


TOKEN = "public-test-token-123"
SECRET = "super-secret-token-value"


def make_public_mcp(token=TOKEN, rate_limit_requests=60, rate_limit_window_seconds=60.0):
    mcp = MCPServer(
        orchestrator=None,
        token_provider=lambda: token,
        allowed_tool_names=set(PUBLIC_ALLOWED_TOOLS),
        public_mode=True,
    )
    http = MCPServerHTTP(
        mcp,
        host="127.0.0.1",
        port=0,
        rate_limit_requests=rate_limit_requests,
        rate_limit_window_seconds=rate_limit_window_seconds,
    )
    return mcp, http


def start_server(http):
    server = http.create_http_server()
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server


def post_json(server, payload, token=None, path="/mcp"):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}{path}", data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    if token is not None:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8")
        try:
            return e.code, json.loads(body)
        except Exception:
            return e.code, {"raw": body}


def get_json(server, path="/health", token=None):
    req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}{path}", method="GET")
    if token is not None:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8")
        try:
            return e.code, json.loads(body)
        except Exception:
            return e.code, {"raw": body}


def rpc(tool_name, arguments=None, req_id=1):
    return {
        "jsonrpc": "2.0",
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments or {}},
        "id": req_id,
    }


# --- construction / mode safety -----------------------------------------

def test_public_mode_rejects_non_loopback():
    mcp = MCPServer(orchestrator=None, token_provider=lambda: TOKEN,
                    allowed_tool_names=set(PUBLIC_ALLOWED_TOOLS), public_mode=True)
    with pytest.raises(Exception):
        MCPServerHTTP(mcp, host="0.0.0.0", port=0)
    with pytest.raises(Exception):
        MCPServerHTTP(mcp, host="192.168.0.10", port=0)


def test_public_mode_requires_token_fail_closed():
    with pytest.raises(ValueError):
        build_public_server(host="127.0.0.1", port=0, token="")


def test_public_mode_rejects_execution_components():
    with pytest.raises(ValueError):
        MCPServer(orchestrator=object(), token_provider=lambda: TOKEN,
                  allowed_tool_names=set(PUBLIC_ALLOWED_TOOLS), public_mode=True)
    with pytest.raises(ValueError):
        MCPServer(orchestrator=None, token_provider=lambda: TOKEN, project_registry=object(),
                  allowed_tool_names=set(PUBLIC_ALLOWED_TOOLS), public_mode=True)
    with pytest.raises(ValueError):
        MCPServer(orchestrator=None, token_provider=lambda: TOKEN, project_reader=object(),
                  allowed_tool_names=set(PUBLIC_ALLOWED_TOOLS), public_mode=True)
    with pytest.raises(ValueError):
        MCPServer(orchestrator=None, token_provider=lambda: TOKEN, observer=object(),
                  allowed_tool_names=set(PUBLIC_ALLOWED_TOOLS), public_mode=True)
    with pytest.raises(ValueError):
        MCPServer(orchestrator=None, token_provider=lambda: TOKEN, research_executor=object(),
                  allowed_tool_names=set(PUBLIC_ALLOWED_TOOLS), public_mode=True)


def test_public_mode_rejects_non_public_allowlist():
    with pytest.raises(ValueError):
        MCPServer(orchestrator=None, token_provider=lambda: TOKEN,
                  allowed_tool_names={"public_health", "submit_chatgpt_task"}, public_mode=True)


# --- auth ----------------------------------------------------------------

def test_missing_auth_rejected():
    _, http = make_public_mcp()
    server = start_server(http)
    try:
        status, body = post_json(server, {"jsonrpc": "2.0", "method": "tools/list", "id": 1}, token=None)
        assert status == 401
        assert body["error"] == "unauthorized"
    finally:
        server.shutdown(); server.server_close()


def test_invalid_auth_rejected():
    _, http = make_public_mcp()
    server = start_server(http)
    try:
        status, body = post_json(server, {"jsonrpc": "2.0", "method": "tools/list", "id": 1}, token="wrong")
        assert status == 401
        assert body["error"] == "unauthorized"
    finally:
        server.shutdown(); server.server_close()


def test_health_requires_auth_in_public_mode():
    _, http = make_public_mcp()
    server = start_server(http)
    try:
        status, body = get_json(server, "/health", token=None)
        assert status == 401
        status2, body2 = get_json(server, "/health", token="wrong")
        assert status2 == 401
        status3, body3 = get_json(server, "/health", token=TOKEN)
        assert status3 == 200
        assert body3["ok"] is True
        assert body3["mode"] == "public_read_only"
    finally:
        server.shutdown(); server.server_close()


# --- tool listing / allowlist -------------------------------------------

def test_tools_list_exposes_exactly_two_public_tools():
    _, http = make_public_mcp()
    server = start_server(http)
    try:
        status, body = post_json(server, {"jsonrpc": "2.0", "method": "tools/list", "id": 1}, token=TOKEN)
        assert status == 200
        names = [t["name"] for t in body["result"]["tools"]]
        assert names == ["public_health", "public_echo_message"]
    finally:
        server.shutdown(); server.server_close()


@pytest.mark.parametrize("tool_name", [t["name"] for t in TOOL_DEFINITIONS])
def test_existing_mutating_or_sensitive_tools_denied(tool_name):
    _, http = make_public_mcp()
    server = start_server(http)
    try:
        status, body = post_json(server, rpc(tool_name, {}, req_id=99), token=TOKEN)
        assert status == 200
        result = json.loads(body["result"]["content"][0]["text"])
        assert result["ok"] is False
        assert result["reason"] == "tool_not_allowed"
        assert body["result"]["isError"] is True
    finally:
        server.shutdown(); server.server_close()


def test_unknown_tool_denied():
    _, http = make_public_mcp()
    server = start_server(http)
    try:
        status, body = post_json(server, rpc("totally_unknown_tool", {}, req_id=100), token=TOKEN)
        result = json.loads(body["result"]["content"][0]["text"])
        assert result["reason"] == "tool_not_allowed"
    finally:
        server.shutdown(); server.server_close()


# --- invalid requests ----------------------------------------------------

def test_invalid_jsonrpc_rejected():
    mcp, _ = make_public_mcp()
    resp = mcp.handle_rpc("nope", {}, 1)
    assert resp["error"]["code"] == -32601


def test_invalid_params_rejected():
    mcp, _ = make_public_mcp()
    resp = mcp.handle_rpc("tools/call", "not-an-object", 2)
    assert resp["error"]["code"] == -32602


def test_invalid_json_body_rejected():
    _, http = make_public_mcp()
    server = start_server(http)
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/mcp",
            data=b"{not json",
            method="POST",
        )
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", f"Bearer {TOKEN}")
        try:
            urllib.request.urlopen(req, timeout=5)
            assert False, "expected 400"
        except urllib.error.HTTPError as e:
            assert e.code == 400
            body = json.loads(e.read().decode("utf-8"))
            assert body["error"] == "invalid_json"
    finally:
        server.shutdown(); server.server_close()


# --- oversized body / rate limiting -------------------------------------

def test_oversized_body_rejected():
    _, http = make_public_mcp()
    server = start_server(http)
    try:
        huge = json.dumps({"jsonrpc": "2.0", "method": "tools/list", "id": 1, "pad": "x" * 70000}).encode("utf-8")
        req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/mcp", data=huge, method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", f"Bearer {TOKEN}")
        try:
            urllib.request.urlopen(req, timeout=5)
            assert False, "expected 413"
        except urllib.error.HTTPError as e:
            assert e.code == 413
    finally:
        server.shutdown(); server.server_close()


def test_rate_limiting_works():
    _, http = make_public_mcp(rate_limit_requests=3, rate_limit_window_seconds=60.0)
    server = start_server(http)
    try:
        for i in range(3):
            status, _ = post_json(server, {"jsonrpc": "2.0", "method": "tools/list", "id": i}, token=TOKEN)
            assert status == 200
        status, body = post_json(server, {"jsonrpc": "2.0", "method": "tools/list", "id": 99}, token=TOKEN)
        assert status == 429
        assert body["error"] == "rate_limited"
    finally:
        server.shutdown(); server.server_close()


# --- public tools --------------------------------------------------------

def test_public_health_returns_minimal_static_info():
    _, http = make_public_mcp()
    server = start_server(http)
    try:
        status, body = post_json(server, rpc("public_health", {}, req_id=10), token=TOKEN)
        assert status == 200
        result = json.loads(body["result"]["content"][0]["text"])
        assert result == {"ok": True, "mode": "public_read_only", "service": "opencode-controller-public", "mcp": True}
    finally:
        server.shutdown(); server.server_close()


def test_public_echo_message_happy_path():
    _, http = make_public_mcp()
    server = start_server(http)
    try:
        status, body = post_json(server, rpc("public_echo_message", {
            "message": "hello canary",
            "nonce": "n-123",
            "channel": "chatgpt_mcp_canary",
        }, req_id=11), token=TOKEN)
        result = json.loads(body["result"]["content"][0]["text"])
        assert result["ok"] is True
        assert result["ack"] is True
        assert result["nonce"] == "n-123"
        assert result["channel"] == "chatgpt_mcp_canary"
        assert result["received_chars"] == len("hello canary")
        assert result["mode"] == "public_read_only"
    finally:
        server.shutdown(); server.server_close()


@pytest.mark.parametrize("args,err", [
    ({"nonce": "n", "channel": "chatgpt_mcp_canary"}, "missing_required_fields"),
    ({"message": "hi", "channel": "chatgpt_mcp_canary"}, "missing_required_fields"),
    ({"message": "hi", "nonce": "n"}, "missing_required_fields"),
    ({"message": "hi", "nonce": "n", "channel": "wrong"}, "invalid_channel"),
    ({"message": "", "nonce": "n", "channel": "chatgpt_mcp_canary"}, "invalid_message"),
    ({"message": "x" * 257, "nonce": "n", "channel": "chatgpt_mcp_canary"}, "invalid_message"),
    ({"message": "hi", "nonce": "n" * 65, "channel": "chatgpt_mcp_canary"}, "invalid_nonce"),
    ({"message": "hi", "nonce": "n", "channel": "chatgpt_mcp_canary", "extra": "x"}, "unknown_fields"),
    ({"message": 1, "nonce": "n", "channel": "chatgpt_mcp_canary"}, "invalid_message"),
])
def test_public_echo_message_rejects_invalid_input(args, err):
    mcp, _ = make_public_mcp()
    resp = mcp.handle_rpc("tools/call", {"name": "public_echo_message", "arguments": args}, 50)
    result = json.loads(resp["result"]["content"][0]["text"])
    assert result["ok"] is False
    assert result["reason"] == "invalid_arguments"
    assert err in result["errors"]


def test_public_health_rejects_arguments():
    mcp, _ = make_public_mcp()
    resp = mcp.handle_rpc("tools/call", {"name": "public_health", "arguments": {"x": 1}}, 51)
    result = json.loads(resp["result"]["content"][0]["text"])
    assert result["ok"] is False
    assert result["reason"] == "invalid_arguments"


# --- no side effects / no execution components --------------------------

def test_public_mode_has_no_execution_components():
    mcp, _ = make_public_mcp()
    assert mcp.orchestrator is None
    assert mcp.project_registry is None
    assert mcp.project_reader is None
    assert mcp.observer is None
    assert mcp.research_executor is None
    assert mcp.public_mode is True
    assert mcp.allowed_tool_names == {"public_health", "public_echo_message"}


def test_echo_call_produces_no_files_or_db(tmp_path, monkeypatch):
    # Ensure no DB/executor/observer classes are touched by guarding common constructors.
    import opencode_bridge.db as dbmod
    import opencode_bridge.research_executor as rexmod

    def boom(*a, **k):
        raise AssertionError("execution/persistence component should not be constructed")

    monkeypatch.setattr(dbmod, "BridgeDB", boom)
    monkeypatch.setattr(rexmod, "ResearchExecutor", boom)

    _, http = make_public_mcp()
    server = start_server(http)
    try:
        status, body = post_json(server, rpc("public_echo_message", {
            "message": "hello", "nonce": "n1", "channel": "chatgpt_mcp_canary"
        }, req_id=60), token=TOKEN)
        assert status == 200
        result = json.loads(body["result"]["content"][0]["text"])
        assert result["ok"] is True
        # no files created in tmp_path
        assert list(tmp_path.iterdir()) == []
    finally:
        server.shutdown(); server.server_close()


# --- logging / error safety ---------------------------------------------

def test_logs_and_errors_do_not_expose_token_or_body(caplog):
    _, http = make_public_mcp()
    server = start_server(http)
    try:
        with caplog.at_level(logging.INFO, logger="opencode_bridge.mcp_server"):
            status, body = post_json(server, rpc("public_health", {}, req_id=70), token=TOKEN)
            assert status == 200
            # also trigger denied + invalid auth
            post_json(server, rpc("submit_chatgpt_task", {"message_content": "secret-body"}, req_id=71), token=TOKEN)
            post_json(server, rpc("public_health", {}, req_id=72), token="wrong-token")

        all_logs = "\n".join(r.getMessage() for r in caplog.records)
        assert TOKEN not in all_logs
        assert "wrong-token" not in all_logs
        assert "secret-body" not in all_logs
        assert "Authorization" not in all_logs
    finally:
        server.shutdown(); server.server_close()


# --- coexistence / local mode unchanged ---------------------------------

def test_public_instance_can_coexist_on_separate_port():
    _, http = make_public_mcp()
    server = start_server(http)
    try:
        assert server.server_port != 8799
        status, body = post_json(server, {"jsonrpc": "2.0", "method": "tools/list", "id": 1}, token=TOKEN)
        assert status == 200
    finally:
        server.shutdown(); server.server_close()


def test_existing_local_mode_tools_list_unchanged():
    # Local/default mode (no allowlist, not public) still exposes full tool registry.
    mcp = MCPServer(orchestrator=None, token_provider=lambda: TOKEN)
    resp = mcp.handle_rpc("tools/list", {}, 1)
    names = [t["name"] for t in resp["result"]["tools"]]
    assert "submit_chatgpt_task" in names
    assert "approve_chatgpt_task" in names
    assert "public_health" not in names
    assert "public_echo_message" not in names


def test_existing_local_mode_auth_and_health_behavior_unchanged():
    # Existing local mode should keep unauthenticated /health and auth-protected /mcp.
    mcp = MCPServer(orchestrator=None, token_provider=lambda: TOKEN)
    http = MCPServerHTTP(mcp, host="127.0.0.1", port=0)
    server = start_server(http)
    try:
        status, body = get_json(server, "/health", token=None)
        assert status == 200
        assert body == {"ok": True, "service": "mcp_server"}
        status2, _ = post_json(server, {"jsonrpc": "2.0", "method": "tools/list", "id": 1}, token=None)
        assert status2 == 401
        status3, body3 = post_json(server, {"jsonrpc": "2.0", "method": "tools/list", "id": 1}, token=TOKEN)
        assert status3 == 200
    finally:
        server.shutdown(); server.server_close()

# --- dotenv isolation regression ----------------------------------------

import os
import subprocess


def _run_py(code: str, env: dict, cwd: str) -> subprocess.CompletedProcess:
    e = os.environ.copy()
    e.update(env)
    return subprocess.run([sys.executable, "-c", code], cwd=cwd, env=e, capture_output=True, text=True, timeout=30)


def test_public_entrypoint_forces_dotenv_skip_when_preexisting_false(tmp_path):
    # Simulate caller environment that tries to disable skip.
    src = Path(__file__).resolve().parent.parent / "src"
    code = (
        "import os,sys;"
        f"sys.path.insert(0, r'{src}');"
        "import opencode_bridge.public_mcp_cli as m;"
        "print(os.environ.get('OPENCODE_SKIP_DOTENV'))"
    )
    r = _run_py(code, {"OPENCODE_SKIP_DOTENV": "0"}, cwd=str(tmp_path))
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "1"


def test_public_entrypoint_sets_dotenv_skip_when_unset(tmp_path):
    src = Path(__file__).resolve().parent.parent / "src"
    code = (
        "import os,sys;"
        "os.environ.pop('OPENCODE_SKIP_DOTENV', None);"
        f"sys.path.insert(0, r'{src}');"
        "import opencode_bridge.public_mcp_cli as m;"
        "print(os.environ.get('OPENCODE_SKIP_DOTENV'))"
    )
    # Pass empty value then pop in subprocess to simulate unset.
    r = _run_py(code, {"OPENCODE_SKIP_DOTENV": ""}, cwd=str(tmp_path))
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "1"


def test_public_mode_does_not_import_dotenv_sentinel(tmp_path):
    # Build an isolated fake package layout so config.py resolves .env to tmp_path/.env.
    # The .env contains only a harmless sentinel key (no real secrets).
    pkg = tmp_path / "pkg" / "opencode_bridge"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    real_config = Path(__file__).resolve().parent.parent / "src" / "opencode_bridge" / "config.py"
    (pkg / "config.py").write_text(real_config.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / ".env").write_text("PUBLIC_MODE_SENTINEL=loaded\n", encoding="utf-8")

    code = (
        "import os,sys;"
        "os.environ['OPENCODE_SKIP_DOTENV']='1';"
        "os.environ.pop('PUBLIC_MODE_SENTINEL', None);"
        f"sys.path.insert(0, r'{tmp_path / 'pkg'}');"
        "import opencode_bridge.config as c;"
        "print(os.environ.get('PUBLIC_MODE_SENTINEL'))"
    )
    r = _run_py(code, {}, cwd=str(tmp_path))
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "None"


def test_local_mode_dotenv_behavior_unchanged_loads_when_not_skipped(tmp_path):
    # Proves normal/local default behavior still loads .env when skip is not set.
    pkg = tmp_path / "pkg" / "opencode_bridge"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    real_config = Path(__file__).resolve().parent.parent / "src" / "opencode_bridge" / "config.py"
    (pkg / "config.py").write_text(real_config.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / ".env").write_text("LOCAL_MODE_SENTINEL=loaded\n", encoding="utf-8")

    code = (
        "import os,sys;"
        "os.environ.pop('OPENCODE_SKIP_DOTENV', None);"
        "os.environ.pop('LOCAL_MODE_SENTINEL', None);"
        f"sys.path.insert(0, r'{tmp_path / 'pkg'}');"
        "import opencode_bridge.config as c;"
        "print(os.environ.get('LOCAL_MODE_SENTINEL'))"
    )
    r = _run_py(code, {}, cwd=str(tmp_path))
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "loaded"


def test_local_mode_dotenv_does_not_override_existing_env(tmp_path):
    pkg = tmp_path / "pkg" / "opencode_bridge"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    real_config = Path(__file__).resolve().parent.parent / "src" / "opencode_bridge" / "config.py"
    (pkg / "config.py").write_text(real_config.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / ".env").write_text("LOCAL_MODE_SENTINEL=from_dotenv\n", encoding="utf-8")

    code = (
        "import os,sys;"
        "os.environ.pop('OPENCODE_SKIP_DOTENV', None);"
        "os.environ['LOCAL_MODE_SENTINEL']='already_set';"
        f"sys.path.insert(0, r'{tmp_path / 'pkg'}');"
        "import opencode_bridge.config as c;"
        "print(os.environ.get('LOCAL_MODE_SENTINEL'))"
    )
    r = _run_py(code, {}, cwd=str(tmp_path))
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "already_set"

# --- end-to-end subprocess acceptance (actual entrypoint) ----------------

import signal
import time as _time


def _start_public_cli_subprocess(*, env_overrides: dict, args: list[str] | None = None, cwd: str | None = None):
    """Start the actual public_mcp_cli entrypoint as a subprocess. Returns (proc, base_url_or_none, stdout_lines)."""
    src = Path(__file__).resolve().parent.parent / "src"
    e = os.environ.copy()
    # Prevent leakage of real local secrets into the public subprocess; set only what test needs.
    for k in list(e.keys()):
        if k.upper() in {"MCP_AUTH_TOKEN", "PUBLIC_MCP_AUTH_TOKEN", "OPENCODE_SERVER_PASSWORD", "OPENCODE_PASSWORD"}:
            e.pop(k, None)
    e["PYTHONPATH"] = str(src) + (os.pathsep + e["PYTHONPATH"] if e.get("PYTHONPATH") else "")
    e["PYTHONUNBUFFERED"] = "1"
    e.update(env_overrides)
    cmd = [sys.executable, "-u", "-m", "opencode_bridge.public_mcp_cli"] + (args or ["--host", "127.0.0.1", "--port", "0"])
    proc = subprocess.Popen(
        cmd,
        cwd=cwd or str(Path(__file__).resolve().parent.parent),
        env=e,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return proc


def _start_output_reader(proc: subprocess.Popen):
    """Drain stdout/stderr in background threads to avoid pipe deadlock and allow bounded waits."""
    import queue, threading
    q: "queue.Queue[str]" = queue.Queue()
    def _read(stream, label):
        try:
            for line in iter(stream.readline, ''):
                q.put(line)
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass
    threading.Thread(target=_read, args=(proc.stdout, 'stdout'), daemon=True).start()
    threading.Thread(target=_read, args=(proc.stderr, 'stderr'), daemon=True).start()
    return q


def _wait_for_port(proc: subprocess.Popen, timeout: float = 10.0, output_queue=None) -> int:
    """Bounded wait for startup line. Never blocks indefinitely on readline()."""
    import queue
    if output_queue is None:
        output_queue = _start_output_reader(proc)
    deadline = _time.time() + timeout
    out = ""
    while _time.time() < deadline:
        if proc.poll() is not None:
            # drain remaining queued output
            while True:
                try:
                    out += output_queue.get_nowait()
                except Exception:
                    break
            raise RuntimeError(f"process exited early code={proc.returncode} output={out}")
        try:
            line = output_queue.get(timeout=0.1)
        except queue.Empty:
            line = None
        if line:
            out += line
            # expected: "Public-safe MCP server starting on http://127.0.0.1:PORT"
            if "http://127.0.0.1:" in line:
                port = int(line.strip().rsplit(":", 1)[-1])
                return port, output_queue
    raise RuntimeError(f"timeout waiting for port; output={out}")


def _stop_proc(proc: subprocess.Popen):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
            proc.wait(timeout=5)
    # drain pipes
    try:
        if proc.stdout:
            proc.stdout.close()
    except Exception:
        pass
    try:
        if proc.stderr:
            proc.stderr.close()
    except Exception:
        pass


def _http_post_json(port: int, payload: dict, token: str | None = None, path: str = "/mcp"):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    if token is not None:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8")
        try:
            return e.code, json.loads(body)
        except Exception:
            return e.code, {"raw": body}


def _http_get_json(port: int, path: str = "/health", token: str | None = None):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method="GET")
    if token is not None:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8")
        try:
            return e.code, json.loads(body)
        except Exception:
            return e.code, {"raw": body}


def test_e2e_public_cli_missing_token_fails_closed(tmp_path):
    proc = _start_public_cli_subprocess(env_overrides={"PUBLIC_MCP_AUTH_TOKEN": ""}, cwd=str(tmp_path))
    try:
        out, err = proc.communicate(timeout=10)
        assert proc.returncode != 0
        assert "PUBLIC_MCP_AUTH_TOKEN is required" in (out + err)
    finally:
        _stop_proc(proc)


def test_e2e_public_cli_rejects_non_loopback(tmp_path):
    proc = _start_public_cli_subprocess(
        env_overrides={"PUBLIC_MCP_AUTH_TOKEN": "tok"},
        args=["--host", "0.0.0.0", "--port", "0"],
        cwd=str(tmp_path),
    )
    try:
        out, err = proc.communicate(timeout=10)
        assert proc.returncode != 0
        assert "loopback" in (out + err).lower()
    finally:
        _stop_proc(proc)


def test_e2e_public_cli_authenticated_flow_and_rejections(tmp_path):
    token = "e2e-public-token"
    proc = _start_public_cli_subprocess(env_overrides={"PUBLIC_MCP_AUTH_TOKEN": token}, cwd=str(tmp_path))
    try:
        port, _q = _wait_for_port(proc)
        # unauthenticated health rejected
        s, b = _http_get_json(port, "/health", token=None)
        assert s == 401
        # wrong token rejected
        s, b = _http_get_json(port, "/health", token="wrong")
        assert s == 401
        # authenticated health ok
        s, b = _http_get_json(port, "/health", token=token)
        assert s == 200
        assert b["ok"] is True
        assert b["mode"] == "public_read_only"

        # unauthenticated mcp rejected
        s, b = _http_post_json(port, {"jsonrpc": "2.0", "method": "tools/list", "id": 1}, token=None)
        assert s == 401
        # wrong token mcp rejected
        s, b = _http_post_json(port, {"jsonrpc": "2.0", "method": "tools/list", "id": 1}, token="wrong")
        assert s == 401

        # authenticated tools/list exposes exactly two tools
        s, b = _http_post_json(port, {"jsonrpc": "2.0", "method": "tools/list", "id": 1}, token=token)
        assert s == 200
        names = [t["name"] for t in b["result"]["tools"]]
        assert names == ["public_health", "public_echo_message"]

        # valid echo
        s, b = _http_post_json(port, {
            "jsonrpc": "2.0", "method": "tools/call", "id": 2,
            "params": {"name": "public_echo_message", "arguments": {"message": "hi", "nonce": "n1", "channel": "chatgpt_mcp_canary"}}
        }, token=token)
        result = json.loads(b["result"]["content"][0]["text"])
        assert result["ok"] is True and result["ack"] is True and result["nonce"] == "n1"

        # invalid args rejected
        s, b = _http_post_json(port, {
            "jsonrpc": "2.0", "method": "tools/call", "id": 3,
            "params": {"name": "public_echo_message", "arguments": {"message": "hi", "nonce": "n1", "channel": "bad"}}
        }, token=token)
        result = json.loads(b["result"]["content"][0]["text"])
        assert result["ok"] is False and result["reason"] == "invalid_arguments"

        # unknown tool rejected
        s, b = _http_post_json(port, {
            "jsonrpc": "2.0", "method": "tools/call", "id": 4,
            "params": {"name": "submit_chatgpt_task", "arguments": {}}
        }, token=token)
        result = json.loads(b["result"]["content"][0]["text"])
        assert result["ok"] is False and result["reason"] == "tool_not_allowed"

        # local token is not accepted as substitute
        s, b = _http_post_json(port, {"jsonrpc": "2.0", "method": "tools/list", "id": 5}, token="local-mcp-token")
        assert s == 401
    finally:
        _stop_proc(proc)
        assert proc.poll() is not None
        # No persistent side effects in isolated cwd.
        assert list(tmp_path.glob('*.db')) == []
        assert list(tmp_path.glob('**/*.db')) == []


def test_e2e_public_cli_ignores_false_skip_dotenv_and_does_not_load_sentinel(tmp_path):
    # Parent env tries to disable skip; public entrypoint must force it and must not load .env sentinel.
    # Create isolated cwd with harmless sentinel .env; run with cwd=tmp_path so any accidental local loading
    # would be visible if code used cwd (it doesn't) — this mainly proves OPENCODE_SKIP_DOTENV is forced.
    (tmp_path / ".env").write_text("PUBLIC_MODE_SENTINEL=loaded\nMCP_AUTH_TOKEN=leaked\n", encoding="utf-8")
    token = "e2e-public-token"
    proc = _start_public_cli_subprocess(
        env_overrides={"PUBLIC_MCP_AUTH_TOKEN": token, "OPENCODE_SKIP_DOTENV": "0", "PUBLIC_MODE_SENTINEL": ""},
        cwd=str(tmp_path),
    )
    try:
        port, _q = _wait_for_port(proc)
        # Service is up (meaning it didn't crash) and uses the explicit public token, not .env.
        s, b = _http_get_json(port, "/health", token=token)
        assert s == 200
        # The local token from fake .env must not be accepted.
        s, b = _http_post_json(port, {"jsonrpc": "2.0", "method": "tools/list", "id": 1}, token="leaked")
        assert s == 401
    finally:
        _stop_proc(proc)
        assert proc.poll() is not None


def test_e2e_public_cli_does_not_accept_local_token_env(tmp_path):
    # Even if MCP_AUTH_TOKEN is present in environment, public mode must require PUBLIC_MCP_AUTH_TOKEN.
    proc = _start_public_cli_subprocess(
        env_overrides={"PUBLIC_MCP_AUTH_TOKEN": "", "MCP_AUTH_TOKEN": "local-only"},
        cwd=str(tmp_path),
    )
    try:
        out, err = proc.communicate(timeout=10)
        assert proc.returncode != 0
        combined = out + err
        assert "PUBLIC_MCP_AUTH_TOKEN is required" in combined
        assert "local-only" not in combined
    finally:
        _stop_proc(proc)

def test_wait_for_port_times_out_when_startup_line_never_emitted():
    # Regression: must not block indefinitely if process stays alive but never emits expected line.
    proc = subprocess.Popen(
        [sys.executable, "-u", "-c", "import time\nprint('not-the-line', flush=True)\ntime.sleep(30)"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        started = _time.time()
        with pytest.raises(RuntimeError) as ei:
            _wait_for_port(proc, timeout=0.5)
        elapsed = _time.time() - started
        assert "timeout waiting for port" in str(ei.value)
        assert elapsed < 5.0
        assert proc.poll() is None  # process still alive; caller/test owns cleanup
    finally:
        _stop_proc(proc)
        assert proc.poll() is not None

def _copy_public_package_layout(tmp_path: Path) -> Path:
    """Copy the real opencode_bridge package into an isolated temp layout.

    Layout: <tmp_path>/src/opencode_bridge/...
    config.py resolves .env as <tmp_path>/.env (parent.parent.parent from config.py).
    """
    import shutil
    src_root = Path(__file__).resolve().parent.parent / "src" / "opencode_bridge"
    dst = tmp_path / "src" / "opencode_bridge"
    shutil.copytree(src_root, dst)
    return tmp_path


def test_e2e_public_cli_ignores_dotenv_at_config_resolved_path_in_isolated_layout(tmp_path):
    # Exact .env path resolved by config.py: <layout_root>/.env for <layout_root>/src/opencode_bridge/config.py
    layout = _copy_public_package_layout(tmp_path / "layout")
    resolved_env = layout / ".env"
    assert resolved_env == (layout / "src" / "opencode_bridge" / "config.py").resolve().parent.parent.parent / ".env"
    # Harmless sentinel only (no secrets).
    resolved_env.write_text("PUBLIC_MODE_SENTINEL=loaded\nMCP_AUTH_TOKEN=dotenv-local-token\n", encoding="utf-8")

    token = "e2e-public-token"
    e = os.environ.copy()
    for k in list(e.keys()):
        if k.upper() in {"MCP_AUTH_TOKEN", "PUBLIC_MCP_AUTH_TOKEN", "OPENCODE_SERVER_PASSWORD", "OPENCODE_PASSWORD", "PUBLIC_MODE_SENTINEL"}:
            e.pop(k, None)
    e["PYTHONPATH"] = str(layout / "src")
    e["PYTHONUNBUFFERED"] = "1"
    e["OPENCODE_SKIP_DOTENV"] = "0"  # must be overridden by actual entrypoint
    e["PUBLIC_MCP_AUTH_TOKEN"] = token

    # Launch actual module entrypoint from isolated layout.
    proc = subprocess.Popen(
        [sys.executable, "-u", "-m", "opencode_bridge.public_mcp_cli", "--host", "127.0.0.1", "--port", "0"],
        cwd=str(layout),
        env=e,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        port, _q = _wait_for_port(proc, timeout=10.0)
        # Service started from the actual entrypoint.
        s, b = _http_get_json(port, "/health", token=token)
        assert s == 200
        assert b["mode"] == "public_read_only"
        # dotenv-loaded local token must NOT be accepted (proves .env not used for auth/config).
        s, b = _http_post_json(port, {"jsonrpc": "2.0", "method": "tools/list", "id": 1}, token="dotenv-local-token")
        assert s == 401
        # explicit public token works
        s, b = _http_post_json(port, {"jsonrpc": "2.0", "method": "tools/list", "id": 1}, token=token)
        assert s == 200
    finally:
        _stop_proc(proc)
        assert proc.poll() is not None

    # Direct observation in same isolated layout: entrypoint module import forces skip and sentinel remains unset.
    code = (
        "import os,sys;"
        "os.environ['OPENCODE_SKIP_DOTENV']='0';"
        "os.environ.pop('PUBLIC_MODE_SENTINEL', None);"
        "os.environ.pop('MCP_AUTH_TOKEN', None);"
        f"sys.path.insert(0, r'{layout / 'src'}');"
        "import opencode_bridge.public_mcp_cli as m;"
        "print(os.environ.get('OPENCODE_SKIP_DOTENV'));"
        "print(os.environ.get('PUBLIC_MODE_SENTINEL'));"
        "print(os.environ.get('MCP_AUTH_TOKEN'))"
    )
    r = subprocess.run([sys.executable, "-c", code], cwd=str(layout), env=e, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    lines = [l.strip() for l in r.stdout.splitlines() if l.strip()]
    assert lines[0] == "1"      # skip flag forced by entrypoint
    assert lines[1] == "None"   # sentinel not loaded from resolved .env
    assert lines[2] == "None"   # dotenv token not loaded
