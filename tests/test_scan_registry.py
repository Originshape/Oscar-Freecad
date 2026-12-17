# SPDX-License-Identifier: Apache-2.0
"""The real-scan registry's own contract: ingestion validates before it writes
(provenance, family, and the file must parse as a non-empty STL), duplicate CONTENT
is detected by hash, mesh metadata is recorded from the file itself, loading
re-verifies the digest, and the eight required real-scan families are documented
with their expected route and tier. No scan is ever invented: a file without
provenance is refused before it can masquerade as benchmark evidence.

The Base.STL entry is the one registered real scan — its digest matches the manifest
(and re-hashing the real file proves the registry record). The other families are
MISSING and the tests assert they stay honestly missing until the owner supplies
scans. This module is pure stdlib — it runs under plain Python or FreeCAD."""

import os
import shutil
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "support"))

import scan_registry as sr  # noqa: E402


# a VALID minimal ASCII STL: one facet, three vertices, at known coordinates
_VALID_ASCII_STL = (
    "solid test\n"
    "  facet normal 0 0 1\n"
    "    outer loop\n"
    "      vertex 0 0 0\n"
    "      vertex 10 0 0\n"
    "      vertex 0 5 0\n"
    "    endloop\n"
    "  endfacet\n"
    "endsolid test\n"
).encode("ascii")


def _binary_stl(facets, z=0.0):
    """A valid binary STL with ``facets`` synthetic triangles inside a known
    bounding box (x in [0, 50), y in [0, 7), z constant)."""
    out = [b"\0" * 80, struct.pack("<I", facets)]
    for i in range(facets):
        x0, y0 = float(i % 50), float(i % 7)
        rec = struct.pack("<12fH",
                          0.0, 0.0, 1.0,               # normal
                          x0, y0, z,                    # vertex 1
                          x0 + 1.0, y0, z,              # vertex 2
                          x0, y0 + 1.0, z,              # vertex 3
                          0)
        out.append(rec)
    return b"".join(out)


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

    def _scan_file(self, name="scan.stl", content=_VALID_ASCII_STL):
        path = os.path.join(self._tmp, name)
        with open(path, "wb") as fh:
            fh.write(content)
        return path

    @unittest.skipUnless(os.path.exists(sr.BASE_STL_PATH),
                         "the real Base.STL scan lives on the owner's machine; "
                         "runners without it register synthetic scans only")
    def test_the_base_stl_entry_matches_the_manifest_digest(self):
        """The one registered real scan: Base.STL's recorded digest equals the
        manifest's, the entry carries the mesh metadata parsed from the real file,
        and seed_base_stl() is idempotent."""
        entry = sr.seed_base_stl()          # writes into the SCRATCH registry
        self.assertEqual(entry["sha256"], sr.BASE_STL_SHA256)
        self.assertEqual(entry["family"], "prismatic_plate")
        self.assertTrue(entry["provenance"])
        self.assertGreater(entry["facets"], 0)        # parsed from the real file
        self.assertIsNotNone(entry["bbox_mm"])
        again = sr.seed_base_stl()
        self.assertEqual(again["sha256"], entry["sha256"])
        self.assertEqual(len(sr.load_registry()), 1)
        # the registry round trip: reload from disk preserves the metadata
        reloaded = sr.load_registry()["base_plate"]
        self.assertEqual(reloaded["facets"], entry["facets"])
        # the real file, re-hashed through load(), still matches (read-only use)
        path = sr.load("base_plate")
        self.assertEqual(path, sr.BASE_STL_PATH)
        self.assertTrue(os.path.isfile(path))

    def test_registration_refuses_invented_scans(self):
        """No file, no provenance (or a too-thin one), or an undocumented family:
        all refused BEFORE any registry write."""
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

    def test_registration_refuses_invalid_and_empty_stls(self):
        """Only a parseable, non-empty STL is evidence: garbage bytes, a zero-facet
        binary header and an empty ASCII solid are all refused before any write,
        with the reason in the message."""
        garbage = self._scan_file("garbage.stl", b"not an stl, just text padding")
        empty_binary = self._scan_file("empty_binary.stl", b"\0" * 84)
        empty_ascii = self._scan_file("empty_ascii.stl",
                                      b"solid empty\nendsolid empty\n")
        for bad, why in ((garbage, "garbage bytes"),
                         (empty_binary, "zero-facet binary"),
                         (empty_ascii, "empty ascii solid")):
            with self.assertRaises(ValueError) as caught:
                sr.register(bad, "flange",
                            "a real provenance text, long enough")
            self.assertIn("not usable as a scan", str(caught.exception), why)
        self.assertEqual(sr.load_registry(), {})       # nothing was written

    def test_registration_records_mesh_metadata(self):
        """The entry records what the file itself says — facet count, bounding box,
        format, size, source filename — and the units ONLY when supplied (STL files
        are unitless; units are never guessed)."""
        path = self._scan_file()
        entry = sr.register(path, "slotted_plate",
                            "the owner's scanned slotted plate, 2026-03-02",
                            units="mm")
        self.assertEqual(entry["facets"], 1)
        self.assertEqual(entry["bbox_mm"], [0.0, 0.0, 0.0, 10.0, 5.0, 0.0])
        self.assertEqual(entry["stl_format"], "ascii")
        self.assertEqual(entry["source_filename"], "scan.stl")
        self.assertEqual(entry["size_bytes"], len(_VALID_ASCII_STL))
        self.assertEqual(entry["units"], "mm")
        # without a supplied unit, the key is absent — never invented
        other = self._scan_file("other.stl", _binary_stl(4))
        entry2 = sr.register(other, "slotted_plate",
                             "the owner's second plate, 2026-03-03", name="other")
        self.assertNotIn("units", entry2)
        self.assertEqual(entry2["stl_format"], "binary")
        self.assertEqual(entry2["facets"], 4)

    def test_duplicate_files_are_detected_by_hash(self):
        """The same evidence cannot masquerade as two scans: registering a file
        whose SHA-256 is already registered under another name is refused (and the
        registry stays unchanged) unless force is passed explicitly."""
        first = self._scan_file()
        sr.register(first, "flange", "the owner's scanned flange, 2026-03-01")
        copy = self._scan_file("copy.stl")             # same bytes, new name
        with self.assertRaises(ValueError) as caught:
            sr.register(copy, "flange", "the owner's scanned flange, 2026-03-01",
                        name="copy")
        self.assertIn("already registered as 'scan'", str(caught.exception))
        self.assertEqual(sorted(sr.load_registry()), ["scan"])
        forced = sr.register(copy, "flange",
                             "the owner's scanned flange, 2026-03-01",
                             name="copy", force=True)
        self.assertEqual(forced["sha256"], sr.load_registry()["scan"]["sha256"])

    def test_a_large_binary_stl_registers_with_streamed_metadata(self):
        """A multi-thousand-facet STL parses without loading the whole file into
        memory: the facet count and bounding box come out exact."""
        path = self._scan_file("large.stl", _binary_stl(2000))
        entry = sr.register(path, "multi_body",
                            "an assembly scan of two parts, 2026-03-04")
        self.assertEqual(entry["facets"], 2000)
        self.assertEqual(entry["stl_format"], "binary")
        # x in [0, 50), y in [0, 7): vertices at i%50 and i%50+1 for i < 2000
        self.assertAlmostEqual(entry["bbox_mm"][0], 0.0, places=4)
        self.assertAlmostEqual(entry["bbox_mm"][3], 50.0, places=4)
        self.assertAlmostEqual(entry["bbox_mm"][4], 7.0, places=4)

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
