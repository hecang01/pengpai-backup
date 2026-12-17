#!/bin/bash
# 在非 fnOS 环境（Unraid / 普通 Docker）中托管澎湃备份后端 + fnOS 网关模拟。
# 说明：程序本身要求以非 root 普通用户运行；UI 原本由 fnOS 网关鉴权，这里用
#       nginx 反代 Unix socket 并注入 X-Trim-* 头，外部再套 Basic Auth。
set -euo pipefail

APP_ROOT=/opt/pengpai/app
CMD="$APP_ROOT/cmd/main"

APP_USER="${APP_USER:-pengpai}"
PUID="${PUID:-99}"
PGID="${PGID:-100}"
STATE_DIR="${STATE_DIR:-/data}"
BACKUP_DIR="${BACKUP_DIR:-/vol1/backup}"
WEB_PORT="${WEB_PORT:-8867}"
WEB_USER="${WEB_USER:-admin}"
WEB_PASSWORD="${WEB_PASSWORD:-}"
WEB_ALLOW="${WEB_ALLOW:-10.0.0.0/8 172.16.0.0/12 192.168.0.0/16}"
TZ="${TZ:-Asia/Shanghai}"

log() { printf '%s [pengpai] %s\n' "$(date '+%F %T')" "$*"; }

# ---------- 运行用户 ----------
if ! getent passwd "$APP_USER" >/dev/null 2>&1; then
    if ! getent group "$PGID" >/dev/null 2>&1; then
        groupadd -g "$PGID" "$APP_USER"
    fi
    if command -v useradd >/dev/null 2>&1; then
        useradd -u "$PUID" -g "$PGID" -M -s /usr/sbin/nologin -d "$STATE_DIR" "$APP_USER"
    else
        printf '%s:x:%s:%s::%s:/usr/sbin/nologin\n' "$APP_USER" "$PUID" "$PGID" "$STATE_DIR" >> /etc/passwd
        printf '%s:x:%s:\n' "$APP_USER" "$PGID" >> /etc/group
    fi
fi
APP_UID="$(id -u "$APP_USER")"
APP_GID="$(id -g "$APP_USER")"
# PGID 可能复用系统已有组（如 Debian 的 users=100），此时没有同名组；
# nginx 的 user 指令需要真实的组名，不能想当然用用户名。
APP_GROUP="$(id -gn "$APP_USER")"
if [ "$APP_UID" != "$PUID" ]; then
    log "警告：用户 $APP_USER 已存在且 UID=$APP_UID（请求 PUID=$PUID），以实际 UID 为准"
fi

# ---------- 目录与初始配置 ----------
# 程序是 fnOS 应用，备份目录必须位于 /vol* 存储空间下的子目录（不能是卷根，
# 也不能只是符号链接/嵌套 bind）；因此默认挂载点用 /vol1/backup。
mkdir -p "$STATE_DIR/state" "$STATE_DIR/protocol" \
         "$BACKUP_DIR/storage/backups" \
         /run/pengpai /tmp/nginx/{body,proxy,fastcgi,uwsgi,scgi}

if ! mountpoint -q "$BACKUP_DIR" 2>/dev/null && [ "${ALLOW_UNMOUNTED_BACKUPS:-0}" != "1" ]; then
    log "错误：$BACKUP_DIR 不是挂载点。请把宿主备份目录挂载到 /vol1/backup，例如 -v /mnt/user/xiaomi-backup:/vol1/backup"
    exit 1
fi

# 兼容旧版：把 /backups 前缀迁移到新的 /vol1/backup（数据本身不变）
if [ -s "$STATE_DIR/state/application.json" ]; then
    python3 - "$STATE_DIR/state/application.json" "$BACKUP_DIR" <<'PY'
import json, sys
path, new = sys.argv[1], sys.argv[2].rstrip('/')
old = '/backups'
if new == old:
    raise SystemExit
with open(path, encoding='utf-8') as fh:
    data = json.load(fh)
changed = False
settings = data.get('settings')
if isinstance(settings, dict) and isinstance(settings.get('path'), str):
    value = settings['path']
    if value == old or value.startswith(old + '/'):
        settings['path'] = new + value[len(old):]
        changed = True
roots = data.get('roots')
if isinstance(roots, list):
    updated = []
    for value in roots:
        if isinstance(value, str) and (value == old or value.startswith(old + '/')):
            updated.append(new + value[len(old):])
            changed = True
        else:
            updated.append(value)
    if changed:
        data['roots'] = updated
if changed:
    with open(path, 'w', encoding='utf-8') as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write('\n')
    print('migrated /backups -> ' + new)
PY
fi

if [ ! -s "$STATE_DIR/state/application.json" ]; then
    python3 - "$STATE_DIR/state/application.json" "$BACKUP_DIR/storage/backups" <<'PY'
import json, sys
target = sys.argv[2]
with open(sys.argv[1], 'w', encoding='utf-8') as fh:
    json.dump({'settings': {'path': target}, 'roots': [target]}, fh, ensure_ascii=False, indent=2)
    fh.write('\n')
PY
    log "已生成初始配置：$STATE_DIR/state/application.json -> $BACKUP_DIR/storage/backups"
fi

chown -R "$APP_UID:$APP_GID" "$STATE_DIR" 2>/dev/null || log "警告：无法 chown $STATE_DIR"
chown "$APP_UID:$APP_GID" "$BACKUP_DIR" "$BACKUP_DIR/storage" "$BACKUP_DIR/storage/backups" 2>/dev/null \
    || log "警告：无法 chown $BACKUP_DIR（请确认 PUID/PGID 对备份目录有写权限）"
chown -R "$APP_UID:$APP_GID" /run/pengpai /tmp/nginx 2>/dev/null || true
# main 会把管理 socket 建在 TRIM_APPDEST 下，因此程序目录本身需对该用户可写（子文件保持 root 只读）
chown "$APP_UID:$APP_GID" "$APP_ROOT" 2>/dev/null || true

# ---------- 环境变量（fnOS 应用运行时契约） ----------
export TRIM_APPDEST="$APP_ROOT"
export TRIM_PKGVAR="$STATE_DIR"
export TRIM_USERNAME="$APP_USER"
export TRIM_DATA_SHARE_PATHS="$BACKUP_DIR"
export TRIM_DATA_ACCESSIBLE_PATHS="$BACKUP_DIR"
export TRIM_TEMP_LOGFILE="$STATE_DIR/install.log"
export GUICANG_FPK_INSTALLATION=1
export PYTHONDONTWRITEBYTECODE=1
export HOME="$STATE_DIR"
export TZ
export BACKUP_DIR STATE_DIR WEB_PORT WEB_USER WEB_PASSWORD WEB_ALLOW PUID PGID

AUTO_MERGE_SCRIPT=/usr/local/bin/auto_merge.py
AUTO_PID=""

start_auto_merge() {
    case "${AUTO_MERGE_CHUNKS:-1}" in
        0|false|FALSE|no|NO|off|OFF)
            log "自动合并分片已禁用（AUTO_MERGE_CHUNKS=${AUTO_MERGE_CHUNKS}）"
            return
            ;;
    esac
    if [ ! -x "$AUTO_MERGE_SCRIPT" ]; then
        log "警告：找不到自动合并分片脚本 $AUTO_MERGE_SCRIPT"
        return
    fi
    run_as_app python3 -u "$AUTO_MERGE_SCRIPT" &
    AUTO_PID=$!
    log "自动合并分片服务已启动（pid=$AUTO_PID）"
}

run_as_app() {
    setpriv --reuid="$APP_UID" --regid="$APP_GID" --clear-groups -- "$@"
}

# ---------- nginx 网关（注入 fnOS 身份头） ----------
ALLOW_RULES="# WEB_ALLOW 为空：允许所有来源"
if [ -n "$WEB_ALLOW" ]; then
    ALLOW_RULES=""
    for net in $WEB_ALLOW; do
        ALLOW_RULES+="    allow $net;"$'\n'
    done
    ALLOW_RULES+="    deny all;"$'\n'
fi

AUTH_RULES="# 未设置 WEB_PASSWORD：不启用 Basic Auth（不建议对不可信网络开放）"
if [ -n "$WEB_PASSWORD" ]; then
    htpasswd -bc /run/pengpai/htpasswd "$WEB_USER" "$WEB_PASSWORD" >/dev/null 2>&1
    chmod 0640 /run/pengpai/htpasswd
    chown "root:$APP_GID" /run/pengpai/htpasswd 2>/dev/null || true
    AUTH_RULES="    auth_basic \"Pengpai Backup\";"$'\n'"    auth_basic_user_file /run/pengpai/htpasswd;"$'\n'
    log "管理页已启用 Basic Auth，用户：$WEB_USER"
else
    log "警告：管理页未启用 Basic Auth，仅建议在可信内网使用"
fi

cat > /etc/nginx/nginx.conf <<EOF
user $APP_USER $APP_GROUP;
worker_processes 1;
pid /run/pengpai/nginx.pid;
error_log /dev/stderr warn;

events { worker_connections 512; }

http {
    include /etc/nginx/mime.types;
    default_type application/octet-stream;
    access_log /dev/stdout;
    sendfile on;
    client_body_temp_path /tmp/nginx/body;
    proxy_temp_path /tmp/nginx/proxy;
    fastcgi_temp_path /tmp/nginx/fastcgi;
    uwsgi_temp_path /tmp/nginx/uwsgi;
    scgi_temp_path /tmp/nginx/scgi;

    server {
        listen 0.0.0.0:$WEB_PORT;
        server_name _;
        client_max_body_size 0;

$ALLOW_RULES
$AUTH_RULES
        location / {
            proxy_pass http://unix:$APP_ROOT/guicang.sock:/;
            proxy_http_version 1.1;
            proxy_set_header Host \$host;
            proxy_set_header X-Real-IP \$remote_addr;
            proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
            proxy_set_header X-Trim-Userid 1;
            proxy_set_header X-Trim-Username admin;
            proxy_set_header X-Trim-Isadmin true;
            proxy_read_timeout 3600s;
            proxy_send_timeout 3600s;
            proxy_buffering off;
        }
    }
}
EOF
/usr/sbin/nginx -t

# ---------- 启动 ----------
log "启动澎湃备份后端（用户 $APP_USER, UID=$APP_UID, GID=$APP_GID）"
run_as_app "$CMD" start || log "后端首次启动失败，稍后由守护循环重试"

/usr/sbin/nginx
log "管理页：http://<NAS-IP>:$WEB_PORT/"
start_auto_merge

cleanup() {
    set +e
    log "正在停止…"
    if [ -n "${AUTO_PID:-}" ]; then
        kill "$AUTO_PID" 2>/dev/null || true
    fi
    run_as_app "$CMD" stop >/dev/null 2>&1
    /usr/sbin/nginx -s quit >/dev/null 2>&1
    sleep 1
    exit 0
}
trap cleanup TERM INT

while :; do
    # 可被信号立即打断的等待，避免 docker stop 等满 10 秒
    sleep 10 & wait $! || true
    if ! run_as_app "$CMD" status >/dev/null 2>&1; then
        log "后端未运行，重启"
        run_as_app "$CMD" start || true
    fi
    if ! kill -0 "$(cat /run/pengpai/nginx.pid 2>/dev/null || echo 0)" 2>/dev/null; then
        log "nginx 未运行，重启"
        /usr/sbin/nginx || true
    fi
    if [ -n "${AUTO_PID:-}" ] && ! kill -0 "$AUTO_PID" 2>/dev/null; then
        log "自动合并分片服务退出，重启"
        start_auto_merge
    fi
done
