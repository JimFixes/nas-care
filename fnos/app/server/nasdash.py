#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NAS Care — 轻量级 NAS 状态监控与备份健康检查
================================================
Fork 自 jhonlinus/nas-dash（MIT），中文增强版。

零第三方依赖，只读 /proc、df、smartctl、docker ps；另有备份健康
模块：备份任务登记 + 心跳上报 + 超时标红 + 恢复演练提醒。

两种运行模式:
  local : 直接在 NAS 上跑（读本机 /proc）
  ssh   : 在任意机器上跑，用 ssh（或任何远程执行器）到 NAS 取数据

用法:
  python3 nasdash.py --mode local --port 8066
  python3 nasdash.py --mode ssh --remote 'ssh -o BatchMode=yes root@nas.local {cmd}' --port 8066

安全要点（v0.1）：
  - 默认监听局域网 + 强制密码/Token，不给密码不启动
    （没给 --auth 时首次启动生成随机 Token，打印一次并存 data/ 目录）
  - 只监控、不控制：没有任何启停容器、删文件、改配置的接口
  - 不收集用户数据、不遥测；告警只发到用户自己配的 Webhook/邮箱
"""

import argparse
import base64
import copy
import hmac
import ipaddress
import json
import os
import pwd
import re
import secrets
import shlex
import socket
import socketserver
import subprocess
import sys
import threading
import time
from collections import deque
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import alerts
import backup
from adapters.linux import (CG_SHELL_SCRIPT, IO_SCRIPT, PHYS_IF,
                            SAMPLE_SCRIPT, SMART_SCRIPT)

VERSION = "0.1.0"
PRODUCT = "NAS Care"

HERE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("NASCARE_DATA") or os.environ.get("NASDASH_DATA")
             or (HERE / "data"))
DATA.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------- 采集脚本
# 脚本常量已移到 adapters/linux.py（分层：平台差异进 adapters，
# nasdash.py 只留平台中立的解析与 HTTP）。SMART 设备不再写死，
# 由脚本内 lsblk 实时枚举。


# ---------------------------------------------------------------- 执行器

class Runner:
    """local 在本机执行采集脚本；ssh 把脚本交给 --remote 指定的远程执行器。

    采集脚本整段 base64 后再走远程，避免多行文本被引号/转义规则拆坏。
    """

    def __init__(self, mode, remote=None):
        self.mode = mode
        self.remote = (remote or "").strip()

    def remote_argv(self, cmd):
        """把 --remote 模板展开成 argv。模板用 {cmd} 占位，没占位就追加到末尾。

        只要能非交互执行命令的东西都能接（请用密钥登录，不要用
        sshpass 明文密码——密码会进命令行历史与进程列表）：
          ssh -o BatchMode=yes root@nas {cmd}
          docker exec nas-dash {cmd}
          python3 jssh.py exec mynas {cmd}      # JumpServer 之类的跳板机脚本
        """
        parts = shlex.split(self.remote)
        if not parts:
            raise SystemExit(
                "ssh 模式需要 --remote，例如：--remote 'ssh root@nas.local {cmd}'"
            )
        if any("{cmd}" in p for p in parts):
            return [p.replace("{cmd}", cmd) for p in parts]
        return parts + [cmd]

    def run(self, script):
        if self.mode == "local":
            r = subprocess.run(
                ["bash", "-c", script], capture_output=True, text=True,
                errors="replace", timeout=120,
            )
            return r.stdout + ("\n" + r.stderr if r.stderr.strip() else "")
        b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
        cmd = "echo %s | base64 -d | bash" % b64
        try:
            argv = self.remote_argv(cmd)
        except SystemExit as e:
            return "ERROR: %s" % e
        r = subprocess.run(
            argv, capture_output=True, text=True, errors="replace", timeout=180,
        )
        out = r.stdout or ""
        if not out.strip() and r.stderr:
            out = r.stderr
        return out


def split_sections(text):
    """把 @@XXX 分段输出切成 dict"""
    sec, cur = {}, None
    for line in text.splitlines():
        if line.startswith("@@") and line[2:].strip().isalnum():
            name = line[2:].strip().upper()
            if name == "END":
                cur = None
                continue
            cur = sec.setdefault(name, [])
            continue
        if cur is not None:
            cur.append(line)
    return sec


# ---------------------------------------------------------------- 解析

def parse_cpu(sec):
    """返回 (总使用率%, [每核%], 各字段累计值供下次对比)"""
    def row(parts):
        v = [int(x) for x in parts[1:9]]
        idle = v[3] + v[4]
        return v, sum(v), idle

    c1, c2 = sec.get("CPU1", []), sec.get("CPU2", [])
    if not c1 or not c2:
        return None, [], {}
    total_pct, per_core = None, []
    m1, m2 = {}, {}
    for line in c1:
        f = line.split()
        if f:
            m1[f[0]] = f[1:]
    for line in c2:
        f = line.split()
        if f:
            m2[f[0]] = f[1:]
    for key in m2:
        if key not in m1:
            continue
        a = [int(x) for x in m1[key][:8]]
        b = [int(x) for x in m2[key][:8]]
        ta, tb = sum(a), sum(b)
        dt = tb - ta
        di = (b[3] + b[4]) - (a[3] + a[4])
        pct = 0.0 if dt <= 0 else max(0.0, min(100.0, (1 - di / dt) * 100))
        if key == "cpu":
            total_pct = round(pct, 1)
        elif key.startswith("cpu"):
            per_core.append(round(pct, 1))
    snap = {}
    for key in m2:
        snap[key] = [int(x) for x in m2[key][:8]]
    return total_pct, per_core, snap


def parse_net(sec, elapsed=1.0):
    def grab(lines):
        d = {}
        for line in lines:
            if ":" not in line:
                continue
            iface, rest = line.split(":", 1)
            iface = iface.strip()
            if not PHYS_IF.match(iface):
                continue
            f = rest.split()
            if len(f) < 9:
                continue
            d[iface] = {"rx": int(f[0]), "tx": int(f[8])}
        return d

    n1, n2 = grab(sec.get("NET1", [])), grab(sec.get("NET2", []))
    span = elapsed if elapsed and elapsed > 0 else 1.0
    per_if, total = [], {"rx": 0.0, "tx": 0.0}
    for iface, v2 in n2.items():
        v1 = n1.get(iface)
        if not v1:
            continue
        rx = max(0.0, (v2["rx"] - v1["rx"]) / span)
        tx = max(0.0, (v2["tx"] - v1["tx"]) / span)
        per_if.append({"if": iface, "rx": rx, "tx": tx,
                       "rx_total": v2["rx"], "tx_total": v2["tx"]})
        total["rx"] += rx
        total["tx"] += tx
    per_if.sort(key=lambda x: x["rx"] + x["tx"], reverse=True)
    return {"ifaces": per_if, "rx": total["rx"], "tx": total["tx"]}


def parse_mem(sec):
    kv = {}
    for line in sec.get("MEM", []):
        m = re.match(r"^(\w+):\s+(\d+)", line)
        if m:
            kv[m.group(1)] = int(m.group(2))
    total = kv.get("MemTotal", 0)
    avail = kv.get("MemAvailable", kv.get("MemFree", 0))
    used = max(0, total - avail)
    st, sf = kv.get("SwapTotal", 0), kv.get("SwapFree", 0)
    return {
        "total_kb": total, "used_kb": used, "avail_kb": avail,
        "cached_kb": kv.get("Cached", 0) + kv.get("SReclaimable", 0),
        "used_pct": round(used / total * 100, 1) if total else 0,
        "swap_total_kb": st, "swap_used_kb": max(0, st - sf),
        "swap_pct": round((st - sf) / st * 100, 1) if st else 0,
    }


SKIP_MOUNT = ("/boot", "/run", "/dev", "/sys", "/snap", "/var/lib/docker",
              "/vol1/docker", "/var/lib/kubelet", "/var/lib/containerd")


def parse_df(sec):
    vols = []
    seen = set()
    for line in sec.get("DF", []):
        f = line.split()
        if len(f) < 6 or not f[1].isdigit():
            continue
        dev, size_kb, used_kb, avail_kb, pct, mnt = f[0], int(f[1]), int(f[2]), int(f[3]), f[4], f[5]
        if mnt in seen or size_kb <= 0:
            continue
        if any(mnt == s or mnt.startswith(s + "/") for s in SKIP_MOUNT):
            continue
        if size_kb > 50 * 1024 * 1024 * 1024:  # 跳过 16E 之类的虚拟挂载
            continue
        seen.add(mnt)
        label = mnt
        kind = "internal"
        if mnt.startswith("/vol00/") or mnt.startswith("/mnt/") or mnt.startswith("/media/"):
            kind = "external"
            label = mnt.rstrip("/").split("/")[-1]
        elif mnt == "/":
            label = "系统盘"
        elif re.match(r"^/vol\d+$", mnt):
            label = mnt.replace("/vol", "存储卷 ")
        elif mnt == "/fs":
            label = "主存储池"
        vols.append({
            "mount": mnt, "dev": dev, "label": label, "kind": kind,
            "size": size_kb * 1024, "used": used_kb * 1024, "avail": avail_kb * 1024,
            "pct": float(pct.rstrip("%").replace("-", "0") or 0),
        })
    vols.sort(key=lambda v: (v["kind"] != "internal", v["mount"]))
    return vols


def parse_raid(sec):
    out, cur = [], None
    for line in sec.get("RAID", []):
        m = re.match(r"^(md\d+)\s*:\s*(\w+)\s+(\w+)\s+(.*)$", line)
        if m:
            cur = {"dev": m.group(1), "active": m.group(2) == "active",
                   "level": m.group(3), "detail": m.group(4).strip(), "members": []}
            out.append(cur)
            continue
        if cur and line.startswith(" "):
            cur["members"].append(line.strip())
    for r in out:
        blob = " ".join(r["members"])
        mm = re.search(r"\[(\d+)/(\d+)\]", blob)
        r["total"] = int(mm.group(1)) if mm else 0
        r["ok"] = int(mm.group(2)) if mm else 0
        r["degraded"] = "[U_]" in blob or "[_U]" in blob or (r["total"] and r["ok"] < r["total"])
    return out


def parse_temp(sec):
    """解析 sensors 输出，返回 {标签: 温度}"""
    res, adapter, sub = {}, None, None
    for line in sec.get("TEMP", []):
        if not line.strip():
            continue
        if not line.startswith(" ") and line.rstrip().endswith(":") is False and ":" not in line:
            adapter = line.strip()
            continue
        if "Adapter:" in line:
            continue
        m = re.match(r"^(\S[^:]*):\s*\+?([\d.]+)\s*(?:°C|C)", line)
        if not m:
            continue
        name, val = m.group(1).strip(), float(m.group(2))
        low = (adapter or "").lower()
        if name.startswith("Package"):
            res["cpu"] = val
        elif "nvme" in low and name in ("Composite", "Sensor 1"):
            res.setdefault("nvme", val)
        elif "drivetemp" in low:
            res.setdefault("hdd", val)
        elif "pch" in low:
            res.setdefault("pch", val)
        elif "i915" in low:
            res.setdefault("gpu", val)
        elif name == "temp1":
            res.setdefault("hdd", val)
        elif name.startswith("Core"):
            res.setdefault("cores", [])
            if isinstance(res.get("cores"), list):
                res["cores"].append(val)
    return res


def parse_disklist(sec):
    disks = []
    for line in sec.get("DISK", [])[1:]:
        f = line.split()
        if len(f) < 4:
            continue
        name = f[0]
        typ = f[-1]
        rota = f[-2]
        size = f[-3]
        model = " ".join(f[1:-3]).strip() or name
        disks.append({"dev": "/dev/" + name, "model": model,
                      "size": size, "ssd": rota == "0", "type": typ})
    return disks


def parse_docker(sec):
    rows = []
    for line in sec.get("DOCKER", []):
        if not line.strip():
            continue
        if "\t" in line:
            f = [x.strip() for x in line.split("\t")]
        elif "\\t" in line:
            f = [x.strip() for x in line.split("\\t")]
        else:
            f = re.split(r"\s{2,}", line.strip())
        if len(f) < 3 or not f[1]:
            continue
        cid, name, status = f[0], f[1], f[2]
        image = f[3] if len(f) > 3 else ""
        rows.append({
            "id": cid, "name": name, "status": status, "image": image,
            "up": status.lower().startswith("up"),
            "healthy": "healthy" in status.lower(),
        })
    rows.sort(key=lambda x: (not x["up"], x["name"].lower()))
    return rows


# ---------------------------------------------------------------- 容器资源（直读 cgroup）

CG_DIRS = ("/sys/fs/cgroup/system.slice", "/sys/fs/cgroup/docker")


def _cg_vals(cpu_txt, mem_txt, stat_txt):
    cpu = 0
    m = re.search(r"^usage_usec\s+(\d+)", cpu_txt or "", re.M)
    if m:
        cpu = int(m.group(1))
    try:
        mem = int((mem_txt or "0").strip() or 0)
    except ValueError:
        mem = 0
    inact = 0
    m = re.search(r"^inactive_file\s+(\d+)", stat_txt or "", re.M)
    if m:
        inact = int(m.group(1))
    return {"cpu_usec": cpu, "mem": max(0, mem - inact)}


def read_cgroups(sec):
    """容器 cgroup 用量：优先用采集脚本的结果，local 模式直接读 /sys（零子进程）"""
    out = {}
    for line in sec.get("CGROUP", []) or []:
        f = line.strip().split()
        if len(f) < 5 or f[0] != "CG":
            continue
        try:
            mem = max(0, int(f[3]) - int(f[4]))
            out[f[1]] = {"cpu_usec": int(f[2]), "mem": mem}
        except ValueError:
            continue
    if out:
        return out
    if os.geteuid() != 0:
        return out
    for d in CG_DIRS:
        if not os.path.isdir(d):
            continue
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for name in names:
            cid = name[7:] if name.startswith("docker-") else name
            if cid.endswith(".scope"):
                cid = cid[:-6]
            if len(cid) < 12:
                continue
            base = os.path.join(d, name)
            try:
                with open(os.path.join(base, "cpu.stat")) as fh:
                    cpu_txt = fh.read()
            except OSError:
                continue
            try:
                with open(os.path.join(base, "memory.current")) as fh:
                    mem_txt = fh.read()
            except OSError:
                mem_txt = "0"
            try:
                with open(os.path.join(base, "memory.stat")) as fh:
                    stat_txt = fh.read()
            except OSError:
                stat_txt = ""
            out[cid] = _cg_vals(cpu_txt, mem_txt, stat_txt)
    return out


def attach_container_stats(rows, cg, prev_cg, elapsed):
    """把 cgroup 增量换算成每容器 CPU% 与内存字节，挂到容器列表上"""
    span = elapsed if elapsed and elapsed > 0 else 0
    for c in rows:
        cid = c.get("id") or ""
        key = None
        if cid in cg:
            key = cid
        else:
            for k in cg:
                if cid and (cid.startswith(k) or k.startswith(cid)):
                    key = k
                    break
        if not key:
            continue
        cur = cg[key]
        c["mem"] = cur["mem"]
        prev = (prev_cg or {}).get(key)
        if prev and span > 0:
            d_us = cur["cpu_usec"] - prev["cpu_usec"]
            if d_us >= 0:
                c["cpu"] = round(min(999.0, d_us / (span * 1e6) * 100), 1)
        c["_cg"] = key
    return rows


def strip_internal(rows):
    for c in rows:
        c.pop("_cg", None)
        c.pop("id", None)
    return rows


# ---------------------------------------------------------------- SMART

def _att(attrs, aid):
    r = attrs.get(aid)
    if not r:
        return None
    raw = r["raw"]
    m = re.match(r"^(\d+)", raw)
    return int(m.group(1)) if m else None


def parse_smart(text):
    blocks = re.split(r"^--DEV\s+", text, flags=re.M)
    out = []
    for b in blocks:
        if not b.strip():
            continue
        lines = b.splitlines()
        dev = lines[0].strip()
        if not dev.startswith("/dev/"):
            continue
        body = "\n".join(lines[1:])
        if "START OF INFORMATION SECTION" not in body and "START OF SMART DATA SECTION" not in body:
            out.append({"dev": dev, "ok": False, "error": "无 SMART 响应"})
            continue
        d = {"dev": dev, "ok": True}
        m = re.search(r"Device Model:\s+(.+)", body) or re.search(r"Model Number:\s+(.+)", body)
        d["model"] = m.group(1).strip() if m else dev
        m = re.search(r"Model Family:\s+(.+)", body)
        d["family"] = m.group(1).strip() if m else ""
        m = re.search(r"Serial Number:\s+(.+)", body)
        d["serial"] = m.group(1).strip() if m else ""
        m = re.search(r"User Capacity:\s+([\d,]+) bytes(?:\s+\[([^\]]+)\])?", body)
        if m:
            d["bytes"] = int(m.group(1).replace(",", ""))
            d["capacity"] = m.group(2) or ""
        else:
            m = re.search(r"Total NVM Capacity:\s+([\d,]+) bytes(?:\s+\[([^\]]+)\])?", body)
            if m:
                d["bytes"] = int(m.group(1).replace(",", ""))
                d["capacity"] = m.group(2) or ""
        m = re.search(r"Rotation Rate:\s+(\d+\s*rpm)", body)
        d["rpm"] = m.group(1) if m else ""
        m = re.search(r"SMART overall-health self-assessment test result:\s+(\w+)", body)
        d["health"] = m.group(1) if m else "UNKNOWN"
        nvme = "SMART/Health Information" in body
        d["nvme"] = nvme
        attrs = {}
        for line in body.splitlines():
            m = re.match(r"^\s*(\d+)\s+(\S+)\s+0x[0-9a-f]+\s+(\d+)\s+(\d+)\s+(\d+)\s+(\S+)\s+(\S+)\s+(\S|-)\s+(.+)$", line)
            if m:
                attrs[int(m.group(1))] = {"name": m.group(2), "value": int(m.group(3)),
                                          "worst": int(m.group(4)), "thresh": int(m.group(5)),
                                          "raw": m.group(9).strip()}
        if nvme:
            m = re.search(r"Temperature:\s+(\d+)\s+Celsius", body)
            d["temp"] = int(m.group(1)) if m else None
            m = re.search(r"Available Spare:\s+(\d+)%", body)
            d["spare"] = int(m.group(1)) if m else None
            m = re.search(r"Percentage Used:\s+(\d+)%", body)
            d["used_pct"] = int(m.group(1)) if m else None
            m = re.search(r"Power On Hours:\s+([\d,]+)", body)
            d["hours"] = int(m.group(1).replace(",", "")) if m else None
            m = re.search(r"Data Units Written:\s+([\d,]+)", body)
            d["written_tb"] = round(int(m.group(1).replace(",", "")) * 512000 / 1e12, 1) if m else None
            m = re.search(r"Critical Warning:\s+0x([0-9a-f]+)", body)
            d["crit_warn"] = int(m.group(1), 16) if m else 0
            d["realloc"] = None
            d["pending"] = None
            d["uncorr"] = None
            d["crc"] = None
        else:
            d["realloc"] = _att(attrs, 5)
            d["pending"] = _att(attrs, 197)
            d["uncorr"] = _att(attrs, 198)
            d["crc"] = _att(attrs, 199)
            d["hours"] = _att(attrs, 9)
            d["temp"] = _att(attrs, 194) or _att(attrs, 190)
            d["load_cycles"] = _att(attrs, 193)
        # 风险评级
        risk, notes = 0, []
        if d.get("health") not in ("PASSED", "OK", None):
            risk = 3
            notes.append("SMART 自检未通过")
        if d.get("crit_warn"):
            risk = 3
            notes.append("NVMe 临界告警 0x%02x" % d["crit_warn"])
        if d.get("pending"):
            risk = 3
            notes.append("%d 个待映射扇区" % d["pending"])
        if d.get("uncorr"):
            risk = 3
            notes.append("%d 个不可修复扇区" % d["uncorr"])
        if d.get("realloc"):
            if d["realloc"] >= 50:
                risk = max(risk, 3)
                notes.append("已重分配 %d 个扇区" % d["realloc"])
            else:
                risk = max(risk, 2)
                notes.append("%d 个扇区已重分配" % d["realloc"])
        if d.get("crc"):
            risk = max(risk, 2)
            notes.append("CRC 错误 %d 次（查线材/接口）" % d["crc"])
        if d.get("temp") and d["temp"] >= 55:
            risk = max(risk, 2 if d["temp"] < 60 else 3)
            notes.append("温度 %d°C 偏高" % d["temp"])
        if d.get("used_pct") and d["used_pct"] >= 80:
            risk = max(risk, 2)
            notes.append("寿命已消耗 %d%%" % d["used_pct"])
        d["risk"] = risk
        d["notes"] = notes
        out.append(d)
    return out


# ---------------------------------------------------------------- 快照组装

def build_snapshot(runner, smart_cache):
    raw = runner.run(SAMPLE_SCRIPT)
    sec = split_sections(raw)
    if getattr(runner, "mode", "local") == "ssh":
        # 远端读不到 /sys，额外让 shell 采一次容器 cgroup
        sec.update(split_sections(runner.run(CG_SHELL_SCRIPT)))
    if not sec.get("HOST"):
        raise RuntimeError("采不到数据：\n" + raw[-500:])

    host = sec["HOST"]
    name = host[0].strip() if len(host) > 0 and host[0].strip() else "NAS"
    kernel = host[1].strip() if len(host) > 1 else ""
    up_s = float(host[2].split()[0]) if len(host) > 2 and host[2].split() else 0
    load = [float(x) for x in host[3].split()[:3]] if len(host) > 3 else [0, 0, 0]
    cores_n = int(host[4]) if len(host) > 4 and host[4].strip().isdigit() else (os.cpu_count() or 1)

    # ---- CPU / 网络：用上一轮采样做增量，省掉脚本里的 sleep 1 ----
    prev = STATE.get("prev_io") or {}
    now = time.time()
    span = (now - prev["ts"]) if prev.get("ts") else 0
    cpu_lines = sec.get("CPU", [])
    net_lines = sec.get("NET", [])
    if not prev.get("cpu"):
        # 首次运行没有基准，短睡 0.6 秒补一次
        time.sleep(0.6)
        io = split_sections(runner.run(IO_SCRIPT))
        prev = {"cpu": io.get("CPU", []), "net": io.get("NET", []), "ts": now}
        span = 0.6
    sec_io = dict(sec)
    sec_io["CPU1"] = prev.get("cpu", [])
    sec_io["CPU2"] = cpu_lines
    sec_io["NET1"] = prev.get("net", [])
    sec_io["NET2"] = net_lines

    cpu_pct, per_core, _ = parse_cpu(sec_io)
    net = parse_net(sec_io, span)
    mem = parse_mem(sec)
    vols = parse_df(sec)
    raid = parse_raid(sec)
    temps = parse_temp(sec)
    disks = parse_disklist(sec)
    docker = parse_docker(sec)

    # ---- 容器 CPU/内存：cgroup 直读（毫秒级），与 docker ps 列表解耦 ----
    cg = read_cgroups(sec)
    attach_container_stats(docker, cg, STATE.get("prev_cg"), span)
    STATE["prev_cg"] = cg
    STATE["prev_io"] = {"cpu": cpu_lines, "net": net_lines, "ts": now}
    docker_meta = {"cgroup_ok": bool(cg), "cg_total": len(cg)}

    # ssd 映射到 SMART 结果
    ssd_map = {d["dev"]: d["ssd"] for d in disks}
    smart = []
    if smart_cache.get("data"):
        smart = copy.deepcopy(smart_cache["data"])
        for s in smart:
            if "model" in s and not s.get("rpm") and s["dev"] in ssd_map and ssd_map[s["dev"]]:
                s["rpm"] = "SSD"

    total_sz = sum(v["size"] for v in vols)
    used_sz = sum(v["used"] for v in vols)

    warnings = []
    if mem["swap_pct"] >= 90 and mem["swap_total_kb"]:
        warnings.append({"level": "danger", "title": "交换分区几乎用尽",
                         "text": "swap 已用 %s / %s（%.0f%%），物理内存长期吃紧，建议查内存占用 top 或加内存。"
                                 % (gb(mem["swap_used_kb"] * 1024), gb(mem["swap_total_kb"] * 1024), mem["swap_pct"]),
                         "detail": "发生了什么：物理内存不够用了，系统在用硬盘当内存。影响：速度变慢，严重时应用会被杀掉。怎么查：看容器明细里哪个容器吃内存最多，停掉或限流它；长期吃紧就加内存。"})
    elif mem["swap_pct"] >= 60 and mem["swap_total_kb"]:
        warnings.append({"level": "warn", "title": "交换分区使用偏高",
                         "text": "swap 已用 %.0f%%。" % mem["swap_pct"],
                         "detail": "发生了什么：内存开始吃紧，系统已动用一部分交换分区。影响：暂时不严重，但再涨会变慢。怎么查：看容器明细的内存一列，找出占用最大的容器。"})
    if mem["used_pct"] >= 90:
        warnings.append({"level": "danger", "title": "内存占用过高",
                         "text": "物理内存已用 %.0f%%。" % mem["used_pct"],
                         "detail": "发生了什么：物理内存快用完了。影响：新起的应用可能起不来，系统可能杀进程。怎么查：看容器明细里哪个容器占内存最多，先停掉不重要的，再考虑加内存。"})
    for v in vols:
        if v["pct"] >= 92:
            warnings.append({"level": "danger", "title": "存储空间告急 · %s" % v["label"],
                             "text": "%s 已用 %.0f%%，剩余 %s。" % (v["mount"], v["pct"], gb(v["avail"])),
                             "detail": "发生了什么：这个卷快满了。影响：写不进新数据，备份会失败，严重时应用起不来。怎么查：先清旧快照、旧备份、下载缓存；再看备份健康里哪些备份目标占地方最大；还不够就扩容。"})
        elif v["pct"] >= 85:
            warnings.append({"level": "warn", "title": "存储空间偏高 · %s" % v["label"],
                             "text": "%s 已用 %.0f%%。" % (v["mount"], v["pct"]),
                             "detail": "发生了什么：这个卷用量过 85%。影响：暂时能用，但要提前规划。怎么查：看看是大文件、旧备份还是容器镜像占地方，提前清一波，别等到 92% 再处理。"})
    for s in smart:
        if s.get("risk", 0) >= 3:
            warnings.append({"level": "danger", "title": "硬盘风险 · %s" % s.get("model", s["dev"]),
                             "text": "；".join(s.get("notes") or ["SMART 异常"]) + "。建议尽快备份并准备换盘。",
                             "detail": "发生了什么：SMART 指标已到危险线（自检未通过/待映射扇区/不可修复扇区等）。影响：这块盘随时可能坏，数据有丢失风险。怎么查：先确认备份是最新的、能恢复（看备份健康模块），再准备换盘；换盘前别做大写入。"})
        elif s.get("risk", 0) == 2:
            warnings.append({"level": "warn", "title": "硬盘注意 · %s" % s.get("model", s["dev"]),
                             "text": "；".join(s.get("notes") or []),
                             "detail": "发生了什么：SMART 有轻微异常（重分配扇区、温度偏高、寿命消耗等）。影响：短期能用，但要盯着。怎么查：记下这块盘，定期复查 SMART；备份策略里把它标成高风险。"})
    for r in raid:
        if r.get("degraded") or not r.get("active"):
            warnings.append({"level": "danger", "title": "阵列降级 · %s" % r["dev"],
                             "text": "%s 状态异常：%s" % (r["dev"], r["detail"]),
                             "detail": "发生了什么：阵列有盘掉线或不同步，冗余已失效。影响：再坏一块盘数据就没了。怎么查：先确认是哪块盘掉线，再备份、再重建；别直接拔盘。"})
    if load[0] > cores_n * 1.5:
        warnings.append({"level": "warn", "title": "负载偏高",
                         "text": "1 分钟负载 %.2f，共 %d 核。" % (load[0], cores_n),
                         "detail": "发生了什么：CPU 排队任务太多。影响：操作变卡，定时任务可能延迟。怎么查：看 CPU 明细里哪个进程/容器在跑满，再决定限流还是等它跑完。"})
    t = temps.get("cpu")
    if t and t >= 85:
        warnings.append({"level": "danger", "title": "CPU 温度过高", "text": "CPU 封装温度 %.0f°C。" % t,
                         "detail": "发生了什么：CPU 温度已到 85°C 以上。影响：会降频，长期高温伤硬件。怎么查：检查风扇转不转、出风口堵没堵、硅脂是不是干了；先清灰再看。"})
    elif t and t >= 78:
        warnings.append({"level": "warn", "title": "CPU 温度偏高", "text": "CPU 封装温度 %.0f°C。" % t,
                         "detail": "发生了什么：CPU 温度偏高。影响：暂时不危险，但夏天或高负载下可能继续涨。怎么查：看看是不是某个容器在持续跑满 CPU，再检查散热。"})
    if CFG.get("redact"):
        for d in smart:
            if d.get("serial"):
                d["serial"] = ""
        for c in docker:
            c["image"] = ""
    strip_internal(docker)

    order = {"danger": 0, "warn": 1, "info": 2}
    warnings.sort(key=lambda w: order.get(w["level"], 3))

    return {
        "ts": int(time.time()),
        "host": {"name": name, "kernel": kernel, "uptime": up_s,
                 "load": load, "cores": cores_n},
        "cpu": {"pct": cpu_pct, "per_core": per_core, "temp": temps.get("cpu"),
                "pch": temps.get("pch")},
        "mem": mem,
        "net": net,
        "vols": vols,
        "storage_total": {"size": total_sz, "used": used_sz,
                          "pct": round(used_sz / total_sz * 100, 1) if total_sz else 0},
        "raid": raid,
        "temps": temps,
        "disks": disks,
        "smart": smart,
        "docker": {"list": docker,
                   "up": sum(1 for d in docker if d["up"]),
                   "total": len(docker),
                   "cgroup_ok": docker_meta["cgroup_ok"]},
        "warnings": warnings,
    }


def gb(b):
    s = float(b)
    for u in ("B", "KB", "MB", "GB", "TB", "PB"):
        if s < 1024 or u == "PB":
            return ("%.1f %s" % (s, u)) if u not in ("B", "KB") else ("%d %s" % (s, u))
        s /= 1024


# ---------------------------------------------------------------- 状态机

# redact 默认开：序列号与镜像名默认不返回（只在用户显式 --no-redact 时返回）。
# auth 默认强制：不给 --auth/NASCARE_AUTH 时首次启动生成随机 Token
# （打印一次并存 data/auth_token，0600），无密码不启动。
CFG = {"auth": None, "redact": True, "trust_gateway": True, "debug": False,
       "logfile": str(DATA / "requests.log"),
       "allowed_hosts": [], "csrf_token": "", "alert_cfg": {}}

STATE = {
    "snapshot": None,
    "history": deque(maxlen=8640),
    "smart_cache": {"data": None, "ts": 0},
    "last_error": None,
    "last_ok": 0,
    "polling": False,
    "poll_count": 0,
    "interval": 30,
    "mode": "local",
    "platform": "linux",
}


def sampler(runner):
    while True:
        if STATE["polling"]:
            time.sleep(1)
            continue
        STATE["polling"] = True
        t0 = time.time()
        try:
            # SMART 每 5 分钟读一次（与采样间隔解耦）
            if not STATE["smart_cache"]["data"] or time.time() - STATE["smart_cache"]["ts"] > 300:
                out = runner.run(SMART_SCRIPT)
                parsed = parse_smart(out)
                if parsed and any(p.get("ok") for p in parsed):
                    STATE["smart_cache"] = {"data": parsed, "ts": int(time.time())}
            snap = build_snapshot(runner, STATE["smart_cache"])
            if STATE["smart_cache"]["data"]:
                snap["smart_ts"] = STATE["smart_cache"]["ts"]
            snap["poll_ms"] = int((time.time() - t0) * 1000)
            STATE["snapshot"] = snap
            STATE["last_ok"] = snap["ts"]
            STATE["last_error"] = None
            STATE["poll_count"] += 1
            STATE["history"].append({
                "t": snap["ts"],
                "cpu": snap["cpu"]["pct"] or 0,
                "mem": snap["mem"]["used_pct"],
                "swap": snap["mem"]["swap_pct"],
                "rx": snap["net"]["rx"],
                "tx": snap["net"]["tx"],
                "load": snap["host"]["load"][0],
            })
            persist()
        except Exception as e:  # noqa
            STATE["last_error"] = str(e)[:800]
        finally:
            STATE["polling"] = False
        # 采样间隔 = interval - 本轮耗时（保证节奏稳定）
        spent = time.time() - t0
        time.sleep(max(3, STATE["interval"] - spent))


def persist(force=False):
    now = time.time()
    # 落盘节流：最多每 60 秒写一次，避免采样变快后频繁刷盘
    if not force and now - STATE.get("last_persist", 0) < 60:
        return
    STATE["last_persist"] = now
    try:
        (DATA / "history.json").write_text(json.dumps({
            "interval": STATE["interval"],
            "points": list(STATE["history"])[-2000:],
        }, ensure_ascii=False), encoding="utf-8")
        (DATA / "snapshot.json").write_text(
            json.dumps(STATE["snapshot"], ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def restore():
    try:
        h = json.loads((DATA / "history.json").read_text(encoding="utf-8"))
        for p in h.get("points", []):
            STATE["history"].append(p)
    except Exception:
        pass
    try:
        STATE["snapshot"] = json.loads((DATA / "snapshot.json").read_text(encoding="utf-8"))
    except Exception:
        pass


# ---------------------------------------------------------------- HTTP

class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(HERE), **kw)

    def log_message(self, fmt, *args):
        # 默认静默；--debug 时写文件（用于排查飞牛统一网关的前缀/请求头形态）
        if not CFG.get("debug"):
            return
        try:
            line = "%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), fmt % args)
            lf = CFG.get("logfile")
            if lf:
                if os.path.exists(lf) and os.path.getsize(lf) > 512 * 1024:
                    os.replace(lf, lf + ".1")
                with open(lf, "a", encoding="utf-8") as f:
                    f.write(line)
        except Exception:
            pass

    # 飞牛统一网关形如 /app/<appname>/...，应用需自己兼容这个前缀
    GATEWAY_RE = re.compile(r"^/app/[A-Za-z0-9._\-]+(/.*)?$")

    def _strip_gateway_prefix(self, path):
        """返回 (实际路径, 需要重定向到的地址或 None)。"""
        m = self.GATEWAY_RE.match(path)
        if not m:
            return path, None
        rest = m.group(1)
        if not rest:
            # /app/nasdash -> /app/nasdash/，否则页面里的相对路径会算错
            return path, path + "/"
        return rest, None

    def _authorized(self):
        # 认证是强制的：CFG["auth"] 一定有值（main 里没给就自动生成）。
        # 没配好就直接拒绝，绝不无认证放行。
        if not CFG.get("auth"):
            return False
        # 飞牛统一网关已校验飞牛登录态并注入 X-Trim-Userid，此时不再要 Basic 密码。
        # 仅信任回环来源（网关在本机），公网反代侧会清空 X-Trim-* 头，防止伪造绕过。
        if CFG.get("trust_gateway") and self.headers.get("X-Trim-Userid"):
            ip = (self.client_address or ("",))[0]
            if ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
                return True
        import base64 as _b64
        hdr = self.headers.get("Authorization", "")
        if not hdr.startswith("Basic "):
            return False
        try:
            pair = _b64.b64decode(hdr[6:]).decode("utf-8", "replace")
        except Exception:
            return False
        return hmac.compare_digest(pair, CFG["auth"])

    def _check_host(self):
        """Host 白名单（只对 TCP 连接生效，Unix Socket 走网关的不查）。

        允许：回环/localhost、内网 IP 字面量、*.local、本机主机名、
        --allowed-hosts 里列出的。其它 Host 一律 403，防 DNS rebinding。
        """
        if getattr(self.server, "is_unix_socket", False):
            return True
        host = (self.headers.get("Host") or "").split(":")[0].strip().lower()
        if not host:
            return False
        if host in ("localhost", "127.0.0.1", "::1"):
            return True
        if host.endswith(".local"):
            return True
        if host in (CFG.get("allowed_hosts") or []):
            return True
        try:
            hostname = socket.gethostname().lower()
            if host == hostname or host == hostname.split(".")[0]:
                return True
        except Exception:
            pass
        try:
            ip = ipaddress.ip_address(host)
            return bool(ip.is_private or ip.is_loopback or ip.is_link_local)
        except ValueError:
            return False

    def _check_csrf(self):
        """写入接口的 CSRF 校验：Origin 必须同源，且带正确的 token。"""
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            from urllib.parse import urlparse
            o_host = (urlparse(origin).hostname or "").lower()
            h_host = (self.headers.get("Host") or "").split(":")[0].strip().lower()
            if o_host and o_host != h_host:
                return False
        token = self.headers.get("X-NasCare-CSRF") or ""
        return bool(CFG.get("csrf_token")) and hmac.compare_digest(
            token, CFG["csrf_token"])

    def _read_json(self):
        try:
            ln = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if ln <= 0 or ln > 64 * 1024:
            return None
        try:
            return json.loads(self.rfile.read(ln).decode("utf-8"))
        except Exception:
            return None

    def _json(self, obj, code=200, etag=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        if etag:
            self.send_header("ETag", etag)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not getattr(self, "_head", False):
            self.wfile.write(body)

    def _index(self):
        try:
            body = (HERE / "index.html").read_bytes()
        except OSError:
            return self.send_error(500)
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        # 允许被飞牛桌面（同源 /app/<appname>/）以 iframe 嵌入；其它站点仍禁止
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not getattr(self, "_head", False):
            self.wfile.write(body)

    def do_GET(self):
        raw_path, _, qs = self.path.partition("?")
        path, redirect = self._strip_gateway_prefix(raw_path)
        if redirect:
            self.send_response(302)
            self.send_header("Location", redirect + (("?" + qs) if qs else ""))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        # 只放行首页与只读 API，其余一律 404（防止 data/ 目录被下载）
        if path not in ("/", "/index.html") and not path.startswith("/api/"):
            return self.send_error(404)
        if not self._check_host():
            return self._json({"error": "forbidden host"}, code=403)
        if not self._authorized():
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="NAS Care"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/api/snapshot":
            snap = STATE["snapshot"] or {}
            ts = snap.get("ts")
            etag = 'W/"%s"' % ts if ts else None
            # 数据没变就回 304：省掉 JSON 序列化与几十 KB 传输
            if etag and self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.send_header("Cache-Control", "no-store")
                self.send_header("ETag", etag)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            return self._json({
                "snapshot": snap,
                "meta": {
                    "product": PRODUCT, "version": VERSION,
                    "platform": STATE.get("platform", "linux"),
                    "backup": backup_summary(),
                    "mode": STATE["mode"], "interval": STATE["interval"],
                    "last_ok": STATE["last_ok"], "error": STATE["last_error"],
                    "polling": STATE["polling"], "now": int(time.time()),
                },
            }, etag=etag)
        if path == "/api/history":
            return self._json({"points": list(STATE["history"])[-720:]})
        if path == "/api/refresh":
            # 冷却 10 秒，避免被反复触发放大开销
            if time.time() - STATE.get("last_manual", 0) > 10 and not STATE["polling"]:
                STATE["last_manual"] = time.time()
                threading.Thread(target=one_shot, daemon=True).start()
            return self._json({"ok": True})
        if path == "/api/csrf":
            return self._json({"csrf": CFG.get("csrf_token") or ""})
        if path == "/api/i18n":
            from urllib.parse import parse_qs
            lang = (parse_qs(qs).get("lang") or ["zh"])[0][:5]
            if lang not in ("zh", "en"):
                lang = "zh"
            try:
                obj = json.loads(
                    (HERE / "i18n" / (lang + ".json")).read_text(
                        encoding="utf-8"))
            except Exception:
                obj = {}
            return self._json({"lang": lang, "strings": obj})
        if path == "/api/backup":
            tasks, events = backup.check_all(str(DATA))
            for ev in events:
                alerts.notify(CFG.get("alert_cfg") or {}, ev)
            return self._json({"tasks": tasks})
        if path.startswith("/api/"):
            return self._json({"error": "not found"}, code=404)
        return self._index()

    def do_POST(self):
        raw_path, _, _qs = self.path.partition("?")
        path, _ = self._strip_gateway_prefix(raw_path)
        if not path.startswith("/api/"):
            return self.send_error(404)
        if not self._check_host():
            return self._json({"error": "forbidden host"}, code=403)
        if not self._authorized():
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="NAS Care"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if not self._check_csrf():
            return self._json({"error": "bad csrf"}, code=403)
        body = self._read_json()
        if body is None or not isinstance(body, dict):
            return self._json({"error": "bad json"}, code=400)
        if path == "/api/backup/tasks":
            task, err = backup.register_task(
                str(DATA), str(body.get("name") or ""),
                str(body.get("target") or ""),
                body.get("interval_hours", 24),
                body.get("drill_interval_days", 90))
            if err:
                return self._json({"error": err}, code=400)
            return self._json({"ok": True, "task": task})
        if path == "/api/backup/report":
            task, err = backup.report(
                str(DATA), str(body.get("name") or ""),
                str(body.get("status") or ""),
                str(body.get("note") or ""),
                bool(body.get("verified")))
            if err:
                return self._json({"error": err}, code=400)
            return self._json({"ok": True, "task": task})
        if path == "/api/backup/drill":
            task, err = backup.drill(str(DATA), str(body.get("name") or ""))
            if err:
                return self._json({"error": err}, code=400)
            return self._json({"ok": True, "task": task})
        if path == "/api/alert/test":
            results = alerts.notify(
                CFG.get("alert_cfg") or {},
                {"kind": "test", "task": "-",
                 "detail": "手动测试告警通道"})
            return self._json({"ok": True, "results": results})
        return self._json({"error": "not found"}, code=404)

    def do_HEAD(self):
        self._head = True
        try:
            return self.do_GET()
        finally:
            self._head = False


def backup_summary():
    """轻量备份摘要（只读任务文件，不做文件新鲜度 walk，供快照 meta 用）。"""
    now = int(time.time())
    if (now - STATE.get("backup_summary_ts", 0) < 30
            and STATE.get("backup_summary")):
        return STATE["backup_summary"]
    try:
        tasks = backup.load_tasks(str(DATA))
        states = [backup.compute_status(t, now) for t in tasks]
        summary = {
            "total": len(tasks),
            "bad": sum(1 for s in states
                       if s["state"] in ("failed", "expired")),
            "drill_due": sum(1 for s in states if s["drill_due"]),
        }
    except Exception:
        summary = {"total": 0, "bad": 0, "drill_due": 0}
    STATE["backup_summary"] = summary
    STATE["backup_summary_ts"] = now
    return summary


def one_shot():
    """手动刷新：跳过等待立刻采一次"""
    if STATE["polling"]:
        return
    STATE["polling"] = True
    try:
        if not STATE["smart_cache"]["data"]:
            out = RUNNER.run(SMART_SCRIPT)
            parsed = parse_smart(out)
            if parsed and any(p.get("ok") for p in parsed):
                STATE["smart_cache"] = {"data": parsed, "ts": int(time.time())}
        snap = build_snapshot(RUNNER, STATE["smart_cache"])
        if STATE["smart_cache"]["data"]:
            snap["smart_ts"] = STATE["smart_cache"]["ts"]
        STATE["snapshot"] = snap
        STATE["last_ok"] = snap["ts"]
        STATE["last_error"] = None
    except Exception as e:
        STATE["last_error"] = str(e)[:800]
    finally:
        STATE["polling"] = False


RUNNER = None


_UnixBase = getattr(socketserver, "ThreadingUnixStreamServer", None)


if _UnixBase is None:  # Windows 上的 Python 没有 AF_UNIX socket 服务类
    UnixHTTPServer = None
else:

    class UnixHTTPServer(_UnixBase):
        """Unix Domain Socket 上的 HTTP 服务。

        飞牛 fnOS 的统一网关（trim_http_cgi）按 app/ui/config 里的
        gatewaySocket 去连 <安装根>/app.sock，把 /app/<appname>/ 的请求转发进来，
        这样应用不占端口、也能从外网经飞牛域名访问。
        """

        daemon_threads = True

        def __init__(self, sock_path, handler):
            self.sock_path = sock_path
            self.is_unix_socket = True  # Handler 据此跳过 Host 白名单（走网关）
            parent = os.path.dirname(os.path.abspath(sock_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            # 上次异常退出可能留下失效的 socket 文件，不清理会 bind 失败
            try:
                if os.path.exists(sock_path):
                    os.unlink(sock_path)
            except OSError:
                pass
            super().__init__(sock_path, handler)
            try:
                os.chmod(sock_path, 0o660)
            except OSError:
                pass

        def get_request(self):
            # AF_UNIX 没有对端地址，伪造一个回环地址，让 Handler 的
            # client_address / address_string() 逻辑保持正常
            req, _ = super().get_request()
            return req, ("127.0.0.1", 0)


def ensure_auth(cli_auth):
    """确定本次运行的认证凭证。优先级：--auth > NASCARE_AUTH > 自动生成。

    自动生成时 Token 存进 data/auth_token（0600），重启复用；
    首次生成打印一次到 stdout，操作员须记下来（Jupyter 式做法）。
    返回 "user:pass" 字符串。
    """
    auth = cli_auth or os.environ.get("NASCARE_AUTH", "").strip()
    if auth and ":" in auth:
        return auth
    token_file = DATA / "auth_token"
    try:
        saved = token_file.read_text(encoding="utf-8").strip()
        if saved and ":" in saved:
            return saved
    except OSError:
        pass
    user = "admin"
    token = secrets.token_urlsafe(18)
    auth = "%s:%s" % (user, token)
    try:
        token_file.write_text(auth, encoding="utf-8")
        os.chmod(token_file, 0o600)
    except OSError:
        pass
    print("NAS Care: 未提供 --auth，已自动生成登录密码（只打印一次）：", flush=True)
    print("  用户名: %s" % user, flush=True)
    print("  密  码: %s" % token, flush=True)
    print("  Token 已存 %s（0600），重启复用；改密码用 --auth user:pass" % token_file, flush=True)
    return auth


def main():
    global RUNNER
    ap = argparse.ArgumentParser(prog="nas-care")
    ap.add_argument("--mode", default="local", choices=["local", "ssh"])
    ap.add_argument("--remote", default=os.environ.get("NASDASH_REMOTE", ""),
                    help="ssh 模式的远程执行命令模板，用 {cmd} 占位，例如 "
                         "'ssh -o BatchMode=yes root@nas.local {cmd}'")
    ap.add_argument("--port", type=int, default=8066, help="TCP 端口；给 0 表示不监听 TCP")
    ap.add_argument("--bind", default="0.0.0.0",
                    help="监听地址，默认局域网（0.0.0.0）+ 强制密码；只给本机反代用改 127.0.0.1")
    ap.add_argument("--sock", default=None,
                    help="额外监听 Unix Domain Socket（飞牛统一网关用，如 $TRIM_APPDEST/app.sock）")
    ap.add_argument("--auth", default=None,
                    help="HTTP Basic 认证，格式 user:pass；不给则首次启动自动生成随机 Token（打印一次并存 data/auth_token）；也可用环境变量 NASCARE_AUTH")
    ap.add_argument("--allowed-hosts", default="",
                    help="Host 白名单补充，逗号分隔（如 nas.local,192.168.1.10）")
    ap.add_argument("--drop-user", default=None,
                    help="绑定端口后降权到该用户运行（需 root 启动；SMART/docker 模块需对应组权限，否则为空）")
    ap.add_argument("--redact", action="store_true",
                    help="已默认开启：隐藏硬盘序列号（保留参数做兼容）")
    ap.add_argument("--no-redact", action="store_true", help="关闭序列号隐藏（不推荐）")
    ap.add_argument("--webhook-url", action="append", default=[],
                    help="告警 Webhook 地址，可重复（企业微信/飞书/钉钉/Bark/ntfy）；也可用 NASCARE_WEBHOOK_URL")
    ap.add_argument("--smtp-host", default=os.environ.get("NASCARE_SMTP_HOST", ""))
    ap.add_argument("--smtp-port", type=int,
                    default=int(os.environ.get("NASCARE_SMTP_PORT") or 587))
    ap.add_argument("--smtp-user", default=os.environ.get("NASCARE_SMTP_USER", ""))
    ap.add_argument("--smtp-pass", default=os.environ.get("NASCARE_SMTP_PASS", ""))
    ap.add_argument("--smtp-from", default=os.environ.get("NASCARE_SMTP_FROM", ""))
    ap.add_argument("--smtp-to", default=os.environ.get("NASCARE_SMTP_TO", ""))
    ap.add_argument("--interval", type=int, default=30, help="采样间隔秒")
    ap.add_argument("--no-sample", action="store_true", help="只读缓存，不主动采样")
    ap.add_argument("--no-gateway-trust", action="store_true",
                    help="不信任飞牛统一网关的 X-Trim-Userid 登录态（仍要 Basic 密码）")
    ap.add_argument("--debug", action="store_true", help="把 HTTP 请求写进 data/requests.log")
    args = ap.parse_args()

    STATE["interval"] = args.interval
    STATE["mode"] = args.mode
    try:
        from adapters import detect_platform
        STATE["platform"] = detect_platform()
    except Exception:
        STATE["platform"] = "linux"
    CFG["auth"] = ensure_auth(args.auth)
    CFG["redact"] = not args.no_redact
    CFG["trust_gateway"] = not args.no_gateway_trust
    CFG["debug"] = args.debug
    CFG["logfile"] = str(DATA / "requests.log")
    CFG["allowed_hosts"] = [h.strip().lower() for h in
                            args.allowed_hosts.split(",") if h.strip()]
    CFG["csrf_token"] = secrets.token_hex(16)
    alert_cfg = alerts.config_from_env(os.environ)
    if args.webhook_url:
        alert_cfg["webhooks"] = list(dict.fromkeys(
            (alert_cfg.get("webhooks") or []) + args.webhook_url))
    if args.smtp_host:
        alert_cfg["smtp"] = {
            "host": args.smtp_host, "port": args.smtp_port,
            "user": args.smtp_user, "password": args.smtp_pass,
            "from": args.smtp_from, "to": args.smtp_to, "tls": True,
        }
    CFG["alert_cfg"] = alert_cfg
    if args.mode == "ssh" and not args.remote:
        ap.error("--mode ssh 需要 --remote，例如 --remote 'ssh root@nas.local {cmd}'")
    RUNNER = Runner(args.mode, args.remote)
    restore()

    if not args.no_sample:
        threading.Thread(target=sampler, args=(RUNNER,), daemon=True).start()

    listeners = []

    # 飞牛统一网关（/app/<appname>/）通过 Unix Domain Socket 转发，不占端口
    if args.sock:
        if UnixHTTPServer is None:
            ap.error("当前平台不支持 Unix Domain Socket，请去掉 --sock 改用 --port")
        usrv = UnixHTTPServer(args.sock, Handler)
        threading.Thread(target=usrv.serve_forever, daemon=True).start()
        listeners.append("unix://%s" % args.sock)

    if args.port:
        srv = ThreadingHTTPServer((args.bind, args.port), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        listeners.append("http://%s:%d" % (args.bind, args.port))

    if not listeners:
        ap.error("--port 与 --sock 至少要有一个（--port 0 表示只走 socket）")

    # 绑定完成后降权（端口已占住，降权不影响监听）
    if args.drop_user:
        try:
            pw = pwd.getpwnam(args.drop_user)
            os.setgroups([])
            os.setgid(pw.pw_gid)
            os.setuid(pw.pw_uid)
            print("NAS Care: 已降权到用户 %s" % args.drop_user, flush=True)
        except Exception as e:
            print("NAS Care: 降权失败（%s），继续以当前用户运行" % e)

    print("%s v%s  %s   mode=%s interval=%ds auth=on platform=%s"
          % (PRODUCT, VERSION, "  ".join(listeners), args.mode,
             args.interval, STATE["platform"]), flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
