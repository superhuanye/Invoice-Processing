"""Check existing path components without following filesystem links."""

import os
from pathlib import Path
import stat


def is_reparse_point(entry: os.stat_result) -> bool:
    return stat.S_ISLNK(entry.st_mode) or bool(
        getattr(entry, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def absolute_path(path: Path) -> Path:
    if ".." in path.parts or (path.drive and not path.is_absolute()):
        raise ValueError(f"Use an unambiguous path: {path}")
    return path.absolute()


def directory_chain(path: Path) -> tuple[tuple[int, int], ...]:
    """Validate each existing directory from the anchor to the given path."""
    identities = []
    for directory in (*reversed(path.parents), path):
        try:
            entry = directory.lstat()
        except FileNotFoundError:
            break
        if is_reparse_point(entry):
            raise ValueError(f"Directory is a link or reparse point: {directory}")
        if not stat.S_ISDIR(entry.st_mode):
            raise NotADirectoryError(directory)
        identities.append((entry.st_dev, entry.st_ino))
    return tuple(identities)
