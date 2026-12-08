"""存档交互计划与单次启动会话。磁盘事务交由 saves 模块处理。"""

import re
import time
import uuid
from pathlib import Path

from fsops import ManagerError, checked_path, inside
from processes import KNOWN_IMAGES, process_images
from runtime import save_json
from saves import SaveStore, empty_manifest


class SaveCoordinator:
    def save_store(self):
        return SaveStore(self.runtime, self.ensure_stopped, self.report)

    def save_settings(self, **values):
        updated = self.config | values
        save_json(self.config_path, updated)
        self.config = updated

    def save_set_prompt(self, enabled):
        self.save_settings(save_prompt_on_launch=bool(enabled))

    def save_add_root(self, path, name=None, title_id=None):
        store = self.save_store()
        path = store.validate_custom(path)
        item = {"id": "custom:" + uuid.uuid4().hex, "name": name or path.name, "path": str(path)}
        if title_id:
            if not re.fullmatch(r"[0-9a-fA-F]{8}", title_id):
                raise ManagerError("Title ID 请填写 8 位十六进制编号。")
            item["title_id"] = title_id.upper()
        roots = self.config.get("custom_save_roots")
        roots = roots if isinstance(roots, list) else []
        self.save_settings(custom_save_roots=[*roots, item])
        return item["id"]

    def save_remove_root(self, source_id):
        roots = self.config.get("custom_save_roots")
        roots = roots if isinstance(roots, list) else []
        self.save_settings(custom_save_roots=[
            item for item in roots if not (isinstance(item, dict) and item.get("id") == source_id)
        ])

    def save_mapping_key(self, entry):
        active = self.active or {}
        origin = active.get("source") or self.config.get("game_dir") or ""
        entry = Path(entry) if entry else None
        root = self.root
        relative = entry.relative_to(root).as_posix() if entry and root and inside(entry, root) else str(entry or "")
        return str(origin).casefold() + "|" + relative.casefold()

    def save_bind(self, entry, source_id):
        sources = self.save_store().sources(self.config)
        if source_id is not None and (source_id not in sources or source_id == "central"):
            raise ManagerError("请选择当前启动器使用的外部存档来源。")
        mappings = self.config.get("save_source_mappings")
        mappings = dict(mappings) if isinstance(mappings, dict) else {}
        key = self.save_mapping_key(entry)
        if source_id is None:
            mappings.pop(key, None)
        else:
            mappings[key] = source_id
        self.save_settings(save_source_mappings=mappings)

    def save_target(self, entry, sources):
        entry = Path(entry) if entry else next(iter(self.options()), None)
        mappings = self.config.get("save_source_mappings")
        if isinstance(mappings, dict):
            explicit = mappings.get(self.save_mapping_key(entry))
            if isinstance(explicit, str) and explicit in sources and explicit != "central":
                return explicit
        names = {
            "darner.exe": "darner", "leila.exe": "leila", "victory.exe": "victory",
            "leonida.exe": "leonida", "play-d3d12.ps1": "leonida", "play-nvidia.ps1": "leonida",
        }
        if entry and entry.name.casefold() in names:
            return names[entry.name.casefold()]
        active = self.active or {}
        text = " ".join(str(active.get(field, "")) for field in ("name", "source"))
        tokens = set(re.findall(r"[a-z]+", text.casefold()))
        matched = set()
        for token, identifier in (("darner", "darner"), ("leila", "leila"), ("victory", "victory"),
                                  ("leonida", "leonida"), ("mandy", "leonida")):
            if token in tokens:
                matched.add(identifier)
        return next(iter(matched)) if len(matched) == 1 else None

    def save_inventory(self):
        store = self.save_store()
        sources = store.sources(self.config)
        images = {}
        errors = {}
        for source_id, source in sources.items():
            try:
                images[source_id] = store.scan(source)
            except (ManagerError, OSError) as error:
                errors[source_id] = str(error)
                images[source_id] = {}
        return store, sources, images, errors

    def save_dashboard(self, entry=None):
        store, sources, images, errors = self.save_inventory()
        snapshots = [
            {"id": snap.id, "source_name": snap.name, "title": snap.title,
             "mtime_ns": int(snap.created * 1_000_000_000), "reason": snap.reason}
            for snap in store.snapshots()
        ]
        return {
            "sources": [
                {"id": source.id, "name": source.name, "path": str(source.path),
                 "error": errors.get(source_id),
                 "titles": {title: {"count": image.count, "mtime_ns": image.latest_ns}
                            for title, image in images[source_id].items()}}
                for source_id, source in sources.items()
            ],
            "target_id": self.save_target(entry, sources),
            "custom_ids": [key for key in sources if key.startswith("custom:")],
            "snapshots": snapshots,
            "prompt": self.config.get("save_prompt_on_launch", True) is not False,
        }

    @staticmethod
    def save_image(images, source_id, title):
        return images.get(source_id, {}).get(title, empty_manifest(title))

    def save_recommendations(self, store, sources, images, target_id):
        target = sources[target_id]
        titles = sorted({title for group in images.values() for title in group})
        result = {}
        for title in titles:
            current = self.save_image(images, target_id, title)
            candidates = []
            conflict = False
            for source_id, source in sources.items():
                image = self.save_image(images, source_id, title)
                if source_id == target_id or not image.count or image.digest == current.digest:
                    continue
                baseline = store.common_digest(source, target, title)
                if baseline is not None and image.digest == baseline:
                    continue
                conflict |= bool(current.count and (baseline is None or current.digest != baseline))
                candidates.append((source, image))
            if not candidates:
                continue
            conflict |= len({image.digest for _, image in candidates}) > 1
            candidates.sort(key=lambda pair: (pair[1].latest_ns, pair[0].id), reverse=True)
            result[title] = (candidates, conflict)
        return result

    def save_view(self, plan, *, conflict=False, alternatives=(), inventory=None):
        view = {
            "title": plan.title, "source_id": plan.source.id, "source_name": plan.source.name,
            "target_id": plan.target.id, "target_name": plan.target.name,
            "source_mtime_ns": plan.source_manifest.latest_ns,
            "target_mtime_ns": plan.target_manifest.latest_ns, "count": plan.source_manifest.count,
            "added": list(plan.added), "changed": list(plan.changed), "removed": list(plan.removed),
            "conflict": conflict,
            "alternatives": [{"id": source.id, "name": source.name, "mtime_ns": image.latest_ns}
                             for source, image in alternatives],
            "_plan": plan, "_inventory": inventory or {},
        }
        return view

    def save_plan(self, source_id, target_id, title):
        self.ensure_stopped()
        store, sources, images, errors = self.save_inventory()
        if target_id not in sources or target_id in errors:
            raise ManagerError("目标存档来源不可用，请检查路径或手动绑定。")
        suggestions = self.save_recommendations(store, sources, images, target_id)
        candidates, conflict = suggestions.get(title, ([], False))
        if source_id is None:
            if not candidates:
                raise ManagerError("没有发现需要同步的更新存档。")
            source_id = candidates[0][0].id
        if source_id not in sources or source_id in errors or source_id == target_id:
            raise ManagerError("请选择两个可用且不同的存档来源。")
        plan = store.preview(sources[source_id], sources[target_id], title)
        if not plan.source_manifest.count:
            raise ManagerError("源目录没有可同步的存档文件。")
        inventory = {key: self.save_image(images, key, title).digest for key in sources if key not in errors}
        return self.save_view(plan, conflict=conflict, alternatives=candidates, inventory=inventory)

    def save_apply(self, view, choice="take"):
        self.ensure_stopped()
        if "_selected_source" in view:
            view = self.save_plan(view["_selected_source"], view["target_id"], view["title"])
        store = self.save_store()
        sources = store.sources(self.config)
        target = sources.get(view["target_id"])
        if target is None:
            raise ManagerError("目标存档来源已移除，请刷新后重试。")
        plan = view["_plan"]
        if target.path != plan.target.path:
            raise ManagerError("目标存档路径已变化，请重新预览。")
        if "_snapshot" in view:
            return store.restore(view["_snapshot"], target, expected_digest=plan.target_manifest.digest,
                                 expected_source=plan.source_manifest.digest)
        source = sources.get(view["source_id"])
        if source is None or source.path != plan.source.path:
            raise ManagerError("源存档路径已变化，请重新预览。")
        extra = []
        if view.get("conflict"):
            for source_id, expected in view["_inventory"].items():
                if source_id in sources:
                    extra.append((sources[source_id], expected))
        if choice == "keep":
            central = sources["central"]
            central_plan = store.preview(target, central, plan.title)
            expected = view["_inventory"].get("central")
            if expected is None or central_plan.target_manifest.digest != expected:
                raise ManagerError("中央库在确认后发生变化，请重新预览。")
            extra.extend(((source, plan.source_manifest.digest), (target, plan.target_manifest.digest)))
            return store.sync(central_plan, backup_sources=extra)
        if choice != "take":
            raise ManagerError("无法识别存档操作。")
        return store.sync(plan, backup_sources=extra)

    def save_backup(self, source_id, title):
        self.ensure_stopped()
        sources = self.save_store().sources(self.config)
        return self.save_store().backup(sources[source_id], title)

    def save_restore_plan(self, snapshot_id, target_id):
        self.ensure_stopped()
        store = self.save_store()
        sources = store.sources(self.config)
        if target_id not in sources:
            raise ManagerError("请选择恢复目标。")
        plan = store.preview_restore(snapshot_id, sources[target_id])
        view = self.save_view(plan)
        view["_snapshot"] = snapshot_id
        return view

    def save_launch_plans(self, entry):
        self.ensure_stopped()
        self.save_store().recover(self.config)
        if self.config.get("save_prompt_on_launch", True) is False:
            return []
        store, sources, images, errors = self.save_inventory()
        target_id = self.save_target(entry, sources)
        if target_id is None:
            self.report("当前包的存档来源尚未明确，可在“存档同步”中设置映射。")
            return []
        if target_id in errors:
            raise ManagerError("当前包存档目录不可读取。请检查目录，或关闭启动前存档检查后重试。")
        return [self.save_plan(None, target_id, title)
                for title in self.save_recommendations(store, sources, images, target_id)]

    def launch_with_saves(self, entry, decisions):
        self.ensure_stopped()
        skipped = set()
        for view, choice in decisions:
            if choice == "skip":
                skipped.add(view["title"])
            else:
                self.save_apply(view, choice)
        store, sources, images, errors = self.save_inventory()
        target_id = self.save_target(entry, sources)
        session = None
        if target_id and target_id not in errors and "central" not in errors:
            risky = self.save_recommendations(store, sources, images, target_id)
            unresolved = {
                title for title in risky
                if self.save_image(images, target_id, title).digest != self.save_image(images, "central", title).digest
            }
            session = {
                "target": sources[target_id], "central": sources["central"],
                "before": images[target_id], "central_before": images["central"],
                "skip": skipped | unresolved, "entry": str(entry),
            }
        self.launch(entry)
        self.save_session = session

    def finish_save_session(self):
        session = self.save_session
        self.save_session = None
        if session is None:
            return
        probe = getattr(self, "save_process_probe", None)
        probe = probe if probe is not None else (set if self.runtime.sandbox else process_images)
        try:
            for _ in range(2):
                if probe() & KNOWN_IMAGES:
                    self.report("入口已退出，仍有游戏或转译器进程运行，本次存档稍后可手动归档。")
                    return
                self.ensure_stopped()
                time.sleep(0.2)
            store = self.save_store()
            current = store.scan(session["target"])
            central = store.scan(session["central"])
            for title, image in current.items():
                before = session["before"].get(title, empty_manifest(title))
                old_central = session["central_before"].get(title, empty_manifest(title))
                new_central = central.get(title, empty_manifest(title))
                if image.digest == before.digest or not image.count:
                    continue
                if title in session["skip"] or old_central.digest != new_central.digest:
                    self.report(f"存档 {title} 存在待确认的不同进度，请在“存档同步”中选择。")
                    continue
                plan = store.preview(session["target"], session["central"], title)
                if plan.source_manifest.digest != image.digest or plan.target_manifest.digest != old_central.digest:
                    raise ManagerError("退出归档期间存档发生变化，请手动检查。")
                store.sync(plan)
                self.report(f"已安全归档 {title} 的新存档到中央库。")
        except (ManagerError, OSError) as error:
            self.report(f"退出存档归档暂未执行，可稍后手动同步（{error}）。")
