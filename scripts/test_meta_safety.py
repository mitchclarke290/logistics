"""Offline checks for Meta copy guards. No network and no tokens."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from meta_safety import (  # noqa: E402
    Graph,
    account_is_writable,
    creative_name_fallbacks,
    is_engagement_audience,
    lifetime_window,
    mapping_is_stale,
    normalize_act,
    ownership_problems,
    pick_unique,
    plan_path,
    redact,
    require_distinct_accounts,
    require_plan,
    sanitize_targeting,
    special_ad_categories,
    strip_access_token,
    unexpected_gaps,
    write_plan,
)


class ExplodingSession:
    def request(self, *args, **kwargs):
        raise AssertionError(f"dry-run POST touched the network: {args} {kwargs}")


class Guards(unittest.TestCase):
    def test_normalize_rejects_google_shaped_ids(self):
        self.assertEqual(normalize_act("act_123"), "act_123")
        self.assertEqual(normalize_act("123"), "act_123")
        with self.assertRaises(SystemExit):
            normalize_act("123-456-7890")
        with self.assertRaises(SystemExit):
            normalize_act("customers/123")
        with self.assertRaises(SystemExit):
            require_distinct_accounts("act_1", "act_1")

    def test_engagement_is_not_copied(self):
        self.assertTrue(is_engagement_audience({"subtype": "ENGAGEMENT", "name": "Visitors"}))
        self.assertTrue(is_engagement_audience({"subtype": "VIDEO", "name": "Views"}))
        self.assertFalse(is_engagement_audience({"subtype": "WEBSITE", "name": "Site visitors"}))
        self.assertFalse(is_engagement_audience({"subtype": "CUSTOM", "name": "Customer list"}))

    def test_creative_match_stays_exact(self):
        names = list(creative_name_fallbacks("Copy 5 - Video 1 - H2"))
        self.assertEqual(names, ["Copy 5 - Video 1 - H2", "Copy 5 - Video 1"])
        self.assertNotIn("Copy 1 - Video 1", names)

    def test_ambiguous_destination_names(self):
        winner, ambiguous = pick_unique([
            {"id": "1", "name": "Sale"},
            {"id": "2", "name": "[Migrated] Sale"},
        ])
        self.assertEqual(winner["id"], "1")
        self.assertEqual(ambiguous, [])
        winner, ambiguous = pick_unique([
            {"id": "1", "name": "Sale"},
            {"id": "2", "name": "Sale"},
        ])
        self.assertIsNone(winner)
        self.assertEqual(len(ambiguous), 2)

    def test_ownership_and_closed_destination(self):
        owned, problems = ownership_problems(
            {
                "10": {"id": "10", "account_id": "111"},
                "11": {"id": "11", "account_id": "222"},
                "12": {"error": {"message": "missing"}},
            },
            ["10", "11", "12", "13"],
            "act_111",
        )
        self.assertEqual(list(owned), ["10"])
        self.assertEqual(len(problems), 3)
        self.assertFalse(account_is_writable(101))
        self.assertTrue(account_is_writable(1))
        self.assertFalse(mapping_is_stale({"id": "9", "error": {"code": 10, "message": "permission"}}, "111"))
        self.assertTrue(mapping_is_stale({"error": {"code": 100, "message": "does not exist"}}, "111"))
        self.assertTrue(mapping_is_stale({"id": "9", "account_id": "222"}, "111"))

    def test_lifetime_flight_and_categories(self):
        now = datetime(2026, 10, 26, tzinfo=timezone.utc)
        start, end = lifetime_window(
            "2026-10-01T00:00:00+0000",
            "2026-11-01T00:00:00+0000",
            now=now,
        )
        self.assertIsNone(start)
        self.assertEqual(end, "2026-11-01T00:00:00+0000")
        with self.assertRaises(ValueError):
            lifetime_window("2026-09-01T00:00:00+0000", "2026-10-01T00:00:00+0000", now=now)
        cleaned = sanitize_targeting({"geo_locations": {"countries": ["US"]}, "targeting_optimization": "expansion_all"})
        self.assertNotIn("targeting_optimization", cleaned)
        self.assertEqual(cleaned["geo_locations"]["countries"], ["US"])
        self.assertEqual(special_ad_categories([]), ["NONE"])
        self.assertEqual(special_ad_categories(["HOUSING"]), ["HOUSING"])

    def test_plan_must_match_and_be_fresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = plan_path(tmp, "meta_migration", "act_1", "act_2", ["b", "a"])
            write_plan(path, "meta_migration", "act_1", "act_2", ["a", "b"], "Src", "Dst", gaps=["b"])
            plan = require_plan(path, "meta_migration", "act_1", "act_2", ["b", "a"])
            self.assertEqual(unexpected_gaps(plan, ["b"]), [])
            self.assertEqual(unexpected_gaps(plan, ["b", "c"]), ["c"])
            with self.assertRaises(SystemExit):
                require_plan(path, "meta_migration", "act_1", "act_9", ["a", "b"])
            plan["expires_epoch"] = 1
            with open(path, "w") as handle:
                json.dump(plan, handle)
            with self.assertRaises(SystemExit):
                require_plan(path, "meta_migration", "act_1", "act_2", ["a", "b"])

    def test_redact_and_paging_token(self):
        leaked = "access_token=EAABxxxxxxxxxxxxxxxxxxxxxxxx&fields=id"
        self.assertNotIn("EAABxxxx", redact(leaked))
        self.assertIn("[redacted]", redact(leaked))
        clean = strip_access_token("https://graph.facebook.com/v25.0/act_1/campaigns?access_token=SECRET&limit=50")
        self.assertNotIn("SECRET", clean)
        self.assertIn("limit=50", clean)

    def test_read_batch_is_sent_during_dry_run(self):
        class Response:
            status_code = 200
            headers = {}

            def json(self):
                return [{"code": 200, "body": "{\"id\": \"10\", \"name\": \"Ad\"}"}]

        class RecordingSession:
            def __init__(self):
                self.calls = []

            def request(self, method, url, **kwargs):
                self.calls.append(method)
                return Response()

        graph = Graph("token-value-not-printed", dry_run=True)
        graph.session = RecordingSession()
        found = graph.batch_get(["10"], "id,name")
        self.assertEqual(found["10"]["name"], "Ad")
        self.assertEqual(graph.session.calls, ["POST"])
        with self.assertRaises(RuntimeError):
            graph._assert_read_batch({"batch": "[{\"method\": \"POST\", \"relative_url\": \"act_1/ads\"}]"})

    def test_dry_run_post_does_not_send(self):
        graph = Graph("token-value-not-printed", dry_run=True)
        graph.session = ExplodingSession()
        created = graph.call("POST", "act_2/campaigns", {"name": "Sale", "status": "PAUSED"})
        self.assertTrue(created["id"].startswith("dummy_"))
        with self.assertRaises(RuntimeError):
            graph.call("POST", "act_2/ads", {"name": "Sale", "status": "ACTIVE"})

    def test_scripts_import(self):
        import meta_migration
        import reconcile_migration
        self.assertTrue(callable(meta_migration.apply_job))
        self.assertTrue(callable(reconcile_migration.reconcile))


if __name__ == "__main__":
    unittest.main()
