#!/usr/bin/env python3
"""Companion service for 澎湃备份: reassemble chunked uploads.

Newer HyperOS backup clients may upload large files as <name>.000, <name>.001, ...
while descript.xml still declares the unsplit <name>.  The closed-source Go
verifier only checks the declared name, so it reports "声明的文件未找到".

This service watches completed backups, concatenates complete chunk groups into
the declared base file (atomic rename), and asks the running console to verify
the matching record. Chunks are retained: the phone-side restore path has not
been proven to work without them.  Set AUTO_MERGE_CHUNKS=0 to disable.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import socket
import tempfile
import time
from pathlib import Path

import requests

CHUNK_RE = re.compile(r"^(?P<base>.+)\.(?P<index>\d{3,})$")
SKIP_DIRS = {".guicang-trash", ".guicang-restore"}
BACKUP_ROOT = Path(
    os.environ.get("AUTO_MERGE_ROOT")
    or (Path(os.environ.get("BACKUP_DIR", "/vol1/backup")) / "storage")
)
STATE_DIR = Path(os.environ.get("STATE_DIR", "/data"))
NETWORK_FILE = STATE_DIR / "state" / "network-runtime.json"
PORT = os.environ.get("WEB_PORT", "8867")
USER = os.environ.get("WEB_USER", "admin")
PASSWORD = os.environ.get("WEB_PASSWORD", "")
INTERVAL = max(5, int(os.environ.get("AUTO_MERGE_INTERVAL", "30")))
VERIFY = os.environ.get("AUTO_MERGE_VERIFY", "1").strip().lower() not in {
    "0", "false", "no", "off",
}
VERIFY_TIMEOUT = max(60, int(os.environ.get("AUTO_MERGE_VERIFY_TIMEOUT", "3600")))


def enabled() -> bool:
    return os.environ.get("AUTO_MERGE_CHUNKS", "1").strip().lower() not in {
        "0", "false", "no", "off",
    }


def log(*args) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), "[auto-merge]", *args, flush=True)


def completed_backups() -> list[Path]:
    if not BACKUP_ROOT.is_dir():
        return []
    result: list[Path] = []
    for root, dirs, files in os.walk(BACKUP_ROOT):
        path = Path(root)
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        if path.name != ".AllBackup":
            continue
        for name in sorted(dirs):
            candidate = path / name
            try:
                if candidate.is_symlink() or not candidate.is_dir():
                    continue
                if (candidate / "end").is_file() and (candidate / "descript.xml").is_file():
                    result.append(candidate)
            except OSError:
                continue
        dirs[:] = []
    return result


def split_groups(directory: Path) -> dict[str, list[Path]]:
    groups: dict[str, list[tuple[int, Path]]] = {}
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return {}
    for entry in entries:
        if not entry.is_file(follow_symlinks=False):
            continue
        match = CHUNK_RE.match(entry.name)
        if not match:
            continue
        groups.setdefault(match.group("base"), []).append(
            (int(match.group("index")), Path(entry.path))
        )
    result: dict[str, list[Path]] = {}
    for base, parts in groups.items():
        base_path = directory / base
        if os.path.lexists(base_path):
            continue
        parts.sort(key=lambda item: item[0])
        if not parts or parts[0][0] != 0:
            continue
        if any(index != position for position, (index, _) in enumerate(parts)):
            log("skip incomplete group:", directory, base,
                "chunks:", [index for index, _ in parts][:12])
            continue
        result[base] = [path for _, path in parts]
    return result


def cleanup_stale_temps(directory: Path) -> None:
    try:
        for entry in os.scandir(directory):
            if (
                entry.name.startswith(".auto-merge-")
                and entry.name.endswith(".tmp")
                and entry.is_file(follow_symlinks=False)
                and time.time() - entry.stat().st_mtime > 3600
            ):
                Path(entry.path).unlink(missing_ok=True)
    except OSError:
        pass


def merge_group(directory: Path, base: str, chunks: list[Path]) -> bool:
    base_path = directory / base
    try:
        total = sum(path.stat().st_size for path in chunks)
        free = shutil.disk_usage(str(directory)).free
    except OSError as error:
        log("stat failed:", directory, base, type(error).__name__)
        return False
    if free < total + 512 * 1024 * 1024:
        log("skip low space:", directory, base, "need:", total, "free:", free)
        return False
    fd, temporary = tempfile.mkstemp(prefix=".auto-merge-", suffix=".tmp", dir=str(directory))
    temporary_path = Path(temporary)
    try:
        with os.fdopen(fd, "wb") as output:
            for chunk in chunks:
                with chunk.open("rb") as source:
                    shutil.copyfileobj(source, output, 16 * 1024 * 1024)
        os.chmod(temporary_path, 0o660)
        if os.geteuid() == 0:
            os.chown(
                temporary_path,
                int(os.environ.get("PUID", "99")),
                int(os.environ.get("PGID", "100")),
            )
        if os.path.lexists(base_path):
            log("base appeared while merging, skip:", base_path)
            temporary_path.unlink(missing_ok=True)
            return False
        os.replace(temporary_path, base_path)
        log("merged", len(chunks), "chunks ->", base_path, "bytes:", total)
        return True
    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise


def local_stamp(directory: Path):
    try:
        return int(time.mktime(time.strptime(directory.name, "%Y%m%d_%H%M%S")))
    except (ValueError, OverflowError):
        return None


def device_id(directory: Path):
    try:
        name = directory.parent.parent.name
        return name.rsplit("--", 1)[-1] if "--" in name else None
    except (IndexError, AttributeError):
        return None


def api_base():
    try:
        data = json.loads(NETWORK_FILE.read_text(encoding="utf-8"))
        if isinstance(data, list):
            for item in data:
                if not isinstance(item, dict):
                    continue
                try:
                    address = ipaddress.ip_address(str(item.get("ip", "")))
                except ValueError:
                    continue
                if address.version == 4 and not address.is_loopback and not address.is_link_local:
                    return f"http://{address}:{PORT}"
    except (OSError, ValueError):
        pass
    try:
        address = ipaddress.ip_address(socket.gethostbyname(socket.gethostname()))
        if address.version == 4 and not address.is_loopback and not address.is_link_local:
            return f"http://{address}:{PORT}"
    except (OSError, ValueError):
        pass
    return None


def api_context(session, base, auth):
    request_headers = {"X-Guicang-Request": "1"}
    page = session.get(base + "/", auth=auth, timeout=15)
    if page.status_code != 200:
        raise RuntimeError(f"page status {page.status_code}")
    match = re.search(r'name="guicang-csrf-token"\s+content="([^"]+)"', page.text)
    if match:
        request_headers["X-Guicang-CSRF"] = match.group(1)
    session_response = session.get(
        base + "/api/v1/session", auth=auth, headers=request_headers, timeout=15
    )
    if session_response.status_code != 200:
        raise RuntimeError(f"session status {session_response.status_code}")
    session_data = session_response.json()
    if (session_data.get("account") or {}).get("state") != "authorized":
        raise RuntimeError("account not authorized")
    scope = session_data.get("backupScope") or ""
    if scope:
        request_headers["X-Guicang-Backup-Scope"] = scope
    records_response = session.get(
        base + "/api/v1/records", auth=auth, headers=request_headers, timeout=20
    )
    if records_response.status_code != 200:
        raise RuntimeError(f"records status {records_response.status_code}")
    return request_headers, records_response.json()


def matching_record(records, chunk_names, stamp, device):
    records = [record for record in records if isinstance(record, dict)]
    # The backup directory timestamp + device id uniquely identify a record.
    if stamp is not None and device:
        for record in records:
            if record.get("deviceId") != device:
                continue
            try:
                created = int(record.get("createdAt") or 0)
            except (TypeError, ValueError):
                created = 0
            if abs(created - stamp) <= 60:
                return record
    # Fall back to chunk names, but never mistake an unrelated completed
    # backup (which can share common file names) for the one being repaired.
    for record in records:
        if record.get("state") not in {"partial", "failed", "verifying"}:
            continue
        files = {
            item.get("name")
            for item in record.get("files", [])
            if isinstance(item, dict)
        }
        if chunk_names & files:
            return record
    return None


def verify_after_merge(info: dict) -> None:
    if not VERIFY:
        return
    base = api_base()
    if not base:
        log("management API not ready, skip verify for", info["directory"])
        return
    session = requests.Session()
    session.trust_env = False
    auth = (USER, PASSWORD) if PASSWORD else None
    deadline = time.time() + VERIFY_TIMEOUT
    attempts = 0
    while time.time() < deadline:
        try:
            headers, records = api_context(session, base, auth)
        except Exception as error:
            log("api wait:", type(error).__name__, str(error)[:160])
            time.sleep(15)
            continue
        record = matching_record(records, info["chunks"], info["stamp"], info["device"])
        if record is None:
            log("no matching partial record yet for", info["directory"])
            time.sleep(15)
            continue
        record_id = record.get("id")
        if record.get("state") == "verifying":
            log("waiting for running verification:", record_id)
            time.sleep(15)
            continue
        if record.get("state") == "completed" and record.get("integrity") == "passed":
            log("verification passed:", record_id)
            return
        if attempts >= 3:
            log("verification still not passed after retries:", record_id,
                record.get("state"), record.get("integrity"))
            return
        attempts += 1
        try:
            response = session.post(
                f"{base}/api/v1/records/{record_id}/verify",
                auth=auth,
                headers={**headers, "Content-Type": "application/json"},
                json={},
                timeout=20,
            )
            log("verify request:", record_id, "status:", response.status_code)
        except Exception as error:
            log("verify request failed:", record_id, type(error).__name__, str(error)[:160])
        time.sleep(15)
    log("verification wait timed out:", info["directory"])


def scan_once() -> None:
    for directory in completed_backups():
        cleanup_stale_temps(directory)
        groups = split_groups(directory)
        if not groups:
            continue
        merged_any = False
        for base, chunks in sorted(groups.items()):
            try:
                if merge_group(directory, base, chunks):
                    merged_any = True
            except Exception as error:
                log("merge failed:", directory, base, type(error).__name__, str(error)[:160])
        if merged_any:
            info = {
                "directory": directory,
                "chunks": set(groups.keys())
                | {chunk.name for chunks_list in groups.values() for chunk in chunks_list},
                "stamp": local_stamp(directory),
                "device": device_id(directory),
            }
            verify_after_merge(info)


def main() -> None:
    if not enabled():
        log("disabled by AUTO_MERGE_CHUNKS")
        return
    log("started; root:", BACKUP_ROOT, "interval:", INTERVAL, "verify:", VERIFY)
    while True:
        try:
            scan_once()
        except Exception as error:
            log("scan error:", type(error).__name__, str(error)[:200])
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
