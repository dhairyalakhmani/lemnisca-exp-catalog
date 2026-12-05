"""Execute additive catalog upgrades with the operator database connection."""
from alembic import context

from catalog.db import engine

if context.is_offline_mode():
    raise RuntimeError('Catalog upgrades require an online database connection.')

with engine().begin() as connection:
    context.configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()
