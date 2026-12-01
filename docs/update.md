# 自动更新

> 需先在「操作设置」里开启操作总开关与「自动更新」分类。自动检查与一键安装分开：自动检查默认开、可关闭；安装永远手动点。

## 校验四步（任一步失败不安装）

1. **签名验 manifest**：Release 资产 `nas-care-X.Y.Z.fpk.manifest.json` 由 Ed25519 离线签名，签名文件 `nas-care-X.Y.Z.fpk.manifest.json.sig`（签名命令：`openssl pkeyutl -sign -inkey 私钥.pem -rawin -in manifest.json -out manifest.json.sig`）；服务端用系统 `openssl pkeyutl -verify -pubin -inkey 公钥.pem -rawin` 验签。注意：Ed25519 是 PureEdDSA，`openssl dgst -sha256 -sign/-verify` 对它报 `Key type not supported`，不可用（2026-12-01 实测）。启动时探测 openssl，不可用则一键更新关闭、只给手动指引。
2. **SHA-256 对 manifest**：下载 FPK 时流式计算 SHA-256，与 manifest 里的值比对。
3. **包内 manifest 校验**：FPK 内 manifest 的 `appname` / `version` 须与目标版本一致。
4. **包内路径检查**：包内无 `..`、无绝对路径、无包外符号链接（防 Zip Slip）。

另有：tag 须匹配 `^v\d+\.\d+\.\d+$` 且高于当前版本（防降级）；下载 URL 固定为 `https://github.com/JimFixes/nas-care/releases/download/vX.Y.Z/nas-care-X.Y.Z.fpk`；跳转 ≤ 3 且每跳校验域名白名单（github.com、objects.githubusercontent.com、release-assets.githubusercontent.com、api.github.com）；最大 200MB。

## 安装流程

1. 检查更新（`GET /api/ro/update/check`，300 秒缓存）→ 发现新版。
2. 下载并校验（`POST /api/op/update/download`）：校验通过才允许下一步。
3. 安装（`POST /api/op/update/install`）：更新前备份当前包，保留最近 2 个版本包；由 detached 子进程执行（`ops.py run-update`），装完轮询版本 + `/api/health` 最长 120 秒；失败自动重装旧版，无旧版包时给手动恢复指引。面板重启期间页面断连属正常，刷新后看版本号。

## 签名发版流程

- **私钥持有**：Ed25519 正式私钥由豆豆代持（Jim 2026-12-01 定），存 `~/workspace/.config/nas-care-signing/release-private.pem`（600 权限）；私钥绝不进仓库、不上 NAS、不进聊天。
- **签名步骤**：发版时在本地离线签名：`openssl pkeyutl -sign -inkey 私钥.pem -rawin -in nas-care-X.Y.Z.fpk.manifest.json -out nas-care-X.Y.Z.fpk.manifest.json.sig`，签名文件与 manifest 一起作为 Release 资产上传。
- **公钥轮换**：v0.3.0 起内置正式公钥（此前为 /tmp 一次性测试密钥对的公钥，私钥已删）；轮换须写进 CHANGELOG。
