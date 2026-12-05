"""Common sizing for the plugin's native processing controls."""

from qgis.PyQt.QtWidgets import QAbstractButton, QComboBox, QLineEdit


def prepare_parameter_panel(panel):
    """Keep the ellipsis buttons readable and aligned with their fields."""
    size_ellipsis_buttons(panel)
    panel.showPanel.connect(size_ellipsis_buttons)


def size_ellipsis_buttons(panel):
    for button in panel.findChildren(QAbstractButton):
        if button.text().strip() not in {"…", "..."}:
            continue
        button.setMinimumWidth(max(button.minimumWidth(), 36))
        field_height = max(
            (peer.sizeHint().height() for peer in button.parentWidget().children()
             if isinstance(peer, (QLineEdit, QComboBox))),
            default=0,
        )
        button.setMinimumHeight(max(button.minimumHeight(), field_height))
