"""NAS Care v0.3.0 — 受控操作模块。

定位变化：v0.3.0 从“只监控”扩展为“监控 + 受控操作”。
本模块只含操作逻辑（不含 HTTP）；HTTP 接线在 nasdash.py，
路由按 /api/ro/*（只读）与 /api/op/*（操作）分离。

安全约定（2026-12-01 三模型会诊综合结论 D1–D13）：
- 所有写操作只接受固定操作 id / 固定命令 argv，绝不 shell=True，
  绝不把用户输入拼进命令或 YAML；
- 所有文件操作先过路径沙箱（realpath + commonpath），禁符号链接逃逸；
- 清理/重命名/部署/更新四类操作各有独立开关，总开关默认关闭；
- 所有写操作写审计日志（JSON Lines，0600，5MB 轮转，无删除接口）；
- 自动更新必须 Ed25519 离线签名 + SHA-256 双重校验，验签走系统 openssl；
- 不读 /etc/shadow；不输出完整日志；敏感值（密码/Token/环境变量）
  绝不进审计日志、错误日志与前端返回值。
"""

import hashlib
import heapq
import hmac
import json
import os
import re
import secrets
import subprocess
import tarfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import health

SCHEMA_VERSION = 1
OPS_VERSION = "0.3.1"

# ---------------------------------------------------------------- 设置
# settings.json（data/ 目录）：schema_version + 总开关 + 每类独立开关 +
# 重命名/扫描根目录白名单 + 天气城市 + 自动检查更新开关。
# 总开关与每类开关默认全部关闭；首次开启须重新输入登录密码（nasdash 侧校验）。

SETTINGS_FILE = "settings.json"
AUDIT_FILE = "audit.log"
AUDIT_MAX_BYTES = 5 * 1024 * 1024

OP_CATEGORIES = ("apps", "cleanup", "rename", "update")

DEFAULT_SETTINGS = {
    "schema_version": SCHEMA_VERSION,
    "operations_enabled": False,
    "categories": {c: False for c in OP_CATEGORIES},
    "rename_roots": [],
    "scan_roots": [],
    "weather_city": "",
    "auto_update_check": True,
    "apps_base": "/vol1/1000/docker/nas-care-apps",
}

# 扫描/重命名根目录禁区：系统目录与面板自身数据目录一律不许。
FORBIDDEN_ROOTS = ("/", "/etc", "/proc", "/sys", "/dev", "/root", "/boot",
                   "/usr", "/var", "/var/lib/docker", "/var/run", "/run",
                   "/sbin", "/bin", "/lib", "/lib64")


def load_settings(data_dir):
    """读设置；文件不存在或损坏时返回默认（损坏文件改名 .bak，不丢配置）。"""
    p = Path(data_dir) / SETTINGS_FILE
    st = json.loads(json.dumps(DEFAULT_SETTINGS))
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return st
    if not isinstance(raw, dict):
        return st
    st.update({k: v for k, v in raw.items() if k in DEFAULT_SETTINGS})
    cats = raw.get("categories")
    if isinstance(cats, dict):
        for c in OP_CATEGORIES:
            if isinstance(cats.get(c), bool):
                st["categories"][c] = cats[c]
    for k in ("rename_roots", "scan_roots"):
        v = raw.get(k)
        if isinstance(v, list):
            st[k] = [str(x) for x in v if isinstance(x, str)][:16]
    if isinstance(raw.get("weather_city"), str):
        st["weather_city"] = raw["weather_city"][:40]
    if isinstance(raw.get("apps_base"), str) and raw["apps_base"].strip():
        st["apps_base"] = raw["apps_base"].strip()[:200]
    return st


def save_settings(data_dir, settings):
    """写设置（原子替换：先写 tmp 再 rename；文件 0600）。"""
    d = Path(data_dir)
    d.mkdir(parents=True, exist_ok=True)
    p = d / SETTINGS_FILE
    tmp = d / (SETTINGS_FILE + ".tmp")
    tmp.write_text(json.dumps(settings, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, p)
    return settings


def ops_enabled(settings, category=None):
    """总开关 +（可选）某类独立开关是否都开着。"""
    if not settings.get("operations_enabled"):
        return False
    if category is not None:
        return bool((settings.get("categories") or {}).get(category))
    return True


# ---------------------------------------------------------------- 审计日志

_AUDIT_LOCK = threading.Lock()


def audit(data_dir, action, details=None, client_ip=""):
    """追加一条审计记录（JSON Lines）。敏感值调用方必须先脱敏再传进来。"""
    d = Path(data_dir)
    try:
        d.mkdir(parents=True, exist_ok=True)
        p = d / AUDIT_FILE
        rec = {"ts": int(time.time()), "action": action,
               "ip": (client_ip or "")[:64],
               "details": details or {}}
        line = json.dumps(rec, ensure_ascii=False)
        with _AUDIT_LOCK:
            if p.exists() and p.stat().st_size > AUDIT_MAX_BYTES:
                try:
                    os.replace(p, d / (AUDIT_FILE + ".1"))
                except OSError:
                    pass
            with open(p, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            try:
                os.chmod(p, 0o600)
            except OSError:
                pass
    except Exception:
        pass


# ---------------------------------------------------------------- plan 令牌（预览→执行的绑定）
# 预览返回 plan_id + 内容哈希；执行时必须提交同一 plan_id，服务端核对
# “执行的就是用户看到的”，且 5 分钟内有效、用一次即失效。

_PLAN_LOCK = threading.Lock()
_PLANS = {}
_PLAN_TTL = 300


def new_plan(kind, payload):
    """payload 是预览时展示给用户的内容摘要；返回 (plan_id, content_hash)。"""
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    ch = hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]
    pid = "plan-" + secrets.token_hex(8)
    with _PLAN_LOCK:
        now = time.monotonic()
        for k in [k for k, v in _PLANS.items() if now - v["at"] > _PLAN_TTL]:
            del _PLANS[k]
        _PLANS[pid] = {"kind": kind, "hash": ch, "at": now,
                       "payload": payload}
    return pid, ch


def verify_plan(plan_id, kind, payload):
    """核对 plan：存在、种类一致、内容哈希一致、未过期；通过后立即失效。"""
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    ch = hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]
    with _PLAN_LOCK:
        p = _PLANS.pop(plan_id, None)
    if not p:
        return False, "plan 不存在或已使用"
    if p["kind"] != kind:
        return False, "plan 种类不符"
    if time.monotonic() - p["at"] > _PLAN_TTL:
        return False, "plan 已过期（5 分钟），请重新预览"
    if not hmac.compare_digest(p["hash"], ch):
        return False, "预览后内容已变化，请重新预览"
    return True, ""


def get_plan(plan_id):
    """只读取 plan 内容（导出/撤销用，不消耗）。"""
    with _PLAN_LOCK:
        p = _PLANS.get(plan_id)
        return dict(p) if p else None


# ---------------------------------------------------------------- 路径沙箱

def inside_root(path, roots):
    """realpath 解析后必须落在某个允许根内（commonpath 严格比对，
    防 /mnt/media 误匹配 /mnt/media2；目录本身是符号链接也拒绝）。"""
    try:
        real = os.path.realpath(path)
    except Exception:
        return False
    if os.path.islink(path):
        return False
    for r in roots:
        try:
            root = os.path.realpath(r)
        except Exception:
            continue
        try:
            if os.path.commonpath([real, root]) == root:
                return True
        except ValueError:
            continue
    return False


def validate_root(path, data_dir=None):
    """校验一个用户提交的根目录：绝对路径、存在、是目录、不在禁区内。"""
    if not isinstance(path, str) or not path.startswith("/"):
        return False, "根目录必须是绝对路径"
    if "\x00" in path or "\n" in path or "\r" in path:
        return False, "路径含非法字符"
    real = os.path.realpath(path)
    for f in FORBIDDEN_ROOTS:
        if f == "/":
            if real == "/":
                return False, "根目录不能是 /"
            continue
        try:
            if os.path.commonpath([real, f]) == f:
                return False, "该目录在禁区内，不可作操作根目录"
        except ValueError:
            pass
    if data_dir:
        try:
            if os.path.commonpath([real, os.path.realpath(data_dir)]) == \
                    os.path.realpath(data_dir):
                return False, "不能把面板数据目录作操作根目录"
        except ValueError:
            pass
    if not os.path.isdir(real):
        return False, "目录不存在"
    return True, ""


def safe_name(name):
    """重命名后的文件名校验：1–255 字符，禁 /、空字节、换行、.. 与 SMB 保留字符。"""
    if not isinstance(name, str):
        return False
    if not 1 <= len(name) <= 255:
        return False
    if name in (".", ".."):
        return False
    if re.search(r"[/\x00\n\r<>:\"|?*]", name):
        return False
    return True


# ---------------------------------------------------------------- 极小 YAML dumper
# 只支持 dict/list/str/int/bool/None；所有标量一律输出为双引号字符串并转义
# （\、"、换行、控制字符），用户输入只能变成无害字符串，绝无 YAML 注入。

def _yaml_scalar(v):
    if v is None:
        return '""'
    if isinstance(v, bool):
        return '"true"' if v else '"false"'
    if isinstance(v, (int, float)):
        return '"%s"' % v
    s = str(v)
    out = []
    for ch in s:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 32:
            out.append("\\u%04x" % ord(ch))
        else:
            out.append(ch)
    return '"%s"' % "".join(out)


def yaml_dump(obj, indent=0):
    """确定性序列化：dict 按插入顺序，list 用 '- '，缩进 2 空格。"""
    pad = "  " * indent
    lines = []
    if isinstance(obj, dict):
        if not obj:
            return pad + "{}\n"
        for k, v in obj.items():
            key = _yaml_scalar(str(k))
            if isinstance(v, (dict, list)) and v:
                lines.append("%s%s:" % (pad, key))
                lines.extend(yaml_dump(v, indent + 1).rstrip("\n").split("\n"))
            elif isinstance(v, dict):
                lines.append("%s%s: {}" % (pad, key))
            elif isinstance(v, list):
                lines.append("%s%s: []" % (pad, key))
            else:
                lines.append("%s%s: %s" % (pad, key, _yaml_scalar(v)))
        return "\n".join(lines) + "\n"
    if isinstance(obj, list):
        if not obj:
            return pad + "[]\n"
        for v in obj:
            if isinstance(v, (dict, list)) and v:
                sub = yaml_dump(v, indent + 1).rstrip("\n").split("\n")
                lines.append("%s- %s" % (pad, sub[0].lstrip()))
                lines.extend(sub[1:])
            else:
                lines.append("%s- %s" % (pad, _yaml_scalar(v)))
        return "\n".join(lines) + "\n"
    return pad + _yaml_scalar(obj) + "\n"


# ---------------------------------------------------------------- 通用任务（job）
# 长任务（扫描/部署/清理/更新）统一走 202 + job id，前端轮询取结果。

_JOB_LOCK = threading.Lock()
_JOBS = {}
_JOB_TTL = 3600
_JOB_SEQ = [0]


def new_job(kind, meta=None):
    with _JOB_LOCK:
        now = time.monotonic()
        for jid in [k for k, j in _JOBS.items()
                    if now - j.get("created_m", 0) > _JOB_TTL]:
            del _JOBS[jid]
        _JOB_SEQ[0] += 1
        jid = "%s%d" % (kind, _JOB_SEQ[0])
        job = {"id": jid, "kind": kind, "status": "running",
               "created_at": int(time.time()), "created_m": now,
               "result": None, "finished_at": None}
        if meta:
            job.update(meta)
        _JOBS[jid] = job
    return job


def finish_job(job_id, ok, result):
    with _JOB_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return
        job["status"] = "done" if ok else "failed"
        job["result"] = result
        job["finished_at"] = int(time.time())


def get_job(job_id):
    with _JOB_LOCK:
        job = _JOBS.get(job_id)
        return dict(job) if job else None


# 部署/清理/更新三类写操作全局互斥：同一时间只允许一个在跑，
# 避免清理删掉刚拉下来的镜像、更新时部署改了同一份 compose。
OPS_LOCK = threading.Lock()


def try_ops_lock():
    return OPS_LOCK.acquire(blocking=False)


def release_ops_lock():
    try:
        OPS_LOCK.release()
    except RuntimeError:
        pass

# ---------------------------------------------------------------- 应用中心
# 目录写死在代码里：固定 image+tag+digest，仓库白名单 docker.io/ghcr.io/
# lscr.io，禁止 latest、禁止用户自带 compose/镜像；不放 Portainer。
# digest 取自 Docker Hub API（2026-12-01），拉取后验 RepoDigests。
# 只支持首次部署，不支持覆盖/升级/删除已有应用。

APP_CATALOG = [
    {"id": "jellyfin", "name": "Jellyfin", "desc": "开源媒体服务器",
     "image": "jellyfin/jellyfin",
     "tag": "10.10.7",
     "digest": "sha256:7ae36aab93ef9b6aaff02b37f8bb23df84bb2d7a3f6054ec8fc466072a648ce2",
     "container_port": 8096, "host_port": 8096,
     "volumes": [("config", "/config"), ("media", "/media")],
     "mem_limit": "1024m"},
    {"id": "alist", "name": "Alist", "desc": "多网盘聚合文件列表",
     "image": "xhofe/alist",
     "tag": "v3.66.0",
     "digest": "sha256:afa909f81817770520df07515287eb3df3d4e3c6631ca28b02cbae8499149b39",
     "container_port": 5244, "host_port": 5244,
     "volumes": [("data", "/opt/alist/data")],
     "mem_limit": "512m"},
    {"id": "vaultwarden", "name": "Vaultwarden", "desc": "自托管密码库（Bitwarden 兼容）",
     "image": "vaultwarden/server",
     "tag": "1.37.5",
     "digest": "sha256:4fe17f415f90087377d37c755e0ea3cf189dcc6794e49cdd2a9adbb4937d9e1f",
     "container_port": 80, "host_port": 8080,
     "volumes": [("data", "/data")],
     "mem_limit": "512m"},
    {"id": "filebrowser", "name": "Filebrowser", "desc": "网页文件管理器",
     "image": "filebrowser/filebrowser",
     "tag": "v2.63.23",
     "digest": "sha256:a469ea076d4a1b4b1d86a41d130f2f536cd9da996a2b1fb39c0d7635f9d89b9a",
     "container_port": 80, "host_port": 8081,
     "volumes": [("database", "/database"), ("srv", "/srv")],
     "mem_limit": "256m"},
    {"id": "memos", "name": "Memos", "desc": "轻量笔记 / 碎片记录",
     "image": "neosmemo/memos",
     "tag": "26.11.3",
     "digest": "sha256:544d36b5f2a0747addb16e320bd601fddf626e29d71ddcbd371c3443c2636274",
     "container_port": 5230, "host_port": 5230,
     "volumes": [("data", "/var/opt/memos")],
     "mem_limit": "512m"},
    {"id": "uptime-kuma", "name": "Uptime Kuma", "desc": "服务状态监控",
     "image": "louislam/uptime-kuma",
     "tag": "1.23.17",
     "digest": "sha256:3d632903e6af34139a37f18055c4f1bfd9b7205ae1138f1e5e8940ddc1d176f9",
     "container_port": 3001, "host_port": 3001,
     "volumes": [("data", "/app/data")],
     "mem_limit": "512m"},
]

# 国内加速源：只做 registry mirror（改写 image 前缀重试），不改 image 名；
# 拉取后必须验 RepoDigests，失败即停、不自动降级到未经验证的镜像。
DOCKER_MIRRORS = ["docker.1ms.run", "docker.m.daocloud.io", "dockerproxy.net"]
GHCR_MIRRORS = ["ghcr.nju.edu.cn", "ghcr.m.daocloud.io"]
REGISTRY_ALLOW = ("docker.io", "ghcr.io", "lscr.io")

# 面板自身与 NAS 关键端口：部署时禁止占用。
RESERVED_PORTS = {22, 80, 443, 8006, 8066, 2026, 5666, 5667, 51820, 53}

IMAGE_REF_RE = re.compile(
    r"^(?:[a-z0-9.-]+(?::[0-9]+)?/)?[a-z0-9]+(?:[._-][a-z0-9]+)*"
    r"(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*:"
    r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}@sha256:[0-9a-f]{64}$")
APP_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,31}$")


def catalog_public():
    """给前端的目录：不含 digest 以外的任何敏感信息（digest 本就是公开的）。"""
    return [{"id": a["id"], "name": a["name"], "desc": a["desc"],
             "image": "%s:%s" % (a["image"], a["tag"]),
             "container_port": a["container_port"],
             "host_port": a["host_port"],
             "volumes": [v[0] for v in a["volumes"]]}
            for a in APP_CATALOG]


def _app_by_id(app_id):
    for a in APP_CATALOG:
        if a["id"] == app_id:
            return a
    return None


def _port_in_use(port):
    r = health.run_cmd(["ss", "-ltnH"], timeout=5)
    if r["rc"] != 0:
        return False  # ss 不可用时不误判，部署后由 docker 报错兜底
    for line in r["out"].splitlines():
        m = re.search(r":(\d+)\s*$", line.strip())
        if m and int(m.group(1)) == port:
            return True
    return False


def validate_deploy(app_id, host_port, data_base):
    """部署参数校验：全部失败都返回 (None, 错误信息)，不产生任何副作用。"""
    if not isinstance(app_id, str) or not APP_ID_RE.match(app_id or ""):
        return None, "应用 id 不合法"
    app = _app_by_id(app_id)
    if not app:
        return None, "应用不在目录内"
    if isinstance(host_port, bool) or not isinstance(host_port, int):
        try:
            host_port = int(host_port)
        except Exception:
            return None, "端口必须是整数"
    if not 1024 <= host_port <= 65535:
        return None, "端口只允许 1024–65535"
    if host_port in RESERVED_PORTS:
        return None, "端口 %d 为系统保留端口" % host_port
    if _port_in_use(host_port):
        return None, "端口 %d 已被占用" % host_port
    if not isinstance(data_base, str) or not data_base.startswith("/"):
        return None, "数据目录根必须是绝对路径"
    base = os.path.realpath(data_base)
    if not (base.startswith("/vol") or base.startswith("/mnt")
            or base.startswith("/media") or base.startswith("/data")):
        return None, "数据目录根必须在存储卷下（/vol、/mnt、/media、/data）"
    image_ref = "%s:%s@%s" % (app["image"], app["tag"], app["digest"])
    if not IMAGE_REF_RE.match(image_ref):
        return None, "目录内镜像引用格式异常（内部错误）"
    reg = app["image"].split("/")[0] if "/" in app["image"] else "docker.io"
    if "." in reg and reg not in REGISTRY_ALLOW:
        return None, "镜像仓库不在白名单内"
    return {"app": app, "host_port": host_port, "base": base,
            "image_ref": image_ref}, ""


def _compose_dict(app, host_port, app_dir, image_ref):
    """Compose 用 dict 表示，再经 yaml_dump 输出；用户输入只进已校验的值。"""
    volumes = []
    for name, cpath in app["volumes"]:
        volumes.append("%s/%s:%s" % (app_dir, name, cpath))
    return {
        "services": {
            app["id"]: {
                "image": image_ref,
                "container_name": "nascare-" + app["id"],
                "restart": "unless-stopped",
                "ports": ["0.0.0.0:%d:%d" % (host_port, app["container_port"])],
                "volumes": volumes,
                "environment": ["TZ=Asia/Shanghai"],
                "security_opt": ["no-new-privileges:true"],
                "mem_limit": app["mem_limit"],
                "pids_limit": 256,
                "labels": ["nascare.managed=1"],
            }
        }
    }


_FORBIDDEN_COMPOSE = ("privileged", "cap_add", "devices:", "pid:", "pid :",
                      "network_mode", "docker.sock", "userns_mode",
                      "security_opt:", "volumes_from")


def audit_compose_text(text):
    """生成后结构审计：命中任何一条直接拒绝部署。"""
    low = text.lower()
    for bad in _FORBIDDEN_COMPOSE:
        if bad == "security_opt:":
            # security_opt 本身是允许的加固项，但值里不许出现危险项
            continue
        if bad in low:
            return False, "compose 审计命中禁项：%s" % bad
    if "no-new-privileges:true" not in text:
        return False, "compose 缺少 no-new-privileges 加固"
    return True, ""


def _docker_ok():
    r = health.run_cmd(["docker", "info", "--format", "{{.ServerVersion}}"],
                       timeout=15)
    return r["rc"] == 0


def _pull_with_mirror(image_ref, app):
    """先直连拉；失败时改写 image 前缀走加速源重试，拉后验 RepoDigests。

    返回 (ok, used_mirror, error)。digest 不一致就删镜像并报错。
    """
    reg = app["image"].split("/")[0] if "/" in app["image"] else "docker.io"
    mirrors = GHCR_MIRRORS if reg == "ghcr.io" else DOCKER_MIRRORS
    candidates = [(image_ref, None)]
    for m in mirrors:
        if reg == "docker.io":
            mirrored = "%s/%s:%s@%s" % (m, app["image"], app["tag"],
                                        app["digest"])
        else:
            mirrored = image_ref.replace(reg, m, 1)
        candidates.append((mirrored, m))
    last_err = ""
    for ref, mirror in candidates:
        r = health.run_cmd(["docker", "pull", ref], timeout=600)
        if r["rc"] != 0:
            last_err = (r["err"] or r["out"] or "pull 失败")[:200]
            continue
        # 验 RepoDigests：只比 sha256 后缀（registry 前缀归一化后可能不同）
        insp = health.run_cmd(
            ["docker", "inspect", "--format", "{{index .RepoDigests 0}}", ref],
            timeout=15)
        got = (insp["out"] or "").strip()
        got_digest = got.rsplit("@", 1)[-1] if "@" in got else got
        if insp["rc"] == 0 and got and got_digest != app["digest"]:
            health.run_cmd(["docker", "rmi", ref], timeout=60)
            return False, mirror, "镜像摘要不符（期望 %s，实际 %s），已删除" % (
                app["digest"][:24] + "…", got_digest[:24] + "…")
        if mirror:
            # 把加速源拉到的镜像打回原名，后续一律用原名操作
            tag = health.run_cmd(["docker", "tag", ref, image_ref], timeout=60)
            if tag["rc"] != 0:
                return False, mirror, "docker tag 回原名失败"
            health.run_cmd(["docker", "rmi", ref], timeout=60)
        return True, mirror, ""
    return False, None, last_err or "镜像拉取失败"


def _wait_container(app_id, host_port, timeout_s=60):
    """健康检查：容器 running 且宿主机端口可连。"""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        r = health.run_cmd(
            ["docker", "inspect", "--format", "{{.State.Running}}",
             "nascare-" + app_id], timeout=10)
        if r["rc"] == 0 and r["out"].strip() == "true":
            try:
                import socket as _s
                with _s.create_connection(("127.0.0.1", host_port), timeout=3):
                    return True, ""
            except OSError:
                pass
        time.sleep(3)
    return False, "容器未在 60 秒内进入可访问状态"


def deploy_worker(job_id, data_dir, app_id, host_port, data_base):
    """部署任务线程：校验 → 预检 → 写 compose → 拉镜像 → up -d → 健康检查。
    任何一步失败都回滚（down 不加 -v，保留数据目录），并写审计日志。"""
    checked, err = validate_deploy(app_id, host_port, data_base)
    if not checked:
        finish_job(job_id, False, {"error": err})
        return
    if update_busy(data_dir):
        finish_job(job_id, False, {"error": "更新任务进行中，请稍后再部署"})
        return
    app = checked["app"]
    app_dir = os.path.join(checked["base"], app_id)
    compose_path = os.path.join(app_dir, "compose.yml")
    used_mirror = None
    try:
        if not _docker_ok():
            raise RuntimeError("docker 不可用（未安装或守护进程未运行）")
        if os.path.exists(os.path.join(app_dir, "compose.yml")):
            raise RuntimeError("该应用已部署过（只支持首次部署）")
        # 预检：磁盘剩余 ≥ 500MB（镜像体积未知，按 500MB 保守估计）
        st = os.statvfs(checked["base"]) if os.path.isdir(checked["base"]) \
            else os.statvfs("/")
        if st.f_bavail * st.f_frsize < 500 * 1024 * 1024:
            raise RuntimeError("磁盘剩余空间不足 500MB")
        os.makedirs(app_dir, exist_ok=True)
        for name, _cp in app["volumes"]:
            os.makedirs(os.path.join(app_dir, name), exist_ok=True)
        text = yaml_dump(_compose_dict(app, checked["host_port"], app_dir,
                                       checked["image_ref"]))
        ok, aerr = audit_compose_text(text)
        if not ok:
            raise RuntimeError(aerr)
        with open(compose_path, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(compose_path, 0o600)
        ok, used_mirror, perr = _pull_with_mirror(checked["image_ref"], app)
        if not ok:
            raise RuntimeError(perr or "镜像拉取失败")
        r = health.run_cmd(
            ["docker", "compose", "-p", "nascare-" + app_id,
             "-f", compose_path, "up", "-d", "--pull", "never"],
            timeout=300, )
        if r["rc"] != 0:
            raise RuntimeError("启动失败：%s" % (r["err"] or r["out"])[:300])
        ok, herr = _wait_container(app_id, checked["host_port"])
        if not ok:
            raise RuntimeError(herr)
        audit(data_dir, "apps.deploy",
              {"app": app_id, "port": checked["host_port"],
               "mirror": used_mirror or "direct", "image": app["image"]})
        finish_job(job_id, True, {
            "app": app_id, "host_port": checked["host_port"],
            "mirror": used_mirror or "direct",
            "url": "http://<NAS-IP>:%d" % checked["host_port"],
            "dir": app_dir})
    except Exception as e:  # noqa - 回滚并把错误写回 job
        msg = str(e)[:300]
        try:
            health.run_cmd(["docker", "compose", "-p", "nascare-" + app_id,
                            "-f", compose_path, "down"], timeout=120)
        except Exception:
            pass
        try:
            if os.path.exists(compose_path):
                os.unlink(compose_path)
        except OSError:
            pass
        audit(data_dir, "apps.deploy_failed",
              {"app": app_id, "error": msg[:120]})
        finish_job(job_id, False, {"error": msg, "dir": app_dir})


def list_deployed():
    """只列面板自己创建的项目（nascare- 前缀），不碰用户已有容器。"""
    r = health.run_cmd(
        ["docker", "compose", "ls", "--format", "json"], timeout=15)
    out = []
    if r["rc"] != 0:
        return out
    try:
        rows = json.loads(r["out"])
    except Exception:
        return out
    if isinstance(rows, dict):
        rows = [rows]
    for row in rows:
        name = row.get("Name", "")
        if name.startswith("nascare-"):
            out.append({"id": name[len("nascare-"):],
                        "status": row.get("Status", ""),
                        "config": row.get("ConfigFiles", "")})
    return out

# ---------------------------------------------------------------- 文件管理（只读）
# 异步扫描 + 进度轮询 + 落盘缓存（TTL 6 小时）+ 节流 + 上限。
# 只展示文件名/大小/修改时间，不提供预览/下载/内容读取。

SCAN_CACHE_FILE = "scan_cache.json"
SCAN_TTL = 6 * 3600
SCAN_MAX_FILES = 5000000
SCAN_MAX_SECONDS = 600
SCAN_THROTTLE_EVERY = 2000
SCAN_THROTTLE_SLEEP = 0.02

CATEGORIES = {
    "video": (".mp4", ".mkv", ".mov", ".avi", ".wmv", ".flv", ".webm", ".m2ts"),
    "image": (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".heic", ".tif"),
    "audio": (".mp3", ".flac", ".wav", ".m4a", ".ogg", ".aac"),
    "doc": (".pdf", ".docx", ".doc", ".xlsx", ".xls", ".pptx", ".ppt", ".txt",
            ".md", ".epub"),
    "archive": (".zip", ".7z", ".rar", ".tar", ".gz", ".bz2", ".xz", ".iso"),
}
# 扫描时跳过的目录名（虚拟文件系统、快照、回收站、版本库）。
SCAN_SKIP_DIRS = {".git", ".snapshot", "@eaDir", "#recycle", "lost+found",
                  ".Trash-1000", ".stversions"}

_SCAN_LOCK = threading.Lock()
_SCAN_TASK = {"task": None}  # 同一时间只允许一个扫描任务


def _category_of(name):
    low = name.lower()
    for cat, exts in CATEGORIES.items():
        if low.endswith(exts):
            return cat
    return "other"


def _scan_root_candidates():
    """扫描根候选：存在的存储卷（/vol*、/mnt、/media）。"""
    out = []
    for base in ("/vol1", "/vol2", "/vol3", "/mnt", "/media", "/data"):
        if os.path.isdir(base):
            out.append(base)
    return out


def scan_cache_load(data_dir):
    try:
        c = json.loads((Path(data_dir) / SCAN_CACHE_FILE).read_text(
            encoding="utf-8"))
        if isinstance(c, dict) and c.get("root"):
            return c
    except Exception:
        pass
    return None


def _scan_cache_save(data_dir, result):
    try:
        p = Path(data_dir) / SCAN_CACHE_FILE
        p.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        os.chmod(p, 0o600)
    except Exception:
        pass


def _scan_worker(task_id, data_dir, root):
    """扫描线程：os.scandir 迭代，不跟随符号链接，不跨文件系统；
    Top 50 用最小堆；节流；超限标“结果不完整”。"""
    t0 = time.time()
    heap = []  # (size, path, mtime)
    cats = {}
    scanned_files = 0
    scanned_dirs = 0
    current = root
    complete = True
    try:
        try:
            os.nice(10)
        except Exception:
            pass
        root_dev = os.stat(root).st_dev
        stack = [root]
        while stack:
            if time.time() - t0 > SCAN_MAX_SECONDS or \
                    scanned_files >= SCAN_MAX_FILES:
                complete = False
                break
            d = stack.pop()
            current = d
            try:
                entries = list(os.scandir(d))
            except OSError:
                continue
            scanned_dirs += 1
            for e in entries:
                if time.time() - t0 > SCAN_MAX_SECONDS or \
                        scanned_files >= SCAN_MAX_FILES:
                    complete = False
                    break
                try:
                    if e.is_symlink():
                        continue
                    if e.is_dir(follow_symlinks=False):
                        if e.name in SCAN_SKIP_DIRS:
                            continue
                        try:
                            if os.stat(e.path).st_dev != root_dev:
                                continue
                        except OSError:
                            continue
                        stack.append(e.path)
                    elif e.is_file(follow_symlinks=False):
                        st = e.stat(follow_symlinks=False)
                        scanned_files += 1
                        size = st.st_size
                        cat = _category_of(e.name)
                        c = cats.setdefault(cat, {"count": 0, "bytes": 0})
                        c["count"] += 1
                        c["bytes"] += size
                        if len(heap) < 50:
                            heapq.heappush(heap, (size, e.path, int(st.st_mtime)))
                        elif size > heap[0][0]:
                            heapq.heapreplace(heap, (size, e.path, int(st.st_mtime)))
                        if scanned_files % SCAN_THROTTLE_EVERY == 0:
                            time.sleep(SCAN_THROTTLE_SLEEP)
                            with _SCAN_LOCK:
                                t = _SCAN_TASK.get("task")
                                if t and t["id"] == task_id:
                                    t.update({"scanned_files": scanned_files,
                                              "scanned_dirs": scanned_dirs,
                                              "current_dir": current[:120],
                                              "elapsed": int(time.time() - t0)})
                except OSError:
                    continue
    except Exception as e:  # noqa - 扫描线程绝不能炸掉服务
        complete = False
        err = str(e)[:200]
    else:
        err = ""
    top = sorted(heap, key=lambda x: -x[0])
    result = {
        "root": root, "complete": complete, "error": err,
        "scanned_files": scanned_files, "scanned_dirs": scanned_dirs,
        "elapsed_s": int(time.time() - t0),
        "generated_at": int(time.time()),
        "categories": cats,
        "top50": [{"path": p, "size": s, "mtime": m} for s, p, m in top],
    }
    _scan_cache_save(data_dir, result)
    finish_job(task_id, True, result)
    with _SCAN_LOCK:
        if _SCAN_TASK.get("task", {}).get("id") == task_id:
            _SCAN_TASK["task"] = None


def start_scan(data_dir, root, settings):
    """启动一次扫描。返回 (job, error)。root 必须在设置的 scan_roots 内。"""
    roots = settings.get("scan_roots") or []
    if not roots:
        return None, "未配置扫描根目录，请先在设置里添加"
    if not inside_root(root, roots):
        return None, "扫描根不在白名单内"
    with _SCAN_LOCK:
        if _SCAN_TASK.get("task") is not None:
            return None, "已有扫描任务在跑"
        job = new_job("scan")
        _SCAN_TASK["task"] = {"id": job["id"], "scanned_files": 0,
                              "scanned_dirs": 0, "current_dir": root,
                              "elapsed": 0}
    threading.Thread(target=_scan_worker, args=(job["id"], data_dir, root),
                     daemon=True).start()
    return job, ""


def scan_progress(task_id):
    with _SCAN_LOCK:
        t = _SCAN_TASK.get("task")
        if t and t["id"] == task_id:
            return {"id": task_id, "status": "running", **t}
    job = get_job(task_id)
    return job


# ---------------------------------------------------------------- 服务进程（只读）
# /proc + systemctl --failed + ss；cmdline 脱敏截断 200 字符；不给结束进程。

_CMDLINE_SECRET_RE = re.compile(
    r"(?i)(--?(?:pass(?:word)?|token|secret|key)[= ]+)\S+")
PS_COLS = ["pid", "ppid", "user", "%cpu", "%mem", "rss", "etime", "comm",
           "args"]


def _redact_cmdline(s):
    s = health.sanitize(s, 200)
    return _CMDLINE_SECRET_RE.sub(r"\1***", s)


def read_procs():
    """返回 {procs_top_cpu, procs_top_mem, failed_services, listeners, skipped}。"""
    out = {"procs_top_cpu": [], "procs_top_mem": [],
           "failed_services": [], "listeners": [], "skipped": []}
    r = health.run_cmd(["ps", "-eo",
                        "pid,ppid,user,pcpu,pmem,rss,etime,comm,args",
                        "--sort=-pcpu"], timeout=15)
    if r["rc"] != 0:
        out["skipped"].append("ps")
    else:
        rows = []
        for line in r["out"].splitlines()[1:]:
            f = line.split(None, 8)
            if len(f) < 8:
                continue
            try:
                rows.append({
                    "pid": int(f[0]), "ppid": int(f[1]), "user": f[2][:32],
                    "cpu": float(f[3]), "mem": float(f[4]),
                    "rss_kb": int(f[5]), "etime": f[6][:16],
                    "comm": health.sanitize(f[7], 64),
                    "cmdline": _redact_cmdline(f[8] if len(f) > 8 else ""),
                })
            except (ValueError, IndexError):
                continue
        out["procs_top_cpu"] = sorted(rows, key=lambda x: -x["cpu"])[:20]
        out["procs_top_mem"] = sorted(rows, key=lambda x: -x["rss_kb"])[:20]
    r = health.run_cmd(["systemctl", "--failed", "--no-legend", "--plain"],
                       timeout=15)
    if r["rc"] == 0:
        for line in r["out"].splitlines():
            f = line.split(None, 3)
            if len(f) >= 2:
                out["failed_services"].append({
                    "unit": health.sanitize(f[0], 128),
                    "load": f[1][:16],
                    "state": health.sanitize(f[2] if len(f) > 2 else "", 32),
                    "desc": health.sanitize(f[3] if len(f) > 3 else "", 120)})
    else:
        out["skipped"].append("systemctl")
    r = health.run_cmd(["ss", "-ltnupH"], timeout=10)
    if r["rc"] == 0:
        for line in r["out"].splitlines():
            f = line.split()
            if len(f) < 5:
                continue
            addr = f[4]
            proc = ""
            m = re.search(r'users:\(\("([^"]+)",pid=(\d+)', line)
            if m:
                proc = "%s(%s)" % (health.sanitize(m.group(1), 48), m.group(2))
            exposed = addr.startswith("0.0.0.0:") or addr.startswith("[::]:")
            out["listeners"].append({
                "proto": f[0][:8], "addr": health.sanitize(addr, 64),
                "process": proc, "exposed": exposed})
    else:
        out["skipped"].append("ss")
    out["generated_at"] = int(time.time())
    return out

# ---------------------------------------------------------------- 带删除的清理
# 白名单 id + 预览（plan_id 5 分钟有效 + 内容哈希）+ 二次确认 +
# 逐项执行 + 实测差值（df avail 前后差，负值显示“无法精确统计”）。
# 禁 prune -af --volumes、禁任意路径、禁删具名卷与用户数据。

CLEANUP_ITEMS = {
    # 安全级：默认勾选
    "cache_panel": {"risk": "safe", "default": True,
                    "label": "面板自身缓存",
                    "desc": "NAS Care 自己的缓存目录，可重新生成"},
    "tmp_nascare": {"risk": "safe", "default": True,
                    "label": "/tmp 下本应用前缀文件",
                    "desc": "仅删 /tmp 里 nascare- / nas-care- 开头的文件"},
    "apt_cache": {"risk": "safe", "default": True,
                  "label": "apt 下载缓存",
                  "desc": "已下载的 .deb 包缓存，可重新下载"},
    "docker_dangling_images": {"risk": "safe", "default": True,
                               "label": "悬空镜像（<none>）",
                               "desc": "无标签、无容器引用的镜像层，可重新拉取"},
    # 确认级：默认不勾选，执行须二次确认
    "docker_unused_images": {"risk": "confirm", "default": False,
                             "label": "未使用镜像",
                             "desc": "没有容器在用的镜像，删后需重新拉取"},
    "docker_stopped_containers": {"risk": "confirm", "default": False,
                                  "label": "已停止容器",
                                  "desc": "已停止的容器：配置与日志可能无法恢复"},
    "docker_dangling_volumes": {"risk": "confirm", "default": False,
                                "label": "悬空卷",
                                "desc": "没有容器挂载的卷：卷里的数据无法恢复，删前请确认"},
    "docker_logs": {"risk": "confirm", "default": False,
                    "label": "容器日志截断",
                    "desc": "截断容器 stdout 日志：截断前保留末尾 1000 行 7 天"},
    "journald_vacuum": {"risk": "confirm", "default": False,
                        "label": "journald 日志收缩",
                        "desc": "只保留最近 7 天日志，旧日志无法恢复"},
}

_TMP_PREFIXES = ("nascare-", "nas-care-")


def _avail(path):
    """某路径所在挂载点的可用字节数（df --output=avail），取不到返回 None。"""
    r = health.run_cmd(["df", "-B1", "--output=avail", path], timeout=10)
    if r["rc"] != 0:
        return None
    for line in r["out"].splitlines():
        line = line.strip()
        if line.isdigit():
            return int(line)
    return None


def _du(path):
    r = health.run_cmd(["du", "-sb", "--", path], timeout=30)
    if r["rc"] != 0:
        return None
    f = r["out"].split()
    return int(f[0]) if f and f[0].isdigit() else None


def _docker_ids(cmd, timeout=30):
    r = health.run_cmd(cmd, timeout=timeout)
    if r["rc"] != 0:
        return None, (r["err"] or r["out"] or "docker 命令失败")[:120]
    return [ln.strip() for ln in r["out"].splitlines() if ln.strip()], ""


def cleanup_preview_item(data_dir, item_id):
    """单个清理项的只读预览。返回 (preview_dict, skipped_reason)。"""
    if item_id == "cache_panel":
        cache = Path(data_dir) / "cache"
        total = _du(str(cache)) if cache.is_dir() else 0
        return {"id": item_id, "objects": [], "estimated_bytes": total or 0}, ""
    if item_id == "tmp_nascare":
        objs = []
        try:
            for name in os.listdir("/tmp"):
                if not name.startswith(_TMP_PREFIXES):
                    continue
                p = os.path.join("/tmp", name)
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                import stat as _st
                if _st.S_ISREG(st.st_mode):
                    objs.append({"path": p, "bytes": st.st_size})
        except OSError:
            pass
        return {"id": item_id, "objects": objs,
                "estimated_bytes": sum(o["bytes"] for o in objs)}, ""
    if item_id == "apt_cache":
        if not shutil_which("apt-get"):
            return None, "apt-get 不可用"
        total = _du("/var/cache/apt/archives")
        return {"id": item_id, "objects": [],
                "estimated_bytes": total or 0}, ""
    if item_id == "docker_dangling_images":
        ids, err = _docker_ids(["docker", "images", "-f", "dangling=true",
                                "--format", "{{.ID}} {{.Size}}"])
        if ids is None:
            return None, err
        total = 0
        objs = []
        for ln in ids:
            f = ln.split()
            if len(f) >= 2:
                b = health.parse_size(f[1])
                total += b or 0
                objs.append({"id": f[0], "bytes": b or 0})
        return {"id": item_id, "objects": objs, "estimated_bytes": total}, ""
    if item_id == "docker_unused_images":
        imgs, err = _docker_ids(["docker", "images", "--format",
                                 "{{.ID}} {{.Repository}}:{{.Tag}} {{.Size}}"])
        if imgs is None:
            return None, err
        used, _ = _docker_ids(["docker", "ps", "-a", "--format", "{{.Image}}"])
        used = set(used or [])
        total = 0
        objs = []
        for ln in imgs:
            f = ln.split()
            if len(f) < 3:
                continue
            repo_tag = f[1]
            if repo_tag in used or f[0] in used:
                continue
            b = health.parse_size(f[2])
            total += b or 0
            objs.append({"id": f[0], "ref": repo_tag, "bytes": b or 0})
        return {"id": item_id, "objects": objs, "estimated_bytes": total}, ""
    if item_id == "docker_stopped_containers":
        rows, err = _docker_ids(["docker", "ps", "-a", "-f", "status=exited",
                                 "--format", "{{.ID}} {{.Names}} {{.Size}}"])
        if rows is None:
            return None, err
        total = 0
        objs = []
        for ln in rows:
            f = ln.split()
            if len(f) < 3:
                continue
            b = health.parse_size(f[-1])
            total += b or 0
            objs.append({"id": f[0], "name": f[1], "bytes": b or 0})
        return {"id": item_id, "objects": objs, "estimated_bytes": total}, ""
    if item_id == "docker_dangling_volumes":
        rows, err = _docker_ids(["docker", "volume", "ls", "-f",
                                 "dangling=true", "--format", "{{.Name}}"])
        if rows is None:
            return None, err
        objs = [{"name": n} for n in rows]
        return {"id": item_id, "objects": objs,
                "estimated_bytes": None}, ""
    if item_id == "docker_logs":
        rows, err = _docker_ids(["docker", "ps", "-a", "--format",
                                 "{{.ID}} {{.Names}}"])
        if rows is None:
            return None, err
        total = 0
        objs = []
        for ln in rows:
            f = ln.split()
            if len(f) < 2:
                continue
            r = health.run_cmd(["docker", "inspect", "--format",
                                "{{.LogPath}}", f[0]], timeout=10)
            lp = (r["out"] or "").strip()
            if r["rc"] == 0 and lp and os.path.isfile(lp):
                sz = os.path.getsize(lp)
                total += sz
                objs.append({"id": f[0], "name": f[1], "path": lp,
                             "bytes": sz})
        return {"id": item_id, "objects": objs, "estimated_bytes": total}, ""
    if item_id == "journald_vacuum":
        r = health.run_cmd(["journalctl", "--disk-usage"], timeout=10)
        if r["rc"] != 0:
            return None, "journalctl 不可用"
        m = re.search(r"take up\s+([\d.]+\s*[KMGT]?i?B?)", r["out"])
        total = health.parse_size(m.group(1)) if m else 0
        return {"id": item_id, "objects": [],
                "estimated_bytes": total or 0}, ""
    return None, "未知清理项"


def shutil_which(cmd):
    import shutil
    return shutil.which(cmd)


def cleanup_preview(data_dir, item_ids):
    """预览一组清理项。返回 (result, error)。result 含 plan_id 与内容哈希。"""
    items = []
    skipped = []
    for iid in item_ids:
        if iid not in CLEANUP_ITEMS:
            return None, "清理项不在白名单：%s" % iid
        prev, reason = cleanup_preview_item(data_dir, iid)
        if prev is None:
            skipped.append({"id": iid, "reason": reason})
        else:
            prev["risk"] = CLEANUP_ITEMS[iid]["risk"]
            prev["label"] = CLEANUP_ITEMS[iid]["label"]
            prev["desc"] = CLEANUP_ITEMS[iid]["desc"]
            items.append(prev)
    payload = {"items": sorted(item_ids),
               "objects": {it["id"]: it.get("objects") for it in items}}
    plan_id, ch = new_plan("cleanup", payload)
    total = sum(it.get("estimated_bytes") or 0 for it in items)
    return {"plan_id": plan_id, "content_hash": ch, "items": items,
            "skipped": skipped, "estimated_bytes": total,
            "generated_at": int(time.time())}, ""


def _execute_item(data_dir, item_id, preview_objs):
    """执行单个清理项（固定命令，绝无用户输入进命令）。
    返回 (ok, freed_reported_bytes_or_None, detail)。"""
    if item_id == "cache_panel":
        cache = Path(data_dir) / "cache"
        freed = 0
        if cache.is_dir():
            for p in cache.iterdir():
                try:
                    if p.is_file() and not p.is_symlink():
                        freed += p.stat().st_size
                        p.unlink()
                except OSError:
                    pass
        return True, freed, "已清面板缓存"
    if item_id == "tmp_nascare":
        freed = 0
        for o in preview_objs or []:
            p = o.get("path", "")
            if not p.startswith("/tmp/") or "/" in p[5:]:
                continue
            try:
                import stat as _st
                st = os.lstat(p)
                if _st.S_ISREG(st.st_mode) and \
                        os.path.basename(p).startswith(_TMP_PREFIXES):
                    freed += st.st_size
                    os.unlink(p)
            except OSError:
                pass
        return True, freed, "已清 /tmp 前缀文件"
    if item_id == "apt_cache":
        r = health.run_cmd(["apt-get", "clean"], timeout=120)
        return r["rc"] == 0, None, (r["err"] or "")[:120]
    if item_id == "docker_dangling_images":
        r = health.run_cmd(["docker", "image", "prune", "-f",
                            "--filter", "dangling=true"], timeout=300)
        return r["rc"] == 0, _prune_reclaimed(r["out"]), (r["err"] or "")[:120]
    if item_id == "docker_unused_images":
        r = health.run_cmd(["docker", "image", "prune", "-a", "-f"],
                           timeout=300)
        return r["rc"] == 0, _prune_reclaimed(r["out"]), (r["err"] or "")[:120]
    if item_id == "docker_stopped_containers":
        r = health.run_cmd(["docker", "container", "prune", "-f"],
                           timeout=300)
        return r["rc"] == 0, _prune_reclaimed(r["out"]), (r["err"] or "")[:120]
    if item_id == "docker_dangling_volumes":
        r = health.run_cmd(["docker", "volume", "prune", "-f"], timeout=300)
        return r["rc"] == 0, _prune_reclaimed(r["out"]), (r["err"] or "")[:120]
    if item_id == "docker_logs":
        backup_dir = Path(data_dir) / "log-backup"
        backup_dir.mkdir(parents=True, exist_ok=True)
        # 7 天前的旧备份先清掉
        cutoff = time.time() - 7 * 86400
        for p in backup_dir.iterdir():
            try:
                if p.is_file() and p.stat().st_mtime < cutoff:
                    p.unlink()
            except OSError:
                pass
        freed = 0
        for o in preview_objs or []:
            lp = o.get("path", "")
            name = o.get("name", "unknown")
            if not lp or not os.path.isfile(lp):
                continue
            try:
                with open(lp, "rb") as fh:
                    fh.seek(0, os.SEEK_END)
                    size = fh.tell()
                    fh.seek(max(0, size - 200 * 1024))
                    tail = fh.read().decode("utf-8", "replace")
                lines = tail.splitlines()[-1000:]
                bp = backup_dir / ("%s-%d.log" % (
                    re.sub(r"[^A-Za-z0-9_.-]", "_", name), int(time.time())))
                bp.write_text("\n".join(lines), encoding="utf-8")
                os.chmod(bp, 0o600)
                with open(lp, "w", encoding="utf-8"):
                    pass  # truncate -s 0
                freed += size
            except OSError:
                continue
        return True, freed, "日志已截断，末尾 1000 行已备份 7 天"
    if item_id == "journald_vacuum":
        r = health.run_cmd(["journalctl", "--vacuum-time=7d"], timeout=120)
        return r["rc"] == 0, None, (r["err"] or r["out"] or "")[:120]
    return False, None, "未知清理项"


def _prune_reclaimed(out):
    m = re.search(r"Total reclaimed space:\s*([\d.]+\s*[KMGT]?i?B?)",
                  out or "")
    return health.parse_size(m.group(1)) if m else None


def _cleanup_mount(item_id):
    if item_id in ("docker_dangling_images", "docker_unused_images",
                   "docker_stopped_containers", "docker_dangling_volumes",
                   "docker_logs"):
        return "/var/lib/docker"
    if item_id == "tmp_nascare":
        return "/tmp"
    if item_id == "apt_cache":
        return "/var/cache/apt"
    if item_id == "journald_vacuum":
        return "/var/log"
    return "/"


def cleanup_worker(job_id, data_dir, plan_id, item_ids, confirmed, client_ip):
    """清理任务线程：核对 plan → 逐项执行 → 实测差值 → 写审计与结果文件。"""
    payload = {"items": sorted(item_ids),
               "objects": None}  # objects 在 plan 里，执行时从 plan 取
    plan = get_plan(plan_id)
    if not plan:
        finish_job(job_id, False, {"error": "plan 不存在或已使用"})
        return
    payload["objects"] = plan["payload"].get("objects")
    ok, err = verify_plan(plan_id, "cleanup", payload)
    if not ok:
        finish_job(job_id, False, {"error": err})
        return
    if not try_ops_lock():
        finish_job(job_id, False, {"error": "已有部署/清理/更新任务在跑"})
        return
    if update_busy(data_dir):
        release_ops_lock()
        finish_job(job_id, False, {"error": "更新任务进行中，请稍后再清"})
        return
    results = []
    try:
        for iid in item_ids:
            meta = CLEANUP_ITEMS[iid]
            if meta["risk"] == "confirm" and not confirmed:
                results.append({"id": iid, "ok": False,
                                "error": "确认级项目须二次确认"})
                continue
            mount = _cleanup_mount(iid)
            before = _avail(mount)
            objs = (plan["payload"].get("objects") or {}).get(iid)
            ok, reported, detail = _execute_item(data_dir, iid, objs)
            after = _avail(mount)
            if before is not None and after is not None:
                diff = after - before
                freed = diff if diff >= 0 else None  # 负值：无法精确统计
            else:
                freed = None
            results.append({"id": iid, "ok": ok, "freed_bytes": freed,
                            "reported_bytes": reported, "detail": detail,
                            "avail_before": before, "avail_after": after})
            audit(data_dir, "cleanup.run",
                  {"item": iid, "ok": ok, "freed_bytes": freed,
                   "plan": plan_id}, client_ip)
        # 结果落盘：last-cleanup.json（体检页展示累计释放）
        try:
            p = Path(data_dir) / "last-cleanup.json"
            prev = {}
            try:
                prev = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                pass
            total_freed = sum(r["freed_bytes"] or 0 for r in results
                              if r.get("freed_bytes"))
            p.write_text(json.dumps({
                "ts": int(time.time()),
                "items": results,
                "total_freed_bytes": total_freed,
                "cumulative_freed_bytes":
                    (prev.get("cumulative_freed_bytes") or 0) + total_freed,
            }, ensure_ascii=False), encoding="utf-8")
            os.chmod(p, 0o600)
        except Exception:
            pass
        finish_job(job_id, True, {"results": results})
    finally:
        release_ops_lock()

# ---------------------------------------------------------------- 批量重命名
# 沙箱 + 预览（plan_id，校验目录未变化）+ 两阶段改名 + 操作日志 + 撤销。
# 规则第一版只五种；只允许同一目录内改名；导出只给 JSON 操作清单。

RENAME_RULES = ("prefix", "suffix", "replace", "serial", "extcase")
RENAME_MAX_FILES = 2000


def _split_name(name):
    if "." in name and not name.startswith("."):
        stem, ext = name.rsplit(".", 1)
        return stem, "." + ext
    return name, ""


def apply_rename_rule(name, rule, params):
    """对单个文件名应用规则。返回新名（规则不适用时返回原名）。"""
    stem, ext = _split_name(name)
    if rule == "prefix":
        return (params.get("prefix") or "") + name
    if rule == "suffix":
        return stem + (params.get("suffix") or "") + ext
    if rule == "replace":
        old = params.get("old") or ""
        new = params.get("new") or ""
        if not old:
            return name
        return name.replace(old, new)
    if rule == "serial":
        idx = params.get("_index", 0)
        start = params.get("start", 1)
        width = params.get("width", 3)
        prefix = params.get("prefix") or ""
        try:
            num = int(start) + int(idx)
            w = max(1, min(6, int(width)))
        except (TypeError, ValueError):
            return name
        return "%s%0*d%s" % (prefix, w, num, ext)
    if rule == "extcase":
        mode = params.get("mode") or "lower"
        if not ext:
            return name
        return stem + (ext.lower() if mode == "lower" else ext.upper())
    return name


def rename_preview(data_dir, root, rule, params, settings):
    """预览重命名。返回 (result, error)。result 含 plan_id 与逐项状态。"""
    roots = settings.get("rename_roots") or []
    if not roots:
        return None, "未配置重命名根目录，请先在设置里添加"
    if not inside_root(root, roots):
        return None, "目录不在重命名根目录白名单内"
    if rule not in RENAME_RULES:
        return None, "规则只支持 prefix/suffix/replace/serial/extcase"
    if not os.path.isdir(root):
        return None, "目录不存在"
    # 参数校验（长度与字符白名单，绝不进 shell）
    for k in ("prefix", "suffix", "old", "new"):
        v = params.get(k)
        if v is not None and (not isinstance(v, str) or len(v) > 64
                              or "/" in v or "\x00" in v or "\n" in v):
            return None, "参数 %s 不合法" % k
    if rule in ("prefix", "suffix") and not (params.get("prefix") or
                                             params.get("suffix")):
        return None, "请填写前缀/后缀"
    if rule == "replace" and not params.get("old"):
        return None, "请填写要替换的字符串"
    try:
        names = sorted(n for n in os.listdir(root)
                       if os.path.isfile(os.path.join(root, n)))
    except OSError as e:
        return None, "读目录失败：%s" % str(e)[:80]
    if len(names) > RENAME_MAX_FILES:
        return None, "单次最多 %d 个文件" % RENAME_MAX_FILES
    items = []
    seen_new = {}
    new_names = {}
    for i, name in enumerate(names):
        p = dict(params)
        p["_index"] = i
        new = apply_rename_rule(name, rule, p)
        new_names[name] = new
    # 批内冲突与链式冲突检测
    for name in names:
        new = new_names[name]
        status = "ok"
        if new == name:
            status = "unchanged"
        elif not safe_name(new):
            status = "invalid"
        elif new in seen_new:
            status = "conflict"
        elif new in names and new != name:
            if new_names.get(new, new) != new:
                status = "chain"  # a→b 且 b→c：两阶段改名可解，标出来让用户知道
            else:
                # 目标在批内但它自己不改名（b→b）：执行时会撞上，属冲突
                status = "conflict"
        elif os.path.lexists(os.path.join(root, new)) and new not in names:
            status = "conflict"
        if status in ("ok", "chain"):
            seen_new.setdefault(new, name)
        items.append({"old": name, "new": new, "status": status})
    # 目录快照（inode+mtime）：执行时核对目录未被外部改动
    snapshot = []
    for name in names:
        try:
            st = os.lstat(os.path.join(root, name))
            snapshot.append({"name": name, "inode": st.st_ino,
                             "mtime": int(st.st_mtime), "size": st.st_size})
        except OSError:
            pass
    payload = {"root": root, "rule": rule, "params": {k: v for k, v in
              params.items() if k != "_index"}, "items": items,
              "snapshot": snapshot}
    plan_id, ch = new_plan("rename", payload)
    return {"plan_id": plan_id, "content_hash": ch, "root": root,
            "rule": rule, "items": items,
            "counts": {s: sum(1 for it in items if it["status"] == s)
                       for s in ("ok", "unchanged", "invalid", "conflict",
                                 "chain")},
            "generated_at": int(time.time())}, ""


def _rename_journal_path(data_dir, plan_id):
    return Path(data_dir) / "rename_journal" / ("%s.jsonl" % plan_id)


def rename_execute(data_dir, plan_id, settings, client_ip):
    """执行重命名：核对 plan → 逐个两阶段改名 → 写操作日志。
    中途失败立即停并报告已完成项。返回 (result, error)。"""
    plan = get_plan(plan_id)
    if not plan:
        return None, "plan 不存在或已使用"
    payload = plan["payload"]
    ok, err = verify_plan(plan_id, "rename", payload)
    if not ok:
        return None, err
    root = payload["root"]
    roots = settings.get("rename_roots") or []
    if not inside_root(root, roots):
        return None, "目录不在重命名根目录白名单内"
    # 核对目录快照：外部改动过就拒绝执行
    for snap in payload.get("snapshot") or []:
        try:
            st = os.lstat(os.path.join(root, snap["name"]))
            if st.st_ino != snap["inode"] or int(st.st_mtime) != snap["mtime"]:
                return None, "目录内容已变化（%s），请重新预览" % snap["name"]
        except OSError:
            return None, "文件已不在原处（%s），请重新预览" % snap["name"]
    todo = [it for it in payload["items"] if it["status"] in ("ok", "chain")]
    journal = _rename_journal_path(data_dir, plan_id)
    journal.parent.mkdir(parents=True, exist_ok=True)
    # 日志头：记根目录（plan 执行时即消耗，撤销不能再依赖 plan）
    with open(journal, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"header": True, "root": root,
                             "plan": plan_id, "ts": int(time.time())},
                            ensure_ascii=False) + "\n")
    done = []
    # 两阶段：先全部改成临时名，再改成目标名（解链式冲突与交换改名）
    tmp_map = {}
    try:
        for it in todo:
            src = os.path.join(root, it["old"])
            tmp = os.path.join(root, ".nascare-tmp-" + secrets.token_hex(6))
            if not safe_name(it["new"]):
                raise RuntimeError("目标名非法：%s" % it["new"])
            dst = os.path.join(root, it["new"])
            if os.path.lexists(dst):
                raise RuntimeError("目标已存在：%s" % it["new"])
            os.rename(src, tmp)
            tmp_map[it["old"]] = (tmp, it["new"])
        for old, (tmp, new) in tmp_map.items():
            dst = os.path.join(root, new)
            if os.path.lexists(dst):
                raise RuntimeError("目标已存在：%s" % new)
            os.rename(tmp, dst)
            try:
                st = os.lstat(dst)
                inode = st.st_ino
            except OSError:
                inode = None
            rec = {"old": old, "new": new, "inode": inode,
                   "ts": int(time.time())}
            done.append(rec)
            with open(journal, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:  # noqa - 已改成的留在原地，报告已完成项，不自动回滚一半
        audit(data_dir, "rename.run_partial",
              {"plan": plan_id, "done": len(done),
               "error": str(e)[:120]}, client_ip)
        return {"done": done, "failed": str(e)[:200],
                "plan_id": plan_id}, ""
    try:
        os.chmod(journal, 0o600)
    except OSError:
        pass
    audit(data_dir, "rename.run",
          {"plan": plan_id, "count": len(done), "root": root}, client_ip)
    return {"done": done, "failed": "", "plan_id": plan_id}, ""


def rename_undo(data_dir, plan_id, settings, client_ip):
    """按操作日志逆序撤销。撤销前检查文件仍在 new 位置且 inode 未变。"""
    journal = _rename_journal_path(data_dir, plan_id)
    if not journal.exists():
        return None, "找不到该次操作记录（可能已超 30 天）"
    recs = []
    root = None
    try:
        for line in journal.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            obj = json.loads(line)
            if obj.get("header"):
                root = obj.get("root")
                continue
            recs.append(obj)
    except Exception:
        return None, "操作记录损坏"
    if not recs:
        return None, "操作记录为空"
    if not root or not os.path.isdir(root):
        return None, "操作记录缺少根目录，无法撤销"
    roots = (settings or {}).get("rename_roots") or []
    if roots and not inside_root(root, roots):
        return None, "该目录已不在重命名根目录白名单内"
    undone = []
    skipped = []
    for rec in reversed(recs):
        src = os.path.join(root, rec["new"])
        dst = os.path.join(root, rec["old"])
        try:
            st = os.lstat(src)
            if rec.get("inode") is not None and st.st_ino != rec["inode"]:
                skipped.append({"file": rec["new"], "reason": "inode 已变"})
                continue
            if os.path.lexists(dst):
                skipped.append({"file": rec["new"], "reason": "原名已被占用"})
                continue
            os.rename(src, dst)
            undone.append(rec)
        except OSError as e:
            skipped.append({"file": rec["new"], "reason": str(e)[:80]})
    audit(data_dir, "rename.undo",
          {"plan": plan_id, "undone": len(undone),
           "skipped": len(skipped)}, client_ip)
    return {"undone": undone, "skipped": skipped}, ""


def rename_prune_journals(data_dir, days=30):
    """清 30 天前的重命名日志（启动/执行时顺带做，不单独提供删除接口）。"""
    d = Path(data_dir) / "rename_journal"
    if not d.is_dir():
        return
    cutoff = time.time() - days * 86400
    for p in d.iterdir():
        try:
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink()
        except OSError:
            pass


def rename_export_json(plan_id):
    """导出 JSON 操作清单（只给清单，不给可执行 Shell 脚本）。"""
    plan = get_plan(plan_id)
    if not plan:
        return None, "plan 不存在或已使用"
    payload = plan["payload"]
    return {"root": payload.get("root"), "rule": payload.get("rule"),
            "items": [{"old": it["old"], "new": it["new"],
                       "status": it["status"]}
                      for it in payload.get("items", [])],
            "generated_at": int(time.time())}, ""

# ---------------------------------------------------------------- 天气卡片
# 服务端请求 + 缓存 30 分钟；只在用户填城市后联网，默认关闭；
# wttr.in 仅作备用源（Open-Meteo 超时 5 秒或 5xx 时用）。
# 外联统一超时 5 秒、响应体上限 100KB、域名白名单、禁跟随重定向到其他域名。

WEATHER_CACHE_FILE = "weather_cache.json"
WEATHER_TTL = 1800
WEATHER_CITY_RE = re.compile(r"^[\u4e00-\u9fa5A-Za-z .,'-]{1,40}$")
WEATHER_HOSTS = {"geocoding-api.open-meteo.com", "api.open-meteo.com",
                 "wttr.in"}
WEATHER_UA = "NAS Care"
WEATHER_MAX_BODY = 100 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirect blocked",
                                     headers, fp)


def _weather_get(url, timeout=5):
    """只允许白名单域名；禁自动跟随重定向；响应体上限 100KB。"""
    from urllib.parse import urlparse
    host = urlparse(url).hostname or ""
    if host not in WEATHER_HOSTS:
        return None, "域名不在白名单：%s" % host
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, headers={"User-Agent": WEATHER_UA})
    try:
        with opener.open(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None, "HTTP %d" % resp.status
            body = resp.read(WEATHER_MAX_BODY + 1)
            if len(body) > WEATHER_MAX_BODY:
                return None, "响应体超限"
            return json.loads(body.decode("utf-8", "replace")), ""
    except urllib.error.HTTPError as e:
        return None, "HTTP %d" % e.code
    except Exception as e:  # noqa - 超时/DNS 失败都收敛成“暂不可用”
        return None, str(e)[:80]


def get_weather(data_dir, city):
    """返回 (weather_dict, error)。weather_dict 含 city/温度/天气码/来源。"""
    if not city or not WEATHER_CITY_RE.match(city):
        return None, "城市名不合法（1–40 字符，中英文、空格、.,'-）"
    cache_p = Path(data_dir) / WEATHER_CACHE_FILE
    try:
        c = json.loads(cache_p.read_text(encoding="utf-8"))
        if isinstance(c, dict) and c.get("city") == city and \
                time.time() - c.get("at", 0) < WEATHER_TTL:
            return c["data"], ""
    except Exception:
        pass
    from urllib.parse import quote
    geo, err = _weather_get(
        "https://geocoding-api.open-meteo.com/v1/search?name=%s"
        "&count=1&language=zh" % quote(city))
    data = None
    source = "open-meteo"
    if geo and geo.get("results"):
        r0 = geo["results"][0]
        lat, lon = r0.get("latitude"), r0.get("longitude")
        fc, ferr = _weather_get(
            "https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s"
            "&current=temperature_2m,relative_humidity_2m,apparent_temperature,"
            "weather_code,wind_speed_10m&daily=temperature_2m_max,"
            "temperature_2m_min&timezone=auto" % (lat, lon))
        if fc and fc.get("current"):
            cur = fc["current"]
            daily = fc.get("daily") or {}
            data = {"city": r0.get("name", city),
                    "temperature": cur.get("temperature_2m"),
                    "apparent": cur.get("apparent_temperature"),
                    "humidity": cur.get("relative_humidity_2m"),
                    "weather_code": cur.get("weather_code"),
                    "wind": cur.get("wind_speed_10m"),
                    "temp_max": (daily.get("temperature_2m_max") or [None])[0],
                    "temp_min": (daily.get("temperature_2m_min") or [None])[0],
                    "source": "open-meteo"}
    if data is None:
        # 备用源：仅 Open-Meteo 超时或 5xx 时用
        wt, werr = _weather_get(
            "https://wttr.in/%s?format=j1" % quote(city))
        if wt and wt.get("current_condition"):
            cc = wt["current_condition"][0]
            data = {"city": city,
                    "temperature": float(cc.get("temp_C") or 0),
                    "apparent": float(cc.get("FeelsLikeC") or 0),
                    "humidity": int(cc.get("humidity") or 0),
                    "weather_code": None,
                    "weather_desc": (cc.get("weatherDesc") or [{}])[0].get("value"),
                    "wind": float(cc.get("windspeedKmph") or 0),
                    "temp_max": None, "temp_min": None,
                    "source": "wttr.in（备用源）"}
    if data is None:
        return None, "天气暂不可用（%s）" % (err or "请求失败")
    try:
        cache_p.write_text(json.dumps(
            {"city": city, "at": int(time.time()), "data": data},
            ensure_ascii=False), encoding="utf-8")
        os.chmod(cache_p, 0o600)
    except Exception:
        pass
    return data, ""


# ---------------------------------------------------------------- 一键自动更新
# Ed25519 离线签名 + SHA-256；验签走系统 openssl（启动时探测，不可用则
# 一键更新关闭、只给手动安装指引）；公钥内置、私钥离线。
# 发版签名流程待定：实现只做验签端，公钥先用测试公钥占位（见下）。

UPDATE_OWNER = "JimFixes"
UPDATE_REPO = "nas-care"
UPDATE_MAX_BYTES = 200 * 1024 * 1024
UPDATE_DL_HOSTS = {"github.com", "objects.githubusercontent.com",
                   "release-assets.githubusercontent.com",
                   "api.github.com"}
TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
ASSET_RE = re.compile(r"^nas-care-\d+\.\d+\.\d+\.fpk$")

# 正式发布公钥（2026-12-01 生成的 Ed25519 正式密钥对的公钥；
# 私钥由豆豆代持，存 ~/workspace/.config/nas-care-signing/release-private.pem，
# 600 权限。绝不要把正式私钥放进仓库、NAS 或聊天）。
# 2026-12-01 公钥轮换：v0.3.0 之前内置的是 /tmp 一次性测试密钥对的公钥
# （私钥已删），v0.3.0 起换成正式公钥。
UPDATE_PUBKEY = """-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAwjsKbhyAkNyyqIh/YJPWOK4fmh0DM7XXLufn2xDDz+o=
-----END PUBLIC KEY-----
"""


def openssl_available():
    r = health.run_cmd(["openssl", "version"], timeout=5)
    return r["rc"] == 0


def _version_tuple(tag):
    m = TAG_RE.match(tag or "")
    if not m:
        return None
    return tuple(int(x) for x in m.groups())


def _is_newer(tag, current):
    new = _version_tuple(tag)
    cur = _version_tuple("v" + current if not current.startswith("v")
                         else current)
    return bool(new and cur and new > cur)


def check_update(current_version):
    """查 GitHub Releases 最新版。返回 (info, error)。不下载、不安装。"""
    url = "https://api.github.com/repos/%s/%s/releases/latest" % (
        UPDATE_OWNER, UPDATE_REPO)
    req = urllib.request.Request(url, headers={
        "User-Agent": WEATHER_UA, "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status != 200:
                return None, "GitHub API 返回 HTTP %d" % resp.status
            rel = json.loads(resp.read(1024 * 1024).decode("utf-8", "replace"))
    except Exception as e:  # noqa
        return None, "查更新失败：%s" % str(e)[:100]
    tag = rel.get("tag_name") or ""
    if not _version_tuple(tag):
        return None, "Release tag 格式异常：%s" % tag[:40]
    assets = rel.get("assets") or []
    fpk = None
    for a in assets:
        if ASSET_RE.match(a.get("name") or ""):
            fpk = a
            break
    return {"current": current_version, "latest": tag,
            "is_newer": _is_newer(tag, current_version),
            "published_at": rel.get("published_at", ""),
            "body": (rel.get("body") or "")[:2000],
            "fpk_name": fpk.get("name") if fpk else None,
            "fpk_url": fpk.get("browser_download_url") if fpk else None,
            "has_signature": any(
                (a.get("name") or "").endswith(".manifest.json.sig")
                for a in assets)}, ""


def update_state_path(data_dir):
    return Path(data_dir) / "update_state.json"


def update_state_read(data_dir):
    try:
        s = json.loads(update_state_path(data_dir).read_text(
            encoding="utf-8"))
        return s if isinstance(s, dict) else {}
    except Exception:
        return {}


def update_state_write(data_dir, state):
    try:
        p = update_state_path(data_dir)
        p.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.chmod(p, 0o600)
    except Exception:
        pass


def update_busy(data_dir):
    """更新任务进行中（下载/校验/安装）时，部署与清理须互斥等待。
    跨进程守门：OPS_LOCK 只在同一进程内有效，更新子进程是 detached 的，
    所以用落盘的 update_state.json 作状态。"""
    st = update_state_read(data_dir)
    return st.get("state") in ("downloading", "verifying", "installing")


def _dl_with_redirects(url, dest, max_bytes):
    """下载：跳转 ≤3，每跳校验域名白名单；流式写边写边算 SHA-256。
    返回 (sha256_hex, error)。"""
    from urllib.parse import urlparse
    cur = url
    sha = hashlib.sha256()
    total = 0
    opener = urllib.request.build_opener(_NoRedirect)
    for _hop in range(4):
        host = urlparse(cur).hostname or ""
        if host not in UPDATE_DL_HOSTS:
            return None, "下载跳转到非白名单域名：%s" % host
        req = urllib.request.Request(cur, headers={"User-Agent": WEATHER_UA})
        try:
            with opener.open(req, timeout=30) as resp:
                if resp.status != 200:
                    return None, "下载 HTTP %d" % resp.status
                with open(dest, "wb") as fh:
                    while True:
                        chunk = resp.read(1024 * 256)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_bytes:
                            return None, "文件超过 %dMB 上限" % (
                                max_bytes // (1024 * 1024))
                        sha.update(chunk)
                        fh.write(chunk)
                return sha.hexdigest(), ""
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308):
                loc = e.headers.get("Location") if e.headers else None
                if not loc:
                    return None, "重定向无 Location"
                cur = loc
                continue
            return None, "下载 HTTP %d" % e.code
        except Exception as e:  # noqa
            return None, "下载失败：%s" % str(e)[:100]
    return None, "重定向次数超限（>3）"


def _verify_signature(manifest_path, sig_path, pubkey_pem):
    """验签 manifest（内含 FPK 的 SHA-256）。返回 (ok, error)。
    Ed25519 是 PureEdDSA：openssl dgst -sha256 -sign/-verify 对它报
    "Key type not supported"，须用 pkeyutl -rawin（不预哈希）：
    签名侧：openssl pkeyutl -sign -inkey priv.pem -rawin
            -in manifest.json -out manifest.json.sig
    验签侧：openssl pkeyutl -verify -pubin -inkey pub.pem -rawin
            -in manifest.json -sigfile manifest.json.sig
    （2026-12-01 实测：dgst -sha256 在 OpenSSL 3.0.13 上对 Ed25519
    签名与验签均失败，pkeyutl -rawin 通过。）"""
    import tempfile
    pub = None
    try:
        fd, pub = tempfile.mkstemp(prefix="nascare-pub-", suffix=".pem")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(pubkey_pem)
        os.chmod(pub, 0o600)
        r = health.run_cmd(["openssl", "pkeyutl", "-verify", "-pubin",
                            "-inkey", pub, "-rawin",
                            "-in", str(manifest_path),
                            "-sigfile", str(sig_path)],
                           timeout=30)
        if r["rc"] == 0 and "Signature Verified Successfully" in \
                (r["out"] or ""):
            return True, ""
        return False, "签名验证失败：%s" % (r["err"] or r["out"] or
                                          "openssl 返回非 0")[:120]
    except Exception as e:  # noqa
        return False, "验签异常：%s" % str(e)[:100]
    finally:
        if pub:
            try:
                os.unlink(pub)
            except OSError:
                pass


def _check_fpk_structure(fpk_path):
    """FPK 结构检查：app.tgz 内无 .. 路径、绝对路径、包外符号链接。"""
    try:
        with tarfile.open(fpk_path, "r:*") as tf:
            for m in tf.getmembers():
                name = m.name
                if name.startswith("/") or ".." in name.split("/"):
                    return False, "FPK 内含非法路径：%s" % name[:80]
                if m.issym() or m.islnk():
                    tgt = m.linkname or ""
                    if tgt.startswith("/") or ".." in tgt.split("/"):
                        return False, "FPK 内含包外符号链接：%s" % name[:80]
            names = tf.getnames()
            if "app.tgz" not in names or "manifest" not in names:
                return False, "FPK 缺少 app.tgz 或 manifest"
            # 读 manifest 核对 appname/version
            mf = tf.extractfile("manifest")
            if mf is None:
                return False, "FPK manifest 读不到"
            text = mf.read().decode("utf-8", "replace")
            appname = re.search(r"^appname\s*=\s*(\S+)", text, re.M)
            version = re.search(r"^version\s*=\s*(\S+)", text, re.M)
            if not appname or appname.group(1) != "nas-care":
                return False, "FPK appname 不是 nas-care"
            if not version:
                return False, "FPK manifest 缺少 version"
            return True, version.group(1)
    except tarfile.TarError as e:
        return False, "FPK 解包失败：%s" % str(e)[:100]
    except Exception as e:  # noqa
        return False, "FPK 检查异常：%s" % str(e)[:100]


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 256), b""):
            h.update(chunk)
    return h.hexdigest()


def update_download_verify(data_dir, version, fpk_url, current_version,
                           client_ip=""):
    """下载并校验（四步）：①签名验 manifest ②SHA-256 对 manifest
    ③FPK 内 manifest appname/version ④包内无逃逸路径。
    任一步失败保留文件 + 完整路径与原因、不安装。
    返回 (ok, result_dict)。"""
    if not _version_tuple("v" + version):
        return False, {"error": "版本号格式异常"}
    if not _is_newer("v" + version, current_version):
        return False, {"error": "目标版本不比当前版本新（防降级）"}
    # 下载 URL 固定：只接受本仓库的 Releases 直连地址，禁用户传任意 URL
    from urllib.parse import urlparse
    u = urlparse(fpk_url or "")
    expect_path = "/%s/%s/releases/download/v%s/nas-care-%s.fpk" % (
        UPDATE_OWNER, UPDATE_REPO, version, version)
    if u.scheme != "https" or u.hostname != "github.com" or \
            u.path != expect_path:
        return False, {"error": "下载地址不在白名单内"}
    if not openssl_available():
        return False, {"error": "openssl 不可用，一键更新已关闭，"
                                "请按手动安装指引下载安装"}
    work = Path(data_dir) / "update" / version
    work.mkdir(parents=True, exist_ok=True)
    fpk_path = work / ("nas-care-%s.fpk" % version)
    man_path = work / ("nas-care-%s.fpk.manifest.json" % version)
    sig_path = work / ("nas-care-%s.fpk.manifest.json.sig" % version)
    base = fpk_url.rsplit("/", 1)[0] if "/" in fpk_url else ""
    man_url = base + "/nas-care-%s.fpk.manifest.json" % version
    sig_url = man_url + ".sig"
    update_state_write(data_dir, {"state": "downloading",
                                  "version": version,
                                  "ts": int(time.time())})
    sha, err = _dl_with_redirects(fpk_url, str(fpk_path), UPDATE_MAX_BYTES)
    if sha is None:
        update_state_write(data_dir, {"state": "failed", "stage": "download",
                                      "version": version, "error": err,
                                      "path": str(fpk_path),
                                      "ts": int(time.time())})
        return False, {"error": err, "path": str(fpk_path)}
    _, err = _dl_with_redirects(man_url, str(man_path), 1024 * 1024)
    if err:
        update_state_write(data_dir, {"state": "failed", "stage": "manifest",
                                      "version": version,
                                      "error": "签名清单下载失败：" + err,
                                      "path": str(fpk_path),
                                      "ts": int(time.time())})
        return False, {"error": "签名清单下载失败：" + err,
                       "path": str(fpk_path)}
    _, err = _dl_with_redirects(sig_url, str(sig_path), 1024 * 1024)
    if err:
        update_state_write(data_dir, {"state": "failed", "stage": "manifest",
                                      "version": version,
                                      "error": "签名文件下载失败：" + err,
                                      "path": str(fpk_path),
                                      "ts": int(time.time())})
        return False, {"error": "签名文件下载失败：" + err,
                       "path": str(fpk_path)}
    update_state_write(data_dir, {"state": "verifying", "version": version,
                                  "ts": int(time.time())})
    # ① 签名验证
    ok, verr = _verify_signature(str(man_path), str(sig_path),
                                 UPDATE_PUBKEY)
    if not ok:
        update_state_write(data_dir, {"state": "failed", "stage": "verify",
                                      "version": version, "error": verr,
                                      "path": str(fpk_path),
                                      "ts": int(time.time())})
        return False, {"error": verr, "path": str(fpk_path)}
    # ② SHA-256 与签名清单一致
    try:
        man = json.loads(man_path.read_text(encoding="utf-8"))
    except Exception:
        return False, {"error": "签名清单不是合法 JSON",
                       "path": str(fpk_path)}
    if man.get("version") != version or man.get("file") != fpk_path.name:
        return False, {"error": "签名清单与目标版本不符",
                       "path": str(fpk_path)}
    if man.get("sha256") != sha:
        update_state_write(data_dir, {"state": "failed", "stage": "verify",
                                      "version": version,
                                      "error": "SHA-256 与签名清单不一致",
                                      "path": str(fpk_path),
                                      "ts": int(time.time())})
        return False, {"error": "SHA-256 与签名清单不一致",
                       "path": str(fpk_path)}
    # ③④ FPK 结构与版本
    ok, ver_or_err = _check_fpk_structure(str(fpk_path))
    if not ok:
        update_state_write(data_dir, {"state": "failed", "stage": "verify",
                                      "version": version,
                                      "error": ver_or_err,
                                      "path": str(fpk_path),
                                      "ts": int(time.time())})
        return False, {"error": ver_or_err, "path": str(fpk_path)}
    if ver_or_err != version:
        return False, {"error": "FPK 内版本 %s 与目标 %s 不符"
                       % (ver_or_err, version), "path": str(fpk_path)}
    update_state_write(data_dir, {"state": "verified", "version": version,
                                  "sha256": sha, "path": str(fpk_path),
                                  "ts": int(time.time())})
    audit(data_dir, "update.verified",
          {"version": version, "sha256": sha[:16]}, client_ip)
    return True, {"version": version, "sha256": sha,
                  "path": str(fpk_path)}


def _detect_install_cmd():
    """确认飞牛应用中心安装命令名（appcenter-cli install-fpk / install-local）。
    返回 argv 前缀或 None（None 时只给手动指引）。"""
    r = health.run_cmd(["appcenter-cli", "--help"], timeout=10)
    text = (r["out"] or "") + (r["err"] or "")
    if "install-fpk" in text:
        return ["appcenter-cli", "install-fpk"]
    if "install-local" in text:
        return ["appcenter-cli", "install-local"]
    if r["rc"] == 0:
        return ["appcenter-cli", "install-fpk"]  # 帮助没列出时先按常规名试
    return None


def _update_child(data_dir, fpk_path, version, port, auth_file):
    """detached 更新子进程：安装 → 轮询版本 + /api/health（最长 120 秒）。
    状态写 update_state.json；失败保留安装包与路径。"""
    import base64 as _b64
    state = {"state": "installing", "version": version,
             "ts": int(time.time())}
    update_state_write(data_dir, state)
    # 更新前备份：当前服务端代码快照（保留最近 2 个版本包的 FPK 也在这里）
    backup_dir = Path(data_dir) / "update-backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    old_fpk = None
    for p in sorted(backup_dir.glob("nas-care-*.fpk")):
        old_fpk = p  # 最新一个即当前版本的上一个备份
    cmd = _detect_install_cmd()
    if cmd is None:
        state.update({"state": "failed", "stage": "install",
                      "error": "找不到 appcenter-cli 安装命令，"
                               "请手动安装：" + fpk_path,
                      "path": fpk_path, "ts": int(time.time())})
        update_state_write(data_dir, state)
        return
    r = health.run_cmd(cmd + [fpk_path], timeout=600)
    if r["rc"] != 0:
        state.update({"state": "failed", "stage": "install",
                      "error": "安装失败：%s" % (r["err"] or r["out"])[:200],
                      "path": fpk_path, "ts": int(time.time())})
        update_state_write(data_dir, state)
        return
    # 轮询版本 + 健康检查
    auth = ""
    try:
        auth = Path(auth_file).read_text(encoding="utf-8").strip()
    except OSError:
        pass
    headers = {"Authorization": "Basic " + _b64.b64encode(
        auth.encode()).decode()} if auth else {}
    deadline = time.time() + 120
    ok = False
    while time.time() < deadline:
        try:
            req = urllib.request.Request(
                "http://127.0.0.1:%d/api/health" % port, headers=headers)
            with urllib.request.urlopen(req, timeout=5) as resp:
                j = json.loads(resp.read().decode("utf-8", "replace"))
                if j.get("version") == version and j.get("ok"):
                    ok = True
                    break
        except Exception:
            pass
        time.sleep(3)
    if ok:
        state.update({"state": "done", "ts": int(time.time())})
        update_state_write(data_dir, state)
        return
    # 健康检查失败：尝试用备份的旧版 FPK 回滚
    if old_fpk and old_fpk.exists():
        rb = health.run_cmd(cmd + [str(old_fpk)], timeout=600)
        if rb["rc"] == 0:
            state.update({"state": "failed", "stage": "health",
                          "error": "新版健康检查失败，已回滚到旧版",
                          "path": fpk_path, "ts": int(time.time())})
            update_state_write(data_dir, state)
            return
    state.update({"state": "failed", "stage": "health",
                  "error": "新版健康检查失败（120 秒内未确认），"
                           "旧版包不在本地，请手动恢复",
                  "path": fpk_path, "ts": int(time.time())})
    update_state_write(data_dir, state)


def update_download_job(job_id, data_dir, version, fpk_url, current_version,
                        client_ip=""):
    """下载+校验任务线程：把同步的 update_download_verify 包成 job。"""
    try:
        ok, result = update_download_verify(
            data_dir, version, fpk_url, current_version, client_ip)
    except Exception as e:  # noqa
        ok, result = False, {"error": str(e)[:200]}
    finish_job(job_id, ok, result)


def spawn_update(data_dir, fpk_path, version, port, auth_file):
    """以后台 detached 子进程执行安装（更新自己时前端会断连，状态落盘轮询）。"""
    import sys
    log = open(Path(data_dir) / "update-install.log", "ab")
    try:
        subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "run-update",
             "--data", str(data_dir), "--fpk", str(fpk_path),
             "--version", version, "--port", str(port),
             "--auth-file", str(auth_file)],
            stdout=log, stderr=log, stdin=subprocess.DEVNULL,
            start_new_session=True, close_fds=True)
    finally:
        log.close()


if __name__ == "__main__":
    import argparse
    _ap = argparse.ArgumentParser(prog="ops.py run-update")
    _ap.add_argument("cmd", choices=["run-update"])
    _ap.add_argument("--data", required=True)
    _ap.add_argument("--fpk", required=True)
    _ap.add_argument("--version", required=True)
    _ap.add_argument("--port", type=int, default=8066)
    _ap.add_argument("--auth-file", default="")
    _a = _ap.parse_args()
    _update_child(_a.data, _a.fpk, _a.version, _a.port, _a.auth_file)
