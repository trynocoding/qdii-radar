import os
import unittest
from unittest.mock import patch

from config import _env_float, _env_int


class TestPerformanceConfig(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
