"""Entry point: GUI by default, command line with ``--cli``, watch-folder service with ``--server``."""
from __future__ import annotations

import argparse
import os
import sys


def _server(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="broadcastchecker --server",
                                description="Watch folders and check new files; web interface for results.")
    p.add_argument("--config", default=os.environ.get("BFC_CONFIG_DIR", "config"),
                   help="configuration folder (config.json, profiles.json); env BFC_CONFIG_DIR")
    p.add_argument("--data", default=os.environ.get("BFC_DATA_DIR", "data"),
                   help="data folder (state database, reports, loudness curves); env BFC_DATA_DIR")
    p.add_argument("--host", default=os.environ.get("BFC_HOST", "0.0.0.0"), help="listen address; env BFC_HOST")
    p.add_argument("--port", type=int, default=int(os.environ.get("BFC_PORT", "8080")), help="port; env BFC_PORT")
    a = p.parse_args(argv)
    from .server.web import serve
    return serve(a.config, a.data, a.host, a.port)


def main() -> int:
    args = sys.argv[1:]
    if args and args[0] == "--cli":
        from .cli import main as cli_main
        return cli_main(args[1:])
    if args and args[0] == "--server":
        return _server(args[1:])
    if args and args[0] in ("-h", "--help"):
        print("Usage: broadcastchecker [FILES...]          start the GUI\n"
              "       broadcastchecker --cli --help        command-line usage\n"
              "       broadcastchecker --server --help     watch-folder service with web interface")
        return 0
    from .gui import main as gui_main
    return gui_main(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
