"""Loopback HTTP and SSE service for the dashboard."""

import argparse
import json
import mimetypes
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

from collector import Collector
from todos import TodoStore


class DashboardServer(ThreadingHTTPServer):
    def __init__(self, port=8765, *, collector=None, static_dir=None, todos=None):
        self.collector = collector if collector is not None else Collector()
        self.todos = todos if todos is not None else TodoStore()
        self.static_dir = Path(static_dir or Path(__file__).parent).resolve()
        self.changed = threading.Condition()
        self.stopping = threading.Event()
        self.revision = 0
        self.content = None
        self.payload = None
        self.sampler = None
        super().__init__(("127.0.0.1", port), DashboardHandler)
        try:
            self.sample()
            self.sampler = threading.Thread(target=self.sample_periodically, daemon=True)
            self.sampler.start()
        except BaseException:
            self.server_close()
            raise

    def sample(self):
        snapshot = self.collector.snapshot()
        content = {key: value for key, value in snapshot.items() if key != "now"}
        payload = json.dumps(snapshot, separators=(",", ":")).encode("utf-8")
        with self.changed:
            self.payload = payload
            if content != self.content:
                self.content = content
                self.revision += 1
                self.changed.notify_all()

    def sample_periodically(self):
        next_sample = time.monotonic() + 1
        while not self.stopping.wait(max(0, next_sample - time.monotonic())):
            self.sample()
            next_sample = max(next_sample + 1, time.monotonic())

    def server_close(self):
        self.stopping.set()
        with self.changed:
            self.changed.notify_all()
        if self.sampler is not None and self.sampler.ident is not None:
            self.sampler.join()
        super().server_close()


class DashboardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    ping_interval = 15

    def log_message(self, format, *args):
        # 页面每秒都会来取数据，逐条记日志会让日志文件无限变大
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def host_allowed(self):
        # 防 DNS 重绑定：只认本机地址，别的网站即使把域名解析到 127.0.0.1 也读不到数据
        port = self.server.server_address[1]
        host = (self.headers.get("Host") or "").strip().lower()
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
        if port == 80:
            # 默认端口时浏览器会省略 :80
            allowed |= {"127.0.0.1", "localhost", "[::1]"}
        return host in allowed

    def do_GET(self):
        try:
            if not self.host_allowed():
                self.send_error(403)
                return
            path = unquote(urlsplit(self.path).path, errors="strict")
            if ".." in path.split("/") or "\0" in path or "\\" in path:
                self.send_error(403)
            elif path == "/api/snapshot":
                with self.server.changed:
                    payload = self.server.payload
                self.send_bytes(payload, "application/json; charset=utf-8")
            elif path == "/api/stream":
                self.stream()
            elif path == "/api/todos":
                self.send_json(self.server.todos.view())
            else:
                self.static_file(path)
        except ValueError:
            self.send_error(400)
        except OSError:
            # The client can leave while any response is being written.
            self.close_connection = True

    def do_POST(self):
        """待办清单的增删改。只收本机、带自定义头的 JSON：浏览器里别的网站发不出这种请求（要先过跨域预检）。"""
        try:
            if not self.host_allowed() or self.headers.get("X-AI-Trio") != "1":
                self.send_error(403)
                return
            if urlsplit(self.path).path != "/api/todos":
                self.send_error(404)
                return
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                self.send_error(415)
                return
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= 16384:
                self.send_error(413 if length else 400)
                return
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError("请求格式不对")
            try:
                view = self.server.todos.handle(body)
            except KeyError:
                self.send_json({"error": "这条任务已经不在了"}, 404)
                return
            except ValueError as exc:
                self.send_json({"error": str(exc)}, 400)
                return
            except OSError:
                self.send_json({"error": "待办清单保存失败"}, 500)
                return
            self.send_json(view)
        except ValueError:
            self.send_error(400)
        except OSError:
            self.close_connection = True

    def send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_bytes(body, "application/json; charset=utf-8", status)

    def send_bytes(self, body, content_type, status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def static_file(self, path):
        root = self.server.static_dir
        name = "index.html" if path == "/" else path.lstrip("/")
        try:
            file = (root / name).resolve()
            if not file.is_relative_to(root):
                self.send_error(403)
                return
            if not file.is_file():
                self.send_error(404)
                return
            content = file.read_bytes()
        except (OSError, RuntimeError):
            self.send_error(404)
            return
        content_type, _ = mimetypes.guess_type(name)
        self.send_bytes(content, content_type or "application/octet-stream")

    def stream(self):
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Connection", "close")
        self.end_headers()
        server = self.server
        with server.changed:
            revision, payload = server.revision, server.payload
        self.send_event(payload)
        next_ping = time.monotonic() + self.ping_interval
        while not server.stopping.is_set():
            with server.changed:
                server.changed.wait_for(
                    lambda: server.revision != revision or server.stopping.is_set(),
                    timeout=max(0, next_ping - time.monotonic()),
                )
                if server.stopping.is_set():
                    break
                payload = None
                if server.revision != revision:
                    revision, payload = server.revision, server.payload
            if payload is not None:
                self.send_event(payload)
            if time.monotonic() >= next_ping:
                self.wfile.write(b": ping\n\n")
                self.wfile.flush()
                next_ping = time.monotonic() + self.ping_interval

    def send_event(self, payload):
        self.wfile.write(b"data: " + payload + b"\n\n")
        self.wfile.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    with DashboardServer(args.port) as server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
