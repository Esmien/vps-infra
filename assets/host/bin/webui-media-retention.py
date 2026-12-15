#!/usr/bin/env python3
"""7-day retention for Open WebUI attachment bytes and sandbox input mirrors.

What is removed (older than RETENTION_DAYS by mtime):
  * `/home/ai_service/webui_data/uploads/<uuid>_<name>` — chat attachments;
  * `/home/ai_service/sandbox/users/<slug>/files/input/**` — mirror copies made
    by patch_chat_file_mirror.py.

What is NEVER removed:
  * any upload whose file id is referenced by `webui_db.knowledge_file` — those
    are Knowledge sources, their originals must stay forever;
  * rows in `webui_db` (`file.data.content`, chat history) — only the bytes on
    disk age out, so text and metadata in old chats keep working.

Fail closed: if the protected-id query from Postgres fails, nothing is deleted.

Usage:
  webui-media-retention.py --dry-run   # report only
  webui-media-retention.py             # delete eligible files
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

UPLOADS = Path("/home/ai_service/webui_data/uploads")
SANDBOX_USERS = Path("/home/ai_service/sandbox/users")
RETENTION_DAYS = 7
LOG = Path("/var/log/webui-media-retention.log")
UUID_LEN = 36


def log(message: str, echo: bool = True) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    line = f"{stamp} {message}"
    if echo:
        print(line, flush=True)
    try:
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def protected_file_ids() -> set[str]:
    """file.id, привязанные к базам знаний. Ошибка запроса = не чистим ничего."""
    out = subprocess.run(
        ["sudo", "-u", "postgres", "psql", "-d", "webui_db", "-tAc",
         "select distinct file_id from knowledge_file;"],
        capture_output=True, text=True, timeout=60,
    )
    if out.returncode != 0:
        raise RuntimeError(f"knowledge_file query failed rc={out.returncode}: {out.stderr.strip()[:200]}")
    return {line.strip() for line in out.stdout.splitlines() if line.strip()}


def file_id_of(name: str) -> str | None:
    if len(name) > UUID_LEN and name[UUID_LEN] == "_":
        candidate = name[:UUID_LEN]
        if all(c in "0123456789abcdef-" for c in candidate):
            return candidate
    return None


def sweep_uploads(cutoff: float, protected: set[str], dry: bool) -> tuple[int, int, int, int]:
    """Returns (deleted_files, deleted_bytes, protected_skipped, kept_recent)."""
    deleted = deleted_bytes = protected_skipped = recent = 0
    if not UPLOADS.is_dir():
        return 0, 0, 0, 0
    for entry in os.scandir(UPLOADS):
        try:
            if not entry.is_file(follow_symlinks=False):
                continue
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        fid = file_id_of(entry.name)
        if fid and fid in protected:
            protected_skipped += 1
            continue
        if st.st_mtime >= cutoff:
            recent += 1
            continue
        if dry:
            log(f"[dry-run] would delete uploads/{entry.name} ({st.st_size} B)")
        else:
            try:
                os.unlink(entry.path)
            except OSError as exc:
                log(f"ERROR unlink {entry.name}: {exc}")
                continue
        deleted += 1
        deleted_bytes += st.st_size
    return deleted, deleted_bytes, protected_skipped, recent


def sweep_sandbox_inputs(cutoff: float, dry: bool) -> tuple[int, int]:
    deleted = deleted_bytes = 0
    if not SANDBOX_USERS.is_dir():
        return 0, 0
    for user_dir in sorted(SANDBOX_USERS.iterdir()):
        input_dir = user_dir / "files" / "input"
        if not input_dir.is_dir() or input_dir.is_symlink():
            continue
        for root, _dirs, files in os.walk(input_dir):
            for name in files:
                path = Path(root) / name
                try:
                    if path.is_symlink() or not path.is_file():
                        continue
                    st = path.stat()
                except OSError:
                    continue
                if st.st_mtime >= cutoff:
                    continue
                if dry:
                    log(f"[dry-run] would delete {path} ({st.st_size} B)")
                else:
                    try:
                        path.unlink()
                    except OSError as exc:
                        log(f"ERROR unlink {path}: {exc}")
                        continue
                deleted += 1
                deleted_bytes += st.st_size
    return deleted, deleted_bytes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="показать, что было бы удалено")
    parser.add_argument("--days", type=int, default=RETENTION_DAYS)
    args = parser.parse_args()

    try:
        protected = protected_file_ids()
    except Exception as exc:  # noqa: BLE001
        log(f"ERROR protected ids unavailable, nothing deleted: {exc}")
        return 1

    cutoff = time.time() - args.days * 86400
    up_files, up_bytes, protected_n, recent_n = sweep_uploads(cutoff, protected, args.dry_run)
    in_files, in_bytes = sweep_sandbox_inputs(cutoff, args.dry_run)
    log(
        f"{'[dry-run] ' if args.dry_run else ''}"
        f"uploads: deleted={up_files} ({up_bytes / 1024**2:.1f} MiB), "
        f"protected_kept={protected_n}, recent_kept={recent_n}; "
        f"files/input: deleted={in_files} ({in_bytes / 1024**2:.1f} MiB); "
        f"retention={args.days}d"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
