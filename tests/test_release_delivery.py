"""真实安装是显式交付任务；默认测试只查关键失败和来源边界。"""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from personal_agent.delivery import runtime_requirements
from tests.support.verify_release_delivery import verify_workflow


class ReleaseDeliveryTests(unittest.TestCase):
    def test_failed_installation_cannot_pass_or_overwrite_a_release(self):
        self.assertEqual(verify_workflow()["status"], "passed")

    def test_dependency_manifest_is_locked_and_unambiguous(self):
        with TemporaryDirectory() as temp:
            project = Path(temp)
            manifest = project / "requirements.txt"
            manifest.write_text("  # pinned\nlangchain-core==1.8.0\n", encoding="utf-8")
            self.assertEqual(runtime_requirements(project), {"langchain-core": "1.8.0"})
            for invalid in ("", "example>=1", "example-lib==1\nExample_lib==2"):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    manifest.write_text(invalid, encoding="utf-8")
                    runtime_requirements(project)
