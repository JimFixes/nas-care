# 故障排查

## 打不开面板

- **浏览器报 401**：要输密码。没配 `NASCARE_AUTH` 时，首次启动生成的密码在启动日志里（Docker：`docker compose logs nas-care`；FPK：`/var/apps/nas-care/var/nas-care.log`；直接跑：终端输出），也存 `data/auth_token`（0600）。
- **密码忘了**：删掉 `data/auth_token` 后重启，会重新生成一个（日志里看新的）；或直接用 `--auth user:pass` / `NASCARE_AUTH` 指定。
- **浏览器报 403 forbidden host**：你用的 Host 不在白名单里。回环、`localhost`、内网 IP、`.local`、本机主机名默认放行；别的域名加 `--allowed-hosts`（逗号分隔）。
- **连接被拒绝**：服务没起来。看日志：Docker `docker compose logs nas-care`；systemd `journalctl -u nas-care -f`；FPK `/var/apps/nas-care/var/nas-care.log`。常见原因是端口被占（改 `--port`）或 `python3` 找不到。
- **飞牛网关打开是飞牛首页**：前端 `BASE` 推导失败。确认用 `/app/nas-care/`（带尾斜杠）访问，不要直接打 `http://<NAS-IP>:8066`（除非你配了端口映射）。

## 数据不对

- **SMART 全空**：没装 `smartctl`，或没权限。Docker 里基本不可用，请用 FPK 或原生部署；原生部署需要 root（或给 `smartctl` setuid）。
- **容器全空**：没挂 `docker.sock`（Docker 部署时检查 `docker-compose.yml` 的 volumes），或本机没装 Docker。
- **温度全空**：没装 `lm-sensors`，或主板传感器不支持。`sensors` 命令行有输出、面板没有时，先看服务端日志。
- **卷容量不对**：Docker 里看到的是容器视图，不是宿主。原生/FPK 部署才有真实数据。
- **历史曲线断了**：`data/history.json` 是单文件环形缓冲，重启服务会从文件恢复；文件损坏时自动从空开始，不影响实时数据。

## 备份健康

- **任务一直「尚未上报」**：备份脚本没调通 `/api/backup/report`。先手动 curl 一次（见 [backup-health.md](backup-health.md)），看返回什么：401 是密码错，403 是 CSRF Token 不对（每次启动会变，重新 GET `/api/csrf` 取），400 是参数不对（看返回的 `error`）。
- **任务「已过期」但备份明明跑了**：心跳没发过来，或 `interval_hours` 设得比备份周期短。检查备份脚本最后一步有没有调上报接口。
- **「文件检查通过」一直不出现**：目标目录近期没新文件，或路径填错（必须是备份落盘的绝对路径）。注意：检查只看修改时间，不读内容。
- **演练打卡点不了**：先确认任务已登记（名字必须完全一致），再看浏览器控制台有没有 403（CSRF 过期时刷新页面重试）。

## 告警没收到

- **Webhook 没反应**：先确认配了 `NASCARE_WEBHOOK_URL`（或 `--webhook-url`），再用 `curl -X POST /api/alert/test` 发一条测试（需认证 + CSRF），看返回的 `results` 里 `ok` 还是 `error`。Webhook 超时 5 秒，失败不重试。
- **邮件没收到**：检查 `NASCARE_SMTP_*` 是否配全（HOST、PORT、USER、PASS、FROM、TO），并看邮箱的垃圾箱。密码只进内存，重启服务要重新配。
- **状态变了但没告警**：告警只在状态变迁时发一次，同一状态不重复发；刚登记的任务第一次变迁才会发。

## 其它

- **页面一直刷新/卡死（老 iPad）**：弱设备检测会自动降级（`data-lite`）。如果还卡，把刷新间隔调到 10 秒以上，或换现代浏览器。
- **想报 bug**：带上版本号（面板底部或 `/api/snapshot` 的 `meta.version`）、部署方式、浏览器控制台报错，到 [Issues](https://github.com/JimFixes/nas-care/issues) 提。
