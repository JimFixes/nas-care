# 飞牛 fnOS 应用

NAS Care 以原生应用（FPK）形式跑在飞牛 fnOS 上，不依赖 Docker，只用 NAS 自带的 `python3`。

## 安装

1. 下载 `fnos/dist/nas-care-0.1.0.fpk`（见 [Releases](https://github.com/JimFixes/nas-care/releases)）
2. 把 `.fpk` 传到 NAS（任意目录）
3. 飞牛桌面 → 应用中心 → 右上角「设置」→「手动安装应用」→ 选文件
4. 安装完成后桌面出现「NAS Care」，点开直接在桌面内打开（同源 iframe）

## 入口与认证

- 走飞牛统一网关 `/app/nas-care/`，**不占端口**，外网经 FN Connect 也能打开。
- 应用在 `$TRIM_APPDEST/app.sock` 上监听 HTTP，飞牛网关先校验登录态，再把请求转发进来。
- **认证是强制的**：网关登录态通过时免输密码（只信任来自 127.0.0.1 的 `X-Trim-*` 头）；直接访问 8066 端口时需要 Basic 密码。
- 没配密码时，首次启动自动生成随机密码，打在应用日志里，并存 `var/data/auth_token`（0600）。

## 运行参数

配置文件 `/vol1/@appconf/nas-care/nas-care.env`（软链到 `/var/apps/nas-care/etc/nas-care.env`），改完重启应用生效：

```bash
NASDASH_PORT=8066                    # TCP 端口；0 = 只走 socket
NASDASH_BIND=0.0.0.0                 # 默认局域网监听 + 强制密码；只给本机反代用改 127.0.0.1
NASDASH_SOCK=$TRIM_APPDEST/app.sock  # 网关 socket；置空则关闭
NASDASH_AUTH=                        # 空 = 首次启动自动生成；要指定就写 user:pass
NASDASH_INTERVAL=5                   # 采样间隔秒
NASDASH_DEBUG=0                      # 1 = HTTP 请求写进 var/data/requests.log
```

- 日志：`/var/apps/nas-care/var/nas-care.log`
- 历史与备份数据：`/var/apps/nas-care/var/data/`（升级不丢）
- 程序目录：`/vol1/@appcenter/nas-care/`

## 为什么用 Socket 型入口

`app/ui/config` 长这样：

```json
{
  ".url": {
    "nas-care.Application": {
      "title": "NAS Care",
      "icon": "images/icon_{0}.png",
      "type": "iframe",
      "protocol": "",
      "gatewayPrefix": "/app/nas-care",
      "gatewaySocket": "app.sock",
      "url": "/app/nas-care/"
    }
  }
}
```

飞牛有三种入口写法，只有第三种会生成 `/app/<appname>/` 路径：

| 写法 | 结果 | 外网 |
|---|---|---|
| `type: url` + 端口 | `http://NAS-IP:8066` | 打不开 |
| `type: iframe` + `port` + `url` | 「访问端口 8066 / 访问路径 /」 | 打不开 |
| `type: iframe` + `gatewaySocket` + `gatewayPrefix` | 「访问端口（空）/ 访问路径 /app/nas-care」 | 能打开 |

因为请求路径带前缀，**应用必须自己剥掉它**。`nasdash.py` 里做了两件事：

- `_strip_gateway_prefix()`：把 `/app/nas-care/api/snapshot` 还原成 `/api/snapshot`；访问 `/app/nas-care`（无尾斜杠）时 302 到 `/app/nas-care/`
- 前端 `BASE` 推导：从 `location.pathname` 里提取 `/app/nas-care`，所有 `fetch` 都带上这个前缀，否则会打到飞牛首页上

网关会注入 `X-Trim-Userid` / `X-Trim-Username` / `X-Trim-Isadmin`。`nasdash.py` **只信任来自 127.0.0.1 的来源**，所以如果外面再套一层公网反代，必须把这三个头清空（见 `deploy/nginx.conf.example`）。

## 为什么是 native 而不是 docker

程序是几个 Python 文件加一个 HTML，零第三方依赖，也不需要公网镜像仓库；native 体积小、启动快，还能直接读宿主机的 `/sys`、cgroup v2 和 `smartctl`。

`config/privilege` 用 `run-as: root`，因为要读 `/sys/fs/cgroup`、执行 `docker ps` 和 `smartctl`：

```json
{
  "defaults": { "run-as": "root" },
  "username": "nas-care",
  "groupname": "nas-care"
}
```

`username` / `groupname` 是安装器要创建的系统用户，**不能写 `root`**，否则安装直接失败：

```
APP_INSTALL_FAILED_USER_ALREADY_EXISTS
```

## 重新打包

改完核心代码后，用仓库根目录的脚本同步并打包（不要手动 cp）：

```bash
./scripts/build-fpk.sh            # 同步 + SHA 校验 + 打包成 dist/nas-care-<版本>.fpk
./scripts/build-fpk.sh --check-only   # 只同步 + 校验，不打包（CI 也跑这个）
```

同步的文件：`nasdash.py`、`backup.py`、`alerts.py`、`index.html`、`adapters/`、`i18n/`，共 10 个，全部做 SHA256 一致性校验。

fpk 本质是一个 gzip tar，成员顺序固定：

```
app.tgz → cmd/… → config/… → ICON.PNG → ICON_256.PNG → manifest
```

打包脚本会处理好三点，否则应用中心会拒装：

1. `manifest` 是 **CRLF** 换行，且最后一行是 `checksum = md5(app.tgz)`；
2. tar 成员的 **MTIME 统一写 2020-01-01**、属主 0/0（构建可复现，两次打包 md5 一致）；
3. tar 成员顺序不能变，`manifest` 必须最后。

## 升级

改 `nasdash.py` 里的 `VERSION` 后重新打包，直接覆盖安装即可。`cmd/upgrade_*` 只做重启，数据目录 `var/data` 不受影响。
