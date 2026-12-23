# SPDX-License-Identifier: Apache-2.0
"""The question Oscar asks before it sends data to a remote AI service (``data_consent`` keeps the answers and enforces
them): which service, and every kind of data that goes there. *Don't allow* is the default, and what closing the window
means. GUI thread only."""

from typing import Any

from PySide import QtCore, QtWidgets

from . import data_consent
from .data_consent import Service


class DataConsentDialog(QtWidgets.QDialog):
    """``exec_()`` is ``Accepted`` only for *Allow*."""

    def __init__(self, service: Service, parent=None):
        super().__init__(parent)
        self.setObjectName("oscarDataConsent")
        update_check = service.kinds == data_consent.UPDATE_KINDS
        self.setWindowTitle("Allow Oscar to send data?")
        layout = QtWidgets.QVBoxLayout(self)
        layout.setSpacing(10)
        title = self._label(f"Allow Oscar to send data to {service.name}?")
        font = title.font()
        font.setBold(True)
        title.setFont(font)
        layout.addWidget(title)
        missing = data_consent.missing(service)
        again = data_consent.asked_before(service) and len(missing) < len(service.kinds)
        if update_check:
            intro = "Oscar asks this server which version of Oscar is the latest. It sends:"
        elif again:
            intro = "You allowed this service before. Oscar now also sends it the data marked “new”. In all, it sends:"
        else:
            intro = "To answer you, Oscar sends this service data from your work, some of it without asking each time:"
        layout.addWidget(self._label(intro))
        kinds = QtWidgets.QWidget()
        grid = QtWidgets.QGridLayout(kinds)
        grid.setContentsMargins(8, 0, 8, 0)
        grid.setVerticalSpacing(4)
        grid.setColumnStretch(1, 1)
        for row, kind in enumerate(service.kinds):
            grid.addWidget(self._label("•"), row, 0, QtCore.Qt.AlignTop)
            grid.addWidget(self._label(("new: " if again and kind in missing else "") + data_consent.KINDS[kind] + "."), row, 1)
        scroll = QtWidgets.QScrollArea()      # a long list still fits a small screen
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        scroll.setWidget(kinds)
        width = 600
        height = grid.heightForWidth(width - 40)
        scroll.setMinimumHeight(min(height, 420))
        scroll.setMaximumHeight(height)
        layout.addWidget(scroll, 1)
        layout.addWidget(self._label(self._closing(service, update_check)))
        bar = QtWidgets.QDialogButtonBox()
        self.allow_btn = bar.addButton("Allow", QtWidgets.QDialogButtonBox.AcceptRole)
        self.allow_btn.setObjectName("oscarDataConsentAllow")
        self.allow_btn.setAutoDefault(False)
        self.deny_btn = bar.addButton("Don't allow", QtWidgets.QDialogButtonBox.RejectRole)
        self.deny_btn.setObjectName("oscarDataConsentDeny")
        self.deny_btn.setDefault(True)
        self.deny_btn.setFocus()
        bar.accepted.connect(self.accept)
        bar.rejected.connect(self.reject)
        layout.addWidget(bar)
        self.resize(width, layout.totalHeightForWidth(width))

    @staticmethod
    def _closing(service: Service, update_check: bool) -> str:
        back = "You can take this back at any time in Oscar's settings (⚙ → Tools & permissions)."
        if update_check:
            return ("Nothing about you or your work is sent. If you allow it, Oscar also checks once a day; ⚙ → Tools & "
                    f"permissions → Updates turns that off. {back}")
        if service.account:
            return ("OriginShape passes your requests on to the AI model that answers them, and handles your data under its "
                    f"Terms and Privacy Policy. {back} To keep everything on this computer, use a local model such as "
                    "Ollama.")
        return (f"The service handles this data under its own terms. {back} To keep everything on this computer, use a "
                "local model such as Ollama.")

    @staticmethod
    def _label(text: str) -> QtWidgets.QLabel:
        label = QtWidgets.QLabel(text)
        label.setTextFormat(QtCore.Qt.PlainText)   # a host name is data, never markup
        label.setWordWrap(True)
        return label


def ask(parent: Any, service: Service | None) -> bool:
    """Whether Oscar may send ``service`` its data: asks the user unless they allowed it before."""
    if data_consent.allowed(service):
        return True
    if service.account and service.kinds == data_consent.ACCOUNT_KINDS and _workspace_on():   # one question, not two
        service = data_consent.account_service(data_consent.WORKSPACE_KINDS)
    if DataConsentDialog(service, parent).exec_() != QtWidgets.QDialog.Accepted:
        return False
    try:
        data_consent.allow(service)
    except OSError as e:
        QtWidgets.QMessageBox.warning(parent, "Oscar", f"Oscar could not save your answer, so nothing is sent: {e}")
        return False
    if service.account and service.kinds != data_consent.UPDATE_KINDS:
        _account_allowed()
    return data_consent.allowed(service)


def ask_profile(parent: Any, profile: Any) -> bool:
    """``ask`` for the service of a profile."""
    return ask(parent, data_consent.service_for(profile))


def ask_account(parent: Any, kinds: tuple[str, ...] = data_consent.ACCOUNT_KINDS) -> bool:
    """``ask`` for OriginShape's server."""
    return ask(parent, data_consent.account_service(kinds))


def _workspace_on() -> bool:
    from . import connect, params

    return params.get_bool(connect.PREF, False)


def _account_allowed() -> None:
    """What waited for the yes to OriginShape: the account, the AI model settings, the workspace."""
    from . import connect_gui, settings_sync
    from .settings_ui import account_hub

    account_hub().refresh(force=True)
    settings_sync.request("allowed")
    connect_gui.setting_changed()


def withdraw(key: str) -> None:
    """Take the yes to a service back. It holds for the next request; the workspace connection ends at once. Raises
    ``OSError``."""
    from . import connect_gui

    data_consent.withdraw(key)
    connect_gui.setting_changed()
