"""End-to-end regressions for the two-desk meeting feature.

The authoritative acceptance scripts live in ``meeting_lab`` (``smoke``,
``exercise`` and ``race``); running them inside unittest keeps
``check_project.py`` covering the same real HTTP + subprocess topology the
task describes.  Additional cases pin the extra semantics from MEETINGS.md:
the pending hold boundary while one desk is disconnected, exact 202 bodies,
peer-receipt scoping across sessions, the error taxonomy and the rejected
(no qualified candidate) terminal state.
"""

import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from meeting_lab import Lab, exercise, race, smoke


class MeetingLabCase(TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        directory = Path(self.stack.enter_context(TemporaryDirectory()))
        self.lab = Lab(directory, self.stack)
        self.hall = self.lab.hall.client
        self.proof_id = self.lab.proof['proof_id']

    def call(self, path, body=None):
        return self.hall.call(path, body)

    def expect_status(self, path, expected, body=None):
        status, result = self.call(path, body)
        self.assertEqual(status, expected, result)
        return result


class ProvidedScenarioTests(MeetingLabCase):
    def test_smoke_still_works_without_meetings(self):
        smoke(self.lab)

    def test_exercise_join_confirmation_reopen_and_peer_gate(self):
        exercise(self.lab)

    def test_race_pre_issued_candidate_loses_eligibility(self):
        race(self.lab)


class MeetingSemanticsTests(MeetingLabCase):
    def test_alt_candidates_disconnect_boundary_and_peer_evidence(self):
        lab = self.lab
        request = {
            'meeting_id': 'alt-1', 'proof_id': self.proof_id,
            'sessions': {'A': 'S', 'B': 'S'}, 'candidates': [3, 4],
        }
        # Main-example progress: A holds page 1, B has led through page 3.
        lab.page('B', 2)
        lab.page('B', 3)
        first_a1 = lab.page('A', 1)

        # B is down: the request stays pending and the hold reaches A.
        lab.desks['B'].stop()
        status, body = self.call('/meetings', request)
        self.assertEqual(status, 202)
        self.assertEqual(body, {'meeting_id': 'alt-1', 'status': 'pending'})
        self.assertEqual(
            self.hall.ok('/meetings/alt-1'),
            {'meeting_id': 'alt-1', 'status': 'pending'},
        )

        # Replays never touch the gate.
        self.assertEqual(lab.page('A', 1), first_a1)

        # Page 2 is strictly before the first unexcluded candidate (3): lead it.
        page_two = lab.page('A', 2)
        self.assertEqual(page_two['page'], 2)
        self.assertNotIn('meeting_id', page_two)

        # Page 3 is the stopping candidate: exact 202 and no receipt/progress.
        status, blocked = lab.desks['A'].client.call(
            '/page', {'session_id': 'S', 'page': 3})
        self.assertEqual(status, 202)
        self.assertEqual(blocked, {'status': 'pending'})
        self.assertEqual(lab.page('A', 2), page_two)

        # B reopens; one reply is lost through the relay; same id/params resume.
        lab.desks['B'].start()
        with lab.relays['B'].interrupt(drop=True) as gate:
            gate.release.set()
            status, result = self.call('/meetings', request)
            self.assertTrue(gate.reached.is_set())
        if status == 202:
            result = self.hall.ok('/meetings', request)
        expected = {
            'meeting_id': 'alt-1', 'status': 'confirmed', 'proof_id': self.proof_id,
            'sessions': {'A': 'S', 'B': 'S'}, 'page': 4,
        }
        self.assertEqual(result, expected)
        self.assertEqual(self.hall.ok('/meetings/alt-1'), expected)
        # Candidate order does not change same-parameter identity.
        reordered = {**request, 'candidates': [4, 3]}
        self.assertEqual(self.hall.ok('/meetings', reordered), expected)

        # After confirmation A walks to the meeting page; only that receipt is stamped.
        lab.page('A', 3)
        meeting_page = lab.page('A', 4)
        self.assertEqual(meeting_page['meeting_id'], 'alt-1')
        self.assertEqual(lab.page('A', 4), meeting_page)

        # Page 5 waits for the peer's matching actual first receipt.
        status, waiting = lab.desks['A'].client.call(
            '/page', {'session_id': 'S', 'page': 5})
        self.assertEqual(status, 202)
        self.assertEqual(waiting, {'status': 'pending'})

        # B's other-class page 4 is not evidence for session S.
        lab.open('other')
        for desk in ('A', 'B'):
            for number in (2, 3, 4):
                lab.page(desk, number, session='other')

        b_meeting = lab.page('B', 4)
        self.assertEqual(b_meeting['meeting_id'], 'alt-1')
        # Now B's real S/4 first receipt is verifiable; A leads page 5.
        page_five = lab.page('A', 5)
        self.assertEqual(page_five['page'], 5)
        self.assertNotIn('meeting_id', page_five)

    def test_validation_reference_and_conflict_taxonomy(self):
        pid = self.proof_id
        valid = {'meeting_id': 'tax', 'proof_id': pid,
                 'sessions': {'A': 'S', 'B': 'S'}, 'candidates': [2, 4]}

        bad_bodies = [
            {},
            {'meeting_id': 'tax', 'proof_id': pid, 'sessions': {'A': 'S', 'B': 'S'},
             'candidates': []},
            {'meeting_id': 'tax', 'proof_id': pid, 'sessions': {'A': 'S', 'B': 'S'},
             'candidates': [2, 2]},
            {'meeting_id': 'tax', 'proof_id': pid, 'sessions': {'A': 'S', 'B': 'S'},
             'candidates': [5]},  # page_size=1 over five actions -> last page is 5
            {'meeting_id': 'tax', 'proof_id': pid, 'sessions': {'A': 'S', 'B': 'S'},
             'candidates': [2.5]},
            {'meeting_id': 'tax', 'proof_id': pid, 'sessions': {'A': 'S'},
             'candidates': [2]},
            {'meeting_id': 'tax', 'proof_id': pid,
             'sessions': {'A': 'S', 'B': 'S', 'C': 'S'}, 'candidates': [2]},
            {'meeting_id': 'tax', 'proof_id': pid,
             'sessions': {'A': ' ', 'B': 'S'}, 'candidates': [2]},
            {**valid, 'extra': 1},
        ]
        for body in bad_bodies:
            status, result = self.call('/meetings', body)
            self.assertEqual(status, 400, (body, status, result))
            self.assertEqual(result['error'], 'invalid_input', result)

        status, result = self.call('/meetings/unknown-meeting')
        self.assertEqual(status, 404)
        self.assertEqual(result['error'], 'unknown_meeting')

        status, result = self.call('/meetings', {
            'meeting_id': 'tax-desk', 'proof_id': pid,
            'sessions': {'A': 'fresh-a', 'X': 'fresh-x'}, 'candidates': [2]})
        self.assertEqual(status, 404)
        self.assertEqual(result['error'], 'unknown_desk')

        status, result = self.call('/meetings', {
            'meeting_id': 'tax-session', 'proof_id': pid,
            'sessions': {'A': 'ghost', 'B': 'ghost'}, 'candidates': [2]})
        self.assertEqual(status, 404)
        self.assertEqual(result['error'], 'unknown_session')

        status, result = self.call('/meetings', {
            'meeting_id': 'tax-proof', 'proof_id': 999,
            'sessions': {'A': 'S', 'B': 'S'}, 'candidates': [2]})
        self.assertEqual(status, 404)
        self.assertEqual(result['error'], 'unknown_proof')

        # A second approved proof does not match the sessions' fixed proof.
        self.lab.open('mism')
        revision = self.hall.ok('/revisions/1')
        second_proof = self.hall.ok('/preview', {
            'scene': revision['scene'], 'curtain': revision['curtain'],
            'left_draft': revision['drafts']['left'],
            'right_draft': revision['drafts']['right'], 'page_size': 1})
        self.hall.ok('/approve', {'proof_id': second_proof['proof_id']})
        status, result = self.call('/meetings', {
            'meeting_id': 'tax-mismatch', 'proof_id': second_proof['proof_id'],
            'sessions': {'A': 'mism', 'B': 'mism'}, 'candidates': [2]})
        self.assertEqual(status, 409)
        self.assertEqual(result['error'], 'session_proof_mismatch')

        # Establish a confirmed meeting on S (A and B only hold page 1 here,
        # so the earliest candidate 2 wins), then reuse the number differently
        # and try a second meeting for the same class.
        request = {'meeting_id': 'tax-join', 'proof_id': pid,
                   'sessions': {'A': 'S', 'B': 'S'}, 'candidates': [2, 4]}
        confirmed = self.hall.ok('/meetings', request)
        self.assertEqual(confirmed['page'], 2)
        status, result = self.call('/meetings', {**request, 'candidates': [2, 3]})
        self.assertEqual(status, 409)
        self.assertEqual(result['error'], 'meeting_parameter_conflict')
        status, result = self.call('/meetings', {
            'meeting_id': 'tax-again', 'proof_id': pid,
            'sessions': {'A': 'S', 'B': 'S'}, 'candidates': [2]})
        self.assertEqual(status, 409)
        self.assertEqual(result['error'], 'session_meeting_conflict')

    def test_exhausted_candidates_reject_and_release(self):
        lab = self.lab
        # Fresh class 'late-class' on both desks; both lead pages 2, 3 and 4
        # before any meeting is filed, so candidates [2, 4] are exhausted.
        lab.open('late-class')
        for desk in ('A', 'B'):
            for number in (2, 3, 4):
                lab.page(desk, number, session='late-class')
        request = {
            'meeting_id': 'exhausted-1', 'proof_id': self.proof_id,
            'sessions': {'A': 'late-class', 'B': 'late-class'}, 'candidates': [2, 4],
        }
        status, result = self.call('/meetings', request)
        self.assertEqual(status, 409, result)
        self.assertEqual(result['error'], 'meeting_no_qualified_page')
        self.assertEqual(
            self.hall.ok('/meetings/exhausted-1'),
            {'meeting_id': 'exhausted-1', 'status': 'rejected'},
        )
        # The temporary hold is released: the ordinary last page proceeds.
        for desk in ('A', 'B'):
            last = lab.page(desk, 5, session='late-class')
            self.assertEqual(last['page'], 5)

    def test_confirm_stamps_a_receipt_that_raced_the_install(self):
        lab = self.lab
        # A first-claims page 2 before the agreement is installed.
        early = lab.page('A', 2)
        self.assertNotIn('meeting_id', early)
        body = {
            'meeting_id': 'stamp-1', 'proof_id': self.proof_id, 'session_id': 'S',
            'sessions': {'A': 'S', 'B': 'S'}, 'candidates': [2], 'page': 2,
        }
        status, result = lab.desks['A'].client.call('/meetings/confirm', body)
        self.assertEqual(status, 200, result)
        self.assertEqual(result['status'], 'confirmed')
        # The original first receipt keeps its fields and gains the meeting number.
        status, receipt = lab.desks['A'].client.call(
            '/meetings/receipts/stamp-1/S/2')
        self.assertEqual(status, 200, receipt)
        self.assertEqual(receipt['meeting_id'], 'stamp-1')
        self.assertEqual(receipt['sources'], early['sources'])
        self.assertEqual(lab.page('A', 2)['meeting_id'], 'stamp-1')

    def test_get_does_not_advance_and_pending_resumes_after_restart(self):
        lab = self.lab
        request = {
            'meeting_id': 'resume-1', 'proof_id': self.proof_id,
            'sessions': {'A': 'S', 'B': 'S'}, 'candidates': [2, 4],
        }
        lab.page('B', 2)
        lab.page('B', 3)
        lab.desks['B'].stop()
        status, _ = self.call('/meetings', request)
        self.assertEqual(status, 202)
        # Repeated reads stay pending and never drive processing.
        for _ in range(3):
            self.assertEqual(
                self.hall.ok('/meetings/resume-1'),
                {'meeting_id': 'resume-1', 'status': 'pending'},
            )
        # Restart the desk with its original database and resume.
        lab.desks['B'].start()
        result = self.hall.ok('/meetings', request)
        self.assertEqual(result, {
            'meeting_id': 'resume-1', 'status': 'confirmed', 'proof_id': self.proof_id,
            'sessions': {'A': 'S', 'B': 'S'}, 'page': 4,
        })
        # Re-posting the same number and parameters re-serves the original.
        self.assertEqual(self.hall.ok('/meetings', request), result)


if __name__ == '__main__':
    unittest.main()
