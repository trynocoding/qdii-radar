import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from config import _env_bool, _env_float, _env_int


class TestPerformanceConfig(unittest.TestCase):
    def test_docker_image_copies_all_top_level_runtime_modules(self):
        dockerfile = (Path(__file__).parent.parent / "Dockerfile").read_text(
            encoding="utf-8"
        )
        for module in (
            "market_sessions.py", "snapshots.py", "tracking_targets.py",
        ):
            with self.subTest(module=module):
                self.assertIn(module, dockerfile)

    def test_valid_values_are_parsed(self):
        with patch.dict(
                os.environ,
                {"TEST_WORKERS": "3", "TEST_RATE": "2.5"},
                clear=False):
            self.assertEqual(_env_int("TEST_WORKERS", 4, minimum=1), 3)
            self.assertEqual(
                _env_float("TEST_RATE", 4.0, minimum_exclusive=0), 2.5,
            )

    def test_invalid_values_fail_fast(self):
        invalid = [
            ("TEST_VALUE", "bad", _env_int, {"minimum": 1}),
            ("TEST_VALUE", "0", _env_int, {"minimum": 1}),
            ("TEST_VALUE", "0", _env_float, {"minimum_exclusive": 0}),
            ("TEST_VALUE", "nan", _env_float, {"minimum_exclusive": 0}),
            ("TEST_VALUE", "inf", _env_float, {"minimum_exclusive": 0}),
        ]
        for name, value, parser, kwargs in invalid:
            with self.subTest(value=value), patch.dict(
                    os.environ, {name: value}, clear=False):
                with self.assertRaises(ValueError):
                    parser(name, 1, **kwargs)

    def test_boolean_values_are_explicit(self):
        for raw, expected in (("1", True), ("true", True), ("0", False),
                              ("off", False)):
            with self.subTest(raw=raw), patch.dict(
                    os.environ, {"TEST_BOOL": raw}, clear=False):
                self.assertEqual(_env_bool("TEST_BOOL"), expected)
        with patch.dict(os.environ, {"TEST_BOOL": "maybe"}, clear=False):
            with self.assertRaises(ValueError):
                _env_bool("TEST_BOOL")

    def test_enabled_analytics_requires_long_secret(self):
        env = os.environ.copy()
        env.update({"ANALYTICS_ENABLED": "1", "ANALYTICS_SECRET": "short"})
        result = subprocess.run(
            [sys.executable, "-c", "import config"], env=env,
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ANALYTICS_SECRET", result.stderr)


if __name__ == "__main__":
    unittest.main()
