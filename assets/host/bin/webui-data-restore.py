#!/usr/bin/env python3
"""Restore Open WebUI files (uploads + generated images + sandbox user artifacts)
from the Telegram file bot.

Supports both the incremental media format (newest `webui_data` set carries a
`media_manifest.json`; blobs of unchanged files may live in older retained sets)
and legacy full archives (single tar.gz). Every part is downloaded through the
Bot API and verified by sha256 before unpacking:

  * `uploads/…`, `generated_images/…` → `/home/ai_service/webui_data/`
  * `sandbox_users/<slug>/…` → `/home/ai_service/sandbox/users/<slug>/` (members are
    re-rooted: ownership ubuntu:ubuntu like the sandbox containers run as, except
    `.agents`, which the provisioner requires to be root-owned).

Usage:
  webui-data-restore.py --dry-run               # show what would be pulled
  webui-data-restore.py                         # restore into an empty webui_data/
  webui-data-restore.py --force                 # overwrite existing files
  webui-data-restore.py --help
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tarfile
import urllib.request
from pathlib import Path

sys.path.insert(0, "/home/ai_service/notifications")
import monitor  # noqa: E402

TG_API = "https://api.telegram.org"
WORK = Path("/var/lib/webui-data-backup/restore")
WEBUI_DATA = Path("/home/ai_service/webui_data")
SANDBOX_USERS = Path("/home/ai_service/sandbox/users")
SANDBOX_PREFIX = "sandbox_users"
MANIFEST_NAME = "media_manifest.json"
SB_UID = SB_GID = 1000  # open-terminal sandbox runs as 1000:1000 (ubuntu)
DB_NAME = "webui_data"
AI_USER = "ai_service"


def log(message: str) -> None:
    print(message, flush=True)


def fetch_registry(url: str | None) -> dict:
    if url:
        with urllib.request.urlopen(url, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))
    path = monitor.tg_registry_path()
    if not path.is_file():
        raise SystemExit(f"registry not found: {path} (use --registry URL)")
    return json.loads(path.read_text())


def webui_sets(registry: dict) -> list[dict]:
    """All complete webui_data sets, newest first."""
    sets = [
        s for s in registry.get("sets", [])
        if isinstance(s, dict) and s.get("db") == DB_NAME and s.get("dump") and s.get("parts")
    ]
    complete = [s for s in sets if s.get("complete", True)]
    chosen = complete or sets
    return sorted(chosen, key=lambda s: str(s.get("created_at", "")), reverse=True)


def http_get(url: str, timeout: int = 600) -> bytes:
    req = urllib.request.Request(url)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def download(token: str, entry: dict, work: Path) -> Path:
    name = str(entry.get("dump") or "")
    parts = sorted(entry.get("parts") or [], key=lambda p: str(p.get("name")))
    work.mkdir(parents=True, exist_ok=True)
    joined = work / name
    if joined.is_file() and int(entry.get("size") or 0) == joined.stat().st_size:
        log(f"  ✓ {name} уже скачан")
        return joined
    total_expected = int(entry.get("size") or 0)
    with joined.open("wb") as out:
        for part in parts:
            file_id = str(part.get("file_id") or "")
            if not file_id:
                raise SystemExit(f"{part.get('name')}: no file_id")
            meta = json.loads(http_get(f"{TG_API}/bot{token}/getFile?file_id={file_id}"))
            if not meta.get("ok"):
                raise SystemExit(f"getFile {part.get('name')}: {meta.get('description')}")
            remote = meta["result"]
            blob = http_get(f"{TG_API}/file/bot{token}/{remote['file_path']}")
            want = part.get("sha256")
            if want and hashlib.sha256(blob).hexdigest() != want:
                raise SystemExit(f"{part.get('name')}: sha256 mismatch")
            if int(part.get("size") or 0) and len(blob) != int(part["size"]):
                raise SystemExit(f"{part.get('name')}: size {len(blob)} != {part['size']}")
            out.write(blob)
            log(f"  ✓ {part.get('name')} ({len(blob) / 1024**2:.1f} MB)")

    size = joined.stat().st_size
    if total_expected and size != total_expected:
        raise SystemExit(f"{name}: joined {size} B != expected {total_expected} B")
    digest = hashlib.sha256()
    with joined.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(block)
    if entry.get("sha256") and digest.hexdigest() != entry["sha256"]:
        raise SystemExit(f"{name}: archive sha256 mismatch — download corrupted")
    log(f"archive ok: {name} ({size / 1024**2:.1f} MB)")
    return joined


def _chown_tree(path: Path, uid: int, gid: int) -> None:
    try:
        os.chown(path, uid, gid, follow_symlinks=False)
    except OSError:
        pass
    for root, dirs, files in os.walk(path):
        for name in dirs + files:
            try:
                os.chown(Path(root) / name, uid, gid, follow_symlinks=False)
            except OSError:
                continue


def _strip_prefix(member: tarfile.TarInfo, dest: Path) -> tarfile.TarInfo:
    """tarfile-фильтр для членов sandbox_users/<slug>/…: срезать префикс перед data-фильтром."""
    if member.name.startswith(SANDBOX_PREFIX + "/"):
        member.name = member.name[len(SANDBOX_PREFIX) + 1:]
    return tarfile.data_filter(member, dest)


def _wipe(target: Path) -> None:
    if not target.is_dir():
        return
    for child in target.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


def _extract_members(tar: tarfile.TarFile, members: list, target: Path,
                     rename: bool = False) -> None:
    target.mkdir(parents=True, exist_ok=True)
    if rename:
        extract_filter = _strip_prefix
    else:
        extract_filter = "data"
    try:
        tar.extractall(target, members=members, filter=extract_filter)
    except TypeError:  # Python < 3.12
        tar.extractall(target, members=members)


def _norm(name: str) -> str:
    while name.startswith("./"):
        name = name[2:]
    return name


def _slug_of(name: str) -> str:
    parts = name.split("/")
    return parts[1] if len(parts) >= 2 else ""


def read_manifest(archive: Path) -> dict | None:
    try:
        with tarfile.open(archive) as tar:
            handle = tar.extractfile(MANIFEST_NAME)
            if handle is None:
                return None
            data = json.loads(handle.read().decode("utf-8"))
    except (KeyError, tarfile.TarError, json.JSONDecodeError, OSError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("files"), dict) else None


def archive_names(archive: Path) -> set[str]:
    with tarfile.open(archive) as tar:
        return {_norm(m.name) for m in tar.getmembers() if m.isfile()}


def extract(archive: Path, target: Path, force: bool) -> None:
    """Legacy full-archive restore (single tar.gz, no media_manifest.json)."""
    with tarfile.open(archive) as tar:
        members = tar.getmembers()
        for m in members:
            m.name = _norm(m.name)
        sb_members = [
            m for m in members
            if m.name == SANDBOX_PREFIX or m.name.startswith(SANDBOX_PREFIX + "/")
        ]
        sb_ids = {id(m) for m in sb_members}
        data_members = [m for m in members if id(m) not in sb_ids]

        if target.is_dir() and any(target.iterdir()):
            if not force:
                raise SystemExit(f"{target} is not empty — use --force to overwrite")
            _wipe(target)
        if data_members:
            _extract_members(tar, data_members, target)
            try:
                shutil.chown(target, AI_USER, AI_USER)
                for path in target.rglob("*"):
                    shutil.chown(path, AI_USER, AI_USER)
            except (KeyError, PermissionError):
                pass
            log(f"extracted webui data into {target}")

        slugs = sorted({s for s in (_slug_of(m.name) for m in sb_members) if s})
        if not slugs:
            return
        SANDBOX_USERS.mkdir(parents=True, exist_ok=True)
        wanted: list[str] = []
        for slug in slugs:
            user_dir = SANDBOX_USERS / slug
            if user_dir.exists() and force:
                _wipe(user_dir)
            elif user_dir.exists() and any(user_dir.iterdir()):
                log(f"skip {slug}: {user_dir} exists and is not empty (use --force)")
                continue
            wanted.append(slug)
        if not wanted:
            return
        wanted_set = set(wanted)
        selected = [m for m in sb_members if _slug_of(m.name) in wanted_set]
        _extract_members(tar, selected, SANDBOX_USERS, rename=True)
        for slug in wanted:
            user_dir = SANDBOX_USERS / slug
            _chown_tree(user_dir, SB_UID, SB_GID)
            agents = user_dir / ".agents"
            if agents.is_dir():
                _chown_tree(agents, 0, 0)
            log(f"extracted sandbox user {slug} → {user_dir}")


def extract_incremental(archives_newest_first: list[Path], manifest: dict,
                        target: Path, force: bool) -> None:
    needed = {_norm(str(k)): v for k, v in manifest["files"].items()}
    if not needed:
        log("manifest пуст — восстанавливать нечего")
        return
    if target.is_dir() and any(target.iterdir()):
        if not force:
            raise SystemExit(f"{target} is not empty — use --force to overwrite")
        _wipe(target)

    extracted: set[str] = set()
    touched_slugs: set[str] = set()
    skipped_slugs: set[str] = set()
    data_extracted: list[str] = []

    for archive in archives_newest_first:
        with tarfile.open(archive) as tar:
            members = []
            for m in tar.getmembers():
                m.name = _norm(m.name)
                if not m.isfile() or m.name == MANIFEST_NAME:
                    continue
                if m.name not in needed or m.name in extracted:
                    continue
                if m.name.startswith(SANDBOX_PREFIX + "/"):
                    slug = _slug_of(m.name)
                    user_dir = SANDBOX_USERS / slug
                    if user_dir.exists() and any(user_dir.iterdir()) and not force:
                        if slug not in skipped_slugs:
                            skipped_slugs.add(slug)
                            log(f"skip {slug}: {user_dir} exists and is not empty (use --force)")
                        continue
                members.append(m)
            if not members:
                continue
            data_members = [m for m in members if not m.name.startswith(SANDBOX_PREFIX + "/")]
            sb_members = [m for m in members if m.name.startswith(SANDBOX_PREFIX + "/")]
            if data_members:
                names = [m.name for m in data_members]
                _extract_members(tar, data_members, target)
                for name in names:
                    data_extracted.append(name)
                    extracted.add(name)
            if sb_members:
                # _strip_prefix переписывает m.name при распаковке — запомнить до неё
                sb_records = [(m.name, _slug_of(m.name)) for m in sb_members]
                SANDBOX_USERS.mkdir(parents=True, exist_ok=True)
                _extract_members(tar, sb_members, SANDBOX_USERS, rename=True)
                for name, slug in sb_records:
                    extracted.add(name)
                    touched_slugs.add(slug)

    for name in data_extracted:
        try:
            shutil.chown(target / name, AI_USER, AI_USER)
        except (KeyError, PermissionError, OSError):
            pass
    if data_extracted:
        try:
            shutil.chown(target, AI_USER, AI_USER)
        except (KeyError, PermissionError, OSError):
            pass
        log(f"extracted {len(data_extracted)} webui data files into {target}")

    for slug in sorted(touched_slugs):
        user_dir = SANDBOX_USERS / slug
        _chown_tree(user_dir, SB_UID, SB_GID)
        agents = user_dir / ".agents"
        if agents.is_dir():
            _chown_tree(agents, 0, 0)
        log(f"extracted sandbox user {slug} → {user_dir}")

    missing = sorted(set(needed) - extracted)
    if missing:
        raise SystemExit(
            f"{len(missing)} файлов из манифеста не нашлось в скачанных наборах, "
            f"например {missing[0]} — цепочка инкрементов неполная"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", help="URL реестра (например, raw из hermes-state)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true", help="перезаписать непустой webui_data")
    parser.add_argument("--target", default=str(WEBUI_DATA))
    args = parser.parse_args()

    token = os.environ.get("FILE_BOT_TOKEN")
    if not token:
        raise SystemExit("FILE_BOT_TOKEN missing (notifications/.env)")

    entries = webui_sets(fetch_registry(args.registry))
    if not entries:
        raise SystemExit(f"no '{DB_NAME}' set in registry")
    newest = entries[0]
    log(
        f"set: {newest['dump']} · {int(newest.get('size', 0)) / 1024**2:.0f} MB · "
        f"{len(newest.get('parts') or [])} parts · {newest.get('created_at')}"
    )
    if args.dry_run:
        log(f"[dry-run] candidate sets: {len(entries)}; nothing downloaded")
        return 0

    archive = download(token, newest, WORK)
    manifest = read_manifest(archive)
    archives = [archive]
    if manifest is not None:
        needed = {_norm(str(k)) for k in manifest["files"]}
        have = archive_names(archive)
        for entry in entries[1:]:
            if needed <= have:
                break
            extra = download(token, entry, WORK)
            archives.append(extra)
            have |= archive_names(extra)
        log(f"incremental chain: {len(archives)} set(s), {len(manifest['files'])} files in manifest")
        extract_incremental(archives, manifest, Path(args.target), args.force)
    else:
        log("legacy full archive (no manifest)")
        extract(archive, Path(args.target), args.force)
    log("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
