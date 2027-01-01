"""Locate Firefox-family cookie files on Windows, macOS and Linux (native, Flatpak, Snap).

Chromium and Safari keep theirs encrypted; the optional `rookiepy` finds and reads those itself.
"""

import os
import sys
from pathlib import Path

# browser -> profile folders, relative to the base dirs below.
_FIREFOX = {
    "win32": {
        "firefox": ("{roaming}/Mozilla/Firefox/Profiles",),
        "zen": ("{roaming}/zen/Profiles",),
        "librewolf": ("{roaming}/librewolf/Profiles",),
    },
    "darwin": {
        "firefox": ("{appsup}/Firefox/Profiles",),
        "zen": ("{appsup}/zen/Profiles",),
        "librewolf": ("{appsup}/librewolf/Profiles",),
    },
    "linux": {
        "firefox": (
            "{home}/.mozilla/firefox",
            "{home}/.var/app/org.mozilla.firefox/.mozilla/firefox",
            "{home}/snap/firefox/common/.mozilla/firefox",
        ),
        "zen": ("{home}/.zen", "{home}/.var/app/app.zen_browser.zen/.zen"),
        "librewolf": (
            "{home}/.librewolf",
            "{home}/.var/app/io.gitlab.librewolf-community/.librewolf",
        ),
    },
}


def find_cookie_stores(
    home: Path | None = None, platform: str | None = None, env: dict | None = None
) -> list[Path]:
    home = home or Path.home()
    platform = platform or ("linux" if sys.platform.startswith("linux") else sys.platform)
    env = os.environ if env is None else env
    bases = {
        "home": str(home),
        "roaming": env.get("APPDATA") or str(home / "AppData" / "Roaming"),
        "appsup": str(home / "Library" / "Application Support"),
    }
    roots = (Path(p.format(**bases)) for ps in _FIREFOX.get(platform, {}).values() for p in ps)
    return [db for root in roots if root.is_dir() for db in sorted(root.glob("*/cookies.sqlite"))]
