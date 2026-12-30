# SPDX-License-Identifier: Apache-2.0
"""P7 result-based replanning: a refused route is evidence, not the end of the analysis.

The bounded recovery contract under test:
- a PLANNER-level refusal of the engine's own synthesis opens the fallback chain
  (``_RECOVERY_ROUTES``) — each alternative re-plans the SAME survey once, in order,
  and the first plan that validates wins with the whole chain in ``meta['recovery']``;
- a chain that ends in refusal keeps the original note verbatim (existing refusal
  consumers hold) and adds ``recovery_attempts`` with every alternative's reason;
- a §16 user decision (``prefer_class``) and an agent's ``plan_override`` pass through
  untouched — recovery never overrides either;
- refusal classes (hybrid / organic) get NO chain: the finders already probed them in
  the first attempt, and each multi-component split delegates recovery to the
  component's own run (``per_component`` records who recovered it).

The planner refusals are induced with ``unittest.mock`` (a real refusal geometry for
every chain entry does not exist by construction — the chain exists precisely for
measured-evidence edge cases); everything downstream of the refusal — the re-plan, the
graph gate, the build, the deviation rows — is the REAL pipeline. FreeCAD console run.
"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))   # oscar
sys.path.insert(0, os.path.dirname(__file__))                        # tests/support
from support import isolation  # noqa: E402

isolation.isolate_process()   # temp settings / projects / logs / cache BEFORE importing oscar

import FreeCAD as App  # noqa: E402
import MeshPart  # noqa: E402
import Part  # noqa: E402

from freecad.Oscar.recon import reconstruct  # noqa: E402
from support import benchparts  # noqa: E402

V = App.Vector


def _mesh_of(shape, max_edge=1.5):
    return MeshPart.meshFromShape(Shape=shape, MaxLength=max_edge)


class ResultBasedReplanningTest(unittest.TestCase):
    """The recovery loop: mechanics, honesty caps, and the authority boundaries."""

    def _reconstruct(self, mesh, name, **kwargs):
        doc = App.newDocument("recov_" + name)
        self.addCleanup(App.closeDocument, doc.Name)
        obj = doc.addObject("Mesh::Feature", "Mesh")
        obj.Mesh = mesh
        return reconstruct.reconstruct(doc, obj.Mesh, **kwargs), doc

    def test_a_rotational_refusal_recovers_through_the_prismatic_route(self):
        """A rotational scan whose planner refuses (degenerate coaxial intervals) still
        builds: the recovery chain re-plans the SAME survey as prismatic extrusions —
        stacked circle pads — through the real builder, and the result records the whole
        chain: the original refusal, the probe, and who recovered it."""
        mesh = benchparts.scan(benchparts.parts()["stepped_shaft"]["shape"], "clean")
        with mock.patch.object(
                reconstruct, "_plan_rotational",
                return_value=(None, {"reason": "test: coaxial intervals degenerate"})):
            result, doc = self._reconstruct(mesh, "rotational")
        self.assertTrue(result.get("supported"), result.get("note"))
        self.assertTrue(result["build"].get("success"), result["build"].get("error"))
        recovery = (result.get("meta") or {}).get("recovery")
        self.assertIsNotNone(recovery, "a recovered plan must record its recovery chain")
        self.assertEqual(recovery["recovered_by"], "prismatic")
        self.assertIn("coaxial intervals degenerate", recovery["refused_route"])
        self.assertEqual(recovery["attempts"][-1]["requested"], "prismatic")
        selected = (result.get("meta") or {}).get("strategy_selection") or {}
        self.assertEqual(selected.get("selected"), "prismatic_extrusion")
        ops = {f.get("op") for f in result["plan"]["features"]}
        self.assertEqual(ops, {"sketch", "pad"}, "the stepped shaft as stacked circle pads")
        body = doc.getObject(result["build"]["body"])
        self.assertTrue(body.Shape.isValid() and body.Shape.Solids)
        rows = {r.get("id"): r.get("value") for r in (result.get("deviation") or [])}
        self.assertLess(rows.get("scan_to_model.max"), 0.3,
                        "the recovered build is held to the same deviation gate")
        print(f"RECOV rotational->prismatic: s2m max {rows.get('scan_to_model.max')} mm, "
              f"recovered_by {recovery['recovered_by']}")

    def test_b_a_chain_that_ends_in_refusal_keeps_the_note_and_names_every_reason(self):
        """When every alternative also refuses, the refusal is the ORIGINAL one verbatim
        (nothing downstream may mis-read it) plus the structured ``recovery_attempts``
        with each alternative's own reason — the agent sees the whole chain, never just
        the last link."""
        mesh = benchparts.scan(benchparts.parts()["stepped_shaft"]["shape"], "clean")
        refusal = {"reason": "test: coaxial intervals degenerate"}
        with mock.patch.object(reconstruct, "_plan_rotational",
                               return_value=(None, refusal)), \
             mock.patch.object(reconstruct, "_plan_prismatic",
                               return_value=(None, {"reason": "test: no dominant parallel pair"})):
            result, _doc = self._reconstruct(mesh, "chain")
        self.assertFalse(result.get("supported"))
        self.assertIn("coaxial intervals degenerate", result.get("note"),
                      "the original refusal note survives verbatim")
        attempts = result.get("recovery_attempts")
        self.assertEqual(attempts, [{"requested": "prismatic", "outcome": "refused",
                                     "reason": "test: no dominant parallel pair"}])
        print(f"RECOV chain-refused: note kept, attempts {attempts}")

    def test_c_a_user_decision_is_authoritative_and_never_recovered_past(self):
        """A §16 user-confirmed interpretation (``prefer_class``) that still refuses
        stays refused — recovery would silently override the owner's decision. The agent
        gets the honest refusal and may amend the plan itself (P2.4)."""
        mesh = benchparts.scan(benchparts.parts()["stepped_shaft"]["shape"], "clean")
        with mock.patch.object(
                reconstruct, "_plan_rotational",
                return_value=(None, {"reason": "test: coaxial intervals degenerate"})):
            result, _doc = self._reconstruct(mesh, "user_decision", prefer_class="rotational")
        self.assertFalse(result.get("supported"))
        self.assertIsNone(result.get("recovery_attempts"),
                          "a user decision must not be recovered past")
        self.assertIn("coaxial intervals degenerate", result.get("note"))
        print("RECOV user decision: refusal without recovery_attempts")

    def test_d_refusal_classes_get_no_chain_the_finders_already_probed(self):
        """A hybrid scan with no finder evidence refuses WITHOUT recovery attempts: the
        loft and sweep probes ran in the first attempt itself — re-probing them would be
        the same measurement twice, and no other route exists for the class."""
        prof = Part.Wire(Part.makePolygon([V(0, 0, 0), V(0, 20, 0), V(0, 20, 2),
                                           V(0, 0, 2), V(0, 0, 0)]))
        pts = [V(30 * self._sin(t), 0, -30 + 30 * self._cos(t)) for t in (0, 10, 20, 30, 40)]
        sheet = Part.Wire(Part.makePolygon(pts)).makePipeShell([prof], True, True)
        result, _doc = self._reconstruct(_mesh_of(sheet), "curved_sheet")
        self.assertFalse(result.get("supported"))
        self.assertIsNone(result.get("recovery_attempts"),
                          "hybrid classes have no chain: the finders already ran")
        self.assertIn("no automatic route", result.get("note"))
        print(f"RECOV hybrid refusal: {result.get('note')}")

    def test_e_multi_body_components_recover_individually(self):
        """A multi-component scan whose rotational component's planner refuses still
        builds: each component's own run carries its recovery, the merged multi-part
        plan builds both Bodies, and ``per_component`` records who recovered what —
        a component is never dropped, and never silently re-routed without a record."""
        shaft = benchparts.parts()["stepped_shaft"]["shape"].copy()
        shaft.translate(V(60, 0, 0))
        compound = Part.makeCompound([benchparts.parts()["plate"]["shape"], shaft])
        mesh = _mesh_of(compound)
        with mock.patch.object(
                reconstruct, "_plan_rotational",
                return_value=(None, {"reason": "test: coaxial intervals degenerate"})):
            result, doc = self._reconstruct(mesh, "multi")
        self.assertTrue(result.get("supported"), result.get("note"))
        self.assertTrue(result["build"].get("success"), result["build"].get("error"))
        meta = result.get("meta") or {}
        per = meta.get("per_component") or []
        self.assertEqual(len(per), 2, "the plate and the shaft, each its own component")
        recovered = {e.get("component"): e.get("recovered_by") for e in per}
        self.assertEqual(recovered.get(1), "prismatic",
                         "the shaft component's recovery is recorded per component")
        bodies = result["build"].get("bodies") or []
        self.assertEqual(len(bodies), 2)
        for name in bodies:
            body = doc.getObject(name)
            self.assertTrue(body.Shape.isValid() and body.Shape.Solids, name)
        rows = {r.get("id"): r.get("value") for r in (result.get("deviation") or [])}
        print(f"RECOV multi-body: {len(bodies)} bodies, per-component recovery "
              f"{recovered}, s2m max {rows.get('scan_to_model.max')} mm")

    @staticmethod
    def _sin(deg):
        import math

        return math.sin(math.radians(deg))

    @staticmethod
    def _cos(deg):
        import math

        return math.cos(math.radians(deg))


if __name__ == "__main__":
    unittest.main()
