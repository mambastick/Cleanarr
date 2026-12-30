"""Read-only physical ownership checks for an explicitly shared NFS namespace."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import stat
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from cleanarr.application.data_safety import MAX_CONTENT_INVENTORY_PATHS
from cleanarr.application.ports import RadarrClientPort, SonarrClientPort
from cleanarr.domain import (
    DownloaderContentInventory,
    ExternalServiceError,
    RadarrMovie,
    SonarrEpisodeFile,
    SonarrSeries,
)

type _PathMap = dict[str, dict[str, tuple[tuple[Path, Path], ...]]]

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
    record: bool = False,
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
        if exclusive or record:
            manifest.append(
                (str(item.relative_to(path)), info.st_mode, info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns)
            )
    return sorted(manifest)


def _torrent_inodes(
    inventories: Sequence[tuple[str, DownloaderContentInventory]],
    mount: _Mount,
    device: int,
) -> set[tuple[int, int]]:
    if not inventories or len({name for name, _ in inventories}) != len(inventories):
        raise ValueError("The downloader fleet inventory is incomplete.")
    paths: set[Path] = set()
    for _, inventory in inventories:
        if inventory.failures:
            raise ValueError("A downloader inventory is incomplete.")
        for scope in inventory.scopes:
            if scope.uncertain or (not scope.paths and not scope.empty_verified):
                raise ValueError("A downloader has unknown content paths.")
            paths.update(_path(path) for path in scope.paths)
    visited: set[Path] = set()
    inodes: set[tuple[int, int]] = set()
    for path in sorted(paths):
        _walk(path, mount, device, visited, exclusive=False, inodes=inodes)
    return inodes


async def _verify_removed(root: Path, paths: Sequence[Path], proof: str) -> bool:
    def absent() -> bool:
        mount = _verify_mount(root)
        if mount.identity != proof.partition(":")[0]:
            return False
        for path in paths:
            if path == root or not path.is_relative_to(root) or path.resolve(strict=False) != path:
                return False
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            return False
        return _verify_mount(root) == mount

    try:
        async with asyncio.timeout(8):
            for _ in range(8):
                if await asyncio.to_thread(absent):
                    return True
                await asyncio.sleep(0.5)
    except (OSError, ValueError, TimeoutError):
        pass
    return False


def _load_path_map(filename: str | None) -> _PathMap | None:
    if filename is None:
        return None
    with Path(filename).open("rb") as source:
        contents = source.read(65537)
    if len(contents) > 65536:
        raise ValueError("The NFS path map exceeds the supported size.")

    def unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
        if len({key for key, _ in pairs}) != len(pairs):
            raise ValueError("Duplicate keys in the NFS path map.")
        return dict(pairs)

    document = json.loads(contents, object_pairs_hook=unique_pairs)
    if (
        not isinstance(document, dict)
        or type(document.get("version")) is not int
        or document["version"] != 1
        or set(document) - {"version", "radarr", "sonarr", "downloaders"}
    ):
        raise ValueError("The NFS path map has an unsupported format.")

    result: _PathMap = {}
    for kind in ("radarr", "sonarr", "downloaders"):
        profiles = document.get(kind, {})
        if not isinstance(profiles, dict):
            raise ValueError("The NFS path map contains invalid profiles.")
        result[kind] = {}
        for profile, roots in profiles.items():
            if not profile or not isinstance(roots, dict) or not roots:
                raise ValueError("The NFS path map contains an invalid profile mapping.")
            mappings: list[tuple[Path, Path]] = []
            for source_root, local_root in roots.items():
                if not isinstance(local_root, str):
                    raise ValueError("Invalid local NFS path.")
                remote, local = _path(source_root), _path(local_root)
                if remote == Path("/") or local == Path("/") or any(_overlaps(remote, other) for other, _ in mappings):
                    raise ValueError("The NFS path map has an unsafe or ambiguous root.")
                mappings.append((remote, local))
            result[kind][profile] = tuple(mappings)
    return result


def _local_path(
    path_map: _PathMap | None,
    kind: str,
    profile: str | None,
    value: str,
) -> str:
    if path_map is None:
        return value
    path = _path(value)
    for remote, local in path_map[kind].get(profile or "", ()):
        if path.is_relative_to(remote):
            return str(local / path.relative_to(remote))
    raise ValueError("A downstream path has no verified NFS mapping.")


def _is_movie_sidecar(path: Path, folder: Path, recorded: set[Path]) -> bool:
    if path.parent == folder and path.name.casefold() in {
        "movie.nfo",
        "poster.jpg",
        "poster.png",
        "fanart.jpg",
        "fanart.png",
    }:
        return True
    if path.suffix.casefold() not in {".nfo", ".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".jpg", ".jpeg", ".png"}:
        return False
    for movie_file in recorded:
        if movie_file.parent != path.parent:
            continue
        if path.stem == movie_file.stem:
            return True
        if path.suffix.casefold() in {".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx"} and path.stem.startswith(
            movie_file.stem + "."
        ):
            qualifiers = path.stem[len(movie_file.stem) + 1 :]
            if re.fullmatch(r"(?:[A-Za-z]{2,3}(?:-[A-Za-z]{2,4})?|forced|sdh)(?:\.(?:forced|sdh))?", qualifiers):
                return True
    return False


class NasMovieOwnership:
    """Confirm folder boundaries using downloader inventories and the same NFS mount."""

    def __init__(
        self,
        root: str,
        *,
        radarr: RadarrClientPort,
        path_map_file: str | None = None,
        sonarr: SonarrClientPort,
        read_inventories: Callable[[], Awaitable[Sequence[tuple[str, DownloaderContentInventory]]]],
    ) -> None:
        self._root = root
        self._path_map_file = path_map_file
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
            path_map = await asyncio.wait_for(asyncio.to_thread(_load_path_map, self._path_map_file), timeout=5)
            local_movie = replace(movie, path=_local_path(path_map, "radarr", movie.service_id, movie.path))
            other_paths = [
                _local_path(path_map, "radarr", other.service_id, other.path)
                for other in movies
                if other.id != movie.id
            ]
            other_paths.extend(_local_path(path_map, "sonarr", item.service_id, item.path) for item in series)
            mapped_inventories = tuple(
                (
                    client_id,
                    replace(
                        inventory,
                        scopes=tuple(
                            replace(
                                scope,
                                paths=tuple(
                                    _local_path(path_map, "downloaders", client_id, path) for path in scope.paths
                                ),
                            )
                            for scope in inventory.scopes
                        ),
                    ),
                )
                for client_id, inventory in inventories
            )
            local_files = [_local_path(path_map, "radarr", movie.service_id, path) for path in expected_files]
            proof = await asyncio.wait_for(
                asyncio.to_thread(self._prove, local_movie, other_paths, mapped_inventories, local_files), timeout=15
            )
            fresh = await asyncio.wait_for(self._read_inventories(), timeout=15)
            if sorted(inventories, key=lambda item: item[0]) != sorted(fresh, key=lambda item: item[0]):
                return None
            target = hashlib.sha256(local_movie.path.encode()).hexdigest()
            return f"{proof}:{target}"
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
        if (
            folder == root
            or not folder.is_relative_to(root)
            or not stat.S_ISDIR(_stat_on_mount(folder, mount, device).st_mode)
        ):
            raise ValueError("The movie does not have its own folder inside the verified library root.")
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
        if (
            not recorded_files
            or len(recorded_files) != len(expected_files)
            or not recorded_files <= current_files
            or any(not _is_movie_sidecar(path, folder, recorded_files) for path in current_files - recorded_files)
        ):
            raise ValueError("The folder contains files outside Radarr's verified movie file list.")
        if _verify_mount(root) != mount:
            raise ValueError("The NFS mount changed.")
        material = (mount.identity, movie.service_id, movie.id, str(folder), target_files)
        digest = hashlib.sha256(json.dumps(material, separators=(",", ":")).encode()).hexdigest()
        return f"{mount.identity}:{digest}"

    async def removal_verified(self, movie: RadarrMovie, proof: str) -> bool:
        """Check physical absence through the same mounted namespace after Radarr accepts deletion."""

        try:
            path_map = await asyncio.wait_for(asyncio.to_thread(_load_path_map, self._path_map_file), timeout=5)
            path = _path(_local_path(path_map, "radarr", movie.service_id, movie.path))
            if proof.rpartition(":")[2] != hashlib.sha256(str(path).encode()).hexdigest():
                return False
            return await _verify_removed(_path(self._root), (path,), proof)
        except (OSError, ValueError, TimeoutError):
            return False


class NasSeasonOwnership:
    """Verify exact Sonarr episode files without authorizing the series directory."""

    def __init__(
        self,
        root: str,
        *,
        radarr: RadarrClientPort,
        read_inventories: Callable[[], Awaitable[Sequence[tuple[str, DownloaderContentInventory]]]],
    ) -> None:
        self._root = root
        self._radarr = radarr
        self._read_inventories = read_inventories

    async def prove(
        self,
        series: SonarrSeries,
        catalog: Sequence[SonarrSeries],
        files: Sequence[SonarrEpisodeFile],
        target_ids: frozenset[int],
    ) -> str | None:
        if sum(other.id == series.id for other in catalog) != 1:
            return None
        try:
            movies, inventory = await asyncio.wait_for(
                asyncio.gather(self._radarr.list_movies(), self._read_inventories()), timeout=20
            )
            other_paths = [item.path for item in catalog if item.id != series.id]
            other_paths.extend(item.path for item in movies)
            proof = await asyncio.wait_for(
                asyncio.to_thread(self._prove, series, other_paths, files, target_ids, inventory), timeout=15
            )
            fresh = await asyncio.wait_for(self._read_inventories(), timeout=15)
            if dict(inventory) != dict(fresh):
                return None
            return proof
        except (OSError, ValueError, TimeoutError, ExternalServiceError):
            return None

    def _prove(
        self,
        series: SonarrSeries,
        other_paths: Sequence[str],
        files: Sequence[SonarrEpisodeFile],
        target_ids: frozenset[int],
        inventories: Sequence[tuple[str, DownloaderContentInventory]],
    ) -> str:
        root = _path(self._root)
        mount = _verify_mount(root)
        device = mount.path.stat().st_dev
        folder = _path(series.path)
        if folder.parent != root or not stat.S_ISDIR(_stat_on_mount(folder, mount, device).st_mode):
            raise ValueError("The series is outside the verified import root.")

        folder_inode = folder.stat().st_ino
        root_inode = root.stat().st_ino
        for raw in other_paths:
            other = _path(raw)
            if not other.is_relative_to(mount.path) or _overlaps(folder, other) or other.resolve(strict=False) != other:
                raise ValueError("Another catalogue path overlaps the series or is not verified.")
            for path in (other, *other.parents):
                if path == mount.path:
                    break
                try:
                    inode = _stat_on_mount(path, mount, device).st_ino
                except FileNotFoundError:
                    continue
                if inode == folder_inode or (path == other and inode == root_inode):
                    raise ValueError("Another catalogue path shares the series directory.")

        if not target_ids or len(files) > MAX_CONTENT_INVENTORY_PATHS or len({file.id for file in files}) != len(files):
            raise ValueError("Sonarr did not identify unique episode files.")
        target_files: list[tuple[int, str, int, int, int, int]] = []
        all_inodes: set[tuple[int, int]] = set()
        for file in files:
            path = _path(file.path)
            if (
                path == folder
                or not path.is_relative_to(folder)
                or (file.relative_path is not None and folder / file.relative_path != path)
            ):
                raise ValueError("An episode path is outside the verified series directory.")
            info = _stat_on_mount(path, mount, device)
            identity = (info.st_dev, info.st_ino)
            if not stat.S_ISREG(info.st_mode) or identity in all_inodes:
                raise ValueError("Sonarr lists a shared or unrecognized physical episode file.")
            all_inodes.add(identity)
            if file.id in target_ids:
                if info.st_nlink != 1:
                    raise ValueError("A target episode file has other hardlinks.")
                target_files.append((file.id, str(path), *identity, info.st_size, info.st_ctime_ns))
        if {item[0] for item in target_files} != target_ids:
            raise ValueError("Sonarr returned an incomplete target file list.")
        if len(files) != len({file.path for file in files}):
            raise ValueError("Sonarr returned duplicate episode paths.")
        # Sonarr can delete registered extras and remove empty directories when
        # deleting an episode file. Reject unknown files and shared directories.
        manifest = _walk(folder, mount, device, set(), exclusive=False, record=True)
        registered_paths = {file.path for file in files}
        if {str(folder / relative) for relative, mode, *_ in manifest if stat.S_ISREG(mode)} != registered_paths:
            raise ValueError("The series has extra files outside the registered episode inventory.")
        inodes = _torrent_inodes(inventories, mount, device)
        if any((dev, ino) in inodes for _, mode, dev, ino, *_ in manifest if stat.S_ISDIR(mode)):
            raise ValueError("A torrent uses a directory Sonarr could remove.")
        if any((dev, ino) in inodes for _, _, dev, ino, *_ in target_files):
            raise ValueError("A torrent uses a target episode file.")
        if _verify_mount(root) != mount:
            raise ValueError("The NFS mount changed.")
        material = (mount.identity, series.service_id, series.id, sorted(target_files))
        return f"{mount.identity}:{hashlib.sha256(json.dumps(material, separators=(',', ':')).encode()).hexdigest()}"

    async def removal_verified(self, paths: Sequence[str], proof: str) -> bool:
        try:
            return await _verify_removed(_path(self._root), tuple(_path(path) for path in paths), proof)
        except ValueError:
            return False


class SharedRemovalVerification:
    """Observe approved removals on a read-only NFS tree shared with Arr and Jellyfin."""

    def __init__(self, root: str) -> None:
        self._root = root

    async def capture(self, paths: Sequence[str], *, catalogue_path: str, directories: bool) -> str | None:
        def capture() -> str:
            root = _path(self._root)
            mount = _verify_mount(root)
            device = root.stat().st_dev
            requested = [*paths, catalogue_path]
            manifest = []
            for index, raw in enumerate(requested):
                path = _path(raw)
                if path == root or not path.is_relative_to(root):
                    raise ValueError("The target crosses the configured root.")
                info = _stat_on_mount(path, mount, device)
                if index < len(paths):
                    expected_kind = stat.S_ISDIR if directories else stat.S_ISREG
                    if not expected_kind(info.st_mode):
                        raise ValueError("The target has an unexpected filesystem type.")
                elif not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                    raise ValueError("Jellyfin reported an unsupported path.")
                manifest.append((raw, info.st_dev, info.st_ino, info.st_ctime_ns))
            if _verify_mount(root) != mount:
                raise ValueError("The NFS mount changed.")
            fingerprint = hashlib.sha256(json.dumps(manifest, separators=(",", ":")).encode()).hexdigest()
            return f"{mount.identity}:{fingerprint}"

        try:
            return await asyncio.wait_for(asyncio.to_thread(capture), timeout=5)
        except (OSError, ValueError, TimeoutError):
            return None

    async def removal_verified(self, paths: Sequence[str], proof: str) -> bool:
        try:
            return bool(paths) and await _verify_removed(_path(self._root), tuple(map(_path, paths)), proof)
        except ValueError:
            return False
