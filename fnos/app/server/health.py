"""NAS Care v0.2.0 — 健康检查 / 安全基线 / 可回收空间 / 网络诊断的纯函数。

只含解析与评分，不含 HTTP、不做任何写操作。

安全约定（来自三模型会诊综合结论）：
- 所有外部命令走 run_cmd：argv 列表、固定 PATH 与 LC_ALL=C、timeout、
  输出上限、每命令独立 try/except + 分段状态；绝不 shell=True。
- 不把原始系统输出透传给前端：ss/dmesg/日志只返回解析后的结构化摘要，
  字符串一律 sanitize（去控制字符、截断长度）。
- 无权限的数据项标 skip/unknown，绝不假装通过；不读 /etc/shadow。
- 采集脚本（固定字符串，不含用户输入）见 adapters/linux.py，走 Runner。
"""

import ipaddress
import json
import math
import os
import random
import re
import socket
import statistics
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict

SCHEMA_VERSION = 1

# ---------------------------------------------------------------- 统一命令执行器

_SAFE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_MAX_OUT = 1024 * 1024  # 单命令输出上限 1MB


def run_cmd(argv, timeout=10, max_bytes=_MAX_OUT):
    """跑一条固定命令。返回 {"rc","out","err","timed_out"}。

    argv 必须是列表；shell=False；stdin DEVNULL；LC_ALL=C；
    超时杀掉；输出超限截断并标记。
    """
    env = {"PATH": _SAFE_PATH, "LC_ALL": "C", "LANG": "C", "HOME": "/tmp"}
    try:
        r = subprocess.run(
            argv, capture_output=True, timeout=timeout, env=env,
            stdin=subprocess.DEVNULL)
        out = r.stdout.decode("utf-8", "replace")
        err = r.stderr.decode("utf-8", "replace")
        truncated = False
        if len(out) > max_bytes:
            out = out[:max_bytes]
            truncated = True
        if len(err) > 65536:
            err = err[:65536]
        return {"rc": r.returncode, "out": out, "err": err,
                "timed_out": False, "truncated": truncated}
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"").decode("utf-8", "replace")[:max_bytes]
        return {"rc": None, "out": out, "err": "timeout",
                "timed_out": True, "truncated": False}
    except FileNotFoundError:
        return {"rc": None, "out": "", "err": "not found",
                "timed_out": False, "truncated": False}
    except Exception as e:  # noqa - 命令不存在、权限不足等都收敛成状态
        return {"rc": None, "out": "", "err": str(e)[:200],
                "timed_out": False, "truncated": False}


def sanitize(s, max_len=200):
    """去控制字符、截断。所有要进 JSON 给前端的字符串先过这里。"""
    if s is None:
        return ""
    s = str(s)
    s = "".join(ch for ch in s if ch == "\n" or ch == "\t" or ord(ch) >= 32)
    s = s.replace("\n", " ").replace("\t", " ")
    s = re.sub(r"\s+", " ", s).strip()
    return s[:max_len]


def parse_size(s):
    """解析 '1.2G' / '358.8 MB' / '1.2GiB' / '12345' 这类容量字符串，返回字节数。

    单位字母 K/M/G/T（可带 iB/B 后缀）；带 i 按 1024 进制，否则按 1000 进制。
    """
    if s is None:
        return None
    m = re.match(r"^\s*([\d.]+)\s*([KMGT]?i?B?)", str(s).strip())
    if not m:
        return None
    val = float(m.group(1))
    unit = (m.group(2) or "").upper()
    base = 1024 if "I" in unit else 1000
    letter = unit.replace("I", "").replace("B", "")
    mult = {"": 1, "K": base, "M": base ** 2, "G": base ** 3, "T": base ** 4}
    return int(val * mult.get(letter, 1))


# ---------------------------------------------------------------- TTL 缓存 + single-flight

class TTLCache:
    """按 key 的 TTL 缓存；同一 key 同时只有一个计算在跑（single-flight）。

    get(key, ttl, compute) 返回 (value, generated_at_epoch, stale)。
    有旧值时计算期间先回旧值（stale=True）；没旧值时等在途计算最多 10 秒。
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._items = {}
        self._busy = {}

    def get(self, key, ttl, compute):
        now_m = time.monotonic()
        with self._lock:
            item = self._items.get(key)
            if item and now_m - item["ts"] < ttl:
                return item["value"], item["at"], False
            ev = self._busy.get(key)
            if ev is not None:
                if item:
                    return item["value"], item["at"], True
            else:
                ev = threading.Event()
                self._busy[key] = ev
                computing = True
        if not computing:
            ev.wait(10)
            with self._lock:
                item = self._items.get(key)
                if item:
                    return item["value"], item["at"], False
            return {"error": "busy"}, int(time.time()), True
        try:
            value = compute()
        except Exception as e:  # noqa - 计算失败也缓存成错误状态，不让请求线程炸掉
            value = {"error": str(e)[:200]}
        at = int(time.time())
        with self._lock:
            self._items[key] = {"value": value, "ts": time.monotonic(), "at": at}
            done = self._busy.pop(key, None)
            if done is not None:
                done.set()
        return value, at, False

    def drop(self, key):
        with self._lock:
            self._items.pop(key, None)


# ---------------------------------------------------------------- 体检（只用已有快照 + 备份状态，不新增实时命令）

# 扣分：bad 15 分、warn 5 分；skip/unknown 不扣分也不加分。
POINTS = {"bad": 15, "warn": 5, "ok": 0, "skip": 0}


def _item(item_id, level, summary, advice=""):
    return {"id": item_id, "level": level,
            "summary": sanitize(summary, 200),
            "advice": sanitize(advice, 200)}


def compute_checkup(snapshot, backup_states, inode_pcts, now=None):
    """snapshot: build_snapshot() 的结果；backup_states: compute_status() 列表；
    inode_pcts: {挂载点: 已用%}（采不到时为 None）。

    返回 {schema_version, score, deductions, caps, counts, groups,
          generated_at, snapshot_age}。分数可解释：deductions 列出每一笔扣分，
    caps 列出封顶原因；unknown（skip）项不扣分。
    """
    now = now or int(time.time())
    snap = snapshot or {}
    groups = []
    deductions = []
    caps = []
    counts = {"ok": 0, "warn": 0, "bad": 0, "skip": 0}

    def group(gid, title, items):
        groups.append({"id": gid, "title": title, "items": items})
        for it in items:
            counts[it["level"]] += 1
            if it["level"] in ("bad", "warn"):
                deductions.append({"id": it["id"], "points": POINTS[it["level"]],
                                   "reason": it["summary"]})

    host = snap.get("host") or {}
    cpu = snap.get("cpu") or {}
    mem = snap.get("mem") or {}
    vols = snap.get("vols") or []
    smart = snap.get("smart") or []
    raid = snap.get("raid") or []
    docker = (snap.get("docker") or {}).get("list") or []

    # ---- 系统与负载 ----
    items = []
    load = host.get("load") or [0, 0, 0]
    cores = host.get("cores") or 1
    l1 = load[0] / cores if cores else 0
    if l1 >= 1.5:
        items.append(_item("load", "bad", "1 分钟负载 %.2f，共 %d 核" % (load[0], cores),
                            "CPU 排队太多：看容器明细里谁在跑满，先限流或等它跑完。"))
    elif l1 >= 0.8:
        items.append(_item("load", "warn", "1 分钟负载 %.2f，共 %d 核" % (load[0], cores),
                            "负载偏高，留意持续跑满的容器。"))
    else:
        items.append(_item("load", "ok", "1 分钟负载 %.2f，共 %d 核" % (load[0], cores)))
    temp = cpu.get("temp")
    if temp is None:
        items.append(_item("cpu_temp", "skip", "无 CPU 温度传感器", "虚拟机或无传感器时正常。"))
    elif temp >= 85:
        items.append(_item("cpu_temp", "bad", "CPU 温度 %.0f°C" % temp,
                            "已到 85°C：查风扇、清灰，长期高温伤硬件。"))
    elif temp >= 78:
        items.append(_item("cpu_temp", "warn", "CPU 温度 %.0f°C" % temp,
                            "温度偏高，夏天或高负载下可能继续涨。"))
    else:
        items.append(_item("cpu_temp", "ok", "CPU 温度 %.0f°C" % temp))
    group("system", "系统与负载", items)

    # ---- 内存与交换 ----
    items = []
    mp = mem.get("used_pct", 0)
    if mp >= 90:
        items.append(_item("mem", "bad", "物理内存已用 %.1f%%" % mp,
                            "快用完了：看容器明细里谁占内存最多，先停不重要的。"))
    elif mp >= 80:
        items.append(_item("mem", "warn", "物理内存已用 %.1f%%" % mp,
                            "内存占用偏高，留意增长趋势。"))
    else:
        items.append(_item("mem", "ok", "物理内存已用 %.1f%%" % mp))
    sp = mem.get("swap_pct", 0)
    if mem.get("swap_total_kb"):
        if sp >= 90:
            items.append(_item("swap", "bad", "交换分区已用 %.1f%%" % sp,
                                "物理内存长期吃紧：查内存占用 top 或加内存。"))
        elif sp >= 60:
            items.append(_item("swap", "warn", "交换分区已用 %.1f%%" % sp,
                                "内存开始吃紧，留意占用最大的容器。"))
        else:
            items.append(_item("swap", "ok", "交换分区已用 %.1f%%" % sp))
    else:
        items.append(_item("swap", "skip", "未配置交换分区", "无 swap 时内存耗尽会直接杀进程。"))
    group("memory", "内存与交换", items)

    # ---- 存储容量（含 inode） ----
    items = []
    if not vols:
        items.append(_item("vols", "skip", "未采到存储卷数据"))
    for v in vols:
        p = v.get("pct", 0)
        label = v.get("label") or v.get("mount", "?")
        if p >= 92:
            items.append(_item("vol:%s" % v.get("mount"), "bad",
                                "%s 已用 %.0f%%" % (label, p),
                                "快满了：先清旧快照、旧备份、下载缓存；再考虑扩容。"))
        elif p >= 85:
            items.append(_item("vol:%s" % v.get("mount"), "warn",
                                "%s 已用 %.0f%%" % (label, p),
                                "用量过 85%，提前规划清理或扩容。"))
        else:
            items.append(_item("vol:%s" % v.get("mount"), "ok",
                                "%s 已用 %.0f%%" % (label, p)))
        if inode_pcts is None:
            items.append(_item("inode:%s" % v.get("mount"), "skip",
                                "%s 的 inode 未采到" % label))
        else:
            ip = inode_pcts.get(v.get("mount"))
            if ip is None:
                items.append(_item("inode:%s" % v.get("mount"), "skip",
                                    "%s 的 inode 未采到" % label))
            elif ip >= 95:
                items.append(_item("inode:%s" % v.get("mount"), "bad",
                                    "%s inode 已用 %.0f%%" % (label, ip),
                                    "小文件太多：空间还有但建不了新文件，清小文件或重建文件系统。"))
            elif ip >= 85:
                items.append(_item("inode:%s" % v.get("mount"), "warn",
                                    "%s inode 已用 %.0f%%" % (label, ip),
                                    "小文件偏多，留意增长。"))
            else:
                items.append(_item("inode:%s" % v.get("mount"), "ok",
                                    "%s inode 已用 %.0f%%" % (label, ip)))
    group("storage", "存储容量", items)

    # ---- 备份健康（NAS Care 独有） ----
    items = []
    if not backup_states:
        items.append(_item("backup:none", "skip", "未登记备份任务",
                            "登记一个备份任务后这里才会打分。"))
    for st in backup_states:
        name = st.get("name", "?")
        state = st.get("state")
        if state in ("failed", "expired"):
            items.append(_item("backup:%s" % name, "bad",
                                "备份 %s：%s" % (name, st.get("label", state)),
                                "先看备份脚本的报错，再确认目标目录还能写入。"))
        elif st.get("drill_due"):
            items.append(_item("backup:%s" % name, "warn",
                                "备份 %s：%s，该做恢复演练了" % (name, st.get("label", state)),
                                "做一次真实恢复测试并在面板点“演练打卡”。"))
        else:
            items.append(_item("backup:%s" % name, "ok",
                                "备份 %s：%s" % (name, st.get("label", state))))
    group("backup", "备份健康", items)
    if any(it["level"] == "bad" for it in items):
        caps.append({"reason": "备份失败或过期", "cap": 70})

    # ---- 硬盘健康 ----
    items = []
    if not smart:
        items.append(_item("smart:none", "skip", "无 SMART 数据",
                            "可能没装 smartctl，或硬盘不支持 SMART。"))
    for d in smart:
        dev = d.get("dev", "?")
        model = d.get("model") or dev
        risk = d.get("risk", 0)
        notes = "; ".join(d.get("notes") or [])
        if risk >= 3:
            items.append(_item("smart:%s" % dev, "bad",
                                "%s：%s" % (model, notes or "SMART 异常"),
                                "尽快确认备份最新且能恢复，再准备换盘；换盘前别做大写入。"))
        elif risk == 2:
            items.append(_item("smart:%s" % dev, "warn",
                                "%s：%s" % (model, notes or "SMART 轻微异常"),
                                "短期能用，定期复查 SMART，备份里标成高风险。"))
        else:
            items.append(_item("smart:%s" % dev, "ok",
                                "%s：SMART 正常" % model))
    group("smart", "硬盘健康", items)
    if any(it["level"] == "bad" for it in items):
        caps.append({"reason": "硬盘 SMART 高风险", "cap": 50})

    # ---- 阵列 ----
    items = []
    if not raid:
        items.append(_item("raid:none", "skip", "未检测到软 RAID",
                            "没有 md 阵列时正常（单盘或硬件阵列）。"))
    for r in raid:
        dev = r.get("dev", "?")
        if r.get("degraded") or not r.get("active"):
            items.append(_item("raid:%s" % dev, "bad",
                                "阵列 %s 降级或异常" % dev,
                                "冗余已失效：先确认掉线的是哪块盘，再备份、再重建，别直接拔盘。"))
        else:
            items.append(_item("raid:%s" % dev, "ok",
                                "阵列 %s 正常（%s）" % (dev, r.get("level", ""))))
    group("raid", "阵列", items)
    if any(it["level"] == "bad" for it in items):
        caps.append({"reason": "阵列降级", "cap": 50})

    # ---- 容器 ----
    items = []
    if not docker:
        items.append(_item("docker:none", "skip", "未检测到容器",
                            "没有容器在跑时正常。"))
    bad_names, stopped = [], []
    for c in docker:
        st = (c.get("status") or "").lower()
        if "restarting" in st or "unhealthy" in st:
            bad_names.append(c.get("name", "?"))
        elif not c.get("up"):
            stopped.append(c.get("name", "?"))
    if bad_names:
        items.append(_item("docker:bad", "bad",
                            "容器异常：%s" % "、".join(bad_names[:5]),
                            "反复重启或健康检查失败：看容器日志找报错。"))
    if stopped:
        items.append(_item("docker:stopped", "warn",
                            "已停止的容器：%s" % "、".join(stopped[:5]),
                            "确认是主动停的还是意外退出的。"))
    if not bad_names and not stopped:
        items.append(_item("docker:ok", "ok",
                            "%d 个容器全部运行中" % len(docker)))
    group("docker", "容器", items)

    total_ded = sum(d["points"] for d in deductions)
    score = 100 - total_ded
    for cap in caps:
        score = min(score, cap["cap"])
    score = max(0, min(100, score))

    snap_ts = snap.get("ts") or now
    return {
        "schema_version": SCHEMA_VERSION,
        "score": score,
        "deductions": deductions,
        "caps": caps,
        "counts": counts,
        "groups": groups,
        "generated_at": now,
        "snapshot_age": max(0, now - snap_ts),
    }


def parse_inode(text):
    """解析 df -i 输出，返回 {挂载点: 已用%}。接受字符串或行列表。"""
    out = {}
    for line in _lines(text):
        f = line.split()
        if len(f) < 6 or not f[1].isdigit():
            continue
        mnt = f[5]
        pct = f[4].rstrip("%")
        try:
            out[mnt] = float(pct)
        except ValueError:
            continue
    return out


# ---------------------------------------------------------------- 安全基线（只读）

SSHD_KEYS = ("PermitRootLogin", "PasswordAuthentication",
             "PubkeyAuthentication", "PermitEmptyPasswords",
             "KbdInteractiveAuthentication", "MaxAuthTries",
             "LoginGraceTime", "Port", "AllowUsers", "AllowGroups",
             "X11Forwarding", "AllowTcpForwarding", "UsePAM")

HIGH_RISK_PORTS = {23, 21, 445, 139, 3389, 5900, 2375, 6379, 27017,
                   3306, 5432, 9200, 11211}


def _sec_item(item_id, group, level, summary, advice=""):
    return {"id": item_id, "group": group, "level": level,
            "summary": sanitize(summary, 200),
            "advice": sanitize(advice, 200)}


def parse_sshd_T(text):
    """解析 `sshd -T` 的生效配置（key value 每行一个）。返回小写 key → value。
    接受字符串或行列表。"""
    out = {}
    for line in _lines(text):
        m = re.match(r"^(\S+)\s+(.+)$", line.strip())
        if m:
            out[m.group(1).lower()] = m.group(2).strip()
    return out


def parse_sshd_conf_files(files):
    """退回解析器：files 是 [(文件名, [行])]，按出现顺序处理。

    遵守 sshd_config 的规则：同一关键字取第一次出现的值；Match 块后的
    内容只对匹配条件生效，这里直接忽略（标 unknown）；Include 由采集脚本
    按顺序展开成多个文件。
    """
    out = {}
    for _fname, lines in files:
        in_match = False
        for raw in lines:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            low = line.lower()
            if low.startswith("match "):
                in_match = True
                continue
            if in_match:
                continue
            m = re.match(r"^(\S+)\s+(.+)$", line)
            if not m:
                continue
            key = m.group(1)
            if key.lower() in ("include",):
                continue
            if key.lower() not in out:
                out[key.lower()] = m.group(2).strip()
    return out


def _sshd_items(cfg, source):
    """cfg: 小写 key → value；source: 'sshd -T' 或 'config 解析（退回）'。"""
    items = []
    if not cfg:
        return [_sec_item("ssh:nodata", "ssh", "skip",
                          "未采到 SSH 配置（%s 无输出）" % source,
                          "可能没装 sshd，或 Web 进程无权限读配置。")]
    prl = (cfg.get("permitrootlogin") or "").lower()
    if prl == "yes":
        items.append(_sec_item("ssh:rootlogin", "ssh", "warn",
                               "PermitRootLogin 为 yes（允许 root 密码登录）",
                               "建议改成 prohibit-password（只允许密钥）或 no。"))
    elif prl in ("prohibit-password", "without-password", "forced-commands-only", "no"):
        items.append(_sec_item("ssh:rootlogin", "ssh", "ok",
                               "PermitRootLogin 为 %s" % prl))
    else:
        items.append(_sec_item("ssh:rootlogin", "ssh", "ok",
                               "PermitRootLogin 未显式设置（默认 prohibit-password）"))
    pa = (cfg.get("passwordauthentication") or "").lower()
    if pa == "yes":
        items.append(_sec_item("ssh:password", "ssh", "warn",
                               "PasswordAuthentication 为 yes（允许密码登录）",
                               "建议只留密钥登录：设为 no。"))
    else:
        items.append(_sec_item("ssh:password", "ssh", "ok",
                               "PasswordAuthentication 为 %s" % (pa or "no（默认）")))
    pk = (cfg.get("pubkeyauthentication") or "").lower()
    if pk == "no":
        items.append(_sec_item("ssh:pubkey", "ssh", "warn",
                               "PubkeyAuthentication 为 no（密钥登录被关了）",
                               "只留密码登录风险更高，建议打开密钥登录。"))
    else:
        items.append(_sec_item("ssh:pubkey", "ssh", "ok", "密钥登录已启用"))
    pe = (cfg.get("permitemptypasswords") or "").lower()
    if pe == "yes":
        items.append(_sec_item("ssh:emptypass", "ssh", "bad",
                               "PermitEmptyPasswords 为 yes（允许空密码登录）",
                               "立即改成 no。"))
    else:
        items.append(_sec_item("ssh:emptypass", "ssh", "ok", "空密码登录已禁止"))
    ki = (cfg.get("kbdinteractiveauthentication") or "").lower()
    if ki == "yes":
        items.append(_sec_item("ssh:kbdint", "ssh", "warn",
                               "KbdInteractiveAuthentication 为 yes（键盘交互登录）",
                               "可能绕过密码禁用，建议设为 no。"))
    mat = cfg.get("maxauthtries")
    if mat:
        try:
            if int(mat) > 6:
                items.append(_sec_item("ssh:maxauth", "ssh", "warn",
                                       "MaxAuthTries 为 %s（偏大）" % mat,
                                       "建议 ≤6，减少爆破尝试次数。"))
            else:
                items.append(_sec_item("ssh:maxauth", "ssh", "ok",
                                       "MaxAuthTries 为 %s" % mat))
        except ValueError:
            pass
    port = cfg.get("port")
    if port and port != "22":
        items.append(_sec_item("ssh:port", "ssh", "ok",
                               "SSH 端口为 %s（非默认端口）" % port))
    return items


def parse_passwd_uid0(lines):
    """返回 UID 0 的用户名列表。"""
    return [ln.strip() for ln in (lines or []) if ln.strip()]


def parse_passwd_S(lines):
    """解析 `passwd -S -a`：返回 {用户: 状态}，状态 NP=无密码，L=锁定，P=可用。"""
    out = {}
    for line in (lines or []):
        f = line.split()
        if len(f) >= 2:
            out[f[0]] = f[1]
    return out


def _hex_ip_port(hexaddr):
    """解析 /proc/net/tcp 的 local_address（十六进制 IP:端口）。"""
    try:
        ip_hex, port_hex = hexaddr.split(":")
        port = int(port_hex, 16)
        raw = bytes.fromhex(ip_hex)
        if len(raw) == 4:
            ip = ipaddress.IPv4Address(raw[::-1])
        else:
            ip = ipaddress.IPv6Address(raw[::-1])
        return ip, port
    except Exception:
        return None, None


def parse_proc_net_tcp(lines, v6=False):
    """解析 /proc/net/tcp{,6}，只返回 LISTEN（st==0A）的 {端口, 绑定范围}。"""
    out = []
    for line in (lines or []):
        f = line.split()
        if len(f) < 4:
            continue
        if not re.match(r"^\d+:$", f[0]):
            continue  # 表头行（首字段是 sl）与其它行跳过
        if f[3] != "0A":
            continue  # 只取 LISTEN 状态
        ip, port = _hex_ip_port(f[1])
        if ip is None or port is None:
            continue
        if ip.is_loopback:
            scope = "loopback"
        elif ip.is_unspecified:
            scope = "all"
        else:
            scope = "lan"
        out.append({"port": port, "scope": scope,
                    "proto": "tcp6" if v6 else "tcp"})
    return out


SCOPE_LABEL = {"loopback": "回环地址", "lan": "局域网地址", "all": "0.0.0.0/[::]（全部接口）"}


def _port_items(listeners):
    items = []
    if not listeners:
        return [_sec_item("ports:none", "ports", "skip", "未采到监听端口数据")]
    # 同一端口可能在 tcp/tcp6、回环/局域网/全部接口上各监听一次：按端口聚合，
    # 只留暴露面最大的一条（all > lan > loopback），id 不重复。
    rank = {"loopback": 0, "lan": 1, "all": 2}
    worst = {}
    for ln in listeners:
        port = ln["port"]
        if port not in worst or rank[ln["scope"]] > rank[worst[port]["scope"]]:
            worst[port] = ln
    for port in sorted(worst):
        scope = worst[port]["scope"]
        if port == 22:
            if scope == "all":
                items.append(_sec_item("ports:22", "ports", "warn",
                                       "SSH（22 端口）监听在 0.0.0.0（全部接口）",
                                       "管理口暴露在全部接口是常见的，但建议配合密钥登录与登录节流。"))
            else:
                items.append(_sec_item("ports:22", "ports", "ok",
                                       "SSH（22 端口）只监听在 %s" % SCOPE_LABEL[scope]))
        elif port in HIGH_RISK_PORTS:
            if scope == "all":
                items.append(_sec_item("ports:%d" % port, "ports", "bad",
                                       "高危端口 %d 对外监听（0.0.0.0/[::]）" % port,
                                       "建议只绑回环地址，或关掉该服务；尤其 2375（未加密 Docker API）极危险。"))
            elif scope == "lan":
                items.append(_sec_item("ports:%d" % port, "ports", "warn",
                                       "高危端口 %d 监听在局域网地址" % port,
                                       "确认该服务确实需要局域网访问，不用就关掉。"))
            else:
                items.append(_sec_item("ports:%d" % port, "ports", "ok",
                                       "端口 %d 只监听在回环地址" % port))
    if not items:
        items.append(_sec_item("ports:ok", "ports", "ok",
                               "未发现高危端口对外监听"))
    return items


def parse_failed_logins(lines):
    """解析失败/成功登录行。返回 {total_failed, by_ip: {ip: n}, accepted_after_fail: [ip],
    recent: [{time, user, ip, ok}]}。只做聚合与最近 5 条，不返回完整日志。"""
    failed = defaultdict(int)
    accepted_ips = set()
    failed_ips = set()
    recent = []
    for line in (lines or []):
        m = re.search(r"Failed password for (?:invalid user )?(\S+) from (\S+)", line)
        if m:
            user, ip = m.group(1), m.group(2)
            failed[ip] += 1
            failed_ips.add(ip)
            recent.append({"time": sanitize(line[:30], 30), "user": sanitize(user, 32),
                           "ip": sanitize(ip, 45), "ok": False})
            continue
        m = re.search(r"Accepted (?:password|publickey) for (\S+) from (\S+)", line)
        if m:
            user, ip = m.group(1), m.group(2)
            accepted_ips.add(ip)
            recent.append({"time": sanitize(line[:30], 30), "user": sanitize(user, 32),
                           "ip": sanitize(ip, 45), "ok": True})
    recent = recent[-5:]
    bad_ips = sorted(ip for ip in accepted_ips & failed_ips if failed.get(ip, 0) >= 10)
    return {"total_failed": sum(failed.values()),
            "by_ip": dict(sorted(failed.items(), key=lambda kv: -kv[1])[:5]),
            "accepted_after_fail": bad_ips,
            "recent": recent}


def parse_dmesg(lines):
    """dmesg 错误行分类计数 + 最多 3 条截断摘要（脱敏：去长十六进制地址）。"""
    cats = defaultdict(int)
    samples = []
    for line in (lines or []):
        low = line.lower()
        if "i/o error" in low or "i/o error" in line:
            cat = "disk_io_error"
        elif "ext4-fs error" in low or "btrfs error" in low or "xfs" in low and "error" in low:
            cat = "fs_error"
        elif "out of memory" in low or "oom-killer" in low:
            cat = "oom"
        elif "segfault" in low:
            cat = "segfault"
        elif "link down" in low or "link is down" in low:
            cat = "link_down"
        else:
            cat = "other_error"
        cats[cat] += 1
        if len(samples) < 3:
            s = re.sub(r"0x[0-9a-fA-F]+", "0x…", line)
            s = re.sub(r"\[[0-9a-fA-F]{8,}\]", "[…]", s)
            samples.append(sanitize(s, 120))
    return {"counts": dict(cats), "total": sum(cats.values()), "samples": samples}


def build_security(sections, platform="linux"):
    """sections: split_sections() 的结果。返回安全基线检查项列表。"""
    items = []

    # ---- SSH 生效配置 ----
    sshd_t = sections.get("SSHDT", [])
    if sshd_t and any(l.strip() for l in sshd_t):
        cfg = parse_sshd_T(sshd_t)
        items += _sshd_items(cfg, "sshd -T")
    else:
        files = []
        cur = None
        for line in sections.get("SSHDCONF", []):
            m = re.match(r"^==FILE\s+(\S+)\s*$", line.strip())
            if m:
                cur = []
                files.append((m.group(1), cur))
                continue
            if cur is not None:
                cur.append(line)
        if files:
            cfg = parse_sshd_conf_files(files)
            items += _sshd_items(cfg, "config 解析（退回）")
        else:
            items.append(_sec_item("ssh:nodata", "ssh", "skip",
                                   "未采到 SSH 配置", "可能没装 sshd，或无权限读配置。"))

    # ---- 账号 ----
    uid0 = parse_passwd_uid0(sections.get("PASSWD", []))
    if not uid0:
        items.append(_sec_item("acct:uid0", "accounts", "skip", "未采到 UID 0 账号数据"))
    else:
        extra = [u for u in uid0 if u != "root"]
        if extra:
            items.append(_sec_item("acct:uid0", "accounts", "bad",
                                   "除 root 外还有 UID 0 账号：%s" % "、".join(extra[:5]),
                                   "UID 0 等于 root 权限：确认是否必要，不用就删掉。"))
        else:
            items.append(_sec_item("acct:uid0", "accounts", "ok",
                                   "UID 0 账号只有 root"))
    pwstat = parse_passwd_S(sections.get("PASSWDS", []))
    if pwstat:
        empty = [u for u, s in pwstat.items() if s == "NP"]
        if empty:
            items.append(_sec_item("acct:emptypass", "accounts", "bad",
                                   "无密码账号：%s" % "、".join(empty[:5]),
                                   "无密码账号可直接登录（尤其配合 SSH）：立即设密码或锁定。"))
        else:
            items.append(_sec_item("acct:emptypass", "accounts", "ok",
                                   "未发现无密码账号（passwd -S 全量检查）"))
    else:
        items.append(_sec_item("acct:emptypass", "accounts", "skip",
                               "passwd -S 未返回数据（需 root 权限）"))
    # authorized_keys 数量（只计数，不读内容）
    ak = {}
    cur = None
    for line in sections.get("AUTHKEYS", []):
        m = re.match(r"^==AK\s+(\S+)\s+(\S+)\s*$", line.strip())
        if m:
            cur = m.group(1)
            ak[cur] = None
            continue
        if cur is not None:
            v = line.strip()
            if v == "none":
                ak[cur] = 0
            elif v.isdigit():
                ak[cur] = int(v)
    for user, n in ak.items():
        if n is None:
            continue
        if n == 0:
            items.append(_sec_item("acct:keys:%s" % user, "accounts", "ok",
                                   "%s 没有 authorized_keys" % user))
        else:
            items.append(_sec_item("acct:keys:%s" % user, "accounts", "ok",
                                   "%s 有 %d 个 SSH 公钥" % (user, n)))
    # 高权限组
    for line in sections.get("GROUPS", []):
        m = re.match(r"^(\w+):[^:]*:[^:]*:([^:]*)$", line.strip())
        if not m:
            continue
        gname, members = m.group(1), [x for x in m.group(2).split(",") if x]
        if gname == "docker" and members:
            items.append(_sec_item("acct:docker-group", "accounts", "warn",
                                   "docker 组成员：%s（docker 组等价于宿主机 root）"
                                   % "、".join(members[:5]),
                                   "只有确实需要直接操作 Docker 的账号才放进 docker 组。"))
        elif gname in ("sudo", "wheel") and members:
            items.append(_sec_item("acct:sudo-group", "accounts", "ok",
                                   "%s 组成员：%s" % (gname, "、".join(members[:5]))))
    # NOPASSWD
    nopass = [sanitize(l, 120) for l in sections.get("NOPASSWD", []) if l.strip()]
    if nopass:
        items.append(_sec_item("acct:nopasswd", "accounts", "warn",
                               "发现 NOPASSWD 配置：%s" % nopass[0],
                               "免密码 sudo 意味着拿到该账号就等于 root，确认是否必要。"))

    # ---- 监听端口（/proc/net/tcp，只返回端口 + 绑定范围） ----
    listeners = parse_proc_net_tcp(sections.get("TCP", []), v6=False)
    listeners += parse_proc_net_tcp(sections.get("TCP6", []), v6=True)
    items += _port_items(listeners)

    # ---- 防火墙 ----
    fw_lines = [l.strip() for l in sections.get("FW", []) if l.strip()]
    if platform == "fnos":
        items.append(_sec_item("fw:fnos", "firewall", "skip",
                               "fnOS 无系统防火墙（ufw/nftables），走飞牛与路由器侧控制"))
    elif any("Status: active" in l for l in fw_lines):
        items.append(_sec_item("fw:ufw", "firewall", "ok", "ufw 防火墙已启用"))
    elif any(l.isdigit() and int(l) > 0 for l in fw_lines):
        items.append(_sec_item("fw:nft", "firewall", "ok", "nftables 有生效规则"))
    elif any("running" in l for l in fw_lines):
        items.append(_sec_item("fw:firewalld", "firewall", "ok", "firewalld 正在运行"))
    elif fw_lines:
        items.append(_sec_item("fw:off", "firewall", "warn",
                               "未检测到启用的系统防火墙",
                               "建议开启 ufw 或 nftables，只放行必要端口。"))
    else:
        items.append(_sec_item("fw:unknown", "firewall", "skip",
                               "未采到防火墙状态（无 ufw/nftables/firewalld）"))

    # ---- 失败登录（聚合，不返回完整日志） ----
    login = parse_failed_logins(sections.get("LOGIN", []))
    if not sections.get("LOGIN"):
        items.append(_sec_item("login:nodata", "logins", "skip",
                               "未采到登录日志（journald 与 auth.log 均不可读）"))
    else:
        if login["accepted_after_fail"]:
            items.append(_sec_item("login:breach", "logins", "bad",
                                   "爆破成功信号：%s 在多次失败后成功登录"
                                   % "、".join(login["accepted_after_fail"][:3]),
                                   "立即检查该 IP 的登录记录、改密码、确认有无异常操作。"))
        if login["total_failed"] > 50:
            top = ", ".join("%s(%d 次)" % (ip, n)
                            for ip, n in list(login["by_ip"].items())[:3])
            items.append(_sec_item("login:many", "logins", "warn",
                                   "24 小时内失败登录 %d 次：%s"
                                   % (login["total_failed"], top),
                                   "正在被扫描爆破：确认只允许密钥登录，并留意登录节流。"))
        elif login["total_failed"] > 0:
            items.append(_sec_item("login:some", "logins", "ok",
                                   "24 小时内失败登录 %d 次（正常扫描噪声）"
                                   % login["total_failed"]))
        else:
            items.append(_sec_item("login:ok", "logins", "ok",
                                   "24 小时内无失败登录记录"))

    # ---- 内核错误（分类计数 + 截断摘要） ----
    dm = parse_dmesg(sections.get("DMESG", []))
    if not sections.get("DMESG"):
        items.append(_sec_item("dmesg:nodata", "dmesg", "skip",
                               "未采到 dmesg（可能受 kernel.dmesg_restrict 限制）"))
    elif dm["total"] == 0:
        items.append(_sec_item("dmesg:ok", "dmesg", "ok", "无内核错误记录"))
    else:
        bad_cats = dm["counts"].get("disk_io_error", 0) + dm["counts"].get("fs_error", 0)
        if bad_cats > 0:
            items.append(_sec_item("dmesg:io", "dmesg", "bad",
                                   "内核记录到 %d 条磁盘/文件系统错误" % bad_cats,
                                   "对照 SMART 检查硬盘，先确认备份能恢复。"))
        elif dm["counts"].get("oom", 0) > 0:
            items.append(_sec_item("dmesg:oom", "dmesg", "warn",
                                   "内核记录到 %d 次内存不足（OOM）" % dm["counts"]["oom"],
                                   "内存长期吃紧：查占用最大的容器，考虑加内存。"))
        elif dm["total"] > 20:
            items.append(_sec_item("dmesg:many", "dmesg", "warn",
                                   "内核错误 %d 条" % dm["total"],
                                   "错误偏多：看摘要判断是否与硬件或驱动有关。"))
        else:
            items.append(_sec_item("dmesg:some", "dmesg", "ok",
                                   "内核错误 %d 条（轻微）" % dm["total"]))

    counts = {"ok": 0, "warn": 0, "bad": 0, "skip": 0}
    for it in items:
        counts[it["level"]] += 1
    return {"schema_version": SCHEMA_VERSION, "counts": counts,
            "items": items,
            "login_summary": {"total_failed": login["total_failed"],
                              "by_ip": login["by_ip"],
                              "recent": login["recent"]},
            "dmesg_summary": {"counts": dm["counts"],
                              "samples": dm["samples"]},
            "generated_at": int(time.time())}


# ---------------------------------------------------------------- 可回收空间（只读）

def parse_reclaim(sections):
    """返回 {total_bytes, items:[{id,label,bytes,cmd,risk}], skipped:[...]}。只展示，不删。"""
    items = []
    skipped = []

    for line in sections.get("DOCKER", []):
        try:
            d = json.loads(line)
        except Exception:
            continue
        b = parse_size(d.get("Reclaimable") or "")
        if b is None or b < 10 * 1024 * 1024:
            continue
        items.append({"id": "docker:%s" % d.get("Type", "?"),
                      "label": "Docker %s 可回收" % d.get("Type", "?"),
                      "bytes": b,
                      "cmd": "docker system prune -a --volumes",
                      "risk": "会删未使用的镜像、容器与卷：执行前确认卷里没有重要数据。"})
    if not sections.get("DOCKER"):
        skipped.append("docker")

    jtxt = " ".join(sections.get("JOURNAL", []))
    m = re.search(r"take up\s+([\d.]+\s*[KMGT]?i?B?)", jtxt)
    if m:
        b = parse_size(m.group(1))
        if b is not None and b >= 150 * 1024 * 1024:
            items.append({"id": "journal", "label": "journald 日志",
                          "bytes": b, "cmd": "journalctl --vacuum-size=100M",
                          "risk": "只保留最近 100MB 日志，旧日志查不到。"})
    else:
        skipped.append("journal")

    tmp_lines = sections.get("TMP", [])
    tmp_total = None
    tmp_old = None
    for line in tmp_lines:
        f = line.split()
        if len(f) >= 2 and f[0].isdigit() and f[1].startswith("/"):
            tmp_total = int(f[0])
        if line.startswith("OLD7 "):
            try:
                tmp_old = int(line.split()[1])
            except Exception:
                pass
    if tmp_old is not None and tmp_old >= 10 * 1024 * 1024:
        items.append({"id": "tmp", "label": "/tmp 下 7 天前的文件",
                      "bytes": tmp_old,
                      "cmd": "find /tmp -xdev -type f -mtime +7 -delete",
                      "risk": "只删 7 天前的文件；正在用的临时文件一般不会这么旧。"})
    elif tmp_total is None:
        skipped.append("tmp")

    log_total = None
    for line in sections.get("LOGS", []):
        if line.startswith("LOGS "):
            try:
                log_total = int(line.split()[1])
            except Exception:
                pass
    if log_total is not None and log_total >= 10 * 1024 * 1024:
        items.append({"id": "logs", "label": "/var/log 下的轮转归档",
                      "bytes": log_total,
                      "cmd": "find /var/log -maxdepth 1 -type f \\( -name '*.gz' -o -name '*.1' -o -name '*.old' -o -name '*.log.[0-9]*' \\) -delete",
                      "risk": "只删已轮转的旧日志归档，不删正在写的日志。"})
    elif log_total is None:
        skipped.append("logs")

    total = sum(i["bytes"] for i in items)
    return {"total_bytes": total, "items": items, "skipped": skipped,
            "generated_at": int(time.time())}


# ---------------------------------------------------------------- 网络诊断

# ping/trace 只允许这些目标（网关另由服务端从 /proc/net/route 取）。
ND_PRESETS = ["223.5.5.5", "119.29.29.29", "1.1.1.1", "8.8.8.8"]

# 国内测速端点（启动探活，失效自动换下一个；只下载 Range 片段，绝不拉整个文件）。
SPEED_DOMESTIC = [
    ("华为云", "https://repo.huaweicloud.com/ubuntu-releases/22.04/"
               "ubuntu-22.04.5-desktop-amd64.iso"),
    ("清华 TUNA", "https://mirrors.tuna.tsinghua.edu.cn/ubuntu-releases/22.04/"
                  "ubuntu-22.04.5-desktop-amd64.iso"),
    ("阿里云", "https://mirrors.aliyun.com/ubuntu-releases/22.04/"
               "ubuntu-22.04.5-desktop-amd64.iso"),
    ("阿里云 CentOS", "https://mirrors.aliyun.com/centos/7/isos/x86_64/"
                      "CentOS-7-x86_64-DVD-2009.iso"),
]
# 国际出口参考（小量）。
SPEED_INTL_DOWN = "https://speed.cloudflare.com/__down"
SPEED_INTL_UP = "https://speed.cloudflare.com/__up"


def parse_ping(text):
    """解析 ping -c N 输出。返回 {transmitted, received, loss_pct, rtt{...}}。
    接受字符串或行列表。"""
    text = "\n".join(_lines(text))
    out = {"transmitted": None, "received": None, "loss_pct": None, "rtt": None}
    m = re.search(r"(\d+) packets transmitted,\s*(\d+) (?:packets )?received",
                  text or "")
    if m:
        out["transmitted"] = int(m.group(1))
        out["received"] = int(m.group(2))
    m = re.search(r"(\d+(?:\.\d+)?)% packet loss", text or "")
    if m:
        out["loss_pct"] = float(m.group(1))
    m = re.search(r"rtt min/avg/max/mdev = ([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+)",
                  text or "")
    if m:
        out["rtt"] = {"min": float(m.group(1)), "avg": float(m.group(2)),
                      "max": float(m.group(3)), "mdev": float(m.group(4))}
    else:
        times = [float(x) for x in re.findall(r"time=([\d.]+)\s*ms", text or "")]
        if times:
            out["rtt"] = {"min": min(times), "avg": sum(times) / len(times),
                          "max": max(times), "mdev": 0.0}
    return out


def parse_trace(text):
    """解析 traceroute/tracepath 输出。返回 [{hop, ip, ms:[...]}]。
    接受字符串或行列表。"""
    hops = []
    for line in _lines(text):
        m = re.match(r"^\s*(\d+)\s+(.+)$", line)
        if not m:
            continue
        hop = int(m.group(1))
        rest = m.group(2)
        ips = re.findall(r"(\d+\.\d+\.\d+\.\d+)", rest)
        times = [float(x) for x in re.findall(r"([\d.]+)\s*ms", rest)]
        stars = rest.count("*")
        hops.append({"hop": hop,
                     "ip": ips[0] if ips else ("*" if stars else "?"),
                     "ms": times})
    return hops


def _lines(text):
    """接受字符串或行列表，统一成行列表。"""
    if isinstance(text, str):
        return text.splitlines()
    return list(text or [])


def parse_arp(text):
    """解析 `ip neigh`。MAC 末三组掩码，只返回 IP/网口/状态/掩码后 MAC。"""
    out = []
    for line in _lines(text):
        m = re.match(r"^(\S+)\s+dev\s+(\S+)\s+lladdr\s+([0-9a-fA-F:]{17})\s+(\S+)",
                     line.strip())
        if m:
            mac = m.group(3).lower()
            parts = mac.split(":")
            masked = ":".join(parts[:3] + ["**", "**", "**"])
            out.append({"ip": m.group(1), "dev": m.group(2),
                        "mac": masked, "state": m.group(4).upper()})
            continue
        m = re.match(r"^(\S+)\s+dev\s+(\S+)\s+(\S+)", line.strip())
        if m:
            out.append({"ip": m.group(1), "dev": m.group(2),
                        "mac": "", "state": m.group(3).upper()})
    return out


def parse_proc_net_arp(text):
    """退回解析 /proc/net/arp。"""
    out = []
    for line in _lines(text):
        f = line.split()
        if len(f) < 6 or f[0] == "IP":
            continue
        mac = f[3].lower()
        if re.match(r"^[0-9a-f:]{17}$", mac):
            parts = mac.split(":")
            mac = ":".join(parts[:3] + ["**", "**", "**"])
        else:
            mac = ""
        out.append({"ip": f[0], "dev": f[5], "mac": mac,
                    "state": f[2].upper()})
    return out


def default_gateway(text):
    """解析 `ip route show default` 或 /proc/net/route，返回网关 IP。"""
    text = "\n".join(_lines(text))
    m = re.search(r"default via (\d+\.\d+\.\d+\.\d+)", text or "")
    if m:
        return m.group(1)
    for line in _lines(text):
        f = line.split()
        if len(f) >= 3 and f[1] == "00000000":
            try:
                raw = bytes.fromhex(f[2])
                return str(ipaddress.IPv4Address(raw[::-1]))
            except Exception:
                continue
    return None


def tcp_latency(host, port=443, attempts=5, timeout=3.0):
    """标准库 socket 测 TCP 连接延迟。返回 {samples_ms, median_ms, jitter_ms, ok}。"""
    samples = []
    for _ in range(attempts):
        t0 = time.monotonic()
        try:
            with socket.create_connection((host, port), timeout=timeout):
                samples.append((time.monotonic() - t0) * 1000)
        except Exception:
            pass
        time.sleep(0.1)
    if not samples:
        return {"samples_ms": [], "median_ms": None, "jitter_ms": None, "ok": False}
    med = statistics.median(samples)
    jit = (max(samples) - min(samples)) / 2 if len(samples) > 1 else 0.0
    return {"samples_ms": [round(s, 1) for s in samples],
            "median_ms": round(med, 1), "jitter_ms": round(jit, 1), "ok": True}


def dns_timing(name, attempts=3, timeout=3.0):
    """getaddrinfo 计时（本机解析器）。返回 {median_ms, ok}。"""
    samples = []
    for _ in range(attempts):
        t0 = time.monotonic()
        try:
            socket.getaddrinfo(name, 443, proto=socket.IPPROTO_TCP)
            samples.append((time.monotonic() - t0) * 1000)
        except Exception:
            pass
    if not samples:
        return {"median_ms": None, "ok": False}
    return {"median_ms": round(statistics.median(samples), 1), "ok": True}


# ---- 测速 ----

def _http_range_probe(url, timeout=8):
    """探活：Range 取 1KB，要求 206 + Content-Range。返回 (ok, total_bytes)。"""
    req = urllib.request.Request(url, headers={"Range": "bytes=0-1023"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if r.status not in (200, 206):
                return False, None
            total = None
            cr = r.headers.get("Content-Range", "")
            m = re.search(r"/(\d+)", cr)
            if m:
                total = int(m.group(1))
            elif r.headers.get("Content-Length"):
                total = int(r.headers["Content-Length"])
            return True, total
    except Exception:
        return False, None


def _download_range(url, start, end, samples, stop, timeout=30):
    """下载一个 Range 片段，每 250ms 记一个吞吐样本（bytes, dt）。丢弃数据不写盘。"""
    req = urllib.request.Request(
        url, headers={"Range": "bytes=%d-%d" % (start, end)})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if r.status not in (200, 206):
                return 0
            got = 0
            last_t = time.monotonic()
            last_b = 0
            while not stop.is_set():
                chunk = r.read(256 * 1024)
                if not chunk:
                    break
                got += len(chunk)
                now = time.monotonic()
                if now - last_t >= 0.25:
                    samples.append((got - last_b, now - last_t))
                    last_t, last_b = now, got
                if got >= end - start + 1:
                    break
            return got
    except Exception:
        return got if "got" in dir() else 0


def _rate_stats(samples, warmup_s=1.0):
    """样本是 [(bytes, dt)]。丢弃前 warmup_s 的预热，返回 {median, p90, avg} Mbps。"""
    if not samples:
        return {"median_mbps": None, "p90_mbps": None, "avg_mbps": None}
    # 预热按累计时间丢弃
    t_acc = 0.0
    kept = []
    for b, dt in samples:
        t_acc += dt
        if t_acc <= warmup_s:
            continue
        kept.append((b, dt))
    if not kept:
        kept = samples
    rates = sorted((b * 8 / dt / 1e6) for b, dt in kept if dt > 0)
    if not rates:
        return {"median_mbps": None, "p90_mbps": None, "avg_mbps": None}
    total_b = sum(b for b, _ in kept)
    total_t = sum(dt for _, dt in kept)
    return {"median_mbps": round(statistics.median(rates), 1),
            "p90_mbps": round(rates[int(len(rates) * 0.9)] if len(rates) > 1
                              else rates[0], 1),
            "avg_mbps": round(total_b * 8 / total_t / 1e6, 1) if total_t else None}


def speed_test_down(endpoint="domestic", budget_s=30.0):
    """下行测速。自适应：2MB 探测估速 → 按档选流数与总量；双上限（流量/时长）。

    endpoint: "domestic"（国内镜像站，多端点取第一个探活成功的）或 "intl"
    （Cloudflare，国际出口参考，小量）。
    返回 {ok, endpoint, server, median_mbps, p90_mbps, avg_mbps, bytes, seconds, note}。
    """
    t_start = time.monotonic()
    stop = threading.Event()

    if endpoint == "intl":
        url = SPEED_INTL_DOWN + "?bytes=25000000"
        name = "Cloudflare（国际出口参考）"
        total_cap = 25 * 1024 * 1024
        ok, _ = _http_range_probe(url, timeout=8)
        if not ok:
            return {"ok": False, "endpoint": endpoint, "server": name,
                    "error": "Cloudflare 测速端点不可达（可能被云机房/代理拦截）"}
        return _speed_run(url, name, total_cap, budget_s, t_start, stop,
                          endpoint)
    # 国内：按列表探活
    chosen = None
    for name, url in SPEED_DOMESTIC:
        ok, total = _http_range_probe(url, timeout=8)
        if ok and (total is None or total > 100 * 1024 * 1024):
            chosen = (name, url)
            break
    if not chosen:
        return {"ok": False, "endpoint": endpoint, "server": None,
                "error": "国内测速端点均不可达（镜像站 URL 可能已变更）"}
    name, url = chosen
    # 8MB 探测估速：按墙钟计时（0.5 秒采样粒度下 2MB 探测产生 0 个样本，
    # 估速恒为 0、永远落最低档）。估速只用于分档，慢启动会低估，宁可高估一档。
    t0 = time.monotonic()
    got = _download_range(url, 0, 8 * 1024 * 1024 - 1, [], stop,
                          timeout=15)
    dt = time.monotonic() - t0
    if got < 1024 * 1024:
        return {"ok": False, "endpoint": endpoint, "server": name,
                "error": "探测下载失败（仅拿到 %d 字节）" % got}
    r = got * 8 / dt / 1e6 if dt > 0 else 0
    if r < 50:
        streams, total = 1, 20 * 1024 * 1024
    elif r < 300:
        streams, total = 2, 50 * 1024 * 1024
    else:
        streams, total = 4, 100 * 1024 * 1024
    return _speed_run(url, name, total, budget_s, t_start, stop, endpoint,
                      streams=streams, est_mbps=r)


def _speed_run(url, name, total_cap, budget_s, t_start, stop, endpoint,
               streams=1, est_mbps=None):
    """多流并行下载 Range 片段。"""
    samples = []
    samples_lock = threading.Lock()
    per = total_cap // streams
    results = {}

    def worker(i):
        s = []
        start = i * per
        end = min(start + per - 1, total_cap - 1)
        got = _download_range(url, start, end, s, stop, timeout=budget_s)
        with samples_lock:
            samples.extend(s)
        results[i] = got

    threads = [threading.Thread(target=worker, args=(i,), daemon=True)
               for i in range(streams)]
    for th in threads:
        th.start()
    deadline = t_start + budget_s
    for th in threads:
        th.join(timeout=max(0.0, deadline - time.monotonic()))
    stop.set()
    for th in threads:
        th.join(timeout=2)
    got_total = sum(results.values())
    seconds = time.monotonic() - t_start
    stats = _rate_stats(samples, warmup_s=1.0)
    if got_total < 1024 * 1024 or stats["median_mbps"] is None:
        return {"ok": False, "endpoint": endpoint, "server": name,
                "error": "测速下载失败（仅拿到 %d 字节）" % got_total}
    return {"ok": True, "endpoint": endpoint, "server": name,
            "median_mbps": stats["median_mbps"],
            "p90_mbps": stats["p90_mbps"],
            "avg_mbps": stats["avg_mbps"],
            "bytes": got_total, "seconds": round(seconds, 1),
            "streams": streams,
            "note": "国内带宽参考；CPU 弱时测到的是 CPU 而非线路"}


def speed_test_up(budget_s=20.0):
    """上行测速（仅 Cloudflare，5MB，默认关）。返回与下行同结构。"""
    t_start = time.monotonic()
    stop = threading.Event()
    chunk = os.urandom(1024 * 1024)
    total = 5 * 1024 * 1024
    samples = []
    got = 0

    class _Reader:
        def __init__(self):
            self.sent = 0
            self.last_t = time.monotonic()
            self.last_b = 0

        def read(self, n=-1):
            if stop.is_set() or self.sent >= total:
                return b""
            n = min(n if n > 0 else 1024 * 1024, total - self.sent,
                    1024 * 1024)
            self.sent += n
            now = time.monotonic()
            if now - self.last_t >= 0.5:
                samples.append((self.sent - self.last_b, now - self.last_t))
                self.last_t, self.last_b = now, self.sent
            return chunk[:n]

    req = urllib.request.Request(
        SPEED_INTL_UP, data=_Reader(), method="POST",
        headers={"Content-Type": "application/octet-stream",
                 "Content-Length": str(total)})
    try:
        with urllib.request.urlopen(req, timeout=budget_s) as r:
            r.read(1024)
            got = total
    except Exception as e:  # noqa
        return {"ok": False, "endpoint": "intl", "server": "Cloudflare（国际出口参考）",
                "error": "上行测速失败：%s" % sanitize(str(e), 100)}
    seconds = time.monotonic() - t_start
    stats = _rate_stats(samples, warmup_s=1.0)
    if stats["median_mbps"] is None:
        return {"ok": False, "endpoint": "intl",
                "server": "Cloudflare（国际出口参考）",
                "error": "上行测速无有效样本"}
    return {"ok": True, "endpoint": "intl",
            "server": "Cloudflare（国际出口参考）",
            "median_mbps": stats["median_mbps"],
            "p90_mbps": stats["p90_mbps"],
            "avg_mbps": stats["avg_mbps"],
            "bytes": got, "seconds": round(seconds, 1), "streams": 1,
            "note": "上行默认关闭；仅作参考"}
