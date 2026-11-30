"""群晖 DSM 平台适配（v0.1 占位，实验性）。

v0.1 只做检测，不做 DSM 深度适配：DSM 的备份任务、存储池、
Container Manager 都有自己的 API/路径，需要真机逐项验证，那是 P1。
通用 Linux 采集层（adapters.linux）在 DSM 上能读到基础指标
（CPU/内存/网络/df），其余模块按缺失处理，不报错。
"""

import os

SYNOLOGY_EXPERIMENTAL = True


def is_synology():
    """是否跑在群晖 DSM 上。"""
    if os.path.exists("/etc/synology-release"):
        return True
    try:
        with open("/proc/sys/kernel/syno_hw_version",
                  encoding="utf-8", errors="replace") as f:
            if f.read().strip():
                return True
    except OSError:
        pass
    return False
