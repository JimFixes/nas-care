"""NAS Care 平台适配层。

采集逻辑按平台分层，避免在 nasdash.py 里散落 ``if is_fnos: ...``：

- ``adapters.linux``：通用 Linux 采集脚本（/proc、df、smartctl、docker）。
- ``adapters.fnos``：飞牛 fnOS 特有的检测与路径（网关、FPK 目录）。
- ``adapters.synology``：群晖 DSM 检测占位，深度适配是 P1，v0.1 只标实验性。

平台中立的解析函数（parse_*）仍在 nasdash.py。
"""

import os


def detect_platform():
    """返回 'fnos' / 'synology' / 'linux'。"""
    try:
        from adapters.fnos import is_fnos
        if is_fnos():
            return "fnos"
    except Exception:
        pass
    try:
        from adapters.synology import is_synology
        if is_synology():
            return "synology"
    except Exception:
        pass
    return "linux"


def platform_label():
    return {"fnos": "飞牛 fnOS", "synology": "群晖 DSM（实验性）",
            "linux": "通用 Linux"}.get(detect_platform(), "通用 Linux")
