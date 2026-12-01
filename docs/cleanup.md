# 系统清理

> 需先在「操作设置」里开启操作总开关与「系统清理」分类。

## 白名单（只删这 9 类）

| 级别 | 项目 | 默认 | 说明 |
|---|---|---|---|
| 🟢 安全 | 面板自身缓存 `cache_panel` | 勾选 | 面板 `data/` 下的临时缓存 |
| 🟢 安全 | `/tmp` 临时文件 `tmp_nascare` | 勾选 | 仅 `/tmp` 下 `nascare-` / `nas-care-` 前缀文件 |
| 🟢 安全 | apt 缓存 `apt_cache` | 勾选 | `apt-get clean` |
| 🟢 安全 | 悬空镜像 `docker_dangling_images` | 勾选 | `docker image prune -f`（只悬空） |
| 🟡 需确认 | 未使用镜像 `docker_unused_images` | 不勾 | `docker image prune -a -f` |
| 🟡 需确认 | 已停容器 `docker_stopped_containers` | 不勾 | `docker container prune -f` |
| 🟡 需确认 | 悬空卷 `docker_dangling_volumes` | 不勾 | `docker volume prune -f`（只悬空） |
| 🟡 需确认 | 容器日志 `docker_logs` | 不勾 | 截断前保留末尾 1000 行到 `data/log-backup/`，保留 7 天 |
| 🟡 需确认 | 日志轮转 `journald_vacuum` | 不勾 | 只 `journalctl --vacuum-time=7d` |

## 流程

1. 勾选项目 → 预览：逐项列出删除对象与预计可回收量（悬空卷须逐卷列出）。
2. 确认级项目须在页面上单独打勾「我已查看本次删除对象，并确认执行」。
3. 执行：服务端发 5 分钟有效、用一次即失效的 plan 令牌，执行时核对预览内容哈希；确认级缺 `confirmed=true` 拒绝。
4. 结果：实测释放量取 `df -B1 --output=avail` 前后差值；期间有其他写入导致差值为负时显示「无法精确统计」，同时给出命令自述量；累计释放量写 `data/last-cleanup.json`。

## 禁止项

- 禁 `docker system prune -af --volumes`；禁任意路径删除；禁删具名卷。
- 清理与部署/更新同一时间只允许一个任务（全局互斥锁 + 跨进程状态守门）。
