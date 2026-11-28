"""第三期第 3 步：出站代理（egress_proxy.py）和它与 Seatbelt 的配合。

全部用本机合成服务，不连真实网络：上游用测试替身（connect 注入或本机假代理）。
运行：python3 -m unittest tests.test_egress -v
"""

import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from agent_bridge import egress_proxy, seatbelt, write_guard  # noqa: E402
from agent_bridge.errors import BridgeError                   # noqa: E402
from test_seatbelt import USABLE, WHY                         # noqa: E402

HOST = "api.example.test"


class Echo:
    """本机回显服务：模拟“上游”（模型 API 或用户代理后面的那一端）。"""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self.loop, daemon=True).start()

    def loop(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.serve, args=(c,), daemon=True).start()

    @staticmethod
    def serve(c):
        try:
            while True:
                data = c.recv(4096)
                if not data:
                    return
                c.sendall(data)
        except OSError:
            pass
        finally:
            c.close()

    def close(self):
        self.sock.close()


class FakeUpstreamProxy(Echo):
    """用户的 HTTP 代理（如 Clash 系统代理模式）：记下 CONNECT 请求头，回 200 后回显。"""

    def __init__(self, status=b"200 Connection Established"):
        self.heads = []
        self.status = status
        super().__init__()

    def serve(self, c):
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = c.recv(1024)
                if not chunk:
                    return
                data += chunk
            self.heads.append(data.split(b"\r\n\r\n")[0].decode())
            line = self.status if self.status.startswith(b"HTTP") or self.status.startswith(b"X") \
                else b"HTTP/1.1 " + self.status
            c.sendall(line + b"\r\n\r\n")
            if self.status.startswith(b"200"):
                Echo.serve(c)
        finally:
            c.close()


def sni_ext(*names):
    entries = b"".join(b"\x00" + len(n.encode()).to_bytes(2, "big") + n.encode() for n in names)
    return (0).to_bytes(2, "big") + (len(entries) + 2).to_bytes(2, "big") + len(entries).to_bytes(2, "big") + entries


def client_hello(sni, extra=b"", names=None):
    """最小的合成 TLS ClientHello（server_name 扩展 + 可选的其他扩展），足够代理取出 SNI。"""
    ext = sni_ext(*(names or [sni])) + extra
    body = b"\x03\x03" + b"\x00" * 32 + b"\x00" + b"\x00\x02\x13\x01" + b"\x01\x00" + len(ext).to_bytes(2, "big") + ext
    hs = b"\x01" + len(body).to_bytes(3, "big") + body
    return b"\x16\x03\x01" + len(hs).to_bytes(2, "big") + hs


HELLO = client_hello(HOST)


def tunnel(port, target, payload=HELLO):
    """经代理发 CONNECT，返回 (状态行, 回显内容)。"""
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        s.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = s.recv(1024)
            if not chunk:
                break
            head += chunk
        status = head.split(b"\r\n", 1)[0].decode()
        echoed = b""
        if " 200 " in status + " ":
            s.sendall(payload)
            while len(echoed) < len(payload):
                chunk = s.recv(1024)
                if not chunk:
                    break
                echoed += chunk
        return status, echoed
    finally:
        s.close()


def real_client_hello(sni):
    """用标准库 ssl 生成一条真实的 ClientHello。"""
    import ssl
    inc, out = ssl.MemoryBIO(), ssl.MemoryBIO()
    obj = ssl.create_default_context().wrap_bio(inc, out, server_hostname=sni)
    try:
        obj.do_handshake()
    except ssl.SSLWantReadError:
        pass
    return out.read()


def split_records(hello, cut):
    """把一条单记录的 ClientHello 拆成两个 TLS 记录（TLS 允许握手消息跨记录）。"""
    hdr, body = hello[:5], hello[5:]
    a, b = body[:cut], body[cut:]
    return hdr[:3] + len(a).to_bytes(2, "big") + a + hdr[:3] + len(b).to_bytes(2, "big") + b


class ClientHelloParsing(unittest.TestCase):
    def test_real_and_fragmented(self):
        real = real_client_hello(HOST)
        self.assertEqual(egress_proxy.client_hello_sni(real), HOST)
        for cut in (1, 3, 4, 40, len(real) - 6):
            self.assertEqual(egress_proxy.client_hello_sni(split_records(real, cut)), HOST, cut)
        with self.assertRaises(ValueError):                      # 第二个记录还没到
            egress_proxy.client_hello_sni(split_records(real, 40)[:60])

    def test_inconsistent_lengths_are_refused(self):
        real = real_client_hello(HOST)
        zero = real[:6] + b"\x00\x00\x00" + real[9:]            # 声明的握手长度是 0
        self.assertIsNone(egress_proxy.client_hello_sni(zero))
        short = real[:6] + (int.from_bytes(real[6:9], "big") - 10).to_bytes(3, "big") + real[9:]
        self.assertIsNone(egress_proxy.client_hello_sni(short))  # 声明比实际短：后面夹着别的东西
        self.assertIsNone(egress_proxy.client_hello_sni(b"\x17\x03\x03\x00\x05hello"))   # 不是握手记录

    def test_ech_duplicates_and_multiple_names_are_refused(self):
        ech = (0xFE0D).to_bytes(2, "big") + (4).to_bytes(2, "big") + b"\x00\x01\x02\x03"
        self.assertIsNone(egress_proxy.client_hello_sni(client_hello(HOST, extra=ech)))
        self.assertIsNone(egress_proxy.client_hello_sni(client_hello(HOST, extra=sni_ext(HOST))))
        self.assertIsNone(egress_proxy.client_hello_sni(client_hello(HOST, names=[HOST, "evil.example.com"])))
        self.assertEqual(egress_proxy.client_hello_sni(client_hello(HOST)), HOST)


class ProxyBehaviour(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ab-egress-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.echo = Echo()
        self.addCleanup(self.echo.close)
        self.log = os.path.join(self.tmp, "egress.log")

    def proxy(self, **kw):
        kw.setdefault("env", {})
        kw.setdefault("system_proxy_run", lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=""))
        p = egress_proxy.EgressProxy([HOST], log_path=self.log, **kw)
        p.start()
        self.addCleanup(p.stop)
        return p

    def to_echo(self, host, port):
        return socket.create_connection(("127.0.0.1", self.echo.port))

    def test_allowed_host_is_tunnelled(self):
        p = self.proxy(connect=self.to_echo)
        self.assertEqual(tunnel(p.port, f"{HOST}:443"), ("HTTP/1.1 200 Connection Established", HELLO))
        self.assertEqual(tunnel(p.port, f"API.Example.Test.:443")[0], "HTTP/1.1 200 Connection Established")

    def test_tls_sni_must_match_the_connect_host(self):
        p = self.proxy(connect=self.to_echo)
        for payload in (client_hello("other.example.com"), b"GET / HTTP/1.1\r\nHost: x\r\n\r\n",
                        client_hello(HOST + ".evil.com")):
            with self.subTest(payload=payload[:20]):
                status, echoed = tunnel(p.port, f"{HOST}:443", payload)
                self.assertEqual((status, echoed), ("HTTP/1.1 200 Connection Established", b""))
        with open(self.log, encoding="utf-8") as fh:
            self.assertIn("SNI", fh.read())
        self.assertEqual(egress_proxy.client_hello_sni(HELLO), HOST)
        with self.assertRaises(ValueError):
            egress_proxy.client_hello_sni(HELLO[:10])

    def test_malformed_connect_lines(self):
        p = self.proxy(connect=self.to_echo)
        for line in (f"CONNECT {HOST}:٤٤٣ HTTP/1.1", f"CONNECT {HOST}:443 HTTP/2", f"connect {HOST}:443 HTTP/1.1",
                     f"CONNECT {HOST}:0443x HTTP/1.1", f"CONNECT  {HOST}:443 HTTP/1.1", f"CONNECT {HOST}:99999 HTTP/1.1"):
            with self.subTest(line=line):
                s = socket.create_connection(("127.0.0.1", p.port), timeout=5)
                s.sendall(line.encode() + b"\r\n\r\n")
                self.assertTrue(s.recv(1024).startswith(b"HTTP/1.1 403"))
                s.close()

    def test_slow_header_is_cut_off(self):
        with mock.patch.object(egress_proxy, "HEAD_TIMEOUT", 1):
            p = self.proxy(connect=self.to_echo)
            s = socket.create_connection(("127.0.0.1", p.port), timeout=5)
            start = time.monotonic()
            try:
                for ch in b"CONNECT " + HOST.encode():
                    s.sendall(bytes([ch]))
                    time.sleep(0.15)
            except OSError:
                pass
            s.settimeout(5)
            try:
                rest = s.recv(1024)
            except OSError:
                rest = b""
            s.close()
            self.assertEqual(rest, b"")
            self.assertLess(time.monotonic() - start, 6)
            deadline = time.monotonic() + 8
            while p._active and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(p._active, 0)                   # 名额已释放

    def test_stop_closes_live_tunnels(self):
        p = self.proxy(connect=self.to_echo)
        s = socket.create_connection(("127.0.0.1", p.port), timeout=5)
        s.sendall(f"CONNECT {HOST}:443 HTTP/1.1\r\n\r\n".encode())
        self.assertIn(b"200", s.recv(1024))
        s.sendall(HELLO)
        s.recv(4096)
        half = socket.create_connection(("127.0.0.1", p.port), timeout=5)   # 请求头还没发完的客户端
        half.sendall(b"CONNECT ")
        time.sleep(0.2)
        start = time.monotonic()
        p.stop()
        self.assertLess(time.monotonic() - start, egress_proxy.STOP_GRACE + 1)
        s.settimeout(3)
        self.assertEqual(s.recv(1024), b"")                  # 现有隧道被关掉
        half.settimeout(3)
        self.assertEqual(half.recv(1024), b"")
        s.close()
        half.close()
        deadline = time.monotonic() + 8
        while p._threads and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(p._threads, set())

    def test_everything_else_is_refused(self):
        p = self.proxy(connect=self.to_echo)
        for target in ("evil.example.com:443", f"{HOST}:80", f"{HOST}:8443", f"{HOST}", "127.0.0.1:443",
                       f"sub.{HOST}:443", f"{HOST}.evil.com:443"):
            with self.subTest(target=target):
                self.assertEqual(tunnel(p.port, target)[0], "HTTP/1.1 403 Forbidden")
        s = socket.create_connection(("127.0.0.1", p.port), timeout=5)   # 普通 HTTP 请求
        s.sendall(f"GET http://{HOST}/ HTTP/1.1\r\nHost: {HOST}\r\n\r\n".encode())
        self.assertTrue(s.recv(1024).startswith(b"HTTP/1.1 403"))
        s.close()
        with open(self.log, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        self.assertTrue(all(" deny " in line for line in lines), lines)
        self.assertEqual(p.stats["allowed"], 0)

    def test_direct_mode_refuses_non_public_addresses(self):
        for ip in ("127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.1.1", "::1", "fec0::1", "::ffff:10.0.0.1",
                   "::ffff:127.0.0.1", "fc00::1"):
            with self.subTest(ip=ip):
                fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
                resolve = lambda *a, ip=ip, fam=fam, **k: [(fam, socket.SOCK_STREAM, 6, "", (ip, 443))]
                p = self.proxy(resolve=resolve)
                self.assertEqual(tunnel(p.port, f"{HOST}:443")[0], "HTTP/1.1 403 Forbidden")

    def test_user_http_proxy_is_chained_with_auth(self):
        up = FakeUpstreamProxy()
        self.addCleanup(up.close)
        p = self.proxy(env={"HTTPS_PROXY": f"http://user:p%40ss@127.0.0.1:{up.port}"})
        self.assertEqual(tunnel(p.port, f"{HOST}:443"), ("HTTP/1.1 200 Connection Established", HELLO))
        head = up.heads[0]
        self.assertTrue(head.startswith(f"CONNECT {HOST}:443 HTTP/1.1"), head)
        self.assertIn("Proxy-Authorization: Basic " + base64.b64encode(b"user:p@ss").decode(), head)
        self.assertEqual(p.describe()["upstream"][HOST], {"source": "env", "proxy": f"127.0.0.1:{up.port}",
                                                          "auth": True})
        self.assertNotIn("p@ss", json.dumps(p.describe()))

    def test_upstream_refusal_or_garbage_gives_502(self):
        for status in (b"407 Proxy Authentication Required", b"X 200 OK", b"HTTP/9 200 OK"):
            with self.subTest(status=status):
                up = FakeUpstreamProxy(status=status)
                self.addCleanup(up.close)
                p = self.proxy(env={"https_proxy": f"http://127.0.0.1:{up.port}"})
                self.assertEqual(tunnel(p.port, f"{HOST}:443")[0], "HTTP/1.1 502 Bad Gateway")

    def test_broken_proxy_url_is_a_config_error_without_credentials(self):
        none = lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout="")
        for url in ("http://u:secret@127.0.0.1:notaport", "http://127.0.0.1:99999", "http://[::1"):
            with self.subTest(url=url):
                with self.assertRaises(egress_proxy.ProxyConfigError) as cm:
                    egress_proxy.resolve_upstream(HOST, {"HTTPS_PROXY": url}, none)
                self.assertNotIn("secret", str(cm.exception))

    def test_upstream_selection(self):
        none = lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout="")
        self.assertEqual(egress_proxy.resolve_upstream(HOST, {"NO_PROXY": ".example.test",
                                                              "HTTPS_PROXY": "http://1.2.3.4:8"}, none), (None, []))
        up, warns = egress_proxy.resolve_upstream(HOST, {"ALL_PROXY": "socks5://127.0.0.1:7891"}, none)
        self.assertIsNone(up)
        self.assertIn("proxy_unsupported", warns[0])
        system = """<dictionary> {\n  HTTPEnable : 1\n  HTTPSEnable : 1\n  HTTPSPort : 7890\n  HTTPSProxy : 127.0.0.1\n}"""
        with mock.patch.object(egress_proxy.sys, "platform", "darwin"):
            up, warns = egress_proxy.resolve_upstream(
                HOST, {}, lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=system))
            self.assertEqual((up.host, up.port, up.source, warns), ("127.0.0.1", 7890, "system", []))
            pac = "<dictionary> {\n  ProxyAutoConfigEnable : 1\n  ProxyAutoConfigURLString : http://x/p.pac\n}"
            up, warns = egress_proxy.resolve_upstream(
                HOST, {}, lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=pac))
            self.assertIsNone(up)
            self.assertIn("proxy_pac_unsupported", warns[0])

    def test_real_client_hello_split_across_records_passes(self):
        p = self.proxy(connect=self.to_echo)
        hello = split_records(real_client_hello(HOST), 50)
        self.assertEqual(tunnel(p.port, f"{HOST}:443", hello), ("HTTP/1.1 200 Connection Established", hello))

    def test_log_lines_cannot_be_forged(self):
        p = self.proxy(connect=self.to_echo)
        s = socket.create_connection(("127.0.0.1", p.port), timeout=5)
        s.sendall(b"CONNECT x\n2026-01-01T00:00:00 allow api.example.test:443 HTTP/1.1\r\n\r\n")
        s.recv(1024)
        s.close()
        time.sleep(0.2)
        with open(self.log, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn(" deny ", lines[0])
        self.assertIn("\\u000a", lines[0])

    def test_stop_while_upstream_never_answers(self):
        hang = socket.socket()
        hang.bind(("127.0.0.1", 0))
        hang.listen(4)                                       # 接受连接但永远不回复
        self.addCleanup(hang.close)
        p = self.proxy(env={"HTTPS_PROXY": f"http://127.0.0.1:{hang.getsockname()[1]}"})
        c = socket.create_connection(("127.0.0.1", p.port), timeout=5)
        c.sendall(f"CONNECT {HOST}:443 HTTP/1.1\r\n\r\n".encode())
        time.sleep(0.5)
        start = time.monotonic()
        p.stop()
        self.assertLess(time.monotonic() - start, egress_proxy.STOP_GRACE + 1)
        self.assertEqual(p._conns, set())
        deadline = time.monotonic() + 8
        while p._threads and time.monotonic() < deadline:
            time.sleep(0.05)
        if p._threads:                                         # 诊断：打印卡住的线程在做什么
            import traceback
            frames = sys._current_frames()
            for t in p._threads:
                print("STUCK", t.name, "".join(traceback.format_stack(frames.get(t.ident))) if t.ident in frames
                      else "no frame", file=sys.stderr)
        self.assertEqual(p._threads, set())
        c.close()

    def closed_port(self):
        t = socket.socket()
        t.bind(("127.0.0.1", 0))
        port = t.getsockname()[1]
        t.close()                                            # 没人监听：连接会被拒绝
        return port

    def test_direct_falls_back_to_next_address(self):
        bad, good = self.closed_port(), self.echo.port
        resolve = lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", bad)),
                                   (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", good))]
        with mock.patch.object(egress_proxy, "_is_public", return_value=True):
            p = self.proxy(resolve=resolve)
            self.assertEqual(tunnel(p.port, f"{HOST}:443"), ("HTTP/1.1 200 Connection Established", HELLO))

    def test_upstream_proxy_falls_back_to_next_address(self):
        up = FakeUpstreamProxy()
        self.addCleanup(up.close)
        bad = self.closed_port()
        resolve = lambda host, port, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", bad)),
                                           (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", up.port))]
        p = self.proxy(env={"HTTPS_PROXY": f"http://proxy.local.test:{up.port}"}, resolve=resolve)
        self.assertEqual(tunnel(p.port, f"{HOST}:443"), ("HTTP/1.1 200 Connection Established", HELLO))

    def test_blocking_dns_times_out_and_stop_is_not_held(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def slow_resolve(*a, **k):
            release.wait(30)
            raise OSError("never")
        with mock.patch.object(egress_proxy, "CONNECT_TIMEOUT", 1):
            p = self.proxy(resolve=slow_resolve)
            start = time.monotonic()
            self.assertEqual(tunnel(p.port, f"{HOST}:443")[0], "HTTP/1.1 502 Bad Gateway")
            self.assertLess(time.monotonic() - start, 4)
        p2 = self.proxy(resolve=slow_resolve)
        c = socket.create_connection(("127.0.0.1", p2.port), timeout=5)
        c.sendall(f"CONNECT {HOST}:443 HTTP/1.1\r\n\r\n".encode())
        time.sleep(0.3)
        start = time.monotonic()
        p2.stop()
        self.assertLess(time.monotonic() - start, 2)
        deadline = time.monotonic() + 8
        while p2._threads and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(p2._threads, set())                  # 处理线程已退出（解析辅助线程不计入）
        c.close()

    def test_stuck_log_does_not_hold_stop(self):
        fifo = os.path.join(self.tmp, "stuck.log")
        os.mkfifo(fifo)                                      # 没有读端：打开写会一直卡住
        p = egress_proxy.EgressProxy([HOST], env={}, log_path=fifo, connect=self.to_echo,
                                     system_proxy_run=lambda *a, **k: subprocess.CompletedProcess(a, 0, ""))
        p.start()
        live = socket.create_connection(("127.0.0.1", p.port), timeout=5)
        live.sendall(b"GET / HTTP/1.1\r\n\r\n")         # 触发一条拒绝日志 → 写日志卡住
        time.sleep(0.3)
        start = time.monotonic()
        p.stop()
        self.assertLess(time.monotonic() - start, egress_proxy.STOP_GRACE + 1)
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", p.port), timeout=2).close()
        reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)  # 放开卡住的写，让线程结束
        time.sleep(0.3)
        os.close(reader)
        live.close()

    def test_unicode_line_separators_escaped(self):
        self.assertEqual(egress_proxy._clean("a\x85b\u2028c\nd"), "a\\u0085b\\u2028c\\u000ad")

    def test_send_has_a_deadline_and_honours_stop(self):
        """对端不读：发送到期限就停（不会卡住）；停止信号也能打断。"""
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        a.setblocking(False)
        start = time.monotonic()
        with self.assertRaises(TimeoutError):
            egress_proxy._send_all(a, b"x" * (8 << 20), time.monotonic() + 1, threading.Event())
        self.assertLess(time.monotonic() - start, 3)
        stop = threading.Event()
        threading.Timer(0.3, stop.set).start()
        start = time.monotonic()
        with self.assertRaises(egress_proxy._Stopping):
            egress_proxy._send_all(a, b"x" * (8 << 20), time.monotonic() + 30, stop)
        self.assertLess(time.monotonic() - start, 3)

    def test_stop_racing_new_connections(self):
        p = self.proxy(connect=self.to_echo)
        port, errors = p.port, []

        def hammer():
            for _ in range(20):
                try:
                    s = socket.create_connection(("127.0.0.1", port), timeout=2)
                    s.sendall(f"CONNECT {HOST}:443 HTTP/1.1\r\n\r\n".encode())
                    s.close()
                except OSError:
                    pass
        workers = [threading.Thread(target=hammer) for _ in range(4)]
        for w in workers:
            w.start()
        time.sleep(0.05)
        try:
            p.stop()
        except Exception as exc:   # noqa: BLE001  停止本身不能出错
            errors.append(exc)
        for w in workers:
            w.join()
        self.assertEqual(errors, [])
        deadline = time.monotonic() + 8
        while p._threads and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(p._threads, set())

    def test_stop_closes_the_port(self):
        p = self.proxy(connect=self.to_echo)
        port = p.port
        p.stop()
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=2).close()
        self.assertEqual(p.describe()["port"], port)        # 停掉之后仍能描述（回执里用）

    def test_guard_plan_env_points_tools_at_the_proxy_only(self):
        p = self.proxy(connect=self.to_echo)
        plan = write_guard.GuardPlan(kind="seatbelt", tmp="/t", proxy=p)
        env = plan.env({"HTTPS_PROXY": "http://127.0.0.1:7890", "NO_PROXY": "*", "no_proxy": "x", "KEEP": "1"})
        for var in egress_proxy.PROXY_ENV:
            self.assertEqual(env[var], p.url)
        self.assertNotIn("NO_PROXY", env)
        self.assertNotIn("no_proxy", env)
        self.assertEqual(env["KEEP"], "1")
        bare = write_guard.GuardPlan(kind="seatbelt", tmp="/t").env({"HTTPS_PROXY": "x", "ALL_PROXY": "y"})
        self.assertFalse(set(egress_proxy.PROXY_ENV) & set(bare))


CLIENT = r"""
import json, socket, sys
spec = json.loads(sys.argv[1])
def dial(port):
    s = socket.socket(); s.settimeout(3)
    try:
        s.connect(("127.0.0.1", port)); return s
    except OSError as e:
        return e.errno
out = {}
s = dial(spec["proxy"])
if isinstance(s, int):
    out["proxy"] = s
else:
    s.sendall(("CONNECT %s HTTP/1.1\r\n\r\n" % spec["target"]).encode())
    head = s.recv(1024).split(b"\r\n")[0].decode()
    out["proxy"] = head
    if " 200 " in head + " ":
        hello = bytes.fromhex(spec["hello"]); s.sendall(hello)
        got = b""
        while len(got) < len(hello):
            chunk = s.recv(4096)
            if not chunk: break
            got += chunk
        out["echo"] = got == hello
d = dial(spec["echo"])
out["direct"] = d if isinstance(d, int) else 0
print(json.dumps(out))
"""


@unittest.skipUnless(USABLE, WHY)
class ProxyUnderSeatbelt(unittest.TestCase):
    """真实 sandbox-exec：沙箱里只能经代理到达登记的主机；直连本机服务被拒。"""

    def setUp(self):
        self.real = os.path.realpath(tempfile.mkdtemp(prefix="ab-egress-sb-"))
        self.addCleanup(shutil.rmtree, self.real, True)
        self.project = os.path.join(self.real, "project")
        self.tmp = os.path.join(self.real, "rounds", "01", "tmp")
        os.makedirs(self.project)
        os.makedirs(self.tmp, 0o700)
        self.echo = Echo()
        self.addCleanup(self.echo.close)
        self.proxy = egress_proxy.EgressProxy([HOST], env={}, connect=lambda h, p: socket.create_connection(
            ("127.0.0.1", self.echo.port)), system_proxy_run=lambda *a, **k: subprocess.CompletedProcess(a, 0, ""))
        self.proxy.start()
        self.addCleanup(self.proxy.stop)
        self.profile = seatbelt.build_profile([self.project, self.tmp], proxy_port=self.proxy.port)

    def run_client(self, target):
        spec = {"proxy": self.proxy.port, "echo": self.echo.port, "target": target, "hello": HELLO.hex()}
        p = subprocess.run(seatbelt.wrap([sys.executable, "-I", "-S", "-B", "-c", CLIENT, json.dumps(spec)],
                                         self.profile), capture_output=True, text=True, env=dict(os.environ, TMPDIR=self.tmp))
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def test_only_registered_host_through_proxy(self):
        out = self.run_client(f"{HOST}:443")
        self.assertEqual(out["proxy"], "HTTP/1.1 200 Connection Established")
        self.assertTrue(out["echo"])
        self.assertEqual(out["direct"], 1)                  # 直连本机服务：EPERM
        out = self.run_client("evil.example.com:443")
        self.assertEqual(out["proxy"], "HTTP/1.1 403 Forbidden")

    def test_only_ipv4_tcp_to_the_proxy_port(self):
        """策略用 remote tcp4：同一端口上的 IPv6 TCP、UDP 都被拒（`remote ip` 会一起放行）。"""
        port = self.proxy.port
        extra = []
        try:
            t6 = socket.socket(socket.AF_INET6)
            t6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            t6.bind(("::1", port))
            t6.listen()
            extra.append(t6)
        except OSError:
            self.skipTest("本机没有 IPv6 回环")
        u4 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        u4.bind(("127.0.0.1", port))
        extra.append(u4)
        self.addCleanup(lambda: [x.close() for x in extra])
        code = ("import socket, json\n"
                "def t(fam, typ, addr):\n"
                "    s = socket.socket(fam, typ); s.settimeout(2)\n"
                "    try:\n"
                "        s.connect(addr)\n"
                "        if typ == socket.SOCK_DGRAM: s.send(b'x')\n"
                "        return 0\n"
                "    except OSError as e: return e.errno\n"
                f"print(json.dumps([t(socket.AF_INET6, socket.SOCK_STREAM, ('::1', {port})),"
                f" t(socket.AF_INET, socket.SOCK_DGRAM, ('127.0.0.1', {port}))]))\n")
        p = subprocess.run(seatbelt.wrap([sys.executable, "-I", "-S", "-B", "-c", code], self.profile),
                           capture_output=True, text=True, env=dict(os.environ, TMPDIR=self.tmp))
        self.assertEqual(json.loads(p.stdout), [1, 1], p.stderr)

    def test_preflight_checks_network(self):
        self.assertIsNone(seatbelt.preflight(self.profile, [self.project, self.tmp], os.path.dirname(self.tmp),
                                             proxy_port=self.proxy.port))
        # 策略里没放行代理端口：预检报“连不上出站代理”
        no_proxy = seatbelt.build_profile([self.project, self.tmp])
        with self.assertRaises(BridgeError) as cm:
            seatbelt.preflight(no_proxy, [self.project, self.tmp], os.path.dirname(self.tmp),
                               proxy_port=self.proxy.port)
        self.assertIn("出站代理", cm.exception.message)
        # 策略放行了诱饵端口所在的“全部本机”：预检报网络没拦住
        loose = no_proxy.replace("(deny default)", '(deny default)(allow network-outbound (remote ip "localhost:*"))')
        with self.assertRaises(BridgeError) as cm:
            seatbelt.preflight(loose, [self.project, self.tmp], os.path.dirname(self.tmp))
        self.assertIn("网络没有被拦住", cm.exception.message)

    def test_guard_starts_and_stops_proxy(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            for var in egress_proxy.PROXY_ENV + egress_proxy.NO_PROXY_ENV:
                os.environ.pop(var, None)
            with mock.patch.object(egress_proxy, "_system_proxy", return_value=(None, None)):
                plan = write_guard.SeatbeltGuard().prepare(
                    {"project": self.project, "state": [], "tmp": self.tmp}, os.path.dirname(self.tmp),
                    params={"egress_hosts": (HOST,)})
        port = plan.proxy.port
        self.assertEqual(plan.describe()["egress"]["allow"], [HOST])
        self.assertEqual(plan.env({})["HTTPS_PROXY"], f"http://127.0.0.1:{port}")
        self.assertIn(f'"localhost:{port}"', plan.prefix[2])
        plan.close()
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=2).close()

    def test_failed_preflight_stops_proxy(self):
        started = []
        real_start = egress_proxy.EgressProxy.start

        def start(self_):
            port = real_start(self_)
            started.append(port)
            return port
        with mock.patch.object(egress_proxy.EgressProxy, "start", start), \
                mock.patch.object(seatbelt, "preflight", side_effect=BridgeError("write_guard_unavailable", "x")):
            with self.assertRaises(BridgeError):
                write_guard.SeatbeltGuard().prepare({"project": self.project, "state": [], "tmp": self.tmp},
                                                    os.path.dirname(self.tmp), params={"egress_hosts": (HOST,)})
        self.assertEqual(len(started), 1)
        with self.assertRaises(OSError):                    # 预检失败后代理已经停了
            socket.create_connection(("127.0.0.1", started[0]), timeout=2).close()


if __name__ == "__main__":
    unittest.main()
