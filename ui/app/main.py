from __future__ import annotations

import sys

from PyQt6.QtWidgets import QApplication

from ui.app.bootstrap import create_main_window, show_bootstrap_error


def main() -> int:
    app = QApplication(sys.argv)
    try:
        create_main_window(app)
    except Exception as exc:  # pragma: no cover - GUI bootstrap failure
        show_bootstrap_error(str(exc))
        return 1
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
