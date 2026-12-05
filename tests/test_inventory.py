"""Verify metadata-only archive inventory and rejection of unsafe member paths."""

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
    assert [r['status'] for r in rows['bundle.zip']['members']] == ['needs_review', 'needs_review']
    assert rows['unsafe.zip']['status'] == 'failed'
    assert rows['unfinished.crdownload']['status'] == 'incomplete'
    assert sorted(p.name for p in tmp_path.iterdir()) == ['bundle.zip', 'unfinished.crdownload', 'unsafe.zip']
