"""Manage the selected root and preview first-run candidates."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
import json
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile
from threading import Lock
from time import monotonic
from weakref import WeakKeyDictionary

from .db import initialize_database
from .paths import absolute_path, directory_chain, is_reparse_point


DEFAULT_ROOT_DIR = Path("D:/documents/发票管理")
CANDIDATE_EXTENSIONS = {".pdf", ".jpg", ".jpeg", ".png"}
SAMPLE_FILENAME = "发票打印样例.pdf"


@dataclass(frozen=True, slots=True)
class AppConfig:
    root_dir: Path = DEFAULT_ROOT_DIR

    def __post_init__(self) -> None:
        object.__setattr__(self, "root_dir", Path(self.root_dir))

    @property
    def originals_dir(self) -> Path:
        return self.root_dir / "发票原件"

    @property
    def batches_dir(self) -> Path:
        return self.root_dir / "报销批次"

    @property
    def data_dir(self) -> Path:
        return self.root_dir / "数据"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "ledger.sqlite3"

    def save(self, path: Path) -> None:
        """Persist the selected root as UTF-8 JSON."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        stream = NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        )
        temporary = Path(stream.name)
        try:
            with stream:
                json.dump({"root_dir": str(self.root_dir)}, stream, ensure_ascii=False)
                stream.write("\n")
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

    @classmethod
    def load(cls, path: Path) -> "AppConfig":
        with Path(path).open(encoding="utf-8") as stream:
            return cls(Path(json.load(stream)["root_dir"]))


@dataclass(frozen=True, slots=True)
class RootInitialization:
    config: AppConfig
    selected_files: tuple[Path, ...]


@dataclass(frozen=True, slots=True, weakref_slot=True, eq=False)
class RootPreview:
    root_dir: Path
    candidates: tuple[Path, ...]


@dataclass(frozen=True, slots=True)
class _RootSnapshot:
    directories: tuple[tuple[int, int], ...]
    files: tuple[tuple[Path, int, int, int, int, int], ...]


_PREVIEWS: WeakKeyDictionary[RootPreview, tuple[Path, _RootSnapshot, float]] = WeakKeyDictionary()
_PREVIEW_LOCK = Lock()
_PREVIEW_LIFETIME_SECONDS = 15 * 60


def _root_config(path: str | Path) -> AppConfig:
    root = absolute_path(Path(path))
    if root.drive and not Path(root.anchor).is_dir():
        raise FileNotFoundError(f"Drive or share is unavailable: {root.anchor}")
    return AppConfig(root)


def _raise_scan_error(error: OSError) -> None:
    raise error


def _snapshot(config: AppConfig) -> _RootSnapshot:
    root = config.root_dir
    directories = directory_chain(root)
    if len(directories) <= len(root.parents):
        return _RootSnapshot(directories, ())

    candidates = []
    managed_dirs = {config.batches_dir.name.casefold(), config.data_dir.name.casefold()}
    for location, children, files in os.walk(root, onerror=_raise_scan_error):
        folder = Path(location)
        directory_chain(folder)
        children[:] = [
            name for name in children
            if (folder != root or name.casefold() not in managed_dirs)
            and not is_reparse_point((folder / name).lstat())
        ]
        for name in files:
            candidate = folder / name
            if candidate.suffix.lower() not in CANDIDATE_EXTENSIONS:
                continue
            if folder == root and name.casefold() == SAMPLE_FILENAME.casefold():
                continue
            entry = candidate.lstat()
            if stat.S_ISREG(entry.st_mode) and not is_reparse_point(entry):
                candidates.append((
                    candidate.relative_to(root), entry.st_dev, entry.st_ino,
                    entry.st_size, entry.st_mtime_ns, entry.st_ctime_ns,
                ))
    if directory_chain(root) != directories:
        raise ValueError("The root changed during preview")
    return _RootSnapshot(directories, tuple(sorted(candidates)))


def preview_root(path: str | Path) -> RootPreview:
    """Preview candidates without filesystem writes and issue a setup confirmation."""
    config = _root_config(path)
    snapshot = _snapshot(config)
    preview = RootPreview(config.root_dir, tuple(file[0] for file in snapshot.files))
    with _PREVIEW_LOCK:
        _PREVIEWS[preview] = (config.root_dir, snapshot, monotonic() + _PREVIEW_LIFETIME_SECONDS)
    return preview


def initialize_root(
    path: str | Path,
    selection: Iterable[str | Path],
    *,
    preview: RootPreview | None = None,
    before_write: Callable[[AppConfig], None] | None = None,
) -> RootInitialization:
    """Validate the preview and selection before invoking the caller’s pre-write lock hook."""
    config = _root_config(path)
    with _PREVIEW_LOCK:
        issued = _PREVIEWS.pop(preview, None) if type(preview) is RootPreview else None
    if issued is None or str(issued[0]) != str(config.root_dir):
        raise ValueError("An unused preview for this root is required")
    _, snapshot, expires_at = issued
    selected_names = tuple(dict.fromkeys(Path(entry).as_posix() for entry in selection))
    candidates = {file[0].as_posix(): file[0] for file in snapshot.files}
    if not set(selected_names).issubset(candidates):
        raise ValueError("Initial selection contains a path outside the preview candidates")
    selected = tuple(candidates[name] for name in selected_names)
    if monotonic() >= expires_at or _snapshot(config) != snapshot:
        raise ValueError("The preview is stale. Preview the root again before confirming")

    managed_dirs = (config.originals_dir, config.batches_dir, config.data_dir)
    for directory in managed_dirs:
        directory_chain(directory)

    if before_write is not None:
        before_write(config)
    initialize_database(config.db_path)
    for directory in managed_dirs:
        directory_chain(directory)
        directory.mkdir(parents=True, exist_ok=True)
    return RootInitialization(config, selected)
