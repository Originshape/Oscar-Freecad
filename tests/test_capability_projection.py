"""Live capability projection tests (FreeCAD console runtime).

The capability-projection class comes from the owner's ``test_plan_graph.py``
source file; the plan-graph and strategy classes from that same file exercise
the plan stack and ride the reconstruction-accuracy branch instead. This class
needs ``tools.capability_registry()`` from the tool-surface closure this branch
carries."""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from support import isolation  # noqa: E402

isolation.isolate_process()

import FreeCAD  # noqa: E402,F401

from freecad.Oscar import tools  # noqa: E402
from freecad.Oscar.plan import schema  # noqa: E402


class CapabilityProjectionTest(unittest.TestCase):
    def test_projection_covers_actual_tool_and_native_operation_registries(self):
        catalog = tools.capability_registry()
        self.assertEqual([row["id"] for row in catalog["tools"]],
                         [entry.name for entry in tools.get_tools()])
        self.assertEqual({row["id"] for row in catalog["native_operations"]},
                         {f"feature.{name}" for name in schema.OPS})
        fields = {"purpose", "input_schema", "output_schema", "geometry_support",
                  "preconditions", "dependencies", "side_effects", "thread_requirements",
                  "maturity", "failure_modes", "alternatives", "validation", "runtime_cost",
                  "memory_cost", "confidence_requirements"}
        for row in catalog["tools"] + catalog["native_operations"]:
            self.assertTrue(fields <= row.keys(), row["id"])
            self.assertIn(row["maturity"], {
                "AVAILABLE_AND_TESTED", "AVAILABLE_BUT_LIMITED", "IMPLEMENTED_BUT_UNVERIFIED",
                "UNAVAILABLE", "UNSUPPORTED_IN_RUNTIME"})
        # the catalog reports the runtime's actual version — CI runners carry 1.1.3
        # while the owner's machine carries 1.1.4; the pin is the runtime, not a literal
        self.assertEqual(catalog["freecad_version"],
                         ".".join(str(part) for part in FreeCAD.Version()[:3]))


if __name__ == "__main__":
    unittest.main()
