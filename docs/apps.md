# 应用中心

> 需先在「操作设置」里开启操作总开关与「应用部署」分类。

## 目录

固定 6 个应用，镜像、tag 与 digest 全部写死在服务端（`ops.py` 的 `APP_CATALOG`），不在前端拼镜像名：

| 应用 | 镜像:tag | 默认宿主机端口 |
|---|---|---|
| Jellyfin | jellyfin/jellyfin:10.10.7 | 8096 |
| Alist | xhofe/alist:v3.66.0 | 5244 |
| Vaultwarden | vaultwarden/server:1.37.5 | 8080 |
| Filebrowser | filebrowser/filebrowser:v2.63.23 | 8081 |
| Memos | neosmemo/memos:26.11.3 | 5230 |
| Uptime Kuma | louislam/uptime-kuma:1.23.17 | 3001 |

- 仓库白名单：`docker.io`、`ghcr.io`、`lscr.io`；禁 `latest`。
- 宿主机端口须在 1024–65535 之间、未被占用（服务端 `ss` 实测），保留端口禁 22/80/443/8006/8066/2026/5666/5667/51820/53。
- **只支持首次部署**：同名项目已存在时拒绝；已部署应用的升级/重建不在本版范围。

## 部署流程

1. 按目录生成 `docker-compose.yml`（dict + 自有 YAML dumper，用户输入只能变成无害字符串）。
2. Compose 结构审计：禁 `privileged` / `cap_add` / `devices` / `pid:` / `network_mode: host` / `docker.sock`；强制 `security_opt: no-new-privileges:true` + `mem_limit` + `pids_limit: 256`；标签 `nascare.managed=1`；项目名 `nascare-` 前缀。
3. 拉镜像：直连失败时按固定加速源改写 image 前缀重试（docker.io：`docker.1ms.run`、`docker.m.daocloud.io`、`dockerproxy.net`；ghcr.io：`ghcr.nju.edu.cn`、`ghcr.m.daocloud.io`）；拉后验 `RepoDigests`，只比 sha256 后缀，不一致删镜像报错；成功后 `docker tag` 回原名。
4. `docker compose up -d`，健康检查 60 秒（容器 running + 宿主机端口可连）。
5. 失败回滚：`docker compose down`（不加 `-v`）+ 删 compose 文件，**保留数据目录**。

部署是异步任务（202 + job id 轮询），同一时间只允许一个部署/清理/更新任务。

## 数据目录

应用数据默认放在 `/vol1/1000/docker/nas-care-apps/<应用>`，可在操作设置里改 `apps_base`（须通过根目录校验，禁系统目录）。
