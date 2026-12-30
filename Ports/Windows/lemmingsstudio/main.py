"""Application entry point (GUI, self-test, and child-process helper modes)."""
from __future__ import annotations

import os
import sys


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # Child-process helper modes used by the plug-in scanner/editor must run before Qt starts.
    try:
        from .plugins import editor, scanner
        scanner.maybe_run_probe_from_argv([sys.argv[0]] + argv)
        editor.maybe_run_editor_from_argv([sys.argv[0]] + argv)
    except SystemExit:
        raise
    except Exception:
        pass
    if "--self-test" in argv:
        from .selftest import run
        return run(argv)
    if "--version" in argv:
        from . import __version__
        print(__version__)
        return 0
    from .ui.application import run_gui
    files = [a for a in argv if not a.startswith("--")]
    return run_gui(files, reset="--reset-settings" in argv, no_splash="--no-splash" in argv)


if __name__ == "__main__":
    sys.exit(main())
