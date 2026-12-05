from service.domain import workflow
from service.errors import ServiceError
from tests.caption_fixture import CaptionCase

SEASON = "Q1"
SEARCH = {"locale": "en", "region": "CA", "purpose": "screening",
          "start": "2027-02-04", "end": "2027-02-06"}


def permission(grant_id, asset, revision=1):
    return {"grant_id": grant_id, "asset": asset, "revision": revision, "region": "CA",
            "purpose": "screening", "start": "2027-02-01", "end": "2027-03-01",
            "reference": "memo"}


class BookingWorkflowTests(CaptionCase):
    def setUp(self):
        super().setUp()
        self.revisions = {}
        # Distinct films so the inherited CaptionCase reed asset cannot cross-match.
        for asset, film, quality in (("b1", "birch", 90), ("b2", "cedar", 95), ("b3", "lotus", 80)):
            revision = self.live(asset=asset, film=film, quality=quality)["revision"]
            workflow.labels(self.db, {"asset": asset, "titles": [
                {"locale": "en", "title": film.capitalize()},
                {"locale": "fr", "title": f"{film} titre"}]})
            self.revisions[asset] = revision
        workflow.record_permission(self.db, permission("g1", "b1", self.revisions["b1"]))
        workflow.record_permission(self.db, permission("g2", "b2", self.revisions["b2"]))
        for slot, query in (("S1", "birch"), ("S2", "cedar"), ("S3", "lotus")):
            workflow.ACTIONS["register-slot"](
                self.db, {"season": SEASON, "slot": slot, "query": query, **SEARCH},
            )

    def plan(self, season=SEASON):
        return workflow.ACTIONS["plan-slots"](self.db, {"season": season})

    def read(self, season=SEASON):
        return workflow.ACTIONS["read-booking"](self.db, {"season": season})

    def slot(self, result, name):
        return next(item for item in result["slots"] if item["slot"] == name)

    def test_plan_maximizes_licensed_slots_and_keeps_films_distinct(self):
        result = self.plan()
        self.assertEqual(result["licensed_assignments"], 2)
        films = [item["film"] for item in result["assignments"]]
        self.assertEqual(len(films), len(set(films)))
        s3 = next(item for item in result["assignments"] if item["slot"] == "S3")
        self.assertFalse(s3["licensed"])

    def test_readback_exposes_recommendation_matched_title_and_status(self):
        self.plan()
        s1 = self.slot(self.read(), "S1")
        self.assertEqual(s1["status"], "open")
        self.assertEqual(s1["plan_version"], 1)
        self.assertEqual(s1["recommendation"]["film"], "birch")
        self.assertTrue(s1["recommendation"]["matched_title"])
        self.assertIsNone(s1["claim"])
        self.assertTrue(s1["recommendation"]["currently_licensed"])

    def test_claim_issues_one_voucher_and_retries_do_not_reissue(self):
        self.plan()
        first = workflow.ACTIONS["claim-slot"](
            self.db, {"season": SEASON, "slot": "S1", "expected_plan": 1})
        self.assertTrue(first["held"])
        self.assertTrue(first["voucher"].startswith("claim-"))
        retry = workflow.ACTIONS["claim-slot"](
            self.db, {"season": SEASON, "slot": "S1", "expected_plan": 1})
        self.assertEqual(retry["voucher"], first["voucher"])
        self.assertFalse(retry["reissued"])
        self.assertEqual(self.read()["summary"]["held"], 1)

    def test_unlicensed_film_cannot_be_claimed(self):
        self.plan()
        outcome = workflow.ACTIONS["claim-slot"](
            self.db, {"season": SEASON, "slot": "S3", "expected_plan": 1})
        self.assertFalse(outcome["held"])
        self.assertIsNone(outcome["voucher"])
        self.assertEqual(outcome["reason"], "no_grants")
        self.assertEqual(self.slot(self.read(), "S3")["status"], "open")

    def test_replan_skips_claimed_slots_and_keeps_their_film_blocked(self):
        self.plan()
        claim = workflow.ACTIONS["claim-slot"](
            self.db, {"season": SEASON, "slot": "S1", "expected_plan": 1})
        second = self.plan()
        self.assertEqual(second["plan_version"], 2)
        self.assertNotIn(claim["film"], [item["film"] for item in second["assignments"]])
        self.assertEqual(self.slot(self.read(), "S1")["plan_version"], 1)  # skipped, untouched

    def test_stale_plan_version_forces_reconfirmation(self):
        self.plan()
        self.plan()
        with self.assertRaises(ServiceError) as caught:
            workflow.ACTIONS["claim-slot"](
                self.db, {"season": SEASON, "slot": "S2", "expected_plan": 1})
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.code, "recommendation_changed")
        fresh = workflow.ACTIONS["claim-slot"](
            self.db, {"season": SEASON, "slot": "S2", "expected_plan": 2})
        self.assertTrue(fresh["held"])

    def test_revoked_grant_suspends_claim_but_slot_keeps_the_film_until_release(self):
        self.plan()
        claim = workflow.ACTIONS["claim-slot"](
            self.db, {"season": SEASON, "slot": "S1", "expected_plan": 1})
        grant = self.db.execute(
            "SELECT grant_id,version FROM permission WHERE asset=? ORDER BY version DESC",
            (claim["asset"],)).fetchone()
        workflow.revoke_permission(self.db, {
            "grant_id": grant["grant_id"], "expected_version": grant["version"],
            "reference": "withdraw"})
        record = self.slot(self.read(), "S1")
        self.assertEqual(record["claim"]["state"], "suspended")
        self.assertEqual(record["status"], "claimed")
        self.assertEqual(record["claim"]["voucher"], claim["voucher"])
        # The suspended film is still excluded from re-planning.
        replanned = self.plan()
        self.assertNotIn(claim["film"], [item["film"] for item in replanned["assignments"]])

    def test_release_returns_film_to_open_pool_for_replanning(self):
        self.plan()
        claim = workflow.ACTIONS["claim-slot"](
            self.db, {"season": SEASON, "slot": "S1", "expected_plan": 1})
        release = workflow.ACTIONS["release-slot"](
            self.db, {"season": SEASON, "slot": "S1"})
        self.assertTrue(release["released"])
        self.assertEqual(release["film"], claim["film"])
        replanned = self.plan()
        self.assertIn(claim["film"], [item["film"] for item in replanned["assignments"]])
        self.assertEqual(self.slot(self.read(), "S1")["status"], "open")
        # Releasing an open slot is an idempotent no-op.
        again = workflow.ACTIONS["release-slot"](
            self.db, {"season": SEASON, "slot": "S2"})
        self.assertFalse(again["released"])

    def test_unknown_slot_and_empty_season_are_rejected(self):
        with self.assertRaises(ValueError):
            workflow.ACTIONS["claim-slot"](
                self.db, {"season": SEASON, "slot": "missing", "expected_plan": 1})
        with self.assertRaises(ValueError):
            self.plan("empty-season")
