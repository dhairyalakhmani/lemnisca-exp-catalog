"""Add durable withdrawals and the operator intake exception queue."""
from alembic import op
import sqlalchemy as sa

revision = '20261205_intake_state'
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    # Adopt existing dev/staging catalogs bootstrapped by init-db. A fresh
    # deployment must bootstrap the original schema before running upgrades.
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if not {'sources', 'source_versions', 'upload_jobs', 'upload_intents', 'run_facts', 'evidence'} <= tables:
        raise RuntimeError('Initialize a fresh catalog with catalog-import init-db before upgrading.')
    if 'source_withdrawals' not in tables:
        op.create_table('source_withdrawals', sa.Column('source_id', sa.String(128),
                        sa.ForeignKey('sources.id'), primary_key=True))
    if 'intake_exceptions' not in tables:
        op.create_table('intake_exceptions',
                        sa.Column('id', sa.String(64), primary_key=True),
                        sa.Column('collection', sa.String(128), nullable=False),
                        sa.Column('path', sa.String(4096), nullable=False),
                        sa.Column('reason', sa.String(64), nullable=False),
                        sa.Column('status', sa.String(9), nullable=False),
                        sa.CheckConstraint("status IN ('open', 'dismissed', 'resolved')",
                                           name='ck_intake_exception_status'))
        op.create_index('ix_intake_exceptions_status_id', 'intake_exceptions', ['status', 'id'])
        op.create_index('ix_intake_exceptions_collection_id', 'intake_exceptions', ['collection', 'id'])


def downgrade():
    raise RuntimeError('Downgrade would discard withdrawal and exception records; use an isolated restore.')
