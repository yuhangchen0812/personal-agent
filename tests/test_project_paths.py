"""普通项目子目录可供各加载入口使用，私有目录继续拒绝。"""

from contextlib import ExitStack
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from personal_agent.agent_config import load_agent_definition
from personal_agent.delivery_bundle import _allowed
from personal_agent.skill_eval import read_suite_document
from personal_agent.skill_task_eval import _fixture_name
from personal_agent.skills import load_skill
from personal_agent.source_snapshot import snapshot_sources
from personal_agent.tools import ERROR_PREFIX, read_file


class ProjectPathTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        for module in ("tools", "skills", "agent_config"):
            stack.enter_context(patch(f"personal_agent.{module}.PROJECT_ROOT", self.root))

    def test_ordinary_directories_work_across_project_loaders(self):
        for name in ("reference", "vendor", "资料"):
            with self.subTest(directory=name):
                directory = self.root / name
                (directory / "method").mkdir(parents=True)
                (directory / "reader.md").write_text("读取工程。", encoding="utf-8")
                (directory / "method/SKILL.md").write_text("先读取实际文件。", encoding="utf-8")
                (directory / "suite.json").write_text(json.dumps({"input": name}), encoding="utf-8")
                (directory / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
                self.assertIn("VALUE = 1", read_file(f"{name}/module.py"))
                self.assertEqual(load_agent_definition(f"{name}/reader.md").name, "reader")
                self.assertEqual(load_skill(f"{name}/method/SKILL.md").name, "method")
                self.assertEqual(read_suite_document(self.root, f"{name}/suite.json")[0], {"input": name})
                self.assertEqual(set(snapshot_sources(directory)["files"]), {"module.py"})
                self.assertEqual(_fixture_name(f"playground/{name}/module.py"), f"playground/{name}/module.py")
                self.assertTrue(_allowed(f"examples/{name}/module.py"))

    def test_private_directories_remain_blocked_at_loading_boundaries(self):
        for name in (".git", ".venv", "__pycache__", ".personal"):
            with self.subTest(directory=name):
                directory = self.root / name
                directory.mkdir()
                (directory / "module.py").write_text("PRIVATE = True\n", encoding="utf-8")
                self.assertTrue(read_file(f"{name}/module.py").startswith(ERROR_PREFIX))
                with self.assertRaises(ValueError):
                    load_agent_definition(f"{name}/reader.md")
                with self.assertRaises(ValueError):
                    load_skill(f"{name}/method/SKILL.md")
                with self.assertRaises(ValueError):
                    read_suite_document(self.root, f"{name}/suite.json")
                with self.assertRaises(ValueError):
                    _fixture_name(f"playground/{name}/module.py")
                self.assertFalse(_allowed(f"examples/{name}/module.py"))
        (self.root / "module.py").write_text("PUBLIC = True\n", encoding="utf-8")
        self.assertEqual(set(snapshot_sources(self.root)["files"]), {"module.py"})
