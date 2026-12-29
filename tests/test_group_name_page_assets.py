# 欢迎语和关键词页只读群名映射，不调 OneBot 拉取。

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "dashboard" / "src"


class GroupNamePageAssetsTest(unittest.TestCase):
    """五个列表共用会话列，名称只读宿主映射。"""

    def test_shared_session_column(self) -> None:
        for page in ("settings", "welcome", "keywords", "invite", "forbidden-logs"):
            with self.subTest(page=page):
                js = (SRC / f"{page}-view.tsx").read_text()
                self.assertIn("group-name/list", js)
                self.assertIn('title: "会话"', js)
                self.assertIn("<SessionCell session={session} name={names[session]}", js)
                self.assertNotIn('title: "名称"', js)
                self.assertNotIn('title: "会话 ID"', js)
                self.assertNotIn("group-name/pull", js)
                self.assertNotIn("group-name/save", js)

    def test_session_cell_copies_id_and_avoids_duplicate_name(self) -> None:
        js = (SRC / "session-cell.tsx").read_text()
        self.assertIn("name && name !== session", js)
        self.assertIn("copyable={{ text: session }}", js)
