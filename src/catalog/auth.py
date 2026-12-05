"""Resolve catalog access from a trusted gateway or explicitly enabled dev tokens.

The gateway authenticates the upstream credential on each request, strips all
client-supplied catalog identity headers, and sets the three headers below on a
private, protected backend hop. The catalog never accepts upstream claims as
permissions; it maps stable, gateway-verified IDs to deployment-owned scopes.
"""
from dataclasses import dataclass
from hashlib import sha256
import json
import os
import re
from secrets import compare_digest

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer


GATEWAY_HEADERS = ('x-catalog-gateway-secret', 'x-catalog-principal-kind', 'x-catalog-principal-id')
PRINCIPAL_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:@/+-]{0,255}')
GATEWAY_SECRET = re.compile(r'[A-Fa-f0-9]{64}')
# Printable ASCII without whitespace or commas (which can delimit combined headers).
STATIC_TOKEN = re.compile(r'[!-+\x2d-~]{24,}')


@dataclass(frozen=True)
class Access:
    owner: bytes
    scopes: tuple[str, ...]


def _access(identity: tuple[str, ...], scopes: tuple[str, ...]) -> Access:
    # Namespace principal kinds and static credentials. Including the canonical
    # submission permissions prevents a job from surviving a permission change.
    owner = sha256(json.dumps((identity, scopes), separators=(',', ':')).encode()).digest()
    return Access(owner, scopes)


def _json_object(value, setting):
    def unique_pairs(pairs):
        result = {}
        for key, item in pairs:
            if key in result:
                raise ValueError
            result[key] = item
        return result

    try:
        result = json.loads(value, object_pairs_hook=unique_pairs)
    except (TypeError, ValueError, RecursionError):
        raise ValueError(f'{setting} must be a JSON object with unique keys') from None
    if not isinstance(result, dict) or not result:
        raise ValueError(f'{setting} must be a nonempty JSON object')
    return result


def _scopes(values, setting):
    if not isinstance(values, list) or not values or any(
        not isinstance(value, str) or not value.strip() or len(value) > 128 for value in values
    ):
        raise ValueError(f'{setting} requires explicit nonempty lists of catalog scopes')
    return tuple(sorted(set(values)))


def build_authorizer(credentials=None):
    """Return a FastAPI dependency and whether the gateway is configured."""
    configured_secret = os.getenv('CATALOG_GATEWAY_SECRET')
    configured_principals = os.getenv('CATALOG_GATEWAY_PRINCIPALS')
    gateway_secret = None
    principals = {}
    if configured_secret is not None or configured_principals is not None:
        if configured_secret is None or GATEWAY_SECRET.fullmatch(configured_secret) is None:
            raise ValueError('CATALOG_GATEWAY_SECRET must contain 64 hex characters')
        if configured_principals is None:
            raise ValueError('CATALOG_GATEWAY_PRINCIPALS is required with CATALOG_GATEWAY_SECRET')
        gateway_secret = configured_secret.encode('ascii')
        setting = 'CATALOG_GATEWAY_PRINCIPALS'
        for kind, entries in _json_object(configured_principals, setting).items():
            if kind not in ('staff', 'integration') or not isinstance(entries, dict) or not entries:
                raise ValueError(f'{setting} must map staff and/or integration to nonempty principal maps')
            for principal_id, scopes in entries.items():
                if PRINCIPAL_ID.fullmatch(principal_id) is None:
                    raise ValueError(f'{setting} contains an invalid principal ID')
                principals[kind, principal_id] = _access((kind, principal_id), _scopes(scopes, setting))

    flag = os.getenv('CATALOG_ENABLE_STATIC_TOKENS', '0')
    if flag not in ('0', '1'):
        raise ValueError('CATALOG_ENABLE_STATIC_TOKENS must be 0 or 1')
    setting = 'CATALOG_ACCESS_KEYS'
    if credentials is None and flag == '1':
        credentials = _json_object(os.getenv(setting), setting)
    static_tokens = []
    if credentials is not None:
        if not isinstance(credentials, dict) or not credentials:
            raise ValueError(f'{setting} must be a nonempty credential map')
        for token, scopes in credentials.items():
            if not isinstance(token, str) or STATIC_TOKEN.fullmatch(token) is None:
                raise ValueError(f'{setting} requires ASCII bearer tokens of at least 24 characters')
            key = token.encode('ascii')
            if gateway_secret is not None and compare_digest(gateway_secret, key):
                raise ValueError('Gateway secret and static tokens must be distinct')
            static_tokens.append((key, _access(('static', sha256(key).hexdigest()), _scopes(scopes, setting))))

    if gateway_secret is None and not static_tokens:
        raise ValueError('Configure catalog gateway authentication or explicitly enable static tokens')

    bearer = HTTPBearer(auto_error=False)

    def authorize(request: Request, auth: HTTPAuthorizationCredentials | None = Depends(bearer)) -> Access:
        forwarded = [request.headers.getlist(name) for name in GATEWAY_HEADERS]
        authorizations = request.headers.getlist('authorization')
        if any(forwarded):
            # No fallback on incomplete, ambiguous or untrusted gateway assertions.
            if gateway_secret is not None and not authorizations and all(len(v) == 1 for v in forwarded):
                secret, kind, principal_id = (v[0] for v in forwarded)
                if GATEWAY_SECRET.fullmatch(secret) and compare_digest(secret.encode('ascii'), gateway_secret):
                    access = principals.get((kind, principal_id))
                    if access is not None:
                        return access
        elif len(authorizations) == 1 and auth and STATIC_TOKEN.fullmatch(auth.credentials):
            supplied = auth.credentials.encode('ascii')
            for key, access in static_tokens:
                if compare_digest(supplied, key):
                    return access
        raise HTTPException(401, 'Valid catalog credential required', headers={'WWW-Authenticate': 'Bearer'})

    return authorize, gateway_secret is not None
