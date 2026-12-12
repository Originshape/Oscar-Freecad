# SPDX-License-Identifier: Apache-2.0
"""The real-scan registry's own contract (Phase E): ingestion validates before it
writes, loading re-verifies the digest, and the eight required real-scan families are
documented with their expected route and tier. No scan is ever invented: a file
without provenance is refused before it can masquerade as benchmark evidence.

The Base.STL entry is the one registered real scan — its digest matches the manifest
(and re-hashing the real file proves the registry record). The other families are
MISSING and the tests assert they stay honestly missing until the owner supplies
scans. This module is pure stdlib — it runs under plain Python or FreeCAD."""

import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "support"))

import scan_registry as sr  # noqa: E402


class ScanRegistryTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="scanreg_")
        self.addCleanup(shutil.rmtree, self._tmp, ignore_errors=True)
        # point the registry at a scratch copy so the real registry.json is never
        # mutated by these tests
        self._real_registry_path = sr._REGISTRY_PATH
        sr._REGISTRY_PATH = os.path.join(self._tmp, "registry.json")

    def tearDown(self):
        sr._REGISTRY_PATH = self._real_registry_path

    def _scan_file(self, name="scan.stl", content=b"solid fake\nendsolid fake\n"):
        path = os.path.join(self._tmp, name)
        with open(path, "wb") as fh:
            fh.write(content)
        return path

    @unittest.skipUnless(os.path.exists(sr.BASE_STL_PATH),
                         "the real Base.STL scan lives on the owner's machine; "
                         "runners without it register synthetic scans only")
    def test_the_base_stl_entry_matches_the_manifest_digest(self):
        """The one registered real scan: Base.STL's recorded digest equals the
        manifest's, and seed_base_stl() is idempotent."""
        entry = sr.seed_base_stl()          # writes into the SCRATCH registry
        self.assertEqual(entry["sha256"], sr.BASE_STL_SHA256)
        self.assertEqual(entry["family"], "prismatic_plate")
        self.assertTrue(entry["provenance"])
        again = sr.seed_base_stl()
        self.assertEqual(again["sha256"], entry["sha256"])
        self.assertEqual(len(sr.load_registry()), 1)
        # the real file, re-hashed through load(), still matches (read-only use)
        path = sr.load("base_plate")
        self.assertEqual(path, sr.BASE_STL_PATH)
        self.assertTrue(os.path.isfile(path))

    def test_registration_refuses_invented_scans(self):
        """No file, no provenance (or a too-thin one), an undocumented family, or a
        duplicate name: all refused BEFORE any registry write."""
        path = self._scan_file()
        with self.assertRaises(ValueError):
            sr.register(os.path.join(self._tmp, "missing.stl"), "flange",
                        "a real provenance text, long enough")
        with self.assertRaises(ValueError):
            sr.register(path, "flange", "")            # no provenance
        with self.assertRaises(ValueError):
            sr.register(path, "flange", "short")       # under 16 characters
        with self.assertRaises(ValueError):
            sr.register(path, "not_a_family", "a real provenance text, long enough")
        self.assertEqual(sr.load_registry(), {})       # nothing was written
        # a valid registration succeeds, a duplicate is refused
        entry = sr.register(path, "flange",
                            "the owner's scanned flange, supplied 2026-03-01")
        self.assertEqual(entry["family"], "flange")
        self.assertEqual(entry["sha256"], sr._sha256(path))
        with self.assertRaises(ValueError):
            sr.register(path, "flange", "a real provenance text, long enough")

    def test_loading_reverifies_the_digest(self):
        """A tampered or replaced scan is never silently consumed: load() raises
        when the digest no longer matches; the registered path is returned only
        after re-hashing."""
        path = self._scan_file()
        sr.register(path, "slotted_plate",
                    "the owner's scanned slotted plate, supplied 2026-03-02")
        self.assertEqual(sr.load("scan"), path)
        with open(path, "wb") as fh:                   # the file changed on disk
            fh.write(b"solid tampered\nendsolid tampered\n")
        with self.assertRaises(ValueError):
            sr.load("scan")

    def test_the_eight_required_families_are_documented(self):
        """Every required family carries its expected route, the tier a clean scan
        must EARN, why the benchmark needs it, and its acquisition requirements —
        and all but the covered plate are honestly MISSING."""
        for family in ("stepped_shaft", "flange", "housing", "arched_bracket",
                       "slotted_plate", "lofted_transition", "swept_tube",
                       "multi_body"):
            spec = sr.REQUIRED_FAMILIES[family]
            self.assertIn("expected_route", spec, family)
            self.assertIn("expected_tier", spec, family)
            self.assertGreater(len(spec["why"]), 30, f"{family}: why is missing")
            self.assertGreater(len(spec["acquisition"]), 30,
                               f"{family}: acquisition requirements are missing")
            self.assertEqual(spec["status"], "missing", family)
        self.assertEqual(sr.REQUIRED_FAMILIES["prismatic_plate"]["status"],
                         "registered (Base.STL)")
        print("SCANREG %d required families documented, 1 real scan registered "
              "(base_plate), 8 honestly missing" %
              (len(sr.REQUIRED_FAMILIES) - 1))


if __name__ == "__main__":
    unittest.main()
