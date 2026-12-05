"""Verify the additive Alembic upgrade preserves a bootstrapped catalog."""
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import Session

from catalog.db import Base, Source, SourceWithdrawal
from catalog.ingest.exceptions import IntakeException


def test_upgrade_existing_catalog(tmp_path, monkeypatch):
    url = f'sqlite:///{tmp_path / "upgrade.db"}'
    monkeypatch.setenv('CATALOG_DATABASE_URL', url)
    db = create_engine(url)
    additive = {IntakeException.__table__, SourceWithdrawal.__table__}
    Base.metadata.create_all(db, tables=[t for t in Base.metadata.sorted_tables if t not in additive])
    with Session(db) as session, session.begin():
        session.add(Source(id='existing', scope='ops'))
    config = Config(str(Path(__file__).resolve().parents[1] / 'alembic.ini'))
    command.upgrade(config, 'head')
    command.upgrade(config, 'head')
    assert {'source_withdrawals', 'intake_exceptions', 'alembic_version'} <= set(inspect(db).get_table_names())
    with Session(db) as session:
        assert session.get(Source, 'existing').scope == 'ops'
