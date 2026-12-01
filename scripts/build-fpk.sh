#!/bin/bash
# NAS Care 飞牛 FPK 打包脚本。
# 作用：把根目录的最新文件同步进 fnos/app/server/（含 adapters/ 与 i18n/），
# 做 SHA256 一致性校验，再重新打包成 fnos/dist/nas-care-<版本>.fpk。
# 用法：./scripts/build-fpk.sh [--check-only]   # --check-only 只同步+校验，不打包
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SRV="$ROOT/fnos/app/server"
DIST="$ROOT/fnos/dist"

VERSION="$(grep -m1 '^VERSION' "$ROOT/nasdash.py" | sed 's/.*"\([0-9.]*\)".*/\1/')"
[ -n "$VERSION" ] || { echo "读不到 nasdash.py 里的 VERSION" >&2; exit 1; }

# 需要同步进 FPK 的文件（相对根目录 → server/ 下的相对路径，1:1）
FILES="nasdash.py backup.py alerts.py health.py ops.py index.html
adapters/__init__.py adapters/linux.py adapters/fnos.py adapters/synology.py
i18n/zh.json i18n/en.json"

echo "== 同步根目录 → fnos/app/server/ =="
for f in $FILES; do
    mkdir -p "$SRV/$(dirname "$f")"
    cp "$ROOT/$f" "$SRV/$f"
done

echo "== SHA256 一致性校验 =="
fail=0
for f in $FILES; do
    a="$(sha256sum "$ROOT/$f" | cut -d' ' -f1)"
    b="$(sha256sum "$SRV/$f" | cut -d' ' -f1)"
    if [ "$a" != "$b" ]; then echo "不一致: $f" >&2; fail=1; else echo "OK  $f"; fi
done
[ "$fail" = 0 ] || exit 1

if [ "${1:-}" = "--check-only" ]; then echo "校验通过（未打包）。"; exit 0; fi

echo "== 打包 FPK =="
mkdir -p "$DIST"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
# app.tgz 内含 server/ ui/ config/ 三个顶层目录（与上游 FPK 结构一致；
# config/ 来自 fnos/config，server/ 已同步最新代码）。
# 时间戳/属主归一化（与 fnpack 产物的确定性一致，避免每次打包校验值都变）。
TAR_OPTS="--mtime=2020-01-01T00:00:00Z --owner=0 --group=0 --numeric-owner"
mkdir -p "$STAGE/app"
cp -r "$ROOT/fnos/app/server" "$ROOT/fnos/app/ui" "$STAGE/app/"
cp -r "$ROOT/fnos/config" "$STAGE/app/config"
(cd "$STAGE/app" && tar $TAR_OPTS -czf "$STAGE/app.tgz" server ui config)
# manifest：仓库里的版本是 LF、无 checksum；打包时追加 checksum 行并转 CRLF
# （checksum = md5(app.tgz)，必须是 manifest 最后一行，飞牛安装器校验用）。
SUM="$(md5sum "$STAGE/app.tgz" | cut -d' ' -f1)"
{ cat "$ROOT/fnos/manifest"; printf 'checksum              = %s\n' "$SUM"; } \
    | sed 's/$/\r/' > "$STAGE/manifest"
# 外层顺序固定（与上游一致）：app.tgz → cmd → config → 图标 → manifest（最后）
cp -r "$ROOT/fnos/cmd" "$ROOT/fnos/config" "$STAGE/"
# 保证 cmd 脚本在包里可执行：经 GitHub API 推送的文件全是 100644（丢了执行位），
# 飞牛安装器要直接执行它们，打包时统一补上（与本地仓库的 755 一致）。
chmod 755 "$STAGE/cmd/"*
cp "$ROOT/fnos/ICON.PNG" "$ROOT/fnos/ICON_256.PNG" "$STAGE/"
OUT="$DIST/nas-care-$VERSION.fpk"
(cd "$STAGE" && tar $TAR_OPTS -czf "$OUT" app.tgz cmd config ICON.PNG ICON_256.PNG manifest)
echo "已生成 $OUT"
echo "== 校验包内容 =="
tar -tzf "$OUT"
echo "-- app.tgz 内的 server 文件 --"
tar -xzOf "$OUT" app.tgz | tar -tzf - | grep -E "^server/(nasdash\.py|backup\.py|alerts\.py|index\.html|adapters/|i18n/)"
echo "-- manifest 校验（CRLF + checksum 对得上 app.tgz）--"
VDIR="$(mktemp -d)"
tar -xzOf "$OUT" manifest > "$VDIR/manifest"
tar -xzOf "$OUT" app.tgz > "$VDIR/app.tgz"
grep -q $'\r$' "$VDIR/manifest" || { echo "manifest 不是 CRLF！" >&2; exit 1; }
VSUM="$(md5sum "$VDIR/app.tgz" | cut -d' ' -f1)"
grep -q "checksum              = $VSUM" "$VDIR/manifest" || { echo "manifest checksum 对不上！" >&2; exit 1; }
rm -rf "$VDIR"
echo "FPK 打包完成：$OUT"
