"""NAS Care 备份健康（最小版，P0）。

定位：只做“观察”，不做备份本身。备份任务由用户自己的备份程序
（rsync / rclone / restic / 飞牛自带备份等）执行，跑完后 curl 一下
面板的心跳接口上报成功；面板只记录、算状态、超时标红。

三态区分（绝不能把“脚本报告成功”显示成“恢复验证通过”）：

- ``ok``            已报告成功：备份程序上报成功，且在预期周期内
- ``file_ok``       文件检查通过：备份产物真实存在且通过基础检查
- ``verified``      恢复验证通过：最近一次真实恢复演练通过
- ``expired``       已过期：超过预期周期没有新的成功上报
- ``failed``        失败：最近一次上报是失败
- ``unknown``       未上报：登记了任务，但从未收到成功上报

恢复演练是“打卡”制：用户做完一次真实恢复测试后在面板点
“我已演练”，面板只记录时间，不验证演练本身——诚实标注。

存储：DATA 目录下的 backup_tasks.json（纯 JSON，无密钥）。
任务名只允许字母/数字/中文/空格/下划线/连字符，目标路径只接受
绝对路径；文件新鲜度检查只做 stat，不执行任何命令。
"""

import json
import os
import re
import time
from pathlib import Path

NAME_RE = re.compile(r"^[\w\u4e00-\u9fa5][\w\u4e00-\u9fa5 \-]{0,63}$")

# 每次新鲜度检查最多扫的文件数与深度，避免大目录拖垮采样
MAX_WALK_FILES = 2000
MAX_WALK_DEPTH = 6


def _path(data_dir):
    return Path(data_dir) / "backup_tasks.json"


def load_tasks(data_dir):
    try:
        data = json.loads(_path(data_dir).read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [t for t in data if isinstance(t, dict) and t.get("name")]
    except Exception:
        pass
    return []


def save_tasks(data_dir, tasks):
    p = _path(data_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(tasks, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    os.replace(tmp, p)


def validate_task(name, target, interval_hours, drill_interval_days=90):
    """返回 (ok, 错误信息)。"""
    if not name or not NAME_RE.match(name):
        return False, "任务名只允许字母、数字、中文、空格、下划线、连字符，1–64 字符"
    if target:
        if not os.path.isabs(target):
            return False, "目标路径必须是绝对路径（或留空只做心跳）"
        if ".." in Path(target).parts:
            return False, "目标路径不能含 .."
    try:
        iv = int(interval_hours)
    except (TypeError, ValueError):
        return False, "预期周期必须是小时数"
    if not 1 <= iv <= 24 * 365:
        return False, "预期周期须在 1 小时到 1 年之间"
    try:
        dd = int(drill_interval_days)
    except (TypeError, ValueError):
        return False, "演练周期必须是天数"
    if not 1 <= dd <= 365:
        return False, "演练周期须在 1 到 365 天之间"
    return True, ""


def register_task(data_dir, name, target="", interval_hours=24,
                  drill_interval_days=90):
    """登记或更新一个备份任务。返回 (task, 错误信息)。"""
    ok, err = validate_task(name, target, interval_hours, drill_interval_days)
    if not ok:
        return None, err
    tasks = load_tasks(data_dir)
    now = int(time.time())
    for t in tasks:
        if t["name"] == name:
            t["target"] = target
            t["interval_hours"] = int(interval_hours)
            t["drill_interval_days"] = int(drill_interval_days)
            save_tasks(data_dir, tasks)
            return t, ""
    task = {
        "name": name,
        "target": target,
        "interval_hours": int(interval_hours),
        "drill_interval_days": int(drill_interval_days),
        "created": now,
        "last_report": 0,
        "last_status": "",
        "last_note": "",
        "file_ok": None,
        "verified": False,
        "verified_ts": 0,
        "drill_last": 0,
        "alerted_state": "",
    }
    tasks.append(task)
    save_tasks(data_dir, tasks)
    return task, ""


def file_freshness(target):
    """检查备份目标的新鲜度。返回 (exists, newest_mtime, files_seen)。

    只做 stat，不执行命令；目录遍历有数量与深度上限。
    """
    if not target:
        return None, 0, 0
    p = Path(target)
    if not p.exists():
        return False, 0, 0
    if p.is_file():
        try:
            return True, int(p.stat().st_mtime), 1
        except OSError:
            return False, 0, 0
    newest, seen = 0, 0
    base_depth = len(p.parts)
    for root, dirs, files in os.walk(p):
        depth = len(Path(root).parts) - base_depth
        if depth > MAX_WALK_DEPTH:
            dirs[:] = []
            continue
        # 跳过缓存/临时目录，避免扫到海量小文件
        dirs[:] = [d for d in dirs if d not in (".cache", ".tmp", "tmp")]
        for fn in files:
            try:
                st = os.stat(os.path.join(root, fn))
            except OSError:
                continue
            seen += 1
            if int(st.st_mtime) > newest:
                newest = int(st.st_mtime)
            if seen >= MAX_WALK_FILES:
                return True, newest, seen
    return True, newest, seen


def compute_status(task, now=None):
    """算出一个任务的当前状态。返回 dict（不写盘）。"""
    now = now or int(time.time())
    interval = int(task.get("interval_hours") or 24) * 3600
    last = int(task.get("last_report") or 0)
    state, label = "unknown", "未上报"
    if task.get("last_status") == "fail":
        state, label = "failed", "失败"
    elif last:
        if now - last > interval:
            state, label = "expired", "已过期"
        elif task.get("verified") and task.get("verified_ts"):
            state, label = "verified", "恢复验证通过"
        elif task.get("file_ok"):
            state, label = "file_ok", "文件检查通过"
        else:
            state, label = "ok", "已报告成功"
    drill_days = int(task.get("drill_interval_days") or 90)
    drill_last = int(task.get("drill_last") or 0)
    drill_due = (now - drill_last > drill_days * 86400) if drill_last else True
    overdue_by = (now - last - interval) if (last and now - last > interval) else 0
    return {
        "name": task["name"],
        "target": task.get("target") or "",
        "interval_hours": int(task.get("interval_hours") or 24),
        "state": state,
        "label": label,
        "last_report": last,
        "last_status": task.get("last_status") or "",
        "last_note": task.get("last_note") or "",
        "file_ok": task.get("file_ok"),
        "verified": bool(task.get("verified")),
        "verified_ts": int(task.get("verified_ts") or 0),
        "drill_due": drill_due,
        "drill_last": drill_last,
        "overdue_seconds": overdue_by,
    }


def report(data_dir, name, status, note="", verified=False):
    """备份脚本跑完后上报。status: success | fail。

    verified=True 表示这次同时做了真实恢复验证（由调用方保证）。
    返回 (task_dict, 错误信息)。
    """
    if status not in ("success", "fail"):
        return None, "status 只接受 success 或 fail"
    tasks = load_tasks(data_dir)
    now = int(time.time())
    for t in tasks:
        if t["name"] == name:
            t["last_report"] = now
            t["last_status"] = status
            t["last_note"] = (note or "")[:200]
            if verified and status == "success":
                t["verified"] = True
                t["verified_ts"] = now
            elif status == "fail":
                t["verified"] = False
            save_tasks(data_dir, tasks)
            return compute_status(t, now), ""
    return None, "任务不存在，先登记任务：%s" % name


def drill(data_dir, name):
    """记录一次恢复演练（用户在面板点“我已演练”）。"""
    tasks = load_tasks(data_dir)
    now = int(time.time())
    for t in tasks:
        if t["name"] == name:
            t["drill_last"] = now
            t["verified"] = True
            t["verified_ts"] = now
            save_tasks(data_dir, tasks)
            return compute_status(t, now), ""
    return None, "任务不存在，先登记任务：%s" % name


def check_all(data_dir, now=None):
    """返回全部任务的当前状态列表，并附带需要告警的状态变迁。

    变迁只针对 failed/expired：从正常态第一次变成失败/过期时
    返回 alert 事件；恢复后 alerted_state 清空，下次再变迁会再报。
    """
    now = now or int(time.time())
    tasks = load_tasks(data_dir)
    out, events = [], []
    changed = False
    for t in tasks:
        st = compute_status(t, now)
        # 文件新鲜度：有目标路径时顺带检查一次（失败不报错，只影响 file_ok）
        if t.get("target") and st["state"] in ("ok", "file_ok", "verified"):
            exists, newest, _ = file_freshness(t["target"])
            if exists and newest:
                if now - newest <= int(t["interval_hours"]) * 3600:
                    if t.get("file_ok") is not True:
                        t["file_ok"] = True
                        changed = True
                    st["file_ok"] = True
                    if st["state"] == "ok":
                        st["state"] = "file_ok"
                        st["label"] = "文件检查通过"
                else:
                    if t.get("file_ok") is not False:
                        t["file_ok"] = False
                        changed = True
                    st["file_ok"] = False
        out.append(st)
        prev = t.get("alerted_state") or ""
        if st["state"] in ("failed", "expired"):
            if prev != st["state"]:
                events.append({"kind": "backup_" + st["state"],
                               "task": st["name"],
                               "detail": st["label"]})
                t["alerted_state"] = st["state"]
                changed = True
        elif prev:
            events.append({"kind": "backup_recovered",
                           "task": st["name"],
                           "detail": "已恢复：" + st["label"]})
            t["alerted_state"] = ""
            changed = True
    if changed:
        save_tasks(data_dir, tasks)
    return out, events
