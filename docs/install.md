# 安装指南

NAS Care 有三种安装方式，按推荐顺序：

| 方式 | 适合 | 数据完整度 |
|---|---|---|
| Docker Compose | 有 Docker 的 Linux / NAS | 部分（SMART、真实卷容量受限） |
| 飞牛 FPK | 飞牛 fnOS | 完整 |
| 原生（install.sh / 直接跑） | 任何有 Python 3.8+ 的 Linux | 完整 |

## Docker Compose

```bash
git clone https://github.com/JimFixes/nas-care.git
cd nas-care
cp .env.example .env   # 可选：填 NASCARE_AUTH=user:pass
docker compose up -d
docker compose logs nas-care   # 没配密码时，这里看自动生成的密码
```

- 打开 `http://<NAS-IP>:8066`。
- 端口默认只绑回环（`127.0.0.1:8066`）；要局域网直连，把 `docker-compose.yml` 里的 `"127.0.0.1:8066:8066"` 改成 `"8066:8066"`。
- 停止：`docker compose down`（数据在 `./data/`，不会丢）。
- 容器里看到的是容器自己的 `/proc`，所以 `pid: host` 是必需的；SMART 与真实卷容量在容器里基本不可用，想要完整数据请用 FPK 或原生部署。

## 飞牛 FPK

见 [fnos.md](fnos.md)。

## 原生安装（一键脚本）

```bash
git clone https://github.com/JimFixes/nas-care.git
cd nas-care
./scripts/install.sh --dry-run   # 先看它要干什么
./scripts/install.sh              # 装到 /opt/nas-care
cd /opt/nas-care && ./nas-care.sh
```

- 下载发布包：Gitee 优先、GitHub 回退，不依赖 `raw.githubusercontent.com`。
- 升级不覆盖 `data/`（备份任务、自动生成的密码）与 `.env`。
- 装失败自动回滚；手动回滚：`./scripts/install.sh --rollback`（恢复最近一次备份）。
- 装到别的目录：`./scripts/install.sh --dir ~/nas-care`。
- 装指定版本：`./scripts/install.sh --version v0.2.0`。

## 直接跑（不用安装）

```bash
git clone https://github.com/JimFixes/nas-care.git
cd nas-care
python3 nasdash.py --mode local --port 8066
```

- 默认监听 `0.0.0.0:8066` + 强制密码；只给本机反代用时加 `--bind 127.0.0.1`。
- 首次启动没配 `NASCARE_AUTH` 时，随机密码打印在终端里，并存 `data/auth_token`（0600）；重启复用，改密码用 `--auth user:pass`。
- 数据目录默认是脚本同级的 `data/`，可用 `NASCARE_DATA` 环境变量改位置。

## systemd

```bash
sudo install -m 755 nasdash.py /opt/nas-care/nasdash.py
sudo install -m 644 index.html /opt/nas-care/index.html
sudo install -m 644 deploy/nas-care.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now nas-care
```

改端口/参数就改 service 里的 `ExecStart`；看日志：`journalctl -u nas-care -f`。

## 反代 + HTTPS

不要直接把面板暴露到公网。请在前面挂反代（Nginx 示例见 `deploy/nginx.conf.example`），并注意：

- 只放行 `GET`/`POST`，且 `POST` 只用于 `/api/backup/*` 与 `/api/alert/test`；
- 公网入口必须清空 `X-Trim-Userid` / `X-Trim-Username` / `X-Trim-Isadmin` 三个头，否则任何人都能伪造飞牛网关的登录态。

## 升级

- Docker：`git pull && docker compose up -d --build`。
- FPK：下载新版 `.fpk` 直接覆盖安装，`var/data` 不受影响。
- install.sh：重新跑 `./scripts/install.sh`（自动备份旧版，失败回滚）。
- 直接跑：`git pull` 后重启进程即可。
