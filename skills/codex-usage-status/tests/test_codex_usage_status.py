import unittest
from datetime import timezone
from unittest.mock import patch

from scripts import codex_usage_status as usage


class UsageTests(unittest.TestCase):
    def test_credits(self):
        valid = {"hasCredits": False, "unlimited": True, "balance": 0}
        for fields in ({}, {"credits": None}, {"credits": {}}, {"credits": []}, {"credits": valid}):
            with self.subTest(fields=fields), patch.object(usage.time, "time", return_value=100):
                window = {"windowDurationMins": 300, "usedPercent": 25, "resetsAt": 160}
                result = usage.normalize({
                    "rateLimits": {"primary": window, **fields},
                    "rateLimitResetCredits": {"availableCount": 2},
                }, timezone.utc)
                self.assertEqual(result["available_full_resets"], 2)
                limit, = result["limits"]
                self.assertEqual(limit["limit_id"], "codex")
                actual, = limit["windows"]
                self.assertEqual(actual["remaining_percent"], 75)
                self.assertEqual(actual["resets_in_seconds"], 60)
                self.assertEqual(actual["resets_at"], "1970-01-01T00:02:40+00:00")
                if fields.get("credits") == valid:
                    self.assertIs(result["credits"]["has_credits"], False)
                    self.assertIs(result["credits"]["unlimited"], True)
                    self.assertEqual(result["credits"]["balance"], 0)
                else:
                    self.assertEqual(result["credits"], dict.fromkeys(["has_credits", "unlimited", "balance"]))
