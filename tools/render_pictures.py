"""Make the desktop app's pictures in assets/pictures from the website's controller.

Run it after the website's pad.js or scene.js changed: ``python tools/render_pictures.py``.
It needs Chrome or Edge, and serves the website to this PC only while it runs.
"""

from __future__ import annotations

import functools
import http.server
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = next((ROOT / name for name in ("web", "docs/app") if (ROOT / name).is_dir()), ROOT)
OUT = ROOT / "assets" / "pictures"
SIZE = (1072, 300)
ICON_SIZE = (36, 36)
# The page of the app, and the website's name for that view.
VIEWS = {
    "profiles": "home", "sticks-left": "left", "sticks-right": "right", "triggers": "trig",
    "buttons": "btn", "rumble": "rum", "lights": "light", "connection": "conn",
}
# Drawn in a square of 18 by 18.
ICONS = {
    "profiles": '<path d="M4 2.5h10v13l-5-3.5-5 3.5z"/>',
    "sticks": '<circle cx="9" cy="9" r="7"/><circle cx="9" cy="9" r="3"/>',
    "triggers": '<path d="M3 14V8a5 5 0 0 1 5-5h7v5a6 6 0 0 1-6 6z"/>',
    "buttons": '<circle cx="9" cy="4" r="2"/><circle cx="14" cy="9" r="2"/>'
    '<circle cx="9" cy="14" r="2"/><circle cx="4" cy="9" r="2"/>',
    "rumble": '<path d="M6 4v10M12 4v10M3 7v4M15 7v4M9 6v6"/>',
    "lights": '<circle cx="9" cy="9" r="3.2"/><path d="M9 1.5v2M9 14.5v2M1.5 9h2M14.5 9h2M3.7 3.7'
    'l1.4 1.4M12.9 12.9l1.4 1.4M3.7 14.3l1.4-1.4M12.9 5.1l1.4-1.4"/>',
    "connection": '<path d="M9 16V9M6 9V5h6v4a3 3 0 0 1-6 0zM7.5 5V2M10.5 5V2"/>',
    "test": '<path d="M1.5 9h3l2-5 4 10 2-5h4"/>',
    "backups": '<path d="M3 9a6 6 0 1 0 2-4.5M3 2.5v3h3M9 6v3.2l2.2 1.3"/>',
    "settings": '<path d="M2 5h8M14 5h2M2 13h2M8 13h8"/><circle cx="12" cy="5" r="2"/>'
    '<circle cx="6" cy="13" r="2"/>',
    "help": '<circle cx="9" cy="9" r="7"/><path d="M7 7.2a2 2 0 1 1 2.8 1.8c-.6.3-.8.7-.8 1.3'
    'M9 12.6v.1"/>',
}
CONTROLLER_PAGE = """<!doctype html><html data-theme="{theme}"><style>
html,body{{margin:0;height:100%;overflow:hidden}}
#hero{{position:absolute;inset:0;background:linear-gradient({colors})}}
canvas{{display:block;position:absolute;inset:0}}
</style><div id="hero"><canvas id="pad"></canvas></div><script type="module">
import{{createScene}}from'/scene.js';
const scene=createScene(document.getElementById('pad'),()=>[0,0,0,0]);
scene.paint('#1e4dff','#18c8ff');scene.look('{view}');
</script></html>"""
ICON_PAGE = """<!doctype html><body style="margin:0;background:transparent">
<svg viewBox="0 0 18 18" width="36" height="36" style="fill:none;stroke:#fff;stroke-width:1.5;
stroke-linecap:round;stroke-linejoin:round;display:block">{icon}</svg></body>"""
COLORS = {"dark": "#23252a,#17181b", "light": "#f7f7f8,#ebecee"}


def pages() -> dict[str, tuple[str, tuple[int, int]]]:
    """Each picture's name, with the page to take it from and its size."""

    made = {
        f"{theme}-{name}": (
            CONTROLLER_PAGE.format(theme=theme, colors=COLORS[theme], view=view), SIZE,
        )
        for theme in COLORS
        for name, view in VIEWS.items()
    }
    made.update({f"i-{name}": (ICON_PAGE.format(icon=icon), ICON_SIZE) for name, icon in ICONS.items()})
    return made


class _Handler(http.server.SimpleHTTPRequestHandler):
    # Windows can map .js to text/plain, which browsers refuse to run.
    extensions_map = {".js": "text/javascript", "": "application/octet-stream"}
    made = pages()

    def do_GET(self) -> None:
        page = self.made.get(self.path.removeprefix("/picture/"))
        if page is None:
            super().do_GET()
            return
        body = page[0].encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args) -> None:
        pass


def browser() -> str:
    for folder in ("ProgramFiles", "ProgramFiles(x86)", "LocalAppData"):
        for name in (r"Google\Chrome\Application\chrome.exe", r"Microsoft\Edge\Application\msedge.exe"):
            path = Path(os.environ.get(folder, ""), name)
            if path.exists():
                return str(path)
    sys.exit("Chrome or Edge is needed.")


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(_Handler, directory=WEB)
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
        for name, (_page, (width, height)) in pages().items():
            target = OUT / f"{name}.png"
            target.unlink(missing_ok=True)
            subprocess.run(
                [
                    browser(), "--headless=new", "--enable-unsafe-swiftshader",
                    "--force-prefers-reduced-motion", f"--user-data-dir={profile}",
                    "--no-first-run", "--hide-scrollbars", "--force-device-scale-factor=1",
                    "--virtual-time-budget=4000", "--default-background-color=00000000",
                    f"--window-size={width},{height}", f"--screenshot={target}",
                    f"http://127.0.0.1:{server.server_port}/picture/{name}",
                ],
                check=True, capture_output=True, timeout=120,
            )
            print(name, target.stat().st_size)
    server.shutdown()


if __name__ == "__main__":
    main()
