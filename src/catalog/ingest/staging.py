"""Stream originals to a private shared filesystem before acknowledging queued uploads."""
from hashlib import sha256
import os
from pathlib import Path
import tempfile

MIB = 1024 ** 2
CHUNK = MIB
MAX_PARTS = 10_000
# Keep the application within a conservative S3-compatible object limit.
MAX_OBJECT = 5 * 1024 ** 4


def part_size(size):
    if not 0 < size <= MAX_OBJECT:
        raise ValueError('original must be nonempty and within the object limit')
    return max(8, (size + MAX_PARTS * MIB - 1) // (MAX_PARTS * MIB)) * MIB


def configured_root():
    return Path(os.environ['CATALOG_STAGING_ROOT']).resolve(strict=True)


def stage(original, root, job_id):
    """Publish a synced spool file before the database transaction can commit."""
    target = root / job_id
    limit = min(MAX_OBJECT, int(os.environ.get('CATALOG_MAX_UPLOAD_BYTES', str(MAX_OBJECT))))
    size, digest = 0, sha256()
    temporary = None
    try:
        with original.open('rb') as incoming, tempfile.NamedTemporaryFile(dir=root, delete=False) as output:
            temporary = Path(output.name)
            while data := incoming.read(CHUNK):
                size += len(data)
                if size > limit:
                    raise ValueError('original exceeds configured object limit')
                digest.update(data)
                output.write(data)
            parts = part_size(size)
            output.flush()
            os.fsync(output.fileno())
        if os.name == 'nt':
            # Flush the rename as well on Windows; both paths are on the staging volume.
            import ctypes
            move = ctypes.WinDLL('kernel32', use_last_error=True).MoveFileExW
            move.argtypes = (ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32)
            if not move(str(temporary), str(target), 0x8):  # MOVEFILE_WRITE_THROUGH
                raise ctypes.WinError(ctypes.get_last_error())
        else:
            os.replace(temporary, target)
            directory = os.open(root, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        return size, digest.hexdigest(), parts
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
