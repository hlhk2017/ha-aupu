# -*- coding: utf-8 -*-
"""本地抓包模块：不开 Reqable，直接抓微信小程序的奥普令牌。

原理：
  1. 从 Reqable 目录复用其 CA 证书与私钥（capture.bin），给 *.aupu.net
     动态签发证书，本地起一个 HTTPS MITM 代理；其余站点透明转发。
  2. 临时把 Windows 系统代理指向本地代理（带旁路列表，结束后恢复原状）。
  3. 用 weixin://launchapplet/?app_id=... 协议调起小程序，让它产生真实流量。
  4. 在解密后的明文流里扫描奥普 JWT（请求头 Authorization / 登录响应体）。
"""

from __future__ import annotations

import base64
import json
import os
import re
import socket
import socketserver
import ssl
import subprocess
import threading
import time
import zlib

JWT_RE = re.compile(rb"eyJ[A-Za-z0-9_-]{6,}\.eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}")
TARGET_SUFFIX = ".aupu.net"
PROXY_HOST = "127.0.0.1"
DEFAULT_APPID = "wx96dd1fa5e4b53f8a"

_INTERNET_SETTINGS = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"


def _close_key(key) -> None:
    """兼容 winreg.PyHKEY 的关闭方法（Close / close 两种）。"""
    for name in ("Close", "close"):
        fn = getattr(key, name, None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass
            return


def user_appdata() -> str:
    """健壮地定位当前用户的 AppData\\Roaming（环境变量缺失时用 Windows API 兜底）。"""
    v = os.environ.get("APPDATA")
    if v and os.path.isdir(v):
        return v
    # 首选：Windows Known Folder API（最可靠，不依赖环境变量）
    try:
        import ctypes
        from ctypes import wintypes

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        # FOLDERID_RoamingAppData {3EB685DB-65F9-4CF6-A03A-E3EF65729F3D}
        guid = _GUID(
            0x3EB685DB, 0x65F9, 0x4CF6,
            (ctypes.c_ubyte * 8)(0xA0, 0x3A, 0xE3, 0xEF, 0x65, 0x72, 0x9F, 0x3D),
        )
        out = ctypes.c_wchar_p()
        if ctypes.windll.shell32.SHGetKnownFolderPath(
            ctypes.byref(guid), 0, None, ctypes.byref(out)
        ) == 0 and out.value:
            path = out.value
            try:
                ctypes.windll.ole32.CoTaskMemFree(out)
            except Exception:
                pass
            if os.path.isdir(path):
                return path
    except Exception:
        pass
    # 回退：注册表 User Shell Folders
    try:
        import winreg
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        )
        try:
            raw, _ = winreg.QueryValueEx(key, "AppData")
        finally:
            _close_key(key)
        raw = os.path.expandvars(raw)
        if os.path.isdir(raw):
            return raw
    except Exception:
        pass
    # 最后回退：用户目录拼接
    home = os.environ.get("USERPROFILE")
    if not home:
        drv, pth = os.environ.get("HOMEDRIVE"), os.environ.get("HOMEPATH")
        if drv and pth:
            home = drv + pth
    if not home:
        home = os.path.expanduser("~")
    cand = os.path.join(home, "AppData", "Roaming")
    return cand if os.path.isdir(cand) else home


def reqable_ca_paths():
    return os.path.join(user_appdata(), "Reqable", "certificate", "capture.bin")


def load_reqable_ca(log=lambda m: None):
    """返回 (cert_pem: bytes, key_pem: bytes)；失败抛异常。"""
    path = reqable_ca_paths()
    if not os.path.isfile(path):
        raise FileNotFoundError("未找到 Reqable CA 文件: " + path)
    d = json.load(open(path, "r", encoding="utf-8"))
    cert_pem = d["cert"].encode()
    key_pem = d["pkey"].encode()
    log(f"已加载 Reqable CA（{os.path.basename(path)}）")
    return cert_pem, key_pem


def decode_jwt(token: str):
    try:
        p = token.split(".")[1]
        p += "=" * (-len(p) % 4)
        return json.loads(base64.urlsafe_b64decode(p).decode("utf-8"))
    except Exception:
        return None


def scan_jwt_bytes(data: bytes, sink, seen: set) -> None:
    """在明文字节里找奥普令牌 JWT（payload 带 sub/jti/exp），回调 sink(tok, exp)。"""
    for m in JWT_RE.finditer(data):
        tok = m.group(0).decode("ascii", "ignore")
        if tok in seen:
            continue
        seen.add(tok)
        payload = decode_jwt(tok)
        if not payload:
            continue
        exp = payload.get("exp")
        if isinstance(exp, (int, float)) and exp > 0 and payload.get("sub") and payload.get("jti"):
            sink(tok, int(exp))


# ---------------------------------------------------------------------------
# 系统代理开关
# ---------------------------------------------------------------------------
def _state_dir() -> str:
    d = os.path.join(user_appdata(), "AupuTokenSync")
    os.makedirs(d, exist_ok=True)
    return d


def _proxy_marker() -> str:
    return os.path.join(_state_dir(), "proxy_override.json")


def recover_proxy_if_needed(log=lambda m: None) -> bool:
    """程序异常退出后留下的代理设置，启动时自动还原。返回是否做了恢复。"""
    marker = _proxy_marker()
    if not os.path.isfile(marker):
        return False
    try:
        with open(marker, "r", encoding="utf-8") as f:
            backup = json.load(f)
    except Exception:
        backup = {}
    try:
        _restore_registry(backup)
        os.remove(marker)
        log("检测到上次异常退出残留的代理设置，已自动还原为直连")
        return True
    except Exception as e:
        log(f"自动还原代理失败: {e}")
        return False


def _restore_registry(backup: dict) -> None:
    """把注册表代理项还原为备份值（None 表示删除该项）。"""
    import winreg
    key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _INTERNET_SETTINGS, 0, winreg.KEY_ALL_ACCESS)
    try:
        enable = backup.get("ProxyEnable")
        winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, int(enable or 0))
        for n in ("ProxyServer", "ProxyOverride"):
            v = backup.get(n)
            if v is None:
                try:
                    winreg.DeleteValue(key, n)
                except OSError:
                    pass
            else:
                winreg.SetValueEx(key, n, 0, winreg.REG_SZ, v)
    finally:
        _close_key(key)
    SystemProxy._refresh()


class SystemProxy:
    """临时接管 Windows 用户级系统代理，结束后精确恢复（含崩溃兜底）。"""

    def __init__(self, port: int, log=lambda m: None):
        self.port = port
        self.log = log
        self.backup = None
        self.active = False

    def _open(self):
        import winreg
        return winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, _INTERNET_SETTINGS, 0, winreg.KEY_ALL_ACCESS
        )

    def enable(self):
        import winreg
        key = self._open()
        try:
            backup = {"ProxyEnable": None, "ProxyServer": None, "ProxyOverride": None}
            try:
                backup["ProxyEnable"] = winreg.QueryValueEx(key, "ProxyEnable")[0]
            except OSError:
                pass
            for n in ("ProxyServer", "ProxyOverride"):
                try:
                    backup[n] = winreg.QueryValueEx(key, n)[0]
                except OSError:
                    pass
            self.backup = backup
            override = "localhost;127.*;10.*;172.16.*;172.17.*;172.18.*;172.19.*;"
            override += "172.2*.172.3*;192.168.*;<local>"
            winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, 1)
            winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ, f"{PROXY_HOST}:{self.port}")
            winreg.SetValueEx(key, "ProxyOverride", 0, winreg.REG_SZ, override)
        finally:
            _close_key(key)
        self.active = True
        self._refresh()
        # 崩溃兜底：先落盘备份，正常结束会删除
        try:
            with open(_proxy_marker(), "w", encoding="utf-8") as f:
                json.dump(self.backup, f)
        except Exception:
            pass
        import atexit
        atexit.register(self.restore)
        self.log(f"系统代理已指向 {PROXY_HOST}:{self.port}（原状态已备份，异常退出也会自动还原）")

    def restore(self):
        if not self.active:
            return
        try:
            _restore_registry(self.backup or {})
        finally:
            self.active = False
            try:
                if os.path.isfile(_proxy_marker()):
                    os.remove(_proxy_marker())
            except Exception:
                pass
        self.log("系统代理已恢复原状")

    def verify(self, timeout: int = 12) -> bool:
        """用当前系统代理设置实际访问一次，确认网络没有被弄断。"""
        try:
            import urllib.request
            # 显式读取注册表代理，模拟系统行为
            op = urllib.request.build_opener(
                urllib.request.ProxyHandler({"https": f"http://{PROXY_HOST}:{self.port}"})
            )
            req = urllib.request.Request("https://www.baidu.com", method="HEAD")
            with op.open(req, timeout=timeout) as r:
                return 200 <= r.status < 400
        except Exception as e:
            self.log(f"代理通路自检失败: {type(e).__name__}")
            return False

    @staticmethod
    def _refresh():
        try:
            import ctypes
            wininet = ctypes.windll.wininet
            wininet.InternetSetOption(None, 39, None, 0)  # SETTINGS_CHANGED
            wininet.InternetSetOption(None, 37, None, 0)  # REFRESH
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 证书签发
# ---------------------------------------------------------------------------
class LeafCerts:
    def __init__(self, cert_pem: bytes, key_pem: bytes, cache_dir: str, log=lambda m: None):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        self._x509 = x509
        self._hashes = hashes
        self._ec = ec
        self._ca_cert = x509.load_pem_x509_certificate(cert_pem)
        self._ca_key = serialization.load_pem_private_key(key_pem, password=None)
        self._cache = {}
        self._cache_dir = cache_dir
        self._log = log
        os.makedirs(cache_dir, exist_ok=True)

    def pem_files(self, host: str):
        """返回 (certfile, keyfile) 路径，带缓存。"""
        if host in self._cache:
            return self._cache[host]
        x509, hashes, ec = self._x509, self._hashes, self._ec
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(x509.oid.NameOID.COMMON_NAME, host)])
        from datetime import datetime, timedelta, timezone as tz
        now = datetime.now(tz.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(self._ca_cert.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=395))
            .add_extension(
                x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False
            )
            .add_extension(
                x509.BasicConstraints(ca=False, path_length=None), critical=True
            )
            .sign(self._ca_key, hashes.SHA256())
        )
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", host)
        cpath = os.path.join(self._cache_dir, safe + ".crt")
        kpath = os.path.join(self._cache_dir, safe + ".key")
        with open(cpath, "wb") as f:
            f.write(cert.public_bytes(__import__("cryptography").hazmat.primitives.serialization.Encoding.PEM))
        with open(kpath, "wb") as f:
            f.write(key.private_bytes(
                __import__("cryptography").hazmat.primitives.serialization.Encoding.PEM,
                __import__("cryptography").hazmat.primitives.serialization.PrivateFormat.PKCS8,
                __import__("cryptography").hazmat.primitives.serialization.NoEncryption(),
            ))
        self._cache[host] = (cpath, kpath)
        self._log(f"已为 {host} 签发抓包证书")
        return cpath, kpath


# ---------------------------------------------------------------------------
# MITM 代理服务器
# ---------------------------------------------------------------------------
class _Buf:
    """带缓冲的流读取器。"""

    def __init__(self, sock):
        self.sock = sock
        self.buf = b""

    def until(self, pat: bytes, limit=65536):
        while pat not in self.buf:
            if len(self.buf) > limit:
                raise ValueError("header too large")
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("peer closed")
            self.buf += chunk
        i = self.buf.index(pat) + len(pat)
        out, self.buf = self.buf[:i], self.buf[i:]
        return out

    def exact(self, n: int):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("peer closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def rest_now(self):
        out, self.buf = self.buf, b""
        return out


class CaptureServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, port, leaf: LeafCerts, on_token, log):
        self.leaf = leaf
        self.on_token = on_token
        self.log = log
        self.seen = set()
        self.stop_flag = False
        super().__init__((addr, port), _Handler)


def _pump(a: socket.socket, b: socket.socket, sink=None, seen=None):
    """双向之一：a -> b 原样转发；可选扫描明文。"""
    try:
        while True:
            data = a.recv(65536)
            if not data:
                break
            if sink is not None:
                try:
                    scan_jwt_bytes(data, sink, seen)
                except Exception:
                    pass
            b.sendall(data)
    except OSError:
        pass
    finally:
        try:
            b.shutdown(socket.SHUT_WR)
        except OSError:
            pass


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        srv: CaptureServer = self.server
        try:
            self.request.settimeout(20)
            head = _Buf(self.request).until(b"\r\n\r\n").decode("iso-8859-1", "replace")
            line = head.split("\r\n")[0]
            parts = line.split(" ")
            if len(parts) >= 3 and parts[0].upper() == "CONNECT":
                self._do_connect(parts[1], srv)
            else:
                self._do_plain(parts, head, srv)
        except Exception as e:
            srv.log(f"连接处理结束: {type(e).__name__} {e}" if str(e) else f"连接关闭")

    def _do_connect(self, hostport, srv):
        host = hostport.rsplit(":", 1)[0]
        try:
            self.request.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            if host.lower().endswith(TARGET_SUFFIX):
                self._do_mitm(host, hostport, srv)
            else:
                self._do_tunnel(hostport, srv)
        except Exception as e:
            srv.log(f"CONNECT {hostport} 失败: {e}")

    def _do_tunnel(self, hostport, srv):
        """非目标站点：透明转发。"""
        try:
            up = socket.create_connection(hostport.replace(":", " ", 1).split(" ") if False else _split_hostport(hostport), timeout=15)
        except Exception as e:
            self.request.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            return
        t1 = threading.Thread(target=_pump, args=(self.request, up), daemon=True)
        t2 = threading.Thread(target=_pump, args=(up, self.request), daemon=True)
        t1.start(); t2.start()
        t1.join(); t2.join()
        try:
            up.close()
        except OSError:
            pass

    def _do_mitm(self, host, hostport, srv):
        """解密后做纯双向透传，同时在两个方向旁路扫描明文里的 JWT。

        不做 HTTP 报文重组，因此 chunked/keep-alive/大响应都能原样转发，
        不会出现"响应体丢失"导致客户端卡住的问题。
        """
        cfile, kfile = srv.leaf.pem_files(host)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cfile, kfile)
        ctx.set_alpn_protocols(["http/1.1"])
        try:
            csock = ctx.wrap_socket(self.request, server_side=True)
        except Exception as e:
            srv.log(f"TLS 握手失败({host}): {type(e).__name__}")
            return

        port = int(hostport.rsplit(":", 1)[1]) if ":" in hostport else 443
        try:
            up_raw = socket.create_connection((host, port), timeout=20)
            uctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            uctx.check_hostname = True
            uctx.verify_mode = ssl.CERT_REQUIRED
            uctx.load_default_certs()
            uctx.set_alpn_protocols(["http/1.1"])
            usock = uctx.wrap_socket(up_raw, server_hostname=host)
        except Exception as e:
            srv.log(f"连不上上游 {host}:{port}: {type(e).__name__} {e}")
            try:
                csock.close()
            except OSError:
                pass
            return

        sink = lambda tok, exp: srv.on_token(tok, exp, f"MITM:{host}")
        seen = srv.seen

        def _one_way(src_sock, dst_sock):
            """单向转发并旁路扫描；返回后关闭写端。"""
            try:
                while not srv.stop_flag:
                    data = src_sock.recv(65536)
                    if not data:
                        break
                    try:
                        scan_jwt_bytes(data, sink, seen)
                    except Exception:
                        pass
                    dst_sock.sendall(data)
            except (OSError, ssl.SSLError):
                pass
            finally:
                try:
                    dst_sock.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        t_up = threading.Thread(target=_one_way, args=(csock, usock), daemon=True)
        t_down = threading.Thread(target=_one_way, args=(usock, csock), daemon=True)
        t_up.start()
        t_down.start()
        t_up.join()
        t_down.join()
        for sk in (csock, usock):
            try:
                sk.close()
            except OSError:
                pass

    def _do_plain(self, parts, head, srv):
        """普通 http 代理请求（少见）：整体转发+扫描。"""
        try:
            line0 = parts[1]
            if line0.lower().startswith("http://"):
                from urllib.parse import urlsplit
                sp = urlsplit(line0)
                hostport = (sp.hostname, sp.port or 80)
            else:
                return
            up = socket.create_connection(hostport, timeout=15)
            up.sendall(head.encode("iso-8859-1", "replace"))
            scan_jwt_bytes(head.encode("iso-8859-1", "replace"), lambda t, e: srv.on_token(t, e, "MITM:http"), srv.seen)
            t1 = threading.Thread(target=_pump, args=(self.request, up), daemon=True)
            t2 = threading.Thread(target=_pump, args=(up, self.request), daemon=True)
            t1.start(); t2.start(); t1.join(); t2.join()
            up.close()
        except Exception:
            pass

    def log_message(self, *a):  # 静默默认日志
        pass


def _split_hostport(hostport: str):
    if ":" in hostport:
        h, p = hostport.rsplit(":", 1)
        return (h, int(p))
    return (hostport, 443)


# ---------------------------------------------------------------------------
# 一键流程
# ---------------------------------------------------------------------------
def launch_applet(appid: str = DEFAULT_APPID) -> str:
    """通过 weixin://launchapplet 协议直接拉起已安装的小程序。

    注意：必须用 launchapplet/?app_id=... 形式；
    旧写法 dl/business/?appid=... 需要 ticket，会打开"无法访问"的错误页。
    """
    uri = f"weixin://launchapplet/?app_id={appid}"
    subprocess.Popen(
        ["powershell", "-NoProfile", "-Command", f"Start-Process '{uri}'"],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return uri


def _count_runtime() -> int:
    """统计 WeChatAppEx 进程数。"""
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "(Get-Process WeChatAppEx -ErrorAction SilentlyContinue | Measure-Object).Count"],
            capture_output=True, text=True, timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return int((out.stdout or "0").strip() or 0)
    except Exception:
        return 0


def kill_wechat_runtime():
    subprocess.run(
        ["taskkill", "/F", "/IM", "WeChatAppEx.exe"],
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def capture_flow(cfg: dict, log, on_token=None, push_result=None):
    """完整抓包流程；返回最佳 (token, exp) 或 None。

    cfg 需要 capture_port / capture_timeout / kill_runtime / appid。
    on_token(tok, exp, source) 每发现一个新 token 就回调。
    push_result(dict) 收到结束状态（可选）。
    """
    port = int(cfg.get("capture_port") or 8899)
    timeout_s = int(cfg.get("capture_timeout") or 180)
    kill_runtime = bool(cfg.get("kill_runtime", True))
    appid = cfg.get("appid") or DEFAULT_APPID

    # 让本进程自身的 HTTP 请求不走系统代理（HA/奥普校验直连）
    try:
        import urllib.request as _ur
        _ur.install_opener(_ur.build_opener(_ur.ProxyHandler({})))
    except Exception:
        pass

    stop_evt = threading.Event()
    result = {"token": None, "exp": 0, "source": None}
    lock = threading.Lock()

    def _on_token(tok, exp, source):
        with lock:
            if exp > result["exp"] and time.time() < (exp or 0):
                result.update(token=tok, exp=exp, source=source)
                log(f"捕获到奥普令牌（来源 {source}，有效期至 {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(exp))}）")
                if on_token:
                    try:
                        on_token(tok, exp, source)
                    except Exception:
                        pass

    proxy = SystemProxy(port, log)
    server = None
    # 先探测端口可用性，避免代理没起来就把系统代理指过去（否则会断网）
    try:
        _probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        _probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        _probe.bind((PROXY_HOST, port))
        _probe.close()
    except OSError as e:
        log(f"端口 {port} 不可用（{e}），请换一个端口")
        if push_result:
            push_result({"ok": False, "reason": f"端口 {port} 被占用"})
        return None
    cert_dir = os.path.join(user_appdata(), "AupuTokenSync", "certs")
    try:
        cert_pem, key_pem = load_reqable_ca(log)
        leaf = LeafCerts(cert_pem, key_pem, cert_dir, log)
        server = CaptureServer(PROXY_HOST, port, leaf, _on_token, log)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        log(f"本地抓包代理已启动 {PROXY_HOST}:{port}")
    except Exception as e:
        log(f"启动抓包代理失败: {e}")
        if push_result:
            push_result({"ok": False, "reason": f"启动代理失败: {e}"})
        return None

    watchdog = None
    try:
        proxy.enable()
        # 启用后立刻自检：若代理不通，马上还原，绝不把用户网络弄断
        if not proxy.verify():
            proxy.restore()
            log("代理自检未通过，已立即还原系统代理（未改动你的网络设置）。")
            if push_result:
                push_result({"ok": False, "reason": "代理自检失败，已还原"})
            return None
        log("代理通路自检通过")

        # 看门狗：无论主流程卡在哪里，到点强制还原代理
        def _watchdog():
            limit = timeout_s + 45
            t0 = time.time()
            while time.time() - t0 < limit:
                if not proxy.active:
                    return
                time.sleep(1)
            if proxy.active:
                log("看门狗触发：超时强制还原系统代理")
                try:
                    proxy.restore()
                except Exception:
                    pass

        watchdog = threading.Thread(target=_watchdog, daemon=True)
        watchdog.start()

        # 冷启动：若小程序运行时已在运行，先结束它，确保重新加载时会发起网络请求
        if kill_runtime:
            alive = _count_runtime()
            if alive > 0:
                log(f"检测到小程序运行时在运行（{alive} 个进程），先结束以确保重新加载…")
                kill_wechat_runtime()
                time.sleep(3)

        log("正在调起微信小程序…")
        launch_applet(appid)

        deadline = time.time() + timeout_s
        kill_at = time.time() + min(60, timeout_s / 3)
        killed = False
        while time.time() < deadline and not stop_evt.is_set():
            with lock:
                if result["token"]:
                    break
            if kill_runtime and not killed and time.time() >= kill_at:
                killed = True
                log("尚未捕获 token，冷启动小程序运行时后重试…")
                kill_wechat_runtime()
                time.sleep(3)
                launch_applet(appid)
            time.sleep(1)

        with lock:
            best = dict(result)
        if best["token"]:
            if push_result:
                push_result({
                    "ok": True,
                    "token": best["token"],
                    "exp": best["exp"],
                    "source": best["source"],
                })
            return best
        log(f"超时（{timeout_s}s）未捕获令牌。可尝试：微信里手动点开一次奥普智能小程序；或调大超时。")
        if push_result:
            push_result({"ok": False, "reason": "timeout"})
        return None
    finally:
        stop_evt.set()
        try:
            proxy.restore()
        except Exception:
            pass
        if server:
            server.shutdown()


class _StopFlag:
    pass
