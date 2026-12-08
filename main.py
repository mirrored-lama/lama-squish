"""Thin bootstrap entry point for the AV1 Batch Encoder desktop utility."""

from gui import ui_kit
from gui.main_window import MainWindow


def main() -> None:
    ui_kit.run_app(MainWindow, pt=9, disable_combo_wheel=True)


if __name__ == "__main__":
    main()