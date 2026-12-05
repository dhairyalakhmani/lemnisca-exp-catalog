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
        return 'recognized_format'
    return 'unparsed'


def scan_tree(root: Path):
    """Yield regular-file metadata and traversal outcomes without opening files."""
    if not root.is_dir() or reparse(root):
        raise ValueError('input root must be a regular directory')
    errors = []
    for folder, directories, files in root.walk(follow_symlinks=False, on_error=errors.append):
        descend = []
        for name in sorted(directories):
            path = folder / name
            relative = path.relative_to(root).as_posix()
            try:
                if reparse(path):
                    yield {'path': relative, 'status': 'skipped', 'reason': 'link_or_reparse_point'}
                elif path.is_dir():
                    descend.append(name)
                else:
                    yield {'path': relative, 'status': 'failed', 'reason': 'not_directory'}
            except OSError as error:
                yield {'path': relative, 'status': 'failed', 'reason': type(error).__name__}
        directories[:] = descend
        for name in sorted(files):
            path = folder / name
            row = {'path': path.relative_to(root).as_posix()}
            try:
                if reparse(path):
                    yield {**row, 'status': 'skipped', 'reason': 'link_or_reparse_point'}
                    continue
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode):
                    yield {**row, 'status': 'skipped', 'reason': 'not_regular_file'}
                    continue
                row.update(bytes=info.st_size, status='regular')
            except OSError as error:
                row.update(status='failed', reason=type(error).__name__)
            yield row
    for error in errors:
        path = Path(error.filename) if error.filename else root
        relative = path.relative_to(root).as_posix() if path.is_relative_to(root) else '.'
        yield {'path': relative, 'status': 'failed', 'reason': type(error).__name__}


def inventory(root: Path):
    """Yield metadata only; recognized_format does not imply extraction support."""
    for row in scan_tree(root):
        if row['status'] == 'regular':
            path = root / row['path']
            try:
                if path.suffix.lower() == '.zip':
                    row.update(status='container', members=archive_members(path))
                else:
                    row['status'] = classification(path.suffix)
            except (OSError, ValueError, BadZipFile) as error:
                row.update(status='failed', reason=type(error).__name__)
        yield row
