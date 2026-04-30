from __future__ import annotations

import argparse
import sys

from PyQt6.QtWidgets import QApplication

from ui.app.bootstrap import create_main_window, show_bootstrap_error


def main(argv: list[str] | None = None) -> int:
    argv_list = list(argv) if argv is not None else sys.argv[1:]
    args, qt_args = _parse_args(argv_list)
    app = QApplication([sys.argv[0], *qt_args])
    try:
        create_main_window(app, debug=bool(args.debug))
    except Exception as exc:  # pragma: no cover - GUI bootstrap failure
        show_bootstrap_error(str(exc))
        return 1
    return app.exec()


def _parse_args(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    parser = argparse.ArgumentParser(description="OpenAI Workspace desktop UI")
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Print backend transport request/response debug records to stdout.",
    )
    return parser.parse_known_args(argv)


if __name__ == "__main__":
    raise SystemExit(main())
