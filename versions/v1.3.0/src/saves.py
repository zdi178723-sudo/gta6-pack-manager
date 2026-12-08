"""跨转译包存档探测、基线比对、整套镜像同步与时光机快照。"""

import hashlib
import json
import os
import re
import shutil
import stat
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from fsops import ManagerError, checked_path, info, inside, linked, relative_name, remove_tree, transfer
from runtime import host_appdata, load_json, save_json

MAX_SNAPSHOTS = 20
TITLE_HEX = re.compile(r"^[0-9a-fA-F]{8}$")
TITLE_GUID = re.compile(r"^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")
EXCLUDED_DIRS = {"temp", "tmp", "logs", "log", "cache", "caches", "shadercache", "shader_cache"}
EXCLUDED_FILES = {"crashes.log", "sync_state.json", "tx_journal.json"}
EXCLUDED_SUFFIXES = {".log", ".tmp", ".bak", ".dmp"}
EMPTY_DIGEST = ""


def walk_error(error):
    raise error


@dataclass(frozen=True)
class SaveSource:
    id: str
    name: str
    path: Path
    title_id: str | None = None
    custom: bool = False


@dataclass(frozen=True)
class SaveManifest:
    title: str
    files: dict[str, tuple[str, int, int]]
    digest: str
    latest_ns: int
    count: int


@dataclass(frozen=True)
class SavePlan:
    title: str
    source: SaveSource
    target: SaveSource
    source_manifest: SaveManifest
    target_manifest: SaveManifest
    added: tuple[str, ...]
    changed: tuple[str, ...]
    removed: tuple[str, ...]


@dataclass(frozen=True)
class Snapshot:
    id: str
    source_id: str
    name: str
    title: str
    created: float
    reason: str
    path: Path
    digest: str


def empty_manifest(title):
    return SaveManifest(title=title, files={}, digest=EMPTY_DIGEST, latest_ns=0, count=0)


def normalize_title(name):
    if TITLE_HEX.fullmatch(name):
        return name.upper()
    if TITLE_GUID.fullmatch(name):
        return name.lower()
    return name


def is_title_dir_name(name):
    if not name or name.startswith("."):
        return False
    if name.casefold() in EXCLUDED_DIRS:
        return False
    return bool(TITLE_HEX.fullmatch(name) or TITLE_GUID.fullmatch(name))


def excluded_dir(name):
    return not name or name.startswith(".") or name.casefold() in EXCLUDED_DIRS


def excluded_file(name):
    folded = name.casefold()
    if not folded or folded.startswith(".") or folded in EXCLUDED_FILES:
        return True
    if folded.endswith(".crash.log"):
        return True
    return Path(folded).suffix in EXCLUDED_SUFFIXES


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def manifest_digest(files):
    if not files:
        return EMPTY_DIGEST
    digest = hashlib.sha256()
    for rel in sorted(files, key=str.casefold):
        file_hash, size, _ = files[rel]
        digest.update(f"{rel}\0{file_hash}\0{size}\n".encode("utf-8"))
    return digest.hexdigest()


def scan_title_directory(directory, title):
    directory = checked_path(directory)
    if not directory.is_dir():
        return empty_manifest(title)
    files = {}
    latest_ns = 0
    for root, dirs, names in os.walk(directory, topdown=True, followlinks=False, onerror=walk_error):
        root_path = checked_path(root)
        kept = []
        for name in sorted(dirs, key=str.casefold):
            if excluded_dir(name):
                continue
            child = root_path / name
            child_stat = info(child)
            if child_stat is None:
                raise ManagerError(f"存档扫描期间路径消失（{child}），请重新预览。")
            if child_stat is None or linked(child_stat) or not stat.S_ISDIR(child_stat.st_mode):
                continue
            kept.append(name)
        dirs[:] = kept
        for name in sorted(names, key=str.casefold):
            if excluded_file(name):
                continue
            child = root_path / name
            child_stat = info(child)
            if child_stat is None:
                raise ManagerError(f"存档扫描期间路径消失（{child}），请重新预览。")
            if child_stat is None or linked(child_stat) or not stat.S_ISREG(child_stat.st_mode):
                continue
            rel = child.relative_to(directory).as_posix()
            relative_name(rel)
            file_hash = sha256_file(child)
            after = child.stat()
            if (not os.path.samestat(child_stat, after) or child_stat.st_size != after.st_size
                    or child_stat.st_mtime_ns != after.st_mtime_ns):
                raise ManagerError(f"扫描期间存档发生变化（{child}），请重新预览。")
            files[rel] = (file_hash, child_stat.st_size, child_stat.st_mtime_ns)
            if child_stat.st_mtime_ns > latest_ns:
                latest_ns = child_stat.st_mtime_ns
    return SaveManifest(
        title=title, files=files, digest=manifest_digest(files),
        latest_ns=latest_ns, count=len(files),
    )


def copy_save_files(source_dir, destination_dir, manifest):
    destination_dir.mkdir(parents=True, exist_ok=True)
    for rel, (expected_hash, _, _) in sorted(manifest.files.items(), key=lambda pair: pair[0].casefold()):
        src = checked_path(source_dir, rel)
        dst = checked_path(destination_dir, rel)
        dst.parent.mkdir(parents=True, exist_ok=True)
        transfer(src, dst)
        if sha256_file(dst) != expected_hash:
            raise ManagerError(f"存档文件校验失败（{rel}），已中止覆盖。")


def copy_excluded_items(existing_dir, stage_dir):
    if not existing_dir.is_dir():
        return
    for root, dirs, names in os.walk(existing_dir, topdown=True, followlinks=False, onerror=walk_error):
        root_path = checked_path(root)
        rel_root = root_path.relative_to(existing_dir)
        in_excluded_dir = any(excluded_dir(part) for part in rel_root.parts)
        kept = []
        for name in sorted(dirs, key=str.casefold):
            child = root_path / name
            child_stat = info(child)
            if child_stat is None or linked(child_stat) or not stat.S_ISDIR(child_stat.st_mode):
                continue
            if in_excluded_dir or excluded_dir(name):
                target_sub = stage_dir / child.relative_to(existing_dir)
                target_sub.mkdir(parents=True, exist_ok=True)
            kept.append(name)
        dirs[:] = kept
        for name in sorted(names, key=str.casefold):
            child = root_path / name
            child_stat = info(child)
            if child_stat is None or linked(child_stat) or not stat.S_ISREG(child_stat.st_mode):
                continue
            if not (in_excluded_dir or excluded_file(name)):
                continue
            rel = child.relative_to(existing_dir).as_posix()
            dst = checked_path(stage_dir, rel)
            if dst.exists():
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            transfer(child, dst)


def pair_key(left_id, right_id):
    ordered = sorted((left_id, right_id))
    return f"{ordered[0]}|{ordered[1]}"


class SaveStore:
    def __init__(self, runtime, ensure_stopped, report=print):
        self.runtime = runtime
        self.ensure_stopped = ensure_stopped
        self.report = report
        self.saves_dir = runtime.root / "saves"
        self.backups_dir = runtime.root / "save_backups"
        self.state_path = self.saves_dir / "sync_state.json"
        self.journal_path = self.saves_dir / "tx_journal.json"
        self.protected_snapshots = set()
        self.batch_backup = False

    def validate_custom(self, path, *, require_exists=True):
        if not isinstance(path, (str, Path)) or not Path(path).is_absolute():
            raise ManagerError("请选择绝对路径的自定义存档目录。")
        raw = Path(os.path.abspath(path))
        if self.runtime.sandbox:
            for blocked in (Path.home() / "AppData", *host_appdata(), self.runtime.project / "shared_runtime"):
                if inside(raw, blocked) or inside(blocked, raw):
                    raise ManagerError("沙箱模式只能添加沙箱隔离目录内的自定义存档路径。")
            if not inside(raw, self.runtime.root):
                raise ManagerError("沙箱模式只能添加本版本 _sandbox_runtime 内的自定义存档目录。")
        for reserved in (
            self.runtime.active, self.runtime.backups, self.runtime.data, self.runtime.staging,
            self.saves_dir, self.backups_dir,
        ):
            if inside(raw, reserved) or inside(reserved, raw):
                raise ManagerError("自定义存档目录不能与管理器内部目录重叠。")
        resolved = checked_path(raw)
        if require_exists and not resolved.is_dir():
            raise ManagerError(f"自定义存档目录不存在（{resolved}）。")
        return resolved

    def _leila_data_dir(self, local, roaming):
        default = local / "Leila" / "data"
        config_file = roaming / "Leila" / "config.json"
        try:
            checked_cfg = checked_path(config_file)
            if not checked_cfg.is_file():
                return default
            data = json.loads(checked_cfg.read_text(encoding="utf-8-sig"))
            install = data.get("install_dir") if isinstance(data, dict) else None
            if isinstance(install, str) and install and Path(install).is_absolute():
                candidate = Path(install) / "data"
                if self.runtime.sandbox and not inside(candidate, self.runtime.root):
                    return default
                return checked_path(candidate)
        except (ManagerError, OSError, UnicodeError, ValueError):
            return default
        return default

    def _leonida_data_dir(self, local):
        preferred = local / "Leonida" / "d3d12" / "data"
        fallback = local / "Leonida" / "d3d12"
        try:
            if checked_path(preferred).is_dir():
                return preferred
            if checked_path(fallback).is_dir():
                for child in fallback.iterdir():
                    child_stat = info(child)
                    if child_stat and not linked(child_stat) and stat.S_ISDIR(child_stat.st_mode):
                        if is_title_dir_name(child.name):
                            return fallback
        except (ManagerError, OSError):
            pass
        return preferred

    def sources(self, config):
        local, roaming = self.runtime.external_roots()
        result = {
            "central": SaveSource("central", "中央存档库", self.saves_dir),
            "darner": SaveSource("darner", "Darner", local / "darner" / "data"),
            "leila": SaveSource("leila", "Leila", self._leila_data_dir(local, roaming)),
            "leonida": SaveSource("leonida", "Leonida (mandy)", self._leonida_data_dir(local)),
            "victory": SaveSource("victory", "VIctory (旧版)", local / "victory" / "data"),
        }
        customs = config.get("custom_save_roots") if isinstance(config, dict) else None
        if isinstance(customs, list):
            for item in customs:
                if not isinstance(item, dict):
                    continue
                source_id = item.get("id")
                raw_path = item.get("path")
                if not isinstance(source_id, str) or not source_id.startswith("custom:"):
                    continue
                if not isinstance(raw_path, str) or not raw_path or not Path(raw_path).is_absolute():
                    continue
                name = str(item.get("name") or Path(raw_path).name)
                title_id = item.get("title_id")
                title_id = normalize_title(title_id) if isinstance(title_id, str) and title_id else None
                result[source_id] = SaveSource(source_id, name, Path(raw_path), title_id=title_id, custom=True)
        return result

    def _resolve_title_dir(self, source, title):
        if not is_title_dir_name(title):
            raise ManagerError("Title ID 格式无效。")
        if source.title_id and normalize_title(source.title_id) != normalize_title(title):
            raise ManagerError("该来源绑定了其他 Title ID。")
        self.validate_source(source)
        base = checked_path(source.path)
        norm = normalize_title(title)
        if source.title_id and normalize_title(source.title_id) == norm:
            nested = base / norm
            if info(nested) is not None and checked_path(nested).is_dir():
                return nested
            return base
        if base.is_dir():
            for child in base.iterdir():
                child_stat = info(child)
                if child_stat and not linked(child_stat) and stat.S_ISDIR(child_stat.st_mode):
                    if normalize_title(child.name) == norm:
                        return child
        return base / norm

    def scan(self, source):
        self.validate_source(source)
        base = checked_path(source.path)
        if not base.exists():
            return {}
        if not base.is_dir():
            raise ManagerError(f"存档路径不是目录（{base}）。")
        result = {}
        if source.title_id:
            title = normalize_title(source.title_id)
            directory = self._resolve_title_dir(source, title)
            manifest = scan_title_directory(directory, title)
            if manifest.count:
                result[title] = manifest
            return result
        for child in sorted(base.iterdir(), key=lambda item: item.name.casefold()):
            child_stat = info(child)
            if child_stat is None or linked(child_stat) or not stat.S_ISDIR(child_stat.st_mode):
                continue
            if not is_title_dir_name(child.name):
                continue
            title = normalize_title(child.name)
            manifest = scan_title_directory(child, title)
            if manifest.count:
                result[title] = manifest
        return result

    def validate_source(self, source):
        if self.runtime.sandbox and not inside(source.path, self.runtime.root):
            raise ManagerError("沙箱存档路径越界。")
        checked_path(source.path)
        if source.custom:
            self.validate_custom(source.path)
        if source.title_id and not is_title_dir_name(source.title_id):
            raise ManagerError("Title ID 格式无效。")

    def _load_state(self):
        defaults = {"schema_version": 1, "sources": {}, "pairs": {}}
        if not self.state_path.exists():
            return defaults
        data = load_json(self.state_path, defaults)
        if not isinstance(data.get("sources"), dict):
            data["sources"] = {}
        if not isinstance(data.get("pairs"), dict):
            data["pairs"] = {}
        return data

    def _save_state(self, data):
        checked_path(self.saves_dir).mkdir(parents=True, exist_ok=True)
        save_json(self.state_path, data)

    def _record_baseline(self, source, target, title, digest, files):
        state = self._load_state()
        now = time.time()
        entry_meta = {"digest": digest, "updated_at": now, "file_count": len(files)}
        for item in (source, target):
            if item.id.startswith("snapshot:"):
                continue
            per_source = state["sources"].setdefault(item.id, {})
            if isinstance(per_source, dict):
                per_source[title] = entry_meta | {"path": str(item.path)}
        if not source.id.startswith("snapshot:") and not target.id.startswith("snapshot:"):
            key = pair_key(source.id, target.id)
            per_pair = state["pairs"].setdefault(key, {})
            if isinstance(per_pair, dict):
                per_pair[title] = {
                    "digest": digest, "updated_at": now,
                    "paths": {source.id: str(source.path), target.id: str(target.path)},
                }
        self._save_state(state)

    def common_digest(self, source, target, title):
        state = self._load_state()
        key = pair_key(source.id, target.id)
        pair_record = state["pairs"].get(key, {}).get(title) if isinstance(state["pairs"].get(key), dict) else None
        if isinstance(pair_record, dict):
            paths = pair_record.get("paths")
            if isinstance(paths, dict) and (
                paths.get(source.id) == str(source.path) and paths.get(target.id) == str(target.path)
            ):
                digest = pair_record.get("digest")
                if isinstance(digest, str) and digest:
                    return digest
        src_rec = state["sources"].get(source.id, {}).get(title) if isinstance(state["sources"].get(source.id), dict) else None
        dst_rec = state["sources"].get(target.id, {}).get(title) if isinstance(state["sources"].get(target.id), dict) else None
        if isinstance(src_rec, dict) and isinstance(dst_rec, dict):
            if src_rec.get("path") == str(source.path) and dst_rec.get("path") == str(target.path):
                if src_rec.get("digest") and src_rec.get("digest") == dst_rec.get("digest"):
                    return src_rec["digest"]
        return None

    def preview(self, source, target, title):
        norm = normalize_title(title)
        self._resolve_title_dir(source, norm)
        self._resolve_title_dir(target, norm)
        source_manifest = self.scan(source).get(norm, empty_manifest(norm))
        target_manifest = self.scan(target).get(norm, empty_manifest(norm))
        added = tuple(sorted(name for name in source_manifest.files if name not in target_manifest.files))
        removed = tuple(sorted(name for name in target_manifest.files if name not in source_manifest.files))
        changed = tuple(sorted(
            name for name in source_manifest.files
            if name in target_manifest.files and source_manifest.files[name][0] != target_manifest.files[name][0]
        ))
        return SavePlan(
            title=norm, source=source, target=target,
            source_manifest=source_manifest, target_manifest=target_manifest,
            added=added, changed=changed, removed=removed,
        )

    def snapshots(self):
        if not self.backups_dir.exists():
            return []
        base = checked_path(self.backups_dir)
        items = []
        for child in base.iterdir():
            child_stat = info(child)
            if child_stat is None or linked(child_stat) or not stat.S_ISDIR(child_stat.st_mode):
                continue
            meta_file = child / "meta.json"
            if not meta_file.is_file():
                continue
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8-sig"))
                if not isinstance(meta, dict):
                    continue
                if child.name != meta.get("id"):
                    continue
                items.append(Snapshot(
                    id=str(meta["id"]),
                    source_id=str(meta.get("source_id", "")),
                    name=str(meta.get("name", "存档备份")),
                    title=normalize_title(str(meta["title"])),
                    created=float(meta.get("created", child_stat.st_mtime)),
                    reason=str(meta.get("reason", "backup")),
                    path=child,
                    digest=str(meta.get("digest", "")),
                ))
            except (KeyError, TypeError, ValueError, OSError, UnicodeError):
                continue
        items.sort(key=lambda item: (item.created, item.id), reverse=True)
        return items

    def _prune_snapshots(self, keep_id=None):
        all_snaps = self.snapshots()
        protected = self.protected_snapshots | {keep_id}
        kept = sum(snap.id in protected for snap in all_snaps)
        for snap in all_snaps:
            if snap.id in protected:
                continue
            kept += 1
            if kept <= MAX_SNAPSHOTS:
                continue
            try:
                remove_tree(snap.path, self.backups_dir)
            except (ManagerError, OSError):
                pass

    def backup(self, source, title, *, reason="manual", keep_id=None):
        self.ensure_stopped()
        if not self.batch_backup:
            self.protected_snapshots.clear()
        norm = normalize_title(title)
        manifest = self.scan(source).get(norm, empty_manifest(norm))
        if not manifest.count:
            raise ManagerError(f"来源“{source.name}”中没有可备份的 {norm} 存档文件。")
        checked_path(self.backups_dir).mkdir(parents=True, exist_ok=True)
        now = time.time()
        # 排序时间严格递增，系统时钟回拨仍保留本次覆盖前快照。
        now = max(now, max((snap.created for snap in self.snapshots()), default=0) + 0.001)
        safe = re.sub(r"[^\w.-]", "_", source.id)[:24].strip("._") or "save"
        snap_id = f"{time.strftime('%Y%m%d_%H%M%S', time.localtime(now))}_{safe}_{norm}_{uuid.uuid4().hex[:6]}"
        stage = checked_path(self.backups_dir, f".staging-{snap_id}")
        final = checked_path(self.backups_dir, snap_id)
        try:
            files_dir = stage / "files"
            src_dir = self._resolve_title_dir(source, norm)
            copy_save_files(src_dir, files_dir, manifest)
            meta = {
                "schema_version": 1, "id": snap_id, "source_id": source.id,
                "name": source.name, "title": norm, "created": now,
                "reason": reason, "digest": manifest.digest, "count": manifest.count,
            }
            save_json(stage / "meta.json", meta)
            stage.rename(final)
        except Exception:
            if stage.exists():
                remove_tree(stage, self.backups_dir)
            raise
        self.protected_snapshots.add(snap_id)
        self._prune_snapshots(keep_id=keep_id)
        self.report(f"已创建存档快照 {snap_id}（{source.name} / {norm}）。")
        return Snapshot(
            id=snap_id, source_id=source.id, name=source.name, title=norm,
            created=now, reason=reason, path=final, digest=manifest.digest,
        )

    def _find_snapshot(self, snapshot_id):
        for snap in self.snapshots():
            if snap.id == snapshot_id:
                return snap
        raise ManagerError(f"找不到指定的存档快照（{snapshot_id}）。")

    def preview_restore(self, snapshot_id, target):
        snap = self._find_snapshot(snapshot_id)
        files_dir = checked_path(snap.path, "files")
        if not files_dir.is_dir():
            raise ManagerError("快照数据目录缺失，无法恢复。")
        virtual_source = SaveSource(
            id=f"snapshot:{snap.id}", name=f"快照 · {snap.name}",
            path=files_dir, title_id=snap.title,
        )
        plan = self.preview(virtual_source, target, snap.title)
        if not snap.digest or plan.source_manifest.digest != snap.digest:
            raise ManagerError("快照摘要不符，已停止恢复并保留目标。")
        if not plan.source_manifest.count:
            raise ManagerError("该快照没有可恢复的存档文件。")
        return plan

    def _atomic_mirror(self, source_dir, source_manifest, target_source, title, expected_target):
        target_dir = self._resolve_title_dir(target_source, title)
        parent = checked_path(target_dir.parent)
        parent.mkdir(parents=True, exist_ok=True)
        checked_path(self.saves_dir).mkdir(parents=True, exist_ok=True)
        tx = uuid.uuid4().hex[:12]
        stage_dir = checked_path(parent, f".save-stage-{tx}")
        old_dir = checked_path(parent, f".save-old-{tx}")
        try:
            copy_save_files(source_dir, stage_dir, source_manifest)
            if target_dir.is_dir():
                copy_excluded_items(target_dir, stage_dir)
            journal = {
                "schema_version": 1, "tx": tx, "phase": "swapping",
                "target_dir": str(target_dir), "stage_dir": str(stage_dir), "old_dir": str(old_dir),
                "source_id": target_source.id, "title": title,
                "new_digest": source_manifest.digest, "old_digest": expected_target,
                "stage_identity": list(self._identity(stage_dir)),
            }
            save_json(self.journal_path, journal)
            moved_old = False
            if target_dir.exists():
                target_dir.rename(old_dir)
                moved_old = True
            try:
                actual = old_dir if moved_old else target_dir
                if scan_title_directory(actual, title).digest != expected_target:
                    raise ManagerError("目标在备份后发生变化，已保留原目录，请重新预览。")
                self.ensure_stopped()
                stage_dir.rename(target_dir)
            except Exception:
                if moved_old and old_dir.exists() and not target_dir.exists():
                    old_dir.rename(target_dir)
                    self.journal_path.unlink()
                raise
            save_json(self.journal_path, journal | {"phase": "cleanup"})
            # 保留移出的原树，避免其他进程持有的写句柄在校验后继续写入而丢失。
            # 这些同级恢复副本不参与存档探测，也不自动轮换删除。
            if old_dir.exists():
                self.report(f"已保留交换前的存档恢复副本（{old_dir}），核对进度后可手动整理。")
            self.journal_path.unlink(missing_ok=True)
        except Exception:
            if stage_dir.exists() and not self.journal_path.exists():
                try:
                    remove_tree(stage_dir, parent)
                except (ManagerError, OSError):
                    pass
            raise

    @staticmethod
    def _identity(path):
        status = path.stat()
        return status.st_dev, status.st_ino

    def recover(self, _config=None):
        if not self.journal_path.exists():
            return
        try:
            self.ensure_stopped()
            journal = load_json(self.journal_path, {})
            target_raw = journal.get("target_dir")
            stage_raw = journal.get("stage_dir")
            old_raw = journal.get("old_dir")
            if not all(isinstance(v, str) and v for v in (target_raw, stage_raw, old_raw)):
                raise ManagerError("存档事务记录不完整，请保留日志及同级恢复目录。")
            target_dir = checked_path(target_raw)
            stage_dir = checked_path(stage_raw)
            old_dir = checked_path(old_raw)
            parent = target_dir.parent
            tx = journal.get("tx")
            if (not isinstance(tx, str) or not re.fullmatch(r"[a-f0-9]{3,32}", tx)
                    or journal.get("phase") not in {"swapping", "cleanup"}
                    or stage_dir != parent / f".save-stage-{tx}"
                    or old_dir != parent / f".save-old-{tx}"
                    or target_dir in (stage_dir, old_dir)):
                raise ManagerError("存档事务路径或阶段无效，请保留现场。")
            config = _config if _config is not None else load_json(self.runtime.data / "config.json", {})
            sources = self.sources(config)
            source_id, title = journal.get("source_id"), journal.get("title")
            if source_id is None:
                # 旧日志仅允许恢复已知来源中缺失的合法 Title 目录。
                title = target_dir.name
                candidates = [s for s in sources.values() if s.path == parent and not s.title_id]
            else:
                candidates = [sources[source_id]] if source_id in sources else []
            if not is_title_dir_name(title or ""):
                raise ManagerError("存档事务 Title 无效。")
            allowed = False
            for source in candidates:
                base = checked_path(source.path)
                if source.custom:
                    self.validate_custom(base, require_exists=False)
                expected = base if source.title_id else base / normalize_title(title)
                if source.title_id and normalize_title(source.title_id) != normalize_title(title):
                    continue
                if self.runtime.sandbox and not inside(expected, self.runtime.root):
                    continue
                if target_dir == expected or (source.title_id and target_dir == base / normalize_title(title)):
                    allowed = True
            if not allowed:
                raise ManagerError("存档事务不属于已登记来源，已停止恢复。")
            if not target_dir.exists() and old_dir.exists():
                old_dir.rename(target_dir)
                self.report("已恢复上次中断的存档目录替换。")
            elif target_dir.exists():
                identity = journal.get("stage_identity")
                committed = (isinstance(identity, list)
                             and list(self._identity(target_dir)) == identity
                             and scan_title_directory(target_dir, title).digest == journal.get("new_digest"))
                rolled_back = (not old_dir.exists() and journal.get("old_digest") is not None
                               and scan_title_directory(target_dir, title).digest == journal["old_digest"])
                if not committed and not rolled_back:
                    raise ManagerError("存档恢复目标身份不符，已保留新旧目录，请人工核对。")
            elif old_dir.exists() or journal.get("old_digest"):
                raise ManagerError("存档事务缺少原目录，请保留现场。")
            if stage_dir.exists():
                remove_tree(stage_dir, parent)
            self.journal_path.unlink(missing_ok=True)
        except (ManagerError, OSError) as error:
            raise ManagerError(f"存档恢复检查未完成，禁止新事务：{error}") from error

    def sync(self, plan, *, backup_sources=()):
        self.ensure_stopped()
        self.recover()
        norm = normalize_title(plan.title)
        fresh_source = self.scan(plan.source).get(norm, empty_manifest(norm))
        fresh_target = self.scan(plan.target).get(norm, empty_manifest(norm))
        if fresh_source.digest != plan.source_manifest.digest:
            raise ManagerError("源存档在确认后发生变化，请重新预览。")
        if fresh_target.digest != plan.target_manifest.digest:
            raise ManagerError("目标存档在确认后发生变化，请重新预览。")
        if not fresh_source.count:
            raise ManagerError("源目录没有可同步的存档文件。")

        self._resolve_title_dir(plan.target, norm)
        self.protected_snapshots.clear()
        self.batch_backup = True

        try:
            backed_up = set()
            for extra_source, expected_digest in backup_sources:
                if extra_source.id in backed_up:
                    continue
                current = self.scan(extra_source).get(norm, empty_manifest(norm))
                if expected_digest is not None and current.digest != expected_digest:
                    raise ManagerError(f"存档来源“{extra_source.name}”在确认后发生变化，请重新预览。")
                if current.count:
                    self.backup(extra_source, norm, reason="conflict")
                    backed_up.add(extra_source.id)
    
            if fresh_target.count and plan.target.id not in backed_up:
                self.backup(plan.target, norm, reason="sync")
                backed_up.add(plan.target.id)
    
            source_dir = self._resolve_title_dir(plan.source, norm)
            self._atomic_mirror(source_dir, fresh_source, plan.target, norm, fresh_target.digest)
            self._record_baseline(plan.source, plan.target, norm, fresh_source.digest, fresh_source.files)
            self.report(f"已将 {norm} 存档从“{plan.source.name}”同步到“{plan.target.name}”（共 {fresh_source.count} 个文件）。")
        finally:
            self.batch_backup = False

    def restore(self, snapshot_id, target, *, expected_digest=None, expected_source=None):
        self.ensure_stopped()
        self.recover()
        plan = self.preview_restore(snapshot_id, target)
        if expected_source is not None and plan.source_manifest.digest != expected_source:
            raise ManagerError("快照在确认后发生变化，请重新预览。")
        if expected_digest is not None and plan.target_manifest.digest != expected_digest:
            raise ManagerError("目标存档在确认后发生变化，请重新预览。")
        if plan.target_manifest.count:
            self.backup(target, plan.title, reason="restore", keep_id=snapshot_id)
        snap = self._find_snapshot(snapshot_id)
        files_dir = checked_path(snap.path, "files")
        self._atomic_mirror(files_dir, plan.source_manifest, target, plan.title, plan.target_manifest.digest)
        self._prune_snapshots()
        state = self._load_state()
        per_source = state["sources"].setdefault(target.id, {})
        if isinstance(per_source, dict):
            per_source[plan.title] = {
                "digest": plan.source_manifest.digest,
                "updated_at": time.time(),
                "file_count": plan.source_manifest.count,
                "path": str(target.path),
            }
        self._save_state(state)
        self.report(f"已从快照 {snapshot_id} 恢复 {plan.title} 存档到“{target.name}”。")
