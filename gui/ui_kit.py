"""UI toolkit adapter: uses win7qt when installed, otherwise falls back to plain PySide6."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple, Type


def _get_app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


_THEME_FILE = _get_app_dir() / ".ui_theme.txt"


def get_saved_theme() -> str:
    """Reads persisted theme preference ('win7' or 'dark'); defaults to 'win7'."""
    if _THEME_FILE.exists():
        try:
            val = _THEME_FILE.read_text(encoding="utf-8").strip().lower()
            if val in ("win7", "dark"):
                return val
        except OSError:
            pass
    return "win7"


def set_saved_theme(theme: str) -> None:
    """Persists theme preference ('win7' or 'dark') for the next app launch."""
    if theme not in ("win7", "dark"):
        return
    try:
        _THEME_FILE.write_text(theme, encoding="utf-8")
    except OSError:
        pass


try:
    import win7qt as _win7qt

    WIN7QT_INSTALLED = True
except ImportError:
    _win7qt = None
    WIN7QT_INSTALLED = False

ACTIVE_THEME = "win7" if (WIN7QT_INSTALLED and get_saved_theme() == "win7") else "dark"
HAS_WIN7QT = ACTIVE_THEME == "win7"


if HAS_WIN7QT:
    BaseWindow = _win7qt.Win7Window
    info = _win7qt.info
    warning = _win7qt.warning
    error = _win7qt.error
    confirm = _win7qt.confirm
    ask_text = _win7qt.ask_text
    run_app = _win7qt.run
else:
    from PySide6.QtCore import QEvent, QObject
    from PySide6.QtGui import QFont
    from PySide6.QtWidgets import (
        QApplication,
        QComboBox,
        QInputDialog,
        QMainWindow,
        QMessageBox,
        QScrollArea,
        QWidget,
    )

    class _NoComboWheelFilter(QObject):
        """Blocks accidental mouse-wheel changes on QComboBox in fallback mode."""

        def eventFilter(self, obj, event):
            if event.type() == QEvent.Wheel and isinstance(obj, QComboBox):
                event.ignore()
                return True
            return super().eventFilter(obj, event)

    class BaseWindow(QMainWindow):
        """Plain PySide6 fallback matching the subset of win7qt.Win7Window used by this app."""

        def __init__(
            self,
            title: str = "",
            brand: str = "",
            size: Tuple[int, int] = (800, 600),
            resizable: bool = True,
            scrollable: bool = False,
            aero_glass: bool = True,
        ) -> None:
            super().__init__()
            self.setWindowTitle(title or brand)
            w, h = size
            self.resize(w, h)
            if not resizable:
                self.setFixedSize(w, h)

            self.body = QWidget()
            if scrollable:
                scroll = QScrollArea()
                scroll.setWidgetResizable(True)
                scroll.setWidget(self.body)
                self.setCentralWidget(scroll)
            else:
                self.setCentralWidget(self.body)

            self._status_bar = self.statusBar()

        def add_menu(self, title: str, items: List[Optional[Tuple[str, Callable[[], Any]]]]) -> None:
            menu = self.menuBar().addMenu(title)
            for item in items:
                if item is None:
                    menu.addSeparator()
                else:
                    label, callback = item
                    action = menu.addAction(label)
                    action.triggered.connect(callback)

        def set_status(self, text: str) -> None:
            self._status_bar.showMessage(text)

    def info(parent: Optional[QWidget], title: str, text: str) -> None:
        QMessageBox.information(parent, title, text)

    def warning(parent: Optional[QWidget], title: str, text: str) -> None:
        QMessageBox.warning(parent, title, text)

    def error(parent: Optional[QWidget], title: str, text: str) -> None:
        QMessageBox.critical(parent, title, text)

    def confirm(parent: Optional[QWidget], title: str, text: str) -> bool:
        res = QMessageBox.question(parent, title, text, QMessageBox.Yes | QMessageBox.No)
        return res == QMessageBox.Yes

    def ask_text(
        parent: Optional[QWidget],
        title: str,
        prompt: str,
        default: str = "",
    ) -> Tuple[str, bool]:
        return QInputDialog.getText(parent, title, prompt, text=default)

    def run_app(
        window_cls: Type[QMainWindow],
        pt: int = 9,
        disable_combo_wheel: bool = True,
    ) -> None:
        app = QApplication(sys.argv)
        if sys.platform == "win32":
            app.setFont(QFont("Segoe UI", pt))
        wheel_filter = _NoComboWheelFilter(app) if disable_combo_wheel else None
        if wheel_filter is not None:
            app.installEventFilter(wheel_filter)
        win = window_cls()
        win.show()
        sys.exit(app.exec())