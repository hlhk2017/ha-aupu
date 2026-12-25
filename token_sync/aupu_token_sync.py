# -*- coding: utf-8 -*-
"""奥普智能 Token 自动同步工具。

功能：
  1. 自动从 Reqable 抓包数据（capture 目录 / HAR 导出）中提取最新、可用的
     奥普智能小程序访问令牌（JWT，约 10 天过期）。
  2. 校验令牌未过期，并可选地调用奥普云接口确认可用。
  3. 通过 Home Assistant REST 服务 aupu.set_token 把新令牌写回 HA 并重载集成。

用法：
  python aupu_token_sync.py                # 打开图形界面
  python aupu_token_sync.py --once         # 静默执行一次同步（使用已保存配置）
  python aupu_token_sync.py --detect       # 只检测并打印找到的令牌（打码）
  python aupu_token_sync.py --once --ha-url http://homeassistant.local:8123 --ha-token XXX --force
"""

from __future__ import annotations

import argparse
import base64
import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

APP_NAME = "AupuTokenSync"
APPID = "wx96dd1fa5e4b53f8a"
ORIGIN = "https://cn-north-1-prod.aupu.net:17606"
FAMILY_PATH = "/iotservice/api/iot/family/list2"
JWT_RE = re.compile(rb"eyJ[A-Za-z0-9_-]{6,}\.eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}")
MASK = lambda t: (t[:12] + "..." + t[-6:]) if t and len(t) > 24 else "***"


def resource_path(name: str) -> str:
    """定位随程序附带的资源（兼容 PyInstaller 单文件解包与源码运行）。"""
    bases = []
    if getattr(sys, "_MEIPASS", None):
        bases.append(sys._MEIPASS)
    here = os.path.dirname(os.path.abspath(__file__))
    bases.append(here)
    bases.append(os.path.join(here, "assets"))
    for b in bases:
        p = os.path.join(b, name)
        if os.path.isfile(p):
            return p
    return ""


def _appdata() -> str:
    try:
        from aupu_capture import user_appdata
        return user_appdata()
    except Exception:
        pass
    v = os.environ.get("APPDATA")
    if v and os.path.isdir(v):
        return v
    home = os.environ.get("USERPROFILE") or os.path.expanduser("~")
    cand = os.path.join(home, "AppData", "Roaming")
    return cand if os.path.isdir(cand) else home


# ----------------------------------------------------------------------------
# 路径与配置
# ----------------------------------------------------------------------------
def config_dir() -> str:
    if sys.platform.startswith("win"):
        return os.path.join(_appdata(), APP_NAME)
    if sys.platform == "darwin":
        return os.path.join(os.path.expanduser("~"), "Library", "Application Support", APP_NAME)
    return os.path.join(os.path.expanduser("~"), ".config", APP_NAME)


CONFIG_PATH = os.path.join(config_dir(), "config.json")
LOG_PATH = os.path.join(config_dir(), "sync.log")

DEFAULT_CONFIG = {
    "ha_url": "",
    "ha_token": "",
    "entry_id": "",
    "device_id": "",
    "reqable_dir": "",
    "har_dir": "",
    "validate_online": True,
    "force_update": False,
    "auto_interval_min": 0,
    "capture_port": 8899,
    "capture_timeout": 180,
    "kill_runtime": True,
    "last_token": "",
    "last_sync_at": "",
}


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg.update(json.load(f))
    except Exception:
        pass
    if not cfg.get("reqable_dir"):
        cfg["reqable_dir"] = default_reqable_dir()
    return cfg


def save_config(cfg: dict) -> None:
    os.makedirs(os.path.dirname(CONFIG_PATH) or config_dir(), exist_ok=True)
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def default_reqable_dir() -> str:
    if sys.platform.startswith("win"):
        return os.path.join(_appdata(), "Reqable", "capture")
    if sys.platform == "darwin":
        return os.path.join(os.path.expanduser("~"), "Library", "Application Support", "Reqable", "capture")
    return os.path.join(os.path.expanduser("~"), "Reqable", "capture")


def reqable_pref_file() -> str:
    if sys.platform.startswith("win"):
        return os.path.join(_appdata(), "Reqable", "Reqable", "shared_preferences.json")
    if sys.platform == "darwin":
        return os.path.join(os.path.expanduser("~"), "Library", "Application Support", "Reqable", "Reqable", "shared_preferences.json")
    return ""


# ----------------------------------------------------------------------------
# 日志
# ----------------------------------------------------------------------------
class Log:
    def __init__(self, sink=None):
        self.sink = sink
        try:
            os.makedirs(os.path.dirname(LOG_PATH) or config_dir(), exist_ok=True)
        except Exception:
            pass

    def __call__(self, msg: str):
        line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
        if self.sink:
            try:
                self.sink(line)
            except Exception:
                pass
            return
        if sys.stdout is None:
            return
        try:
            try:
                sys.stdout.write(line + "\n")
            except UnicodeEncodeError:
                enc = getattr(sys.stdout, "encoding", None) or "utf-8"
                sys.stdout.write(
                    (line + "\n").encode(enc, "replace").decode(enc, "replace")
                )
            sys.stdout.flush()
        except Exception:
            pass


# ----------------------------------------------------------------------------
# JWT 解析
# ----------------------------------------------------------------------------
def decode_jwt(token: str):
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        p = parts[1]
        p += "=" * (-len(p) % 4)
        return json.loads(base64.urlsafe_b64decode(p).decode("utf-8"))
    except Exception:
        return None


def is_aupu_jwt(token: str):
    payload = decode_jwt(token)
    if not isinstance(payload, dict):
        return None
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or exp <= 0:
        return None
    if not payload.get("sub") or not payload.get("jti"):
        return None
    return payload


def exp_of(payload) -> int:
    try:
        return int(payload.get("exp") or 0)
    except Exception:
        return 0


# ----------------------------------------------------------------------------
# 从 Reqable / HAR 提取候选令牌
# ----------------------------------------------------------------------------
def _maybe_decompress(b: bytes) -> bytes:
    if b[:2] == b"\x1f\x8b":
        try:
            return gzip.decompress(b)
        except Exception:
            return b
    return b


def candidates_from_reqable(capture_dir: str, log: Log, max_files: int = 6000):
    out = []
    if not capture_dir or not os.path.isdir(capture_dir):
        log(f"历史抓包目录不存在（不影响一键抓包）: {capture_dir}")
        return out
    try:
        names = [n for n in os.listdir(capture_dir) if n.lower().endswith(".reqable")]
    except Exception as e:
        log(f"读取 Reqable 目录失败: {e}")
        return out
    entries = []
    for n in names:
        try:
            p = os.path.join(capture_dir, n)
            entries.append((os.path.getmtime(p), p))
        except Exception:
            pass
    entries.sort(reverse=True)
    entries = entries[:max_files]
    now = time.time()
    seen = set()
    for mtime, p in entries:
        try:
            with open(p, "rb") as f:
                data = _maybe_decompress(f.read(8_000_000))
        except Exception:
            continue
        low = data.lower()
        if b"aupu" not in low and b"cn-north-1-prod" not in low:
            continue
        for m in JWT_RE.finditer(data):
            tok = m.group(0).decode("ascii", "ignore")
            if tok in seen:
                continue
            seen.add(tok)
            payload = is_aupu_jwt(tok)
            if not payload:
                continue
            exp = exp_of(payload)
            if exp and exp < now - 30:
                continue
            out.append({
                "token": tok, "exp": exp, "mtime": mtime,
                "source": f"Reqable:{os.path.basename(p)}",
            })
    return out


def candidates_from_har_file(path: str, log: Log):
    out = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            har = json.load(f)
    except Exception as e:
        log(f"解析 HAR 失败 {os.path.basename(path)}: {e}")
        return out
    now = time.time()
    try:
        entries = har.get("log", {}).get("entries", [])
    except Exception:
        entries = []
    seen = set()
    for ent in entries:
        try:
            blob = json.dumps(ent, ensure_ascii=False).encode("utf-8", "replace")
        except Exception:
            continue
        for m in JWT_RE.finditer(blob):
            tok = m.group(0).decode("ascii", "ignore")
            if tok in seen:
                continue
            seen.add(tok)
            payload = is_aupu_jwt(tok)
            if not payload:
                continue
            exp = exp_of(payload)
            if not exp or exp < now - 30:
                continue
            out.append({
                "token": tok, "exp": exp,
                "mtime": os.path.getmtime(path),
                "source": f"HAR:{os.path.basename(path)}",
            })
    return out


def har_search_paths(cfg: dict):
    paths = []
    hd = (cfg.get("har_dir") or "").strip()
    if hd:
        if os.path.isdir(hd):
            for n in os.listdir(hd):
                if n.lower().endswith(".har"):
                    paths.append(os.path.join(hd, n))
        elif os.path.isfile(hd):
            paths.append(hd)
    pref = reqable_pref_file()
    try:
        with open(pref, "r", encoding="utf-8", errors="replace") as f:
            pref_data = json.load(f)
        local = json.loads(pref_data.get("flutter.local_store", "{}"))
        for p in local.get("recentFiles", []) or []:
            if isinstance(p, str) and p.lower().endswith(".har") and os.path.isfile(p):
                paths.append(p)
    except Exception:
        pass
    try:
        desktop = os.path.join(os.path.expanduser("~"), "Desktop")
        if os.path.isdir(desktop):
            for n in os.listdir(desktop):
                if "aupu" in n.lower() and n.lower().endswith(".har"):
                    paths.append(os.path.join(desktop, n))
    except Exception:
        pass
    uniq = []
    for p in paths:
        if p not in uniq:
            uniq.append(p)
    return uniq


def find_candidates(cfg: dict, log: Log):
    cands = []
    cands += candidates_from_reqable(cfg.get("reqable_dir", ""), log)
    for hp in har_search_paths(cfg):
        cands += candidates_from_har_file(hp, log)
    best = {}
    for c in cands:
        t = c["token"]
        if t not in best or c["exp"] > best[t]["exp"]:
            best[t] = c
    lst = sorted(best.values(), key=lambda c: (c["exp"], c["mtime"]), reverse=True)
    if not lst:
        log("未找到可用的奥普令牌。请点“🚀 一键抓取并同步”自动抓取（无需 Reqable）。")
    else:
        log(f"共找到 {len(lst)} 个候选奥普令牌")
    return lst


def find_best_token(cfg: dict, log: Log):
    lst = find_candidates(cfg, log)
    if not lst:
        return None
    best = lst[0]
    log(f"选用 {best['source']}，有效期 {fmt_ts(best['exp'])}")
    return best


def fmt_ts(ts) -> str:
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(ts)


# ----------------------------------------------------------------------------
# 奥普云端校验
# ----------------------------------------------------------------------------
def validate_aupu_online(token: str, log: Log) -> bool:
    req = urllib.request.Request(
        ORIGIN + FAMILY_PATH,
        method="GET",
        headers={"Accept": "application/json", "Authorization": "Bearer " + token},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        ok = data.get("status") == 0 and isinstance(data.get("result"), dict)
        log(f"奥普在线校验: status={data.get('status')} msg={data.get('msg')} -> {'可用' if ok else '不可用'}")
        return ok
    except urllib.error.HTTPError as e:
        ok = e.code not in (401, 403)
        log(f"奥普在线校验 HTTP {e.code} -> {'网络/服务异常，按候选保留' if ok else '不可用'}")
        return ok
    except Exception as e:
        log(f"奥普在线校验失败（忽略，按候选保留）: {e}")
        return True


# ----------------------------------------------------------------------------
# HA 交互
# ----------------------------------------------------------------------------
def _http(url, token, method="GET", payload=None, timeout=20):
    data = None
    headers = {"Authorization": f"Bearer {token}"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode("utf-8", "replace")
            return r.status, body
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:
        return 0, str(e)


def ha_test(cfg: dict, log: Log) -> bool:
    base = cfg["ha_url"].rstrip("/")
    st, body = _http(base + "/api/", cfg["ha_token"])
    ok = st == 200
    log(f"HA 连接测试: HTTP {st} {'成功' if ok else '失败'} {'' if ok else body[:200]}")
    return ok


def ha_service_available(cfg: dict, log: Log) -> bool:
    base = cfg["ha_url"].rstrip("/")
    st, body = _http(base + "/api/services", cfg["ha_token"])
    if st != 200:
        log(f"读取 HA 服务列表失败: HTTP {st} {body[:200]}")
        return False
    try:
        services = json.loads(body)
    except Exception:
        return False
    for s in services:
        if s.get("domain") == "aupu" and "set_token" in (s.get("services") or {}):
            return True
    log("未发现 aupu.set_token 服务。请确认已部署带 set_token 的集成并重启 HA。")
    return False


def ha_push_token(cfg: dict, token: str, log: Log) -> bool:
    base = cfg["ha_url"].rstrip("/")
    payload = {"token": token, "reload": True}
    if cfg.get("entry_id"):
        payload["entry_id"] = cfg["entry_id"]
    st, body = _http(base + "/api/services/aupu/set_token",
                     cfg["ha_token"], method="POST", payload=payload, timeout=60)
    ok = st == 200
    log(f"写入 HA: HTTP {st} {'成功' if ok else '失败'} {'' if ok else body[:300]}")
    return ok


def ha_list_entries(cfg: dict, log: Log):
    st, body = _http(cfg["ha_url"].rstrip("/") + "/api/config/config_entries/entry",
                     cfg["ha_token"], timeout=15)
    if st != 200:
        log(f"读取 HA 配置条目失败: HTTP {st}")
        return None
    try:
        entries = json.loads(body)
    except Exception:
        return None
    return [e for e in entries
            if e.get("domain") == "aupu" or "奥普" in str(e.get("title") or "")]


def _device_options(flow: dict):
    for field in flow.get("data_schema") or []:
        if not isinstance(field, dict) or field.get("name") not in ("device_id", "device_ids"):
            continue
        out = []
        for opt in field.get("options") or []:
            if isinstance(opt, (list, tuple)) and len(opt) >= 2:
                out.append(str(opt[0]))
            elif isinstance(opt, dict) and opt.get("value") is not None:
                out.append(str(opt["value"]))
        selector = field.get("selector") or {}
        select = selector.get("select") if isinstance(selector, dict) else None
        if isinstance(select, dict):
            for opt in select.get("options") or []:
                if isinstance(opt, dict) and opt.get("value") is not None:
                    out.append(str(opt["value"]))
                elif isinstance(opt, str):
                    out.append(opt)
        if out:
            return out
    return []


def ha_create_entry(cfg: dict, token: str, log: Log) -> bool:
    """没有配置条目时，通过配置流用新令牌重建（设备多台时按 device_id 或第一项）。"""
    base = cfg["ha_url"].rstrip("/")
    st, body = _http(base + "/api/config/config_entries/flow",
                     cfg["ha_token"], method="POST",
                     payload={"handler": "aupu"}, timeout=20)
    if st != 200:
        log(f"启动配置流失败: HTTP {st} {body[:200]}")
        return False
    flow = json.loads(body)
    flow_id = flow.get("flow_id")
    log(f"配置流已启动: {flow_id}")
    if not flow_id:
        log(f"配置流响应异常: {body[:300]}")
        return False

    def post(payload):
        st2, body2 = _http(f"{base}/api/config/config_entries/flow/{flow_id}",
                           cfg["ha_token"], method="POST", payload=payload, timeout=60)
        try:
            return st2, body2, json.loads(body2) if body2 else {}
        except Exception:
            return st2, body2, {}

    if flow.get("type") == "menu":
        st, body, flow = post({"next_step_id": "token"})
        if st != 200:
            log(f"进入令牌步骤失败: HTTP {st} {body[:200]}")
            return False
    if flow.get("type") == "abort":
        log(f"配置流中止: {flow.get('reason')}")
        return False
    if flow.get("step_id") != "token":
        log(f"配置流步骤异常: {flow.get('type')} {flow.get('step_id')}")
        return False

    st, body, flow = post({"access_token": token})
    if st != 200:
        log(f"提交令牌失败: HTTP {st} {body[:200]}")
        return False
    if flow.get("type") == "create_entry":
        log("配置条目已创建 ✅")
        return True
    if flow.get("type") == "abort":
        log(f"配置流中止: {flow.get('reason')}")
        return False
    if flow.get("type") == "form" and flow.get("step_id") in ("device", "devices"):
        options = _device_options(flow)
        if not options:
            log(f"未解析到可选设备: {body[:300]}")
            return False
        wanted = str(cfg.get("device_id") or "").strip()
        if flow.get("step_id") == "devices":
            chosen = [wanted] if wanted in options else options
            log(f"选择设备: {chosen}")
            st, body, flow = post({"device_ids": chosen})
        else:
            chosen = wanted if wanted in options else options[0]
            log(f"选择设备: {chosen}" + ("" if chosen == wanted else f"（未配置 device_id，自动取第一项，可选 {options}）"))
            st, body, flow = post({"device_id": chosen})
        if st == 200 and flow.get("type") == "create_entry":
            log("配置条目已创建 ✅")
            return True
        log(f"选择设备结果: HTTP {st} {body[:300]}")
        return False
    if flow.get("errors"):
        log(f"配置流校验失败: {flow.get('errors')} {body[:200]}")
        return False
    log(f"配置流返回异常: HTTP {st} {body[:300]}")
    return False


def push_captured(cfg: dict, token: str, exp, log: Log) -> bool:
    log("=" * 60)
    log(f"推送抓到的令牌: {MASK(token)} 有效期至 {fmt_ts(exp) if exp else '未知'}")
    if not cfg.get("ha_url") or not cfg.get("ha_token"):
        log("缺少 HA 地址或长效令牌")
        return False
    if not ha_test(cfg, log):
        return False
    entries = ha_list_entries(cfg, log)
    if entries:
        if not ha_service_available(cfg, log):
            return False
        if not ha_push_token(cfg, token, log):
            return False
    else:
        log("HA 中没有奥普配置条目，正在用新令牌重建…")
        if not ha_create_entry(cfg, token, log):
            return False
    cfg["last_token"] = token
    cfg["last_sync_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    save_config(cfg)
    log("同步完成 ✅")
    return True


# ----------------------------------------------------------------------------
# 同步主流程
# ----------------------------------------------------------------------------
def sync_once(cfg: dict, log: Log, detect_only=False) -> bool:
    log("=" * 60)
    log("开始同步奥普令牌")
    if not detect_only:
        if not cfg.get("ha_url"):
            log("未填写 HA 地址")
            return False
        if not cfg.get("ha_token"):
            log("未填写 HA 长效令牌")
            return False
    cands = find_candidates(cfg, log)
    if not cands:
        return False
    chosen = None
    if cfg.get("validate_online", True):
        for c in cands[:10]:
            log(f"尝试候选令牌 {MASK(c['token'])} 有效期至 {fmt_ts(c['exp'])}")
            if validate_aupu_online(c["token"], log):
                chosen = c
                break
            log("该候选不可用，尝试下一个。")
        if chosen is None:
            log("所有候选令牌在线校验均未通过，已中止（未写入 HA）。")
            return False
    else:
        chosen = cands[0]
        log(f"选用令牌 {MASK(chosen['token'])} 有效期至 {fmt_ts(chosen['exp'])}")
    token = chosen["token"]
    if detect_only:
        return True
    if not ha_test(cfg, log):
        return False
    entries = ha_list_entries(cfg, log)
    if entries:
        if not ha_service_available(cfg, log):
            return False
        last = cfg.get("last_token") or ""
        if token == last and not cfg.get("force_update"):
            log("与上次同步的令牌相同，跳过写入（如需强制写入请勾选/加 --force）。")
            return True
        if not ha_push_token(cfg, token, log):
            return False
    else:
        log("HA 中没有奥普配置条目，尝试用新令牌重建…")
        if not ha_create_entry(cfg, token, log):
            return False
    cfg["last_token"] = token
    cfg["last_sync_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    save_config(cfg)
    log("同步完成 ✅")
    return True


# ----------------------------------------------------------------------------
# GUI
# ----------------------------------------------------------------------------
def launch_gui():
    import tkinter as tk
    from tkinter import ttk

    try:
        import aupu_capture as _cap0
        _cap0.recover_proxy_if_needed(lambda m: print(m))
    except Exception:
        pass

    cfg = load_config()
    root = tk.Tk()
    root.title("奥普智能 Token 同步工具")
    root.geometry("780x620")
    root.minsize(700, 560)

    try:
        ico = resource_path("applet.ico") or resource_path(os.path.join("assets", "applet.ico"))
        if ico:
            root.iconbitmap(default=ico)
        png = resource_path("applet_64.png") or resource_path(os.path.join("assets", "applet_64.png"))
        if png:
            _img = tk.PhotoImage(file=png)
            root.iconphoto(True, _img)
            root._icon_ref = _img
    except Exception:
        pass

    logbox = None
    logger = Log()

    def ui_log(msg):
        def _append():
            logbox.configure(state="normal")
            logbox.insert("end", msg + "\n")
            logbox.see("end")
            logbox.configure(state="disabled")
        try:
            root.after(0, _append)
        except Exception:
            pass

    logger.sink = ui_log

    frm = ttk.Frame(root, padding=10)
    frm.pack(fill="x")

    v_ha = tk.StringVar(value=cfg["ha_url"])
    v_tok = tk.StringVar(value=cfg["ha_token"])
    v_entry = tk.StringVar(value=cfg.get("entry_id", ""))
    v_dev = tk.StringVar(value=cfg.get("device_id", ""))
    v_val = tk.BooleanVar(value=bool(cfg.get("validate_online", True)))
    v_force = tk.BooleanVar(value=bool(cfg.get("force_update", False)))
    v_auto = tk.StringVar(value=str(cfg.get("auto_interval_min", 0)))

    def row(r, label, var, show=None):
        ttk.Label(frm, text=label).grid(row=r, column=0, sticky="w", pady=4)
        e = ttk.Entry(frm, textvariable=var, width=64, show=show)
        e.grid(row=r, column=1, sticky="we", pady=4)
        return e

    frm.columnconfigure(1, weight=1)
    row(0, "Home Assistant 地址", v_ha)
    row(1, "HA 长效令牌", v_tok, show="*")
    row(2, "配置项 ID（可选）", v_entry)
    row(3, "设备 ID（可选，重建条目时用）", v_dev)

    opt = ttk.Frame(root, padding=(10, 0))
    opt.pack(fill="x")
    ttk.Checkbutton(opt, text="推送前在线校验奥普令牌", variable=v_val).pack(side="left", padx=(0, 12))
    ttk.Checkbutton(opt, text="相同令牌也强制写入", variable=v_force).pack(side="left", padx=(0, 12))
    ttk.Label(opt, text="自动同步间隔(分钟,0=关)").pack(side="left")
    ttk.Entry(opt, textvariable=v_auto, width=6).pack(side="left", padx=4)

    def collect():
        cfg2 = dict(cfg)
        cfg2["ha_url"] = v_ha.get().strip()
        cfg2["ha_token"] = v_tok.get().strip()
        cfg2["entry_id"] = v_entry.get().strip()
        cfg2["device_id"] = v_dev.get().strip()
        cfg2["validate_online"] = bool(v_val.get())
        cfg2["force_update"] = bool(v_force.get())
        try:
            cfg2["auto_interval_min"] = int(float(v_auto.get() or 0))
        except Exception:
            cfg2["auto_interval_min"] = 0
        return cfg2

    btns = ttk.Frame(root, padding=(10, 0))
    btns.pack(fill="x", pady=6)

    def do_save():
        c = collect(); cfg.update(c); save_config(cfg); logger("配置已保存")

    def do_test():
        c = collect(); cfg.update(c)
        import threading
        threading.Thread(target=lambda: ha_test(c, logger), daemon=True).start()

    def do_detect():
        c = collect(); cfg.update(c)
        import threading
        threading.Thread(target=lambda: sync_once(c, logger, detect_only=True), daemon=True).start()

    def do_sync():
        c = collect(); cfg.update(c); save_config(cfg)
        import threading
        threading.Thread(target=lambda: sync_once(c, logger), daemon=True).start()

    ttk.Button(btns, text="保存配置", command=do_save).pack(side="left")
    ttk.Button(btns, text="测试 HA 连接", command=do_test).pack(side="left", padx=6)
    ttk.Button(btns, text="仅检测令牌", command=do_detect).pack(side="left", padx=6)
    ttk.Button(btns, text="立即同步", command=do_sync).pack(side="left", padx=6)

    onekey = ttk.LabelFrame(root, text="一键抓取（无需打开 Reqable）", padding=8)
    onekey.pack(fill="x", padx=10, pady=(6, 0))
    v_cap_timeout = tk.StringVar(value=str(cfg.get("capture_timeout", 180)))
    v_cap_port = tk.StringVar(value=str(cfg.get("capture_port", 8899)))
    v_kill = tk.BooleanVar(value=bool(cfg.get("kill_runtime", True)))
    ttk.Label(onekey, text="超时(秒)").pack(side="left")
    ttk.Entry(onekey, textvariable=v_cap_timeout, width=6).pack(side="left", padx=(2, 10))
    ttk.Label(onekey, text="端口").pack(side="left")
    ttk.Entry(onekey, textvariable=v_cap_port, width=6).pack(side="left", padx=(2, 10))
    ttk.Checkbutton(onekey, text="卡住时自动重启小程序运行时", variable=v_kill).pack(side="left", padx=(0, 10))

    capture_running = {"flag": False}

    def do_capture():
        if capture_running["flag"]:
            logger("一键抓取已在进行中…")
            return
        c = collect(); cfg.update(c); save_config(cfg)
        c["capture_timeout"] = int(float(v_cap_timeout.get() or 180))
        c["capture_port"] = int(float(v_cap_port.get() or 8899))
        c["kill_runtime"] = bool(v_kill.get())
        capture_running["flag"] = True

        def finish(res):
            capture_running["flag"] = False
            root.after(0, lambda: btn_cap.configure(state="normal"))

        def work():
            try:
                import aupu_capture as _cap
            except Exception as e:
                logger(f"抓包模块不可用（{e}），请用普通同步模式")
                capture_running["flag"] = False
                root.after(0, lambda: btn_cap.configure(state="normal"))
                return

            def on_token(tok, exp, source):
                logger(f"已捕获令牌（有效期至 {fmt_ts(exp)}），来源 {source}")

            def push_result(res):
                if res.get("ok"):
                    logger("抓包成功，开始推送 Home Assistant…")
                    c2 = dict(c); c2["force_update"] = True
                    okk = push_captured(c2, res["token"], res.get("exp"), logger)
                    finish({"ok": okk})
                else:
                    logger(f"抓包未成功：{res.get('reason')}")
                    finish(res)

            _cap.capture_flow(c, logger, on_token=on_token, push_result=push_result)

        btn_cap.configure(state="disabled")
        import threading
        threading.Thread(target=work, daemon=True).start()

    btn_cap = ttk.Button(onekey, text="🚀 一键抓取并同步", command=do_capture)
    btn_cap.pack(side="left", padx=(0, 8))
    ttk.Label(onekey, text="流程：本机代理→调起奥普智能小程序→抓取令牌→写回 HA").pack(side="left")

    logbox = tk.Text(root, height=18, state="disabled", wrap="word")
    logbox.pack(fill="both", expand=True, padx=10, pady=(0, 10))

    auto_state = {"job": None}

    def schedule_auto():
        if auto_state["job"]:
            root.after_cancel(auto_state["job"]); auto_state["job"] = None
        mins = collect().get("auto_interval_min", 0)
        if mins and mins > 0:
            def tick():
                c = collect(); cfg.update(c)
                import threading
                threading.Thread(target=lambda: sync_once(c, logger), daemon=True).start()
                auto_state["job"] = root.after(mins * 60 * 1000, tick)
            auto_state["job"] = root.after(mins * 60 * 1000, tick)
            logger(f"已开启自动同步，每 {mins} 分钟一次")

    def do_apply_auto():
        do_save(); schedule_auto()

    ttk.Button(btns, text="应用自动同步", command=do_apply_auto).pack(side="left", padx=6)

    logger("就绪。填写 HA 地址与长效令牌后，点“立即同步”。")
    logger(f"配置文件: {CONFIG_PATH}")
    if cfg.get("auto_interval_min", 0):
        schedule_auto()

    root.mainloop()


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------
def run_selftest(logger: Log) -> bool:
    ok = True
    logger("=" * 60)
    logger("开始自检")
    logger(f"Python: {sys.version.split()[0]} | 可执行: {sys.executable}")
    logger(f"打包模式: {'PyInstaller' if getattr(sys, 'frozen', False) else '源码运行'}")
    try:
        import tkinter
        logger(f"tkinter: OK (Tk {tkinter.TkVersion})")
    except Exception as e:
        ok = False
        logger(f"tkinter: 失败 {e}")
    try:
        import cryptography
        logger(f"cryptography: OK ({cryptography.__version__})")
    except Exception as e:
        ok = False
        logger(f"cryptography: 失败 {e} —— 一键抓包将不可用")
    cap = None
    try:
        import aupu_capture as cap
        logger("aupu_capture: OK")
    except Exception as e:
        ok = False
        logger(f"aupu_capture: 失败 {e}")
    if cap is not None:
        try:
            logger(f"用户 AppData: {cap.user_appdata()}")
        except Exception as e:
            ok = False
            logger(f"用户 AppData: 失败 {e}")
        try:
            cert_pem, key_pem = cap.load_reqable_ca(logger)
            logger(f"Reqable CA: OK (证书 {len(cert_pem)} 字节 / 私钥 {len(key_pem)} 字节)")
            import tempfile
            leaf = cap.LeafCerts(cert_pem, key_pem, tempfile.mkdtemp(), logger)
            leaf.pem_files("cn-north-1-prod.aupu.net")
            logger("证书签发: OK")
        except Exception as e:
            ok = False
            logger(f"Reqable CA: 失败 {e} —— 请确认装过 Reqable 并信任其根证书")
        for name in ("applet.ico", "applet_64.png"):
            p = resource_path(name) or resource_path(os.path.join("assets", name))
            logger(f"图标 {name}: {'OK' if p else '缺失'}")
        try:
            if cap.recover_proxy_if_needed(logger):
                logger("已自动清理上次残留的代理设置")
        except Exception:
            pass
    logger(f"自检结果: {'全部通过 ✅' if ok else '存在问题 ❌'}")
    return ok


def main():
    ap = argparse.ArgumentParser(description="奥普智能 Token 自动同步工具")
    ap.add_argument("--once", action="store_true", help="静默执行一次同步")
    ap.add_argument("--detect", action="store_true", help="只检测令牌")
    ap.add_argument("--selftest", action="store_true", help="自检运行环境（排障用）")
    ap.add_argument("--capture", action="store_true", help="现场抓包并推送（命令行一键模式）")
    ap.add_argument("--ha-url")
    ap.add_argument("--ha-token")
    ap.add_argument("--reqable-dir")
    ap.add_argument("--har-dir")
    ap.add_argument("--entry-id")
    ap.add_argument("--device-id")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--no-validate", action="store_true")
    ap.add_argument("--config")
    args = ap.parse_args()

    global CONFIG_PATH, LOG_PATH
    if args.config:
        CONFIG_PATH = args.config
        LOG_PATH = os.path.join(os.path.dirname(args.config) or ".", "sync.log")
    cfg = load_config()
    if args.ha_url: cfg["ha_url"] = args.ha_url
    if args.ha_token: cfg["ha_token"] = args.ha_token
    if args.reqable_dir: cfg["reqable_dir"] = args.reqable_dir
    if args.har_dir: cfg["har_dir"] = args.har_dir
    if args.entry_id: cfg["entry_id"] = args.entry_id
    if args.device_id: cfg["device_id"] = args.device_id
    if args.force: cfg["force_update"] = True
    if args.no_validate: cfg["validate_online"] = False

    logger = Log()
    try:
        import aupu_capture as _cap
        _cap.recover_proxy_if_needed(logger)
    except Exception:
        pass
    if args.selftest:
        ok = run_selftest(logger)
        sys.exit(0 if ok else 1)
    if args.once and not args.capture:
        logger("提示：--once 使用历史抓包/已保存配置；要现场抓取请加 --capture 或直接用图形界面。")
    if args.capture:
        try:
            import aupu_capture as _cap
        except Exception as e:
            logger(f"抓包模块不可用: {e}")
            sys.exit(1)
        cfg["capture_port"] = int(cfg.get("capture_port") or 8899)
        cfg["capture_timeout"] = int(cfg.get("capture_timeout") or 180)
        holder = {}

        def _push(res):
            if res.get("ok"):
                c2 = dict(cfg); c2["force_update"] = True
                holder["ok"] = push_captured(c2, res["token"], res.get("exp"), logger)
            else:
                logger(f"抓包未成功: {res.get('reason')}")
                holder["ok"] = False

        best = _cap.capture_flow(cfg, logger, push_result=_push)
        sys.exit(0 if (best and holder.get("ok")) else 1)
    if args.once or args.detect:
        ok = sync_once(cfg, logger, detect_only=bool(args.detect))
        sys.exit(0 if ok else 1)
    else:
        launch_gui()


if __name__ == "__main__":
    main()
