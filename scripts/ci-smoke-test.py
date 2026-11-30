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
    print("API 冒烟测试全部通过")
finally:
    proc.terminate()
    shutil.rmtree(DATA_DIR, ignore_errors=True)
