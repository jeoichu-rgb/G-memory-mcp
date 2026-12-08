import unittest

from antigravity_usage import (
    AntigravityUsageProbeError,
    parse_antigravity_usage,
)


SAMPLE_PAYLOAD = {
    "status": "SUCCESS",
    "command": {
        "name": "usage",
        "data": {
            "groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {
                            "id": "gemini-weekly",
                            "window": "weekly",
                            "remaining_fraction": 0.8869,
                            "reset_time": "2026-12-15T03:20:24Z",
                        },
                        {
                            "id": "gemini-5h",
                            "window": "5h",
                            "remaining_fraction": 0.5476,
                            "reset_time": "2026-12-08T08:20:24Z",
                        },
                    ],
                },
                {
                    "name": "Claude and GPT models",
                    "buckets": [
                        {
                            "id": "3p-weekly",
                            "window": "weekly",
                            "remaining_fraction": 1.0,
                            "reset_time": "1970-01-01T00:00:00Z",
                        },
                        {
                            "id": "3p-5h",
                            "window": "5h",
                            "remaining_fraction": 1.0,
                            "reset_time": "1970-01-01T00:00:00Z",
                        },
                    ],
                },
            ]
        },
    },
}


class AntigravityUsageTests(unittest.TestCase):
    def test_parses_gemini_group_ordered_5h_then_weekly(self):
        parsed = parse_antigravity_usage(SAMPLE_PAYLOAD, model="gemini-4-neon")
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["group"], "Gemini Models")
        self.assertEqual([w["key"] for w in parsed["windows"]], ["five_hour", "weekly"])
        self.assertEqual(parsed["windows"][0]["utilization"], 45.2)
        self.assertEqual(parsed["windows"][0]["resets_at"], "2026-12-08T08:20:24Z")
        self.assertEqual(parsed["windows"][1]["utilization"], 11.3)
        self.assertEqual(parsed["windows"][1]["resets_at"], "2026-12-15T03:20:24Z")

    def test_epoch_reset_time_becomes_none(self):
        parsed = parse_antigravity_usage(SAMPLE_PAYLOAD, model="claude-opus-5-5")
        self.assertEqual(parsed["group"], "Claude and GPT models")
        self.assertIsNone(parsed["windows"][0]["resets_at"])
        self.assertEqual(parsed["windows"][0]["utilization"], 0.0)

    def test_rejects_empty_groups(self):
        with self.assertRaises(AntigravityUsageProbeError):
            parse_antigravity_usage({"status": "SUCCESS", "command": {"data": {"groups": []}}})


if __name__ == "__main__":
    unittest.main()
