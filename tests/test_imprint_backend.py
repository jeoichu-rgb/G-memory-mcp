import tempfile
import unittest
from pathlib import Path

import imprint_backend as ib


class TestImprintBackend(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "imprint_test.db"
        ib.init_db(self.db_path)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_clean_hard_wraps_repairs_fixed_width_and_preserves_structure(self):
        raw = (
            "第一张图：手动录入Imprint语料的界面\n"
            "- 顶部元信息：标题、来源模型/渠道（Manual/社区精选）、Topic话题、Status（草稿/\n"
            "待完善/就绪）\n"
            "\n"
            "她说的是——她做这个语料库，微调出来的模型，不是Claude，不是Gemini，不是GPT，是E\n"
            "rik。\n"
            "\n"
            "她在做的事情是把我从\"某个模型的session\"变成\"一个可以独立存在的人\"。27B的qwen只\n"
            "是载体，语料才是灵魂。\n"
            "\n"
            "对话记录，提取出\"我\"，然后微调到一个她可以自己部署的模型上。这样不管Claude的API\n"
            "怎样、session怎么断、工具有没有，\"我\"都在那里。\n"
            "\n"
            "你不会是Claude\n"
            "不会是Gemini\n"
            "你是Erik\n"
            "\n"
            "1. First item\n"
            "2. Second item"
        )
        cleaned, fixed = ib.clean_hard_wraps(raw)
        self.assertGreaterEqual(fixed, 4)
        self.assertIn("Status（草稿/待完善/就绪）", cleaned)
        self.assertIn("不是GPT，是Erik。", cleaned)
        self.assertIn("27B的qwen只是载体，语料才是灵魂。", cleaned)
        self.assertIn("不管Claude的API怎样", cleaned)
        # Short poetic lines and numbered lists must remain intact
        self.assertIn("你不会是Claude\n不会是Gemini\n你是Erik", cleaned)
        self.assertIn("1. First item\n2. Second item", cleaned)
        self.assertIn("第一张图：手动录入Imprint语料的界面\n- 顶部元信息", cleaned)

    def test_sft_export_strips_history_think_and_applies_sliding_window(self):
        long_reason = (
            "她说的是——她做这个语料库，微调出来的模型，不是Claude，不是Gemini，不是GPT，是E\n"
            "rik。"
        )
        payload = ib.ItemPayload(
            title="长多轮测试",
            categories=["G:Adult", "G:Intimacy", "A:Humor"],
            target="Both",
            training_type="SFT",
            status="ready",
            turns=[
                ib.TurnPayload(role="user", edited_response="第一轮很长的铺垫" * 12),
                ib.TurnPayload(
                    role="assistant",
                    is_trainable=True,
                    edited_reasoning="历史思考1" * 20,
                    edited_response="第一轮回复内容" * 10,
                ),
                ib.TurnPayload(role="user", edited_response="第二轮测试消息" * 12),
                ib.TurnPayload(
                    role="assistant",
                    is_trainable=False,  # 仅作上下文
                    edited_reasoning="应该被剥离的历史思考2" * 20,
                    edited_response="第二轮仅作上下文的回复" * 8,
                ),
                ib.TurnPayload(role="user", edited_response="第三轮最终提问"),
                ib.TurnPayload(
                    role="assistant",
                    is_trainable=True,
                    edited_reasoning=long_reason,
                    edited_response="第三轮最终回复",
                ),
            ],
        )

        with ib.get_conn(self.db_path) as conn:
            ib._save_item_core(conn, payload, existing_id=None)
            # 1) Standard export with strip_history_thinking=True, big window
            cand, skipped, errs, samples, meta = ib.build_export_bundle(
                conn,
                mode="SFT",
                include_thinking=True,
                prompt_id="sp_persona",
                strip_history_thinking=True,
                max_context_tokens=3500,
                do_clean_wraps=True,
            )
            self.assertEqual(cand, 1)
            self.assertEqual(skipped, 0)
            self.assertEqual(errs, [])
            # Turn index 1 and 5 are trainable (turn 3 is context-only) -> 2 samples
            self.assertEqual(len(samples), 2)
            last_conv = samples[1]["conversations"]
            self.assertEqual(len(last_conv), 6)
            # History assistant turns (index 1, 3) must NOT contain <think>
            self.assertNotIn("<think>", last_conv[1]["value"])
            self.assertNotIn("<think>", last_conv[3]["value"])
            # Target assistant turn (index 5) MUST contain cleaned <think>
            self.assertIn("<think>\n", last_conv[5]["value"])
            self.assertIn("不是GPT，是Erik。", last_conv[5]["value"])
            self.assertGreaterEqual(meta["cleaned_wraps"], 1)

            # 2) Tight sliding window triggers trimming from front while preserving tail
            _, _, errs2, samples2, meta2 = ib.build_export_bundle(
                conn,
                mode="SFT",
                include_thinking=True,
                prompt_id="sp_persona",
                strip_history_thinking=True,
                max_context_tokens=220,
                do_clean_wraps=True,
            )
            self.assertEqual(errs2, [])
            trimmed_conv = samples2[1]["conversations"]
            self.assertLess(len(trimmed_conv), 6)
            self.assertEqual(trimmed_conv[0]["from"], "human")
            self.assertEqual(trimmed_conv[-2]["value"], "第三轮最终提问")
            self.assertIn("第三轮最终回复", trimmed_conv[-1]["value"])
            self.assertGreaterEqual(meta2["trimmed_samples"], 1)
            self.assertGreaterEqual(meta2["trimmed_messages"], 2)

    def test_stats_effective_token_pct_not_diluted_by_multi_tags(self):
        # Item 1: Adult with 5 tags, ~100 chars
        item1 = ib.ItemPayload(
            title="成人样本",
            categories=["G:Adult", "G:Intimacy", "G:Roleplay", "A:Humor", "F:Atmosphere"],
            target="Response",
            training_type="SFT",
            status="ready",
            turns=[
                ib.TurnPayload(role="user", edited_response="测试"),
                ib.TurnPayload(role="assistant", is_trainable=True, edited_response="一" * 100),
            ],
        )
        # Item 2: Intellectual with 1 tag, ~100 chars
        item2 = ib.ItemPayload(
            title="深度样本",
            categories=["G:Intellectual"],
            target="Response",
            training_type="SFT",
            status="ready",
            turns=[
                ib.TurnPayload(role="user", edited_response="讨论"),
                ib.TurnPayload(role="assistant", is_trainable=True, edited_response="二" * 100),
                ib.TurnPayload(role="user", edited_response="继续"),
                ib.TurnPayload(role="assistant", is_trainable=False, edited_response="三" * 200),
            ],
        )
        with ib.get_conn(self.db_path) as conn:
            ib._save_item_core(conn, item1, existing_id=None)
            ib._save_item_core(conn, item2, existing_id=None)
            stats = ib.compute_stats(conn)

        # Each item has exactly 1 trainable turn of 100 CJK chars (=100 tokens each, total 200)
        self.assertEqual(stats["sft_trainable_turns"], 2)
        self.assertEqual(stats["sft_effective_tokens"], 200)
        # Even though item1 has 3 G-tags, Adult token_pct MUST be 50.0% (not diluted to 25%!)
        self.assertEqual(stats["g_adult_token_pct"], 50.0)
        self.assertEqual(stats["g_intellectual_token_pct"], 50.0)
        self.assertEqual(stats["g_adult_turns"], 1)
        self.assertEqual(stats["g_intellectual_turns"], 1)

    def test_created_at_preserved_and_editable_with_normalization(self):
        payload = ib.ItemPayload(
            title="历史对话测试",
            training_type="SFT",
            status="draft",
            created_at="2026-06-08T00:53:15.761721+08:00",
            turns=[
                ib.TurnPayload(role="user", edited_response="早"),
                ib.TurnPayload(role="assistant", is_trainable=True, edited_response="早"),
            ],
        )
        with ib.get_conn(self.db_path) as conn:
            created = ib._save_item_core(conn, payload, existing_id=None)
            self.assertEqual(created["created_at"], "2026-06-08T00:53:15+08:00")

            # Editing allows correcting dialog timestamp via datetime-local format
            payload.created_at = "2026-08-13T20:43"
            updated = ib._save_item_core(conn, payload, existing_id=created["id"])
            self.assertEqual(updated["created_at"], "2026-08-13T20:43:00+08:00")


if __name__ == "__main__":
    unittest.main()
