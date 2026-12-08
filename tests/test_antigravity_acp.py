import unittest

from antigravity_acp import (
    AntigravityAcpClient,
    build_prompt_blocks,
    cache_read_tokens,
    extract_usage,
)


class AntigravityAcpTests(unittest.IsolatedAsyncioTestCase):
    def test_extract_usage_and_cache_tokens(self):
        update = {"sessionUpdate": "usage_update", "used": 14578, "size": 1048576}
        parsed = extract_usage(update)
        self.assertEqual(parsed["context_used"], 14578)
        self.assertEqual(parsed["context_size"], 1048576)
        self.assertIsNone(parsed["cached_input_tokens"])

        result_usage = {
            "inputTokens": 2571,
            "outputTokens": 60,
            "cachedReadTokens": 11947,
            "cachedWriteTokens": 0,
            "thoughtTokens": 56,
            "totalTokens": 14578,
        }
        self.assertEqual(cache_read_tokens(result_usage), 11947)
        parsed_result = extract_usage(result_usage)
        self.assertEqual(parsed_result["input_tokens"], 2571)
        self.assertEqual(parsed_result["output_tokens"], 60)
        self.assertEqual(parsed_result["thought_tokens"], 56)
        self.assertEqual(parsed_result["cached_input_tokens"], 11947)

    def test_turbo_command_includes_skip_permissions(self):
        client = AntigravityAcpClient(binary="/root/.local/bin/agy", turbo=True)
        self.assertEqual(
            client._command(),
            ["/root/.local/bin/agy", "acp", "--dangerously-skip-permissions"],
        )

    def test_build_prompt_blocks_supports_images_and_text(self):
        blocks = build_prompt_blocks(
            "hello",
            [{
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": "image/jpeg",
                    "data": "YWJj",
                },
            }],
        )
        self.assertEqual(blocks, [
            {"type": "image", "mimeType": "image/jpeg", "data": "YWJj"},
            {"type": "text", "text": "hello"},
        ])

    async def test_set_effort_maps_max_to_xhigh(self):
        client = AntigravityAcpClient()
        calls = []

        async def fake_set_config(session_id, config_id, value):
            calls.append((session_id, config_id, value))
            return {}

        client.set_config = fake_set_config
        config_result = {
            "configOptions": [{
                "id": "thought_level",
                "category": "thought_level",
                "currentValue": "high",
                "options": [
                    {"value": "low"},
                    {"value": "medium"},
                    {"value": "high"},
                    {"value": "xhigh"},
                ],
            }]
        }
        changed = await client.set_effort("sid-1", "max", config_result)
        self.assertTrue(changed)
        self.assertEqual(calls, [("sid-1", "thought_level", "xhigh")])

    async def test_ensure_turbo_mode_selects_accept_edits(self):
        client = AntigravityAcpClient()
        calls = []

        async def fake_set_config(session_id, config_id, value):
            calls.append((session_id, config_id, value))
            return {}

        client.set_config = fake_set_config
        config_result = {
            "configOptions": [{
                "id": "mode",
                "category": "mode",
                "currentValue": "default",
                "options": [
                    {"value": "default"},
                    {"value": "accept-edits"},
                    {"value": "plan"},
                ],
            }]
        }
        changed = await client.ensure_turbo_mode("sid-1", config_result)
        self.assertTrue(changed)
        self.assertEqual(calls, [("sid-1", "mode", "accept-edits")])


if __name__ == "__main__":
    unittest.main()
