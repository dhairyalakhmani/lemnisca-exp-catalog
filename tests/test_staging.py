"""Verify staging checks report insecure settings without modifying resources."""
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine

from catalog.staging import check_bucket, check_database


def test_bucket_preflight_rejects_incomplete_security_settings():
    target = {'Bucket': 'fixture-bucket', 'ExpectedBucketOwner': '123456789012'}

    def result(value):
        def read(**kwargs):
            assert kwargs == target
            return value
        return read

    client = SimpleNamespace(
        get_public_access_block=result({'PublicAccessBlockConfiguration': {
            'BlockPublicAcls': True, 'IgnorePublicAcls': True,
            'BlockPublicPolicy': True, 'RestrictPublicBuckets': False,
        }}),
        get_bucket_versioning=result({'Status': 'Suspended'}),
        get_bucket_encryption=result({'ServerSideEncryptionConfiguration': {'Rules': [
            {'ApplyServerSideEncryptionByDefault': {'SSEAlgorithm': 'AES256'}},
        ]}}),
    )
    assert check_bucket(client, 'fixture-bucket', '123456789012') == {
        'public_access_blocked': False, 'versioning_enabled': False, 'default_encryption_enabled': True,
    }


def test_database_preflight_requires_postgres_and_verified_tls():
    with pytest.raises(ValueError, match='require PostgreSQL'):
        check_database(create_engine('sqlite://'))
    db = create_engine('postgresql+psycopg://localhost/example?sslmode=require')
    with pytest.raises(ValueError, match='verify-full'):
        check_database(db)
