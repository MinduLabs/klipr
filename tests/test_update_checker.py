import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import update_checker  # noqa: E402


class TestUpdateChecker(unittest.TestCase):
    def test_parse_version(self):
        self.assertEqual(update_checker.parse_version("1.2.9"), (1, 2, 9))
        self.assertEqual(update_checker.parse_version("v1.2.10"), (1, 2, 10))
        self.assertEqual(update_checker.parse_version("V2.0.0-rc1"), (2, 0, 0))
        self.assertEqual(update_checker.parse_version(""), ())
        self.assertEqual(update_checker.parse_version("invalid"), ())
        self.assertEqual(update_checker.parse_version(None), ())

    def test_is_newer_version(self):
        self.assertTrue(update_checker.is_newer_version("1.2.10", "1.2.9"))
        self.assertTrue(update_checker.is_newer_version("v1.3.0", "1.2.9"))
        self.assertTrue(update_checker.is_newer_version("2.0", "1.9.9"))
        self.assertTrue(update_checker.is_newer_version("1.2.1", "1.2"))
        self.assertFalse(update_checker.is_newer_version("1.2.9", "1.2.9"))
        self.assertFalse(update_checker.is_newer_version("1.2.8", "1.2.9"))
        self.assertFalse(update_checker.is_newer_version("invalid", "1.2.9"))

    def test_skipped_on_snap(self):
        with mock.patch.dict(os.environ, {"SNAP": "/snap/klipr/current"}):
            with mock.patch.object(update_checker, "fetch_latest_version") as fetch_mock:
                result = update_checker.check_for_update("1.2.9")
                self.assertIsNone(result)
                fetch_mock.assert_not_called()

    def test_uses_fresh_cache_without_network(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_file = Path(tmpdir) / "update_check.json"
            cache_file.write_text(
                json.dumps({"checked_at": time.time(), "latest_version": "1.3.0"}),
                encoding="utf-8",
            )
            env = {k: v for k, v in os.environ.items() if k != "SNAP"}
            with mock.patch.dict(os.environ, env, clear=True):
                with mock.patch.object(update_checker, "fetch_latest_version") as fetch_mock:
                    result = update_checker.check_for_update("1.2.9", cache_file=cache_file)
                    fetch_mock.assert_not_called()
                    self.assertEqual(
                        result,
                        {
                            "version": "1.3.0",
                            "url": update_checker.DOWNLOAD_PAGE_URL,
                        },
                    )

    def test_refetches_when_cache_expired_and_writes_cache(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_file = Path(tmpdir) / "update_check.json"
            expired = time.time() - update_checker.CACHE_TTL_SECONDS - 60
            cache_file.write_text(
                json.dumps({"checked_at": expired, "latest_version": "1.2.9"}),
                encoding="utf-8",
            )
            env = {k: v for k, v in os.environ.items() if k != "SNAP"}
            with mock.patch.dict(os.environ, env, clear=True):
                with mock.patch.object(
                    update_checker, "fetch_latest_version", return_value="1.4.0"
                ) as fetch_mock:
                    result = update_checker.check_for_update("1.2.9", cache_file=cache_file)
                    fetch_mock.assert_called_once()
                    self.assertEqual(result["version"], "1.4.0")
                    self.assertEqual(result["url"], "https://mindulabs.github.io/klipr/#install")

            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            self.assertEqual(cached["latest_version"], "1.4.0")

    def test_returns_none_when_up_to_date_or_offline(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_file = Path(tmpdir) / "update_check.json"
            env = {k: v for k, v in os.environ.items() if k != "SNAP"}
            with mock.patch.dict(os.environ, env, clear=True):
                with mock.patch.object(update_checker, "fetch_latest_version", return_value=None):
                    self.assertIsNone(update_checker.check_for_update("1.2.9", cache_file=cache_file))
                with mock.patch.object(update_checker, "fetch_latest_version", return_value="1.2.9"):
                    self.assertIsNone(update_checker.check_for_update("1.2.9", cache_file=cache_file))


if __name__ == "__main__":
    unittest.main()

