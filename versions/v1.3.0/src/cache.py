"""按已知位置与文件类型清理缓存，跳过存档和未知数据。"""

import os
import re

from fsops import ManagerError, checked_path, info, linked, remove_file

CACHE_DIRS = (
    "d3d12/cache", "d3d12/cache-2", "d3d12/shader_cache", "d3d12/shader-cache",
    "d3d12/shadercache", "d3d12/pipeline_cache", "d3d12/pipeline-cache",
    "cache", "cache-nvidia-2",
)
CACHE_EXTENSIONS = {".cache", ".bin", ".blob", ".pso", ".dxil", ".spv", ".dxbc", ".cso", ".cache2"}
PROTECTED = {
    "data", "userdata", "user", "users", "profiles", "profile", "sgta", "savedgames", "storage",
}


def protected(name):
    key = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", name.casefold())
    stem = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", name.split(".", 1)[0].casefold())
    return stem in PROTECTED or any(
        marker in key for marker in ("save", "sgta", "slot", "存档", "保存", "profile", "userdata")
    )


def clean_external(runtime, caches, launcher, report):
    local, roaming = runtime.external_roots()
    count = 0
    if caches:
        locations = [(local, "Leonida/" + relative) for relative in CACHE_DIRS]
        locations.extend((root, relative) for root in dict.fromkeys((local, roaming))
                         for relative in ("darner/cache", "Leila/cache"))
        for root, relative in locations:
            try:
                directory = checked_path(root, relative)
            except ManagerError:
                report(f"跳过链接目录（{relative}）。")
                continue
            if not directory.is_dir():
                continue
            for current, dirs, files in os.walk(directory, topdown=True, followlinks=False):
                current_path = checked_path(current)
                dirs[:] = [
                    name for name in dirs
                    if not protected(name) and (metadata := info(current_path / name)) and not linked(metadata)
                ]
                for name in files:
                    path = current_path / name
                    metadata = info(path)
                    if not metadata or linked(metadata) or protected(name):
                        continue
                    if path.suffix.casefold() in CACHE_EXTENSIONS and path.is_file():
                        remove_file(checked_path(path))
                        count += 1
        report(f"已清理 {count} 个已识别的缓存文件，存档目录受到保护。")
    if launcher:
        path = checked_path(roaming, "Leonida/launcher.json")
        if path.is_file():
            remove_file(path)
            report("已清理 Leonida 启动器配置。")
        else:
            report("没有找到 Leonida 启动器配置。")
    return count
