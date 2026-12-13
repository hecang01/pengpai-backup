"""Apply the independent cloud-device and local-data choices during uninstall."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from install_storage import managed_marker_files

ACCOUNT_DIRECTORY = '.guicang-accounts'
ACCOUNT_KEY = re.compile(r'[0-9a-f]{64}')
ACCOUNT_FOLDER = re.compile(r'小米账号-[0-9]{4}-([0-9a-f]{8,64})')


class UninstallError(RuntimeError):
    pass


def directory(path):
    if (not path.is_absolute() or path.is_symlink() or path.resolve() != path or
            (path.exists() and not path.is_dir())):
        raise UninstallError('卸载数据目录无效，未继续清理。')
    return path


def backup_paths(config, account_key=None):
    if config.is_symlink():
        raise UninstallError('应用配置无效，未继续清理。')
    if not config.exists():
        return []
    data = json.loads(config.read_text(encoding='utf-8'))
    values, settings = data.get('roots', []), data.get('settings', {})
    if not isinstance(values, list) or not isinstance(settings, dict):
        raise UninstallError('备份位置配置无效，未继续清理。')
    values = [*values, *([settings['path']] if settings.get('path') else [])]
    if any(not isinstance(value, str) or not value for value in values):
        raise UninstallError('备份位置配置无效，未继续清理。')
    paths = [Path(value) for value in values]
    if account_key is None:
        return paths
    folder = data.get('accountFolder', '')
    match = ACCOUNT_FOLDER.fullmatch(folder) if isinstance(folder, str) else None
    if folder != '' and (not match or not account_key.startswith(match[1])):
        raise UninstallError('账号备份目录标识无效，未继续清理。')
    allowed = {account_key, folder} if folder else {account_key}
    if any(path.parent.name not in allowed or path.parent.parent.name != ACCOUNT_DIRECTORY for path in paths):
        raise UninstallError('账号备份目录超出范围，未继续清理。')
    pending = data.get('accountFolderMove')
    if pending:
        old = directory(Path(pending))
        if not folder or old.name != account_key or not any(path.parent == old for path in paths):
            raise UninstallError('账号目录迁移记录无效，未继续清理。')
        named = old.with_name(folder)
        if not old.exists() and named.is_dir():
            paths = [named / path.name if path.parent == old else path for path in paths]
    return paths


def remove_marker_only_directory(folder):
    try:
        if folder.resolve() != folder or not folder.is_dir():
            return False
        markers = managed_marker_files(folder)
        if not markers or set(folder.iterdir()) != markers.keys():
            return False
    except (OSError, ValueError):
        return False
    removed = {}
    try:
        for marker, content in markers.items():
            marker.unlink()
            removed[marker] = content
        folder.rmdir()
    except OSError:
        # A parent ACL or a concurrent write can prevent rmdir. Keep the ownership markers.
        for marker, content in removed.items():
            try:
                fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, 'wb') as handle:
                    handle.write(content)
            except OSError:
                pass
        return False
    return True


def cleanup_plan(var, delete_data, unregister_cloud, authorized=None):
    directory(var)
    if len(var.parts) < 3 or not var.is_dir():
        raise UninstallError('应用私有目录无效，未继续清理。')
    if not delete_data:
        return [directory(var / 'protocol')] if unregister_cloud else []
    state = directory(var / 'state')
    protocol = directory(var / 'protocol')
    paths = backup_paths(state / 'application.json')
    accounts = directory(state / 'accounts')
    if accounts.exists():
        for account in accounts.iterdir():
            if not ACCOUNT_KEY.fullmatch(account.name):
                continue
            paths.extend(backup_paths(directory(account) / 'application.json', account.name))
    roots = []
    for value in sorted(set(paths)):
        if authorized is not None and not authorized(value):
            continue
        root = directory(value)
        if (len(root.parts) < 4 or var.is_relative_to(root) or
                any(root.is_relative_to(p) or p.is_relative_to(root) for p in (state, protocol))):
            raise UninstallError('备份目录超出可清理范围，未继续清理。')
        if root.exists():
            try:
                if not managed_marker_files(root.parent):
                    raise ValueError('备份目录缺少应用管理标记')
            except ValueError as error:
                raise UninstallError(f'{error}，未继续清理。') from error
        roots.append(root)
    # Validate the entire plan before any irreversible cloud or local action.
    return [*roots, state, protocol]


def retire_cloud(root):
    helper = Path(__file__).resolve().parent / 'protocol/retire_installation.py'
    try:
        result = subprocess.run([sys.executable, str(helper), str(root), '--uninstall'],
                                capture_output=True, timeout=90, check=False,
                                env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
        if result.returncode == 0:
            status = json.loads(result.stdout)
            if isinstance(status, dict) and status.get('cloudDevice') in ('removed', 'already_absent', 'not_registered'):
                return
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    # Do not print child output or exception text, which may contain secrets.
    raise UninstallError('智能存储设备移除未确认，已中止卸载并保留本地数据。请检查网络，重新启动应用并扫码登录后重试；也可选择保留账号中的设备后卸载。')


def uninstall(package_var, delete_data=False, unregister_cloud=False, authorized=None):
    var = Path(package_var)
    plan = cleanup_plan(var, delete_data, unregister_cloud, authorized)
    if unregister_cloud:
        retire_cloud(var / 'protocol')
    for target in plan:
        directory(target)
        if target.exists():
            shutil.rmtree(target)
    if delete_data:
        configured_folders = {target.parent for target in plan} - {var}
        for folder in sorted(configured_folders, key=lambda path: len(path.parts), reverse=True):
            if remove_marker_only_directory(folder) and is_account_folder(folder):
                try:
                    folder.parent.rmdir()
                except OSError:
                    pass
        # Previous uninstalls could leave the default directory after discarding its settings.
        can_cleanup = authorized or authorized_backup_cleanup
        for share in managed_share_paths():
            legacy = share / 'storage'
            backup = legacy / 'backups'
            if legacy not in configured_folders and not backup.exists() and can_cleanup(backup):
                remove_marker_only_directory(legacy)
    # Cloud retirement removes the old identity/session even when backups and
    # settings are retained. Reinstall will create an identity and request a QR.


def is_account_folder(path):
    return path.parent.name == ACCOUNT_DIRECTORY and (ACCOUNT_KEY.fullmatch(path.name) or ACCOUNT_FOLDER.fullmatch(path.name))


def managed_share_paths():
    roots = [Path(value) for value in os.environ.get('TRIM_DATA_SHARE_PATHS', '').split(os.pathsep) if value]
    link = Path('/var/apps/pengpai.yueqihe/share/MiuyBackup')
    if link.is_symlink() and link.is_dir():
        roots.append(link.resolve())
    return roots


def authorized_backup_cleanup(path):
    roots = managed_share_paths()
    roots.extend(Path(value) for value in os.environ.get('TRIM_DATA_ACCESSIBLE_PATHS', '').split(os.pathsep) if value)
    parent = path.parent
    if is_account_folder(parent):
        parent = parent.parent.parent
    selected = parent.parent
    if not path.is_absolute() or '..' in path.parts or not any(
            root.is_absolute() and root.parent != root.parent.parent and '..' not in root.parts
            and path.is_relative_to(root) and selected.is_relative_to(root) for root in roots):
        return False
    if not selected.is_dir() or selected.is_symlink() or selected.resolve() != selected:
        return False
    return os.access(selected, os.R_OK | os.W_OK | os.X_OK)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('package_var', type=Path)
    parser.add_argument('--delete-data', action='store_true')
    parser.add_argument('--unregister-cloud', action='store_true')
    args = parser.parse_args()
    try:
        uninstall(args.package_var, args.delete_data, args.unregister_cloud, authorized_backup_cleanup)
        return 0
    except Exception as error:
        message = str(error) if isinstance(error, UninstallError) else '卸载数据清理未完成，请检查应用目录及权限后重试。'
        log = os.environ.get('TRIM_TEMP_LOGFILE')
        if log:
            try:
                Path(log).write_text(message + '\n', encoding='utf-8')
            except OSError:
                pass
        print(message, file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
