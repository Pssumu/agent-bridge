"""出站代理：写入任务里执行方唯一能连的网络出口（沙箱外运行，平台无关）。

沙箱策略只允许执行方连 127.0.0.1:<本代理端口>；本代理只接受 `CONNECT <主机>:443`，主机必须在这个执行方登记的
名单里（例如 opencode → api.deepseek.com），其他一律 403。执行方读得到的内容因此最多只能到达它本来就要连的
模型 API，到不了任意网站，也连不到本机的其他服务。

上游：
- 用户配了代理（桥接进程环境里的 HTTPS_PROXY / https_proxy，或 macOS 系统代理）→ 经它转发（CONNECT 链式），
  Clash 之类的系统代理模式就这样接上；只支持 http:// 代理。PAC 自动配置不支持（提醒后直连）。
- 没配 → 直连；直连时解析结果必须全部是公网地址（拒绝回环、内网、链路本地等），防止经 DNS 指向本机服务。
  TUN 模式的代理工具在网络层接管，直连即可。

隧道里第一个 TLS 记录必须是 ClientHello，且其中的 SNI 必须等于 CONNECT 的主机（防止借同一 CDN 前端去访问别的
服务）；不是 TLS、没有 SNI 或不一致都直接断开。

已知限制（写进 skill 文档；开放“可执行命令”级别之前必须先解决）：
- 隧道里的 HTTP Host 头在 TLS 加密之内，不终止 TLS 就无法核对，同一前端是否允许 SNI / Host 不一致取决于服务方；
- 被放行的主机本身也是一条出口：拿着别的账号的 API key，也能把数据发到同一个服务。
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
CONNECT_RE = re.compile(r"^CONNECT ([A-Za-z0-9.-]{1,253}):([0-9]{1,5}) HTTP/1\.[01]$")
STATUS_200_RE = re.compile(r"^HTTP/1\.[01] 200( .*)?$")
SEND_TIMEOUT = 30          # 往一端写数据最多等这么久（对端不读时不会永远卡住）
STOP_GRACE = 5             # stop() 回收线程的总期限
CLIENT_HELLO_LIMIT = 16384


class ProxyConfigError(Exception):
    """用户的上游代理配置写错了（不含凭据）。"""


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
    try:
        parts = urlsplit(url if "://" in url else "http://" + url)
        hostname, port, scheme = parts.hostname, parts.port, parts.scheme
    except ValueError:
        raise ProxyConfigError(f"代理设置（{source}）的地址格式不对，请检查 HTTPS_PROXY 等变量") from None
    if scheme != "http" or not hostname or not port:
        return None, f"[proxy_unsupported] 只支持 http:// 形式、带端口的上游代理，忽略：{scheme}://{hostname}"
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
        if not _is_public(ipaddress.ip_address(sockaddr[0].split("%")[0])):
            raise PermissionError(f"{host} 解析到非公网地址 {sockaddr[0]}")
        addrs.append((family, sockaddr))
    if not addrs:
        raise OSError(f"{host} 没有可用地址")
    return addrs


def _is_public(ip):
    """公网单播地址。IPv4 映射的 IPv6 按内嵌的 IPv4 判断；IPv6 站点本地（fec0::/10）明确拒绝。"""
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.version == 6 and ip.is_site_local:
        return False
    return ip.is_global and not ip.is_multicast


def _read_head(sock, deadline):
    data = b""
    while b"\r\n\r\n" not in data:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("请求头超时")
        sock.settimeout(left)
        chunk = sock.recv(1024)
        if not chunk:
            raise ConnectionError("连接提前关闭")
        data += chunk
        if len(data) > HEAD_LIMIT:
            raise ValueError("请求头太大")
    if time.monotonic() > deadline:
        raise TimeoutError("请求头超时")
    head, _, rest = data.partition(b"\r\n\r\n")
    return head.decode("latin-1"), rest


def client_hello_sni(data):
    """从 TLS ClientHello 里取 SNI（server_name）。不是 ClientHello、没有 SNI、格式不对 → None；
    数据还不够 → raise ValueError("short")。"""
    if len(data) < 5:
        raise ValueError("short")
    if data[0] != 0x16:                       # handshake
        return None
    rec_len = int.from_bytes(data[3:5], "big")
    if len(data) < 5 + rec_len:
        raise ValueError("short")
    body = data[5:5 + rec_len]
    try:
        if body[0] != 0x01:                   # client_hello
            return None
        pos = 4 + 2 + 32                      # 类型 + 长度(3) + 版本(2) + random(32)
        pos += 1 + body[pos]                  # session id
        pos += 2 + int.from_bytes(body[pos:pos + 2], "big")   # cipher suites
        pos += 1 + body[pos]                  # compression
        end = pos + 2 + int.from_bytes(body[pos:pos + 2], "big")
        pos += 2
        while pos + 4 <= end:
            etype = int.from_bytes(body[pos:pos + 2], "big")
            elen = int.from_bytes(body[pos + 2:pos + 4], "big")
            ext = body[pos + 4:pos + 4 + elen]
            pos += 4 + elen
            if etype == 0:                    # server_name
                if ext[2] != 0:               # host_name
                    return None
                nlen = int.from_bytes(ext[3:5], "big")
                return ext[5:5 + nlen].decode("ascii")
    except (IndexError, UnicodeDecodeError):
        return None
    return None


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
        self._port = None
        self._threads = []
        self._conns = set()        # 正在用的 socket（stop 时主动关闭）
        self._lock = threading.Lock()
        self._active = 0
        self._stopping = threading.Event()
        self.upstreams = {}
        for host in sorted(self.allow):
            up, warns = resolve_upstream(host, self.env, system_proxy_run)   # 配置写错 → ProxyConfigError
            self.upstreams[host] = up
            self.warnings += [w for w in warns if w not in self.warnings]

    # ---------------------------------------------------------------- 生命周期

    def start(self):
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(MAX_CONNECTIONS)
        self._sock.settimeout(0.5)
        self._port = self._sock.getsockname()[1]   # 停掉之后 describe() 仍能报出用过的端口
        t = threading.Thread(target=self._accept_loop, name="agent-bridge-egress", daemon=True)
        t.start()
        self._threads.append(t)
        return self.port

    @property
    def port(self):
        return self._port

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def stop(self):
        """停止接受新连接，主动关闭所有现有连接，在 STOP_GRACE 秒内回收线程。可以重复调用。"""
        self._stopping.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        with self._lock:
            conns = list(self._conns)
        for s in conns:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass
        deadline = time.monotonic() + STOP_GRACE
        for t in list(self._threads):
            t.join(timeout=max(0, deadline - time.monotonic()))

    def _track(self, s):
        with self._lock:
            self._conns.add(s)
        if self._stopping.is_set():   # stop() 已经开始：别留下没人关的连接
            s.close()
            raise ConnectionError("代理正在停止")
        return s

    def describe(self):
        return {"allow": sorted(self.allow), "port": self._port,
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
                self._conns.add(client)
            t = threading.Thread(target=self._serve, args=(client,), daemon=True)
            with self._lock:
                self._threads.append(t)
            t.start()

    def _serve(self, client):
        upstream = None
        try:
            try:
                head, rest = _read_head(client, time.monotonic() + HEAD_TIMEOUT)
            except (OSError, ValueError, ConnectionError):
                return
            first = head.split("\r\n", 1)[0]
            match = CONNECT_RE.match(first)
            target = match.group(1) + ":" + match.group(2) if match else first[:80]
            host = normalize_host(match.group(1)) if match else None
            if not match or int(match.group(2)) != 443 or host not in self.allow:
                self._log("deny", target, "only CONNECT <registered host>:443 is allowed")
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                return
            try:
                upstream = self._track(self._open_upstream(host))
            except PermissionError as exc:
                self._log("deny", target, str(exc))
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                return
            except (OSError, ValueError, ConnectionError) as exc:
                self._log("deny", target, f"upstream failed: {type(exc).__name__}")
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
                return
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            try:
                hello = self._read_client_hello(client, rest)
            except (OSError, ValueError):
                hello = None
            sni = None
            if hello is not None:
                try:
                    sni = client_hello_sni(hello)
                except ValueError:
                    sni = None
            if normalize_host(sni) != host:
                self._log("deny", target, f"TLS SNI {sni!r} does not match")
                return
            self._log("allow", target)
            upstream.settimeout(SEND_TIMEOUT)
            upstream.sendall(hello)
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
                self._conns.discard(client)
                if upstream is not None:
                    self._conns.discard(upstream)

    @staticmethod
    def _read_client_hello(client, data):
        """读到一个完整的 TLS 记录（ClientHello 所在的那个）为止。"""
        deadline = time.monotonic() + HEAD_TIMEOUT
        while True:
            try:
                client_hello_sni(data)
                return data
            except ValueError:
                pass
            if len(data) > CLIENT_HELLO_LIMIT:
                raise ValueError("ClientHello 太大")
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("等 ClientHello 超时")
            client.settimeout(left)
            chunk = client.recv(4096)
            if not chunk:
                raise ConnectionError("连接提前关闭")
            data += chunk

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
            status = head.split("\r\n", 1)[0]
            if not STATUS_200_RE.match(status):
                raise ConnectionError(f"上游代理没有建立隧道：{status[:40]!r}")
            if rest:
                raise ConnectionError("上游代理在建立隧道时多发了数据")
            s.settimeout(None)
            return s
        except BaseException:
            s.close()
            raise

    def _relay(self, a, b):
        """双向转发。读用 select（每秒看一次停止信号和空闲期限），写有 SEND_TIMEOUT：对端不读也不会永远卡住；
        stop() 关闭 socket 后 select / recv / sendall 都会出错返回。"""
        a.settimeout(SEND_TIMEOUT)
        b.settimeout(SEND_TIMEOUT)
        peers = {a: b, b: a}
        last = time.monotonic()
        while not self._stopping.is_set():
            try:
                ready, _, _ = select.select([a, b], [], [], 1.0)
            except (OSError, ValueError):
                return
            if not ready:
                if time.monotonic() - last > IDLE_TIMEOUT:
                    return
                continue
            for s in ready:
                try:
                    data = s.recv(65536)
                    if not data:
                        return
                    last = time.monotonic()
                    peers[s].sendall(data)
                except OSError:
                    return
