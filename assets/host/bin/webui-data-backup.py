#!/usr/bin/env python3
"""Incremental weekly offsite backup of Open WebUI files to the Telegram file bot.

Streams in this set (`webui_data` in the tg-registry):
  * `webui_data/uploads/` — chat attachments / Knowledge sources. Old bytes are
    removed locally by webui-media-retention.py (7 days, Knowledge protected);
  * `webui_data/generated_images/` — legacy shared image archive (frozen);
  * per-user sandbox artifacts `sandbox/users/<slug>/` — documents, notes, code,
    images, `.agents` memory. Package trees, binaries, git repos and the
    `files/input` mirror (patch_chat_file_mirror.py copies uploads there) are
    skipped — they are reproducible or duplicated.

Incremental format (format = incremental-v1):
  Every set is a tar.gz that contains only the files added/changed since the
  previous set, plus `media_manifest.json` — the complete list of live files
  with sha256/size at snapshot time. Files whose blob lives in a set that is
  about to rotate out of the registry (`TG_REGISTRY_SETS_PER_DB`, 3 sets) are
  re-included automatically, so the newest manifest + retained sets always
  reconstruct the whole current state. Legacy full archives are still
  understood by webui-data-restore.py / install.py.

Telegram upload: parts are paced (~3.2 s, Bot API limit ~20 messages/min per
chat); `retry after N` from HTTP 429 is honoured. A failed run deletes its
half-sent archive, keeps the previous good one and sends an alert.

Usage:
  webui-data-backup.py --dry-run   # build the delta archive, print inventory
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import tarfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, "/home/ai_service/notifications")
import monitor  # noqa: E402  (reuses send_document/split/registry, loads .env on import)

SRC = Path("/home/ai_service/webui_data")
INCLUDE = ("uploads", "generated_images")
SANDBOX_USERS = Path("/home/ai_service/sandbox/users")
SANDBOX_PREFIX = "sandbox_users"
WORK = Path("/var/lib/webui-data-backup")
KEEP_ARCHIVES = 1
DB_NAME = "webui_data"
PREFIX = "webui_data_files"
FORMAT = "incremental-v1"
MANIFEST_NAME = "media_manifest.json"
STATE_FILE = WORK / "media-state.json"
UPLOAD_RETRIES = 5
PACE_SECONDS = 3.2
RETRY_RE = re.compile(r"retry after (\d+)", re.IGNORECASE)

# Каталоги, которые не бэкапим: пакетные/системные (восстанавливаются установкой),
# рантайм-кэши (мусор) и рабочие копии репозиториев (им место в git, а не в архиве).
SKIP_DIR_NAMES = frozenset({
    ".local", "bin", "venv", ".venv", "site-packages", "node_modules", ".npm",
    ".cache", ".cargo", ".rustup", ".conda", "go", "pkg", ".arduino15", "Arduino",
    "ipatool", ".tmp", ".open-webui", ".config", "__pycache__", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", ".git", "dist", "build",
})
SKIP_EXT = frozenset({
    ".so", ".a", ".o", ".whl", ".deb", ".rpm", ".img", ".iso", ".apk", ".pyc",
    ".exe", ".dll", ".dylib", ".bundle", ".asar", ".wasm",
    ".tar", ".gz", ".tgz", ".xz", ".zst", ".7z",
})
MAX_FILE_BYTES = 50 * 1024 * 1024


def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {message}", flush=True)


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _is_elf(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(4) == b"\x7fELF"
    except OSError:
        return False


def iter_sandbox_files() -> tuple[list[tuple[str, Path, int]], dict]:
    """(arcname, host path, size) for allowed sandbox artifacts."""
    files: list[tuple[str, Path, int]] = []
    stats = {"skipped_dirs": 0, "skipped_bins": 0, "skipped_big": 0, "skipped_repos": 0, "users": 0}
    if not SANDBOX_USERS.is_dir():
        log(f"sandbox users dir missing: {SANDBOX_USERS}")
        return files, stats
    for user_dir in sorted(p for p in SANDBOX_USERS.iterdir() if p.is_dir() and not p.is_symlink()):
        stats["users"] += 1
        for dirpath, dirnames, filenames in os.walk(user_dir):
            cur = Path(dirpath)
            rel_dir = cur.relative_to(user_dir).as_posix()
            rel_parts = [] if rel_dir == "." else rel_dir.split("/")
            keep: list[str] = []
            for d in sorted(dirnames):
                if d in SKIP_DIR_NAMES:
                    stats["skipped_dirs"] += 1
                    continue
                host = cur / d
                if host.is_symlink():
                    continue
                if (host / ".git").is_dir():
                    stats["skipped_repos"] += 1
                    log(f"  repo skipped: {host}")
                    continue
                # patch_chat_file_mirror.py duplicates uploads here — never archive it
                if rel_parts == ["files"] and d == "input":
                    stats["skipped_dirs"] += 1
                    continue
                keep.append(d)
            dirnames[:] = keep
            for name in filenames:
                host = cur / name
                try:
                    if host.is_symlink() or not host.is_file():
                        continue
                    size = host.stat().st_size
                except OSError:
                    continue
                if name in SKIP_DIR_NAMES or Path(name).suffix.lower() in SKIP_EXT:
                    stats["skipped_bins"] += 1
                    continue
                if size > MAX_FILE_BYTES:
                    stats["skipped_big"] += 1
                    log(f"  big file skipped: {host} ({size / 1024**2:.1f} MB)")
                    continue
                if size and _is_elf(host):
                    stats["skipped_bins"] += 1
                    continue
                rel = host.relative_to(user_dir).as_posix()
                files.append((f"{SANDBOX_PREFIX}/{user_dir.name}/{rel}", host, size))
    return files, stats


def collect_live_files() -> tuple[list[tuple[str, Path, int, int]], dict]:
    """All live media files: (arcname, host path, size, mtime_ns)."""
    live: list[tuple[str, Path, int, int]] = []
    for name in INCLUDE:
        root = SRC / name
        if not root.exists():
            continue
        if root.is_file():
            st = root.stat()
            live.append((name, root, st.st_size, st.st_mtime_ns))
            continue
        for dirpath, _dirnames, filenames in os.walk(root):
            for fn in sorted(filenames):
                host = Path(dirpath) / fn
                try:
                    if host.is_symlink() or not host.is_file():
                        continue
                    st = host.stat()
                except OSError:
                    continue
                rel = host.relative_to(SRC).as_posix()
                live.append((rel, host, st.st_size, st.st_mtime_ns))
    sb_files, sb_stats = iter_sandbox_files()
    log(
        f"sandbox filter: {sb_stats['users']} workspaces, {len(sb_files)} artifacts "
        f"(skipped: {sb_stats['skipped_dirs']} pkg/input dirs, {sb_stats['skipped_bins']} binaries, "
        f"{sb_stats['skipped_big']} big files, {sb_stats['skipped_repos']} repos)"
    )
    for arc, host, size in sb_files:
        try:
            mtime_ns = host.stat().st_mtime_ns
        except OSError:
            continue
        live.append((arc, host, size, mtime_ns))
    return live, sb_stats


def host_for_arcname(arcname: str) -> Path:
    if arcname.startswith(SANDBOX_PREFIX + "/"):
        return SANDBOX_USERS / arcname[len(SANDBOX_PREFIX) + 1:]
    return SRC / arcname


def load_state() -> dict:
    if not STATE_FILE.is_file():
        return {"version": 2, "files": {}}
    try:
        data = json.loads(STATE_FILE.read_text())
        if isinstance(data, dict) and data.get("version") == 2 and isinstance(data.get("files"), dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"version": 2, "files": {}}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, STATE_FILE)


def read_registry() -> dict:
    path = monitor.tg_registry_path()
    if not path.is_file():
        return {"sets": []}
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {"sets": []}
    except (OSError, json.JSONDecodeError):
        return {"sets": []}


def webui_sets() -> list[dict]:
    sets = [
        s for s in read_registry().get("sets", [])
        if isinstance(s, dict) and s.get("db") == DB_NAME and s.get("dump")
    ]
    return sorted(sets, key=lambda s: str(s.get("created_at", "")), reverse=True)


def build_archive(stamp: str, manifest_files: dict, delta: list[tuple[str, Path]]) -> Path:
    WORK.mkdir(parents=True, exist_ok=True)
    archive = WORK / f"{PREFIX}_{stamp}.tar.gz"
    added_dirs: set[str] = set()

    def ensure_dirs(tar: tarfile.TarFile, arcname: str) -> None:
        parts = arcname.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            d = "/".join(parts[:i])
            if d in added_dirs:
                continue
            host_dir = host_for_arcname(d)
            if host_dir.is_dir():
                tar.add(host_dir, arcname=d, recursive=False)
            added_dirs.add(d)

    with tarfile.open(archive, "w:gz", compresslevel=6) as tar:
        for arcname, host in delta:
            ensure_dirs(tar, arcname)
            tar.add(host, arcname=arcname, recursive=False)
        manifest = {
            "version": 2,
            "format": FORMAT,
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "files": manifest_files,
        }
        tmp_manifest = WORK / f".manifest-{stamp}.json"
        tmp_manifest.write_text(json.dumps(manifest, ensure_ascii=False, sort_keys=True))
        try:
            tar.add(tmp_manifest, arcname=MANIFEST_NAME, recursive=False)
        finally:
            tmp_manifest.unlink(missing_ok=True)
    log(f"archive ready: {monitor.format_size(archive.stat().st_size)} ({len(delta)} changed files, "
        f"{len(manifest_files)} live files in manifest)")
    return archive


def parse_retry_after(message: str) -> int | None:
    match = RETRY_RE.search(message)
    return int(match.group(1)) if match else None


def upload(archive: Path, token: str, chat_id: str) -> tuple[list, list[Path], list[str]]:
    parts = monitor.split_dump(archive)
    log(f"{len(parts)} parts ≤ {monitor.format_size(monitor.TG_DOC_LIMIT)}")
    sent: list[tuple[Path, dict]] = []
    errors: list[str] = []
    last_request = 0.0
    for index, part in enumerate(parts, 1):
        for attempt in range(1, UPLOAD_RETRIES + 1):
            wait = PACE_SECONDS - (time.monotonic() - last_request)
            if wait > 0:
                time.sleep(wait)
            try:
                info = monitor.send_document(token, chat_id, part)
                last_request = time.monotonic()
                sent.append((part, info))
                log(f"  {index}/{len(parts)} ✓ {part.name}")
                break
            except monitor.MonitorError as exc:
                last_request = time.monotonic()
                message = str(exc)
                if attempt == UPLOAD_RETRIES:
                    errors.append(f"{part.name}: {message}")
                    log(f"  {index}/{len(parts)} ✗ {message}")
                else:
                    retry_after = parse_retry_after(message)
                    delay = (retry_after + 2) if retry_after is not None else min(60, 5 * attempt)
                    log(f"  {index}/{len(parts)} retry in {delay}s: {message}")
                    time.sleep(delay)
    return sent, parts, errors


def prune_archives() -> None:
    archives = sorted(WORK.glob(f"{PREFIX}_*.tar.gz"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in archives[KEEP_ARCHIVES:]:
        old.unlink(missing_ok=True)
        log(f"pruned local {old.name}")
    # осиротевшие части от прерванных прогонов
    live_prefixes = tuple(a.name + ".part_" for a in archives[:KEEP_ARCHIVES])
    for p in WORK.glob(f"{PREFIX}_*.tar.gz.part_*"):
        if not p.name.startswith(live_prefixes):
            p.unlink(missing_ok=True)


def cleanup_archive(archive: Path) -> None:
    for part in WORK.glob(archive.name + ".part_*"):
        part.unlink(missing_ok=True)
    archive.unlink(missing_ok=True)


def drop_legacy_sets() -> None:
    """Старые полные webui_data-наборы (без manifest) больше не нужны для restore-цепочки."""
    path = monitor.tg_registry_path()
    data = read_registry()
    sets = [
        s for s in data.get("sets", [])
        if not (isinstance(s, dict) and s.get("db") == DB_NAME and s.get("format") != FORMAT)
    ]
    if len(sets) == len(data.get("sets", [])):
        return
    data["sets"] = sets
    data["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    log("pruned legacy webui_data sets from registry")


def send_alert(text: str, token: str | None, chat_id: str | None) -> None:
    if not token or not chat_id:
        return
    try:
        monitor.send_telegram(text, parse_mode="HTML", token=token, chat_id=chat_id)
    except Exception as exc:  # noqa: BLE001
        log(f"alert failed: {exc}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Incremental weekly offsite backup of WebUI files.")
    parser.add_argument("--dry-run", action="store_true",
                        help="собрать инкрементальный архив и показать опись, ничего не отправлять")
    args = parser.parse_args()

    token = os.environ.get("FILE_BOT_TOKEN")
    chat_id = os.environ.get("BOT_OWNER")
    archive: Path | None = None
    if not token or not chat_id:
        log("FILE_BOT_TOKEN/BOT_OWNER missing in notifications/.env")
        return 1

    try:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        new_name = f"{PREFIX}_{stamp}.tar.gz"
        state = load_state()
        prev_files: dict = state.get("files", {})

        sets_per_db = int(getattr(monitor, "TG_REGISTRY_SETS_PER_DB", 3))
        prev_sets = webui_sets()
        # после добавления нового набора в реестре останутся он + (sets_per_db - 1) предыдущих
        retained_others = {str(s.get("dump")) for s in prev_sets[: max(0, sets_per_db - 1)]}

        live, _sb_stats = collect_live_files()
        manifest_files: dict = {}
        state_files: dict = {}
        delta: list[tuple[str, Path]] = []
        refreshed = 0
        for arcname, host, size, mtime_ns in live:
            prev = prev_files.get(arcname)
            if (
                isinstance(prev, dict)
                and prev.get("size") == size
                and prev.get("mtime_ns") == mtime_ns
                and prev.get("sha256")
            ):
                digest = str(prev["sha256"])
            else:
                digest = sha256_of(host)
            manifest_files[arcname] = {"size": size, "sha256": digest}
            need = (
                not isinstance(prev, dict)
                or prev.get("sha256") != digest
                or prev.get("set") not in retained_others
            )
            if need:
                if isinstance(prev, dict) and prev.get("sha256") == digest and prev.get("set") not in retained_others:
                    refreshed += 1
                delta.append((arcname, host))
                set_name = new_name
            else:
                set_name = str(prev["set"])
            state_files[arcname] = {"size": size, "mtime_ns": mtime_ns, "sha256": digest, "set": set_name}
        delta.sort(key=lambda item: item[0])
        dropped = len(set(prev_files) - set(manifest_files))
        log(f"live files: {len(live)}; delta: {len(delta)} files ({refreshed} refreshed); "
            f"{dropped} dropped from manifest")

        archive = build_archive(stamp, manifest_files, delta)
        if args.dry_run:
            with tarfile.open(archive) as tar:
                names = tar.getnames()
            users = sorted({n.split("/")[1] for n in names
                            if n.startswith(SANDBOX_PREFIX + "/") and n.count("/") >= 2})
            log(f"[dry-run] {len(names)} tar entries; sandbox users: {', '.join(users) or '—'}")
            log(f"[dry-run] archive kept at {archive} — nothing uploaded, state untouched")
            return 0

        sent, parts, errors = upload(archive, token, chat_id)
        part_sizes = [(part.name, part.stat().st_size) for part in parts]

        entry = monitor.backup_registry_entry(DB_NAME, archive, chat_id, sent, not errors)
        entry["format"] = FORMAT
        entry["manifest_files"] = len(manifest_files)
        registry_path = monitor.record_backup_registry(entry)
        log(f"registry: {registry_path} ({len(sent)}/{len(parts)} parts recorded)")

        for part in parts:
            part.unlink(missing_ok=True)

        if errors:
            log("incomplete upload — removing local archive, previous good one stays")
            cleanup_archive(archive)
            archive = None
            text = "🔴 <b>Бэкап файлов WebUI неполный</b>\n" + "\n".join(errors[:5])
            send_alert(text, token, chat_id)
            return 1

        drop_legacy_sets()
        kept_names = {str(s.get("dump")) for s in webui_sets()}
        orphans = [arc for arc, meta in state_files.items() if meta["set"] not in kept_names]
        if orphans:
            raise RuntimeError(f"manifest references {len(orphans)} files absent from retained sets, "
                               f"e.g. {orphans[0]}")
        save_state({"version": 2, "files": state_files})

        digest = monitor.sha256_of(archive)
        if len(part_sizes) <= 10:
            instruction = monitor.build_split_instruction(archive, part_sizes, digest, failed=False)
        else:
            instruction = (
                f"<b>{archive.name}</b> — инкрементальный набор, {len(part_sizes)} частей по 18 MB\n"
                "Полное восстановление: <code>webui-data-restore.py</code> или "
                "<code>install.py --from-bot</code> (склеит нужные наборы из реестра).\n"
                f"SHA-256: <code>{digest}</code>"
            )
        monitor.send_telegram(instruction, parse_mode="HTML", token=token, chat_id=chat_id)
        monitor.send_telegram(
            "💾 <b>Бэкап файлов WebUI</b> (инкрементальный)\n"
            f"{archive.name}\n"
            f"{monitor.format_size(archive.stat().st_size)} · {len(sent)} частей · "
            f"{len(delta)} новых/изменённых файлов, всего в описи {len(manifest_files)}\n"
            "Скачать обратно: webui-data-restore.py или install.py --from-bot",
            parse_mode="HTML",
            token=token,
            chat_id=chat_id,
        )
        log("done")
        return 0
    except Exception as exc:  # noqa: BLE001
        log(f"FATAL: {type(exc).__name__}: {exc}")
        if archive is not None and archive.exists():
            cleanup_archive(archive)
        send_alert(f"🔴 <b>Бэкап файлов WebUI упал</b>\n{type(exc).__name__}: {str(exc)[:400]}",
                   token, chat_id)
        return 1
    finally:
        if not args.dry_run:
            prune_archives()


if __name__ == "__main__":
    sys.exit(main())
