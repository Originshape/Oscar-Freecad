# SPDX-License-Identifier: Apache-2.0
"""``UNDO_OFF``: what ``Document.UndoMode`` reads when undo is off, as in a new freecadcmd document. FreeCAD 1.1 says 0;
FreeCAD 26.3 always keeps an undo stack, so it says 1 whatever was set."""

import FreeCAD

UNDO_OFF = 0 if int(FreeCAD.Version()[0]) < 26 else 1
