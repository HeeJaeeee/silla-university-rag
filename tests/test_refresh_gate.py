from contextlib import nullcontext
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.refresh_university import publish_checked


class RefreshGateTests(unittest.TestCase):
    def test_first_release_is_held_and_failure_report_remains_available(self):
        with TemporaryDirectory() as directory:
            store = SimpleNamespace(directory=Path(directory), writer=lambda _filename: nullcontext())
            candidate = SimpleNamespace(publish=lambda: {"revision": "candidate"})
            report = {"revision": "candidate", "passed": False,
                      "checks": {"route_processing": True, "dialogue": False, "live_dialogue": False}}
            with (patch("tools.refresh_university.stage", return_value=(candidate, ("active", 0))),
                  patch("tools.check_coverage.evaluate", return_value=report) as evaluate,
                  patch("tools.refresh_university.promote") as promote):
                with self.assertRaisesRegex(RuntimeError, "dialogue"):
                    publish_checked(store)
                evaluate.assert_called_once_with(candidate, "candidate", live_dialogue=True)
                promote.assert_not_called()
            saved = store.directory / "refresh" / "last-evaluation.json"
            self.assertEqual(json.loads(saved.read_bytes()), report)
            self.assertFalse(saved.with_name("live-dialogue-verified.json").exists())
