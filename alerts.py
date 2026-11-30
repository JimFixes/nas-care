"""NAS Care 告警通道（P0：通用 Webhook + 邮件）。

Telegram 不在 P0：大陆 NAS 直连不了 Telegram，强推只会带来大量
“连不上 API”的无效工单（见三方会诊结论）。

- Webhook：POST JSON 到用户配置的 URL（企业微信/飞书/钉钉/Bark/ntfy
  都能接，payload 是通用格式），超时 5 秒，失败只记错不重试、不刷屏。
- 邮件：SMTP（支持 STARTTLS），配置全部走环境变量 / 启动参数，
  密码只进内存，绝不写盘、绝不记日志。
- 去重：只在状态变迁时发（备份失败/过期/恢复），同一状态不重复发。
"""

import json
import smtplib
import ssl
import time
import urllib.request
import urllib.error
from email.message import EmailMessage


def config_from_env(env):
    """从环境变量读告警配置。返回 dict。"""
    webhooks = [u.strip() for u in
                (env.get("NASCARE_WEBHOOK_URL") or "").split(",")
                if u.strip()]
    smtp = {}
    if env.get("NASCARE_SMTP_HOST"):
        try:
            smtp = {
                "host": env["NASCARE_SMTP_HOST"],
                "port": int(env.get("NASCARE_SMTP_PORT") or 587),
                "user": env.get("NASCARE_SMTP_USER") or "",
                "password": env.get("NASCARE_SMTP_PASS") or "",
                "from": env.get("NASCARE_SMTP_FROM") or "",
                "to": env.get("NASCARE_SMTP_TO") or "",
                "tls": (env.get("NASCARE_SMTP_TLS") or "1") != "0",
            }
        except ValueError:
            smtp = {}
    return {"webhooks": webhooks, "smtp": smtp}


def send_webhook(url, payload, timeout=5):
    """POST JSON 到一个 Webhook。返回 (ok, 错误信息)。"""
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     "User-Agent": "NAS-Care/0.1"},
            method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if 200 <= r.status < 300:
                return True, ""
            return False, "HTTP %s" % r.status
    except Exception as e:  # noqa - 告警失败不能影响主流程
        return False, str(e)[:200]


def send_email(cfg, subject, body):
    """发一封邮件。返回 (ok, 错误信息)。"""
    if not cfg.get("host") or not cfg.get("to"):
        return False, "SMTP 未配置"
    try:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = cfg.get("from") or cfg.get("user") or "nas-care@localhost"
        msg["To"] = cfg["to"]
        msg.set_content(body)
        if cfg.get("tls"):
            ctx = ssl.create_default_context()
            with smtplib.SMTP(cfg["host"], cfg.get("port") or 587,
                              timeout=10) as s:
                s.starttls(context=ctx)
                if cfg.get("user"):
                    s.login(cfg["user"], cfg.get("password") or "")
                s.send_message(msg)
        else:
            with smtplib.SMTP(cfg["host"], cfg.get("port") or 25,
                              timeout=10) as s:
                if cfg.get("user"):
                    s.login(cfg["user"], cfg.get("password") or "")
                s.send_message(msg)
        return True, ""
    except Exception as e:  # noqa
        return False, str(e)[:200]


def notify(cfg, event):
    """发一条告警到全部已配置通道。event: {kind, task, detail}。

    返回 [{"channel": ..., "ok": bool, "error": ...}]。
    未配置任何通道时返回空列表（不报错——告警默认关闭）。
    """
    if not cfg:
        return []
    kinds = {
        "backup_failed": "【NAS Care】备份失败",
        "backup_expired": "【NAS Care】备份已过期",
        "backup_recovered": "【NAS Care】备份已恢复",
        "test": "【NAS Care】告警测试",
    }
    title = kinds.get(event.get("kind") or "", "【NAS Care】告警")
    body = "%s\n任务：%s\n详情：%s\n时间：%s" % (
        title, event.get("task") or "-",
        event.get("detail") or "-",
        time.strftime("%Y-%m-%d %H:%M:%S"))
    payload = {"title": title, "task": event.get("task") or "",
               "detail": event.get("detail") or "",
               "kind": event.get("kind") or "",
               "time": time.strftime("%Y-%m-%d %H:%M:%S")}
    results = []
    for url in cfg.get("webhooks") or []:
        ok, err = send_webhook(url, payload)
        host = url.split("/")[2] if "://" in url else url
        results.append({"channel": "webhook:" + host,
                        "ok": ok, "error": err})
    if (cfg.get("smtp") or {}).get("host"):
        ok, err = send_email(cfg["smtp"], title, body)
        results.append({"channel": "email", "ok": ok, "error": err})
    return results
