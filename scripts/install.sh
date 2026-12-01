#!/bin/bash
# NAS Care 一键安装脚本（原生部署：直接跑 python3，不用 Docker）。
#
# 用法：
#   ./scripts/install.sh [--dry-run] [--dir /opt/nas-care] [--version v0.3.0]
#   ./scripts/install.sh --rollback [--dir /opt/nas-care]   # 回滚到上一次安装
#
# 行为：
#   - 下载发布包：先试 Gitee（国内快），失败再试 GitHub；全程不碰
#     raw.githubusercontent.com（国内常年不稳定）。
#   - 不覆盖配置：已有的 data/（备份任务、自动生成的密码）与 .env 原样保留。
#   - 支持回滚：升级前把旧代码备份成 <dir>.bak-<时间戳>，装失败自动还原；
#     --rollback 手动恢复最近一次备份。
#   - 需要 root 吗：不需要。默认装到 /opt/nas-care 需要写权限，改 --dir 可装家目录。
set -euo pipefail

DIR="/opt/nas-care"
VERSION="v0.3.0"
DRY=0
ROLLBACK=0
REPO="JimFixes/nas-care"

while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) DRY=1 ;;
        --dir) DIR="$2"; shift ;;
        --version) VERSION="$2"; shift ;;
        --rollback) ROLLBACK=1 ;;
        -h|--help)
            sed -n '2,20p' "$0"; exit 0 ;;
        *) echo "未知参数：$1（见 --help）" >&2; exit 2 ;;
    esac
    shift
done

run() {  # dry-run 时只打印，不执行
    if [ "$DRY" = 1 ]; then echo "[dry-run] $*"; else "$@"; fi
}
say() { echo "== $*"; }

if [ "$ROLLBACK" = 1 ]; then
    LAST="$(ls -dt "$DIR".bak-* 2>/dev/null | head -1 || true)"
    [ -n "$LAST" ] || { echo "没有找到备份（$DIR.bak-*），无法回滚" >&2; exit 1; }
    say "回滚：用 $LAST 恢复 $DIR"
    run rm -rf "$DIR"
    run cp -a "$LAST" "$DIR"
    say "回滚完成。重启服务：cd $DIR && ./nas-care.sh start（或 systemctl restart nas-care）"
    exit 0
fi

say "NAS Care $VERSION → $DIR"
for c in curl tar python3; do
    command -v "$c" >/dev/null 2>&1 || { echo "缺少依赖：$c" >&2; exit 1; }
done

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
TGZ="$TMP/nas-care.tar.gz"

# Gitee 优先，GitHub 回退（都不用 raw.githubusercontent.com）
URLS="https://gitee.com/$REPO/repository/archive/$VERSION.tar.gz
https://github.com/$REPO/archive/refs/tags/$VERSION.tar.gz"
DL_OK=0
for u in $URLS; do
    say "下载：$u"
    if [ "$DRY" = 1 ]; then echo "[dry-run] curl -fsSL $u -o $TGZ"; DL_OK=1; break; fi
    if curl -fsSL --max-time 60 "$u" -o "$TGZ" && [ -s "$TGZ" ]; then DL_OK=1; break; fi
    echo "下载失败，换下一个源…"
done
[ "$DL_OK" = 1 ] || { echo "两个源都下载失败，请检查网络或版本号" >&2; exit 1; }

if [ "$DRY" = 1 ]; then
    echo "[dry-run] tar -xzf $TGZ -C $TMP"
    echo "[dry-run] 备份旧安装到 $DIR.bak-<时间戳>（如已存在）"
    echo "[dry-run] 安装新代码到 $DIR，保留 data/ 与 .env"
    echo "[dry-run] 写入启动脚本 $DIR/nas-care.sh；如有 systemctl 可选装 nas-care.service"
    exit 0
fi

tar -xzf "$TGZ" -C "$TMP"
SRC="$(find "$TMP" -maxdepth 1 -type d -name "nas-care*" | head -1)"
[ -n "$SRC" ] || { echo "解压后找不到 nas-care 目录" >&2; exit 1; }
[ -f "$SRC/nasdash.py" ] || { echo "发布包里没有 nasdash.py，放弃安装" >&2; exit 1; }

# 升级前备份旧代码（data/ 与 .env 不参与备份，它们原地保留）
BACKUP=""
if [ -d "$DIR" ]; then
    BACKUP="$DIR.bak-$(date +%Y%m%d%H%M%S)"
    say "备份旧安装 → $BACKUP"
    cp -a "$DIR" "$BACKUP"
fi

# 安装：先把新代码铺到临时目录，再整体替换，失败则还原备份
STAGE="$(mktemp -d)"
cp -a "$SRC/." "$STAGE/"
# 保留旧的 data/ 与 .env（新包里没有这些，但防止误删）
for keep in data .env; do
    [ -e "$DIR/$keep" ] && cp -a "$DIR/$keep" "$STAGE/$keep"
done
if ! { rm -rf "$DIR" && mv "$STAGE" "$DIR"; }; then
    echo "安装失败，正在还原备份…" >&2
    [ -n "$BACKUP" ] && { rm -rf "$DIR"; cp -a "$BACKUP" "$DIR"; }
    exit 1
fi

# 启动脚本（前台/后台都行；systemd 用户自己配 service 文件见 docs/install.md）
cat > "$DIR/nas-care.sh" <<'EOS'
#!/bin/bash
# NAS Care 启动脚本。首次启动自动生成登录密码（打印一次，见 data/auth_token）。
cd "$(dirname "$0")"
exec python3 nasdash.py --mode local --port "${NASCARE_PORT:-8066}" \
    --bind "${NASCARE_BIND:-0.0.0.0}" ${NASCARE_AUTH:+--auth "$NASCARE_AUTH"}
EOS
chmod +x "$DIR/nas-care.sh"

say "安装完成：$DIR"
say "启动：cd $DIR && ./nas-care.sh"
say "首次启动没配 NASCARE_AUTH 时，密码打印在终端里，并存 data/auth_token（0600）"
say "备份在 ${BACKUP:-（无，此为首次安装）}"
