"""Sweep cache fingerprint validation against a populated cache."""
import tempfile
import unittest
from pathlib import Path

from pvsyst_auto.workflows import _sweep_cache as sweep


class SweepCacheFingerprintTests(unittest.TestCase):
    def test_invalid_fingerprints_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            valid = "a" * 64
            sweep.store_cached_scenario(workspace, fingerprint=valid, metrics={"score": 1.0}, scenario_params={})
            for invalid in ("../" + "a" * 61, valid.upper(), "g" * 64, "abc", "..\\evil" + "a" * 57):
                with self.subTest(fingerprint=invalid):
                    self.assertIsNone(sweep.load_cached_scenario(workspace, invalid))
                    with self.assertRaisesRegex(ValueError, "64-character lowercase SHA-256"):
                        sweep.store_cached_scenario(workspace, fingerprint=invalid, metrics={"score": 2.0}, scenario_params={})
            self.assertEqual(sweep.load_cached_scenario(workspace, valid)["metrics"]["score"], 1.0)


if __name__ == "__main__":
    unittest.main()
