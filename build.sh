#!/bin/bash
# 组装构建上下文并构建镜像。
#   ./build.sh                                    使用已解包的 app/
#   ./build.sh /path/to/*.fpk                     从 fpk 重新解包后再构建
set -euo pipefail
cd "$(dirname "$0")"

VERSION="1.1.31-r2"
IMAGE="hecang01/pengpai-backup:${VERSION}"

if [ "${1:-}" != "" ]; then
    FPK="$1"
    [ -f "$FPK" ] || { echo "找不到 fpk：$FPK" >&2; exit 1; }
    TMP="$(mktemp -d)"
    trap 'rm -rf "$TMP"' EXIT
    echo "解包 $FPK"
    tar xzf "$FPK" -C "$TMP"
    [ -f "$TMP/app.tgz" ] || { echo "fpk 内缺少 app.tgz" >&2; exit 1; }
    rm -rf app
    mkdir -p app
    tar xzf "$TMP/app.tgz" -C app
    cp -a "$TMP/cmd" app/cmd
    cp -a "$TMP/config" app/config 2>/dev/null || true
    cp -a "$TMP/ui" app/ui 2>/dev/null || true
fi

if [ ! -x app/guicang-console-amd64 ] || [ ! -x app/cmd/main ]; then
    echo "构建上下文不完整：需要 app/guicang-console-amd64 与 app/cmd/main" >&2
    exit 1
fi

chmod +x rootfs/entrypoint.sh rootfs/auto_merge.py

echo "构建镜像 $IMAGE"
docker build -t "$IMAGE" .

echo
echo "完成。示例运行："
cat <<EOF
docker run -d --name pengpai-backup \\
  --network host --device /dev/fuse --cap-add SYS_ADMIN --stop-timeout 90 \\
  --restart unless-stopped \\
  -e PUID=99 -e PGID=100 -e APP_USER=pengpai \\
  -e WEB_PORT=8867 -e AUTO_MERGE_CHUNKS=1 \\
  -e TZ=Asia/Shanghai \\
  -v /mnt/user/appdata/pengpai-backup:/data \\
  -v /mnt/user/backup/mi:/vol1/backup \\
  $IMAGE
EOF
