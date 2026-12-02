#!/usr/bin/env python3
"""CI：API 冒烟测试。

起一个 --no-sample 的 nasdash.py（回环、固定密码），依次验证：
未认证 401、坏 Host 403、未知接口 404、CSRF 发放、备份任务登记/
上报/演练三态、无 CSRF 的 POST 拒绝、i18n 英文。
用法：python3 scripts/ci-smoke-test.py [--port 18066]
"""
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PORT = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else 18066
BASE = "http://127.0.0.1:%d" % PORT

DATA_DIR = tempfile.mkdtemp(prefix="nas-care-ci-")
env = dict(os.environ, NASCARE_DATA=DATA_DIR)
proc = subprocess.Popen(
    [sys.executable, "nasdash.py", "--no-sample", "--port", str(PORT),
     "--bind", "127.0.0.1", "--auth", "admin:test123"],
    cwd=str(ROOT), env=env,
    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


def req(path, method="GET", data=None, headers=None):
    r = urllib.request.Request(
        BASE + path, method=method,
        data=json.dumps(data).encode() if data is not None else None,
        headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def req_raw(path, method, data_bytes, headers=None):
    r = urllib.request.Request(
        BASE + path, method=method, data=data_bytes,
        headers=headers or {})
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def auth(h=None):
    h = dict(h or {})
    h["Authorization"] = "Basic " + base64.b64encode(b"admin:test123").decode()
    return h


try:
    time.sleep(1.5)
    s, _ = req("/api/snapshot")
    assert s == 401, s
    s, j = req("/api/snapshot", headers=auth())
    assert s == 200, s
    assert j["meta"]["product"] == "NAS Care", j["meta"]
    s, _ = req("/api/snapshot", headers=auth({"Host": "evil.example.com"}))
    assert s == 403, s
    s, _ = req("/api/nope", headers=auth())
    assert s == 404, s
    s, j = req("/api/csrf", headers=auth())
    assert s == 200 and j["csrf"], j
    h = auth({"X-NasCare-CSRF": j["csrf"]})
    s, j = req("/api/backup/tasks", "POST",
               {"name": "ci-test", "target": "/tmp", "interval_hours": 24}, h)
    assert s == 200 and j.get("ok"), (s, j)
    s, j = req("/api/backup/report", "POST",
               {"name": "ci-test", "status": "success"}, h)
    assert j["task"]["state"] == "ok", j
    s, j = req("/api/backup/drill", "POST", {"name": "ci-test"}, h)
    assert j["task"]["state"] == "verified", j
    s, _ = req("/api/backup/tasks", "POST",
               {"name": "ci-test", "target": "/tmp"}, auth())
    assert s == 403, s  # 没 CSRF 头要拒绝
    s, j = req("/api/i18n?lang=en", headers=auth())
    assert s == 200 and j["strings"]["mod.backup"] == "Backup health", j

    # --- v0.2.0：新接口 ---
    # 体检需要快照：手动触发一次采样再等
    s, _ = req("/api/refresh", headers=auth())
    assert s == 200, s
    for _ in range(10):
        time.sleep(1)
        s, j = req("/api/snapshot", headers=auth())
        if s == 200 and j.get("snapshot"):
            break
    assert s == 200 and j.get("snapshot"), j
    s, j = req("/api/checkup", headers=auth())
    assert s == 200, (s, j)
    assert j["schema_version"] == 1 and isinstance(j["score"], int), j
    assert "deductions" in j and "groups" in j and len(j["groups"]) == 7, j
    assert 0 <= j["score"] <= 100, j
    s, j = req("/api/security", headers=auth())
    assert s == 200, (s, j)
    assert j["schema_version"] == 1 and "items" in j, j
    assert "login_summary" in j and "dmesg_summary" in j, j
    s, j = req("/api/reclaimable", headers=auth())
    assert s == 200, (s, j)
    assert "items" in j and "total_bytes" in j, j
    s, j = req("/api/netdiag/targets", headers=auth())
    assert s == 200, (s, j)
    assert j["presets"] and "1.1.1.1" in j["presets"], j
    assert j.get("gateway"), j  # 本机网关应能实测到
    s, j = req("/api/netdiag/arp", headers=auth())
    assert s == 200 and "neighbors" in j, j
    # 非白名单目标拒绝；白名单目标 202 + 轮询到 done
    s, j = req("/api/netdiag/run", "POST",
               {"kind": "ping", "target": "8.8.4.4"}, h)
    assert s == 400, (s, j)
    s, j = req("/api/netdiag/run", "POST",
               {"kind": "latency", "target": "1.1.1.1"}, h)
    assert s == 202 and j.get("job_id"), (s, j)
    jid = j["job_id"]
    for _ in range(20):
        time.sleep(1)
        s, j = req("/api/netdiag/job/" + jid, headers=auth())
        if s == 200 and j.get("status") in ("done", "failed"):
            break
    assert s == 200 and j.get("status") == "done", j
    assert j["result"]["ok"] and j["result"]["median_ms"] is not None, j
    # 网关延迟：走 ping 分支（_nd_target_ok 的网关比对曾因此漏测而出错）
    # 注意：诊断有 30 秒冷却，先等够
    time.sleep(31)
    s, j = req("/api/netdiag/targets", headers=auth())
    assert s == 200 and j.get("gateway"), j
    gw = j["gateway"]
    s, j = req("/api/netdiag/run", "POST",
               {"kind": "latency", "target": gw}, h)
    assert s == 202 and j.get("job_id"), (s, j)
    jid = j["job_id"]
    for _ in range(20):
        time.sleep(1)
        s, j = req("/api/netdiag/job/" + jid, headers=auth())
        if s == 200 and j.get("status") in ("done", "failed"):
            break
    assert s == 200 and j.get("status") in ("done", "failed"), j
    # 云机房的虚拟网关不回 ping、TCP 443 也不通：只断言白名单放行、任务正常结束；
    # 真网关（飞牛实测 192.168.100.1）应返回 done + via ping（或 TCP 443 退回）
    if j.get("status") == "done":
        assert j["result"]["ok"] and j["result"].get("via") in ("ping", "tcp/443"), j
    else:
        assert "ping" in str(j["result"].get("error", "")), j
    # CSP + nosniff 头
    import urllib.request as _u
    with _u.urlopen(_u.Request(BASE + "/api/snapshot", headers=auth()), timeout=5) as resp:
        assert resp.headers.get("Content-Security-Policy"), resp.headers
        assert resp.headers.get("X-Content-Type-Options") == "nosniff", resp.headers

    # --- v0.3.0：受控操作 ---
    # /api/health
    s, j = req("/api/health", headers=auth())
    assert s == 200 and j.get("ok") and j.get("version") == "0.3.1", (s, j)
    assert j.get("ops_enabled") is False, j
    # 只读接口
    s, j = req("/api/ro/settings", headers=auth())
    assert s == 200 and j.get("operations_enabled") is False, (s, j)
    assert j.get("openssl_available") is True, j
    s, j = req("/api/ro/apps", headers=auth())
    assert s == 200 and len(j.get("catalog") or []) == 6, (s, j)
    assert j["catalog"][0].get("id"), j
    s, j = req("/api/ro/cleanup/items", headers=auth())
    assert s == 200 and len(j.get("items") or []) == 9, (s, j)
    s, j = req("/api/ro/procs", headers=auth())
    assert s == 200 and (j.get("procs_top_cpu") or j.get("procs_top_mem")), (s, j)
    assert "listeners" in j and "failed_services" in j, j
    s, j = req("/api/ro/weather", headers=auth())
    assert s == 200 and j.get("error"), (s, j)  # 未设城市
    # 写接口守门：总开关关闭时 cleanup/run、rename/run、apps/deploy、
    # update/download 一律 403（预览/扫描是只读，不守门）
    for path, body in (
        ("/api/op/cleanup/run", {"plan_id": "plan-x",
                                 "items": ["tmp_nascare"]}),
        ("/api/op/rename/run", {"plan_id": "plan-x"}),
        ("/api/op/apps/deploy", {"app_id": "filebrowser",
                                 "host_port": 18081}),
        ("/api/op/update/download",
         {"version": "0.3.1", "url": "https://example.com/x.fpk"}),
    ):
        s, j = req(path, "POST", body, h)
        assert s == 403, (path, s, j)
    # 错误 Content-Type 的 /api/op/* 请求拒绝
    s, j = req_raw("/api/op/settings", "POST",
                   b'{"operations_enabled": true}',
                   {**auth(), "Content-Type": "text/plain",
                    "X-NasCare-CSRF": h["X-NasCare-CSRF"]})
    assert s == 403, (s, j)
    # 开启总开关：错密码 403，对密码 200
    s, j = req("/api/op/settings", "POST",
               {"operations_enabled": True, "password": "wrong"}, h)
    assert s == 403, (s, j)
    s, j = req("/api/op/settings", "POST",
               {"operations_enabled": True, "password": "test123"}, h)
    assert s == 200 and j["settings"]["operations_enabled"] is True, (s, j)
    # 设扫描/重命名根目录 + 四类全开
    scan_root = tempfile.mkdtemp(prefix="nas-care-ci-scan-")
    Path(scan_root, "big.bin").write_bytes(b"x" * (1024 * 1024))
    Path(scan_root, "small.txt").write_text("hello")
    Path(scan_root, "a.txt").write_text("a")
    Path(scan_root, "b.txt").write_text("b")
    s, j = req("/api/op/settings", "POST",
               {"scan_roots": [scan_root], "rename_roots": [scan_root],
                "categories": {"apps": True, "cleanup": True,
                               "rename": True, "update": True}}, h)
    assert s == 200, (s, j)
    assert j["settings"]["scan_roots"] == [scan_root], j
    # 文件扫描：202 → 轮询到 done，Top 50 首项是 big.bin
    s, j = req("/api/op/files/scan", "POST", {"root": scan_root}, h)
    assert s == 202 and j.get("job_id"), (s, j)
    jid = j["job_id"]
    for _ in range(20):
        time.sleep(0.5)
        s, j = req("/api/ro/files/scan/" + jid, headers=auth())
        if s == 200 and j.get("status") in ("done", "failed"):
            break
    assert s == 200 and j.get("status") == "done", j
    assert j["result"]["scanned_files"] >= 4, j
    assert j["result"]["top50"][0]["path"].endswith("big.bin"), j
    assert j["result"]["top50"][0]["size"] == 1024 * 1024, j
    # 清理：tmp_nascare 真删一个文件（dry-run 思路：只清前缀文件）
    tmpfile = Path(tempfile.gettempdir()) / "nascare-ci-smoke-test"
    tmpfile.write_bytes(b"y" * 4096)
    s, j = req("/api/op/cleanup/preview", "POST",
               {"items": ["tmp_nascare"]}, h)
    assert s == 200 and j.get("plan_id"), (s, j)
    assert any(str(tmpfile) in str(it.get("objects") or [])
               for it in j["items"]), j
    plan_id = j["plan_id"]
    s, j = req("/api/op/cleanup/run", "POST",
               {"plan_id": plan_id, "items": ["tmp_nascare"],
                "confirmed": False}, h)
    assert s == 202 and j.get("job_id"), (s, j)
    jid = j["job_id"]
    for _ in range(20):
        time.sleep(0.5)
        s, j = req("/api/ro/job/" + jid, headers=auth())
        if s == 200 and j.get("status") in ("done", "failed"):
            break
    assert s == 200 and j.get("status") == "done", j
    assert not tmpfile.exists(), "tmp_nascare 未删掉测试文件"
    assert j["result"]["results"][0].get("ok"), j
    # 非法清理项拒绝
    s, j = req("/api/op/cleanup/preview", "POST",
               {"items": ["drop_everything"]}, h)
    assert s == 400, (s, j)
    # 重命名：预览 → 执行 → 撤销，全程核对磁盘
    s, j = req("/api/op/rename/preview", "POST",
               {"root": scan_root, "rule": "prefix",
                "params": {"prefix": "2026-"}}, h)
    assert s == 200 and j.get("plan_id"), (s, j)
    assert j["counts"]["ok"] == 4, j
    plan_id = j["plan_id"]
    s, j = req("/api/op/rename/run", "POST", {"plan_id": plan_id}, h)
    assert s == 200 and len(j.get("done") or []) == 4, (s, j)
    assert Path(scan_root, "2026-a.txt").exists(), j
    assert not Path(scan_root, "a.txt").exists(), j
    s, j = req("/api/op/rename/undo", "POST", {"plan_id": plan_id}, h)
    assert s == 200 and len(j.get("undone") or []) == 4, (s, j)
    assert Path(scan_root, "a.txt").exists(), j
    assert not Path(scan_root, "2026-a.txt").exists(), j
    # 应用部署只测参数校验（不真部署）
    s, j = req("/api/op/apps/deploy", "POST",
               {"app_id": "nope", "host_port": 18081}, h)
    assert s == 400, (s, j)
    s, j = req("/api/op/apps/deploy", "POST",
               {"app_id": "filebrowser", "host_port": 80}, h)
    assert s == 400, (s, j)
    s, j = req("/api/op/apps/deploy", "POST",
               {"app_id": "filebrowser", "host_port": 18081}, h)
    assert s in (202, 409), (s, j)  # 无 docker 时 worker 失败也属结构化返回
    if s == 202:
        jid = j["job_id"]
        for _ in range(30):
            time.sleep(1)
            s2, j2 = req("/api/ro/job/" + jid, headers=auth())
            if s2 == 200 and j2.get("status") in ("done", "failed"):
                break
        assert s2 == 200 and j2.get("status") == "failed", j2
        assert "docker" in str(j2.get("result") or ""), j2
    # 更新检查只断言结构化返回（GitHub 限流时也应是结构化错误）
    s, j = req("/api/ro/update/check", headers=auth())
    assert s == 200 and ("latest" in j or "error" in j), (s, j)
    # 更新安装须先校验：未校验直接装 → 400
    s, j = req("/api/op/update/install", "POST",
               {"version": "0.3.1", "path": "/tmp/x.fpk"}, h)
    assert s == 400, (s, j)
    shutil.rmtree(scan_root, ignore_errors=True)

    # --- v0.2.0：登录节流（必须放最后：会把 127.0.0.1 锁 60 秒） ---
    # 5 次不同错误密码 → 第 6 次 429（同一错误凭据去重，所以每次换密码）
    for i in range(5):
        bad = dict(auth())
        bad["Authorization"] = "Basic " + base64.b64encode(
            ("admin:wrong%d" % i).encode()).decode()
        s, _ = req("/api/snapshot", headers=bad)
        assert s == 401, (i, s)
    s, j = req("/api/snapshot", headers=auth())
    assert s == 429, (s, j)
    assert j.get("error") == "too many attempts", j
    print("API 冒烟测试全部通过")
finally:
    proc.terminate()
    shutil.rmtree(DATA_DIR, ignore_errors=True)
