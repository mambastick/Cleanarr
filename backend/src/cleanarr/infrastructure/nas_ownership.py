"""Read-only physical ownership checks for an explicitly shared NFS namespace."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import stat
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from cleanarr.application.data_safety import MAX_CONTENT_INVENTORY_PATHS
from cleanarr.application.ports import RadarrClientPort, SonarrClientPort
from cleanarr.domain import DownloaderContentInventory, ExternalServiceError, RadarrMovie

_MOUNT_ESCAPE = re.compile(r"\\([0-7]{3})")


def _path(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or path.anchor != "/" or ".." in path.parts or str(path) != value:
        raise ValueError("Invalid path in the shared NFS namespace.")
    return path


def _overlaps(left: Path, right: Path) -> bool:
    return left.is_relative_to(right) or right.is_relative_to(left)


@dataclass(frozen=True)
class _Mount:
    path: Path
    identity: str
    kind: str
    read_only: bool


def _mounts() -> tuple[_Mount, ...]:
    result: list[_Mount] = []
    for row in Path("/proc/self/mountinfo").read_text().splitlines():
        mount_info, filesystem_info = row.split(" - ", 1)
        fields = mount_info.split()
        mountpoint = _MOUNT_ESCAPE.sub(lambda match: chr(int(match[1], 8)), fields[4])
        result.append(_Mount(Path(mountpoint), fields[0], filesystem_info.split()[0], "ro" in fields[5].split(",")))
    return tuple(result)


def _verify_mount(root: Path) -> _Mount:
    mounts = _mounts()
    candidates = [mount for mount in mounts if root.is_relative_to(mount.path)]
    deepest = max((len(mount.path.parts) for mount in candidates), default=0)
    candidates = [mount for mount in candidates if len(mount.path.parts) == deepest]
    if len(candidates) != 1:
        raise ValueError("The NFS mount is ambiguous.")
    mount = candidates[0]
    if (
        mount.kind not in {"nfs", "nfs4"}
        or not mount.read_only
        or root == mount.path
        or root.resolve(strict=True) != root
        or any(other.path != mount.path and other.path.is_relative_to(mount.path) for other in mounts)
    ):
        raise ValueError("A dedicated root on a read-only NFS mount is required.")
    return mount


def _stat_on_mount(path: Path, mount: _Mount, device: int) -> os.stat_result:
    if not path.is_relative_to(mount.path) or path.resolve(strict=True) != path:
        raise ValueError("The path does not resolve inside the shared NFS mount.")
    info = path.lstat()
    if info.st_dev != device:
        raise ValueError("The path crosses an unverified filesystem.")
    return info


def _walk(
    path: Path,
    mount: _Mount,
    device: int,
    visited: set[Path],
    *,
    exclusive: bool,
    inodes: set[tuple[int, int]] | None = None,
) -> list[tuple[str, int, int, int, int, int]]:
    manifest: list[tuple[str, int, int, int, int, int]] = []
    pending = [path]
    while pending:
        item = pending.pop()
        if item in visited:
            continue
        visited.add(item)
        if len(visited) > MAX_CONTENT_INVENTORY_PATHS:
            raise ValueError("The filesystem inventory exceeds the safe limit.")
        info = _stat_on_mount(item, mount, device)
        if inodes is not None:
            inodes.add((info.st_dev, info.st_ino))
        if stat.S_ISDIR(info.st_mode):
            with os.scandir(item) as entries:
                for entry in entries:
                    if len(pending) + len(visited) >= MAX_CONTENT_INVENTORY_PATHS:
                        raise ValueError("The filesystem inventory exceeds the safe limit.")
                    pending.append(Path(entry.path))
        elif not stat.S_ISREG(info.st_mode) or (exclusive and info.st_nlink != 1):
            raise ValueError("The folder contains a shared or unrecognized filesystem object.")
        if exclusive:
            manifest.append(
                (str(item.relative_to(path)), info.st_mode, info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns)
            )
    return sorted(manifest)


class NasMovieOwnership:
    """Confirm folder boundaries using downloader inventories and the same NFS mount."""

    def __init__(
        self,
        root: str,
        *,
        radarr: RadarrClientPort,
        sonarr: SonarrClientPort,
        read_inventories: Callable[[], Awaitable[Sequence[tuple[str, DownloaderContentInventory]]]],
    ) -> None:
        self._root = root
        self._radarr = radarr
        self._sonarr = sonarr
        self._read_inventories = read_inventories

    async def prove(self, movie: RadarrMovie, movies: Sequence[RadarrMovie]) -> str | None:
        if sum(other.id == movie.id for other in movies) != 1:
            return None
        try:
            series, inventories, expected_files = await asyncio.wait_for(
                asyncio.gather(
                    self._sonarr.list_series(), self._read_inventories(), self._radarr.list_movie_file_paths(movie.id)
                ),
                timeout=20,
            )
            other_paths = [other.path for other in movies if other.id != movie.id]
            other_paths.extend(item.path for item in series)
            proof = await asyncio.wait_for(
                asyncio.to_thread(self._prove, movie, other_paths, inventories, expected_files), timeout=15
            )
            fresh = await asyncio.wait_for(self._read_inventories(), timeout=15)
            if sorted(inventories, key=lambda item: item[0]) != sorted(fresh, key=lambda item: item[0]):
                return None
            return proof
        except (OSError, ValueError, TimeoutError, ExternalServiceError):
            return None

    def _prove(
        self,
        movie: RadarrMovie,
        other_paths: Sequence[str],
        inventories: Sequence[tuple[str, DownloaderContentInventory]],
        expected_files: Sequence[str],
    ) -> str:
        root = _path(self._root)
        mount = _verify_mount(root)
        device = mount.path.stat().st_dev
        folder = _path(movie.path)
        if folder.parent != root or not stat.S_ISDIR(_stat_on_mount(folder, mount, device).st_mode):
            raise ValueError("The movie does not have its own folder directly under the verified import root.")
        if not inventories or len({client_id for client_id, _ in inventories}) != len(inventories):
            raise ValueError("The downloader fleet inventory is incomplete.")

        target_inode = folder.stat().st_ino
        ancestor_inodes = {
            ancestor.stat().st_ino
            for ancestor in folder.parents
            if ancestor != mount.path and ancestor.is_relative_to(mount.path)
        }

        def check_disjoint(raw: str) -> Path:
            candidate = _path(raw)
            if not candidate.is_relative_to(mount.path) or _overlaps(folder, candidate):
                raise ValueError("A downstream storage path overlaps the target or has an unverified namespace.")
            if candidate.resolve(strict=False) != candidate:
                raise ValueError("A downstream storage path contains an alias.")
            for path in (candidate, *candidate.parents):
                if path == mount.path:
                    break
                try:
                    inode = _stat_on_mount(path, mount, device).st_ino
                except FileNotFoundError:
                    continue
                if inode == target_inode or (path == candidate and inode in ancestor_inodes):
                    raise ValueError("A downstream storage path shares the target's physical directory.")
            return candidate

        for other_path in other_paths:
            check_disjoint(other_path)
        torrent_paths: set[Path] = set()
        for _, inventory in inventories:
            if inventory.failures:
                raise ValueError("A downloader inventory is incomplete.")
            for scope in inventory.scopes:
                if scope.uncertain or (not scope.paths and not scope.empty_verified):
                    raise ValueError("A downloader has unknown content paths.")
                torrent_paths.update(check_disjoint(path) for path in scope.paths)

        checked_paths: set[Path] = set()
        torrent_inodes: set[tuple[int, int]] = set()
        for path in sorted(torrent_paths):
            _walk(path, mount, device, checked_paths, exclusive=False, inodes=torrent_inodes)
        target_files = _walk(folder, mount, device, set(), exclusive=True)
        if any((dev, ino) in torrent_inodes for _, _, dev, ino, *_ in target_files):
            raise ValueError("A torrent uses an object in the movie folder.")
        current_files = {folder / relative for relative, mode, *_ in target_files if stat.S_ISREG(mode)}
        recorded_files = {_path(path) for path in expected_files}
        if not current_files or len(recorded_files) != len(expected_files) or current_files != recorded_files:
            raise ValueError("The folder contains files outside Radarr's verified movie file list.")
        if _verify_mount(root) != mount:
            raise ValueError("The NFS mount changed.")
        material = (mount.identity, movie.service_id, movie.id, str(folder), target_files)
        digest = hashlib.sha256(json.dumps(material, separators=(",", ":")).encode()).hexdigest()
        return f"{mount.identity}:{digest}"

    async def removal_verified(self, folder: str, proof: str) -> bool:
        """Check physical absence through the same mounted namespace after Radarr accepts deletion."""

        def absent() -> bool:
            root = _path(self._root)
            if _verify_mount(root).identity != proof.partition(":")[0]:
                return False
            path = _path(folder)
            if path.parent != root:
                return False
            try:
                path.lstat()
            except FileNotFoundError:
                return root.is_dir()
            return False

        try:
            async with asyncio.timeout(8):
                for _ in range(8):
                    if await asyncio.to_thread(absent):
                        return True
                    await asyncio.sleep(0.5)
                return False
        except (OSError, ValueError, TimeoutError):
            return False
