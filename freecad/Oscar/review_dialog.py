# SPDX-License-Identifier: Apache-2.0
"""The window of a question with something to read first (``netguard.ask_user`` with ``detailed``): a script before it
runs (``codeguard``), the operations of a mesh repair.

The whole text is on screen as soon as the window opens, wrapped rather than cut at the right edge, in a window that can
be enlarged. ``ReviewDialog`` offers the few ``QMessageBox`` methods ``ask_user`` uses. It is not a QMessageBox,
because Qt may show that one as the system's own alert, which has no room for the text.
"""

import re

from PySide import QtCore, QtGui, QtWidgets

# Characters that a text view draws as nothing, or that reorder the text around them (the bidirectional controls), so a
# line could read differently from what Python runs: every control character except tab and newline, and the Unicode
# format, separator and filler characters.
_UNSEEN = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\xad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f"
                     "\u2028-\u202f\u205f-\u206f\u3000\u3164\ufe00-\ufe0f\ufeff\uffa0\ufff0-\ufffb\U000e0000-\U000e0fff]")


def visible(text: str) -> str:
    """``text`` with every character that cannot be seen written as ``⟨U+202E⟩``. A Windows line end stays one."""
    return _UNSEEN.sub(lambda m: f"\u27e8U+{ord(m.group()):04X}\u27e9", text.replace("\r\n", "\n"))


def has_unseen(text: str) -> bool:
    """Whether ``visible`` changes anything the user should know about."""
    return _UNSEEN.search(text.replace("\r\n", "\n")) is not None


class ReviewDialog(QtWidgets.QDialog):
    def __init__(self, title: str, text: str, detailed: str, informative: str = "", parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self._clicked = None
        self._reject = None
        layout = QtWidgets.QVBoxLayout(self)
        layout.setSpacing(10)
        layout.addWidget(self._label(text))
        if has_unseen(detailed):
            layout.addWidget(self._label("The text below contains characters that can't be seen on screen, written here as "
                                         "\u27e8U+…\u27e9. Be careful: they can hide what a script does."))
        self.view = QtWidgets.QPlainTextEdit()
        self.view.setObjectName("oscarReviewText")
        self.view.setReadOnly(True)
        self.view.setLineWrapMode(QtWidgets.QPlainTextEdit.WidgetWidth)
        self.view.setWordWrapMode(QtGui.QTextOption.WrapAnywhere)   # nothing hides beyond the right edge
        font = QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.FixedFont)
        self.view.setFont(font)
        self.view.setPlainText(visible(detailed))
        self.view.setMinimumSize(520, 260)
        layout.addWidget(self.view, 1)
        if informative:
            layout.addWidget(self._label(informative))
        self._bar = QtWidgets.QDialogButtonBox()
        self._bar.clicked.connect(self._on_clicked)
        layout.addWidget(self._bar)
        self.setSizeGripEnabled(True)
        self.resize(780, 560)

    @staticmethod
    def _label(text: str) -> QtWidgets.QLabel:
        label = QtWidgets.QLabel(text)
        label.setTextFormat(QtCore.Qt.PlainText)   # model-written text is data, never markup
        label.setWordWrap(True)
        return label

    # the part of QMessageBox that ask_user uses ------------------------------------------------------------------------

    def addButton(self, label: str, role) -> QtWidgets.QPushButton:  # noqa: N802 - QMessageBox's name
        """A button with the ``QMessageBox`` ``role``; the first one that declines is also what closing means."""
        declines = role in (QtWidgets.QMessageBox.RejectRole, QtWidgets.QMessageBox.NoRole)
        roles = QtWidgets.QDialogButtonBox
        button = self._bar.addButton(label, roles.RejectRole if declines else roles.AcceptRole)
        button.setAutoDefault(False)
        if declines and self._reject is None:
            self._reject = button
        return button

    def setDefaultButton(self, button) -> None:  # noqa: N802
        button.setDefault(True)
        button.setFocus()

    def defaultButton(self):  # noqa: N802
        return next((b for b in self._bar.buttons() if b.isDefault()), None)

    def buttons(self) -> list:
        return self._bar.buttons()

    def clickedButton(self):  # noqa: N802
        return self._clicked

    def _on_clicked(self, button) -> None:
        self._clicked = button
        self.done(0)

    def reject(self) -> None:
        """Esc or the window's close button: the answer is the button that declines."""
        if self._clicked is None:
            self._clicked = self._reject
        super().reject()
