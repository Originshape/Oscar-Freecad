# SPDX-License-Identifier: Apache-2.0
"""GUI start-up of the Oscar addon.

FreeCAD imports ``freecad.Oscar.init_gui`` once in every GUI session that has the addon installed, whether Oscar is
used or not, so this module stays light: it arms the GUI-thread dispatcher and registers the workbench and the
commands. The engine and the tool registry load when the panel opens or the bridge starts. A console session imports
only the package itself.
"""

import os
import sys

import FreeCAD as App
import FreeCADGui as Gui

from . import paths


def _older_copy() -> str:
    """The folder of a second Oscar that this session has already loaded, or "". Oscar up to 0.2 was a top-level
    ``oscar`` package; a leftover copy of it (another folder in Mod) registers the same workbench and commands."""
    file = getattr(sys.modules.get("oscar"), "__file__", None) or ""
    folder = os.path.dirname(os.path.abspath(file)) if file else ""
    return os.path.dirname(folder) if folder and os.path.isfile(os.path.join(folder, "cad", "dispatch.py")) else ""


class OscarWorkbench(Gui.Workbench):
    MenuText = "Oscar"
    ToolTip = "Oscar, the AI copilot for FreeCAD"
    Icon = paths.icon("Oscar.svg")

    def Initialize(self):
        from . import commands

        commands.register_all()
        items = ["Oscar_ShowPanel", "Oscar_Settings", "Oscar_ToggleBridge"]
        self.appendToolbar("Oscar", items)
        # the menu also offers the OriginShape account (sign in, and the account itself)
        self.appendMenu(["Oscar"], items + ["Separator", "Oscar_SignIn", "Oscar_Account", "Oscar_CheckUpdates"])

    def Activated(self):
        from . import panel

        panel.show_panel()

    def Deactivated(self):
        pass

    def ContextMenu(self, recipient):
        pass

    def GetClassName(self):
        return "Gui::PythonWorkbench"


def _autostart() -> None:
    """What the user chose to open with FreeCAD (both off by default)."""
    try:
        from . import params

        if params.get_bool("BridgeAutoStart", False):
            from . import bridge

            bridge.start()
        if params.get_bool("PanelAutoOpen", False):
            from . import panel

            panel.show_panel()
    except Exception as e:  # noqa: BLE001 - never break FreeCAD's start over Oscar
        App.Console.PrintWarning(f"Oscar autostart: {e}\n")


def _register() -> None:
    from PySide import QtCore

    from . import commands
    from .cad import dispatch

    dispatch.init()   # the CAD engine's cross-thread dispatcher belongs to the GUI thread (Qt affinity)
    Gui.addWorkbench(OscarWorkbench())
    # also outside Initialize(), so the panel opens from the Python console or a shortcut before the workbench is used
    commands.register_all()
    QtCore.QTimer.singleShot(0, _autostart)


_other = _older_copy()
if _other:
    App.Console.PrintWarning(f"Oscar: not loaded from {paths.package_dir()}: an older Oscar is already installed at "
                             f"{_other}. Remove one of them.\n")
else:
    _register()
