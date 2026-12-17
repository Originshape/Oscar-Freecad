# SPDX-License-Identifier: Apache-2.0
"""The real-scan registry: ingestion, validation and loading for benchmark scans.

The registry contract (accuracy campaign Phase E, extended for issue #54):

- A real scan enters the benchmark ONLY through ``register()``: the file must exist,
  its SHA-256 is computed at registration time (never trusted from the caller), a
  provenance text is MANDATORY (where the scan came from, who scanned it), and its
  family must be one of the documented families below. No invented scans: a scan
  without provenance is refused before it can masquerade as benchmark evidence.
- The file must be a VALID, non-empty STL: the registry itself parses enough of the
  file (pure stdlib — this module runs under plain Python or FreeCAD) to record the
  mesh's facet count, bounding box and format, and refuses files that are not
  parseable STLs or contain zero facets. Registration also records the file size,
  the source filename, and the units WHEN the registrant knows them (STL files are
  unitless — units are never guessed).
- Duplicate CONTENT is detected by hash: registering a file whose SHA-256 already
  exists under another name is refused (the same evidence must not masquerade as
  two scans), as is a duplicate name — both unless ``force``.
- Tests consume registered scans ONLY through ``load()``: the digest is RE-VERIFIED
  against the registry before the path is returned — the file is never copied, moved
  or modified, exactly like the manifest's read-only contract for Base.STL.
- ``REQUIRED_FAMILIES`` documents the eight real-scan families the benchmark still
  needs (the honest gap): each carries the route the engine should select, the
  outcome tier a clean scan of that geometry must EARN (never be given), and the
  acquisition requirements that make the scan usable as evidence.

The registry lives in ``tests/fixtures/scans/registry.json`` beside the manifest. It
is maintained by the owner (or a future campaign) via::

    python tests/support/scan_registry.py register <stl-path> <family> \\
        --name <short-name> --provenance "text: where it came from" [--units mm]

Nothing in this module writes anywhere else, and ``load`` never mutates the source.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import struct
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_REGISTRY_PATH = os.path.normpath(os.path.join(_HERE, "..", "fixtures", "scans",
                                                "registry.json"))

# the one real scan registered at campaign start (see MANIFEST.md — the same file,
# same digest, opened read-only at its source path)
BASE_STL_PATH = (r"C:\Users\amrut\Downloads\base-plate-45.snapshot.1\STL_file"
                 r"\Base.STL")
BASE_STL_SHA256 = ("1d47edc6609a36732daf7a702471f9dff957318085af1db58d66b296d07a"
                   "9cd1")

REQUIRED_FAMILIES = {
    "stepped_shaft": {
        "expected_route": "rotational_revolution",
        "expected_tier": "verified_parametric",
        "why": "the rotational route's parametric staircase (Phase D): each step's "
               "diameter and length must be sheet-bound and perturbation-tested",
        "acquisition": "a stepped shaft or spacer, 2+ coaxial diameters, no keyways; "
                       "scan closed enough that each wall turns >= 300 deg; record "
                       "the nominal step diameters for ground truth",
        "status": "missing",
    },
    "flange": {
        "expected_route": "prismatic_extrusion",
        "expected_tier": "verified_parametric",
        "why": "a plate with a central bore + bolt pattern: the prismatic route's "
               "holes and pattern machinery on real bore walls",
        "acquisition": "a flange or end cover with a machined bolt circle; the bore "
                       "walls must be scanned (not occluded); record the bolt circle "
                       "and bore diameter",
        "status": "missing",
    },
    "housing": {
        "expected_route": "multi_body",
        "expected_tier": "verified_parametric",
        "why": "an open pocket + mounting holes + a boss: the multi-body split and "
               "per-component gates on real geometry",
        "acquisition": "a housing or cover where the boss genuinely fuses with the "
                       "body in the tessellation (the disconnect case); scan the "
                       "pocket floor; record the outer box and bore positions",
        "status": "missing",
    },
    "arched_bracket": {
        "expected_route": None,
        "expected_tier": "refused_or_partial",
        "why": "the documented v1 gap: the arch is unmodelled — the honest outcome "
               "family (a REFUSED or partially-verified record, never a fake)",
        "acquisition": "a bracket with a half-round arch; any scan quality — the "
                       "engine's refusal behaviour is the measurement",
        "status": "missing",
    },
    "slotted_plate": {
        "expected_route": "prismatic_extrusion",
        "expected_tier": "verified_parametric",
        "why": "open slots (not bores): the prismatic route's outline handling on "
               "real slot walls",
        "acquisition": "a slotted plate; slots must be through (visible walls); "
                       "record the slot widths and centres",
        "status": "missing",
    },
    "lofted_transition": {
        "expected_route": "loft_transition",
        "expected_tier": "verified_parametric",
        "why": "the Phase B loft accuracy on a real blend (station placement, the "
               "at-most-one refinement, micro-segment sanitation)",
        "acquisition": "a square-to-round duct transition or similar blend; scan "
                       "density ~1.2-1.5 mm edges (the classification boundary is "
                       "density-sensitive — see SWEEP_ACCURACY_REPORT); record the "
                       "end dimensions",
        "status": "missing",
    },
    "swept_tube": {
        "expected_route": "swept_component",
        "expected_tier": "verified_parametric",
        "why": "the Phase C arc-spine sweep on a real bend (the mesh-extent "
               "endpoints, the chord-sagitta gate)",
        "acquisition": "a gently bent constant-section tube (bend radius >= 10 tube "
                       "radii, turn <= ~20 deg from its mean axis — the v1 station "
                       "frame); scan density fine enough that the bend reads hybrid; "
                       "record the tube diameter and bend radius",
        "status": "missing",
    },
    "multi_body": {
        "expected_route": "multi_body",
        "expected_tier": "verified_parametric",
        "why": "two genuinely separate solids in one scan: the component split, "
               "pN_ namespacing and per-body deviation on real geometry",
        "acquisition": "an assembly of two machined parts with a visible gap "
                       "(>= a few facets wide) between them; record each part's "
                       "nominal dimensions",
        "status": "missing",
    },
    # the family the benchmark ALREADY holds (Base.STL) — documented for symmetry
    "prismatic_plate": {
        "expected_route": "prismatic_extrusion",
        "expected_tier": "verified_parametric",
        "why": "the thin-plate family with 11 bores: the one real scan the campaign "
               "has (see MANIFEST.md)",
        "acquisition": "covered by Base.STL",
        "status": "registered (Base.STL)",
    },
}


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# --- STL metadata (pure stdlib — no FreeCAD, no numpy) -----------------------
#
# Binary STL: 80-byte header, uint32 facet count (little endian), then 50 bytes per
# facet (12 float32: normal + 3 vertices, then uint16 attribute). ASCII STL: text
# with "facet normal"/"outer loop"/"vertex x y z" lines. A file is VALID here when
# it parses to at least one facet with three vertices each; zero facets is an empty
# mesh; a size/count mismatch or unparseable text is not an STL.

_FACET_STRUCT = struct.Struct("<12fH")
_CHUNK_FACETS = 4096


def _meta_invalid(issue):
    return {"stl_format": None, "facets": 0, "bbox_mm": None, "valid": False,
            "issue": issue}


def _binary_meta(fh, count):
    """fh is positioned at the first facet record of a size-consistent binary STL."""
    mins = [float("inf")] * 3
    maxs = [float("-inf")] * 3
    facets = 0
    while True:
        buf = fh.read(_FACET_STRUCT.size * _CHUNK_FACETS)
        if not buf:
            break
        if len(buf) % _FACET_STRUCT.size:
            return _meta_invalid("a truncated facet record at the end of the file")
        for rec in _FACET_STRUCT.iter_unpack(buf):
            v = rec[3:12]
            for i in range(3):
                x, y, z = v[i * 3], v[i * 3 + 1], v[i * 3 + 2]
                if x < mins[0]: mins[0] = x
                if y < mins[1]: mins[1] = y
                if z < mins[2]: mins[2] = z
                if x > maxs[0]: maxs[0] = x
                if y > maxs[1]: maxs[1] = y
                if z > maxs[2]: maxs[2] = z
            facets += 1
    if facets != count:
        return _meta_invalid(f"the header promises {count} facets but the file "
                             f"holds {facets}")
    return {"stl_format": "binary", "facets": facets,
            "bbox_mm": [mins[0], mins[1], mins[2], maxs[0], maxs[1], maxs[2]],
            "valid": True, "issue": None}


def _ascii_meta(path):
    facets = 0
    vertices = 0
    mins = [float("inf")] * 3
    maxs = [float("-inf")] * 3
    saw_solid = False
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            parts = line.split()
            if not parts:
                continue
            key = parts[0].lower()
            if key == "solid":
                saw_solid = True
            elif key == "facet" and len(parts) >= 3 and parts[1].lower() == "normal":
                facets += 1
            elif key == "vertex" and len(parts) == 4:
                try:
                    x, y, z = float(parts[1]), float(parts[2]), float(parts[3])
                except ValueError:
                    return _meta_invalid(f"a vertex line with non-numeric "
                                         f"coordinates: {line.strip()!r}")
                vertices += 1
                if x < mins[0]: mins[0] = x
                if y < mins[1]: mins[1] = y
                if z < mins[2]: mins[2] = z
                if x > maxs[0]: maxs[0] = x
                if y > maxs[1]: maxs[1] = y
                if z > maxs[2]: maxs[2] = z
    if not saw_solid:
        return _meta_invalid("not an STL file: no 'solid' declaration and the size "
                             "does not match the binary STL layout")
    if facets == 0:
        return _meta_invalid("an ASCII STL with zero facets (an empty mesh)")
    if vertices != facets * 3:
        return _meta_invalid(f"{facets} facets but {vertices} vertices (each facet "
                             f"needs exactly 3)")
    return {"stl_format": "ascii", "facets": facets,
            "bbox_mm": [mins[0], mins[1], mins[2], maxs[0], maxs[1], maxs[2]],
            "valid": True, "issue": None}


def stl_metadata(path):
    """Facet count, bounding box (mm-ish — STL is unitless), format and validity,
    parsed from the file itself. Pure stdlib so the registry runs under plain
    Python; large files stream in chunks. ``valid`` is False with the reason in
    ``issue`` for unparseable files and zero-facet (empty) meshes."""
    size = os.path.getsize(path)
    if size == 0:
        return _meta_invalid("the file is empty")
    with open(path, "rb") as fh:
        head = fh.read(84)
        if len(head) == 84:
            count = int.from_bytes(head[80:84], "little")
            if size == 84 + 50 * count:
                if count == 0:
                    return _meta_invalid("a binary STL with zero facets "
                                         "(an empty mesh)")
                return _binary_meta(fh, count)
        # the size does not match the binary layout → ASCII (or not an STL at all)
        return _ascii_meta(path)


# --- the registry -------------------------------------------------------------

def load_registry():
    """The registry dict ({} when the file does not exist yet)."""
    if not os.path.exists(_REGISTRY_PATH):
        return {}
    with open(_REGISTRY_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def _save(registry):
    os.makedirs(os.path.dirname(_REGISTRY_PATH), exist_ok=True)
    with open(_REGISTRY_PATH, "w", encoding="utf-8", newline="") as fh:
        json.dump(registry, fh, indent=2, sort_keys=True)
        fh.write("\n")


def register(path, family, provenance, name=None, force=False, units=None):
    """Validate and register one real scan. Returns the entry.

    Refused (ValueError) before any write when: the file does not exist; the family
    is not documented; the provenance is missing or under 16 characters (an invented
    scan cannot carry a credible provenance); the file is not a valid non-empty STL
    (parsed here, pure stdlib); the name already exists, or the file's SHA-256 is
    already registered under ANOTHER name (duplicate evidence) — the latter two
    unless ``force``. The digest is computed HERE from the file — a caller-supplied
    hash is never trusted. The entry records the mesh's facet count, bounding box,
    format, size, source filename and (only when supplied) units — never guessed:
    STL files are unitless."""
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        raise ValueError(f"no scan file at {path}")
    if family not in REQUIRED_FAMILIES:
        raise ValueError(f"family {family!r} is not documented in REQUIRED_FAMILIES "
                         f"(have: {sorted(REQUIRED_FAMILIES)})")
    if not provenance or len(str(provenance).strip()) < 16:
        raise ValueError("provenance is mandatory (where the scan came from, who "
                         "scanned it — at least 16 characters; invented scans are "
                         "refused)")
    meta = stl_metadata(path)
    if not meta["valid"]:
        raise ValueError(f"the file at {path} is not usable as a scan: "
                         f"{meta['issue']}")
    digest = _sha256(path)
    name = name or os.path.splitext(os.path.basename(path))[0]
    registry = load_registry()
    if not force:
        if name in registry:
            raise ValueError(f"a scan named {name!r} is already registered "
                             f"(pass force=True to replace)")
        for other_name, other in registry.items():
            if other_name != name and other.get("sha256") == digest:
                raise ValueError(f"the file at {path} is already registered as "
                                 f"{other_name!r} (identical SHA-256 "
                                 f"{digest[:16]}...) — the same evidence cannot "
                                 f"count as two scans; register it under its "
                                 f"existing name or pass force=True")
    entry = {
        "name": name,
        "family": family,
        "path": path,
        "source_filename": os.path.basename(path),
        "sha256": digest,
        "size_bytes": os.path.getsize(path),
        "stl_format": meta["stl_format"],
        "facets": meta["facets"],
        "bbox_mm": meta["bbox_mm"],
        "provenance": str(provenance).strip(),
        "expected_route": REQUIRED_FAMILIES[family]["expected_route"],
        "expected_tier": REQUIRED_FAMILIES[family]["expected_tier"],
        "status": "registered",
    }
    if units:
        entry["units"] = str(units).strip()
    registry[name] = entry
    _save(registry)
    return entry


def load(name):
    """The registered scan's path, after RE-VERIFYING its digest. Raises ValueError
    when the name is unknown, the file is gone, or the digest changed (a tampered or
    replaced scan is never silently consumed)."""
    entry = load_registry().get(name)
    if entry is None:
        raise ValueError(f"no registered scan named {name!r} "
                         f"(registered: {sorted(load_registry())})")
    path = entry["path"]
    if not os.path.isfile(path):
        raise ValueError(f"the registered scan {name!r} is missing at {path}")
    digest = _sha256(path)
    if digest != entry["sha256"]:
        raise ValueError(f"the scan {name!r} at {path} no longer matches its "
                         f"registered digest (registered {entry['sha256'][:16]}..., "
                         f"found {digest[:16]}...) — the file changed; re-register it "
                         f"explicitly, never silently")
    return path


def seed_base_stl(force=False):
    """Register the campaign's one real scan (Base.STL) under its measured digest —
    the same file MANIFEST.md documents. Idempotent unless ``force``."""
    registry = load_registry()
    existing = registry.get("base_plate")
    if existing and existing["sha256"] == BASE_STL_SHA256 and not force:
        return existing
    return register(BASE_STL_PATH, "prismatic_plate",
                    "the owner's actual scan of their base plate (supplied for the "
                    "2026-12-07 master implementation brief; the same file the "
                    "manifest documents)",
                    name="base_plate", force=force)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    reg = sub.add_parser("register", help="validate and register one real scan")
    reg.add_argument("path")
    reg.add_argument("family")
    reg.add_argument("--name")
    reg.add_argument("--provenance", required=True)
    reg.add_argument("--units", default=None,
                     help="the scan's units when known (STL files are unitless — "
                          "recorded only when supplied, never guessed)")
    reg.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    entry = register(args.path, args.family, args.provenance,
                     name=args.name, force=args.force, units=args.units)
    print(f"registered {entry['name']} ({entry['family']}) "
          f"sha256={entry['sha256'][:16]}... {entry['facets']} facets "
          f"bbox={entry['bbox_mm']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
