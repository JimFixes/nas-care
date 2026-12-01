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

# 体检时才采 inode（不进常规快照；60 秒缓存）
INODE_SCRIPT = r"""
export LC_ALL=C
echo "@@INODE"
df -i -x tmpfs -x devtmpfs -x overlay -x efivarfs -x squashfs -x fuse.gvfsd-fuse 2>/dev/null
echo "@@END"
"""

# 安全基线只读采集（v0.2.0）。全部固定命令，不含用户输入；缺失即跳过对应项。
# 注意：sshd -T 优先（拿生效配置）；拿不到时退回 grep 配置文件再由 health.py
# 按 first-match-wins 解析。/etc/shadow 一律不读。
SECURITY_SCRIPT = r"""
export LC_ALL=C
echo "@@SSHDT"
sshd -T 2>/dev/null || sshd -T -C user=root,host=localhost,addr=127.0.0.1 2>/dev/null
echo "@@SSHDCONF"
for f in /etc/ssh/sshd_config /etc/ssh/sshd_config.d/*.conf; do
  [ -f "$f" ] || continue
  echo "==FILE $f"
  grep -iE '^(PermitRootLogin|PasswordAuthentication|PubkeyAuthentication|PermitEmptyPasswords|KbdInteractiveAuthentication|MaxAuthTries|LoginGraceTime|Port|AllowUsers|AllowGroups|X11Forwarding|AllowTcpForwarding|UsePAM|Match|Include)[[:space:]]' "$f" 2>/dev/null
done
echo "@@PASSWD"
awk -F: '$3==0{print $1}' /etc/passwd 2>/dev/null
echo "@@PASSWDS"
passwd -S -a 2>/dev/null
echo "@@AUTHKEYS"
for u in $(awk -F: '$3==0{print $1}' /etc/passwd 2>/dev/null); do
  h=$(getent passwd "$u" | cut -d: -f6)
  echo "==AK $u $h"
  if [ -f "$h/.ssh/authorized_keys" ]; then grep -cve '^[[:space:]]*(#|$)' "$h/.ssh/authorized_keys" 2>/dev/null || echo 0; else echo none; fi
done
echo "@@GROUPS"
getent group sudo wheel docker adm 2>/dev/null
echo "@@NOPASSWD"
grep -R -h 'NOPASSWD' /etc/sudoers /etc/sudoers.d/ 2>/dev/null | head -5
echo "@@TCP"
cat /proc/net/tcp 2>/dev/null
echo "@@TCP6"
cat /proc/net/tcp6 2>/dev/null
echo "@@FW"
command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | head -1
command -v nft >/dev/null 2>&1 && nft list ruleset 2>/dev/null | wc -l
command -v firewall-cmd >/dev/null 2>&1 && firewall-cmd --state 2>/dev/null
echo "@@LOGIN"
journalctl --since '24 hours ago' --grep 'Failed password|Accepted password|Accepted publickey' --no-pager -o short-unix -n 200 2>/dev/null | tail -100
tail -n 200 /var/log/auth.log 2>/dev/null | grep -E 'Failed password|Accepted (password|publickey)' | tail -100
tail -n 200 /var/log/secure 2>/dev/null | grep -E 'Failed password|Accepted (password|publickey)' | tail -100
echo "@@DMESG"
dmesg -l err,crit,alert,emerg 2>/dev/null | tail -30
echo "@@END"
"""

# 可回收空间只读扫描（v0.2.0）。只统计、不删；目录全部写死，不接受用户路径。
RECLAIM_SCRIPT = r"""
export LC_ALL=C
echo "@@DOCKER"
timeout 15 docker system df --format '{{json .}}' 2>/dev/null
echo "@@JOURNAL"
journalctl --disk-usage 2>/dev/null
echo "@@TMP"
du -sb /tmp 2>/dev/null
find /tmp -xdev -type f -mtime +7 -printf '%s\n' 2>/dev/null | awk '{s+=$1} END {print "OLD7 " s+0}'
echo "@@LOGS"
find /var/log -maxdepth 1 -type f \( -name '*.gz' -o -name '*.1' -o -name '*.old' -o -name '*.log.[0-9]*' \) -printf '%s\n' 2>/dev/null | awk '{s+=$1; n++} END {print "LOGS " s+0 " " n+0}'
echo "@@END"
"""

# 网关 + 邻居表（v0.2.0）。ip neigh 优先，缺失时退回 /proc/net/arp。
ARP_SCRIPT = r"""
export LC_ALL=C
echo "@@GATEWAY"
ip route show default 2>/dev/null | head -1
grep -E '^[a-z0-9]+\s+00000000\s' /proc/net/route 2>/dev/null | head -1
echo "@@ARP"
ip neigh 2>/dev/null
echo "@@ARP2"
cat /proc/net/arp 2>/dev/null
echo "@@END"
"""
