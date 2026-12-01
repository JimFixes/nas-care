# 一键体检与安全基线

v0.2.0 新增。只读检查，不改任何配置、不启停任何东西。

## 一键体检（`GET /api/checkup`）

### 触发方式

前端「一键体检」模块点「开始体检」才跑；**首次打开不自动跑**。响应缓存 60 秒（single-flight，同一时刻只算一次）。

### 7 个分组

| 分组 | 检查项 | 数据来源 |
|---|---|---|
| 系统与负载 | 1 分钟负载、CPU 温度 | 已有快照 |
| 内存与交换 | 物理内存、swap | 已有快照 |
| 存储容量 | 各卷用量、**inode 用量** | 已有快照 + `df -i`（体检时才采，60 秒缓存） |
| 备份健康 | 各备份任务状态（替换对方的“可清理垃圾”） | 备份任务状态 |
| SMART | 硬盘健康、重分配/待映射、通电时间 | 已有快照 |
| 阵列 | mdadm 降级、阵列成员 | 已有快照 |
| 容器 | 未运行容器、容器内存占用 | 已有快照 |

### 评分：扣分制

```
分数 = 100 − Σ 扣分（封顶后）
异常（bad） −15， 注意（warn） −5， 正常（ok） 0， 未采集（skip/unknown） 不扣分
```

严重项封顶（单项扣分再多也不超过上限）：

- SMART 高风险：50
- 阵列降级：50
- 备份失败/过期：70

响应里带完整的 `deductions` 清单（每项 id + 扣分 + 原因），前端只展示、不重新算分。

### 响应字段

```json
{
  "schema_version": 1,
  "score": 85,
  "deductions": [{"id": "mem", "points": 15, "reason": "物理内存已用 94.7%"}],
  "caps": [],
  "counts": {"ok": 4, "warn": 0, "bad": 1, "skip": 6},
  "groups": [{"id": "memory", "title": "内存与交换", "items": [
    {"id": "mem", "level": "bad", "summary": "物理内存已用 94.7%",
     "advice": "快用完了：看容器明细里谁占内存最多，先停不重要的。"}
  ]}],
  "generated_at": 1796060855,
  "snapshot_age": 3
}
```

`snapshot_age` 是快照距今的秒数：快照太旧时分数仅供参考。无快照时返回 503。

### 前端

- 顶部环形分数 + 各项计数；「仅看问题」只显示 warn/bad。
- 每项右上角 × 可忽略，忽略的 id 存 `localStorage`（布局 v2 的 `dismissedIds`），重进页面仍隐藏；恢复默认布局可清掉。

## 安全基线（`GET /api/security`）

### 触发方式

安全基线模块首次可见时自动查一次，响应缓存 5 分钟。挂墙模式只显示分数与问题数。

### 检查项

| 组 | 检查 | 说明 |
|---|---|---|
| ssh | SSH 生效配置 | 优先 `sshd -T` 拿生效配置；拿不到（无特权/无 sshd）退回谨慎解析器，遵守 Include / first-match / Match 规则。关注：`PermitRootLogin`、`PasswordAuthentication`、`PermitEmptyPasswords`、`MaxAuthTries`、`Port` |
| accounts | UID 0 账号 | 除 root 外还有 UID 0 即异常 |
| accounts | 空密码 | `passwd -S -a` 全量检查（不读 `/etc/shadow`） |
| accounts | authorized_keys | 每个 UID 0 账号的密钥数量（只计数，不读内容） |
| accounts | sudo / NOPASSWD、高权限组 | `sudo`、`wheel`、`docker`、`adm` 组成员 |
| ports | 监听端口 | `/proc/net/tcp{,6}` 只取 LISTEN；22/80/443/8066 等常见端口放行，其余对外监听标注意 |
| firewall | 防火墙 | ufw / nftables / firewalld 任一启用即通过，否则提醒 |
| logins | 失败登录 | 24 小时内按 IP 聚合；**大量失败后同一 IP 出现 Accepted 拉红**（疑似爆破成功） |
| dmesg | 内核错误 | `dmesg -l err,crit,alert,emerg` 分类计数 + 最多 5 条截断摘要，不透传原始输出 |

### 无权限时怎么办

Web 进程不拿 root、不进 docker 组。采不到的项标 `skip` / `unknown`，**绝不假装通过**：

- `sshd -T` 失败 → 退回配置文件解析；配置文件也读不到 → `ssh:nodata` skip。
- `passwd -S -a` 需要 root → 非 root 运行时该项 skip。
- `dmesg` 受 `kernel.dmesg_restrict` 限制 → skip。
- `docker` 命令不在 docker 组 → 容器相关项 skip。

### 响应字段

```json
{
  "schema_version": 1,
  "counts": {"ok": 5, "warn": 1, "bad": 0, "skip": 2},
  "items": [{"id": "ssh:rootlogin", "group": "ssh", "level": "ok",
             "summary": "root 禁止密码登录", "advice": ""}],
  "login_summary": {"total_failed": 0, "by_ip": {}, "recent": []},
  "dmesg_summary": {"counts": {}, "samples": []},
  "generated_at": 1796060855
}
```

## 可回收空间（`GET /api/reclaimable`）

只读扫描，只展示 + 建议命令文本，**不删任何东西**。模块首次可见时自动扫一次，缓存 30 分钟。

| 来源 | 口径 |
|---|---|
| Docker | `docker system df` 的 Reclaimable（镜像/容器/卷/构建缓存） |
| journald | `journalctl --disk-usage` 超过 150MB 才列 |
| /tmp | 7 天前的文件总和（`find /tmp -xdev -mtime +7`） |
| 旧日志 | `/var/log` 下已轮转的归档（`.gz` / `.1` / `.old` / `.log.[0-9]*`） |

响应：`{"total_bytes": …, "items": [{"id": "docker:Images", "label": "…", "bytes": …, "cmd": "docker system prune -a --volumes", "risk": "…"}], "skipped": [...], "generated_at": …}`。`skipped` 列出因无权限/无命令而跳过的来源。
