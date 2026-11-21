"""Entry point: GUI by default, command line with ``--cli``."""
from __future__ import annotations

import sys


def main() -> int:
    args = sys.argv[1:]
    if args and args[0] == "--cli":
        from .cli import main as cli_main
        return cli_main(args[1:])
    if args and args[0] in ("-h", "--help"):
        print("Usage: broadcastchecker [FILES...]          start the GUI\n"
              "       broadcastchecker --cli --help        command-line usage")
        return 0
    from .gui import main as gui_main
    return gui_main(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
