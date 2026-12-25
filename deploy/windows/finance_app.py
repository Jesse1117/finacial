"""Entry point for the windowless Windows executable."""

import os
import sys
import threading
import traceback
from pathlib import Path


def run_tray(app_dir: Path) -> None:
    from PIL import Image, ImageDraw
    from pystray import Icon, Menu, MenuItem

    from server import configured_server

    image = Image.new("RGBA", (64, 64))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((1, 1, 62, 62), radius=13, fill="#12304A")
    draw.line([(13, 45), (25, 32), (35, 38), (50, 18)], fill="#7EF0C9", width=6, joint="curve")

    with configured_server() as httpd:
        host, port = httpd.server_address[:2]
        url = f"http://{host}:{port}/"
        icon = Icon(
            "FinanceNAV", image, "净值平台",
            Menu(
                MenuItem("打开净值平台", lambda: os.startfile(url), default=True),
                MenuItem("查看运行日志", lambda: os.startfile(app_dir / "server.stdout.log")),
                MenuItem("查看错误日志", lambda: os.startfile(app_dir / "server.stderr.log")),
                MenuItem("退出净值平台", lambda icon: icon.stop()),
            ),
        )
        worker = threading.Thread(target=httpd.serve_forever, name="finance-http")
        worker.start()
        try:
            icon.run()
        finally:
            httpd.shutdown()
            worker.join()


def run() -> None:
    app_dir = Path(sys.executable).resolve().parent
    with (
        (app_dir / "server.stdout.log").open("a", encoding="utf-8", errors="backslashreplace", buffering=1) as stdout,
        (app_dir / "server.stderr.log").open("a", encoding="utf-8", errors="backslashreplace", buffering=1) as stderr,
    ):
        sys.stdout, sys.stderr = stdout, stderr
        try:
            run_tray(app_dir)
        except Exception:
            traceback.print_exc()
            raise SystemExit(1)
        finally:
            sys.stdout, sys.stderr = sys.__stdout__, sys.__stderr__


if __name__ == "__main__":
    run()
