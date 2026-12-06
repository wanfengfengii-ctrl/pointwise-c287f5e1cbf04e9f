"""Desk-side meeting agreements and the /page entry gates.

A follow desk stores the temporary hold (``pending``) or the installed same
agreement (``confirmed``) delivered by the hall.  The ordinary ``POST /page``
entry keeps its exact behaviour for replays and ordinary claims; the meeting
layer adds two gates for a *new* first claim:

* while a pending hold names candidate pages, pages strictly before the
  earliest candidate that this desk has not itself issued and has not verified
  the peer to have issued remain claimable in order; reaching that candidate
  returns HTTP 202 ``{"status": "pending"}`` without writing a receipt;
* after a confirmed meeting page ``P``, claiming ``P`` stamps the first
  receipt with ``meeting_id``; claiming any later page additionally requires
  the local stamped ``P`` receipt and an HTTP-verified actual first receipt of
  the peer desk for the same meeting, session and page.  Missing evidence is a
  resumable 202 and advances nothing.
"""

import json

from follow.intake import read_received_issue
from follow.store import follow_transaction, load_page_receipt, load_session_row
from meeting_net import MeetingTransportError, call_desk, own_desk_name
from meeting_spec import normalize_request, request_key
from rehearsal_api import BusinessError, PendingResult, canonical, text


MEETING_SCHEMA = '''
CREATE TABLE IF NOT EXISTS meeting_records (
    meeting_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    proof_id INTEGER NOT NULL,
    candidates TEXT NOT NULL,
    sessions TEXT NOT NULL,
    page INTEGER,
    status TEXT NOT NULL CHECK (status IN ('pending', 'confirmed', 'released')),
    params TEXT NOT NULL
);
'''


def ensure_meeting_schema(db):
    db.executescript(MEETING_SCHEMA)


def _decode(row):
    if row is None:
        return None
    record = dict(row)
    record['candidates'] = json.loads(record['candidates'])
    record['sessions'] = json.loads(record['sessions'])
    return record


def _meeting_row(db, meeting_id):
    return _decode(db.execute(
        'SELECT * FROM meeting_records WHERE meeting_id = ?', (meeting_id,),
    ).fetchone())


def _session_proof_id(db, session):
    left = read_received_issue(db, session['left_receipt'])
    return left.proof_id


def _agreement(record):
    return {
        'meeting_id': record['meeting_id'],
        'status': 'confirmed',
        'proof_id': record['proof_id'],
        'sessions': record['sessions'],
        'page': record['page'],
    }


def _stamp_existing_meeting_receipt(db, session_id, page, meeting_id):
    """Record the meeting number on a meeting-page first receipt that already
    exists when the agreement install lands (a claim racing the install).
    All original receipt fields and the stored first execution are preserved.
    """
    receipt = load_page_receipt(db, session_id, page)
    if not isinstance(receipt, dict) or receipt.get('meeting_id') == meeting_id:
        return
    if receipt.get('meeting_id') is not None:
        raise BusinessError(
            'meeting_parameter_conflict',
            'The meeting-page receipt already carries another meeting number.', 409,
        )
    annotated = {**receipt, 'meeting_id': meeting_id}
    db.execute(
        'UPDATE page_receipts SET result = ? WHERE session_id = ? AND page = ?',
        (canonical(annotated), session_id, page),
    )


def _hold_view(record):
    return {
        'meeting_id': record['meeting_id'],
        'status': 'pending',
        'proof_id': record['proof_id'],
        'session_id': record['session_id'],
        'sessions': record['sessions'],
        'candidates': record['candidates'],
    }


def _prepare(db, body):
    meeting_id, proof_id, sessions, candidates = normalize_request(body)
    session_id = text(body['session_id'], 'session_id')
    session = load_session_row(db, session_id)
    if session is None:
        raise BusinessError('unknown_session', 'The session has not opened on this desk.', 404)
    actual_proof = _session_proof_id(db, session)
    if actual_proof != proof_id:
        raise BusinessError(
            'session_proof_mismatch',
            f'The session is fixed to proof {actual_proof}, not {proof_id}.',
            409,
        )
    if session_id not in sessions.values():
        # The hall sends this desk's own session both explicitly and in the map.
        raise BusinessError('invalid_input', 'session_id must appear in sessions.', 400)
    key = request_key(proof_id, sessions, candidates)
    return meeting_id, proof_id, session_id, sessions, candidates, key


def hold_meeting(db, body):
    with follow_transaction(db):
        meeting_id, proof_id, session_id, sessions, candidates, key = _prepare(db, body)
        existing = _meeting_row(db, meeting_id)
        if existing is not None:
            if existing['params'] != key or existing['session_id'] != session_id:
                raise BusinessError(
                    'meeting_parameter_conflict',
                    'The meeting number was already installed with different parameters.',
                    409,
                )
            if existing['status'] == 'confirmed':
                return _agreement(existing)
            if existing['status'] == 'released':
                db.execute("UPDATE meeting_records SET status = 'pending' WHERE meeting_id = ?",
                           (meeting_id,))
                existing['status'] = 'pending'
            return _hold_view(existing)
        db.execute(
            '''INSERT INTO meeting_records
                   (meeting_id, session_id, proof_id, candidates, sessions, page, status, params)
               VALUES (?, ?, ?, ?, ?, NULL, 'pending', ?)''',
            (meeting_id, session_id, proof_id, json.dumps(candidates),
             json.dumps(sessions, sort_keys=True), key),
        )
        return _hold_view({'meeting_id': meeting_id, 'proof_id': proof_id,
                          'session_id': session_id, 'sessions': sessions,
                          'candidates': candidates, 'status': 'pending'})


def confirm_meeting(db, body):
    page = body['page']
    if type(page) is not int or page < 1:
        raise BusinessError('invalid_input', 'page must be a positive integer.')
    with follow_transaction(db):
        meeting_id, proof_id, session_id, sessions, candidates, key = _prepare(db, body)
        if page not in candidates:
            raise BusinessError('invalid_input', 'The confirmed page must be one of the candidates.', 400)
        existing = _meeting_row(db, meeting_id)
        if existing is not None:
            if existing['params'] != key or existing['session_id'] != session_id:
                raise BusinessError(
                    'meeting_parameter_conflict',
                    'The meeting number was already installed with different parameters.',
                    409,
                )
            if existing['status'] == 'confirmed':
                if existing['page'] != page:
                    raise BusinessError(
                        'meeting_parameter_conflict',
                        'The meeting number was already confirmed at another page.', 409,
                    )
                return _agreement(existing)
        else:
            # A confirmation may arrive without a preceding hold (the normal
            # one-shot hall decision path).
            db.execute(
                '''INSERT INTO meeting_records
                       (meeting_id, session_id, proof_id, candidates, sessions, page, status, params)
                   VALUES (?, ?, ?, ?, ?, ?, 'confirmed', ?)''',
                (meeting_id, session_id, proof_id, json.dumps(candidates),
                 json.dumps(sessions, sort_keys=True), page, key),
            )
        if existing is not None and existing['status'] != 'confirmed':
            other = db.execute(
                "SELECT meeting_id FROM meeting_records WHERE session_id = ? AND status = 'confirmed' "
                'AND meeting_id != ?',
                (session_id, meeting_id),
            ).fetchone()
            if other is not None:
                raise BusinessError(
                    'session_meeting_conflict',
                    'This session already belongs to another confirmed meeting.', 409,
                )
            db.execute(
                "UPDATE meeting_records SET status = 'confirmed', page = ? WHERE meeting_id = ?",
                (page, meeting_id),
            )
        elif existing is None:
            other = db.execute(
                "SELECT meeting_id FROM meeting_records WHERE session_id = ? AND status = 'confirmed'",
                (session_id,),
            ).fetchone()
            if other is not None and other['meeting_id'] != meeting_id:
                raise BusinessError(
                    'session_meeting_conflict',
                    'This session already belongs to another confirmed meeting.', 409,
                )
        _stamp_existing_meeting_receipt(db, session_id, page, meeting_id)
        record = _meeting_row(db, meeting_id)
        return _agreement(record)


def release_meeting(db, body):
    meeting_id = text(body['meeting_id'], 'meeting_id')
    with follow_transaction(db):
        record = _meeting_row(db, meeting_id)
        if record is None:
            return {'meeting_id': meeting_id, 'status': 'released'}
        if record['status'] == 'confirmed':
            # A reported agreement is immutable; release only clears temporary holds.
            return _agreement(record)
        db.execute("UPDATE meeting_records SET status = 'released' WHERE meeting_id = ?",
                   (meeting_id,))
        return {'meeting_id': meeting_id, 'status': 'released'}


def session_progress(db, session_id):
    text(session_id, 'session_id')
    session = load_session_row(db, session_id)
    if session is None:
        raise BusinessError('unknown_session', 'The session has not opened on this desk.', 404)
    proof_id = _session_proof_id(db, session)
    rows = db.execute(
        'SELECT page, result FROM page_receipts WHERE session_id = ? ORDER BY page',
        (session_id,),
    ).fetchall()
    pages = []
    for row in rows:
        receipt = json.loads(row['result'])
        pages.append({'page': row['page'], 'meeting_id': receipt.get('meeting_id')})
    return {
        'session_id': session_id,
        'scene': session['scene'],
        'curtain': session['curtain'],
        'proof_id': proof_id,
        'next_page': session['next_page'],
        'pages': pages,
    }


def peer_meeting_receipt(db, meeting_id, session_id, page):
    text(meeting_id, 'meeting_id')
    text(session_id, 'session_id')
    record = _meeting_row(db, meeting_id)
    if record is None or record['status'] != 'confirmed' or record['page'] != page:
        raise BusinessError('meeting_receipt_not_found', 'The meeting page is not installed here.', 404)
    receipt = load_page_receipt(db, session_id, page)
    if not isinstance(receipt, dict) or receipt.get('meeting_id') != meeting_id:
        raise BusinessError(
            'meeting_receipt_not_found',
            'No actual first receipt of this meeting page exists for the session.', 404,
        )
    if receipt.get('session_id') != session_id or receipt.get('page') != page:
        raise BusinessError('meeting_receipt_not_found', 'The receipt identifies another page or session.', 404)
    return receipt


# ---------------------------------------------------------------------------
# /page gating
# ---------------------------------------------------------------------------

def _peer_name_and_session(record):
    sessions = record['sessions']
    own_name = own_desk_name()
    if not own_name or own_name not in sessions or len(sessions) != 2:
        return None, None
    peer_name = next(name for name in sessions if name != own_name)
    return peer_name, sessions[peer_name]


def _fetch_peer_meeting_receipt(record, page, timeout=6):
    peer_name, peer_session = _peer_name_and_session(record)
    if peer_name is None:
        return None
    try:
        status, data = call_desk(
            peer_name, 'GET',
            ('meetings', 'receipts', record['meeting_id'], peer_session, page),
            timeout=timeout,
        )
    except MeetingTransportError:
        return None
    if status != 200 or not isinstance(data, dict):
        return None
    if (data.get('meeting_id') != record['meeting_id']
            or data.get('page') != page
            or data.get('session_id') != peer_session):
        return None
    return data


def _fetch_peer_pages(record, timeout=6):
    peer_name, peer_session = _peer_name_and_session(record)
    if peer_name is None:
        return None
    try:
        status, data = call_desk(
            peer_name, 'GET', ('meetings', 'sessions', peer_session), timeout=timeout,
        )
    except MeetingTransportError:
        return None
    if status != 200 or not isinstance(data, dict):
        return None
    try:
        return {int(item['page']) for item in data.get('pages', [])}
    except (KeyError, TypeError, ValueError):
        return None


def _pending():
    raise PendingResult({'status': 'pending'}, 202)


def _gate_confirmed(db, record, page):
    meeting_page = record['page']
    if page <= meeting_page:
        return
    # Pages after the agreed page require the local actual meeting-page first
    # receipt carrying the meeting number, plus the peer's matching actual one.
    local = load_page_receipt(db, record['session_id'], meeting_page)
    if not isinstance(local, dict) or local.get('meeting_id') != record['meeting_id']:
        _pending()
    if _fetch_peer_meeting_receipt(record, meeting_page) is None:
        _pending()


def _gate_pending(db, record, page):
    local_pages = {
        row['page'] for row in db.execute(
            'SELECT page FROM page_receipts WHERE session_id = ?', (record['session_id'],),
        ).fetchall()
    }
    remaining = [candidate for candidate in record['candidates'] if candidate not in local_pages]
    peer_pages = _fetch_peer_pages(record)
    if peer_pages is not None:
        remaining = [candidate for candidate in remaining if candidate not in peer_pages]
    if remaining and page >= min(remaining):
        _pending()


def check_page_meeting_gates(db, session, page):
    """Validate a new sequential claim against this session's meeting state.

    Returns extra fields to merge into the stored receipt (currently only the
    ``meeting_id`` stamp on the confirmed meeting page).  Raises
    :class:`PendingResult` with HTTP 202 when the claim must wait.
    """
    records = [
        _decode(row) for row in db.execute(
            'SELECT * FROM meeting_records WHERE session_id = ? ORDER BY meeting_id',
            (session['session_id'],),
        ).fetchall()
    ]
    for record in records:
        if record['status'] == 'confirmed':
            _gate_confirmed(db, record, page)
            if page == record['page']:
                return {'meeting_id': record['meeting_id']}
            return {}
    for record in records:
        if record['status'] == 'pending':
            _gate_pending(db, record, page)
    return {}
