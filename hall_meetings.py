"""Hall-side ``POST /meetings`` and ``GET /meetings/<id>``.

The hall owns the meeting number and the adjudication.  Every processing run
reads the two desks' actual first-issue progress over HTTP, picks the earliest
candidate that neither desk has first-issued at that adjudication instant, and
only reports ``confirmed`` after both desks have installed the same agreement.
Anything that cannot be verified is persisted as ``pending`` and answered with
HTTP 202; the same number and parameters resume the run.  A run with both desks
reachable and a stable progress view but no qualified candidate closes the
meeting as ``rejected`` (HTTP 409) and releases both desks' temporary holds.
"""

import json

from meeting_net import MeetingTransportError, call_desk, desk_registry
from meeting_spec import (
    normalize_request,
    pending_object,
    rejected_object,
    request_key,
    success_object,
)
from proof.approval import read_approved_proof
from rehearsal_api import BusinessError, PendingResult, canonical, text
from score.store import hall_transaction


MEETING_SCHEMA = '''
CREATE TABLE IF NOT EXISTS meetings (
    meeting_id TEXT PRIMARY KEY,
    request_key TEXT NOT NULL,
    proof_id INTEGER NOT NULL,
    sessions TEXT NOT NULL,
    candidates TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'confirmed', 'rejected')),
    page INTEGER,
    result TEXT
);
'''


def ensure_meeting_schema(db):
    db.executescript(MEETING_SCHEMA)


def _row(db, meeting_id):
    return db.execute('SELECT * FROM meetings WHERE meeting_id = ?', (meeting_id,)).fetchone()


def get_meeting(db, meeting_id):
    text(meeting_id, 'meeting_id')
    row = _row(db, meeting_id)
    if row is None:
        raise BusinessError('unknown_meeting', f'No meeting is known as {meeting_id!r}.', 404)
    if row['status'] == 'confirmed':
        return json.loads(row['result'])
    if row['status'] == 'rejected':
        return rejected_object(meeting_id)
    return pending_object(meeting_id)


def _registry():
    try:
        return desk_registry()
    except ValueError as exc:
        raise BusinessError('desk_registry', str(exc), 500) from exc


def _gather_states(sessions):
    """Read each desk's session progress.

    Transport failures make a desk absent from the returned mapping (the
    caller answers pending).  A desk business rejection (unknown session,
    invalid reference) is a definitive 404/409 and propagates.
    """
    states = {}
    for desk_name, session_id in sessions.items():
        try:
            status, data = call_desk(
                desk_name, 'GET', ('meetings', 'sessions', session_id), timeout=8,
            )
        except MeetingTransportError:
            continue
        if status == 200 and isinstance(data, dict):
            states[desk_name] = data
            continue
        if isinstance(data, dict) and status in (400, 404, 409):
            raise BusinessError(
                data.get('error', 'desk_error'),
                data.get('message', 'The desk rejected the meeting query.'),
                status,
            )
        # A 5xx or non-JSON answer means the desk result is unverifiable.
    return states


def _install_hold(desk_name, meeting_id, proof_id, session_id, sessions, candidates):
    body = {
        'meeting_id': meeting_id,
        'proof_id': proof_id,
        'session_id': session_id,
        'sessions': sessions,
        'candidates': candidates,
    }
    try:
        status, data = call_desk(desk_name, 'POST', ('meetings', 'hold'), body, timeout=8)
        return status == 200
    except MeetingTransportError:
        return False


def _release(desk_name, meeting_id):
    try:
        status, _ = call_desk(
            desk_name, 'POST', ('meetings', 'release'), {'meeting_id': meeting_id}, timeout=8,
        )
        return status == 200
    except MeetingTransportError:
        return False


def _install_confirmation(desk_name, meeting_id, proof_id, session_id, sessions, candidates, page):
    body = {
        'meeting_id': meeting_id,
        'proof_id': proof_id,
        'session_id': session_id,
        'sessions': sessions,
        'candidates': candidates,
        'page': page,
    }
    try:
        status, data = call_desk(desk_name, 'POST', ('meetings', 'confirm'), body, timeout=8)
    except MeetingTransportError:
        return False, None
    if status == 200:
        return True, data
    if isinstance(data, dict) and status in (400, 404, 409):
        raise BusinessError(
            data.get('error', 'meeting_conflict'),
            data.get('message', 'The desk refused the installed agreement.'),
            status,
        )
    return False, data


def _assert_class_free(db, meeting_id, sessions):
    """A class (desk + opened session) can be part of at most one confirmed
    meeting.  The same meeting number replaying its own confirmation is handled
    before this check."""
    rows = db.execute("SELECT meeting_id, sessions FROM meetings WHERE status = 'confirmed'").fetchall()
    wanted = set(sessions.items())
    for row in rows:
        if row['meeting_id'] == meeting_id:
            continue
        try:
            installed = json.loads(row['sessions'])
        except (ValueError, TypeError):
            continue
        if any((name, sid) in wanted for name, sid in installed.items()):
            raise BusinessError(
                'session_meeting_conflict',
                'One of these opened sessions already belongs to a confirmed meeting.',
                409,
            )


def _persist_status(db, meeting_id, status, page=None, result=None):
    if result is not None:
        db.execute(
            "UPDATE meetings SET status = ?, page = ?, result = ? WHERE meeting_id = ?",
            (status, page, canonical(result), meeting_id),
        )
    elif page is not None:
        db.execute("UPDATE meetings SET status = ?, page = ? WHERE meeting_id = ?",
                   (status, page, meeting_id))
    else:
        db.execute("UPDATE meetings SET status = ? WHERE meeting_id = ?", (status, meeting_id))


def post_meeting(db, body):
    meeting_id, proof_id, sessions, candidates = normalize_request(body)

    # proof_id must name an approved frozen proof; unknown ids are 404.
    approved = read_approved_proof(db, proof_id)
    last_page = len(approved.view.pages['left'])
    for candidate in candidates:
        if candidate >= last_page:
            raise BusinessError(
                'invalid_input',
                f'Candidate page {candidate} must be earlier than the last page {last_page}.',
            )

    key = request_key(proof_id, sessions, candidates)

    with hall_transaction(db):
        row = _row(db, meeting_id)
        if row is not None:
            if row['request_key'] != key:
                raise BusinessError(
                    'meeting_parameter_conflict',
                    'The meeting number was already used with different parameters.',
                    409,
                )
            if row['status'] == 'confirmed':
                return json.loads(row['result'])
            decided_page = row['page']
        else:
            db.execute(
                '''INSERT INTO meetings
                       (meeting_id, request_key, proof_id, sessions, candidates, status, page)
                   VALUES (?, ?, ?, ?, ?, 'pending', NULL)''',
                (meeting_id, key, proof_id, canonical(sessions), canonical(candidates)),
            )
            decided_page = None

    _assert_class_free(db, meeting_id, sessions)

    registry = _registry()
    for desk_name in sessions:
        if desk_name not in registry:
            raise BusinessError(
                'unknown_desk', f'Desk {desk_name!r} is not configured in REHEARSAL_DESK_URLS.', 404,
            )

    states = _gather_states(sessions)

    if len(states) == len(sessions):
        for desk_name, state in states.items():
            if state.get('proof_id') != proof_id:
                raise BusinessError(
                    'session_proof_mismatch',
                    f'The session on desk {desk_name} is fixed to proof '
                    f'{state.get("proof_id")}, not the declared proof {proof_id}.',
                    409,
                )

        if decided_page is None:
            issued = {
                name: {int(item['page']) for item in state.get('pages', [])}
                for name, state in states.items()
            }
            first_desk, second_desk = tuple(sessions)
            eligible = [
                page for page in candidates
                if page not in issued[first_desk] and page not in issued[second_desk]
            ]
            if not eligible:
                for desk_name in sessions:
                    _release(desk_name, meeting_id)
                with hall_transaction(db):
                    _persist_status(db, meeting_id, 'rejected')
                raise BusinessError(
                    'meeting_no_qualified_page',
                    'No candidate page is unissued on both desks at the adjudication time.',
                    409,
                )
            decided_page = eligible[0]
            with hall_transaction(db):
                _persist_status(db, meeting_id, 'pending', page=decided_page)

        result = success_object(meeting_id, proof_id, sessions, decided_page)
        for desk_name, session_id in sessions.items():
            ok, _data = _install_confirmation(
                desk_name, meeting_id, proof_id, session_id, sessions, candidates, decided_page,
            )
            if not ok:
                # One desk did not ack the same agreement: the outcome stays
                # unverified and the original number/parameters resume later.
                raise PendingResult(pending_object(meeting_id), 202)

        with hall_transaction(db):
            _persist_status(db, meeting_id, 'confirmed', page=decided_page, result=result)
        return result

    # At least one desk is unreachable or unreadable.  Install the temporary
    # hold on every reachable desk so its page entry keeps the stop boundary,
    # then answer pending.  Reachable desks' holds are idempotent.
    for desk_name, state in states.items():
        _install_hold(
            desk_name, meeting_id, proof_id, sessions[desk_name], sessions, candidates,
        )
    raise PendingResult(pending_object(meeting_id), 202)
