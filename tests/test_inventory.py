"""Verify metadata-only archive inventory and rejection of unsafe member paths."""

from pathlib import Path
from zipfile import ZipFile

from catalog.ingest.inventory import inventory


def test_archive_inventory_is_metadata_only(tmp_path):
    with ZipFile(tmp_path / 'bundle.zip', 'w') as archive:
        archive.writestr('reports/result.pdf', b'not opened as PDF')
        archive.writestr('notes/clip.mp4', b'not opened as video')
    with ZipFile(tmp_path / 'unsafe.zip', 'w') as archive:
        archive.writestr('../outside.txt', b'never extracted')
    (tmp_path / 'unfinished.crdownload').touch()
    rows = {row['path']: row for row in inventory(tmp_path)}
    assert [r['status'] for r in rows['bundle.zip']['members']] == ['recognized_format', 'recognized_format']
    assert rows['unsafe.zip']['status'] == 'failed'
    assert rows['unfinished.crdownload']['status'] == 'incomplete'
    assert sorted(p.name for p in tmp_path.iterdir()) == ['bundle.zip', 'unfinished.crdownload', 'unsafe.zip']


def test_nested_inventory_uses_relative_paths_and_leaves_inputs_untouched(tmp_path):
    nested = tmp_path / 'reports' / 'week 1'
    nested.mkdir(parents=True)
    report = nested / 'result.pdf'
    report.write_bytes(b'not opened as PDF')
    bundle = nested / 'bundle.zip'
    with ZipFile(bundle, 'w') as archive:
        archive.writestr('nested/status.xlsx', b'not extracted')
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (report, bundle)}
    rows = list(inventory(tmp_path))
    assert [row['path'] for row in rows] == ['reports/week 1/bundle.zip', 'reports/week 1/result.pdf']
    assert rows[0]['members'][0]['path'] == 'nested/status.xlsx'
    assert rows[1]['status'] == 'recognized_format'
    assert set(nested.iterdir()) == set(before)
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in before} == before


def test_walk_error_is_reported_without_hiding_readable_files(tmp_path, monkeypatch):
    (tmp_path / 'visible.txt').touch()

    def walk(self, *, follow_symlinks, on_error):
        assert not follow_symlinks
        yield self, [], ['visible.txt']
        on_error(PermissionError(13, 'denied', str(self / 'blocked')))

    monkeypatch.setattr(Path, 'walk', walk)
    assert list(inventory(tmp_path)) == [
        {'path': 'visible.txt', 'bytes': 0, 'status': 'recognized_format'},
        {'path': 'blocked', 'status': 'failed', 'reason': 'PermissionError'},
    ]
