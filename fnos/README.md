# NAS Care · 飞牛 fnOS 应用（fpk）

把仓库根目录的代码打成飞牛私有云（fnOS）可安装的原生应用。

- 应用名：`nas-care`，显示名「NAS Care」
- 类型：`native`（不依赖 Docker，只用 NAS 自带的 `python3`）
- 入口：走飞牛统一网关 `/app/nas-care/`，**不占端口**，外网经 FN Connect 也能打开
- 产物：`dist/nas-care-0.3.1.fpk`
- 开发者 / 发布者：JimFixes（<https://github.com/JimFixes/nas-care>），fork 自 [jhonlinus/nas-dash](https://github.com/jhonlinus/nas-dash)

## 安装

1. 把 `.fpk` 传到 NAS（任意目录）
2. 桌面 →「应用中心」→ 右上角「设置」→「手动安装应用」→ 选文件
3. 安装完成后桌面出现「NAS Care」，点开直接在桌面内打开（同源 iframe）

**默认强制登录认证。** 没配密码时首次启动自动生成随机密码，打在应用日志里；要指定密码就在 `etc/nas-care.env` 里写 `NASDASH_AUTH=user:pass`。

## 目录结构

```
fnos/
├── manifest              # 应用元信息（appname / version / 桌面入口）
├── config/
│   ├── privilege         # run-as: root + 安装器创建的系统用户 nas-care
│   └── resource          # CPU / 内存限制
├── cmd/
│   ├── main              # 生命周期：start / stop / status
│   ├── install_init, install_callback
│   ├── upgrade_init, upgrade_callback
│   ├── config_init, config_callback
│   └── uninstall_init, uninstall_callback
├── app/
│   ├── server/           # 运行时代码（根目录文件的副本：nasdash.py + backup.py
│   │                     #   + alerts.py + index.html + adapters/ + i18n/）
│   └── ui/
│       ├── config        # 桌面图标入口（关键：Socket 型网关）
│       └── images/       # 桌面图标
├── ICON.PNG, ICON_256.PNG
└── dist/                 # 打包产物
```

`app/server/` 里的文件是根目录同名文件的副本。改完核心代码要同步过去再打包——**不要手动 cp**，用仓库根目录的脚本：

```bash
./scripts/build-fpk.sh            # 同步 + SHA 校验 + 打包
./scripts/build-fpk.sh --check-only   # 只同步 + 校验，不打包（CI 也跑这个）
```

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

Socket 型的机制是：应用在 `$TRIM_APPDEST/app.sock`（即 `/vol1/@appcenter/nas-care/app.sock`）上监听 HTTP，飞牛网关 `trim_http_cgi` 先校验登录态，再把 `/app/nas-care/` 的请求转发进来。

因为请求路径带前缀，**应用必须自己剥掉它**。`nasdash.py` 里做了两件事：

- `_strip_gateway_prefix()`：把 `/app/nas-care/api/snapshot` 还原成 `/api/snapshot`；访问 `/app/nas-care`（无尾斜杠）时 302 到 `/app/nas-care/`
- 前端 `BASE` 推导：从 `location.pathname` 里提取 `/app/nas-care`，所有 `fetch` 都带上这个前缀，否则会打到飞牛首页上

网关会注入 `X-Trim-Userid` / `X-Trim-Username` / `X-Trim-Isadmin`。`nasdash.py` **只信任来自 127.0.0.1 的来源**，所以如果外面再套一层公网反代，必须把这三个头清空（见 `deploy/nginx.conf.example`）。

## 运行参数

配置文件 `/vol1/@appconf/nas-care/nas-care.env`（软链到 `/var/apps/nas-care/etc/nas-care.env`），改完重启应用生效：

```bash
NASDASH_PORT=8066                    # TCP 端口；0 = 只走 socket
NASDASH_BIND=0.0.0.0                 # 默认局域网监听 + 强制密码；只给本机反代用改 127.0.0.1
NASDASH_SOCK=$TRIM_APPDEST/app.sock  # 网关 socket；置空则关闭
NASDASH_AUTH=                        # 空 = 首次启动自动生成随机密码（打在日志里）；要指定就写 user:pass
NASDASH_INTERVAL=5                   # 采样间隔秒
NASDASH_DEBUG=0                      # 1 = HTTP 请求写进 var/data/requests.log
```

- 日志：`/var/apps/nas-care/var/nas-care.log`
- 历史与备份数据：`/var/apps/nas-care/var/data/`（升级不丢）
- 程序目录：`/vol1/@appcenter/nas-care/`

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

fpk 本质是一个 gzip tar，成员顺序固定：

```
app.tgz → cmd/… → config/… → ICON.PNG → ICON_256.PNG → manifest
```

用仓库根目录的脚本打包（不要手写打包器，也不要用 fnpack——参数各版本不一）：

```bash
./scripts/build-fpk.sh
```

脚本会处理好三点，否则应用中心会拒装：

1. `manifest` 是 **CRLF** 换行，且最后一行是 `checksum = md5(app.tgz)`；
2. tar 成员的 **MTIME 统一写 2020-01-01**、属主 0/0（构建可复现，两次打包 md5 一致）；
3. tar 成员顺序不能变，`manifest` 必须最后。

打包后脚本会自动校验：包内文件列表、manifest 的 CRLF 与 checksum。

## 升级

改 `nasdash.py` 里的 `VERSION` 后重新打包，直接覆盖安装即可。`cmd/upgrade_*` 只做重启，数据目录 `var/data` 不受影响。
