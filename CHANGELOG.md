# 更新日志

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
