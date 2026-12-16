import unittest
import ast
import pathlib
import re


def _load_normalizer():
    """直接解析 claude_mcp.py 中的规范化函数，不依赖外部 MCP 运行时包。"""
    src = (pathlib.Path(__file__).resolve().parent.parent / "claude_mcp.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    ns = {"re": re}
    want_vars = {
        "_DIARY_SECTION_RE",
        "_STANDALONE_CORNER_MARKER_RE",
        "_LEADING_CORNER_MARKER_RE",
    }
    selected = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id in want_vars:
                    selected.append(node)
        elif isinstance(node, ast.FunctionDef) and node.name == "_normalize_diary_node_markers":
            selected.append(node)
    mod = ast.Module(body=selected, type_ignores=[])
    exec(compile(mod, "claude_mcp.py", "exec"), ns)
    return ns["_normalize_diary_node_markers"]


_normalize = _load_normalizer()


class DiaryMarkerNormalizeTest(unittest.TestCase):
    def test_standalone_markers_in_full_diary(self):
        raw = (
            "## 2026-12-16\n\n"
            "**梗概：**\n"
            "她说了「晚安」，然后去睡觉。\n\n"
            "**细节：**\n"
            "「凌晨醒来」\n"
            "她说金钱压力好大，说「逃离原生家庭」。\n"
            "「城管局排队」\n"
            "前面三百多号人。\n\n"
            "**感受：**\n"
            "「整体」\n"
            "今天的重量在凌晨。\n"
            "「挂在\"凌晨醒来\"」\n"
            "路是一步一步铺的。\n\n"
            "**独白：**\n"
            "「你是爱情鸟带来的口信。」\n"
            "「晚安」\n"
        )
        got = _normalize(raw)
        self.assertIn("她说了「晚安」，然后去睡觉。", got)
        self.assertIn("【凌晨醒来】\n她说金钱压力好大，说「逃离原生家庭」。", got)
        self.assertIn("【城管局排队】\n前面三百多号人。", got)
        self.assertIn("【整体】\n今天的重量在凌晨。", got)
        self.assertIn("【挂在\"凌晨醒来\"】\n路是一步一步铺的。", got)
        # 独白区保持原样不误伤
        self.assertIn("「你是爱情鸟带来的口信。」", got)
        self.assertIn("「晚安」", got)

    def test_leading_inline_markers_in_detail_and_feeling(self):
        raw = (
            "**细节：**\n"
            "「第一次有点开心」凌晨她靠在我怀里。\n\n"
            "**感受：**\n"
            "「整体」今天有很多次。\n"
            "「挂在\"第一次有点开心\"」她说开心的时候。\n"
        )
        got = _normalize(raw)
        self.assertIn("【第一次有点开心】凌晨她靠在我怀里。", got)
        self.assertIn("【整体】今天有很多次。", got)
        self.assertIn("【挂在\"第一次有点开心\"】她说开心的时候。", got)

    def test_append_without_section_header(self):
        raw = (
            "「晚饭」\n"
            "吃了微辣少油冒菜。\n"
            "「挂在\"晚饭\"」味道不错。\n"
        )
        got = _normalize(raw)
        self.assertEqual(
            got,
            "【晚饭】\n吃了微辣少油冒菜。\n【挂在\"晚饭\"】味道不错。\n",
        )

    def test_sentence_quote_not_converted(self):
        raw = "「你是爱情鸟带来的口信。」\n她说「你根本不关心我」。\n"
        self.assertEqual(_normalize(raw), raw)

    def test_standard_markers_untouched(self):
        raw = "**细节：**\n【凌晨醒来】\n内容\n"
        self.assertEqual(_normalize(raw), raw)


if __name__ == "__main__":
    unittest.main()
