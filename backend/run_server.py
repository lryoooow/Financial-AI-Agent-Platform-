"""景渊 JingYuan · 纯 PyInstaller 独立桌面端入口（Windows / macOS / Linux）。

行为：
1. 绿色便携模式检测：若可执行文件同级（或 macOS `.app` 包同级）存在 `.portable` 标记且未显式设置
   `FINRESEARCH_DATA_DIR`，自动将数据目录指向同级 `portable-data/`（只读目录安全回退）。
2. 优先绑定 127.0.0.1:9527（保证 localStorage/状态跨重启一致），端口被占用时自动分配空闲端口；
   原子写入 `port.txt` 与 `shutdown-token.txt`。所有本地健康检查与单实例通信强制绕过系统代理。
3. 单实例聚焦：重复启动时优先唤起已运行实例的主窗口，避免多进程并发写库或关主窗致副窗失联。
4. 在后台线程启动本地 FastAPI 投研引擎，主线程拉起跨平台原生独立桌面窗口（pywebview：
   Windows Edge WebView2 / macOS WKWebView / Linux WebKitGTK，缺失时自动降级独立应用窗口）；
   有进行中深度研究任务时关窗弹出确认，确认后给予充足时间优雅停机与检查点落盘并清理 `port.txt`。
   （传 `--no-browser` 或 `FIN_NO_BROWSER=1` 时以无头模式运行。）
"""

# 这些必须在导入 uvicorn / finresearch 之前设置（和 main.py 一致）
import base64
import json
import logging
import multiprocessing
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import warnings
import webbrowser

if __name__ == "__main__":
    multiprocessing.freeze_support()

# tqdm>=4.66 尊重该变量；必须在 akshare 首次 import tqdm 前设置
os.environ.setdefault("TQDM_DISABLE", "1")
warnings.filterwarnings("ignore", category=DeprecationWarning)

if sys.platform == "win32":
    import asyncio

    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


def _portable_anchor_dir() -> str | None:
    """查找 `.portable` 标记所在目录（兼容常规目录与 macOS `.app` 包同级目录）。"""
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    candidates = [exe_dir]
    if sys.platform == "darwin":
        norm = os.path.normpath(exe_dir)
        parts = norm.split(os.sep)
        if len(parts) >= 4 and parts[-1] == "MacOS" and parts[-2] == "Contents" and parts[-3].endswith(".app"):
            candidates.append(os.path.dirname(os.path.dirname(os.path.dirname(norm))))
    for base in candidates:
        if os.path.exists(os.path.join(base, ".portable")):
            return base
    return None


def _configure_portable_data_dir() -> None:
    """冻结运行且存在 .portable 标记时，自动启用同级 portable-data/ 目录。"""
    if not getattr(sys, "frozen", False) or os.environ.get("FINRESEARCH_DATA_DIR"):
        return
    anchor = _portable_anchor_dir()
    if not anchor:
        return
    portable_dir = os.path.join(anchor, "portable-data")
    try:
        os.makedirs(portable_dir, exist_ok=True)
        probe = os.path.join(portable_dir, ".write-test")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok")
        os.remove(probe)
        os.environ["FINRESEARCH_DATA_DIR"] = portable_dir
    except OSError:
        pass


_configure_portable_data_dir()

import socket as _socket

import uvicorn

from finresearch import __version__
from finresearch.config import app_data_dir

HOST = "127.0.0.1"
PREFERRED = 9527
_SIDECAR_LOG_MAX = 5 * 1024 * 1024
_SHUTDOWN_JOIN_TIMEOUT = 15.0

# 强制绕过系统/环境变量代理，防止 Clash/v2rayN 等代理拦截 127.0.0.1 本地探活与单实例通信
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_SHARED_LOG_SINK: "_RotatingStdio | None" = None


class _RotatingStdio:
    """线程安全的 5MB 轮转日志写入器（无控制台 stdio 与 logging 共享单一文件句柄，杜绝 WinError 32）。"""

    def __init__(self, path: str, max_bytes: int | None = None) -> None:
        self._path = path
        self._max_bytes = max_bytes
        self._lock = threading.Lock()
        self._stream = open(path, "a", encoding="utf-8", buffering=1, errors="replace")

    def _limit(self) -> int:
        return self._max_bytes if self._max_bytes is not None else _SIDECAR_LOG_MAX

    def _maybe_rollover(self) -> None:
        try:
            if self._stream.tell() < self._limit():
                return
            self._stream.close()
            backup = f"{self._path}.1"
            if os.path.exists(backup):
                os.remove(backup)
            if os.path.exists(self._path):
                os.replace(self._path, backup)
            self._stream = open(self._path, "a", encoding="utf-8", buffering=1, errors="replace")
        except Exception:  # noqa: BLE001
            try:
                self._stream = open(self._path, "a", encoding="utf-8", buffering=1, errors="replace")
            except Exception:  # noqa: BLE001
                pass

    def write(self, s) -> int:  # pragma: no cover
        with self._lock:
            try:
                n = self._stream.write(s)
                self._maybe_rollover()
                return n
            except Exception:  # noqa: BLE001
                return 0

    def flush(self) -> None:  # pragma: no cover
        with self._lock:
            try:
                self._stream.flush()
            except Exception:  # noqa: BLE001
                pass

    def close(self) -> None:
        with self._lock:
            try:
                self._stream.close()
            except Exception:  # noqa: BLE001
                pass

    def isatty(self) -> bool:
        return False

    @property
    def encoding(self) -> str:
        return "utf-8"

    def writable(self) -> bool:
        return True


class _SinkLogHandler(logging.Handler):
    """将标准 logging 写入共享 _RotatingStdio，确保全进程仅有一个句柄管理 backend-sidecar.log。"""

    def __init__(self, sink: _RotatingStdio) -> None:
        super().__init__()
        self._sink = sink

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self._sink.write(msg + "\n")
        except Exception:  # noqa: BLE001
            self.handleError(record)


def _setup_logging_and_stdio() -> None:
    """确保无论有无控制台均有可用 stdout/stderr，并挂载单一句柄 5MB 轮转文件日志。"""
    global _SHARED_LOG_SINK

    log_path = os.path.join(app_data_dir(), "backend-sidecar.log")
    sink: _RotatingStdio | None = None
    try:
        os.makedirs(app_data_dir(), exist_ok=True)
        if _SHARED_LOG_SINK is not None and os.path.abspath(_SHARED_LOG_SINK._path) == os.path.abspath(log_path):
            sink = _SHARED_LOG_SINK
        else:
            if _SHARED_LOG_SINK is not None:
                _SHARED_LOG_SINK.close()
            sink = _RotatingStdio(log_path)
            _SHARED_LOG_SINK = sink
    except Exception:  # noqa: BLE001
        sink = None

    if sink is not None:
        if sys.stdout is None:
            sys.stdout = sink  # type: ignore[assignment]
        if sys.stderr is None:
            sys.stderr = sink  # type: ignore[assignment]

    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(errors="replace")
            except Exception:  # noqa: BLE001
                pass

    if sink is not None:
        try:
            root_logger = logging.getLogger()
            for existing in list(root_logger.handlers):
                if isinstance(existing, _SinkLogHandler):
                    root_logger.removeHandler(existing)
            handler = _SinkLogHandler(sink)
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s :: %(message)s"))
            root_logger.addHandler(handler)
        except Exception:  # noqa: BLE001
            pass


def _probe_existing_instance(port_file: str) -> int | None:
    """若同数据目录已有存活且健康的本地实例，返回其端口号（强制绕过系统代理）。"""
    try:
        if not os.path.isfile(port_file):
            return None
        with open(port_file, encoding="utf-8") as f:
            raw = f.read().strip()
        port = int(raw)
        if not (1 <= port <= 65535):
            return None
        url = f"http://{HOST}:{port}/api/health"
        with _LOCAL_OPENER.open(url, timeout=1.0) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            if resp.status == 200 and data.get("db") == "ok":
                return port
    except Exception:  # noqa: BLE001
        return None
    return None


def _read_shutdown_token() -> str:
    path = os.path.join(app_data_dir(), "shutdown-token.txt")
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _focus_existing_instance(port: int) -> bool:
    """向已运行实例发送窗口置顶请求（强制绕过系统代理）。"""
    token = _read_shutdown_token()
    if not token:
        return False
    url = f"http://{HOST}:{port}/api/window/focus"
    req = urllib.request.Request(url, data=b"", method="POST", headers={"X-Shutdown-Token": token})
    try:
        with _LOCAL_OPENER.open(req, timeout=2.0) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return resp.status == 200 and bool(data.get("focused"))
    except Exception:  # noqa: BLE001
        return False


def _bound_socket() -> _socket.socket:
    listener = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    try:
        try:
            listener.bind((HOST, PREFERRED))
        except OSError:
            listener.bind((HOST, 0))
        return listener
    except OSError:
        listener.close()
        raise


def _write_port_file(port_file: str, port: int) -> None:
    tmp = port_file + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(str(port))
        os.replace(tmp, port_file)
    except Exception:  # noqa: BLE001
        try:
            os.remove(tmp)
        except OSError:
            pass


def _write_shutdown_token() -> str:
    import secrets as _secrets

    token = _secrets.token_hex(16)
    path = os.path.join(app_data_dir(), "shutdown-token.txt")
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(token)
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001
        pass
    return token


def _ensure_ascii_cacert() -> None:
    """将 certifi 证书复制到纯 ASCII 路径，规避 curl_cffi 在非 ASCII 安装路径下编码异常。"""
    try:
        import certifi

        src = certifi.where()
        if src.isascii():
            return
        candidates = (
            os.path.join(app_data_dir(), "cacert-ascii.pem"),
            os.path.join(os.environ.get("TEMP", "."), "cacert-ascii.pem"),
            os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "Temp", "cacert-ascii.pem"),
        )
        for cand in candidates:
            try:
                if not cand.isascii():
                    continue
                shutil.copyfile(src, cand)
                for var in ("SSL_CERT_FILE", "CURL_CA_BUNDLE", "REQUESTS_CA_BUNDLE"):
                    os.environ[var] = cand
                return
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        pass


def _find_chromium_app_browser() -> str | None:
    """查找本机 Edge / Chrome / Chromium，用于降级时以独立应用窗口（--app）模式打开工作台。"""
    if sys.platform == "win32":
        program_files = [
            os.environ.get("PROGRAMFILES", r"C:\Program Files"),
            os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
            os.environ.get("LOCALAPPDATA", ""),
        ]
        rel_paths = (
            r"Microsoft\Edge\Application\msedge.exe",
            r"Google\Chrome\Application\chrome.exe",
        )
        for base in program_files:
            if not base:
                continue
            for rel in rel_paths:
                cand = os.path.join(base, rel)
                if os.path.isfile(cand):
                    return cand
        return None
    if sys.platform == "darwin":
        for cand in (
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ):
            if os.path.isfile(cand):
                return cand
        return None
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _open_app_window(url: str) -> subprocess.Popen | None:
    """优先以隔离 profile 的无地址栏独立应用窗口打开工作台，找不到 Chromium 系浏览器时回退默认浏览器。"""
    browser = _find_chromium_app_browser()
    if browser:
        try:
            profile_dir = os.path.join(app_data_dir(), "browser-app")
            os.makedirs(profile_dir, exist_ok=True)
            cmd = [
                browser,
                f"--app={url}",
                f"--user-data-dir={profile_dir}",
                "--window-size=1360,860",
                "--no-first-run",
                "--no-default-browser-check",
            ]
            return subprocess.Popen(
                cmd,
                close_fds=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:  # noqa: BLE001
            pass
    webbrowser.open(url)
    return None


def _resolve_icon_path() -> str | None:
    candidates = []
    meipass = getattr(sys, "_MEIPASS", None)
    here = os.path.dirname(os.path.abspath(__file__))
    if sys.platform == "win32":
        if meipass:
            candidates.append(os.path.join(meipass, "finresearch", "app.ico"))
        candidates.append(os.path.join(here, "packaging", "app.ico"))
    else:
        if meipass:
            candidates.append(os.path.join(meipass, "finresearch", "logo-256.png"))
            candidates.append(os.path.join(meipass, "finresearch", "app.ico"))
        candidates.append(os.path.join(here, "..", "assets", "logo-256.png"))
        candidates.append(os.path.join(here, "packaging", "app.ico"))
    for p in candidates:
        if os.path.isfile(p):
            return p
    return None


def _wait_health_ready(
    port: int,
    timeout_s: float = 30.0,
    server_thread: threading.Thread | None = None,
) -> bool:
    """等待本地服务 /api/health 就绪（绕过代理），后端线程异常退出时立即返回。"""
    health_url = f"http://{HOST}:{port}/api/health"
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if server_thread is not None and not server_thread.is_alive():
            return False
        try:
            with _LOCAL_OPENER.open(health_url, timeout=1.0) as resp:
                if resp.status == 200:
                    return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.15)
    return False


class _DesktopApi:
    """暴露给 pywebview 前端的轻量原生能力桥接（剪贴板图片写入兜底）。"""

    def write_clipboard_image(self, data_url: str) -> bool:
        if not isinstance(data_url, str) or not data_url:
            return False
        raw_b64 = data_url.split(",", 1)[1] if "," in data_url else data_url
        try:
            payload = base64.b64decode(raw_b64, validate=True)
        except Exception:  # noqa: BLE001
            return False
        if not payload or len(payload) > 32 * 1024 * 1024:
            return False
        if sys.platform != "win32":
            return False
        try:
            import clr  # type: ignore[import-not-found]

            clr.AddReference("System.Windows.Forms")
            clr.AddReference("System.Drawing")
            import System.Drawing as Drawing  # type: ignore[import-not-found]
            import System.IO as SystemIO  # type: ignore[import-not-found]
            import System.Threading as SystemThreading  # type: ignore[import-not-found]
            import System.Windows.Forms as WinForms  # type: ignore[import-not-found]

            ok = [False]

            def _set_clip() -> None:
                ms = SystemIO.MemoryStream(payload)
                try:
                    img = Drawing.Image.FromStream(ms)
                    try:
                        bmp = Drawing.Bitmap(img)
                        WinForms.Clipboard.SetImage(bmp)
                        ok[0] = True
                    finally:
                        img.Dispose()
                finally:
                    ms.Dispose()

            thread = SystemThreading.Thread(SystemThreading.ThreadStart(_set_clip))
            thread.SetApartmentState(SystemThreading.ApartmentState.STA)
            thread.Start()
            thread.Join(5000)
            return ok[0]
        except Exception:  # noqa: BLE001
            return False


def _launch_native_desktop_window(
    url: str,
    *,
    asgi_app=None,
    active_tasks_fn=None,
) -> bool:
    """在主线程启动跨平台原生独立桌面窗口（pywebview）。关闭窗口后返回 True。"""
    try:
        import webview
    except Exception:  # noqa: BLE001
        return False

    storage_dir = os.path.join(app_data_dir(), "webview")
    os.makedirs(storage_dir, exist_ok=True)
    webview.settings["ALLOW_DOWNLOADS"] = True
    webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True

    window = webview.create_window(
        title="景渊 JingYuan",
        url=url,
        width=1380,
        height=880,
        min_size=(1024, 680),
        background_color="#181a1e",
        text_select=True,
        zoomable=True,
        js_api=_DesktopApi(),
    )

    if window is not None and active_tasks_fn is not None:
        def _on_closing():
            try:
                count = int(active_tasks_fn())
            except Exception:  # noqa: BLE001
                count = 0
            if count > 0:
                return bool(
                    window.create_confirmation_dialog(
                        "景渊 JingYuan",
                        f"当前有 {count} 项深度研究任务正在运行，关闭窗口将中断任务。确定要退出吗？",
                    )
                )
            return True

        window.events.closing += _on_closing

    if window is not None and asgi_app is not None:
        def _focus_window() -> bool:
            try:
                window.restore()
                window.show()
                try:
                    window.on_top = True
                    window.on_top = False
                except Exception:  # noqa: BLE001
                    pass
                return True
            except Exception:  # noqa: BLE001
                return False

        asgi_app.state.focus_window = _focus_window

    start_kwargs: dict = {
        "private_mode": False,
        "storage_path": storage_dir,
    }
    icon = _resolve_icon_path()
    if icon and sys.platform != "darwin":
        start_kwargs["icon"] = icon
    try:
        webview.start(**start_kwargs)
    finally:
        if asgi_app is not None:
            asgi_app.state.focus_window = None
    return True


def main() -> None:
    no_window = (
        "--no-browser" in sys.argv
        or "--headless" in sys.argv
        or os.environ.get("FIN_NO_BROWSER", "").strip() in ("1", "true", "yes")
    )
    _setup_logging_and_stdio()

    port_file = os.path.join(app_data_dir(), "port.txt")
    existing_port = _probe_existing_instance(port_file)
    if existing_port is not None:
        if not no_window:
            # 优先唤起已有原生窗口；仅当已运行实例为无头后台模式时才新开独立窗口
            if not _focus_existing_instance(existing_port):
                url = f"http://{HOST}:{existing_port}/"
                if not _launch_native_desktop_window(url):
                    _open_app_window(url)
        return

    from finresearch.tools.market_provider import configure_market_network

    configure_market_network()
    _ensure_ascii_cacert()
    from finresearch.api.routes import active_research_count
    from finresearch.main import app as asgi_app

    with _bound_socket() as listener:
        port = listener.getsockname()[1]
        _write_port_file(port_file, port)
        _write_shutdown_token()
        url = f"http://{HOST}:{port}/"

        server = uvicorn.Server(uvicorn.Config(
            asgi_app, host=HOST, port=port, log_level="warning", timeout_graceful_shutdown=3,
        ))
        asgi_app.state.uvicorn_server = server

        try:
            if no_window:
                server.run(sockets=[listener])
            else:
                # 后台线程跑 uvicorn，主线程启动原生独立桌面窗口（关闭窗口即优雅退出）
                server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
                srv_thread = threading.Thread(
                    target=lambda: server.run(sockets=[listener]),
                    name="uvicorn-server",
                    daemon=True,
                )
                srv_thread.start()
                if not _wait_health_ready(port, server_thread=srv_thread):
                    logging.getLogger("finresearch.run_server").error(
                        "Local backend failed to become ready on %s:%s", HOST, port
                    )
                    server.should_exit = True
                    srv_thread.join(timeout=_SHUTDOWN_JOIN_TIMEOUT)
                    return

                launched = False
                try:
                    launched = _launch_native_desktop_window(
                        url,
                        asgi_app=asgi_app,
                        active_tasks_fn=active_research_count,
                    )
                except Exception:  # noqa: BLE001
                    logging.getLogger("finresearch.run_server").exception(
                        "Native desktop window failed; falling back to app window"
                    )

                if launched:
                    server.should_exit = True
                    srv_thread.join(timeout=_SHUTDOWN_JOIN_TIMEOUT)
                else:
                    # 缺少 WebView2/WebKit 时的保底降级：独立 profile Chromium 应用窗口随关随退
                    started_at = time.monotonic()
                    browser_proc = _open_app_window(url)
                    if browser_proc is not None:
                        browser_proc.wait()
                        if time.monotonic() - started_at >= 2.0:
                            server.should_exit = True
                            srv_thread.join(timeout=_SHUTDOWN_JOIN_TIMEOUT)
                        else:
                            srv_thread.join()
                    else:
                        srv_thread.join()
        finally:
            try:
                if os.path.isfile(port_file):
                    with open(port_file, encoding="utf-8") as f:
                        recorded = f.read().strip()
                    if recorded == str(port):
                        os.remove(port_file)
            except OSError:
                pass


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception:
        logging.getLogger("finresearch.run_server").exception("Fatal startup error")
        raise
