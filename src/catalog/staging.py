"""Read-only deployment checks for the catalog database and original-file bucket."""
from sqlalchemy import text


def check_bucket(client, bucket, owner):
    target = dict(Bucket=bucket, ExpectedBucketOwner=owner)
    block = client.get_public_access_block(**target)['PublicAccessBlockConfiguration']
    encryption = client.get_bucket_encryption(**target)['ServerSideEncryptionConfiguration']['Rules']
    return {
        'public_access_blocked': all(block.get(flag) is True for flag in (
            'BlockPublicAcls', 'IgnorePublicAcls', 'BlockPublicPolicy', 'RestrictPublicBuckets')),
        'versioning_enabled': client.get_bucket_versioning(**target).get('Status') == 'Enabled',
        'default_encryption_enabled': any(rule.get('ApplyServerSideEncryptionByDefault', {}).get(
            'SSEAlgorithm') in {'AES256', 'aws:kms', 'aws:kms:dsse'} for rule in encryption),
    }


def check_database(db):
    if db.dialect.name != 'postgresql':
        raise ValueError('staging checks require PostgreSQL')
    if db.url.query.get('sslmode') != 'verify-full' or not db.url.query.get('sslrootcert'):
        raise ValueError('configure sslmode=verify-full and sslrootcert for staging')
    with db.connect() as conn:
        conn.execute(text('SET TRANSACTION READ ONLY'))
        conn.execute(text("SET LOCAL statement_timeout = '5s'"))
        tls = conn.scalar(text('SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()'))
        vector = conn.scalar(text("SELECT extversion FROM pg_extension WHERE extname = 'vector'"))
        jobs = dict(conn.execute(text('SELECT state, count(*) FROM upload_jobs GROUP BY state')).all())
    return {'tls_active': bool(tls), 'pgvector_version': vector, 'upload_jobs_by_state': jobs}
