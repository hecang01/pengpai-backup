"""Seed a fresh install from the fnOS directory picker or managed data share.

Sources:
https://developer.fnnas.com/docs/core-concepts/resource
https://developer.fnnas.com/docs/core-concepts/environment-variables
https://developer.fnnas.com/docs/core-concepts/wizard
"""
import json
import os
from pathlib import Path
import stat
import sys
import tempfile


DIRECTORY_ACCESS = os.R_OK | os.W_OK | os.X_OK
MANAGED_MARKER = '.pengpai-backup-managed'
MANAGED_MARKER_CONTENT = b'Pengpai Backup storage\n'
STORAGE_MARKERS = {
    MANAGED_MARKER: MANAGED_MARKER_CONTENT,
    '.guicang-managed': b'Guicang storage\n',
}


def managed_marker_files(storage):
    markers = {}
    for name, content in STORAGE_MARKERS.items():
        marker = storage / name
        try:
            mode = marker.lstat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(mode):
            raise ValueError('备份目录标记无效')
        with marker.open('rb') as handle:
            if handle.read(len(content) + 1) != content:
                raise ValueError('备份目录标记无效')
        markers[marker] = content
    return markers


def check_storage(storage):
    backup = storage / 'backups'
    if storage.is_symlink() or backup.is_symlink():
        raise ValueError('备份子目录不能为符号链接')
    if backup.exists() and not backup.is_dir():
        raise ValueError('备份子目录已被其他文件占用')
    if not storage.exists():
        return
    if not storage.is_dir():
        raise ValueError('所选数据目录中的 storage 已被其他文件占用')
    if not os.access(storage, DIRECTORY_ACCESS) or (backup.exists() and not os.access(backup, DIRECTORY_ACCESS)):
        raise PermissionError('应用无法读写现有备份子目录')
    if any(storage.iterdir()) and not managed_marker_files(storage):
        raise ValueError('所选数据目录中的 storage 已被占用，请选择其他位置')


def initialize_storage(package_var, selected_share, volumes=None, *, wizard_directory=''):
    var = Path(package_var)
    if not var.is_absolute() or not var.is_dir():
        raise ValueError('应用私有数据目录不可用')
    # TRIM_PKGVAR itself may be the system's /var/apps/<id>/var link.
    var = var.resolve(strict=True)
    if var == var.parent:
        raise ValueError('应用私有数据目录无效')
    state = var / 'state'
    if state.is_symlink() or state.exists() and not state.is_dir():
        raise ValueError('应用配置目录不可用')
    state.mkdir(mode=0o700, exist_ok=True)
    config = state / 'application.json'
    if config.is_symlink():
        raise ValueError('应用配置不能为符号链接')
    if config.exists():
        if not config.is_file():
            raise ValueError('应用配置文件不可用')
        # The Go loader checks the contents. Retained configuration, accounts,
        # device identities and backup roots must not be rewritten at install.
        return 'preserved'

    selected = wizard_directory or selected_share
    if not selected or any(c in str(selected) for c in '\x00\r\n'):
        raise ValueError('未收到 fnOS 数据目录，请在安装器中选择数据存储位置')
    path = Path(selected)
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError('安装器提供的数据目录无效')
    share = path.resolve()
    if volumes is None:
        volumes = [p for p in Path('/').glob('vol*') if p.is_dir()]
    roots = [Path(volume).resolve() for volume in volumes]
    volume = next((root for root in roots if share != root and share.is_relative_to(root)), None)
    if volume is None:
        raise ValueError('数据目录必须位于 fnOS 存储空间内')
    if wizard_directory:
        if share != path:
            raise ValueError('所选目录不能包含符号链接')
        top = share.relative_to(volume).parts[0]
        if top == 'docker' or top.startswith('_') or (top.startswith('@app') and top != '@appshare'):
            raise ValueError('请选择支持 fnOS 应用授权的备份目录')
    if not share.is_dir() or not os.access(share, DIRECTORY_ACCESS):
        raise ValueError('应用无法读写安装器所选的数据目录')

    storage = share / 'storage'
    separate_storage = None
    try:
        check_storage(storage)
    except PermissionError:
        # A retained child can have an older ACL even when the share itself is granted.
        separate_storage = Path(tempfile.mkdtemp(prefix='storage-', dir=share))
        storage = separate_storage

    # Leave unspecified fields to the Go application's normal defaults.
    backup = storage / 'backups'
    seed = {'settings': {'path': str(backup)}, 'roots': [str(backup)]}
    temporary = None
    published = False
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=state, prefix='.install-', suffix='.json', delete=False) as output:
            temporary = Path(output.name)
            json.dump(seed, output, ensure_ascii=False, indent=2)
            output.write('\n')
            output.flush()
            os.fsync(output.fileno())
        # Atomic no-replace publication also preserves a concurrent creator.
        try:
            os.link(temporary, config)
        except FileExistsError:
            return 'preserved'
        published = True
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        if separate_storage is not None and not published:
            try:
                separate_storage.rmdir()
            except OSError:
                pass
    return 'initialized'


def main():
    try:
        result = initialize_storage(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else '',
                                    wizard_directory=sys.argv[3] if len(sys.argv) > 3 else '')
        print(json.dumps({'storageConfiguration': result}))
        return 0
    except (OSError, ValueError, IndexError) as error:
        message = '备份数据目录初始化失败：' + str(error)
        log = os.environ.get('TRIM_TEMP_LOGFILE')
        if log:
            Path(log).write_text(message + '\n', encoding='utf-8')
        print(message, file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
