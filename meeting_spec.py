"""Pure validation and canonical parameter handling for meeting requests.

The hall validates the full request (including the approved proof's page
count); the desks re-check the agreement parameters they receive so that a
re-delivery with a changed meaning is rejected instead of overwriting a
frozen agreement.
"""

from rehearsal_api import MAX_DB_INT, BusinessError, canonical, integer, text


def normalize_request(body):
    """Validate the four business fields of a ``POST /meetings`` body.

    Returns ``(meeting_id, proof_id, sessions, candidates)`` where
    ``sessions`` is the desk-name -> open-session-id mapping and
    ``candidates`` is the de-duplicated, ascending list of page numbers.
    Top-level field presence is checked by the HTTP dispatcher via
    :func:`rehearsal_api.fields`.
    """
    meeting_id = text(body['meeting_id'], 'meeting_id')
    proof_id = integer(body['proof_id'], 'proof_id', 1, MAX_DB_INT)

    raw_sessions = body['sessions']
    if not isinstance(raw_sessions, dict):
        raise BusinessError('invalid_input', 'sessions must be a JSON object mapping two desks to sessions.')
    if len(raw_sessions) != 2:
        raise BusinessError('invalid_input', 'sessions must contain exactly two registered desks.')
    sessions = {}
    for desk_name, session_id in raw_sessions.items():
        if not isinstance(desk_name, str) or not desk_name.strip():
            raise BusinessError('invalid_input', 'Desk names must be nonblank text.')
        sessions[desk_name] = text(session_id, f'sessions.{desk_name}')

    raw_candidates = body['candidates']
    if not isinstance(raw_candidates, list) or not raw_candidates:
        raise BusinessError('invalid_input', 'candidates must be a nonempty array of page numbers.')
    candidates = []
    seen = set()
    for index, candidate in enumerate(raw_candidates):
        value = integer(candidate, f'candidates[{index}]', 1, MAX_DB_INT)
        if value in seen:
            raise BusinessError('invalid_input', f'Candidate page {value} appears more than once.')
        seen.add(value)
        candidates.append(value)
    candidates.sort()

    return meeting_id, proof_id, sessions, candidates


def request_key(proof_id, sessions, candidates):
    """Canonical identity of a meeting request, independent of key order and
    candidate order (candidates arrive sorted after normalization)."""
    return canonical({
        'proof_id': proof_id,
        'sessions': sessions,
        'candidates': candidates,
    })


def success_object(meeting_id, proof_id, sessions, page):
    """The exact 200 body documented for a confirmed meeting."""
    return {
        'meeting_id': meeting_id,
        'status': 'confirmed',
        'proof_id': proof_id,
        'sessions': {name: sessions[name] for name in sorted(sessions)},
        'page': page,
    }


def pending_object(meeting_id):
    return {'meeting_id': meeting_id, 'status': 'pending'}


def rejected_object(meeting_id):
    return {'meeting_id': meeting_id, 'status': 'rejected'}
