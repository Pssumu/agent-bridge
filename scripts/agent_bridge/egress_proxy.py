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
import errno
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


class _Stopping(Exception):
    """代理正在停止：中止当前连接（和普通连接失败分开，不会被当成“换下一个地址再试”）。"""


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


def _public_addresses(infos, host):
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


POLL = 0.2   # 读写都用 select 轮询这么久一次：macOS 上从别的线程关闭 socket 唤醒不了阻塞中的 recv / send


def _wait(sock, deadline, stopping, write=False):
    """等 sock 可读（或可写），每 POLL 秒检查一次停止信号和期限。停止 → _Stopping；超时 → TimeoutError。"""
    while True:
        if stopping is not None and stopping.is_set():
            raise _Stopping()
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("等待超时")
        try:
            r, w, _x = select.select([] if write else [sock], [sock] if write else [], [], min(POLL, left))
        except (OSError, ValueError):
            raise ConnectionError("连接已关闭") from None
        if r or w:
            return


def _recv(sock, deadline, stopping, size=4096):
    _wait(sock, deadline, stopping)
    return sock.recv(size)


def _send_all(sock, data, deadline, stopping):
    """限时、可被停止打断的发送（套接字保持非阻塞）：处理短写、BlockingIOError、零字节发送。"""
    view = memoryview(data)
    while view:
        _wait(sock, deadline, stopping, write=True)
        try:
            sent = sock.send(view)
        except BlockingIOError:
            continue
        if sent == 0:
            raise ConnectionError("对端关闭了连接")
        view = view[sent:]


def _read_head(sock, deadline, stopping=None):
    data = b""
    sock.setblocking(False)
    while b"\r\n\r\n" not in data:
        try:
            chunk = _recv(sock, deadline, stopping, 1024)
        except BlockingIOError:
            continue
        if not chunk:
            raise ConnectionError("连接提前关闭")
        data += chunk
        if len(data) > HEAD_LIMIT:
            raise ValueError("请求头太大")
    if time.monotonic() > deadline:
        raise TimeoutError("请求头超时")
    head, _, rest = data.partition(b"\r\n\r\n")   # 套接字保持非阻塞：之后的读写都走限时函数
    return head.decode("latin-1"), rest


ECH_EXTENSION = 0xFE0D       # encrypted_client_hello（RFC 9849）：真实服务名在加密的内层，外层 SNI 证明不了什么


class _Cursor:
    def __init__(self, data):
        self.data, self.pos = data, 0

    def take(self, n):
        if n < 0 or self.pos + n > len(self.data):
            raise IndexError("越界")
        out = self.data[self.pos:self.pos + n]
        self.pos += n
        return out

    def num(self, n):
        return int.from_bytes(self.take(n), "big")

    def left(self):
        return len(self.data) - self.pos


def client_hello_sni(data):
    """从隧道开头的字节里取 TLS ClientHello 的 SNI。
    按握手消息声明的长度把分散在多个 TLS 记录里的 ClientHello 重组，逐层校验记录、消息、扩展和 SNI 列表的边界。
    数据还不够 → raise ValueError("short")；不是 ClientHello、结构不对、没有或有多个 host_name、带 ECH 扩展、
    扩展重复 → None。"""
    pos, hs = 0, b""
    while True:
        if len(data) < pos + 5:
            raise ValueError("short")
        rtype, rlen = data[pos], int.from_bytes(data[pos + 3:pos + 5], "big")
        if rtype != 0x16 or rlen == 0 or rlen > 16384:
            return None
        if len(data) < pos + 5 + rlen:
            raise ValueError("short")
        hs += data[pos + 5:pos + 5 + rlen]
        pos += 5 + rlen
        if len(hs) >= 4:
            if hs[0] != 0x01:
                return None
            mlen = int.from_bytes(hs[1:4], "big")
            if mlen == 0 or mlen > CLIENT_HELLO_LIMIT:
                return None
            if len(hs) >= 4 + mlen:
                if len(hs) != 4 + mlen:      # 同一批记录里 ClientHello 后面还夹着别的握手消息：不认
                    return None
                break
        if pos > CLIENT_HELLO_LIMIT + 5 * 8:
            return None
    try:
        c = _Cursor(hs[4:])
        c.take(2 + 32)                       # 版本 + random
        c.take(c.num(1))                     # session id
        suites = c.num(2)
        if suites == 0 or suites % 2:
            return None
        c.take(suites)
        methods = c.num(1)                   # compression methods
        if methods == 0:
            return None
        c.take(methods)
        if c.left() == 0:
            return None                      # 没有扩展：没有 SNI
        ext_total = c.num(2)
        if ext_total != c.left():
            return None
        seen, sni = set(), None
        while c.left():
            etype, elen = c.num(2), c.num(2)
            body = _Cursor(c.take(elen))
            if etype in seen:
                return None
            seen.add(etype)
            if etype == ECH_EXTENSION:
                return None
            if etype == 0:
                if body.num(2) != body.left():
                    return None
                names = []
                while body.left():
                    ntype, name = body.num(1), body.take(body.num(2))
                    if ntype == 0:
                        names.append(name)
                if len(names) != 1:
                    return None
                sni = names[0].decode("ascii")
        return sni
    except (IndexError, UnicodeDecodeError):
        return None


def _clean(text):
    """写日志前转义控制字符和 Unicode 行分隔符（C0、DEL、C1 如 U+0085、U+2028/2029），一条决定只占一行。"""
    return re.sub("[\x00-\x1f\x7f-\x9f\u2028\u2029]", lambda m: "\\u%04x" % ord(m.group()), str(text))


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
        self._threads = set()      # 已启动、还没结束的线程（stop 时等待）
        self._conns = set()        # 正在用的 socket（stop 时主动关闭）
        self._lock = threading.Lock()       # 只管连接 / 线程登记，里面不做 I/O
        self._log_lock = threading.Lock()   # 只管日志文件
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
        self._spawn(self._accept_loop)
        return self.port

    def _spawn(self, target, *args):
        """在锁里登记并启动线程：stop() 只会看到已经启动的线程；停止开始后不再起新线程。"""
        with self._lock:
            if self._stopping.is_set():
                return False
            t = threading.Thread(target=self._run_thread, args=(target, args), daemon=True)
            t.start()
            self._threads.add(t)
            return True

    def _run_thread(self, target, args):
        try:
            target(*args)
        finally:
            with self._lock:
                self._threads.discard(threading.current_thread())

    @property
    def port(self):
        return self._port

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def stop(self):
        """停止接受新连接，主动关闭所有现有连接，在 STOP_GRACE 秒内回收线程。可以重复调用。
        期限从进入 stop() 起算；日志写入卡住不会挡住关闭连接（日志不在生命周期锁里）。"""
        deadline = time.monotonic() + STOP_GRACE
        self._stopping.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        with self._lock:
            conns = list(self._conns)
            self._conns.clear()   # 下面逐个关掉；处理线程之后的 discard 是空操作
        for s in conns:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass
        with self._lock:
            threads = list(self._threads)
        for t in threads:
            if t is not threading.current_thread():
                t.join(timeout=max(0, deadline - time.monotonic()))

    def _track(self, s):
        """登记一个 socket（在它发起连接之前），stop() 会主动关闭它。停止已经开始就直接关掉。"""
        with self._lock:
            stopping = self._stopping.is_set()
            if not stopping:
                self._conns.add(s)
        if stopping:
            s.close()
            raise _Stopping()
        return s

    def _untrack(self, s):
        with self._lock:
            self._conns.discard(s)
        try:
            s.close()
        except OSError:
            pass

    def _check_stopping(self):
        if self._stopping.is_set():
            raise _Stopping()

    def _resolve(self, host, port, deadline):
        """限时、可取消的解析：在辅助线程里解析，本线程每 0.2 秒看一次停止信号和期限。
        解析本身取消不了：超时或停止后辅助线程（守护线程、不计入 _threads）等系统调用返回后自行结束。"""
        box = {}
        done = threading.Event()

        def work():
            try:
                box["infos"] = self.resolve(host, port, type=socket.SOCK_STREAM)
            except Exception as exc:   # noqa: BLE001  交回调用线程处理
                box["error"] = exc
            finally:
                done.set()
        threading.Thread(target=work, daemon=True).start()
        while not done.wait(0.2):
            self._check_stopping()
            if time.monotonic() >= deadline:
                raise TimeoutError(f"解析 {host} 超时")
        self._check_stopping()
        if "error" in box:
            raise box["error"] if isinstance(box["error"], OSError) else OSError(str(box["error"]))
        return box["infos"]

    def describe(self):
        return {"allow": sorted(self.allow), "port": self._port,
                "upstream": {h: (u.describe() if u else {"source": "direct"}) for h, u in self.upstreams.items()},
                "log": self.log_path}

    # ---------------------------------------------------------------- 处理

    def _log(self, decision, target, reason=""):
        with self._lock:
            self.stats["allowed" if decision == "allow" else "denied"] += 1
        if self.log_path:
            with self._log_lock:
                try:
                    with open(self.log_path, "a", encoding="utf-8") as fh:
                        fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {decision} {_clean(target)} {_clean(reason)}"
                                 .rstrip() + "\n")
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
                if self._active >= MAX_CONNECTIONS or self._stopping.is_set():
                    client.close()
                    continue
                self._active += 1
                self._conns.add(client)
            if not self._spawn(self._serve, client):
                with self._lock:
                    self._active -= 1
                self._untrack(client)

    def _reply(self, client, data):
        """给客户端发一个短回复（403 / 502）：限时、可被停止打断，发不出去就算了。"""
        try:
            _send_all(client, data, time.monotonic() + 5, self._stopping)
        except (OSError, ConnectionError, TimeoutError, _Stopping):
            pass

    def _serve(self, client):
        client.setblocking(False)   # 从接受连接开始就非阻塞：读写都走限时、可被停止打断的函数
        upstream = None
        try:
            try:
                head, rest = _read_head(client, time.monotonic() + HEAD_TIMEOUT, self._stopping)
            except (OSError, ValueError, ConnectionError):
                return
            first = head.split("\r\n", 1)[0]
            match = CONNECT_RE.match(first)
            target = match.group(1) + ":" + match.group(2) if match else first[:80]
            host = normalize_host(match.group(1)) if match else None
            if not match or int(match.group(2)) != 443 or host not in self.allow:
                self._log("deny", target, "only CONNECT <registered host>:443 is allowed")
                self._reply(client, b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                return
            try:
                upstream = self._open_upstream(host)
            except _Stopping:
                return
            except PermissionError as exc:
                self._log("deny", target, str(exc))
                self._reply(client, b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                return
            except (OSError, ValueError, ConnectionError) as exc:
                self._log("deny", target, f"upstream failed: {type(exc).__name__}")
                self._reply(client, b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
                return
            _send_all(client, b"HTTP/1.1 200 Connection Established\r\n\r\n", time.monotonic() + SEND_TIMEOUT,
                      self._stopping)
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
            _send_all(upstream, hello, time.monotonic() + SEND_TIMEOUT, self._stopping)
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

    def _read_client_hello(self, client, data):
        """读到一个完整的 ClientHello 为止（可轮询、可被停止打断）。"""
        deadline = time.monotonic() + HEAD_TIMEOUT
        client.setblocking(False)
        while True:
            try:
                client_hello_sni(data)
                return data
            except ValueError:
                pass
            if len(data) > CLIENT_HELLO_LIMIT:
                raise ValueError("ClientHello 太大")
            try:
                chunk = _recv(client, deadline, self._stopping)
            except BlockingIOError:
                continue
            if not chunk:
                raise ConnectionError("连接提前关闭")
            data += chunk

    def _dial(self, family, sockaddr, deadline):
        """登记后再连：stop() 能关掉正在建立中的连接。"""
        self._check_stopping()
        s = self._track(socket.socket(family, socket.SOCK_STREAM))
        try:
            # 非阻塞连接，每 0.2 秒看一次停止信号和期限：macOS 上关闭 socket 打断不了阻塞中的 connect
            s.setblocking(False)
            err = s.connect_ex(sockaddr)
            if err not in (0, errno.EINPROGRESS, errno.EALREADY, errno.EWOULDBLOCK):
                raise OSError(err, os.strerror(err))
            while err != 0:
                self._check_stopping()
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError("连上游超时")
                _r, writable, _x = select.select([], [s], [], min(0.2, left))
                if writable:
                    err = s.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                    if err:
                        raise OSError(err, os.strerror(err))
            self._check_stopping()
            return s                       # 保持非阻塞：之后的读写都走限时函数
        except BaseException:
            self._untrack(s)
            raise

    def _open_upstream(self, host):
        """连上游（已登记，stop() 能关）。整个过程（解析、连接、上游 CONNECT）共用 CONNECT_TIMEOUT 总期限。"""
        deadline = time.monotonic() + CONNECT_TIMEOUT
        if self.connect:
            s = self._track(self.connect(host, 443))
            s.setblocking(False)
            return s
        up = self.upstreams.get(host)
        if up is None:
            last = None
            # 逐个尝试已检查过的地址（首个被拒或不通就换下一个）；停止信号（_Stopping）直接中止
            for family, sockaddr in _public_addresses(self._resolve(host, 443, deadline), host):
                try:
                    return self._dial(family, sockaddr, deadline)
                except OSError as exc:
                    last = exc
            raise last or OSError("连不上")
        last, s = None, None
        for family, _t, _p, _c, sockaddr in self._resolve(up.host, up.port, deadline):
            try:
                s = self._dial(family, sockaddr, deadline)
                break
            except OSError as exc:
                last = exc
        if s is None:
            raise last or OSError("连不上上游代理")
        try:
            self._check_stopping()
            req = f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n"
            if up.auth:
                req += "Proxy-Authorization: Basic " + base64.b64encode(up.auth.encode()).decode() + "\r\n"
            _send_all(s, (req + "\r\n").encode("latin-1"), deadline, self._stopping)
            head, rest = _read_head(s, deadline, self._stopping)
            self._check_stopping()
            status = head.split("\r\n", 1)[0]
            if not STATUS_200_RE.match(status):
                raise ConnectionError(f"上游代理没有建立隧道：{status[:40]!r}")
            if rest:
                raise ConnectionError("上游代理在建立隧道时多发了数据")
            return s
        except BaseException:
            self._untrack(s)
            raise

    def _relay(self, a, b):
        """双向转发：读写都用 select 轮询（每 POLL 秒看一次停止信号），写有 SEND_TIMEOUT，空闲超过 IDLE_TIMEOUT 关闭。
        不依赖从别的线程关闭 socket 来唤醒（macOS 上唤醒不了阻塞中的 recv / send）。"""
        a.setblocking(False)
        b.setblocking(False)
        peers = {a: b, b: a}
        last = time.monotonic()
        while not self._stopping.is_set():
            try:
                ready, _, _ = select.select([a, b], [], [], POLL)
            except (OSError, ValueError):
                return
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
                    _send_all(peers[s], data, time.monotonic() + SEND_TIMEOUT, self._stopping)
                except (OSError, ConnectionError, TimeoutError, _Stopping):
                    return
