"""Manage the selected root and preview first-run candidates."""

from collections.abc import Iterable
from dataclasses import dataclass
import json
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile

from .db import initialize_database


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


def _check_drive(root: Path) -> None:
    if root.drive and not root.is_absolute():
        raise ValueError(f"Use an absolute path on drive {root.drive}")
    if root.drive and not Path(root.anchor).is_dir():
        raise FileNotFoundError(f"Drive or share is unavailable: {root.anchor}")


def _is_reparse_point(entry: os.stat_result) -> bool:
    return stat.S_ISLNK(entry.st_mode) or bool(
        getattr(entry, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _raise_scan_error(error: OSError) -> None:
    raise error


def preview_root(path: str | Path) -> tuple[Path, ...]:
    """Return root-relative candidate paths with no filesystem writes."""
    config = AppConfig(Path(path))
    root = config.root_dir
    _check_drive(root)
    try:
        root_status = root.stat()
    except FileNotFoundError:
        return ()
    if not stat.S_ISDIR(root_status.st_mode):
        raise NotADirectoryError(root)

    candidates = []
    managed_dirs = {config.batches_dir.name.casefold(), config.data_dir.name.casefold()}
    for location, directories, files in os.walk(root, onerror=_raise_scan_error):
        folder = Path(location)
        directories[:] = [
            name for name in directories
            if (folder != root or name.casefold() not in managed_dirs)
            and not _is_reparse_point((folder / name).lstat())
        ]
        for name in files:
            candidate = folder / name
            if candidate.suffix.lower() not in CANDIDATE_EXTENSIONS:
                continue
            if folder == root and name.casefold() == SAMPLE_FILENAME.casefold():
                continue
            entry = candidate.lstat()
            if stat.S_ISREG(entry.st_mode) and not _is_reparse_point(entry):
                candidates.append(candidate.relative_to(root))
    return tuple(sorted(candidates))


def initialize_root(
    path: str | Path, selection: Iterable[str | Path]
) -> RootInitialization:
    """Initialize a confirmed root and return the selected paths for ingestion."""
    config = AppConfig(Path(path))
    selected = tuple(dict.fromkeys(Path(entry) for entry in selection))
    candidates = set(preview_root(config.root_dir))
    if not candidates.issuperset(selected):
        raise ValueError("Initial selection contains a path outside the preview candidates")

    managed_dirs = (config.originals_dir, config.batches_dir, config.data_dir)
    for directory in managed_dirs:
        try:
            entry = directory.lstat()
        except FileNotFoundError:
            continue
        if _is_reparse_point(entry) or not stat.S_ISDIR(entry.st_mode):
            raise NotADirectoryError(f"Managed path must be a directory: {directory}")

    initialize_database(config.db_path)
    for directory in managed_dirs:
        directory.mkdir(parents=True, exist_ok=True)
    return RootInitialization(config, selected)
