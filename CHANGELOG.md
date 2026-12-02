# 更新日志

## v0.3.1 — 2026-12-02

修复版，只改 SMART 误报一处，其余与 v0.3.0 一致。

### 修复

- **硬盘 SMART 误报（飞牛实机发现）**：`parse_smart` 只认 ATA 硬盘的 `SMART overall-health self-assessment test result` 一句；飞牛系统盘 `/dev/sda`、`/dev/sdb` 是 QEMU 虚拟盘（背后是宿主机 NVMe），走 SCSI，smartctl 报的是另一句 `SMART Health Status: OK`，匹配不上当成 UNKNOWN 直接判最高风险（risk 3），面板连报两条「硬盘风险 · /dev/sda、/dev/sdb」。实测真盘无恙：数据盘 `/dev/sdc` 希捷 4TB（`/vol1`）SMART PASSED，重分配/待映射/不可修复扇区全是 0，温度 39℃；宿主机 NVMe SMART 也是 PASSED。修复三点：① 也认 SCSI 的 `SMART Health Status` 一句；② 读不到自检结论（UNKNOWN）时只留一条说明、不计风险，不再当故障报警；③ SCSI 盘的型号改读 `Vendor` + `Product`（之前读不到显示成 `/dev/sda`）。真故障盘（FAILED、待映射/不可修复扇区）仍按原规则报警，已用 5 组用例覆盖（QEMU OK 不报警、ATA PASSED 不报警、ATA FAILED 报警、SMART 无响应、UNKNOWN 只留说明）。

## v0.3.0 — 2026-12-01

定位变化：**从「只监控、不控制」扩展为「监控 + 受控操作」**。应用部署、系统清理、批量重命名、一键自动更新四个写操作默认全部关闭，按「安全模型」（见 README）守门：总开关默认关、首次开启重输密码、分类独立开关、POST + JSON + X-CSRF-Token、预览 + plan 令牌（5 分钟有效、用一次即失效、内容哈希绑定）、沙箱与白名单、更新必验 Ed25519 签名 + SHA-256、审计日志。

### 新增

- **应用中心**（`docs/apps.md`）：固定目录 6 个应用（Jellyfin 10.10.7、Alist v3.66.0、Vaultwarden 1.37.5、Filebrowser v2.63.23、Memos 26.11.3、Uptime Kuma 1.23.17），固定 image + tag + digest，仓库白名单 docker.io/ghcr.io/lscr.io，禁 latest；只支持首次部署；加速源改写前缀重试，拉后验 RepoDigests（只比 sha256 后缀）；健康检查 60 秒；失败回滚 `docker compose down`（不加 `-v`）+ 删 compose 文件、保留数据目录。
- **文件管理只读**：扫描根目录须在设置里显式添加；Top 50（最小堆）；单任务互斥、单次最长 10 分钟或 500 万条、超限标「结果不完整」；结果落盘缓存 TTL 6 小时；不跟随符号链接、不跨文件系统。
- **服务进程只读**：`ps` Top 20（CPU/内存各一）、`systemctl --failed`、`ss -ltnupH`；cmdline 正则遮蔽密码/token 并截断 200 字符；不给结束进程。
- **系统清理**（`docs/cleanup.md`）：白名单 9 项，三级——安全级默认勾（面板自身缓存、`/tmp` 临时文件、apt 缓存、悬空镜像），确认级默认不勾（未使用镜像、已停容器、悬空卷、容器日志、journald 轮转）；预览 + plan 令牌；确认级须单独打勾确认；实测释放量取 `df avail` 前后差值、负值显示「无法精确统计」；容器日志截断前保留末尾 1000 行 7 天；journald 只 `vacuum-time=7d`；禁 `prune -af --volumes`、禁任意路径、禁删具名卷。
- **批量重命名**：根目录须在设置里显式添加、默认为空则不可用；realpath + commonpath、只同目录改名；五种规则（加前缀、加后缀、替换字符串、按序号、扩展名大小写统一）；预览含批内冲突与链式冲突检测、目录快照执行时核对；两阶段改名；操作日志 jsonl 保留 30 天、撤销校验 inode；导出只给 JSON 清单。
- **小工具箱（纯前端）**：Base64 编解码、哈希（SHA-256/MD5，含纯 JS 实现作回退）、JSON 格式化、Cron 解析下次执行、时间戳换算、UUID 生成；不上传服务器。
- **天气**：服务端请求 + 缓存 30 分钟；只用户填城市后联网、默认关闭；超时 5 秒、响应体上限 100KB、域名白名单；Open-Meteo 数据（CC BY 4.0，见界面署名），失败回退 wttr.in 并标注「备用源」。
- **一键自动更新**（`docs/update.md`）：Ed25519 离线签名 + SHA-256，验签走系统 openssl（启动时探测，不可用则一键更新关闭、只给手动指引）；tag 须匹配 `^v\d+\.\d+\.\d+$` 且高于当前版本（防降级）；下载 URL 固定、跳转 ≤ 3、最大 200MB；校验四步（签名验 manifest → SHA-256 对 manifest → 包内 manifest 校验 → 包内路径检查）；更新前备份保留最近 2 个版本包、失败自动重装旧版；装完轮询版本 + `/api/health` 120 秒；自动检查与一键安装分开、可关闭自动检查。**公钥轮换（2026-12-01）**：v0.3.0 起内置正式发布公钥（此前为 /tmp 一次性测试密钥对的公钥，私钥已删）；正式私钥由豆豆代持，签名发版流程见 docs/update.md。

### 安全

- 读/写接口分离：`/api/ro/*` 只读、`/api/op/*` 写操作；JSON 接口 CSP 收紧（`default-src 'self'; script-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'`，首页 inline JS 仍需 `unsafe-inline`，仅对 JSON 接口收紧）。
- 登录失败指数退避沿用 v0.2.0（滑动窗口 5 分钟 5 次，退避 60 秒 → 5 分钟 → 15 分钟 → 1 小时）。
- 不抄 shuaishuai-nas「默认无密码 / 无 CSRF / 更新不校验」的做法；更新签名方案为 Ed25519 离线签名，不只靠 manifest checksum。

### 未做

- 应用中心不支持已部署应用的升级/重建（只首次部署）；不放 Portainer。
- 清理不提供「删除具名卷」、不提供任意路径删除。

## v0.2.0 — 2026-12-01

在 v0.1.0 的「监控 + 备份健康」基础上，补齐一键体检、安全基线、网络诊断与可回收扫描；登录节流与前端健壮性同步升级。只监控、不控制的红线不变。

### 新增

- **一键体检 + 健康评分**（`GET /api/checkup`）：7 个分组（系统负载、内存、存储容量 + inode、备份健康、SMART、阵列、容器），只用已有快照 + 备份状态，不新增实时命令。评分是扣分制（`deductions` 清单）：异常 −15、注意 −5，`unknown` 不扣分，严重项封顶（SMART 高风险 50、阵列降级 50、备份失败/过期 70）；响应带 `schema_version`、`generated_at`、`snapshot_age`。前端新模块：顶部环形分数 +「仅看问题」筛选，首次打开不自动跑，等用户点按钮。
- **安全基线只读检查**（`GET /api/security`）：优先 `sshd -T` 拿生效配置，无特权时退回谨慎解析器（遵守 Include / first-match / Match 规则）；账号检查扩展（UID 0、`passwd -S -a` 空密码、`authorized_keys` 计数、sudo/NOPASSWD、高权限组）；`ss`/`dmesg` 只返回解析后摘要，不透传原始输出；失败登录按 IP 聚合，「大量失败后同一 IP 出现 Accepted」拉红；挂墙模式只显示分数与问题数。只读，不读 `/etc/shadow`，不改任何配置。
- **网络诊断页**（`POST /api/netdiag/run` + `GET /api/netdiag/job/<id>`）：POST 触发（202 + job id），白名单目标（网关 + 预设 DNS），全局互斥 + 30 秒冷却；延迟优先标准库 socket TCP 443 + DNS 计时；测速分国内（可配置镜像列表、HTTP Range、启动探活、多端点中位数）与国际（Cloudflare、小量）两项，绝不合成一个数；自适应量 + 时间/流量双上限 + 丢弃预热 + 中位数/P90。仅手动触发。另有 `GET /api/netdiag/targets`（白名单）与 `GET /api/netdiag/arp`（邻居表，MAC 末三组掩码，不主动扫描）。
- **清理扫描只读版**（`GET /api/reclaimable`）：`docker system df`、journald、`/tmp`、旧日志，只展示可回收量 + 建议命令文本，不删任何东西。
- **仪表盘卡片增删 + 全屏监控**：卡片注册表扩到 10 个模块，编辑态「＋ 添加卡片」下拉；全屏用 `requestFullscreen()` + kiosk class，Esc 同步退出，iOS 不支持时按钮隐藏；挂墙 CSS 与全屏解耦（两个开关分开）；`localStorage` 版本化 `{"v":2,...}` + 迁移链 + 校验 + 损坏备份到 `.bak` + 重置按钮 + `?reset=1` + `dismissedIds`；全站服务端数据经 `textContent` / 转义落入页面；每卡独立错误边界；隐藏卡片不发请求；401 停止轮询。
- **登录失败节流**：滑动窗口 5 分钟 5 次，渐进退避 60 秒 → 5 分钟 → 15 分钟，上限 1 小时，带 `Retry-After`；IPv6 按 /64 聚合、还原 IPv4-mapped、剥离 zone-id；同一 IP 相同错误凭据去重；锁定期间不校验；失败写日志；无 Authorization 头的首次 401 不计数。另加 `BoundedSemaphore(50)` 与 handler socket 超时 10 秒、`Authorization` 头长度上限 1024。
- **基础架构**：统一命令执行器（固定 `PATH`/`LC_ALL=C`、argv 列表、timeout、输出上限 1MB、每命令独立 try/except + 分段状态）；按数据类型缓存 TTL + single-flight；新接口全走现有认证 + CSRF；`CSP` + `nosniff` 响应头。

### 安全

- 认证与安全基线不降级；新接口全部走同一套认证（Basic + Host 白名单；POST 再加 CSRF + Origin 同源校验）。不抄「默认无密码」「无 CSRF」「单一全局 Token」的做法。
- 所有外部命令用 `subprocess.run(argv 列表)`，不拼 shell 字符串；用户输入先过白名单正则；`find`/`du` 的路径全部写死，不接受用户传路径。
- Web 进程不拿 root、不进 docker 组；无权限的数据项标 skip/unknown，绝不假装通过；不读 `/etc/shadow`；不输出完整日志；硬盘序列号继续默认隐藏。

### 未做（P2，留待定夺）

- 应用中心（一键部署 Docker，自动切国内镜像）。
- 带删除按钮的清理（只读扫描已做，删除操作不做）。
- 自动更新（下载 FPK 后不校验就安装的做法不采纳）。

## v0.1.0 — 2026-11-30

首个公开发布。Fork 自 [jhonlinus/nas-dash](https://github.com/jhonlinus/nas-dash)（MIT），定位从「NAS 状态面板」改成「NAS 状态监控 + 备份健康检查」。

### 新增

- **备份健康模块**：任务登记、心跳上报（`/api/backup/report`）、超时标红；三态区分——已报告成功 / 文件检查通过 / 恢复验证通过；恢复演练到期提醒与打卡。
- **告警解释**：每条告警都写发生了什么、有什么影响、怎么查（`detail` 字段，前端单独渲染）。
- **告警通道**：通用 Webhook（企业微信/飞书/钉钉/Bark/ntfy）+ 邮件 SMTP；只在状态变迁时发一次。P0 不做 Telegram。
- **中英文界面**：`i18n/zh.json` / `i18n/en.json`，右上角语言切换，静态标签走 `data-i18n`、动态字符串走 `t()`。
- **平台分层 `adapters/`**：通用 Linux（`/proc`、`df`、`smartctl`、`docker`）、飞牛 fnOS、群晖（实验性占位）；SMART 设备由 `lsblk` 实时枚举，不再写死。
- **部署**：Docker Compose（国内 apk 镜像源、`.env.example`）、一键安装脚本 `scripts/install.sh`（Gitee 优先、GitHub 回退、`--dry-run`、不覆盖配置、可回滚）、FPK 打包脚本 `scripts/build-fpk.sh`（文件同步 + SHA 校验 + CRLF manifest + checksum + 可复现构建）。
- **CI**：GitHub Actions（Python 编译、API 冒烟测试、i18n 完整性、ShellCheck、FPK 一致性、Docker 构建）。

### 安全

- 默认监听局域网（`0.0.0.0`）+ **强制密码/Token**：不给 `--auth` 时首次启动自动生成随机 Token（打印一次，存 `data/auth_token`，0600）。
- 硬盘序列号默认隐藏（`--redact` 默认开）。
- Host 白名单（防 DNS rebinding），Unix Socket 走飞牛网关时免检。
- 写入接口全部要认证 + CSRF Token；`POST` body 上限 64KB。
- 只监控、不控制：没有任何启停容器、删文件、改配置的接口。
- 数据目录环境变量改名 `NASCARE_DATA`（兼容旧名 `NASDASH_DATA`）。

### 变更

- 品牌：NAS 状态面板 → **NAS Care**（仓库 `JimFixes/nas-care`，FPK 应用名 `nas-care`，网关路径 `/app/nas-care/`）。
- 飞牛 FPK：`manifest` 带 `checksum = md5(app.tgz)`、CRLF、成员顺序固定、可复现构建。
- 反代示例更新：`POST` 只放行 `/api/backup/*` 与 `/api/alert/test`。
