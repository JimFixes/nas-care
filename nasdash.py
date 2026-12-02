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
import math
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
import health
import ops
from adapters.linux import (ARP_SCRIPT, CG_SHELL_SCRIPT, INODE_SCRIPT,
                            IO_SCRIPT, PHYS_IF, RECLAIM_SCRIPT,
                            SAMPLE_SCRIPT, SECURITY_SCRIPT, SMART_SCRIPT)

VERSION = "0.3.1"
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
        if m:
            d["model"] = m.group(1).strip()
        else:
            # SCSI/SAS 盘（含 QEMU 虚拟盘）没有 Device Model，用 Vendor + Product
            mv = re.search(r"Vendor:\s+(.+)", body)
            mp = re.search(r"Product:\s+(.+)", body)
            d["model"] = ((mv.group(1).strip() if mv else "") + " " +
                          (mp.group(1).strip() if mp else "")).strip() or dev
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
        if not m:
            # SCSI/SAS 盘（含 QEMU 虚拟盘）自检结论是另一句：SMART Health Status: OK
            m = re.search(r"SMART Health Status:\s+(\w+)", body)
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
        if d.get("health") == "UNKNOWN":
            # 读不到自检结论（虚拟盘、USB 盒子不透传 SMART 等）：不算故障，
            # 只留一条说明，避免误报；真故障（FAILED 等）仍走下面的判定。
            notes.append("SMART 自检结论读不到（虚拟盘或接口不支持），不计风险")
        elif d.get("health") not in ("PASSED", "OK", None):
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


# ---------------------------------------------------------------- 登录节流（v0.2.0）
# Claude 的 Throttle 骨架：Lock 保证原子；IPv6 按 /64 聚合、还原
# IPv4-mapped、剥离 zone-id；有界 dict + 惰性清理；滑动窗口 5 分钟 5 次；
# 渐进退避 60 秒 → 5 分钟 → 15 分钟，上限 1 小时；只统计“提供了凭据且错误”
# 的请求（无 Authorization 头的首次 401 不计数）；同一 IP 相同错误凭据去重。
class Throttle:
    WINDOW = 300            # 滑动窗口：5 分钟
    MAX_FAILS = 5           # 窗口内失败 5 次触发锁定
    BACKOFF = (60, 300, 900, 3600)  # 第 1/2/3/4+ 次锁定秒数
    MAX_KEYS = 4096         # 有界：超限淘汰最旧的未锁定条目
    IDLE_RESET = 3600       # 1 小时无活动，锁定级数清零

    def __init__(self):
        self._lock = threading.Lock()
        self._entries = {}

    @staticmethod
    def key_for(ip):
        """IP 规范化：剥 zone-id；IPv4-mapped 还原成 IPv4；IPv6 按 /64 聚合。"""
        ip = (ip or "").split("%")[0].strip()
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return ip or "?"
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
            return str(addr.ipv4_mapped)
        if isinstance(addr, ipaddress.IPv6Address):
            return str(ipaddress.ip_network(str(addr) + "/64",
                                            strict=False).network_address) + "/64"
        return str(addr)

    def _prune_locked(self, now_m):
        if len(self._entries) <= self.MAX_KEYS:
            return
        # 先删过期/未锁定的，再删最旧的
        expired = [k for k, e in self._entries.items()
                   if now_m > e["locked_until"]
                   and now_m - (e["fails"][-1] if e["fails"] else 0) > self.WINDOW]
        for k in expired:
            del self._entries[k]
        while len(self._entries) > self.MAX_KEYS:
            oldest = min(self._entries,
                         key=lambda k: self._entries[k]["fails"][0]
                         if self._entries[k]["fails"] else 0)
            del self._entries[oldest]

    def is_locked(self, ip):
        """返回 (是否锁定, 剩余秒数)。锁定期间不校验密码，直接 429。"""
        key = self.key_for(ip)
        now_m = time.monotonic()
        with self._lock:
            e = self._entries.get(key)
            if not e:
                return False, 0
            if now_m < e["locked_until"]:
                return True, int(e["locked_until"] - now_m) + 1
            return False, 0

    def record_fail(self, ip, cred_hash):
        """记一次失败（提供了凭据且错误）。同一错误凭据在窗口内只计一次。"""
        key = self.key_for(ip)
        now_m = time.monotonic()
        with self._lock:
            e = self._entries.setdefault(
                key, {"fails": [], "creds": set(), "locks": 0,
                      "locked_until": 0.0, "last": now_m})
            if now_m - e["last"] > self.IDLE_RESET:
                e["locks"] = 0
                e["fails"] = []
                e["creds"] = set()
            e["last"] = now_m
            if now_m < e["locked_until"]:
                return  # 锁定期间的失败不再计数
            if cred_hash in e["creds"]:
                return  # 同一错误凭据去重（浏览器缓存旧密码反复重放时不误伤）
            e["creds"].add(cred_hash)
            e["fails"].append(now_m)
            e["fails"] = [t for t in e["fails"] if now_m - t <= self.WINDOW]
            if len(e["fails"]) >= self.MAX_FAILS:
                e["locks"] += 1
                secs = self.BACKOFF[min(e["locks"] - 1, len(self.BACKOFF) - 1)]
                e["locked_until"] = now_m + secs
                e["fails"] = []
                e["creds"] = set()
                print("[auth-fail] ip=%s locked for %ds (level %d)"
                      % (key, secs, e["locks"]), file=sys.stderr, flush=True)
            self._prune_locked(now_m)

    def record_success(self, ip):
        key = self.key_for(ip)
        with self._lock:
            self._entries.pop(key, None)


THROTTLE = Throttle()

# 并发上限：防 Slowloris 耗尽线程（超限直接 503）。
CONN_SEM = threading.BoundedSemaphore(50)

# v0.2.0 新接口的 TTL 缓存（single-flight：同一 key 同时只算一次）。
CACHE = health.TTLCache()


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

    def setup(self):
        super().setup()
        # socket 读超时 10 秒：防 Slowloris 占着连接不发数据耗尽线程
        try:
            self.request.settimeout(10)
        except Exception:
            pass

    def _client_ip(self):
        return (self.client_address or ("",))[0]

    def _authorized(self):
        # 认证是强制的：CFG["auth"] 一定有值（main 里没给就自动生成）。
        # 没配好就直接拒绝，绝不无认证放行。
        if not CFG.get("auth"):
            return False
        # 飞牛统一网关已校验飞牛登录态并注入 X-Trim-Userid，此时不再要 Basic 密码。
        # 仅信任回环来源（网关在本机），公网反代侧会清空 X-Trim-* 头，防止伪造绕过。
        if CFG.get("trust_gateway") and self.headers.get("X-Trim-Userid"):
            ip = self._client_ip()
            if ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
                return True
        import base64 as _b64
        hdr = self.headers.get("Authorization", "")
        if not hdr:
            return False  # 无凭据的首次 401 不计入节流
        if len(hdr) > 1024:
            # 超长 Authorization 头：直接按失败处理（不解码，避免内存攻击）
            THROTTLE.record_fail(self._client_ip(), "oversize")
            return False
        if not hdr.startswith("Basic "):
            THROTTLE.record_fail(self._client_ip(), "nonsense")
            return False
        try:
            pair = _b64.b64decode(hdr[6:]).decode("utf-8", "replace")
        except Exception:
            THROTTLE.record_fail(self._client_ip(), "bad64")
            return False
        ok = hmac.compare_digest(pair, CFG["auth"])
        if ok:
            THROTTLE.record_success(self._client_ip())
        else:
            # 只统计“提供了凭据且错误”；同一错误凭据在窗口内只计一次
            import hashlib as _hl
            cred_hash = _hl.sha256(hdr[6:].encode("ascii", "ignore")).hexdigest()[:16]
            THROTTLE.record_fail(self._client_ip(), cred_hash)
            user = pair.split(":", 1)[0][:32]
            print("[auth-fail] ip=%s user=%s" % (self._client_ip(), user),
                  file=sys.stderr, flush=True)
        return ok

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

    # ---------------------------------------------------------------- v0.3.0 操作层（D1）
    def _ops_settings(self):
        return ops.load_settings(str(DATA))

    def _check_op_csrf(self):
        """操作接口（/api/op/*）的严格校验：POST + JSON + X-CSRF-Token。

        Content-Type 必须是 application/json；token 头接受 X-CSRF-Token
        （新）或 X-NasCare-CSRF（旧前端兼容）；Origin 必须同源。
        """
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip()
        if ctype != "application/json":
            return False
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            from urllib.parse import urlparse
            o_host = (urlparse(origin).hostname or "").lower()
            h_host = (self.headers.get("Host") or "").split(":")[0].strip().lower()
            if o_host and o_host != h_host:
                return False
        token = (self.headers.get("X-CSRF-Token") or
                 self.headers.get("X-NasCare-CSRF") or "")
        return bool(CFG.get("csrf_token")) and hmac.compare_digest(
            token, CFG["csrf_token"])

    def _op_gate(self, category):
        """操作守门：总开关 + 某类独立开关都开着才放行。返回错误信息或 ""。"""
        st = self._ops_settings()
        if not st.get("operations_enabled"):
            return "操作总开关未开启（设置 → 允许操作）"
        if category and not (st.get("categories") or {}).get(category):
            return "该类操作未开启：%s" % category
        return ""

    def _local_only(self):
        """v0.3.0 的文件/进程/清理/部署/更新只在 local 模式提供
        （fnOS 上就是本机运行；ssh 模式不提供，避免远程命令拼接）。"""
        if getattr(RUNNER, "mode", "local") != "local":
            return "仅 local 模式支持（请在 NAS 本机运行）"
        return ""

    def _re_auth(self, body):
        """重新输入登录密码（开启操作总开关时用）：只比对密码部分。"""
        auth = CFG.get("auth") or ""
        if ":" not in auth:
            return False
        want = auth.split(":", 1)[1]
        got = body.get("password")
        return isinstance(got, str) and bool(got) and hmac.compare_digest(
            got, want)

    def _check_throttle(self):
        """登录节流：锁定期内直接 429（不校验密码），带 Retry-After。"""
        locked, retry = THROTTLE.is_locked(self._client_ip())
        if not locked:
            return True
        self.send_response(429)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Retry-After", str(retry))
        self.send_header("Content-Length",
                         str(len(b'{"error":"too many attempts"}')))
        self.end_headers()
        if not getattr(self, "_head", False):
            self.wfile.write(b'{"error":"too many attempts"}')
        return False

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
        # CSP（v0.3.0 收紧，D1）：JSON 接口不允许任何外联与 framing。
        # 首页 index.html 是单文件 inline JS，仍须 'unsafe-inline'（见 _index），
        # 严格 CSP 只对 JSON 接口生效；工具箱输出一律 textContent。
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; script-src 'self'; "
                         "connect-src 'self'; object-src 'none'; "
                         "base-uri 'none'; frame-ancestors 'none'")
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
        # CSP：页面是单文件 inline JS/CSS，须放行 'unsafe-inline'；
        # frame-ancestors 'self'：允许被飞牛桌面（同源 /app/<appname>/）iframe 嵌入
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                         "style-src 'self' 'unsafe-inline'; frame-ancestors 'self'")
        # 允许被飞牛桌面（同源 /app/<appname>/）以 iframe 嵌入；其它站点仍禁止
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not getattr(self, "_head", False):
            self.wfile.write(body)

    def do_GET(self):
        # 并发上限：超限直接 503，不让请求线程无限制增长
        if not CONN_SEM.acquire(blocking=False):
            return self._json({"error": "busy"}, code=503)
        try:
            return self._handle_get()
        finally:
            CONN_SEM.release()

    def _handle_get(self):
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
        if not self._check_throttle():
            return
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
        if path == "/api/checkup":
            # 体检：只用已有快照 + 备份状态；inode 60 秒缓存，不进常规快照
            def _compute():
                snap = STATE.get("snapshot") or {}
                try:
                    tasks = backup.load_tasks(str(DATA))
                    now = int(time.time())
                    states = [backup.compute_status(t, now) for t in tasks]
                except Exception:
                    states = []
                inode = _collect_inode()
                return health.compute_checkup(snap, states, inode)
            try:
                value, at, stale = CACHE.get("checkup", 60, _compute)
            except Exception as e:
                return self._json({"error": "checkup failed: %s" % str(e)[:120]}, code=503)
            if isinstance(value, dict) and "error" in value and "score" not in value:
                return self._json({"error": value["error"]}, code=503)
            value = dict(value)
            value["stale"] = stale
            return self._json(value)
        if path == "/api/security":
            # 安全基线：5 分钟缓存 + single-flight；只读，不改任何配置
            def _compute():
                sec = split_sections(RUNNER.run(SECURITY_SCRIPT))
                return health.build_security(sec, STATE.get("platform", "linux"))
            try:
                value, at, stale = CACHE.get("security", 300, _compute)
            except Exception as e:
                return self._json({"error": "security check failed: %s" % str(e)[:120]}, code=503)
            if isinstance(value, dict) and "error" in value and "items" not in value:
                return self._json({"error": value["error"]}, code=503)
            value = dict(value)
            value["stale"] = stale
            return self._json(value)
        if path == "/api/reclaimable":
            # 可回收空间：30 分钟缓存；只展示建议命令，不删任何东西
            def _compute():
                sec = split_sections(RUNNER.run(RECLAIM_SCRIPT))
                return health.parse_reclaim(sec)
            try:
                value, at, stale = CACHE.get("reclaimable", 1800, _compute)
            except Exception as e:
                return self._json({"error": "reclaim scan failed: %s" % str(e)[:120]}, code=503)
            if isinstance(value, dict) and "error" in value and "items" not in value:
                return self._json({"error": value["error"]}, code=503)
            value = dict(value)
            value["stale"] = stale
            return self._json(value)
        if path == "/api/netdiag/targets":
            # 诊断目标白名单：网关（实测）+ 预设 DNS；前端下拉框只从这里取
            def _compute():
                sec = split_sections(RUNNER.run(ARP_SCRIPT))
                gw = health.default_gateway(sec.get("GATEWAY", []))
                return {"gateway": gw, "presets": list(health.ND_PRESETS)}
            value, at, stale = CACHE.get("targets", 300, _compute)
            return self._json(value)
        if path == "/api/netdiag/arp":
            # 邻居表：60 秒缓存；MAC 末三组掩码，不主动扫描
            def _compute():
                sec = split_sections(RUNNER.run(ARP_SCRIPT))
                rows = health.parse_arp(sec.get("ARP", []))
                if not rows:
                    rows = health.parse_proc_net_arp(sec.get("ARP2", []))
                return {"neighbors": rows}
            value, at, stale = CACHE.get("arp", 60, _compute)
            return self._json(value)
        if path.startswith("/api/netdiag/job/"):
            job_id = path.rsplit("/", 1)[-1]
            with ND_LOCK:
                job = ND_JOBS.get(job_id)
                job = dict(job) if job else None
            if not job:
                return self._json({"error": "job not found"}, code=404)
            return self._json(job)
        # ---- v0.3.0：健康检查（更新子进程轮询用） ----
        if path == "/api/health":
            st = self._ops_settings()
            return self._json({"ok": True, "version": VERSION,
                               "ops_enabled": bool(
                                   st.get("operations_enabled")),
                               "now": int(time.time())})
        # ---- v0.3.0：只读接口 /api/ro/* ----
        if path == "/api/ro/settings":
            st = self._ops_settings()
            return self._json({
                "operations_enabled": bool(st.get("operations_enabled")),
                "categories": st.get("categories") or {},
                "rename_roots": st.get("rename_roots") or [],
                "scan_roots": st.get("scan_roots") or [],
                "scan_candidates": ops._scan_root_candidates(),
                "weather_city": st.get("weather_city") or "",
                "auto_update_check": bool(st.get("auto_update_check")),
                "apps_base": st.get("apps_base") or "",
                "openssl_available": ops.openssl_available(),
                "version": VERSION,
            })
        if path == "/api/ro/files/stats":
            cached = ops.scan_cache_load(str(DATA))
            st = self._ops_settings()
            return self._json({"cached": cached,
                               "roots": st.get("scan_roots") or [],
                               "candidates": ops._scan_root_candidates()})
        if path.startswith("/api/ro/files/scan/"):
            job_id = path.rsplit("/", 1)[-1]
            prog = ops.scan_progress(job_id)
            if not prog:
                return self._json({"error": "job not found"}, code=404)
            return self._json(prog)
        if path.startswith("/api/ro/job/"):
            job_id = path.rsplit("/", 1)[-1]
            job = ops.get_job(job_id)
            if not job:
                return self._json({"error": "job not found"}, code=404)
            return self._json(job)
        if path == "/api/ro/procs":
            err = self._local_only()
            if err:
                return self._json({"error": err}, code=503)
            return self._json(ops.read_procs())
        if path == "/api/ro/weather":
            st = self._ops_settings()
            city = st.get("weather_city") or ""
            if not city:
                return self._json({"city": "", "data": None,
                                   "error": "尚未设置城市"})
            data, err = ops.get_weather(str(DATA), city)
            if err:
                return self._json({"city": city, "data": None, "error": err})
            return self._json({"city": city, "data": data, "error": ""})
        if path == "/api/ro/apps":
            return self._json({"catalog": ops.catalog_public(),
                               "deployed": ops.list_deployed(),
                               "apps_base": self._ops_settings().get(
                                   "apps_base") or ""})
        if path == "/api/ro/cleanup/last":
            try:
                last = json.loads(
                    (DATA / "last-cleanup.json").read_text(encoding="utf-8"))
            except Exception:
                last = None
            return self._json({"last": last})
        if path == "/api/ro/cleanup/items":
            # 清理项白名单元数据（id/风险/默认勾选/说明），前端只作展示，
            # 执行时服务端仍以白名单为准、绝不信任前端传来的 id 以外信息
            return self._json({"items": [
                {"id": iid, "risk": meta["risk"],
                 "default": meta["default"], "label": meta["label"],
                 "desc": meta["desc"]}
                for iid, meta in ops.CLEANUP_ITEMS.items()]})
        if path.startswith("/api/ro/rename/export/"):
            plan_id = path.rsplit("/", 1)[-1]
            data, err = ops.rename_export_json(plan_id)
            if err:
                return self._json({"error": err}, code=404)
            return self._json(data)
        if path == "/api/ro/update/state":
            st = ops.update_state_read(str(DATA))
            return self._json({"state": st,
                               "openssl_available": ops.openssl_available(),
                               "version": VERSION})
        if path == "/api/ro/update/check":
            def _compute():
                info, err = ops.check_update(VERSION)
                if err:
                    return {"error": err}
                return info
            value, at, stale = CACHE.get("update_check", 300, _compute)
            return self._json(value)
        if path.startswith("/api/"):
            return self._json({"error": "not found"}, code=404)
        return self._index()

    def do_POST(self):
        if not CONN_SEM.acquire(blocking=False):
            return self._json({"error": "busy"}, code=503)
        try:
            return self._handle_post()
        finally:
            CONN_SEM.release()

    def _handle_post(self):
        raw_path, _, _qs = self.path.partition("?")
        path, _ = self._strip_gateway_prefix(raw_path)
        if not path.startswith("/api/"):
            return self.send_error(404)
        if not self._check_host():
            return self._json({"error": "forbidden host"}, code=403)
        if not self._check_throttle():
            return
        if not self._authorized():
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="NAS Care"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path.startswith("/api/op/"):
            if not self._check_op_csrf():
                return self._json({"error": "bad csrf"}, code=403)
        elif not self._check_csrf():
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
        if path == "/api/netdiag/run":
            # 网络诊断是“有副作用的操作”（发包、耗流量），必须 POST + CSRF，
            # 且只接受白名单目标；返回 202 + job id，结果用 GET /api/netdiag/job/<id> 取
            job, err, code = nd_start_job(body)
            if err:
                return self._json({"error": err}, code=code)
            return self._json({"job_id": job["id"], "status": "running"}, code=202)
        # ---- v0.3.0：操作接口 /api/op/* ----
        if path == "/api/op/settings":
            st = self._ops_settings()
            changed = False
            if "operations_enabled" in body:
                want = bool(body.get("operations_enabled"))
                if want and not st.get("operations_enabled"):
                    if not self._re_auth(body):
                        return self._json(
                            {"error": "开启操作总开关须重新输入登录密码"},
                            code=403)
                    st["operations_enabled"] = True
                    changed = True
                    ops.audit(str(DATA), "ops.enable", {},
                              self._client_ip())
                elif not want and st.get("operations_enabled"):
                    st["operations_enabled"] = False
                    changed = True
                    ops.audit(str(DATA), "ops.disable", {},
                              self._client_ip())
            rest = {k: v for k, v in body.items()
                    if k in ("categories", "rename_roots", "scan_roots",
                             "weather_city", "auto_update_check", "apps_base")}
            if rest:
                if not st.get("operations_enabled"):
                    return self._json(
                        {"error": "请先开启操作总开关"}, code=403)
                err = self._apply_op_settings(st, rest)
                if err:
                    return self._json({"error": err}, code=400)
                changed = True
            if changed:
                ops.save_settings(str(DATA), st)
                ops.audit(str(DATA), "ops.settings",
                          {"keys": sorted(rest)}, self._client_ip())
            return self._json({"ok": True, "settings": {
                "operations_enabled": bool(st.get("operations_enabled")),
                "categories": st.get("categories") or {},
                "rename_roots": st.get("rename_roots") or [],
                "scan_roots": st.get("scan_roots") or [],
                "weather_city": st.get("weather_city") or "",
                "auto_update_check": bool(st.get("auto_update_check")),
                "apps_base": st.get("apps_base") or "",
            }})
        if path == "/api/op/files/scan":
            err = self._local_only()
            if err:
                return self._json({"error": err}, code=503)
            root = str(body.get("root") or "")
            job, err = ops.start_scan(str(DATA), root, self._ops_settings())
            if err:
                return self._json({"error": err}, code=400)
            return self._json({"job_id": job["id"], "status": "running"},
                              code=202)
        if path == "/api/op/cleanup/preview":
            err = self._local_only()
            if err:
                return self._json({"error": err}, code=503)
            items = body.get("items")
            if not isinstance(items, list) or not items or len(items) > 16:
                return self._json({"error": "items 须为 1–16 个清理项 id"},
                                  code=400)
            result, err = ops.cleanup_preview(str(DATA), [str(x) for x in items])
            if err:
                return self._json({"error": err}, code=400)
            return self._json(result)
        if path == "/api/op/cleanup/run":
            err = self._local_only()
            if err:
                return self._json({"error": err}, code=503)
            err = self._op_gate("cleanup")
            if err:
                return self._json({"error": err}, code=403)
            plan_id = str(body.get("plan_id") or "")
            items = body.get("items")
            if not plan_id or not isinstance(items, list) or not items:
                return self._json({"error": "缺少 plan_id 或 items"}, code=400)
            confirmed = bool(body.get("confirmed"))
            job = ops.new_job("cleanup")
            threading.Thread(target=ops.cleanup_worker,
                             args=(job["id"], str(DATA), plan_id,
                                   [str(x) for x in items], confirmed,
                                   self._client_ip()),
                             daemon=True).start()
            return self._json({"job_id": job["id"], "status": "running"},
                              code=202)
        if path == "/api/op/rename/preview":
            err = self._local_only()
            if err:
                return self._json({"error": err}, code=503)
            root = str(body.get("root") or "")
            rule = str(body.get("rule") or "")
            params = body.get("params") or {}
            if not isinstance(params, dict):
                return self._json({"error": "params 须为对象"}, code=400)
            result, err = ops.rename_preview(
                str(DATA), root, rule, params, self._ops_settings())
            if err:
                return self._json({"error": err}, code=400)
            return self._json(result)
        if path == "/api/op/rename/run":
            err = self._local_only()
            if err:
                return self._json({"error": err}, code=503)
            err = self._op_gate("rename")
            if err:
                return self._json({"error": err}, code=403)
            plan_id = str(body.get("plan_id") or "")
            if not plan_id:
                return self._json({"error": "缺少 plan_id"}, code=400)
            result, err = ops.rename_execute(str(DATA), plan_id,
                                             self._ops_settings(),
                                             self._client_ip())
            if err:
                return self._json({"error": err}, code=400)
            return self._json(result)
        if path == "/api/op/rename/undo":
            err = self._local_only()
            if err:
                return self._json({"error": err}, code=503)
            err = self._op_gate("rename")
            if err:
                return self._json({"error": err}, code=403)
            plan_id = str(body.get("plan_id") or "")
            if not plan_id:
                return self._json({"error": "缺少 plan_id"}, code=400)
            result, err = ops.rename_undo(str(DATA), plan_id,
                                          self._ops_settings(),
                                          self._client_ip())
            if err:
                return self._json({"error": err}, code=400)
            return self._json(result)
        if path == "/api/op/apps/deploy":
            err = self._local_only()
            if err:
                return self._json({"error": err}, code=503)
            err = self._op_gate("apps")
            if err:
                return self._json({"error": err}, code=403)
            app_id = str(body.get("app_id") or "")
            try:
                host_port = int(body.get("host_port"))
            except (TypeError, ValueError):
                return self._json({"error": "host_port 必须是整数"}, code=400)
            st = self._ops_settings()
            checked, verr = ops.validate_deploy(
                app_id, host_port, st.get("apps_base") or "")
            if verr:
                return self._json({"error": verr}, code=400)
            if not ops.try_ops_lock():
                return self._json({"error": "已有部署/清理/更新任务在跑"},
                                  code=409)
            # 锁交给 worker 线程持有（线程结束时释放），handler 不再放掉
            job = ops.new_job("deploy")
            threading.Thread(target=self._deploy_thread,
                             args=(job["id"], app_id, host_port,
                                   st.get("apps_base") or ""),
                             daemon=True).start()
            return self._json({"job_id": job["id"], "status": "running"},
                              code=202)
        if path == "/api/op/update/download":
            err = self._local_only()
            if err:
                return self._json({"error": err}, code=503)
            err = self._op_gate("update")
            if err:
                return self._json({"error": err}, code=403)
            if not ops.openssl_available():
                return self._json({"error": "openssl 不可用，一键更新已关闭，"
                                            "请按手动安装指引下载安装"},
                                  code=503)
            version = str(body.get("version") or "")
            url = str(body.get("url") or "")
            if not version or not url:
                return self._json({"error": "缺少 version 或 url"}, code=400)
            job = ops.new_job("update-dl")
            threading.Thread(target=ops.update_download_job,
                             args=(job["id"], str(DATA), version, url,
                                   VERSION, self._client_ip()),
                             daemon=True).start()
            return self._json({"job_id": job["id"], "status": "running"},
                              code=202)
        if path == "/api/op/update/install":
            err = self._local_only()
            if err:
                return self._json({"error": err}, code=503)
            err = self._op_gate("update")
            if err:
                return self._json({"error": err}, code=403)
            version = str(body.get("version") or "")
            fpk_path = str(body.get("path") or "")
            state = ops.update_state_read(str(DATA))
            if state.get("state") != "verified" or \
                    state.get("version") != version or \
                    state.get("path") != fpk_path:
                return self._json({"error": "该版本尚未校验通过，"
                                            "请先下载并校验"}, code=400)
            port = STATE.get("port") or 0
            if not port:
                return self._json({"error": "当前未监听 TCP 端口，"
                                            "无法轮询版本确认"}, code=503)
            if ops.update_busy(str(DATA)):
                return self._json({"error": "已有更新任务在跑"}, code=409)
            ops.spawn_update(str(DATA), fpk_path, version, port,
                             str(DATA / "auth_token"))
            ops.audit(str(DATA), "update.install",
                      {"version": version}, self._client_ip())
            return self._json({"ok": True, "state": "installing"})
        return self._json({"error": "not found"}, code=404)

    def _deploy_thread(self, job_id, app_id, host_port, data_base):
        """部署任务线程：持有 handler 传过来的 OPS_LOCK，跑完释放。"""
        try:
            ops.deploy_worker(job_id, str(DATA), app_id, host_port, data_base)
        finally:
            ops.release_ops_lock()

    def _apply_op_settings(self, st, rest):
        """校验并应用设置项（除总开关外）。返回错误信息或 ""。"""
        if "categories" in rest:
            cats = rest["categories"]
            if not isinstance(cats, dict):
                return "categories 须为对象"
            for k, v in cats.items():
                if k not in ops.OP_CATEGORIES or not isinstance(v, bool):
                    return "categories 只接受 apps/cleanup/rename/update 布尔值"
            st["categories"].update(cats)
        for key in ("rename_roots", "scan_roots"):
            if key in rest:
                roots = rest[key]
                if not isinstance(roots, list) or len(roots) > 16:
                    return "%s 最多 16 条" % key
                clean = []
                for r in roots:
                    if not isinstance(r, str):
                        return "%s 只接受字符串" % key
                    ok, err = ops.validate_root(r, str(DATA))
                    if not ok:
                        return "%s：%s" % (r, err)
                    clean.append(os.path.realpath(r))
                st[key] = clean
        if "weather_city" in rest:
            city = rest["weather_city"]
            if not isinstance(city, str):
                return "weather_city 只接受字符串"
            city = city.strip()
            if city and not ops.WEATHER_CITY_RE.match(city):
                return "城市名不合法（1–40 字符，中英文、空格、.,'-）"
            st["weather_city"] = city
        if "auto_update_check" in rest:
            if not isinstance(rest["auto_update_check"], bool):
                return "auto_update_check 只接受布尔值"
            st["auto_update_check"] = rest["auto_update_check"]
        if "apps_base" in rest:
            base = rest["apps_base"]
            if not isinstance(base, str) or not base.startswith("/"):
                return "apps_base 必须是绝对路径"
            base = os.path.realpath(base)
            if not (base.startswith("/vol") or base.startswith("/mnt")
                    or base.startswith("/media") or base.startswith("/data")):
                return "apps_base 必须在存储卷下（/vol、/mnt、/media、/data）"
            st["apps_base"] = base
        return ""

    def do_HEAD(self):
        self._head = True
        try:
            return self.do_GET()
        finally:
            self._head = False


# ---------------------------------------------------------------- 网络诊断任务（v0.2.0）
# POST 触发（202 + job id）+ GET 取结果；全局互斥 + 30 秒冷却；
# 目标只允许白名单（网关 + 预设 DNS），不接受任意用户输入。

ND_LOCK = threading.Lock()
ND_JOBS = {}
ND_LAST_RUN = None  # None=从未跑过（不用 0.0：monotonic 从开机计时，新机器上 0.0 会误判为刚跑过）
ND_COOLDOWN = 30
ND_JOB_TTL = 600
ND_SEQ = [0]


def _collect_inode():
    """体检时采一次 df -i（60 秒缓存）。采不到返回 None（该组标 skip）。"""
    def _compute():
        try:
            sec = split_sections(RUNNER.run(INODE_SCRIPT))
            return health.parse_inode(sec.get("INODE", []))
        except Exception:
            return None
    value, _at, _stale = CACHE.get("inode", 60, _compute)
    if isinstance(value, dict) and "error" in value:
        return None
    return value


def _nd_target_ok(target):
    """目标白名单：网关（实测）或预设 DNS IP。"""
    if not isinstance(target, str):
        return False
    target = target.strip()
    if target in health.ND_PRESETS:
        return True
    try:
        value, _at, _st = CACHE.get("targets", 300, lambda: {
            "gateway": health.default_gateway(
                split_sections(RUNNER.run(ARP_SCRIPT)).get("GATEWAY", [])),
            "presets": list(health.ND_PRESETS)})
        gw = value.get("gateway") if isinstance(value, dict) else None
        return bool(gw) and target == gw
    except Exception:
        return False


def _nd_run_diag(argv, script, timeout):
    """诊断命令：local 走 run_cmd（argv 列表）；ssh 走 Runner（固定脚本，
    目标已过白名单，shlex.quote 再包一层）。"""
    if getattr(RUNNER, "mode", "local") == "local":
        r = health.run_cmd(argv, timeout=timeout)
        return r["out"] + (("\n" + r["err"]) if r["err"] and r["rc"] else "")
    return RUNNER.run(script)


def _nd_worker(job_id, kind, target, endpoint, mode):
    """诊断任务线程：跑完把结果写回 ND_JOBS。"""
    result = {"ok": False, "error": "unknown"}
    try:
        if kind == "latency":
            value, _at, _st = CACHE.get("targets", 300, lambda: {
                "gateway": health.default_gateway(
                    split_sections(RUNNER.run(ARP_SCRIPT)).get("GATEWAY", [])),
                "presets": list(health.ND_PRESETS)})
            gw = value.get("gateway") if isinstance(value, dict) else None
            if target == gw:
                out = _nd_run_diag(["ping", "-c", "4", "-W", "2", target],
                                   "ping -c 4 -W 2 %s 2>&1" % target, 15)
                p = health.parse_ping(out)
                if p["rtt"]:
                    result = {"ok": True, "kind": "latency", "target": target,
                              "via": "ping",
                              "median_ms": p["rtt"]["avg"],
                              "loss_pct": p["loss_pct"]}
                else:
                    # ping 不可用（无 CAP_NET_RAW / 禁 ICMP）时退回 TCP 443：
                    # 常见网关（OPNsense 等）管理口就在 443，仍能测出延迟
                    # 只做 3 次×2 秒：网关不回包时 5 次×3 秒要 15 秒，加上 ping
                    # 的 5 秒会超过 20 秒轮询窗口，任务会被判超时
                    lat = health.tcp_latency(target, 443, attempts=3, timeout=2)
                    if lat["ok"]:
                        result = {"ok": True, "kind": "latency",
                                  "target": target, "via": "tcp/443",
                                  "median_ms": lat["median_ms"],
                                  "jitter_ms": lat["jitter_ms"],
                                  "note": "ping 不可用，改用 TCP 443"}
                    else:
                        result = {"ok": False,
                                  "error": "网关 ping 与 TCP 443 均无响应"}
            else:
                lat = health.tcp_latency(target, 443, attempts=5, timeout=3)
                dns = health.dns_timing(target)
                if lat["ok"]:
                    result = {"ok": True, "kind": "latency", "target": target,
                              "via": "tcp/443", "median_ms": lat["median_ms"],
                              "jitter_ms": lat["jitter_ms"],
                              "dns_ms": dns["median_ms"]}
                else:
                    result = {"ok": False, "error": "TCP 443 连接失败"}
        elif kind == "ping":
            out = _nd_run_diag(["ping", "-c", "4", "-W", "2", target],
                               "ping -c 4 -W 2 %s 2>&1" % target, 15)
            p = health.parse_ping(out)
            if p["transmitted"]:
                result = {"ok": True, "kind": "ping", "target": target,
                          "transmitted": p["transmitted"],
                          "received": p["received"],
                          "loss_pct": p["loss_pct"], "rtt": p["rtt"]}
            else:
                result = {"ok": False, "error": "ping 无输出（命令可能未安装）"}
        elif kind == "trace":
            out = _nd_run_diag(
                ["traceroute", "-n", "-m", "15", "-w", "2", "-q", "1", target],
                "traceroute -n -m 15 -w 2 -q 1 %s 2>&1 || tracepath -n -m 15 %s 2>&1"
                % (target, target), 45)
            hops = health.parse_trace(out)
            if hops:
                result = {"ok": True, "kind": "trace", "target": target,
                          "hops": hops}
            else:
                result = {"ok": False,
                          "error": "路由追踪无输出（traceroute/tracepath 可能未安装）"}
        elif kind == "speed":
            if endpoint == "intl" and mode in ("up", "both"):
                up = health.speed_test_up()
                down = health.speed_test_down("intl") if mode == "both" else None
                result = {"ok": up["ok"] or bool(down and down["ok"]),
                          "kind": "speed", "endpoint": "intl",
                          "down": down, "up": up}
            else:
                down = health.speed_test_down(endpoint)
                result = dict(down, kind="speed")
    except Exception as e:  # noqa - 任务线程绝不能炸掉服务
        result = {"ok": False, "error": str(e)[:200]}
    with ND_LOCK:
        job = ND_JOBS.get(job_id)
        if job:
            job["status"] = "done" if result.get("ok") else "failed"
            job["result"] = result
            job["finished_at"] = int(time.time())


def nd_start_job(body):
    """校验并启动一个诊断任务。返回 (job, error, code)。"""
    global ND_LAST_RUN
    kind = str(body.get("kind") or "")
    if kind not in ("ping", "trace", "latency", "speed"):
        return None, "kind 只接受 ping/trace/latency/speed", 400
    target = str(body.get("target") or "").strip()
    endpoint = str(body.get("endpoint") or "domestic")
    mode = str(body.get("mode") or "down")
    if kind in ("ping", "trace", "latency"):
        if not _nd_target_ok(target):
            return None, "目标不在白名单（网关或预设 DNS）", 400
    if kind == "speed":
        if endpoint not in ("domestic", "intl"):
            return None, "endpoint 只接受 domestic/intl", 400
        if mode not in ("down", "up", "both"):
            return None, "mode 只接受 down/up/both", 400
        if endpoint == "domestic" and mode != "down":
            return None, "国内端点只支持下行测速（镜像站不接受上传）", 400
    now = time.monotonic()
    with ND_LOCK:
        # 剪掉过期任务
        for jid in [k for k, j in ND_JOBS.items()
                    if now - j.get("created_m", 0) > ND_JOB_TTL]:
            del ND_JOBS[jid]
        if any(j["status"] == "running" for j in ND_JOBS.values()):
            return None, "已有诊断任务在跑", 409
        if ND_LAST_RUN is not None and now - ND_LAST_RUN < ND_COOLDOWN:
            remain = ND_COOLDOWN - (now - ND_LAST_RUN)
            return None, "冷却中，请 %d 秒后再试" % math.ceil(remain), 429
        ND_SEQ[0] += 1
        job_id = "nd%d" % ND_SEQ[0]
        job = {"id": job_id, "kind": kind, "target": target,
               "endpoint": endpoint, "mode": mode, "status": "running",
               "created_at": int(time.time()), "created_m": now,
               "result": None, "finished_at": None}
        ND_JOBS[job_id] = job
        ND_LAST_RUN = now
    threading.Thread(target=_nd_worker,
                     args=(job_id, kind, target, endpoint, mode),
                     daemon=True).start()
    return job, None, 202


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
        STATE["port"] = args.port

    if not listeners:
        ap.error("--port 与 --sock 至少要有一个（--port 0 表示只走 socket）")

    # v0.3.0：启动时探测 openssl（自动更新验签用）；清 30 天前的重命名日志
    STATE["openssl_available"] = ops.openssl_available()
    if not STATE["openssl_available"]:
        print("NAS Care: 未找到 openssl，一键自动更新已关闭（只给手动安装指引）",
              flush=True)
    try:
        ops.rename_prune_journals(str(DATA))
    except Exception:
        pass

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
