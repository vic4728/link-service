#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
link_service.py — Emby 联动服务端（类 ETK 一键安装部署插件 + 联动通信）

双模式：
  1) serve 模式（联动后端）
     python link_service.py serve [--port 5257]
     - GET  /link/api/dll                 下载最新插件 DLL（供 Emby 侧或安装器拉取）
     - GET  /link/api/version             查询服务端插件版本
     - POST /link/api/install             远程安装到已配置的 Emby（见 install 模式逻辑）
     - POST /api/link/events              接收 Emby.Plugin.Link 插件的事件/对账推送
  2) install 模式（一键安装器，与 ETK 插件安装等价的 CLI 流程）
     python link_service.py install --emby-url http://127.0.0.1:8096 \
         [--emby-user admin --emby-pass ***] [--dll path] [--service-url ...] [--restart]

安装流程（与 ETK 自动部署等价）：
  定位插件目录（Emby 系统信息 data_dir + platforms 推断）
  -> AuthenticateByName 获取 AccessToken（自动鉴权）
  -> 推断 system_url（本机回环则用 emby-url，否则用 --service-url，自动识别内外网地址）
  -> 生成 EventToken 并回写插件配置（POST /Plugins/{id}/Configuration）
  -> 下载 DLL 上传到 Emby（POST /Plugins/{id}/DLL，Emby 4.9+；4.8 需手动放文件或用 --dll-dir）
  -> 可选触发服务器重启（POST /Administration/Server/Restart）
  -> 端到端验证（轮询 /api/link/ping）
"""
import argparse
import hashlib
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PLUGIN_ID = "7e2f3b91-4c6a-4e8d-9a52-3f1d0b6c8e47"
PLUGIN_NAME = "Link"
DLL_FILENAME = "Emby.Plugin.Link.dll"

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DLL = os.path.join(HERE, "plugins", DLL_FILENAME)
DEFAULT_VERSION = os.path.join(HERE, "plugins", DLL_FILENAME + ".version")
STATE_FILE = os.path.join(HERE, "state.json")


# ---------------------------------------------------------------- utilities

def log(msg):
    print("[%s] %s" % (datetime.now().strftime("%H:%M:%S"), msg), flush=True)


def http_request(url, method="GET", body=None, headers=None, timeout=10):
    """极简 HTTP 客户端，返回 (status, headers, body_bytes)。"""
    req = urllib.request.Request(url, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    data = None
    if body is not None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    try:
        with urllib.request.urlopen(req, data=data, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def local_ip():
    """探测本机局域网 IP（用于自动识别服务地址，类 ETK 内网地址自动识别）。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def port_in_use(port):
    """检查本机端口是否已被占用。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", int(port))) == 0
    finally:
        s.close()


def find_free_port(preferred):
    """优先用 preferred，被占则从 preferred+1 顺延找空闲端口（最多 +20）。"""
    if not port_in_use(preferred):
        return preferred
    for p in range(preferred + 1, preferred + 21):
        if not port_in_use(p):
            return p
    return preferred  # 全占用时仍返回 preferred，让 bind 报错


def discover_vicetk_port_via_docker(ssh):
    """从 Docker 部署配置动态发现 VICETK 实际端口（按部署同步，不写死）。

    ssh = (host, user, password)。SSH 不可用或未找到 vicetk 容器时返回 None。
    优先读容器端口映射（bridge 网络部署），host 网络部署时读监听端口。
    """
    if not ssh:
        return None
    host, user, password = ssh
    script = (
        "ids=$(docker ps --format '{{.ID}} {{.Names}}' 2>/dev/null "
        "| grep -iE 'vicetk|115-station' | awk '{print $1}'); "
        "for id in $ids; do "
        "  nm=$(docker inspect $id --format '{{.Name}}' | tr -d '/'); "
        "  net=$(docker inspect $id --format '{{.HostConfig.NetworkMode}}'); "
        "  if [ \"$net\" = 'host' ]; then "
        "    ps=$(docker top $id 2>/dev/null | tail -n +2 | awk '{print $NF}' | "
        "      grep -oE '[0-9]{4,5}' | head -3 | tr '\\n' ','); "
        "  else "
        "    ps=$(docker inspect $id --format '{{range $p, $b := .NetworkSettings.Ports}}"
        "{{(index $b 0).HostPort}} {{end}}' 2>/dev/null | tr ' ' ','); "
        "  fi; "
        "  echo \"CONTAINER|$nm|$net|$ps\"; "
        "done"
    )
    argv = ["plink", "-batch",
            "-hostkey", "SHA256:HiYsAo0RPa+BE/+rZqDgn2VQWmsD29ogKtN8n89dJt8"]
    if password:
        argv += ["-pw", password]
    argv += ["%s@%s" % (user, host), script]
    try:
        out = subprocess.run(argv, capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    ports = []
    for line in (out or "").splitlines():
        if not line.startswith("CONTAINER|"):
            continue
        _, name, netmode, ps = line.split("|", 3)
        for p in ps.replace(",", " ").split():
            if p.isdigit() and int(p) > 0:
                ports.append((int(p), name, netmode))
    return ports or None


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"events_count": 0, "last_event_at": None, "emby": None, "event_token": None}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def read_dll_and_version(dll_path=None):
    dll = dll_path or DEFAULT_DLL
    if not os.path.exists(dll):
        log("错误: 找不到插件 DLL: %s" % dll)
        sys.exit(2)
    version = "unknown"
    if os.path.exists(DEFAULT_VERSION):
        with open(DEFAULT_VERSION, "r", encoding="utf-8") as f:
            version = f.read().strip()
    with open(dll, "rb") as f:
        return f.read(), version


# ---------------------------------------------------------------- Emby client

class EmbyClient:
    """封装 Emby Server REST 调用：鉴权、插件目录定位、配置回写、重启、ping 验证。"""

    def __init__(self, base_url, username=None, password=None, token=None, ssh=None,
                 docker_ports=None):
        self.base = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.token = token
        self.user_id = None
        self.ssh = ssh  # (host, user, password) 可选，用于反查 Emby 数据库
        self.docker_ports = docker_ports  # [(port, name, netmode)] Docker 部署发现的端口

    # --- low level
    def _call(self, method, path, body=None, headers=None, raw=False, timeout=15):
        url = self.base + path
        hdrs = {"X-Emby-Authorization": 'MediaBrowser Client="LinkService", Device="LinkService", '
                                        'DeviceId="link-service", Version="1.0"'
                }
        if self.token:
            hdrs["X-Emby-Token"] = self.token
        if headers:
            hdrs.update(headers)
        if body is not None and not isinstance(body, bytes):
            body = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        status, resp_headers, resp_body = http_request(url, method, body, hdrs, timeout)
        if raw:
            return status, resp_headers, resp_body
        try:
            return status, json.loads(resp_body.decode("utf-8")) if resp_body else None
        except (ValueError, UnicodeDecodeError):
            return status, resp_body.decode("utf-8", "replace")

    # --- auth
    def authenticate(self):
        if self.token:  # 已带令牌（API KEY 模式或已鉴权）则跳过
            status, _ = self._call("GET", "/System/Info")
            if status == 200:
                log("API KEY 鉴权有效")
                return True
            log("错误: 提供的 API KEY 无效或无权限")
            return False
        if not self.username:
            log("错误: 未提供 Emby 用户名或 API KEY，无法鉴权")
            return False
        status, data = self._call("POST", "/Users/AuthenticateByName", {
            "Username": self.username, "Pw": self.password or ""
        })
        if status != 200:
            log("错误: Emby 鉴权失败 HTTP %s: %s" % (status, data))
            return False
        self.token = data.get("AccessToken")
        self.user_id = (data.get("User") or {}).get("Id")
        log("Emby 鉴权成功 user_id=%s" % self.user_id)
        return True

    # --- server info
    def system_info(self):
        status, data = self._call("GET", "/System/Info/Public")
        return data if status == 200 else {}

    # --- 联动后端自动发现（类 ETK 内网地址自动识别：IP/端口按联动服务实际情况取，不写死）
    def discover_backend(self):
        """自动发现联动后端（VICETK 等）的地址与契约。

        优先级：
          1. 显式 --service-url / --backend-url
          2. 探测候选端口（6060/5257/8097）上运行中的联动后端
          3. Emby Webhooks 通知配置中已有的第三方目标（VICETK 已对接时的权威来源）
        返回 {"url", "kind", "events_path", "token"} 或 None。
        """
        emby_host = urllib.parse.urlsplit(self.base).hostname or "127.0.0.1"

        # 2) 探测候选端口：优先 Docker 部署配置发现的 VICETK 实际端口，
        #    兜底常见默认端口。注意：VICETK 前端是 SPA，任意路径都回 200 HTML——
        #    必须校验响应体指纹，不能只看状态码。
        def _is_json(body_bytes):
            try:
                v = json.loads(body_bytes.decode("utf-8"))
                return isinstance(v, (dict, list)), v
            except (ValueError, UnicodeDecodeError):
                return False, None

        candidates = []
        if self.docker_ports:
            candidates += [p for p, _, _ in self.docker_ports]
        candidates += [6060, 5257, 8097]
        seen = set()
        for port in candidates:
            if port in seen:
                continue
            seen.add(port)
            cand = "http://%s:%d" % (emby_host, port)
            status, _, _ = http_request(cand + "/", timeout=3)
            if status not in (200, 302, 401):
                continue
            # link-service：/link/api/version 必须返回含 "plugin":"Link" 的 JSON
            st, _, body = http_request(cand + "/link/api/version", timeout=3)
            ok, v = _is_json(body)
            if st == 200 and ok and isinstance(v, dict) and v.get("plugin") == "Link":
                return {"url": cand, "kind": "link-service", "events_path": "/api/link/events",
                        "token": None}
            # VICETK：Web UI 是 SPA（title=StrmStation），API 带 auth 中间件，
            # 未登录任何 /api/*.go 都回 SPA HTML——用 title 指纹识别。
            # 命中后补读其 webhook token：优先 SSH 反查（users.db），同机时直读
            # /opt/115-station/config/setting.yaml 的 emby-notify 段。
            st3, _, body3 = http_request(cand + "/", timeout=3)
            if st3 == 200 and b"<title>StrmStation</title>" in (body3 or b""):
                backend = {"url": cand, "kind": "vicetk",
                           "events_path": "/api/emby/webhook", "token": None}
                via_ssh = self.vicetk_from_notifications()
                if via_ssh and via_ssh.get("token"):
                    backend["token"] = via_ssh["token"]
                    backend["raw_url"] = via_ssh.get("raw_url")
                elif os.path.exists("/opt/115-station/config/setting.yaml"):
                    try:
                        with open("/opt/115-station/config/setting.yaml",
                                  "r", encoding="utf-8") as f:
                            m = re.search(r'"token":"([a-f0-9]+)"', f.read())
                        if m:
                            backend["token"] = m.group(1)
                            backend["raw_url"] = (cand + "/api/emby/webhook?token="
                                                  + m.group(1))
                            log("VICETK webhook token（setting.yaml 直读）: %s"
                                % backend["token"])
                    except OSError:
                        pass
                return backend
            # 均未命中但端口有服务，继续下一个端口
        return None

    def get_webhook_notifications(self):
        """读取 Emby Webhooks 插件已注册的通知目标（权威 VICETK 对接信息来源）。"""
        status, data = self._call("GET", "/Notification/Subscriptions", raw=False)
        if status == 200 and isinstance(data, list):
            return data
        # 4.8/4.10 通用：Webhooks 插件配置接口
        status, data = self._call(
            "GET", "/Plugins/85a7b1d4-fbda-4e85-a0a2-ac303c9946a4/Configuration")
        return data if status == 200 and isinstance(data, dict) else {}

    def vicetk_from_notifications(self):
        """从 Webhooks 通知配置反查 VICETK 地址（含 token 查询串）。

        Emby API 层不暴露通知目标读取端点（4.10 实测），故走 SSH 反查 users.db
        （Webhooks 插件把 Notifications JSON 存在 Emby 用户记录中）。
        需 --ssh 参数提供 SSH 连接信息；失败时静默返回 None，流程降级到端口探测。
        """
        if not self.ssh:
            return None
        host, user, password = self.ssh
        cmd = ("grep -a 'emby/webhook' /opt/emby/config/data/users.db "
               "| strings | grep -oE 'http[s]?://[a-zA-Z0-9./:_?=&-]{10,120}' | head -3")
        try:
            argv = ["plink", "-batch",
                    "-hostkey", "SHA256:HiYsAo0RPa+BE/+rZqDgn2VQWmsD29ogKtN8n89dJt8"]
            if password:
                argv += ["-pw", password]
            argv += ["%s@%s" % (user, host), cmd]
            out = subprocess.run(argv, capture_output=True, text=True, timeout=30).stdout
        except (OSError, subprocess.TimeoutExpired):
            return None
        for line in (out or "").splitlines():
            url = line.strip()
            if "api/emby/webhook" in url:
                parts = urllib.parse.urlsplit(url)
                return {"url": "%s://%s" % (parts.scheme, parts.netloc),
                        "kind": "vicetk",
                        "events_path": parts.path,
                        "token": (urllib.parse.parse_qs(parts.query).get("token") or [None])[0],
                        "raw_url": url}
        return None

    def plugin_dir_candidates(self):
        """定位插件目录：以 Emby data 目录为锚点，按平台推断（与 ETK 定位逻辑等价）。"""
        info = self.system_info()
        data_dir = info.get("DataPath") or ""
        plat = (info.get("Platform") or "").lower()
        cands = []
        if data_dir:
            cands.append(os.path.join(data_dir, "plugins"))
            if plat == "windows":
                cands.append(os.path.join(data_dir, "programdata", "plugins"))
        # 常见默认安装位置兜底
        cands += [
            os.path.expandvars(r"%APPDATA%\\Emby-Server\\programdata\\plugins"),
            "/var/lib/emby/plugins",
            "/config/plugins",
        ]
        seen, out = set(), []
        for c in cands:
            if c and c not in seen:
                seen.add(c)
                out.append(c)
        return out

    def plugin_installed(self):
        status, plugins = self._call("GET", "/Plugins")
        if status != 200 or not isinstance(plugins, list):
            return False
        return any(p.get("Id", "").lower() == PLUGIN_ID for p in plugins)

    def get_plugin_config(self):
        status, data = self._call("GET", "/Plugins/%s/Configuration" % PLUGIN_ID)
        return data if status == 200 and isinstance(data, dict) else {}

    def set_plugin_config(self, config):
        status, _ = self._call("POST", "/Plugins/%s/Configuration" % PLUGIN_ID, config)
        return status in (200, 204)

    def upload_dll(self, dll_bytes):
        """Emby 4.9+ 支持 /Plugins/{id}/DLL 直传安装；4.8 返回 404 时降级提示手动放置。"""
        status, _, _ = self._call(
            "POST", "/Plugins/%s/DLL" % PLUGIN_ID, dll_bytes,
            headers={"Content-Type": "application/octet-stream"}, raw=True)
        return status in (200, 204)

    def restart(self):
        status, _ = self._call("POST", "/Administration/Server/Restart")
        if status not in (200, 204):
            status2, _ = self._call("POST", "/System/Restart")  # 兼容旧路由
            return status2 in (200, 204)
        return True

    def register_webhook_notification(self, name, url, token):
        """向 Emby Webhooks 插件注册通知目标（通用 REST Notification API）。

        Emby 4.8/4.10: POST /Notifications/{key} 更新已存在目标；PUT /Notifications/{key} 新建。
        VICETK 已有目标时保留，Link 目标独立注册，互不影响。
        """
        body = {
            "NotifierKey": "webhooknotifications",
            "FriendlyName": name,
            "Enabled": True,
            "Options": {"Url": url + ("?token=" + token if token else "")},
            "EventIds": ["library.new", "library.deleted", "library.updated"],
        }
        for method in ("PUT", "POST"):
            status, _ = self._call("POST" if method == "POST" else "POST",
                                   "/Notifications/webhooknotifications", body)
            if status in (200, 204):
                return True
        return False

    # --- 验证
    def ping_plugin(self, event_token, timeout_s=90):
        """端到端验证：轮询插件入站回调 ping 接口。

        Emby 4.10+ 对 /api/* 路由有全局鉴权前置：须同时携带有效 Emby 凭据
        （self.token，API KEY 或 AccessToken）与插件 X-Link-Token。
        """
        deadline = time.time() + timeout_s
        url = self.base + "/api/link/ping"
        headers = {"X-Link-Token": event_token or ""}
        if self.token:
            headers["X-Emby-Token"] = self.token
        while time.time() < deadline:
            status, _, body = http_request(url, "GET", None, headers, timeout=5)
            if status == 200:
                try:
                    return json.loads(body.decode("utf-8"))
                except ValueError:
                    return {"status": "ok"}
            time.sleep(3)
        return None


# ---------------------------------------------------------------- install flow

def guess_system_url(emby_url, service_url, port=None):
    """自动识别联动服务地址（类 ETK 内网地址自动识别 + 手动指定优先）。

    port 为 serve 模式实际绑定的端口（按部署自动顺延后），未传时读 state.json。
    """
    if service_url:
        return service_url  # 手动配置优先
    state = load_state()
    port = port or state.get("service_port") or 5257
    host = urllib.parse.urlsplit(emby_url).hostname or ""
    # Emby 与联动服务同机（回环/同 IP）时直接用本机局域网地址
    if host in ("127.0.0.1", "localhost", "::1", local_ip()):
        return "http://%s:%s" % (local_ip(), port)
    return service_url or "http://%s:%s" % (local_ip(), port)


def gen_token():
    return os.urandom(16).hex()


# ---------------------------------------------------------------- Docker Socket 部署（ETK 同款方案）
# ETK（hbq0405/emby-toolkit handler/etk_plugin_update.py）的自动部署机制：
#   经挂载的 /var/run/docker.sock 调 Docker API——定位 Emby 容器 → 从 Mounts 解析
#   插件目录 → put_archive 写入 DLL（tar 流，先备份 .bak）→ container.restart →
#   轮询 /Plugins 确认加载。全程不经 SSH，工具与 Emby 同机（或共享 docker.sock）即可。

DOCKER_SOCK_CANDIDATES = ["/var/run/docker.sock", "/run/docker.sock"]


class DockerSocketClient:
    """极简 Docker Engine API 客户端（HTTP/1.1 over Unix socket，纯标准库）。"""

    def __init__(self, sock_path=None):
        path = sock_path
        if not path:
            for c in DOCKER_SOCK_CANDIDATES:
                if os.path.exists(c):
                    path = c
                    break
        if not path or not os.path.exists(path):
            raise FileNotFoundError("docker.sock 不可用（本机非 Emby 宿主机？）")
        self.sock_path = path

    @staticmethod
    def _dechunk(data):
        out = b""
        while True:
            i = data.find(b"\r\n")
            if i < 0:
                break
            size = int(data[:i].split(b";")[0] or b"0", 16)
            if size == 0:
                break
            out += data[i + 2:i + 2 + size]
            data = data[i + 2 + size + 2:]
        return out

    def request(self, method, path, body=None, ctype="application/json", timeout=60):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect(self.sock_path)
        # 大 body（tar 归档）一次性 sendall 可能触发对端缓冲重置，分块发送更稳
        hdrs = {"Host": "docker", "Connection": "close"}
        if body is not None:
            hdrs["Content-Type"] = ctype
            hdrs["Content-Length"] = str(len(body))
        req = "%s %s HTTP/1.1\r\n" % (method, path)
        req += "".join("%s: %s\r\n" % kv for kv in hdrs.items()) + "\r\n"
        payload = req.encode("utf-8", "replace") + (body or b"")
        view = memoryview(payload)
        while view:
            n = s.send(view[:65536])
            view = view[n:]
        buf = b""
        s.shutdown(socket.SHUT_WR)  # 请求发完即半关闭，避免大归档后读阻塞/重置
        while True:
            try:
                chunk = s.recv(65536)
            except (ConnectionResetError, socket.timeout):
                break  # 对端响应后关闭连接视为正常结束
            if not chunk:
                break
            buf += chunk
        s.close()
        head, _, payload = buf.partition(b"\r\n\r\n")
        lines = head.decode("latin1").split("\r\n")
        status = int(lines[0].split()[1]) if lines and lines[0].split() else 0
        rh = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                rh[k.strip().lower()] = v.strip()
        if rh.get("transfer-encoding", "").lower() == "chunked":
            payload = self._dechunk(payload)
        return status, rh, payload

    def list_containers(self):
        st, _, p = self.request("GET", "/containers/json?all=1")
        return json.loads(p.decode("utf-8")) if st == 200 else []

    def inspect(self, cid):
        st, _, p = self.request("GET", "/containers/%s/json" % cid)
        return json.loads(p.decode("utf-8")) if st == 200 else {}

    def restart(self, cid, t=10):
        st, _, _ = self.request("POST", "/containers/%s/restart?t=%d" % (cid, t), timeout=90)
        return st in (200, 204)

    def get_archive(self, cid, dir_path):
        st, _, p = self.request(
            "GET", "/containers/%s/archive?path=%s" % (cid, urllib.parse.quote(dir_path, safe="")),
            timeout=60)
        return st == 200, p

    def put_archive(self, cid, dir_path, tar_bytes):
        st, _, p = self.request(
            "PUT",
            "/containers/%s/archive?path=%s" % (cid, urllib.parse.quote(dir_path, safe="")),
            body=tar_bytes, ctype="application/x-tar", timeout=120)
        return st in (200,)


def _is_emby_container(insp):
    """ETK 同款判定：镜像/名称含 embyserver|emby，排除工具自身类容器。"""
    cfg = insp.get("Config") or {}
    image = str(cfg.get("Image") or "").lower()
    name = str(insp.get("Name") or "").lstrip("/").lower()
    labels = " ".join(str(v or "").lower() for v in (cfg.get("Labels") or {}).values())
    hay = " ".join([image, name, labels])
    if any(m in hay for m in ("emby-toolkit", "etk-mediainfo-bridge", "vicetk",
                              "115-station", "hbq0405/emby-toolkit")):
        return False
    repo = image.split(":", 1)[0]
    tokens = {t for t in re.split(r"[^a-z0-9]+", repo) if t} | \
             {t for t in re.split(r"[^a-z0-9]+", name) if t}
    return (repo == "emby/embyserver" or repo.endswith("/embyserver")
            or repo.endswith("/emby") or "embyserver" in tokens or tokens == {"emby"})


def _candidate_plugins_paths(insp):
    """ETK 同款：从容器 Mounts 推断插件目录候选（/config → /config/plugins）。"""
    cands = []
    for m in insp.get("Mounts") or []:
        dest = str((m or {}).get("Destination") or "").rstrip("/")
        if dest == "/config":
            cands.append("/config/plugins")
        elif dest.endswith("/emby"):
            cands.append(dest + "/plugins")
    cands += ["/config/plugins", "/var/lib/emby/plugins"]
    return list(dict.fromkeys(cands))


def deploy_dll_via_docker_sock(dll_bytes):
    """ETK 同款自动部署：docker.sock 写 DLL + 容器重启。成功返回 (True, 描述)。"""
    try:
        dcli = DockerSocketClient()
    except FileNotFoundError as e:
        return False, str(e)

    cands = [c["Id"] for c in dcli.list_containers()
             if _is_emby_container(dcli.inspect(c["Id"]))]
    if not cands:
        return False, "Docker 中未发现 Emby 容器"
    if len(cands) > 1:
        return False, "发现多个 Emby 候选容器，无法唯一定位: %s" % ",".join(cands)
    cid = cands[0]
    insp = dcli.inspect(cid)
    cname = str(insp.get("Name") or "").lstrip("/")
    log("Docker Socket 定位 Emby 容器: %s (%s)" % (
        cname, (insp.get("Config") or {}).get("Image")))

    target_path = None
    for d in _candidate_plugins_paths(insp):
        st, _, _ = dcli.request("GET", "/containers/%s/archive?path=%s" % (
            cid, urllib.parse.quote(d, safe="")))
        if st == 200:
            target_path = d
            break
    if not target_path:
        return False, "无法确定 Emby 插件目录（Mounts 无 /config）"

    # 已存在旧 DLL 时先备份 .bak（ETK 同款）
    st, _, p = dcli.request("GET", "/containers/%s/archive?path=%s" % (
        cid, urllib.parse.quote(target_path + "/" + DLL_FILENAME, safe="")))
    if st == 200:
        try:
            old = tarfile.open(fileobj=io.BytesIO(p))
            for m in old.getmembers():
                if m.name.strip("./") == DLL_FILENAME:
                    bak = io.BytesIO()
                    with tarfile.open(fileobj=bak, mode="w") as t:
                        info = tarfile.TarInfo(DLL_FILENAME + ".bak")
                        info.size = m.size
                        info.mode = 0o644
                        info.mtime = int(time.time())
                        t.addfile(info, old.extractfile(m))
                    if dcli.put_archive(cid, target_path, bak.getvalue()):
                        log("旧插件已备份为 %s/%s.bak" % (target_path, DLL_FILENAME))
                    break
        except (tarfile.TarError, KeyError):
            pass

    # put_archive 写入新 DLL
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as t:
        info = tarfile.TarInfo(DLL_FILENAME)
        info.size = len(dll_bytes)
        info.mode = 0o644
        info.mtime = int(time.time())
        t.addfile(info, io.BytesIO(dll_bytes))
    if not dcli.put_archive(cid, target_path, archive.getvalue()):
        return False, "put_archive 写入失败"
    log("DLL 已写入容器 %s:%s/%s" % (cname, target_path, DLL_FILENAME))
    return True, "%s:%s" % (cname, target_path)


def restart_emby_via_docker_sock():
    """ETK 同款：经 docker.sock 重启 Emby 容器。"""
    try:
        dcli = DockerSocketClient()
    except FileNotFoundError as e:
        return False, str(e)
    cands = [c["Id"] for c in dcli.list_containers()
             if _is_emby_container(dcli.inspect(c["Id"]))]
    if len(cands) != 1:
        return False, "Emby 容器定位失败 (%d)" % len(cands)
    ok = dcli.restart(cands[0], t=10)
    return ok, cands[0]


PLINK_HOSTKEY = "SHA256:HiYsAo0RPa+BE/+rZqDgn2VQWmsD29ogKtN8n89dJt8"


def _ssh_run(ssh, script, timeout=60):
    """在 Emby 主机上执行 shell（plink 免交互模板），返回 stdout 或 None。"""
    host, user, password = ssh
    argv = ["plink", "-batch", "-hostkey", PLINK_HOSTKEY]
    if password:
        argv += ["-pw", password]
    argv += ["%s@%s" % (user, host), script]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return r.stdout
    except (OSError, subprocess.TimeoutExpired) as ex:
        log("SSH 执行失败: %s" % ex)
        return None


def deploy_dll_via_ssh(ssh, dll_bytes, plugin_dirs):
    """经 SSH/SFTP 把 DLL 直写到远端插件目录（自动部署核心）。

    目录判定：plugin_dirs 为 Emby 系统信息推断的候选，逐个探测远端是否存在，
    取第一个存在的；都不存在时用第一个候选自动创建。
    返回 True/False。
    """
    host, user, password = ssh
    # 目录判定（ETK 同款思想）：Emby 容器的插件目录以容器 Mounts 为准——
    # 从 docker inspect 找 emby 容器挂载的 config 目录，插件目录 = <挂载源>/plugins。
    # 仅当 docker 不可用时才退回对候选列表做远端存在性探测。
    target = None
    # plink 将整个 script 交给远端 sh；远端 sh 自己解析 $ 与命令替换，
    # Python 端只需保证引号配对（用 chr() 拼接避免多层转义错误）。
    q1, q2 = chr(39), chr(34)   # ' 和 "
    script = ("cid=$(" + "docker ps --format " + q1 + "{{.ID}} {{.Names}} {{.Image}}" + q1
              + " 2>/dev/null | grep -iE " + q1 + "embyserver|emby" + q1
              + " | grep -viE " + q1 + "toolkit|vicetk|115" + q1
              + " | head -1 | awk " + q1 + "{print $1}" + q1 + "); "
              + "[ -n " + q2 + "$cid" + q2 + " ] && docker inspect $cid --format "
              + q1 + "{{range .Mounts}}{{.Source}}:{{.Destination}} {{end}}" + q1
              + " 2>/dev/null")
    out = _ssh_run(ssh, script, timeout=30) or ""
    for item in out.split():
        src, _, dest = item.partition(":")
        if not src or not dest:
            continue
        if dest.rstrip("/") == "/config":
            cand = src.rstrip("/") + "/plugins"
            probe = _ssh_run(ssh, "[ -d '%s' ] && echo YES" % cand) or ""
            if "YES" in probe:
                target = cand
                break
    if not target:
        # 回退：对候选列表做远端存在性探测（非 Docker 或 Mounts 不可读时）
        posix_dirs = []
        for d in plugin_dirs:
            p = d.replace("\\", "/")
            if re.match(r"^[A-Za-z]:/", p) or "AppData" in p:
                continue  # 本机 Windows 路径，远端不存在
            posix_dirs.append(p)
        if not posix_dirs:
            posix_dirs = ["/config/plugins", "/var/lib/emby/plugins"]
        q = chr(34)   # "
        d_var = q + "$d" + q
        dir_list = " ".join("'" + d + "'" for d in posix_dirs)
        check = ("for d in %s; do [ -d %s ] && echo %s && break; done"
                 % (dir_list, d_var, d_var))
        out = _ssh_run(ssh, check) or ""
        target = out.strip().splitlines()[0].strip() if out.strip() else None
        if not target:
            target = posix_dirs[0]
            if _ssh_run(ssh, "mkdir -p '%s' && echo OK" % target) is None:
                log("SSH 自动部署失败: 无法创建目录 %s" % target)
                return False
    log("SSH 自动部署: 目标目录 %s@%s" % (target, host))

    # 写临时文件后原子移动（避免 Emby 半截加载）。pscp 不支持 stdin，先落本地临时文件
    import hashlib
    import tempfile
    local_tmp = os.path.join(tempfile.gettempdir(), "link_deploy.dll")
    with open(local_tmp, "wb") as f:
        f.write(dll_bytes)
    tmp = target + "/.link_upload.tmp"
    argv = ["pscp", "-batch", "-hostkey", PLINK_HOSTKEY]
    if password:
        argv += ["-pw", password]
    argv += [local_tmp, "%s@%s:%s" % (user, host, tmp)]
    try:
        r = subprocess.run(argv, capture_output=True, timeout=120)
        if r.returncode != 0:
            log("SSH 自动部署失败: pscp 退出码 %d %s" % (r.returncode, r.stderr[:200]))
            return False
    except (OSError, subprocess.TimeoutExpired) as ex:
        log("SSH 自动部署失败: %s" % ex)
        return False
    q2 = chr(39)
    mv_cmd = ("mv %s%s%s %s%s/%s%s && md5sum %s%s/%s%s"
              % (q2, tmp, q2, q2, target, DLL_FILENAME, q2, q2, target, DLL_FILENAME, q2))
    out = _ssh_run(ssh, mv_cmd)
    if out is None or not out.strip():
        log("SSH 自动部署失败: 原子移动失败 (cmd=%s)" % mv_cmd)
        return False
    local_md5 = __import__("hashlib").md5(dll_bytes).hexdigest()
    remote_md5 = (out.strip().split() or [""])[0]
    if remote_md5 and remote_md5 != local_md5:
        log("SSH 自动部署失败: MD5 不一致 local=%s remote=%s" % (local_md5, remote_md5))
        return False
    log("DLL 已自动部署: %s@%s (MD5 %s 校验通过)" % (
        "%s:%s" % (host, target), "", remote_md5[:12]))
    return True


def restart_emby_and_wait(timeout_s=120):
    """重启 Emby 并等待插件加载（自动启用核心）。

    优先级：docker.sock 重启（ETK 同款，无凭据）> Emby API 重启（需管理员令牌）。
    等待判据：/System/Info 可访问 且 /Plugins 列表含 Link 插件。
    """
    ok, desc = restart_emby_via_docker_sock()
    if ok:
        log("Emby 容器已重启 (%s)" % desc)
    else:
        c = _LAST_CLIENT
        if c is not None and c.restart():
            log("Emby API 重启已触发")
        else:
            log("警告: 自动重启不可用（docker.sock 与 API 均失败），等待人工重启")
    return wait_emby_ready(timeout_s)


def wait_emby_ready(timeout_s=120):
    """轮询等待 Emby 可访问且 Link 插件出现在 /Plugins。"""
    deadline = time.time() + timeout_s
    c = _LAST_CLIENT
    while time.time() < deadline:
        if c is not None:
            st, _ = c._call("GET", "/System/Info")
            if st == 200:
                if c.plugin_installed():
                    log("Emby 已就绪，Link 插件已加载")
                    return True
                log("Emby 已回来，插件尚未出现在 /Plugins，继续等待...")
        time.sleep(3)
    return False


# 全局最近一次 install 的 client（restart_emby_and_wait 用于探测）
_LAST_CLIENT = None


def cmd_install(args):
    dll_bytes, dll_version = read_dll_and_version(args.dll)
    log("插件版本: %s (%d KB)" % (dll_version, len(dll_bytes) // 1024))

    client = EmbyClient(args.emby_url, args.emby_user, args.emby_pass, token=args.api_key,
                        ssh=(args.ssh_host, args.ssh_user, args.ssh_pass)
                        if args.ssh_host else None)
    # Docker 部署端口发现（按部署同步，不写死）：SSH 可用时先读 vicetk 容器实际映射端口
    if client.ssh:
        dports = discover_vicetk_port_via_docker(client.ssh)
        if dports:
            log("Docker 部署端口发现: %s" % "; ".join(
                "%s(%s)=%d" % (nm, net, p) for p, nm, net in dports))
            client.docker_ports = dports
    info = client.system_info()
    log("Emby Server: %s %s (platform=%s)" % (
        info.get("ServerName"), info.get("Version"), info.get("Platform")))

    if not client.authenticate():
        sys.exit(1)
    globals()["_LAST_CLIENT"] = client

    # 1) 定位插件目录
    dirs = client.plugin_dir_candidates()
    log("插件目录候选: %s" % "; ".join(dirs))

    # 2) 自动部署 DLL（ETK 同款优先级：docker.sock > Emby API 直传 > 本机直写/SSH > 手动指引）
    #    docker.sock 无需任何凭据，是 ETK 的默认通道——只要本工具与 Emby 同宿主机即可。
    installed = client.plugin_installed()
    deployed = False
    if (not installed or args.force_deploy):
        ok, desc = deploy_dll_via_docker_sock(dll_bytes)
        if ok:
            deployed = True
        elif installed:
            log("docker.sock 部署跳过（%s）——插件已安装，继续配置" % desc)
        else:
            if client.upload_dll(dll_bytes):
                log("DLL 已通过 Emby API 直传安装")
                deployed = True
            elif args.dll_dir:
                target = next((d for d in dirs if os.path.isdir(d)), dirs[0])
                os.makedirs(target, exist_ok=True)
                with open(os.path.join(target, DLL_FILENAME), "wb") as f:
                    f.write(dll_bytes)
                log("DLL 已部署: %s" % target)
                deployed = True
            elif client.ssh and deploy_dll_via_ssh(client.ssh, dll_bytes, dirs):
                deployed = True
            else:
                log("自动部署均不可用（docker.sock: %s）。" % desc)
                log("请手动将 %s 放入上述插件目录之一后重试。" % DLL_FILENAME)
                sys.exit(3)

    # 2b) 自动重启 Emby 加载插件（DLL 新部署、或插件已在且未禁用重启时）
    if deployed or (installed and not args.no_restart):
        if not restart_emby_and_wait(timeout_s=120):
            log("警告: Emby 重启等待超时，继续尝试验证")

    # 3) 联动后端自动发现（IP/端口按实际运行的后端取，不写死）
    event_token = gen_token()
    backend = None
    if not args.service_url:
        # 3a. 从 Emby Webhooks 通知配置反查（VICETK 已对接时为权威来源）
        backend = client.vicetk_from_notifications()
        if backend:
            log("自动发现联动后端（Webhooks 配置反查）: %s %s -> %s" % (
                backend["kind"], backend["url"],
                (backend["raw_url"] or backend["url"])[:80]))
        # 3b. 端口探测（6060/5257/8097）
        if backend is None:
            backend = client.discover_backend()
            if backend:
                log("自动发现联动后端（端口探测）: %s %s" % (backend["kind"], backend["url"]))

    if backend and backend.get("kind") == "vicetk":
        # VICETK 模式：VICETK 的事件入口是 /api/emby/webhook?token=xx（Emby webhook 契约），
        # 与插件出站契约（POST {ServerUrl}/api/link/events）不同。
        # 方案：link-service 作为 VICETK 的协议适配层——插件把事件推到 link-service，
        #       由 link-service 转成 Emby-webhook 格式转发给 VICETK。
        # ServerUrl 指向 link-service 实际运行地址（端口从 state 读——serve 模式
        # 绑定后写入，可能因占用已顺延；消除硬编码）；
        # VICETK 地址记录到 state，由 serve 模式读取并转发。
        system_url = args.service_url or guess_system_url(args.emby_url, None,
                                                          port=args.service_port)
        state = load_state()
        state["vicetk"] = backend
        save_state(state)
        log("VICETK 检测到: %s" % (backend.get("raw_url") or backend["url"]))
        log("ServerUrl 指向本服务 %s，事件将由本服务适配转发至 VICETK" % system_url)
    else:
        system_url = args.service_url or guess_system_url(args.emby_url, None,
                                                          port=args.service_port)

    config = client.get_plugin_config()
    config.update({
        "ServerUrl": system_url,
        "ApiKey": gen_token(),
        "EventToken": event_token,
        "DebounceSeconds": args.debounce,
        "SyncMovies": True,
        "SyncEpisodes": True,
    })
    if client.set_plugin_config(config):
        log("插件配置已回写: ServerUrl=%s Debounce=%ds" % (system_url, args.debounce))
    else:
        log("警告: 配置回写失败（插件可能未加载），重启 Emby 后在配置页手动确认")

    # 3c) 将插件回调注册为 Emby Webhooks 通知目标（联动服务可收到官方 webhook 事件流）
    if args.register_webhook and backend:
        hook_url = system_url + "/api/link/events"
        ok = client.register_webhook_notification("Link", hook_url, config["ApiKey"])
        log("Webhooks 通知注册: %s -> %s" % ("成功" if ok else "失败(手动在 Webhooks 插件配置)", hook_url))

    # 4) 强制重启（--restart 时再次重启；注意配置回写在重启后需重新加载才生效的场景
    #    已由 Emby 配置持久化保证——配置文件在重启后自动加载）
    if args.restart:
        log("强制再次重启 Emby...")
        restart_emby_and_wait(timeout_s=120)

    # 5) 端到端验证（回调鉴权用刚回写的 EventToken，无需依赖 state）
    log("端到端验证 /api/link/ping ...")
    result = client.ping_plugin(event_token, timeout_s=args.wait)
    if result:
        log("安装验证通过: %s" % json.dumps(result, ensure_ascii=False))
        state = load_state()
        state["emby"] = {"url": args.emby_url, "token": client.token, "user_id": client.user_id}
        # 双令牌语义：
        #   event_token  = 插件 EventToken（入站：联动服务调插件 /api/link/* 用）
        #   push_token   = 插件 ApiKey（出站：插件推事件时带 X-Link-Token，服务端校验它）
        state["event_token"] = event_token
        state["push_token"] = config.get("ApiKey")
        save_state(state)
        log("一键安装完成。 双令牌已同步: event_token/push_token")
    else:
        log("警告: %d 秒内未收到插件 ping 响应。" % args.wait)
        log("排查: 1) DLL 是否已放入插件目录 2) Emby 是否已重启加载插件 3) 配置页 EventToken 是否一致")
        sys.exit(4)


# ---------------------------------------------------------------- VICETK 适配转发

# 插件事件类型 -> Emby webhook 事件名（VICETK 按 Emby 官方 webhook 契约消费）。
# 实测 VICETK 只消费入库类事件（item.add / item.deleted）；item.updated 不在其
# 识别列表（打日志忽略），故 Reconcile/Updated 也映射为 item.add 交其幂等去重。
EMBY_EVENT_MAP = {
    "Added": "item.add",
    "Updated": "item.add",
    "Removed": "item.deleted",
    "Reconcile": "item.add",
}


def forward_to_vicetk(events):
    """把插件事件批次转为 Emby webhook 格式转发给 VICETK（后台线程执行）。"""
    vicetk = load_state().get("vicetk")
    if not vicetk:
        return
    url = vicetk["url"] + vicetk["events_path"]
    if vicetk.get("token"):
        url += "?token=" + vicetk["token"]
    forwarded = 0
    for ev in events:
        payload = {
            "Event": EMBY_EVENT_MAP.get(ev.get("eventType"), "item.updated"),
            "Item": {
                "Id": ev.get("id"),
                "Name": ev.get("name"),
                "Type": ev.get("type"),
                "Path": ev.get("path"),
            },
            "ServerId": "emby-link",
        }
        try:
            status, _, _ = http_request(url, "POST", payload,
                                        {"Content-Type": "application/json"}, timeout=8)
            if status == 200:
                forwarded += 1
            else:
                log("VICETK 转发非 200: HTTP %s (%s)" % (status, ev.get("name")))
        except Exception as ex:
            log("VICETK 转发失败: %s (%s)" % (ex, ev.get("name")))
    if events:
        log("VICETK 转发完成: %d/%d" % (forwarded, len(events)))


# ---------------------------------------------------------------- serve mode

class LinkHandler(BaseHTTPRequestHandler):
    server_version = "LinkService/1.0"
    state = load_state()
    recent_events = []          # 保留最近 100 批
    event_seen = threading.Event()

    # --- helpers
    def _json(self, code, obj):
        payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def log_message(self, fmt, *args):
        pass  # 静默默认访问日志

    # --- routes
    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/link/api/version":
            _, version = read_dll_and_version()
            return self._json(200, {"plugin": PLUGIN_NAME, "version": version,
                                    "dllUrl": "/link/api/dll"})
        if path == "/link/api/dll":
            data, _ = read_dll_and_version()
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", 'attachment; filename="%s"' % DLL_FILENAME)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if path == "/link/api/status":
            return self._json(200, {
                "events_count": self.state.get("events_count", 0),
                "last_event_at": self.state.get("last_event_at"),
                "emby": self.state.get("emby"),
                "recent": self.recent_events[-10:],
            })
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?")[0]
        if path == "/api/link/events":
            return self._handle_events()
        if path == "/link/api/install":
            return self._handle_remote_install()
        return self._json(404, {"error": "not found"})

    def _handle_events(self):
        # 每次请求重读 state.json：install 模式会更新令牌/VICETK 配置，服务进程需感知
        self.state = load_state()
        # 出站校验用 push_token（= 插件配置里的 ApiKey）；兼容旧的单令牌字段
        accepted = {self.state.get("push_token"), self.state.get("event_token")}
        accepted.discard(None)
        provided = self.headers.get("X-Link-Token")
        if accepted and provided not in accepted:
            return self._json(401, {"error": "bad token"})
        try:
            batch = json.loads(self._read_body().decode("utf-8"))
        except ValueError:
            return self._json(400, {"error": "bad json"})
        events = batch.get("events") or []
        self.state["events_count"] = self.state.get("events_count", 0) + len(events)
        self.state["last_event_at"] = datetime.now(timezone.utc).isoformat()
        save_state(self.state)
        self.recent_events.append({
            "at": self.state["last_event_at"],
            "batchType": batch.get("batchType"),
            "count": len(events),
            "sample": [e.get("name") for e in events[:3]],
        })
        self.recent_events[:] = self.recent_events[-100:]
        self.event_seen.set()
        log("收到事件批次: type=%s count=%d (累计 %d)" % (
            batch.get("batchType"), len(events), self.state["events_count"]))
        # VICETK 适配转发：把插件事件转成 Emby-webhook 格式异步推给 VICETK
        threading.Thread(target=forward_to_vicetk, args=(events,), daemon=True).start()
        return self._json(200, {"status": "ok"})

    def _handle_remote_install(self):
        """远程一键安装：body 为 install 参数 JSON（emby_url 等），复用 install 流程。"""
        try:
            params = json.loads(self._read_body().decode("utf-8"))
        except ValueError:
            return self._json(400, {"error": "bad json"})
        ns = argparse.Namespace(
            emby_url=params.get("embyUrl") or "",
            api_key=params.get("apiKey"),
            emby_user=params.get("embyUser"),
            emby_pass=params.get("embyPass"),
            dll=None, dll_dir=None,
            service_url=params.get("serviceUrl"),
            ssh_host=params.get("sshHost"),
            ssh_user=params.get("sshUser", "root"),
            ssh_pass=params.get("sshPass"),
            service_port=self.state.get("service_port"),
            debounce=params.get("debounce", 15),
            restart=bool(params.get("restart")),
            wait=params.get("wait", 90),
        )
        if not ns.emby_url:
            return self._json(400, {"error": "embyUrl required"})
        # 安装在后台线程执行，避免长阻塞
        threading.Thread(target=cmd_install, args=(ns,), daemon=True).start()
        return self._json(202, {"status": "install started"})


def cmd_serve(args):
    # 端口按部署自动同步：首选 --port；被占用时自动顺延，并把实际端口写入
    # state.json（install 模式读它生成 ServerUrl，全链路一致，无硬编码）。
    port = find_free_port(args.port)
    if port != args.port:
        log("端口 %d 已被占用，自动改用 %d" % (args.port, port))
    state = load_state()
    state["service_port"] = port
    state["requested_port"] = args.port
    save_state(state)

    log("联动服务启动: http://%s:%d" % (local_ip(), port))
    log("  事件接收:  POST /api/link/events")
    log("  插件下载:  GET  /link/api/dll")
    log("  状态查看:  GET  /link/api/status")
    log("  远程安装:  POST /link/api/install  {embyUrl, embyUser, embyPass, ...}")
    httpd = ThreadingHTTPServer(("0.0.0.0", port), LinkHandler)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log("服务停止")


# ---------------------------------------------------------------- cli

def main():
    ap = argparse.ArgumentParser(description="Emby 联动服务端（类 ETK 一键安装 + 事件接收）")
    sub = ap.add_subparsers(dest="mode", required=True)

    ap_serve = sub.add_parser("serve", help="启动联动服务")
    ap_serve.add_argument("--port", type=int, default=5257)
    ap_serve.set_defaults(func=cmd_serve)

    ap_inst = sub.add_parser("install", help="一键安装插件到 Emby")
    ap_inst.add_argument("--emby-url", required=True, help="Emby 地址，如 http://127.0.0.1:8096")
    ap_inst.add_argument("--api-key", help="Emby API KEY（管理员级，免账号密码；与 --emby-user 二选一）")
    ap_inst.add_argument("--emby-user", help="Emby 管理员用户名（自动鉴权）")
    ap_inst.add_argument("--emby-pass", help="Emby 管理员密码")
    ap_inst.add_argument("--dll", help="自定义 DLL 路径（默认随包 plugins/ 下）")
    ap_inst.add_argument("--dll-dir", action="store_true",
                         help="与本机 Emby 同机时直写插件目录")
    ap_inst.add_argument("--force-deploy", action="store_true",
                         help="插件已安装时也强制重新部署 DLL（版本更新用）")
    ap_inst.add_argument("--no-restart", action="store_true",
                         help="禁止自动重启 Emby（默认 DLL 部署后自动重启加载）")
    ap_inst.add_argument("--service-url", help="联动服务地址（默认自动发现 VICETK/link-service）")
    ap_inst.add_argument("--ssh-host", help="Emby 所在主机 SSH 地址（用于反查 Webhooks 配置发现 VICETK）")
    ap_inst.add_argument("--ssh-user", default="root", help="SSH 用户（默认 root）")
    ap_inst.add_argument("--ssh-pass", help="SSH 密码")
    ap_inst.add_argument("--register-webhook", action="store_true",
                         help="将插件回调注册到 Emby Webhooks 通知（联动服务接收官方事件流）")
    ap_inst.add_argument("--debounce", type=int, default=15, help="事件去抖秒数")
    ap_inst.add_argument("--restart", action="store_true", help="安装后重启 Emby")
    ap_inst.add_argument("--wait", type=int, default=90, help="端到端验证超时秒数")
    ap_inst.add_argument("--service-port", type=int, default=None,
                         help="联动服务实际端口（默认读 state.json 中 serve 记录的值）")
    ap_inst.set_defaults(func=cmd_install)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
