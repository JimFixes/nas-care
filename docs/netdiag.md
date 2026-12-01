# 网络诊断

v0.2.0 新增。只做测量，不改任何配置；测速只在用户手动点「开始诊断」时跑。

## 接口

| 接口 | 方法 | 说明 |
|---|---|---|
| `/api/netdiag/targets` | GET | 诊断目标白名单：实测网关 + 预设 DNS（`223.5.5.5`、`119.29.29.29`、`1.1.1.1`、`8.8.8.8`）。前端下拉框只从这里取 |
| `/api/netdiag/arp` | GET | 邻居表（`ip neigh` 优先，缺失退回 `/proc/net/arp`）；MAC 末三组掩码，不主动扫描 |
| `/api/netdiag/run` | POST | 触发诊断。返回 202 + `job_id` |
| `/api/netdiag/job/<id>` | GET | 取任务结果（`running` / `done` / `failed`） |

## 触发规则

- 必须是 POST + 认证 + CSRF + Origin 同源校验。
- **目标白名单**：`ping` / `trace` / `latency` 只接受网关或预设 DNS，其他目标返回 400。
- **全局互斥**：同一时刻只跑一个任务，第二个返回 409。
- **30 秒冷却**：上次任务结束 30 秒内再触发返回 429。

## 诊断类型

### latency（延迟）

- 目标是网关：`ping -c 4`，取平均往返时延与丢包率。**ping 不可用时**（非 root 运行缺 `CAP_NET_RAW`、或网关禁 ICMP）自动退回标准库 socket TCP 443（常见网关的管理口就在 443），`via` 字段注明 `tcp/443`，`note` 说明是退回。
- 目标是预设 DNS：标准库 `socket` 建 TCP 443 连接（5 次，中位数 + 抖动），另加一次 DNS 解析计时。**不依赖 ping**——很多环境禁 ICMP。
- 返回：`median_ms`、`jitter_ms`、`dns_ms`、`loss_pct`、`via`（`ping` 或 `tcp/443`）。

### ping

`ping -c 4 -W 2`，返回收发数、丢包率与 `rtt`（min/avg/max）。

### trace（路由追踪）

`traceroute -n -m 15 -w 2 -q 1`，无 traceroute 时退回 `tracepath`。返回逐跳 `{hop, ip, ms}`；`*` 表示该跳无响应。

### speed（测速）

**国内与国际是两项，不合成一个数。**

| 端点 | 服务器 | 方式 |
|---|---|---|
| domestic（国内） | 华为云 / 清华 TUNA / 阿里云（启动探活，失效换下一个） | HTTP Range 分段下载，下行 only（镜像站不接受上传） |
| intl（国际） | Cloudflare speed | 小量下载；上行可选（`mode=up` / `both`，国内端点拒绝 `up`/`both`） |

- **自适应量**：先 8MB 探测按墙钟计时估速分档（<50Mbps → 1 流/20MB；<300Mbps → 2 流/50MB；≥300Mbps → 4 流/100MB），单段 < 0.5 秒继续翻倍；时间上限 30 秒、流量上限 100MB。
- **结果**：中位数 + P90 + 平均 + 总字节 + 耗时 + 流数；注明“CPU 弱时测到的是 CPU 而非线路”。
- 测速不走代理：直连镜像站，测的是 NAS 到镜像站的线路。

请求体：

```json
{"kind": "speed", "endpoint": "domestic", "mode": "down"}
{"kind": "latency", "target": "1.1.1.1"}
{"kind": "ping", "target": "192.168.100.1"}
{"kind": "trace", "target": "223.5.5.5"}
```

响应（202）：`{"job_id": "nd1", "status": "running"}`；结果（GET job）：

```json
{"id": "nd1", "kind": "speed", "endpoint": "domestic", "mode": "down",
 "status": "done", "created_at": 1796060977, "finished_at": 1796060994,
 "result": {"ok": true, "endpoint": "domestic", "server": "清华 TUNA",
            "median_mbps": 20.1, "p90_mbps": 20.2, "bytes": 20971520,
            "seconds": 17.5, "streams": 1}}
```

任务保留 10 分钟，过期自动清理。

## 前端

- 类型下拉：延迟 / Ping / 路由追踪 / 测速；选测速时出现端点（国内/国际）与方向（下行/上行/上下行）下拉，国内端点自动禁用上行选项。
- 点「开始诊断」后每 1.5 秒轮询 job，直到 `done` / `failed`。
- 邻居表在模块首次可见时加载一次。
