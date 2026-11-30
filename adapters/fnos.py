"""飞牛 fnOS 平台适配。

只放 fnOS 特有的检测与路径。采集本身只读标准 Linux 接口
（见 adapters.linux），不依赖任何 fnOS 私有接口——fnOS 大版本
升级改了私有路径也不影响采集。
"""

import os


def is_fnos():
    """是否跑在飞牛 fnOS 上。

    实测标记（2026-11-30 飞牛真机）：/etc/trim 目录、/vol1/@appcenter
    目录；FPK 运行时还有 TRIM_APPDEST 环境变量。
    注意：/etc/fnos-release、/usr/local/fnos、/opt/fnos 在真机上都不存在，
    别拿它们当判断依据。
    """
    if os.environ.get("TRIM_APPDEST"):
        return True
    for p in ("/etc/trim", "/vol1/@appcenter", "/etc/fnos-release"):
        if os.path.exists(p):
            return True
    return False


def fnos_version():
    """读 fnOS 版本号（读不到返回空串，不报错）。"""
    for p in ("/etc/fnos-release",):
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        return line
        except OSError:
            pass
    return ""


def gateway_socket_default(appdest=None):
    """飞牛统一网关用的 Unix Socket 默认路径。"""
    base = appdest or os.environ.get("TRIM_APPDEST") or ""
    if base:
        return os.path.join(base, "app.sock")
    return ""
