# 备份健康

NAS Care 的备份健康模块盯着一个问题：**你的备份是不是真的在跑、真的能恢复。**

备份脚本「说成功了」不等于「能恢复」。所以这里把三种证据分开标：

| 状态 | 含义 | 证据 |
|---|---|---|
| 已报告成功 | 脚本上报过成功，且在预期周期内 | 心跳上报 |
| 文件检查通过 | 目标目录近期确实有新文件 | 只做 `stat`，不读内容 |
| 恢复验证通过 | 你实际做过恢复演练并打卡 | 人工演练打卡 |
| 已过期 | 超过预期周期没上报 | 心跳超时 |
| 报告失败 | 脚本上报了失败 | 心跳上报 |
| 尚未上报 | 登记后一次心跳都没收到 | 无 |

只有「恢复验证通过」才代表备份真的能恢复。

## 登记任务

在面板「备份健康」模块填表登记，或调接口：

```bash
curl -u admin:密码 -X POST http://<NAS-IP>:8066/api/backup/tasks \
  -H "Content-Type: application/json" -H "X-NasCare-CSRF: $CSRF" \
  -d '{"name":"照片备份","target":"/vol1/1000/backup","interval_hours":24,"drill_interval_days":90}'
```

- `name`：任务名（字母/数字/中文/空格/下划线/连字符，1–64 字符）。
- `target`：备份落盘的**绝对路径**（只做 `stat` 检查，不读文件内容）。
- `interval_hours`：预期周期（小时）。超过这个时间没收到成功心跳，任务标红「已过期」。
- `drill_interval_days`：演练周期（天，默认 90）。到了就提示「该做恢复演练了」。

任务存在 `data/backup_tasks.json` 里，重启不丢。

## 心跳上报

备份脚本跑完后上报一次：

```bash
# 先拿 CSRF Token（每次启动会变）
CSRF=$(curl -s -u admin:密码 http://<NAS-IP>:8066/api/csrf \
  | python3 -c "import sys,json;print(json.load(sys.stdin)['csrf'])")

curl -u admin:密码 -X POST http://<NAS-IP>:8066/api/backup/report \
  -H "Content-Type: application/json" -H "X-NasCare-CSRF: $CSRF" \
  -d '{"name":"照片备份","status":"success"}'
```

- `status` 为 `success` 或 `failed`；`failed` 时可以带 `note` 说明原因。
- 也可以在上报时直接声明已验证：`"verified": true`（仅当脚本本身做了恢复校验时才这么写——不要虚报）。
- 上报失败不会影响备份脚本本身（接口返回 4xx 时脚本应继续，不要因此中断备份）。

## 文件新鲜度检查

每次打开备份接口时，NAS Care 会对每个任务的目标目录做一次轻量检查：

- 只 `stat` 文件的修改时间，不读内容、不执行任何命令；
- 最多扫 2000 个文件、6 层深，避免大目录拖垮采样；
- 目标目录近期有新文件 → `file_ok: true`，界面显示「文件检查通过」。

## 恢复演练

演练周期到了，任务会提示「该做恢复演练了」。做法：

1. 从备份里恢复几个文件到临时位置，确认能打开；
2. 回面板点任务旁的「演练打卡」，或调接口：

```bash
curl -u admin:密码 -X POST http://<NAS-IP>:8066/api/backup/drill \
  -H "Content-Type: application/json" -H "X-NasCare-CSRF: $CSRF" \
  -d '{"name":"照片备份"}'
```

打卡后任务状态变成「恢复验证通过」，直到下个演练周期。

## 告警

任务状态变迁时（失败、过期、恢复）会触发一次告警，同一状态不重复发。通道配置见 [README 告警通道](../README.md#告警通道)：通用 Webhook（企业微信/飞书/钉钉/Bark/ntfy）或邮件。

## 接口一览

| 接口 | 方法 | 说明 |
|---|---|---|
| `/api/backup` | GET | 全部任务 + 当前状态（做文件新鲜度检查） |
| `/api/backup/tasks` | POST | 登记任务 |
| `/api/backup/report` | POST | 心跳上报（`name`、`status`、`note?`、`verified?`） |
| `/api/backup/drill` | POST | 演练打卡 |
| `/api/alert/test` | POST | 发一条测试告警 |
| `/api/csrf` | GET | 取 CSRF Token（写入接口都要带 `X-NasCare-CSRF` 头） |

所有接口都要 HTTP Basic 认证；写入接口还要 CSRF Token；`POST` body 上限 64KB。
