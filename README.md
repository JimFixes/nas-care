# NAS Care

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.8%2B-3776AB.svg)](https://www.python.org/)
[![Dependencies](https://img.shields.io/badge/dependencies-none-brightgreen.svg)](#为什么是它)
[![Platform](https://img.shields.io/badge/platform-Linux-lightgrey.svg)](#兼容性)

**轻量级 NAS 状态监控 + 备份健康检查。** 零第三方依赖、零前端构建，直接读 `/proc`、`/sys`、`df`、`smartctl`、`docker`，5 秒采样，自带历史曲线和告警解释；另有备份健康模块，盯着你的备份是不是真的在跑。附飞牛 fnOS 应用包。

> [English](README.en.md)

> 截图待实机拍摄（[见 #1](https://github.com/JimFixes/nas-care/issues)）。当前界面与上游 `nas-dash` 同源，另有「备份健康」模块与中英文切换。

## 为什么是它

市面上不缺 NAS 监控，缺的是「装完就能用」的那种。这个项目的取舍：

- **不引入任何依赖。** 不需要 Docker、Node、数据库、Prometheus。NAS 上一般都有 `python3`，传几个文件进去就能跑。
- **只读。** 不改系统配置、不写磁盘；唯一的写入是自己目录下的历史数据、备份任务与自动生成的密码。
- **采集开销很低。** 一轮采样约 110 ms CPU；SMART 单独节流（默认 5 分钟一次），不会因为面板把硬盘叫醒。
- **弱设备不卡。** 检测到低内存设备或老 iPad Safari 会自动降级：关毛玻璃、DPR 上限 1.5、默认刷新拉到 5 秒。
- **面板本身可改。** 模块能拖、能调宽、能隐藏，配色和密度可切，配置存在浏览器里，不动服务端。
- **备份健康是头等功能。** 备份脚本「说成功了」不等于「能恢复」——NAS Care 把两者分开标，超时标红，演练到期提醒。

## 功能

| 模块 | 内容 | 数据来源 |
|---|---|---|
| 总览 | CPU 使用率/频率/温度、内存与 swap、网络速率、总容量 | `/proc/stat`、`/proc/meminfo`、`/proc/net/dev`、`df` |
| 负载趋势 | 最近 1 小时 CPU / 内存 / 网络双图 | 服务端环形缓冲（8640 点） |
| 存储卷 | 每个挂载点的用量、可用空间、内部/外接标记 | `df -kP` |
| 硬盘与 SMART | 型号、容量、温度、通电时间、重分配/待映射扇区、健康判定 | `smartctl`（USB 桥自动 `-d sat`，设备由 `lsblk` 实时枚举） |
| 容器 | 运行状态与镜像，**点开看每个容器的 CPU / 内存 / 网络明细** | `docker ps` + cgroup v2 |
| 阵列 / 传感器 | mdadm 阵列状态、主板/CPU/硬盘/NVMe 温度 | `/proc/mdstat`、`sensors` |
| 告警 | swap 吃紧、卷将满、磁盘重分配、温度过高、SMART 未自检等；**每条都写发生了什么、有什么影响、怎么查** | 内置规则，前端排序展示 |
| 备份健康 | 任务登记、心跳上报、超时标红；三态区分：**已报告成功 / 文件检查通过 / 恢复验证通过**；恢复演练到期提醒 | 备份脚本上报 + 目标目录新鲜度检查 |
| 一键体检 | 7 组检查 + 健康评分（扣分制，见 [docs/health-check.md](docs/health-check.md)）；顶部环形分数 +「仅看问题」筛选；手动触发 | 已有快照 + 备份状态 + `df -i` |
| 安全基线 | SSH 生效配置（`sshd -T`）、账号/空密码/密钥、监听端口、防火墙、失败登录聚合、内核错误摘要；只读 | `sshd -T`、`/etc/passwd`、`/proc/net/tcp`、日志 |
| 网络诊断 | 延迟 / Ping / 路由追踪 / 测速（国内 + 国际分开两项）；POST 触发、白名单目标、30 秒冷却 | 标准库 socket、ping、traceroute、HTTP Range |
| 可回收空间 | Docker、journald、`/tmp`、旧日志的可回收量 + 建议命令；**只展示，不删任何东西** | `docker system df`、`journalctl`、`find` |
| 登录节流 | 5 分钟 5 次失败即锁定，渐进退避 60 秒 → 5 分钟 → 15 分钟，上限 1 小时，带 `Retry-After` | 服务端 `Throttle` |

交互方面：

- **布局自由**：拖动模块换位置、循环切换宽度、隐藏，「＋ 添加卡片」下拉恢复隐藏卡片，一键恢复默认；布局存 `localStorage`（v2 格式，损坏自动备份恢复默认）。
- **全屏 / 挂墙**：全屏用浏览器 `requestFullscreen()`（iOS 不支持时隐藏按钮），挂墙只显健康分数与告警；两个开关独立。
- **四套配色**：夜（默认）/ 纸 / 单色 / 玻璃，三档密度；**中英文一键切换**（右上角语言选择）。
- **刷新间隔 1–60 秒**，存在 `localStorage`；后台标签页自动暂停。
- **服务端 ETag / 304**：数据没变就不重传，弱网和低端设备省流量省电。

## 快速开始

### 方式一：Docker Compose（推荐）

```bash
git clone https://github.com/JimFixes/nas-care.git
cd nas-care
cp .env.example .env   # 可选：填 NASCARE_AUTH=user:pass，不填则首次启动自动生成
docker compose up -d
```

打开 `http://<NAS-IP>:8066`。端口默认只绑回环（`127.0.0.1:8066`），要局域网直连改 `docker-compose.yml` 里的映射。首次启动没配密码时，密码打在容器日志里（`docker compose logs nas-care`），也存 `data/auth_token`（0600）。

### 方式二：飞牛 fnOS 应用

1. 下载 `fnos/dist/nas-care-0.3.0.fpk`（见 [Releases](https://github.com/JimFixes/nas-care/releases)）
2. 飞牛桌面 → 应用中心 → 设置 → 手动安装应用 → 选 `.fpk` 文件
3. 桌面出现「NAS Care」，点开即用

它走飞牛统一网关（`/app/nas-care/`），不占端口、外网经 FN Connect 也能打开。细节见 [`docs/fnos.md`](docs/fnos.md)。

### 方式三：一键安装脚本（原生部署）

```bash
git clone https://github.com/JimFixes/nas-care.git
cd nas-care
./scripts/install.sh --dry-run   # 先看它要干什么
./scripts/install.sh              # 装到 /opt/nas-care
cd /opt/nas-care && ./nas-care.sh
```

脚本从 Gitee 优先下载发布包、GitHub 回退（不依赖 `raw.githubusercontent.com`）；升级不覆盖 `data/` 与 `.env`，装失败自动回滚，也支持 `./scripts/install.sh --rollback` 手动回滚。

### 方式四：直接在 NAS 上跑

```bash
git clone https://github.com/JimFixes/nas-care.git
cd nas-care
python3 nasdash.py --mode local --port 8066
```

默认监听 `0.0.0.0:8066` + 强制密码。只给本机反代用时加 `--bind 127.0.0.1`。

### 方式五：本机看远程 NAS

本机（Windows/macOS 都行）只负责显示，采集通过 ssh 在 NAS 上执行：

```bash
python3 nasdash.py --mode ssh --remote 'ssh -o BatchMode=yes root@nas.local {cmd}' --port 8066
```

`--remote` 只要能非交互执行一条命令就行（请用密钥登录，不要用 `sshpass` 明文密码——密码会进命令行历史与进程列表）。

### 方式六：systemd

```bash
sudo install -m 755 nasdash.py /opt/nas-care/nasdash.py
sudo install -m 644 index.html /opt/nas-care/index.html
sudo install -m 644 deploy/nas-care.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now nas-care
```

改端口/参数就改 service 里的 `ExecStart`。

## 备份健康怎么用

1. 在面板「备份健康」模块登记任务：任务名、目标路径（备份落盘的绝对路径）、预期周期（小时）、演练周期（天）。
2. 备份脚本跑完后上报一次心跳（`status` 为 `success` 或 `failed`）：

```bash
# 先拿 CSRF Token（每次启动会变）
CSRF=$(curl -s -u admin:你的密码 http://<NAS-IP>:8066/api/csrf | python3 -c "import sys,json;print(json.load(sys.stdin)['csrf'])")
curl -u admin:你的密码 -X POST http://<NAS-IP>:8066/api/backup/report \
  -H "Content-Type: application/json" -H "X-NasCare-CSRF: $CSRF" \
  -d '{"name":"照片备份","status":"success"}'
```

3. 面板按状态显示任务：
   - **已报告成功**：脚本上报过成功，且在预期周期内；
   - **文件检查通过**：目标目录近期确实有新文件（只做 `stat`，不读内容）；
   - **恢复验证通过**：你实际做过恢复演练并点了「演练打卡」——只有这个状态才代表备份真的能恢复；
   - **已过期 / 报告失败**：超过预期周期没上报，或脚本上报了失败，会标红并可触发告警。
4. 演练周期到了，任务会提示「该做恢复演练了」——恢复几个文件验证能打开，回来点「演练打卡」即可。

完整说明见 [`docs/backup-health.md`](docs/backup-health.md)。

## 告警通道

备份失败/过期/恢复时，NAS Care 可以发告警到你自己的通道（**只在状态变迁时发一次，不刷屏**）：

| 通道 | 配置 |
|---|---|
| 通用 Webhook | 环境变量 `NASCARE_WEBHOOK_URL`（企业微信/飞书/钉钉/Bark/ntfy 都能接，POST JSON），多个用逗号分隔；或启动参数 `--webhook-url` |
| 邮件 | 环境变量 `NASCARE_SMTP_HOST/PORT/USER/PASS/FROM/TO`（支持 STARTTLS），密码只进内存 |

没有 Telegram：大陆 NAS 直连不了 Telegram，强推只会带来大量「连不上 API」的无效工单。测试通道：面板目前没有测试按钮，用 `curl -X POST /api/alert/test`（需认证 + CSRF）发一条测试告警。

## 参数

| 参数 | 默认 | 说明 |
|---|---|---|
| `--mode` | `local` | `local` 读本机；`ssh` 交给 `--remote` 执行 |
| `--remote` | 空 | `ssh` 模式的命令模板，`{cmd}` 是占位符 |
| `--port` | `8066` | TCP 端口，`0` = 不监听 |
| `--bind` | `0.0.0.0` | 监听地址；只给本机反代用写 `127.0.0.1` |
| `--sock` | 空 | 额外监听 Unix Socket（飞牛网关用，如 `$TRIM_APPDEST/app.sock`） |
| `--auth` | 自动生成 | HTTP Basic 认证，格式 `user:pass`；不给则首次启动生成随机 Token（打印一次并存 `data/auth_token`，0600）；也可用环境变量 `NASCARE_AUTH` |
| `--allowed-hosts` | 空 | Host 白名单补充，逗号分隔 |
| `--drop-user` | 空 | 绑定端口后降权到该用户运行（需 root 启动） |
| `--redact` / `--no-redact` | 默认隐藏 | 隐藏硬盘序列号 / 关闭隐藏（不推荐） |
| `--webhook-url` | 空 | 告警 Webhook，可重复 |
| `--smtp-host/port/user/pass/from/to` | 空 | 邮件告警配置（也可走环境变量） |
| `--interval` | `30` | 采样间隔秒（服务端采样，与前端刷新无关） |
| `--no-sample` | 关 | 只读缓存，不主动采集（改前端/截图时用） |
| `--no-gateway-trust` | 关 | 不信任飞牛网关注入的登录态 |
| `--debug` | 关 | 把 HTTP 请求写进 `data/requests.log` |

数据目录用环境变量 `NASCARE_DATA` 指定（兼容旧名 `NASDASH_DATA`），默认是脚本同级的 `data/`（历史曲线 + 最后一次快照 + 备份任务 + 自动生成的密码，重启不丢）。

## 安全

默认配置是「监听局域网 + 强制密码」，也就是**没密码进不来**。再往外暴露之前，请注意：

- **认证是强制的。** 不给 `--auth` / `NASCARE_AUTH` 时首次启动生成随机 Token，打印一次到日志并存 `data/auth_token`（0600）；重启复用，改密码用 `--auth user:pass`。
- **只监控、不控制。** 没有任何启停容器、删文件、改配置的接口；写入接口只有备份任务登记、上报、演练打卡与告警测试，且都要认证 + CSRF Token。**（v0.3.0 起新增「受控操作」：见下文「安全模型」。）**
- **Host 白名单。** 回环、`localhost`、内网 IP、`.local`、本机主机名放行，其余 Host 一律 403（防 DNS rebinding）；Unix Socket 走飞牛网关的不查 Host。
- **序列号默认隐藏**，只在显式 `--no-redact` 时返回。
- **不要直接把面板暴露到公网。** 面板会显示容器名、卷容量、硬盘健康等信息；要从外网访问请走反代 + HTTPS，并在反代层再加一层认证。反代示例见 [`deploy/nginx.conf.example`](deploy/nginx.conf.example)，注意两点：
  - 只放行 `GET`/`POST`，且 `POST` 只用于 `/api/backup/*` 与 `/api/alert/test`；
  - 公网入口必须清空 `X-Trim-*` 三个头，否则任何人都能伪造飞牛网关的登录态。
- **天气数据来源**：天气模块使用 Open-Meteo（https://open-meteo.com/）的数据，CC BY 4.0 署名；只在用户填写城市后才联网，默认关闭。
- **网关信任（`X-Trim-*`）只接受来自 127.0.0.1 的请求**，所以前面挂反代时必须把这三个头清空。

完整安全说明见 [`SECURITY.md`](SECURITY.md)。

### 安全模型（v0.3.0 受控操作）

v0.3.0 起，面板从「只监控、不控制」扩展为「监控 + 受控操作」：应用部署、系统清理、批量重命名、一键自动更新四个写操作，默认全部关闭，按下面这套模型守门。

**风险等级标签**：

| 等级 | 含义 | 覆盖操作 |
|---|---|---|
| 🟢 安全 | 不可逆风险低，可预览、可撤销或可回滚 | 清理里的面板自身缓存、`/tmp` 临时文件、apt 缓存、悬空镜像；批量重命名（两阶段改名 + 30 天操作日志可撤销）；小工具箱（纯前端计算） |
| 🟡 需确认 | 不可逆，执行前必须逐项预览并打勾确认 | 清理里的未使用镜像/已停容器/悬空卷/容器日志/日志轮转 |
| 🔴 高风险 | 影响面板本身或系统 | 一键自动更新（重启面板）、应用部署（新建容器） |

**守门机制**：

- **总开关默认关**：`operations_enabled` 默认 `false`，不开启则所有写操作接口一律 403。首次开启须重输登录密码（只比对密码部分）。
- **预览不守门**：清理预览、重命名预览、文件扫描是只读接口，总开关关闭时仍可预览；只有执行/部署/更新才守门（Jim 2026-12-01 定：预览保持开放）。
- **分类开关**：应用部署、清理、重命名、自动更新各有独立开关，只开需要的。
- **写操作三重校验**：`POST` + `Content-Type: application/json` + `X-CSRF-Token` 头，缺一不可；Origin 须同源。
- **二次确认**：清理与重命名先出预览，拿到 5 分钟有效、用一次即失效的 plan 令牌，执行时核对预览内容哈希；确认级清理项还要在页面上单独打勾确认。
- **沙箱与白名单**：文件扫描与重命名只接受设置里显式添加的根目录，拒绝系统目录与符号链接逃逸；清理只删白名单里的 9 类对象，禁 `prune -af --volumes`、禁任意路径、禁删具名卷；应用部署只用固定目录里的 6 个应用（固定镜像 + tag + digest，仓库白名单 docker.io/ghcr.io/lscr.io），只支持首次部署，失败回滚。
- **更新必验签名**：自动更新的 FPK 须通过 Ed25519 离线签名 + SHA-256 四步校验（签名验 manifest → SHA-256 对 manifest → 包内 manifest 校验 → 包内路径检查），任一步失败不安装；tag 须匹配 `^v\d+\.\d+\.\d+$` 且高于当前版本（防降级）；下载跳转 ≤ 3、最大 200MB。签名私钥绝不进仓库。
- **审计日志**：所有写操作写 `data/audit.log`（JSON Lines，0600，5MB 轮转），无删除接口；每次执行前写命令参数与结果。
- **登录节流**：登录失败滑动窗口 5 分钟 5 次，渐进退避 60 秒 → 5 分钟 → 15 分钟 → 1 小时。
- **操作开启时状态条**：总开关开启后，页面顶部常驻一条状态条，提醒当前处于可写状态。

## 它是怎么工作的

```
            每 N 秒                                 每个请求
 ┌──────────────────────────┐          ┌──────────────────────────┐
 │ bash 采集脚本（一次往返） │          │ /api/snapshot  → 最近快照 │
 │  @@HOST @@MEM @@CPU ...   │  ──────► │ /api/history   → 历史点   │
 │ 解析成 snapshot dict      │  缓存    │ /api/refresh   → 立刻采一次│
 └──────────────────────────┘          │ /api/backup    → 备份状态 │
              │                         │ /api/i18n      → 界面文案 │
              └──────────► data/history.json ────────┘
```

- 采集脚本是**一段 bash**，把各段以 `@@NAME` 分隔输出，Python 侧解析。这样一轮采集只有一次进程往返，`ssh` 模式下尤其明显。
- 平台差异收在 `adapters/` 里：通用 Linux（`/proc`、`df`、`smartctl`、`docker`）、飞牛 fnOS、群晖（实验性）；`nasdash.py` 只留平台中立的解析与 HTTP。
- 容器资源不调 `docker stats`（它有固定 2 秒延迟，容器越多越慢），而是直接读 cgroup v2 的 `cpu.stat` / `memory.current`，成本和容器数量基本无关。
- 前端是原生 JS + Canvas，没有框架、没有构建步骤，`index.html` 直接双击也能看（只是没数据）。
- 弱设备检测：`navigator.deviceMemory <= 2` 或 iOS < 16 时给 `<html>` 加 `data-lite`，关掉 `backdrop-filter`、降 DPR、默认刷新 5 秒。

## 目录结构

```
.
├── nasdash.py              # 服务端：采集 + 解析 + HTTP（零依赖）
├── backup.py               # 备份健康：任务、心跳、三态、演练
├── alerts.py               # 告警通道：通用 Webhook + 邮件
├── health.py               # 体检/安全基线/可回收/网络诊断：纯函数（命令执行器、TTL 缓存、扣分制评分）
├── ops.py                  # 受控操作：应用部署/文件扫描/进程/清理/重命名/天气/自动更新（白名单 + 沙箱 + plan 令牌 + 审计日志）
├── adapters/               # 平台分层：linux.py / fnos.py / synology.py（实验性）
├── i18n/                   # 界面文案：zh.json / en.json
├── index.html              # 前端：布局、图表、主题、备份健康（单文件、零构建）
├── Dockerfile
├── docker-compose.yml
├── .env.example
├── deploy/
│   ├── nas-care.service    # systemd 单元
│   └── nginx.conf.example  # 反代 + 认证 + 清 X-Trim 头
├── scripts/
│   ├── install.sh          # 一键安装（Gitee 优先、--dry-run、可回滚）
│   ├── build-fpk.sh        # 同步文件 + 打包飞牛 FPK
│   ├── ci-i18n-check.py    # CI：i18n 完整性
│   └── ci-smoke-test.py    # CI：API 冒烟测试
├── docs/
│   ├── install.md
│   ├── fnos.md
│   ├── backup-health.md
│   ├── apps.md             # 应用中心（固定目录、digest 校验、回滚）
│   ├── cleanup.md          # 系统清理（白名单三级、plan 令牌）
│   ├── update.md           # 自动更新（Ed25519 签名、SHA-256 四步校验）
│   ├── troubleshooting.md
│   ├── privacy.md
│   └── 1panel.md           # 1Panel 站点结构（native 站点怎么写才在面板里可见）
├── .github/workflows/ci.yml
└── fnos/                   # 飞牛 fnOS 应用工程（fpk）
    ├── manifest
    ├── config/privilege    # run-as: root（读 /sys、cgroup、docker）
    ├── cmd/main            # 生命周期脚本
    ├── app/server/         # 内嵌的 nasdash.py + index.html + adapters/ + i18n/
    ├── app/ui/config       # 桌面入口：Socket 型网关
    └── dist/*.fpk          # 打包产物
```

## 兼容性

- **系统**：任何有 `/proc` 的 Linux（飞牛、群晖、TrueNAS、普通发行版都行）。BSD/macOS 未适配。
- **Python**：3.8+，只用标准库。
- **可选依赖**：`docker`（容器模块）、`smartctl`（SMART 模块）、`sensors`（温度）、`mdadm`（阵列）。缺了对应模块显示为空，不影响其他部分。
- **Windows**：只能跑 `--mode ssh` 看远程 NAS，本机采集依赖 `/proc`。
- **权限**：读 SMART 和 `docker ps` 需要 root（或 docker 组 + `smartctl` setuid）。非 root 也能跑，只是少两块数据；`--drop-user` 可在绑定端口后降权。

## 隐私

不收集用户数据、不加遥测。唯一的写入是自家 `data/` 目录：历史曲线、最后一次快照、备份任务、上报记录、自动生成的密码。告警只发到你自己配的 Webhook/邮箱。详见 [`docs/privacy.md`](docs/privacy.md)。

## 已知限制

- 历史曲线只存在内存 + 单个 JSON 文件里，8640 个采样点（5 秒间隔约 12 小时），不做长期存储。要长期数据请接 Prometheus。
- 告警只有 Webhook 与邮件，没有 Telegram、Bark 推送；想接别的通道可以读 `/api/snapshot` 的 `warnings` 字段自己转发。
- 只支持单机，不做多机聚合。
- 群晖适配是实验性的（占位 `adapters/synology.py`，第一版只保证飞牛 fnOS + 通用 Linux）。
- Docker 里 SMART 与真实卷容量基本不可用，想要完整数据请原生部署或飞牛 FPK。

## 文档

- [安装指南](docs/install.md) · [飞牛 FPK](docs/fnos.md) · [备份健康](docs/backup-health.md) · [一键体检与安全基线](docs/health-check.md) · [网络诊断](docs/netdiag.md) · [应用中心](docs/apps.md) · [系统清理](docs/cleanup.md) · [自动更新](docs/update.md) · [故障排查](docs/troubleshooting.md) · [隐私](docs/privacy.md) · [更新日志](CHANGELOG.md) · [安全](SECURITY.md)

## License

[MIT](LICENSE) © 2026 JhonLinus；NAS Care 由 [JimFixes](https://github.com/JimFixes) 在其基础上继续开发（fork 自 [jhonlinus/nas-dash](https://github.com/jhonlinus/nas-dash)）。
