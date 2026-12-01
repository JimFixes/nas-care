#!/usr/bin/env python3
"""飞牛实机冒烟测试（在飞牛本地跑，回环 127.0.0.1:18066）。

前提：/tmp/nas-care-test 里已放好服务端文件，服务器已用
  NASCARE_DATA=/tmp/nas-care-test/data python3 nasdash.py --no-sample \
  --port 18066 --bind 127.0.0.1 --auth admin:<密码>
启动。密码用 --auth 传，不落盘。
用法：python3 feiniu-smoke-test.py --auth admin:xxxx
覆盖：体检/安全基线/可回收/测速、ops 守门、文件扫描（与 du 对数）、
进程页（与 ps 对数）、清理真删、重命名全周期、Filebrowser 真部署
（含 digest 核对与事后拆除）、更新检查与坏包拒绝、节流 429（最后）。
"""
import argparse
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

ap = argparse.ArgumentParser()
ap.add_argument("--auth", required=True)
ap.add_argument("--port", type=int, default=18066)
ap.add_argument("--skip-deploy", action="store_true",
                help="跳过 Filebrowser 真部署")
args = ap.parse_args()

BASE = "http://127.0.0.1:%d" % args.port
TEST = Path("/tmp/nas-care-test")
DATA = TEST / "data"
SCANROOT = TEST / "scanroot"
FB_DIGEST_SUFFIX = "a469ea076d4a1b4b1d86a41d130f2f536cd9da996a2b1fb39c0d7635f9d89b9a"


def sh(cmd, timeout=60):
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                       timeout=timeout)
    return r.returncode, r.stdout.strip(), r.stderr.strip()


def req(path, method="GET", data=None, headers=None):
    r = urllib.request.Request(
        BASE + path, method=method,
        data=json.dumps(data).encode() if data is not None else None,
        headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def auth(h=None):
    h = dict(h or {})
    h["Authorization"] = "Basic " + base64.b64encode(
        args.auth.encode()).decode()
    return h


def poll_job(path, timeout_s, what):
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        time.sleep(1)
        s, j = req(path, headers=auth())
        if s == 200 and j.get("status") in ("done", "failed"):
            return s, j
    raise AssertionError("%s 轮询超时：%s" % (what, path))


print("== 1. 健康 / 体检 / 安全基线 / 可回收 ==")
s, j = req("/api/health", headers=auth())
assert s == 200 and j.get("ok") and j.get("version") == "0.3.0", (s, j)
print("health ok, version", j["version"], "ops_enabled", j["ops_enabled"])
s, j = req("/api/refresh", headers=auth())
assert s == 200, s
for _ in range(10):
    time.sleep(1)
    s, j = req("/api/snapshot", headers=auth())
    if s == 200 and j.get("snapshot"):
        break
assert s == 200 and j.get("snapshot"), j
snap = j["snapshot"]
print("snapshot: host", snap.get("host"), "platform",
      snap.get("platform"), "vol1 使用率",
      (snap.get("volumes") or [{}])[0].get("used_pct"))
s, j = req("/api/checkup", headers=auth())
assert s == 200 and isinstance(j["score"], int), (s, j)
assert len(j["groups"]) == 7 and 0 <= j["score"] <= 100, j
print("checkup score", j["score"], "deductions", len(j["deductions"]))
s, j = req("/api/security", headers=auth())
assert s == 200 and "items" in j, (s, j)
bad = [it for it in j["items"] if it.get("level") == "bad"]
print("security items", len(j["items"]), "bad", len(bad),
      [it.get("id") for it in bad])
s, j = req("/api/reclaimable", headers=auth())
assert s == 200 and "total_bytes" in j, (s, j)
print("reclaimable total", j["total_bytes"])

print("== 2. 网络诊断：延迟 + 测速 ==")
time.sleep(31)  # 清掉上一轮残留的 30 秒冷却
s, j = req("/api/csrf", headers=auth())
assert s == 200 and j["csrf"], j
h = auth({"X-NasCare-CSRF": j["csrf"]})
# 注意：飞牛所在宽带到 1.1.1.1/8.8.8.8 等 DNS anycast 裸 IP 的 TCP 443
# 不通（环境问题，域名方式的境外站如 GitHub 正常），故延迟测网关
s, j = req("/api/netdiag/targets", headers=auth())
assert s == 200 and j.get("gateway"), (s, j)
gw = j["gateway"]
print("网关:", gw)
s, j = req("/api/netdiag/run", "POST",
           {"kind": "latency", "target": gw}, h)
assert s == 202 and j.get("job_id"), (s, j)
s, j = poll_job("/api/netdiag/job/" + j["job_id"], 60, "延迟")
assert j.get("status") == "done", j
print("latency 网关:", j["result"].get("median_ms"), "ms via",
      j["result"].get("via"))
time.sleep(31)  # 诊断 30 秒冷却
s, j = req("/api/netdiag/run", "POST", {"kind": "speed"}, h)
assert s == 202, (s, j)
s, j = poll_job("/api/netdiag/job/" + j["job_id"], 180, "测速")
assert j.get("status") in ("done", "failed"), j
print("speed status", j.get("status"), str(j.get("result"))[:200])

print("== 3. ops 守门 ==")
# 先关掉总开关（脚本重跑时可能已是开启态），再测守门
s, j = req("/api/op/settings", "POST", {"operations_enabled": False}, h)
assert s == 200 and j["settings"]["operations_enabled"] is False, (s, j)
s, j = req("/api/op/cleanup/run", "POST",
           {"plan_id": "plan-x", "items": ["tmp_nascare"]}, h)
assert s == 403, (s, j)
s, j = req("/api/op/settings", "POST",
           {"operations_enabled": True, "password": "wrong"}, h)
assert s == 403, (s, j)
pw = args.auth.split(":", 1)[1]
s, j = req("/api/op/settings", "POST",
           {"operations_enabled": True, "password": pw}, h)
assert s == 200 and j["settings"]["operations_enabled"] is True, (s, j)
print("ops 已开启（重输密码校验通过）")

print("== 4. 文件扫描（与 du 对数）==")
SCANROOT.mkdir(parents=True, exist_ok=True)
(Path(SCANROOT, "big.bin")).write_bytes(b"x" * (5 * 1024 * 1024))
(Path(SCANROOT, "mid.mp4")).write_bytes(b"y" * (1024 * 1024))
(Path(SCANROOT, "small.txt")).write_text("hello nas-care")
rc, out, _ = sh("du -sb %s" % SCANROOT)
du_total = int(out.split()[0])
s, j = req("/api/op/settings", "POST",
           {"scan_roots": [str(SCANROOT)], "rename_roots": [str(SCANROOT)],
            "categories": {"apps": True, "cleanup": True,
                           "rename": True, "update": True}}, h)
assert s == 200, (s, j)
s, j = req("/api/op/files/scan", "POST", {"root": str(SCANROOT)}, h)
assert s == 202 and j.get("job_id"), (s, j)
s, j = poll_job("/api/ro/files/scan/" + j["job_id"], 60, "文件扫描")
assert j.get("status") == "done", j
res = j["result"]
print("扫描文件数", res["scanned_files"], "Top1",
      res["top50"][0]["path"], res["top50"][0]["size"])
assert res["scanned_files"] == 3, res
assert res["top50"][0]["size"] == 5 * 1024 * 1024, res
assert res["top50"][0]["path"].endswith("big.bin"), res
top_sum = sum(it["size"] for it in res["top50"])
assert top_sum == 5 * 1024 * 1024 + 1024 * 1024 + 14, res
print("du -sb:", du_total, "Top50 合计:", top_sum, "（差值为目录本身开销）")
assert du_total >= top_sum and du_total - top_sum < 1024 * 1024, \
    (du_total, top_sum)

print("== 5. 进程页（与 ps 对数）==")
rc, out, _ = sh("ps -eo pid | tail -n +2")
ps_before = {int(x) for x in out.split()}
s, j = req("/api/ro/procs", headers=auth())
assert s == 200 and j.get("procs_top_cpu"), (s, j)
rc, out, _ = sh("ps -eo pid | tail -n +2")
ps_after = {int(x) for x in out.split()}
ps_pids = ps_before | ps_after
top_pids = {p["pid"] for p in j["procs_top_cpu"]}
missing = top_pids - ps_pids
# 允许 ≤2 个瞬时进程（如 ps 自身在快照后即退出）
assert len(missing) <= 2, ("进程页出现 ps 里没有的 pid", missing)
print("进程页 Top", len(j["procs_top_cpu"]), "个，pid 均在 ps 结果内；"
      "失败服务", len(j.get("failed_services") or []),
      "监听端口", len(j.get("listeners") or []))
# cmdline 脱敏：不应出现明文 --password=
for p in j["procs_top_cpu"]:
    assert "--password=" not in (p.get("cmdline") or ""), p

print("== 6. 清理：先预览，再真清 tmp_nascare 一项 ==")
tmpfile = Path(tempfile.gettempdir()) / "nascare-feiniu-test"
tmpfile.write_bytes(b"z" * 8192)
s, j = req("/api/op/cleanup/preview", "POST", {"items": ["tmp_nascare"]}, h)
assert s == 200 and j.get("plan_id"), (s, j)
assert any(str(tmpfile) in str(it.get("objects") or [])
           for it in j["items"]), j
print("预览列出测试文件，预计", j.get("estimated_bytes"), "字节")
rc, before, _ = sh("df -B1 --output=avail /tmp | tail -1")
s, j = req("/api/op/cleanup/run", "POST",
           {"plan_id": j["plan_id"], "items": ["tmp_nascare"],
            "confirmed": False}, h)
assert s == 202 and j.get("job_id"), (s, j)
s, j = poll_job("/api/ro/job/" + j["job_id"], 60, "清理")
assert j.get("status") == "done", j
assert not tmpfile.exists(), "测试文件未被删掉"
r0 = j["result"]["results"][0]
print("清理结果 ok:", r0.get("ok"), "实测释放(df差值):",
      r0.get("freed_bytes"), "命令自述:", r0.get("reported_bytes"),
      "详情:", r0.get("detail"))
assert r0.get("ok"), j
s, j = req("/api/ro/cleanup/last", headers=auth())
assert s == 200 and j.get("last"), (s, j)
print("累计已释放:", j["last"].get("total_freed_bytes"))

print("== 7. 重命名：预览 → 执行 → 撤销 ==")
s, j = req("/api/op/rename/preview", "POST",
           {"root": str(SCANROOT), "rule": "prefix",
            "params": {"prefix": "2026-"}}, h)
assert s == 200 and j.get("plan_id"), (s, j)
assert j["counts"]["ok"] == 3, j
plan_id = j["plan_id"]
s, j = req("/api/op/rename/run", "POST", {"plan_id": plan_id}, h)
assert s == 200 and len(j.get("done") or []) == 3, (s, j)
assert (SCANROOT / "2026-big.bin").exists(), j
assert not (SCANROOT / "big.bin").exists(), j
s, j = req("/api/op/rename/undo", "POST", {"plan_id": plan_id}, h)
assert s == 200 and len(j.get("undone") or []) == 3, (s, j)
assert (SCANROOT / "big.bin").exists(), j
print("重命名 3 个文件 → 执行 → 撤销，全程磁盘核对通过")

print("== 8. 应用中心：Filebrowser 真部署 ==")
if args.skip_deploy:
    print("跳过（--skip-deploy）")
else:
    rc, out, _ = sh("docker compose version 2>&1")
    assert rc == 0, out
    rc, out, _ = sh("docker ps --format '{{.Names}}' | grep -x nascare-filebrowser || true")
    assert not out, "已有同名容器，请先清理"
    s, j = req("/api/op/apps/deploy", "POST",
               {"app_id": "filebrowser", "host_port": 8081}, h)
    assert s == 202 and j.get("job_id"), (s, j)
    s, j = poll_job("/api/ro/job/" + j["job_id"], 300, "Filebrowser 部署")
    print("部署任务状态:", j.get("status"), str(j.get("result"))[:300])
    assert j.get("status") == "done", j
    rc, out, _ = sh("docker ps --format '{{.Names}} {{.Status}}' | grep nascare-filebrowser")
    assert rc == 0 and "Up" in out, out
    print("容器运行中:", out)
    rc, out, _ = sh(
        "docker inspect nascare-filebrowser --format '{{.Image}}'")
    assert rc == 0 and out.startswith("sha256:"), out
    img_id = out.strip()
    rc, out, _ = sh(
        "docker image inspect %s --format '{{json .RepoDigests}}'" % img_id)
    assert rc == 0, out
    assert FB_DIGEST_SUFFIX in out, out
    print("镜像 digest 后缀核对通过:", img_id[:19])
    rc, out, _ = sh("curl -s -o /dev/null -w '%{http_code}' "
                     "http://127.0.0.1:8081/ --max-time 10")
    print("Filebrowser 首页 HTTP:", out)
    assert out in ("200", "302", "301"), out
    # 拆除：down（不加 -v）+ 删数据目录，恢复干净
    app_dir = "/vol1/1000/docker/nas-care-apps/filebrowser"
    rc, out, _ = sh(
        "docker compose -p nascare-filebrowser -f %s/compose.yml down && "
        "rm -rf %s && docker ps -a --format '{{.Names}}' | "
        "grep -x nascare-filebrowser || echo CLEANED" % (app_dir, app_dir))
    assert "CLEANED" in out, out
    assert not Path(app_dir).exists(), app_dir
    print("Filebrowser 已拆除，数据目录已删，无残留")

print("== 9. 自动更新：检查 + 坏包拒绝（不真升级）==")
s, j = req("/api/ro/update/check", headers=auth())
assert s == 200 and ("latest" in j or "error" in j), (s, j)
print("更新检查:", j.get("latest") or j.get("error"))
s, j = req("/api/op/update/download", "POST",
           {"version": "9.9.9",
            "url": "https://github.com/JimFixes/nas-care/releases/"
                   "download/v9.9.9/nas-care-9.9.9.fpk"}, h)
assert s == 202 and j.get("job_id"), (s, j)
s, j = poll_job("/api/ro/job/" + j["job_id"], 120, "坏包下载")
assert j.get("status") == "failed", j
print("不存在的 9.9.9 被拒绝:", str(j.get("result"))[:200])
s, j = req("/api/health", headers=auth())
assert j.get("version") == "0.3.0", j
print("版本仍是 0.3.0，未被升级")

print("== 10. 登录节流（最后）==")
for i in range(5):
    bad = dict(auth())
    bad["Authorization"] = "Basic " + base64.b64encode(
        ("admin:wrong%d" % i).encode()).decode()
    s, _ = req("/api/snapshot", headers=bad)
    assert s == 401, (i, s)
s, j = req("/api/snapshot", headers=auth())
assert s == 429, (s, j)
assert j.get("error") == "too many attempts", j
print("节流 429 通过")

shutil.rmtree(SCANROOT, ignore_errors=True)
print("飞牛实机冒烟测试全部通过")
