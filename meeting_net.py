"""HTTP and deployment-registry helpers for the two-desk meeting feature.

The hall and each follow desk learn the desk name to loopback-root mapping from
the ``REHEARSAL_DESK_URLS`` environment variable, e.g.
``{"A": "http://127.0.0.1:8762", "B": "http://127.0.0.1:8763"}``.
Each desk additionally knows its own name through ``REHEARSAL_DESK_ID``.
All traffic stays on loopback and every call is best-effort from the caller's
point of view: a transport failure is reported as ``None``/raised so the
business layer can keep the result pending instead of guessing.
"""

import json
import os
from http.client import HTTPConnection, HTTPException
from urllib.parse import quote, urlsplit

DEFAULT_TIMEOUT = 8


def desk_registry():
    """Return the configured ``{desk_name: http_root}`` mapping.

    A missing configuration means the meeting feature is not deployed and the
    mapping is empty.  A malformed deployment configuration is a server-side
    setup error and raises ``ValueError``.
    """
    raw = os.environ.get('REHEARSAL_DESK_URLS')
    if not raw:
        return {}
    try:
        registry = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ValueError('REHEARSAL_DESK_URLS must be a JSON object.') from exc
    if not isinstance(registry, dict) or not registry:
        raise ValueError('REHEARSAL_DESK_URLS must be a nonempty JSON object.')
    for name, root in registry.items():
        if not isinstance(name, str) or not isinstance(root, str):
            raise ValueError('REHEARSAL_DESK_URLS maps desk names to URL strings.')
        parsed = urlsplit(root)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            raise ValueError(f'REHEARSAL_DESK_URLS entry for {name!r} is not an HTTP URL.')
    return dict(registry)


def own_desk_name():
    return os.environ.get('REHEARSAL_DESK_ID') or None


def desk_root(desk_name):
    registry = desk_registry()
    if desk_name not in registry:
        return None
    return registry[desk_name].rstrip('/')


def encode_path(segments):
    return '/' + '/'.join(quote(str(segment), safe='') for segment in segments)


def http_json(method, url, body=None, timeout=DEFAULT_TIMEOUT):
    """Perform one JSON HTTP call.

    Returns ``(status, decoded_body)``.  Transport/protocol failures raise
    ``MeetingTransportError``; callers treat those as an unverifiable desk.
    """
    parsed = urlsplit(url)
    port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    path = parsed.path or '/'
    if parsed.query:
        path = f'{path}?{parsed.query}'
    payload = None
    headers = {}
    if body is not None:
        payload = json.dumps(body, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')
        headers['Content-Type'] = 'application/json; charset=utf-8'
    connection = HTTPConnection(parsed.hostname, port, timeout=timeout)
    try:
        connection.request(method, path, payload, headers)
        response = connection.getresponse()
        raw = response.read()
        status = response.status
    except (OSError, HTTPException, TimeoutError) as exc:
        raise MeetingTransportError(f'{method} {url} failed: {exc}') from exc
    finally:
        connection.close()
    try:
        decoded = json.loads(raw.decode('utf-8')) if raw else None
    except (ValueError, UnicodeDecodeError) as exc:
        raise MeetingTransportError(f'{method} {url} returned a non-JSON body') from exc
    return status, decoded


class MeetingTransportError(Exception):
    """A peer desk could not be reached or answered with usable JSON."""


def call_desk(desk_name, method, segments, body=None, timeout=DEFAULT_TIMEOUT):
    """Call one configured desk by name using a path of encoded segments."""
    root = desk_root(desk_name)
    if root is None:
        raise MeetingTransportError(f'Unknown desk {desk_name!r} in REHEARSAL_DESK_URLS.')
    return http_json(method, root + encode_path(segments), body, timeout=timeout)
