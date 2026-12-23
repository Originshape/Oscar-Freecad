"""Model export of :mod:`freecad.Oscar.project` (private): the code behind the ``export_model`` tool AND the
auto-export of ``Project.finalize``, so both produce the same files.

One file per part (or one combined file), in STEP / STL / 3MF / BREP, optionally re-oriented for
printing from the project's ``spec.json`` (the kit spec keys ``print_orientation.shell`` /
``print_orientation.lid``; no spec, or no such key, means "as modelled"). Shapes are exported in the
GLOBAL frame (``global_shape``), never the container-local one. All FreeCAD work runs in ONE
GUI-thread task that writes into a private temp directory next to the target; the files are then
moved into place atomically (``os.replace``) with collision-free names from the calling thread.
"""

import hashlib
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from typing import Any, Callable
from . import fsretry as _fsretry

from . import project_gui as gui

FORMATS = ("step", "stl", "3mf", "brep", "svg", "pdf")
EXPORT_TIMEOUT_S = 120.0
AS_MODELED = "as_modeled"
# V-2 re-import equality tolerances: STEP/BREP are exact-BREP formats, so a round-trip
# differs only by float/precision noise. #60 (V-3): an exported STL is re-imported as a
# MESH and judged by SURFACE deviation against the reference solid's own tessellation
# (a tessellation legitimately changes volume by its chord error, so volume equality is
# the wrong test there). Drawing/projection formats (svg, pdf) and 3mf stay skipped by
# design, with the reason recorded.
VERIFY_FORMATS = ("step", "brep", "stl")
VERIFY_VOLUME_TOL = 0.005       # |Δvolume| within 0.5 % of the exported shape
VERIFY_BBOX_MM = 1e-3           # per-axis bbox delta within 1 µm (+ relative slack)
VERIFY_STL_MARGIN_MM = 0.05     # beyond the export's own tessellation tolerance
# The orientations the kit spec accepts per part role (``kit.spec.SHELL_ORIENTATIONS`` / ``LID_ORIENTATIONS``);
# used only when the kit cannot be imported.
_DEFAULT_ORIENTATIONS = {"shell": ("floor_down", AS_MODELED), "lid": ("top_down", AS_MODELED)}


def known_orientations() -> dict[str, tuple[str, ...]]:
    """``{"shell": (...), "lid": (...)}``: the print orientations the kit spec accepts per part role, read from
    ``freecad.Oscar.kit.spec`` through a guarded import (the defaults above when the kit is absent)."""
    try:
        from .kit import spec as kit_spec  # noqa: PLC0415 - lazy by design
    except ModuleNotFoundError as e:
        if e.name not in ("freecad.Oscar.kit", "freecad.Oscar.kit.spec"):
            raise
        return dict(_DEFAULT_ORIENTATIONS)
    shell = tuple(getattr(kit_spec, "SHELL_ORIENTATIONS", ()) or _DEFAULT_ORIENTATIONS["shell"])
    lid = tuple(getattr(kit_spec, "LID_ORIENTATIONS", ()) or _DEFAULT_ORIENTATIONS["lid"])
    return {"shell": shell, "lid": lid}


def plan_orientation(spec: dict | None, role: str, *, enabled: bool = True) -> tuple[str, str]:
    """``(mode, note)``: how a part of ``role`` (``"shell"`` / ``"lid"`` / ``""``) is oriented in the export.

    ``mode`` is ``floor_down`` / ``top_down`` / ``as_modeled``. Only the two kit roles are ever re-oriented, and
    only when ``enabled`` and the spec's ``print_orientation`` names a value the kit knows for that role. A
    value the kit does not know (a hand-edited spec.json) exports AS MODELLED and says so in ``note``;
    a missing spec or key is silently as modelled."""
    if not enabled or role not in ("shell", "lid"):
        return AS_MODELED, ""
    config = (spec or {}).get("print_orientation") if isinstance(spec, dict) else None
    if not isinstance(config, dict) or config.get(role) in (None, ""):
        return AS_MODELED, ""
    value = str(config[role])
    accepted = known_orientations()[role]
    if value not in accepted:
        return AS_MODELED, (f"print_orientation.{role} '{value}' is not one of {', '.join(accepted)}; "
                            f"the {role} was exported as modelled")
    return value, ""


@dataclass
class ExportedFile:
    """One written file. ``rel`` is relative to the project root when the file is inside it, else absolute."""

    path: str
    rel: str
    format: str
    bytes: int
    sha256: str
    label: str
    solids: int
    orientation: str = AS_MODELED   # floor_down | top_down | as_modeled (how the part sits in the file)
    verified: dict | None = None    # V-2/V-3 re-import verdict (STEP/BREP equality; STL mesh deviation)


def verify_reimport(path: str, reference) -> dict:
    """V-2: re-import an exported STEP/BREP and compare volume and bounding box against
    the ``reference`` shape that was written. The sha256 proves the BYTES; this proves
    the GEOMETRY a re-importer reads back is the same part. Returns a verdict dict —
    ``EQUAL`` / ``MISMATCH`` / ``SKIPPED`` (a failed re-import is reported, never
    raised; mesh and drawing formats are skipped by design)."""
    import Part

    try:
        imported = Part.read(path)
        if imported.isNull():
            return {"verdict": "SKIPPED", "note": "the re-import produced a null shape"}
        v0 = float(reference.Volume)
        v1 = float(imported.Volume)
        b0, b1 = reference.BoundBox, imported.BoundBox
        extent = max(b0.XLength, b0.YLength, b0.ZLength, 1e-9)
        deltas = {"x": abs(b1.XLength - b0.XLength), "y": abs(b1.YLength - b0.YLength),
                  "z": abs(b1.ZLength - b0.ZLength)}
        worst_bbox = max(deltas.values())
        bbox_tol = max(VERIFY_BBOX_MM, 1e-6 * extent)
        vol_ok = abs(v1 - v0) <= VERIFY_VOLUME_TOL * max(abs(v0), 1e-9)
        bbox_ok = worst_bbox <= bbox_tol
        out = {"verdict": "EQUAL" if (vol_ok and bbox_ok) else "MISMATCH",
               "volume_exported_mm3": round(v0, 4), "volume_reimported_mm3": round(v1, 4),
               "volume_delta_pct": round(100.0 * (v1 - v0) / max(abs(v0), 1e-9), 4),
               "bbox_max_delta_mm": round(worst_bbox, 6)}
        if not vol_ok:
            out["note"] = "the re-imported volume differs beyond tolerance"
        elif not bbox_ok:
            out["note"] = "the re-imported bounding box differs beyond tolerance"
        return out
    except Exception as e:  # noqa: BLE001 - verification is honesty, never a blocker
        return {"verdict": "SKIPPED", "note": f"re-import failed ({type(e).__name__}: {e})"[:160]}


def _mesh_pair_deviation_mm(a, b, cap=400) -> dict | None:
    """Sampled two-way SURFACE deviation between two meshes (mm) through the
    mesh-deviation system (exact point-to-triangle, both directions, capped
    samples); ``None`` when it cannot be measured. Points are sliced from the API's
    list before any attribute is read, so the per-point cost is paid for the sample
    only."""
    try:
        import numpy as np

        from .recon.deviation import _mesh_tri, _points_to_mesh_exact

        def _pts(mesh):
            points = mesh.Points
            if len(points) > cap:
                points = points[:: (len(points) + cap - 1) // cap]
            return np.array([[p.x, p.y, p.z] for p in points], dtype=float)

        pa, pb = _pts(a), _pts(b)
        if not len(pa) or not len(pb):
            return None
        d1 = _points_to_mesh_exact(pa, b, tri=_mesh_tri(b))   # a's surface -> b
        d2 = _points_to_mesh_exact(pb, a, tri=_mesh_tri(a))   # b's surface -> a
        if d1 is None or d2 is None or not len(d1) or not len(d2):
            return None
        both = np.concatenate([np.asarray(d1, dtype=float), np.asarray(d2, dtype=float)])
        return {"max": round(float(both.max()), 4), "mean": round(float(both.mean()), 4),
                "sample": int(len(both))}
    except Exception:  # noqa: BLE001 - unmeasurable is None, never a raise
        return None


def _isolated_reference(shape):
    """A serialization-round-trip copy of ``shape`` (exact volume/bbox, its own TShape).
    Meshing a shape stores triangulations on the SHARED TShape (FreeCAD's
    ``Shape.copy()`` shares it too) and measurably perturbs the ORIGINAL's later
    bounding-box queries — the base-plate reconstruction's Y collapsed 19.76 -> 12.0 mm
    after an STL export, and every LATER verification of that shape in the same export
    set would falsely MISMATCH. Verification therefore reads an ISOLATED copy taken
    before any format ran. Returns ``shape`` itself when the round trip fails."""
    import Part
    import tempfile

    fd, path = tempfile.mkstemp(suffix=".brep")
    os.close(fd)
    try:
        shape.exportBrep(path)
        back = Part.read(path)
        return back if back is not None and not back.isNull() else shape
    except Exception:  # noqa: BLE001 - isolation is best-effort, never a blocker
        return shape
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def verify_stl_reimport(path: str, reference, tolerance: float) -> dict:
    """V-3 (#60): re-import an exported STL as a MESH and measure its surface
    deviation against the reference solid's own tessellation — the mesh-deviation
    system (exact point-to-triangle, both directions, sampled), not volume equality
    (a tessellation legitimately changes volume by its chord error). ``EQUAL`` when
    the deviation stays within the export's tessellation tolerance plus margin;
    ``MISMATCH`` beyond; ``SKIPPED`` when either side cannot be measured — reported,
    never raised."""
    try:
        import Mesh
        import MeshPart

        imported = Mesh.Mesh(path)
        if int(imported.CountFacets or 0) == 0:
            return {"verdict": "SKIPPED", "note": "the re-imported mesh has no facets"}
        # the reference is meshed on an ISOLATED round-trip copy: BRepMesh stores its
        # triangulation on the SHARED TShape (FreeCAD's Shape.copy() shares it too), and
        # meshing a shape with B-spline faces measurably perturbs the original's later
        # bounding-box queries — the base-plate reconstruction's Y collapsed 19.76 ->
        # 12.0 mm, and every later verification of that shape would falsely MISMATCH.
        ref_shape = _isolated_reference(reference)
        ref_mesh = MeshPart.meshFromShape(Shape=ref_shape,
                                          LinearDeflection=float(tolerance),
                                          AngularDeflection=0.5236, Relative=False)
        if int(ref_mesh.CountFacets or 0) == 0:
            return {"verdict": "SKIPPED", "note": "the reference shape produced no tessellation"}
        dev = _mesh_pair_deviation_mm(imported, ref_mesh)
        if dev is None:
            return {"verdict": "SKIPPED", "note": "the mesh deviation could not be measured"}
        limit = float(tolerance) + VERIFY_STL_MARGIN_MM
        out = {"verdict": "EQUAL" if dev["max"] <= limit else "MISMATCH",
               "deviation_max_mm": dev["max"], "deviation_mean_mm": dev["mean"],
               "tolerance_mm": round(limit, 4), "sample": dev["sample"],
               "facets_reimported": int(imported.CountFacets),
               "facets_reference": int(ref_mesh.CountFacets)}
        if out["verdict"] == "MISMATCH":
            out["note"] = ("the re-imported surface deviates beyond the tessellation "
                           "tolerance plus margin")
        return out
    except Exception as e:  # noqa: BLE001 - verification is honesty, never a blocker
        return {"verdict": "SKIPPED", "note": f"re-import failed ({type(e).__name__}: {e})"[:160]}


def verify_delivered(path: str, *, expected_sha256: str = "", reference=None,
                     tolerance: float = 0.05) -> dict:
    """V-4 (#60): verify an ALREADY-DELIVERED export from disk — the file the user
    actually has, not the temp file that was written. Re-reads the bytes, re-hashes
    them against ``expected_sha256`` (a modified or replaced file is DETECTED, which
    is what the artifact-staleness check consumes), then re-imports and compares the
    geometry (STEP/BREP volume+bbox; STL mesh deviation) when a ``reference`` shape
    is supplied. A missing file is a MISMATCH with the reason. Never raises."""
    import hashlib

    out: dict = {"path": path, "exists": os.path.isfile(path)}
    if not out["exists"]:
        return {**out, "verdict": "MISMATCH", "note": "the delivered file is gone"}
    try:
        with open(path, "rb") as fh:
            digest = hashlib.sha256(fh.read()).hexdigest()
    except OSError as e:
        return {**out, "verdict": "MISMATCH", "note": f"the file cannot be re-read ({e})"[:160]}
    out["sha256"] = digest
    if expected_sha256 and digest != expected_sha256:
        return {**out, "verdict": "MISMATCH",
                "note": f"the file changed after delivery (expected {expected_sha256[:12]}, "
                        f"found {digest[:12]})"}
    fmt = os.path.splitext(str(path))[1].lstrip(".").lower()
    if reference is None:
        if expected_sha256:
            # the recorded digest proves the BYTES: the delivered file is exactly what was
            # delivered — a geometry re-comparison needs a reference, the hash does not
            return {**out, "verdict": "EQUAL",
                    "note": f".{fmt} hash matches the recorded delivery digest"}
        note = (f".{fmt} has no geometry verification by design" if fmt not in VERIFY_FORMATS
                else "no reference shape supplied for the geometry comparison")
        return {**out, "verdict": "SKIPPED", "note": note}
    if fmt == "stl":
        geometry = verify_stl_reimport(path, reference, tolerance)
    elif fmt in ("step", "brep"):
        geometry = verify_reimport(path, reference)
    else:
        geometry = {"verdict": "SKIPPED",
                    "note": f".{fmt} has no geometry verification by design"}
    return {**out, "geometry": {k: v for k, v in geometry.items() if k != "verdict"},
            "verdict": geometry.get("verdict", "SKIPPED")}


def delivery_report(result) -> dict:
    """#60: the delivery report of one ``ExportResult`` — every created file with its
    status (``verified`` / ``failed`` / ``skipped`` + the reason), the counts, and the
    final delivery status: ``DELIVERED`` when every created file that has a
    verification passed; ``PARTIAL`` when some failed or were skipped with a reason
    worth reading; ``FAILED`` when nothing was created or every created file failed.
    A format without geometry verification by design counts as skipped with the
    reason — never as a pass."""
    rows = []
    passed = failed = skipped = 0
    for f in result.files:
        verdict = ((f.verified or {}).get("verdict")) if hasattr(f, "verified") else None
        if verdict == "EQUAL":
            status, reason = "verified", ""
            passed += 1
        elif verdict == "MISMATCH":
            status, reason = "failed", str((f.verified or {}).get("note") or "re-import MISMATCH")
            failed += 1
        else:
            status = "skipped"
            reason = str((f.verified or {}).get("note")
                         or f".{f.format} has no geometry verification by design")
            skipped += 1
        rows.append({"file": f.rel, "format": f.format, "status": status, "reason": reason,
                     "sha256": f.sha256, "bytes": f.bytes})
    if not rows:
        status = "FAILED"
    elif failed == 0 and skipped == 0:
        status = "DELIVERED"
    elif failed == len(rows):
        status = "FAILED"
    else:
        status = "PARTIAL"
    return {"status": status, "files_created": len(rows), "verified": passed,
            "failed": failed, "skipped": skipped,
            "write_errors": list(result.errors or []),
            "files": rows}


@dataclass
class ExportResult:
    """What ``export_tips`` produced: the document name, the files written, one text per file that failed and
    ``notes`` (things the user should know that are not failures, e.g. an unknown print orientation)."""

    doc: str = ""
    files: list[ExportedFile] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    delivery: dict | None = None    # #60: the delivery report (see delivery_report)


def safe_stem(text: str, fallback: str = "export") -> str:
    """A file-name stem: ``[A-Za-z0-9._-]`` only, never empty, never starting with a dot."""
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", str(text or "")).strip("-.")
    return stem[:80] or fallback


def unique_path(directory: str, stem: str, ext: str, taken: Any = ()) -> str:
    """``<directory>/<stem>.<ext>``, or ``<stem>-2.<ext>``, ``-3`` ... on a clash with an existing file or a
    path in ``taken``. ``ext`` has no leading dot."""
    ext = ext.lstrip(".").lower()
    candidate = os.path.join(directory, f"{stem}.{ext}")
    n = 1
    while os.path.exists(candidate) or candidate in taken:
        n += 1
        candidate = os.path.join(directory, f"{stem}-{n}.{ext}")
    return candidate


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _role_of(obj) -> str:
    role = str(getattr(obj, "OscarRole", "") or "").lower()
    if role in ("shell", "lid"):
        return role
    label = str(getattr(obj, "Label", "") or "").lower()
    return label if label in ("shell", "lid") else ""


def _orient(shape, mode: str):
    """The shape re-oriented for printing: ``top_down`` flips it 180 degrees about X through its centre (a lid:
    plate on the bed, skirt up), ``floor_down`` keeps the modelled pose (a shell: floor on the bed); either way
    the part is then dropped onto z = 0. ``as_modeled`` leaves the shape untouched."""
    import FreeCAD as App

    if mode not in ("floor_down", "top_down"):
        return shape
    out = shape.copy()
    if mode == "top_down":
        centre = out.BoundBox.Center
        out.rotate(App.Vector(centre.x, centre.y, centre.z), App.Vector(1, 0, 0), 180)
    out.translate(App.Vector(0, 0, -out.BoundBox.ZMin))
    return out


def _write_drawing(shape, fmt: str, path: str) -> None:
    """A TechDraw A4 landscape page with one top view of ``shape``, exported as SVG or PDF
    (M9). Needs the GUI module — console sessions get the honest refusal instead of a fake
    file. The template is copied to a temp file first: TechDraw's C++ reader rejects paths
    under ``Program Files`` on some builds (probed on FreeCAD 1.1.4, 2026-11-14)."""
    import shutil
    import tempfile

    import FreeCAD as App

    try:
        import TechDrawGui
    except ImportError:
        raise RuntimeError("drawing export needs the FreeCAD GUI (TechDrawGui) — run it from "
                           "FreeCAD, not a headless session") from None
    src = os.path.join(App.getHomePath(), "data", "Mod", "TechDraw", "Templates",
                       "Default_Template_A4_Landscape.svg")
    if not os.path.isfile(src):
        raise RuntimeError(f"the TechDraw A4 template is missing at {src}")
    doc = App.newDocument("OscarDrawing")
    try:
        part = doc.addObject("Part::Feature", "Part")
        part.Shape = shape
        page = doc.addObject("TechDraw::DrawPage", "Page")
        template = doc.addObject("TechDraw::DrawSVGTemplate", "Template")
        handle, copied = tempfile.mkstemp(suffix=".svg")
        os.close(handle)
        shutil.copyfile(src, copied)
        template.Template = copied
        page.Template = template
        view = doc.addObject("TechDraw::DrawViewPart", "View")
        view.Source = [part]
        view.Direction = App.Vector(0, 0, 1)
        page.addView(view)
        doc.recompute()
        if fmt == "pdf":
            TechDrawGui.exportPageAsPdf(page, path)
        else:
            TechDrawGui.exportPageAsSvg(page, path)
        try:
            os.remove(copied)
        except OSError:
            pass
    finally:
        App.closeDocument(doc.Name)
    if not os.path.isfile(path) or os.path.getsize(path) == 0:
        raise RuntimeError(f"the {fmt} drawing writer produced no file")


def _write_one(shape, fmt: str, path: str, tolerance: float) -> None:
    """Write ``shape`` as ``fmt`` to ``path`` (the extension of ``path`` is the format). Raises on failure."""
    if fmt == "step":
        shape.exportStep(path)
    elif fmt == "brep":
        shape.exportBrep(path)
    elif fmt in ("svg", "pdf"):
        _write_drawing(shape, fmt, path)
    else:
        try:
            import MeshPart

            mesh = MeshPart.meshFromShape(Shape=shape, LinearDeflection=tolerance, AngularDeflection=0.5236,
                                          Relative=False)
            mesh.write(path)
        except ImportError:
            if fmt != "stl":
                raise
            shape.exportStl(path)
    if not os.path.isfile(path) or os.path.getsize(path) == 0:
        raise RuntimeError(f"the {fmt} writer produced no file")


def export_tips(project, doc_name: str, *, objects: list[str] | None = None,
                formats: tuple[str, ...] | list[str] = ("step", "stl"), per_part: bool = True,
                print_orientation: bool = True, stl_tolerance: float = 0.05, directory: str | None = None,
                verify: bool = True, should_stop: Callable[[], bool] | None = None) -> ExportResult:
    """Export ``doc_name``'s model to files (any thread; the FreeCAD work is one GUI-thread task).

    ``objects`` names the objects to export (each must hold a solid); the default is every visible solid TIP
    (``project_gui.visible_tips``: boolean results and Bodies, not their inputs, never the hidden ``Ref_*``
    reference). ``per_part=False`` writes ONE file with all of them. The files go to ``directory`` when
    given, else to the project's ``exports/`` folder (``project`` is required then); names are
    ``<spec name or document>-<part label>.<format>`` with a ``-2``, ``-3`` suffix on a clash, written
    atomically. ``print_orientation`` applies the spec's ``print_orientation.shell|lid`` (``plan_orientation``);
    it is NOT applied to a combined file (``per_part=False``): the parts would land on top of each other, so the
    combined file keeps the assembled pose and ``ExportResult.notes`` says so. After a successful export into the
    project's own ``exports/`` folder ``project.mark_exported()`` records which model state the files show.

    Failures of single files land in ``ExportResult.errors`` (the other files are still written); a problem
    with the arguments or the document raises ``ProjectError``.
    """
    from .project import ProjectError

    wanted = [str(f).lower().lstrip(".") for f in (formats or ())] or ["step", "stl"]
    unknown = [f for f in wanted if f not in FORMATS]
    if unknown:
        raise ProjectError(f"export: unknown format(s) {', '.join(repr(f) for f in unknown)}; "
                           f"accepted: {', '.join(FORMATS)}.")
    wanted = list(dict.fromkeys(wanted))
    try:
        tolerance = float(stl_tolerance)
    except (TypeError, ValueError):
        raise ProjectError("export: 'stl_tolerance' must be a number (mm); use 0.05.") from None
    if not 0.001 <= tolerance <= 5.0:
        raise ProjectError(f"export: 'stl_tolerance' {tolerance:g} is outside 0.001..5 mm; use 0.05.")
    if not directory and project is None:
        raise ProjectError("export: no project is bound to this chat; pass 'directory' (an absolute folder).")
    if directory:
        if not os.path.isabs(directory):
            raise ProjectError(f"export: 'directory' must be an absolute path, got '{directory}'.")
        target = directory
    else:
        project.ensure_dir()
        target = project.path("exports")
    os.makedirs(target, exist_ok=True)
    spec = project.read_spec() if project is not None else None
    use_orientation = bool(print_orientation) and bool(per_part)
    notes: list[str] = []
    if print_orientation and not per_part and isinstance((spec or {}).get("print_orientation"), dict):
        notes.append("print orientation is not applied to a combined file (per_part=false): the parts stay in "
                     "the assembled pose")
    base = safe_stem((spec or {}).get("name") or doc_name, "model").lower()
    work = tempfile.mkdtemp(prefix=".oscar-export-", dir=target)

    def task() -> dict:
        doc = gui.resolve_doc(doc_name)
        if doc is None:
            return {"error": f"document '{doc_name}' is not open"}
        if objects:
            chosen, missing = [], []
            for name in objects:
                obj = doc.getObject(name)
                if obj is None:
                    missing.append(name)
                elif gui._solid_count(obj) == 0:
                    return {"error": f"object '{name}' has no solid to export"}
                else:
                    chosen.append(obj)
            if missing:
                have = ", ".join(o.Name for o in gui.visible_tips(doc)) or "none"
                return {"error": f"no such object(s) {', '.join(repr(m) for m in missing)} in '{doc.Name}'; "
                                 f"exportable parts: {have}"}
        else:
            chosen = gui.visible_tips(doc)
        if not chosen:
            return {"error": f"'{doc.Name}' has no visible solid part to export; build the model first"}
        import Part

        parts = []
        task_notes: list[str] = []
        for obj in chosen:
            mode, note = plan_orientation(spec, _role_of(obj), enabled=use_orientation)
            if note and note not in task_notes:
                task_notes.append(note)
            parts.append((str(getattr(obj, "Label", obj.Name) or obj.Name), _orient(gui.global_shape(obj), mode),
                          gui._solid_count(obj), mode))
        groups = parts if per_part else [("model", Part.makeCompound([p[1] for p in parts]),
                                          sum(p[2] for p in parts), AS_MODELED)]
        produced, errors = [], []
        for index, (label, shape, solids, mode) in enumerate(groups):
            iso = _isolated_reference(shape)   # #60: verifications read a shape no
            # export in this set has meshed (see the helper) — the STL writer meshes
            # `shape` itself, which perturbs its later bbox queries
            for fmt in wanted:
                tmp = os.path.join(work, f"{index:02d}-{safe_stem(label, 'part')}.{fmt}")
                try:
                    _write_one(shape, fmt, tmp, tolerance)
                    item = {"label": label, "format": fmt, "tmp": tmp, "solids": solids,
                            "orientation": mode}
                    if fmt in VERIFY_FORMATS and verify:
                        # V-2: STEP/BREP are re-imported and compared by exact volume +
                        # bbox equality against the shape that was written. V-3 (#60):
                        # an STL is re-imported as a MESH and judged by SURFACE
                        # deviation against the reference's own tessellation. Both
                        # compare against the ISOLATED copy, never the just-meshed one.
                        item["verified"] = (verify_stl_reimport(tmp, iso, tolerance)
                                            if fmt == "stl" else verify_reimport(tmp, iso))
                    produced.append(item)
                except Exception as e:  # noqa: BLE001 - one bad format must not lose the others
                    errors.append(f"{label}.{fmt}: {type(e).__name__}: {e}")
        return {"doc": doc.Name, "produced": produced, "errors": errors, "notes": task_notes}

    result = ExportResult()
    try:
        data, error = gui.gui_call(task, EXPORT_TIMEOUT_S, "project_export", should_stop)
        if error:
            raise ProjectError(f"export: {error}")
        if data.get("error"):
            raise ProjectError(f"export: {data['error']}.")
        result.doc = data.get("doc", doc_name)
        result.errors = list(data.get("errors") or [])
        result.notes = [*notes, *(data.get("notes") or [])]
        taken: set[str] = set()
        for item in data["produced"]:
            stem = f"{base}-{safe_stem(item['label'], 'part').lower()}" if per_part else base
            if project is not None and not directory:
                final = project.export_path(stem, item["format"])
            else:
                final = unique_path(target, stem, item["format"], taken)
            taken.add(final)
            try:
                _fsretry.replace(item["tmp"], final)
                size = os.path.getsize(final)
                digest = _sha256(final)
            except OSError as e:
                result.errors.append(f"{os.path.basename(final)}: {e}")
                continue
            rel = project.rel(final) if project is not None and _inside(project.root, final) else final
            result.files.append(ExportedFile(final, rel, item["format"], size, digest, item["label"], item["solids"],
                                             item.get("orientation", AS_MODELED),
                                             item.get("verified")))
            verdict = (item.get("verified") or {}).get("verdict")
            if verdict == "MISMATCH":
                result.notes.append(f"{os.path.basename(final)}: re-import MISMATCH "
                                    "(volume/bbox differ beyond tolerance — see "
                                    "verified fields)")
            elif verdict == "SKIPPED":
                result.notes.append(f"{os.path.basename(final)}: re-import check skipped "
                                    f"({(item.get('verified') or {}).get('note', '')})")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if result.files and project is not None and not directory:
        mark = getattr(project, "mark_exported", None)
        if mark is not None:
            mark()
    result.delivery = delivery_report(result)   # #60: the set's delivery report
    record = getattr(project, "record_delivery", None) if project is not None else None
    if callable(record):                          # ... persisted for later re-verification
        try:
            record(result.delivery)
        except Exception:  # noqa: BLE001 - the report is never a blocker
            pass
    return result


def _inside(root: str, path: str) -> bool:
    try:
        return os.path.commonpath([os.path.abspath(root), os.path.abspath(path)]) == os.path.abspath(root)
    except ValueError:
        return False
