"""出站代理：写入任务里执行方唯一能连的网络出口（沙箱外运行，平台无关）。

沙箱策略只允许执行方连 127.0.0.1:<本代理端口>；本代理只接受 `CONNECT <主机>:443`，主机必须在这个执行方登记的
名单里（例如 opencode → api.deepseek.com），其他一律 403。执行方读得到的内容因此最多只能到达它本来就要连的
模型 API，到不了任意网站，也连不到本机的其他服务。

上游：
- 用户配了代理（桥接进程环境里的 HTTPS_PROXY / https_proxy，或 macOS 系统代理）→ 经它转发（CONNECT 链式），
  Clash 之类的系统代理模式就这样接上；只支持 http:// 代理。PAC 自动配置不支持（提醒后直连）。
- 没配 → 直连；直连时解析结果必须全部是公网地址（拒绝回环、内网、链路本地等），防止经 DNS 指向本机服务。
  TUN 模式的代理工具在网络层接管，直连即可。

已知限制：被放行的主机本身也是一条出口——拿着别的账号的 API key 也能把数据发到同一个服务。
"""

import base64
import ipaddress
import os
import re
import select
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

HEAD_LIMIT = 8192
HEAD_TIMEOUT = 10
CONNECT_TIMEOUT = 15
IDLE_TIMEOUT = 600        # 一条隧道两个方向都没有数据超过这么久就关掉（流式回复会持续有数据）
MAX_CONNECTIONS = 32
PROXY_ENV = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")
NO_PROXY_ENV = ("NO_PROXY", "no_proxy")
HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$")


@dataclass(frozen=True)
class Upstream:
    host: str
    port: int
    auth: str = None        # "user:pass"（不写日志、不进记录）
    source: str = ""        # env / system

    def describe(self):
        return {"source": self.source, "proxy": f"{self.host}:{self.port}", "auth": bool(self.auth)}


def normalize_host(host):
    host = (host or "").strip().lower().rstrip(".")
    return host if HOST_RE.match(host) else None


def _parse_proxy_url(url, source):
    parts = urlsplit(url if "://" in url else "http://" + url)
    if parts.scheme != "http" or not parts.hostname or not parts.port:
        return None, f"[proxy_unsupported] 只支持 http:// 形式、带端口的上游代理，忽略：{parts.scheme}://{parts.hostname}"
    auth = None
    if parts.username is not None:
        auth = f"{unquote(parts.username)}:{unquote(parts.password or '')}"
    return Upstream(parts.hostname, parts.port, auth, source), None


def _no_proxy_match(host, env):
    for var in NO_PROXY_ENV:
        for item in (env.get(var) or "").split(","):
            item = item.strip().lower().lstrip(".")
            if item == "*" or (item and (host == item or host.endswith("." + item))):
                return True
    return False


def _system_proxy(run=subprocess.run):
    """macOS 系统代理（scutil --proxy）。返回 (Upstream 或 None, 提醒或 None)。"""
    if sys.platform != "darwin":
        return None, None
    try:
        out = run(["/usr/sbin/scutil", "--proxy"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None, None
    values = dict(re.findall(r"^\s*(\w+)\s*:\s*(\S+)\s*$", out, re.M))
    if values.get("HTTPSEnable") == "1" and values.get("HTTPSProxy") and values.get("HTTPSPort", "").isdigit():
        return Upstream(values["HTTPSProxy"], int(values["HTTPSPort"]), None, "system"), None
    if values.get("ProxyAutoConfigEnable") == "1":
        return None, ("[proxy_pac_unsupported] 系统代理用的是 PAC 自动配置，agent-bridge 不支持，改为直连；"
                      "连不上模型 API 时请改用固定代理地址（HTTPS_PROXY）或代理工具的 TUN 模式")
    return None, None


def resolve_upstream(host, env=None, run=subprocess.run):
    """给目标主机选上游：环境变量 → macOS 系统代理 → 直连。返回 (Upstream 或 None, [提醒])。"""
    env = os.environ if env is None else env
    if _no_proxy_match(host, env):
        return None, []
    for var in PROXY_ENV[:2] + PROXY_ENV[4:]:   # HTTPS_PROXY / https_proxy / ALL_PROXY / all_proxy
        if env.get(var):
            up, warn = _parse_proxy_url(env[var], "env")
            if up:
                return up, []
            return None, [warn]
    up, warn = _system_proxy(run)
    return up, [warn] if warn else []


def _public_addresses(host, port, resolve=socket.getaddrinfo):
    infos = resolve(host, port, type=socket.SOCK_STREAM)
    addrs = []
    for family, _t, _p, _c, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0].split("%")[0])
        if not ip.is_global or ip.is_multicast:
            raise PermissionError(f"{host} 解析到非公网地址 {ip}")
        addrs.append((family, sockaddr))
    if not addrs:
        raise OSError(f"{host} 没有可用地址")
    return addrs


def _read_head(sock, deadline):
    data = b""
    while b"\r\n\r\n" not in data:
        sock.settimeout(max(0.1, deadline - time.monotonic()))
        chunk = sock.recv(1024)
        if not chunk:
            raise ConnectionError("连接提前关闭")
        data += chunk
        if len(data) > HEAD_LIMIT:
            raise ValueError("请求头太大")
    head, _, rest = data.partition(b"\r\n\r\n")
    return head.decode("latin-1"), rest


class EgressProxy:
    def __init__(self, allow_hosts, env=None, log_path=None, resolve=socket.getaddrinfo,
                 system_proxy_run=subprocess.run, connect=None):
        self.allow = {h for h in (normalize_host(x) for x in allow_hosts) if h}
        if not self.allow:
            raise ValueError("出站代理的放行名单是空的")
        self.env = dict(os.environ if env is None else env)
        self.log_path = log_path
        self.resolve = resolve
        self.system_proxy_run = system_proxy_run
        self.connect = connect            # 测试用：替换“连上游”的实现，签名 (host, port) -> socket
        self.warnings = []
        self.stats = {"allowed": 0, "denied": 0}
        self._sock = None
        self._threads = []
        self._lock = threading.Lock()
        self._active = 0
        self._stopping = threading.Event()
        self.upstreams = {}
        for host in sorted(self.allow):
            up, warns = resolve_upstream(host, self.env, system_proxy_run)
            self.upstreams[host] = up
            self.warnings += [w for w in warns if w not in self.warnings]

    # ---------------------------------------------------------------- 生命周期

    def start(self):
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(MAX_CONNECTIONS)
        self._sock.settimeout(0.5)
        t = threading.Thread(target=self._accept_loop, name="agent-bridge-egress", daemon=True)
        t.start()
        self._threads.append(t)
        return self.port

    @property
    def port(self):
        return self._sock.getsockname()[1]

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def stop(self):
        self._stopping.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        for t in list(self._threads):
            t.join(timeout=2)

    def describe(self):
        return {"allow": sorted(self.allow), "port": self.port if self._sock else None,
                "upstream": {h: (u.describe() if u else {"source": "direct"}) for h, u in self.upstreams.items()},
                "log": self.log_path}

    # ---------------------------------------------------------------- 处理

    def _log(self, decision, target, reason=""):
        with self._lock:
            self.stats["allowed" if decision == "allow" else "denied"] += 1
            if self.log_path:
                try:
                    with open(self.log_path, "a", encoding="utf-8") as fh:
                        fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {decision} {target} {reason}".rstrip() + "\n")
                except OSError:
                    pass

    def _accept_loop(self):
        while not self._stopping.is_set():
            try:
                client, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with self._lock:
                if self._active >= MAX_CONNECTIONS:
                    client.close()
                    continue
                self._active += 1
            t = threading.Thread(target=self._serve, args=(client,), daemon=True)
            t.start()

    def _serve(self, client):
        upstream = None
        try:
            try:
                head, rest = _read_head(client, time.monotonic() + HEAD_TIMEOUT)
            except (OSError, ValueError, ConnectionError):
                return
            first = head.split("\r\n", 1)[0]
            parts = first.split()
            if len(parts) != 3 or parts[0].upper() != "CONNECT":
                self._log("deny", parts[1] if len(parts) > 1 else "?", "only CONNECT is allowed")
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                return
            host, sep, port = parts[1].rpartition(":")
            host = normalize_host(host)
            if not sep or not port.isdigit() or int(port) != 443 or host not in self.allow:
                self._log("deny", parts[1], "host or port not allowed")
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                return
            try:
                upstream = self._open_upstream(host)
            except PermissionError as exc:
                self._log("deny", parts[1], str(exc))
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                return
            except (OSError, ValueError, ConnectionError) as exc:
                self._log("deny", parts[1], f"upstream failed: {type(exc).__name__}")
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
                return
            self._log("allow", parts[1])
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            if rest:
                upstream.sendall(rest)
            self._relay(client, upstream)
        finally:
            for s in (client, upstream):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass
            with self._lock:
                self._active -= 1

    def _open_upstream(self, host):
        if self.connect:
            return self.connect(host, 443)
        up = self.upstreams.get(host)
        if up is None:
            last = None
            for family, sockaddr in _public_addresses(host, 443, self.resolve):
                s = socket.socket(family, socket.SOCK_STREAM)
                s.settimeout(CONNECT_TIMEOUT)
                try:
                    s.connect(sockaddr)
                    s.settimeout(None)
                    return s
                except OSError as exc:
                    last = exc
                    s.close()
            raise last or OSError("连不上")
        s = socket.create_connection((up.host, up.port), timeout=CONNECT_TIMEOUT)
        try:
            req = f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n"
            if up.auth:
                req += "Proxy-Authorization: Basic " + base64.b64encode(up.auth.encode()).decode() + "\r\n"
            s.sendall((req + "\r\n").encode("latin-1"))
            head, rest = _read_head(s, time.monotonic() + CONNECT_TIMEOUT)
            status = head.split("\r\n", 1)[0].split()
            if len(status) < 2 or status[1] != "200":
                raise ConnectionError(f"上游代理拒绝：{' '.join(status[:2])}")
            if rest:
                raise ConnectionError("上游代理在建立隧道时多发了数据")
            s.settimeout(None)
            return s
        except BaseException:
            s.close()
            raise

    def _relay(self, a, b):
        a.setblocking(False)
        b.setblocking(False)
        peers = {a: b, b: a}
        last = time.monotonic()
        while not self._stopping.is_set():
            ready, _, _ = select.select([a, b], [], [], 1.0)
            if not ready:
                if time.monotonic() - last > IDLE_TIMEOUT:
                    return
                continue
            for s in ready:
                try:
                    data = s.recv(65536)
                except BlockingIOError:
                    continue
                except OSError:
                    return
                if not data:
                    return
                last = time.monotonic()
                try:
                    peers[s].setblocking(True)
                    peers[s].sendall(data)
                    peers[s].setblocking(False)
                except OSError:
                    return
