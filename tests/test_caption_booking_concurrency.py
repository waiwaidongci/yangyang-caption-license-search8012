from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import workflow
from service.errors import ServiceError

SEARCH = {"locale": "en", "region": "CA", "purpose": "screening",
          "start": "2027-02-04", "end": "2027-02-06"}


class BookingConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "booking.sqlite"
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)
        rec = self.app.dispatch("stage-caption", {
            "asset": "a1", "film": "reed", "language": "fr", "script": "latin",
            "source": "s", "cue_count": 40, "quality": 90, "checksum": "a" * 64})[0]
        self.app.dispatch("add-titles", {"asset": "a1", "titles": [
            {"locale": "en", "title": "Reed Bank"}]})
        self.app.dispatch("publish-caption", {"asset": "a1", "revision": rec["revision"]})
        self.app.dispatch("record-permission", {
            "grant_id": "g1", "asset": "a1", "revision": rec["revision"], "region": "CA",
            "purpose": "screening", "start": "2027-02-01", "end": "2027-03-01",
            "reference": "memo"})
        for slot in ("S1", "S2"):
            self.app.dispatch("register-slot",
                              {"season": "Q1", "slot": slot, "query": "reed", **SEARCH})
        self.app.dispatch("plan-slots", {"season": "Q1"})

    def test_parallel_claims_for_one_film_have_a_single_winner(self):
        def claim(slot):
            try:
                return ("ok", self.app.dispatch(
                    "claim-slot", {"season": "Q1", "slot": slot, "expected_plan": 1})[0])
            except ServiceError as exc:
                return (exc.status, exc.code)

        attempts = ["S1", "S2"] * 2
        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(claim, attempts))
        winners = [body for kind, body in outcomes if kind == "ok"]
        conflicts = {code for kind, code in outcomes if kind == 409}
        # One slot wins the unique film; the other slot loses either the film
        # uniqueness race (state_conflict) or the optimistic version race.
        self.assertEqual(len(winners), 2)
        self.assertEqual({body["slot"] for body in winners}, {winners[0]["slot"]})
        self.assertEqual({body["voucher"] for body in winners}, {winners[0]["voucher"]})
        self.assertTrue(conflicts <= {"state_conflict", "recommendation_changed"})
        self.assertTrue(conflicts)

    def test_idempotency_key_retry_applies_claim_once(self):
        payload = {"season": "Q1", "slot": "S1", "expected_plan": 1}
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(
                lambda _: self.app.dispatch("claim-slot", payload, "claim-key-1"), range(8)))
        applied = [body for body, replayed in results if not replayed]
        self.assertEqual(len(applied), 1)
        self.assertEqual({body["voucher"] for body, _ in results}, {applied[0]["voucher"]})

    def test_replay_key_rejected_when_reused_for_another_slot(self):
        self.app.dispatch("claim-slot",
                          {"season": "Q1", "slot": "S1", "expected_plan": 1}, "same-key")
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch("claim-slot",
                              {"season": "Q1", "slot": "S2", "expected_plan": 1}, "same-key")
        self.assertEqual(caught.exception.status, 409)
