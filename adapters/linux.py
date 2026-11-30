"""通用 Linux 采集脚本。

这些脚本是固定字符串，不含任何用户输入拼接，直接交给 bash 执行
（local 模式本机跑，ssh 模式 base64 后发远端跑）。脚本本身不区分
飞牛/群晖/普通发行版，只读标准接口：/proc、df、smartctl、docker。

SMART 设备不再写死：脚本内先用 lsblk 枚举全部 disk 类块设备，
lsblk 不可用时才回退到常见设备名。
"""

import re

SAMPLE_SCRIPT = r"""
export LC_ALL=C
echo "@@HOST"
hostname; uname -r; cat /proc/uptime; cat /proc/loadavg; nproc
echo "@@MEM"
grep -E "^(MemTotal|MemFree|MemAvailable|Buffers|Cached|SwapTotal|SwapFree|Shmem|SReclaimable):" /proc/meminfo
echo "@@DF"
df -kP -x tmpfs -x devtmpfs -x overlay -x efivarfs -x squashfs -x fuse.gvfsd-fuse 2>/dev/null
echo "@@RAID"
head -20 /proc/mdstat 2>/dev/null
echo "@@DISK"
lsblk -d -o NAME,MODEL,SIZE,ROTA,TYPE 2>/dev/null
echo "@@TEMP"
sensors 2>/dev/null
echo "@@DOCKER"
timeout 6 docker ps --no-trunc --format "{{.ID}}\t{{.Names}}\t{{.Status}}\t{{.Image}}" 2>/dev/null | head -80
echo "@@CPU"
grep -E "^cpu[0-9 ]" /proc/stat
echo "@@NET"
cat /proc/net/dev
echo "@@END"
"""

# 仅 ssh 模式需要：远端没有共享 /sys，只能让 shell 帮忙读 cgroup
CG_SHELL_SCRIPT = r"""
export LC_ALL=C
echo "@@CGROUP"
for f in /sys/fs/cgroup/system.slice/docker-*.scope; do
  [ -r "$f/cpu.stat" ] || continue
  b=${f##*/}; id=${b#docker-}; id=${id%.scope}
  cu=$(awk '/^usage_usec/{print $2; exit}' "$f/cpu.stat" 2>/dev/null)
  mc=$(cat "$f/memory.current" 2>/dev/null)
  in=$(awk '/^inactive_file/{print $2; exit}' "$f/memory.stat" 2>/dev/null)
  echo "CG $id ${cu:-0} ${mc:-0} ${in:-0}"
done
echo "@@END"
"""

IO_SCRIPT = r"""
export LC_ALL=C
echo "@@CPU"
grep -E "^cpu[0-9 ]" /proc/stat
echo "@@NET"
cat /proc/net/dev
echo "@@END"
"""

# SMART 设备用 lsblk 实时枚举（sd*/nvme*/hd* 等全部 disk 类设备），
# 枚举失败时回退到常见设备名，保证老内核/精简系统也能跑。
SMART_SCRIPT = r"""
export LC_ALL=C
echo "@@SMART"
DEVS=$(lsblk -d -n -o NAME,TYPE 2>/dev/null | awk '$2=="disk"{print "/dev/"$1}')
[ -z "$DEVS" ] && DEVS="/dev/sda /dev/sdb /dev/sdc /dev/sdd /dev/nvme0n1 /dev/nvme1n1"
for d in $DEVS; do
  [ -b "$d" ] || continue
  out=$(smartctl -H -i -A "$d" 2>&1)
  case "$out" in
    *"Unable to detect"*|*"Unknown USB"*|*"unsupported"*)
      out=$(smartctl -H -i -A -d sat "$d" 2>&1) ;;
  esac
  echo "--DEV $d"
  echo "$out"
done
echo "@@END"
"""

# 物理网卡名前缀：systemd 可预测命名 enpXsY（PCI 槽位）、ensX（板载槽位）、
# enoX（板载序号），另加传统 eth、无线 wlan、绑定 bond、USB enx/usb。
# 注意 ens* 必须单列：飞牛真机主网卡就是 ens18，只写 enp/eno 会漏掉它。
PHYS_IF = re.compile(r"^(enp|eno|ens|eth|wlan|bond|enx|usb)")
