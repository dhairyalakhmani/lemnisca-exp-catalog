"""Inventory local inputs without extracting their contents."""
from pathlib import Path, PurePosixPath, PureWindowsPath
import stat
from zipfile import BadZipFile, ZipFile

MAX_ARCHIVE = 20 * 1024 * 1024
MAX_MEMBERS = 5000
MAX_EXPANDED = 256 * 1024 * 1024
SUPPORTED_TYPES = {'.pdf', '.xlsx', '.docx', '.jpeg', '.jpg', '.mp4', '.html', '.txt'}


def reparse(path: Path) -> bool:
    info = path.lstat()
    return path.is_symlink() or bool(getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def archive_members(path: Path) -> list[dict]:
    if path.stat().st_size > MAX_ARCHIVE:
        raise ValueError('archive size limit')
    with ZipFile(path) as archive:
        entries = archive.infolist()
        if len(entries) > MAX_MEMBERS or sum(e.file_size for e in entries) > MAX_EXPANDED:
            raise ValueError('archive expansion limit')
        seen = set()
        members = []
        for entry in entries:
            name = entry.orig_filename
            leaf = PurePosixPath(name)
            parts = name.removesuffix('/').split('/')
            if (leaf.is_absolute() or PureWindowsPath(name).drive or '\\' in name or '\x00' in name
                or any(p in ('', '.', '..') or ':' in p for p in parts) or len(parts) > 16
                or stat.S_ISLNK(entry.external_attr >> 16) or name.casefold() in seen):
                raise ValueError('unsafe or duplicate archive path')
            seen.add(name.casefold())
            if not entry.is_dir():
                members.append({'path': name, 'bytes': entry.file_size, 'status': classification(leaf.suffix)})
        return members


def classification(suffix: str) -> str:
    suffix = suffix.lower()
    if suffix == '.crdownload':
        return 'incomplete'
    if suffix in SUPPORTED_TYPES:
        return 'needs_review'
    return 'unparsed'


def inventory(root: Path):
    """Yield metadata only; needs_review does not imply extraction support."""
    if not root.is_dir() or reparse(root):
        raise ValueError('inventory root must be a regular directory')
    for folder, directories, files in root.walk(follow_symlinks=False):
        directories[:] = sorted(d for d in directories if not reparse(folder / d))
        for name in sorted(files):
            path = folder / name
            row = {'path': path.relative_to(root).as_posix()}
            try:
                if reparse(path) or not path.is_file():
                    yield {**row, 'status': 'skipped'}
                    continue
                row['bytes'] = path.stat().st_size
                if path.suffix.lower() == '.zip':
                    row.update(status='container', members=archive_members(path))
                else:
                    row['status'] = classification(path.suffix)
            except (OSError, ValueError, BadZipFile) as error:
                row.update(status='failed', reason=type(error).__name__)
            yield row
