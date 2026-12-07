"""Regression tests locking in P0/P1/P2 stability & packaging audit fixes across backend modules."""

from __future__ import annotations

import asyncio
import http.server
import importlib.util
import ipaddress
import json
import logging
import sys
import threading
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]


def _load_run_server_module():
    spec = importlib.util.spec_from_file_location("finresearch_run_server_test", BACKEND_ROOT / "run_server.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_secrets_no_top_level_wintypes_and_concurrent_fernet(tmp_path: Path):
    src = (BACKEND_ROOT / "src/finresearch/tools/secrets.py").read_text(encoding="utf-8")
    top_lines = "\n".join(src.splitlines()[:40])
    assert "ctypes.wintypes" not in top_lines

    from finresearch.tools.secrets import _fernet

    _fernet.cache_clear()
    f1 = _fernet("", str(tmp_path))
    _fernet.cache_clear()
    f2 = _fernet("", str(tmp_path))
    token = f1.encrypt(b"hello-jingyuan")
    assert f2.decrypt(token) == b"hello-jingyuan"
    assert len((tmp_path / ".secret-key").read_bytes()) == 32


@pytest.mark.anyio
async def test_mcp_close_all_clients_and_registry_error_guard():
    from finresearch.mcp import service
    from finresearch.mcp.client import StdioMCPClient
    from finresearch.tools import registry

    client = StdioMCPClient(["python", "-c", "print(1)"])
    service._ACTIVE_CLIENTS.append(client)
    await service.close_all_clients()
    assert service._ACTIVE_CLIENTS == []

    async def boom(*_a, **_kw):
        raise TimeoutError("mcp timed out")

    with patch("finresearch.mcp.service.run", side_effect=boom):
        out = await registry.mcp_call.handler("demo", "ping", {})
    assert out["provenance"]["error"]
    assert "MCP 调用失败" in out["provenance"]["error"]


@pytest.mark.anyio
async def test_net_guard_blocks_metadata_even_with_proxy_env(monkeypatch):
    from finresearch.core.guardrails.net_guard import build_safe_async_client

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    async with build_safe_async_client(allow_private_local=True, self_port=9527) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get("http://169.254.169.254/latest/meta-data/")


def test_compliance_newline_slash_dot_and_streaming_neutral_tail():
    from finresearch.core.guardrails.compliance import check_generated

    # Legitimate prose must never be false-positive blocked
    assert check_generated("消费者购买\n入门级产品占比提升") == []
    assert check_generated("自建/仓储物流网络持续加密") == []
    assert check_generated("防止损失扩大，公司严控赊销账期") == []
    assert check_generated("以上分析仅供参考，不构成任何投资买入", streaming=True) == []
    assert check_generated("多家券商给予买入", streaming=True) == []

    # Direct & obfuscated investment directives (including dot/slash separators) must be caught
    assert check_generated("建议立即买入该股", streaming=False) != []
    assert check_generated("建议现在买.入", streaming=False) != []
    assert check_generated("建议现在买/入", streaming=False) != []
    assert check_generated("建议立刻止.损", streaming=False) != []


def test_assembler_bounds_latest_tools_including_list_content_and_drops_orphan_assistant():
    from finresearch.core.context.assembler import assemble
    from finresearch.core.context.container import ContextContainer
    from finresearch.core.messages import DomainMessage

    history = [
        DomainMessage("user", "u1 " + ("甲" * 400)),
        DomainMessage("assistant", "a1 " + ("乙" * 80)),
        DomainMessage("user", "u2"),
        DomainMessage("assistant", "call", tool_calls=({"id": "c1", "name": "t", "args": {}},)),
        DomainMessage("tool", "巨量工具返回 " + ("丙" * 6000), tool_call_id="c1", name="t"),
    ]
    out = assemble(history, ContextContainer(), budget=900, system_tokens=100)
    assert out[0].role == "user"
    tool_msgs = [m for m in out if m.role == "tool"]
    assert len(tool_msgs) == 1
    assert len(tool_msgs[0].content) < 6000

    # Multimodal / structured list tool content must clip safely without raising TypeError
    list_history = [
        DomainMessage("user", "分析工具输出"),
        DomainMessage("assistant", "", tool_calls=({"id": "c2", "name": "mcp_call", "args": {}},)),
        DomainMessage(
            "tool",
            [{"type": "text", "text": "长文本块 " + ("丁" * 12000)}],
            tool_call_id="c2",
            name="mcp_call",
        ),
    ]
    out_list = assemble(list_history, ContextContainer(), budget=1200, system_tokens=100)
    tool_list_msgs = [m for m in out_list if m.role == "tool"]
    assert len(tool_list_msgs) == 1
    assert isinstance(tool_list_msgs[0].content, list)
    assert len(tool_list_msgs[0].content[0]["text"]) < 12000


def test_facts_to_float_rejects_non_finite_and_handles_commas_and_yuan_units():
    from finresearch.tools.facts import to_float

    assert to_float("Infinity") is None
    assert to_float("-inf") is None
    assert to_float("NAN") is None
    assert to_float(True) is None
    assert to_float(False) is None
    assert to_float("10亿元") == pytest.approx(10.0)
    assert to_float("500万元") == pytest.approx(0.05)
    assert to_float("1,234.5亿元") == pytest.approx(1234.5)
    assert to_float("12,345万") == pytest.approx(1.2345)
    assert to_float("1,234.5亿") == pytest.approx(1234.5)
    assert to_float("1,234.5%") == pytest.approx(1234.5)


def test_citation_verify_rejects_multicast():
    from finresearch.tools.citation_verify import _is_public_ip

    assert _is_public_ip(ipaddress.ip_address("224.0.0.1")) is False
    assert _is_public_ip(ipaddress.ip_address("ff02::1")) is False
    assert _is_public_ip(ipaddress.ip_address("93.184.216.34")) is True


def test_resolve_db_url_escapes_hash_and_question_mark(monkeypatch, tmp_path: Path):
    from sqlalchemy.engine import URL, make_url
    from finresearch import config as cfg_mod

    tricky = tmp_path / "dir#1"
    monkeypatch.setattr(cfg_mod.settings, "database_url", None)
    monkeypatch.setenv("FINRESEARCH_DATA_DIR", str(tricky))
    url = cfg_mod.resolve_db_url()
    assert Path(make_url(url).database) == tricky / "finresearch.db"

    # URL.create preserves both '#' and '?' verbatim when passed to create_async_engine
    obj = URL.create("sqlite+aiosqlite", database="/tmp/dir#1?v=2/finresearch.db")
    assert obj.database == "/tmp/dir#1?v=2/finresearch.db"


def test_post_close_has_no_live_runs_typo():
    src = (BACKEND_ROOT / "src/finresearch/core/scheduler/post_close.py").read_text(encoding="utf-8")
    assert "_LIVE_RUNS" not in src
    assert "bg_task" not in src
    assert "_RESEARCH_RUNS" in src


def test_configure_market_network_excludes_loopback_from_proxy(monkeypatch):
    from finresearch.tools.market_provider import configure_market_network

    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")
    configure_market_network()
    no_proxy = {item.strip() for item in (
        __import__("os").environ.get("NO_PROXY", "")
    ).split(",") if item.strip()}
    assert {"127.0.0.1", "localhost", "::1"}.issubset(no_proxy)


def test_run_server_local_probes_bypass_http_proxy(monkeypatch, tmp_path: Path):
    rs = _load_run_server_module()
    focused = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"status": "ok", "db": "ok"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if self.path == "/api/window/focus" and self.headers.get("X-Shutdown-Token") == "tok-123":
                focused.append(True)
                body = json.dumps({"ok": True, "focused": True}).encode("utf-8")
                self.send_response(200)
            else:
                body = json.dumps({"ok": False}).encode("utf-8")
                self.send_response(403)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
        monkeypatch.setenv("NO_PROXY", "")
        monkeypatch.setenv("FINRESEARCH_DATA_DIR", str(tmp_path))

        port_file = tmp_path / "port.txt"
        port_file.write_text(str(port), encoding="utf-8")
        (tmp_path / "shutdown-token.txt").write_text("tok-123", encoding="utf-8")

        assert rs._probe_existing_instance(str(port_file)) == port
        assert rs._wait_health_ready(port, timeout_s=3.0) is True
        assert rs._focus_existing_instance(port) is True
        assert focused == [True]
    finally:
        srv.shutdown()
        srv.server_close()


def test_run_server_single_sink_log_rotation_no_winerror32(monkeypatch, tmp_path: Path):
    rs = _load_run_server_module()
    monkeypatch.setenv("FINRESEARCH_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(rs, "_SIDECAR_LOG_MAX", 8_000)

    real_out, real_err = sys.stdout, sys.stderr
    root_logger = logging.getLogger()
    old_handlers = list(root_logger.handlers)
    try:
        sys.stdout = None
        sys.stderr = None
        rs._setup_logging_and_stdio()
        test_log = logging.getLogger("test.single_sink")
        test_log.setLevel(logging.INFO)
        for i in range(600):
            test_log.info("log-entry-%04d %s", i, "x" * 30)
            if i % 3 == 0:
                print(f"stdout-entry-{i}")
        sys.stdout.flush()
    finally:
        for h in list(root_logger.handlers):
            if h not in old_handlers:
                root_logger.removeHandler(h)
        if rs._SHARED_LOG_SINK is not None:
            rs._SHARED_LOG_SINK.close()
            rs._SHARED_LOG_SINK = None
        sys.stdout, sys.stderr = real_out, real_err

    main_log = tmp_path / "backend-sidecar.log"
    backup_log = tmp_path / "backend-sidecar.log.1"
    assert main_log.exists()
    assert backup_log.exists()
    combined = main_log.read_text(encoding="utf-8") + backup_log.read_text(encoding="utf-8")
    assert "PermissionError" not in combined
    assert "WinError 32" not in combined


@pytest.mark.anyio
async def test_window_focus_endpoint_and_active_research_count(monkeypatch, tmp_path: Path):
    from finresearch.api import routes
    from finresearch.main import app

    monkeypatch.setenv("FINRESEARCH_DATA_DIR", str(tmp_path))
    (tmp_path / "shutdown-token.txt").write_text("focus-secret", encoding="utf-8")
    called = []
    app.state.focus_window = lambda: (called.append(True) or True)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            r_unauth = await client.post("/api/window/focus")
            assert r_unauth.status_code == 403

            r_ok = await client.post("/api/window/focus", headers={"X-Shutdown-Token": "focus-secret"})
            assert r_ok.status_code == 200
            assert r_ok.json() == {"ok": True, "focused": True}
            assert called == [True]
    finally:
        app.state.focus_window = None

    # Active research count tracks non-terminal running tasks accurately
    gate = asyncio.Event()
    dummy_task = asyncio.create_task(gate.wait())
    rt = routes._ResearchRuntime(task_id="test-active-rt", task=dummy_task, terminal=False)
    routes._RESEARCH_RUNS["test-active-rt"] = rt
    try:
        assert routes.active_research_count() >= 1
        rt.terminal = True
        assert routes.active_research_count() == 0
    finally:
        routes._RESEARCH_RUNS.pop("test-active-rt", None)
        gate.set()
        await dummy_task


def test_knowledge_search_retains_older_lexical_hits(monkeypatch, tmp_path: Path):
    from finresearch.knowledge import store

    db_path = tmp_path / "kb.db"
    monkeypatch.setenv("FINRESEARCH_KNOWLEDGE_DB", str(db_path))
    assert store.init() is True
    old_doc_id = store.upsert_document(
        kind="external",
        ref_id="old-doc",
        title="历史独家研报",
        ticker="600519.SH",
        name="贵州茅台",
        as_of="2024-01-01",
        chunks=[("产能规划", "罕见特征词玄武岩产能扩张计划详述")],
    )
    store.upsert_document(
        kind="external",
        ref_id="new-doc",
        title="最新常规周报",
        ticker="000001.SZ",
        name="平安银行",
        as_of="2026-12-01",
        chunks=[("周报摘要", "常规市场回顾数据汇总")],
    )

    # Simulate a tiny vector scan window by patching LIMIT 12000 -> LIMIT 1 via connection wrapper
    orig_connect = store.connect

    class _LimitedConn:
        def __init__(self, ctx):
            self._ctx = ctx
            self._conn = None

        def execute(self, sql, params=()):
            sql = sql.replace("LIMIT 12000", "LIMIT 1")
            return self._conn.execute(sql, params)

        def __enter__(self):
            self._conn = self._ctx.__enter__()
            return self

        def __exit__(self, *args):
            return self._ctx.__exit__(*args)

    monkeypatch.setattr(store, "connect", lambda: _LimitedConn(orig_connect()))
    hits = store.search("玄武岩产能扩张", limit=5)
    assert any(hit["doc_id"] == old_doc_id for hit in hits)


def test_packaging_and_portable_macos_bundle_guards(monkeypatch, tmp_path: Path):
    rs = _load_run_server_module()
    assert rs._SHUTDOWN_JOIN_TIMEOUT >= 10.0

    # macOS .app bundle should discover .portable placed alongside JingYuan.app
    bundle_exe = tmp_path / "JingYuan.app" / "Contents" / "MacOS" / "JingYuan"
    bundle_exe.parent.mkdir(parents=True)
    bundle_exe.write_text("", encoding="utf-8")
    (tmp_path / ".portable").write_text("", encoding="utf-8")
    monkeypatch.setattr(rs.sys, "platform", "darwin")
    monkeypatch.setattr(rs.sys, "executable", str(bundle_exe))
    assert Path(rs._portable_anchor_dir()) == tmp_path

    # Installer & spec structural guards
    iss_src = (BACKEND_ROOT / "packaging/installer.iss").read_text(encoding="utf-8")
    assert "[InstallDelete]" in iss_src
    assert r"{app}\_internal" in iss_src
    assert "RemoveLegacyElectronInRoot" in iss_src

    spec_src = (BACKEND_ROOT / "packaging/finresearch.spec").read_text(encoding="utf-8")
    assert "BUNDLE(" in spec_src
    assert "JingYuan.app" in spec_src
    assert "logo-256.png" in spec_src
