#!/usr/bin/env python3
"""Ubuntu top-bar quota indicator for Antigravity, Codex and OpenCode Go."""

from __future__ import annotations

import argparse
import ctypes
import fcntl
import json
import math
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import warnings
from datetime import datetime
from pathlib import Path

import cairo

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Gio", "2.0")
from gi.repository import GdkPixbuf, Gio, GLib, Gtk

import ai_quotas

warnings.filterwarnings("ignore", message="Gtk.ImageMenuItem.set_image is deprecated")
warnings.filterwarnings("ignore", message="Gtk.ImageMenuItem.set_always_show_image is deprecated")

INDICATOR_ID = b"ai-agent-quotas"
ICON_NORMAL = "utilities-system-monitor"
ICON_WARNING = "dialog-warning"
ICON_ERROR = "dialog-error"
DASHBOARDS = {
    "antigravity": ("Antigravity", "https://antigravity.google/"),
    "codex": ("Codex Usage", "https://chatgpt.com/codex/settings/usage"),
    "opencode": ("OpenCode Go Console", "https://opencode.ai/console/go"),
}
PROVIDER_ICONS = {
    "antigravity": "applications-science",
    "codex": "utilities-terminal",
    "opencode": "applications-development",
}


def log(message: str) -> None:
    print(f"[ai-quotas] {message}", file=sys.stderr, flush=True)


def load_indicator_library():
    for name in (
        "libayatana-appindicator3.so.1",
        "libayatana-appindicator3.so",
        "libappindicator3.so.1",
    ):
        try:
            library = ctypes.CDLL(name)
        except OSError:
            continue
        library.app_indicator_new.argtypes = [
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_int,
        ]
        library.app_indicator_new.restype = ctypes.c_void_p
        library.app_indicator_set_menu.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        library.app_indicator_set_status.argtypes = [ctypes.c_void_p, ctypes.c_int]
        library.app_indicator_set_icon_full.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_char_p,
        ]
        if hasattr(library, "app_indicator_set_title"):
            library.app_indicator_set_title.argtypes = [
                ctypes.c_void_p,
                ctypes.c_char_p,
            ]
        if hasattr(library, "app_indicator_set_label"):
            library.app_indicator_set_label.argtypes = [
                ctypes.c_void_p,
                ctypes.c_char_p,
                ctypes.c_char_p,
            ]
        return library
    return None


def acquire_lock():
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    path = Path(runtime_dir) / f"ai-agent-quotas-{os.getuid()}.lock"
    handle = open(path, "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    handle.write(str(os.getpid()))
    handle.flush()
    return handle


def color_to_rgb(color: str) -> tuple[float, float, float]:
    text = color.lstrip("#")
    if len(text) != 6:
        return (0.55, 0.55, 0.55)
    return (
        int(text[0:2], 16) / 255.0,
        int(text[2:4], 16) / 255.0,
        int(text[4:6], 16) / 255.0,
    )


def dot_pixbuf(color: str, size: int = 16) -> GdkPixbuf.Pixbuf:
    red, green, blue = color_to_rgb(color)
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, size, size)
    context = cairo.Context(surface)
    context.set_source_rgba(red, green, blue, 1.0)
    context.arc(size / 2.0, size / 2.0, size / 2.0 - 1.0, 0.0, 2.0 * math.pi)
    context.fill()
    context.set_source_rgba(0.0, 0.0, 0.0, 0.18)
    context.set_line_width(1.0)
    context.arc(size / 2.0, size / 2.0, size / 2.0 - 1.5, 0.0, 2.0 * math.pi)
    context.stroke()
    data = bytes(surface.get_data())
    return GdkPixbuf.Pixbuf.new_from_bytes(
        GLib.Bytes.new(data),
        GdkPixbuf.Colorspace.RGB,
        True,
        8,
        size,
        size,
        surface.get_stride(),
    )


class QuotaTrayApp:
    def __init__(self, library, indicator, interval: int) -> None:
        self.library = library
        self.indicator = indicator
        self.interval = max(60, interval)
        self.groups: list[ai_quotas.ProviderQuota] = []
        self.updated: datetime | None = None
        self.refreshing = False
        self._dots: dict[str, GdkPixbuf.Pixbuf] = {}
        self._lock_handle = None
        self.menu = Gtk.Menu()
        self.menu.show()
        self.library.app_indicator_set_menu(
            self.indicator, ctypes.c_void_p(hash(self.menu))
        )
        if hasattr(self.library, "app_indicator_set_title"):
            self.library.app_indicator_set_title(
                self.indicator, b"AI Agent Quotas"
            )
        self._update_indicator()
        self._rebuild_menu()
        self.refresh()
        GLib.timeout_add_seconds(self.interval, self._on_timer)

    def _on_timer(self) -> bool:
        self.refresh()
        return True

    def refresh(self) -> bool:
        if self.refreshing:
            return False
        self.refreshing = True
        self._rebuild_menu()
        thread = threading.Thread(target=self._fetch_worker, daemon=True)
        thread.start()
        return False

    def _fetch_worker(self) -> None:
        try:
            groups = ai_quotas.collect_all()
        except Exception as exc:
            log(f"refresh failed: {exc}")
            groups = [
                ai_quotas.error_group(
                    "app",
                    "AI Agent Quotas",
                    f"Refresh failed: {exc}",
                )
            ]
        GLib.idle_add(self._apply, groups)

    def _apply(self, groups: list[ai_quotas.ProviderQuota]) -> bool:
        self.groups = groups
        self.updated = datetime.now()
        self.refreshing = False
        self._update_indicator()
        self._rebuild_menu()
        return False

    def _update_indicator(self) -> None:
        worst = ai_quotas.worst_remaining(self.groups)
        has_error = ai_quotas.any_errors(self.groups)
        if worst is None:
            icon = ICON_ERROR if has_error else ICON_NORMAL
            label = "AI …"
        else:
            percent = ai_quotas.display_percent(worst)
            label = f"AI {percent}%"
            if worst < 10:
                icon = ICON_ERROR
            elif worst < 25 or has_error:
                icon = ICON_WARNING
            else:
                icon = ICON_NORMAL
        self.library.app_indicator_set_icon_full(
            self.indicator, icon.encode("utf-8"), b"AI Agent Quotas"
        )
        if hasattr(self.library, "app_indicator_set_label"):
            self.library.app_indicator_set_label(
                self.indicator, label.encode("utf-8"), b"0"
            )
        if hasattr(self.library, "app_indicator_set_title"):
            self.library.app_indicator_set_title(
                self.indicator,
                ai_quotas.summary_text(self.groups).encode("utf-8"),
            )

    def _clear_menu(self) -> None:
        for child in list(self.menu.get_children()):
            self.menu.remove(child)

    def _image_item(self, text: str, image) -> Gtk.ImageMenuItem:
        item = Gtk.ImageMenuItem(label=text)
        if isinstance(image, GdkPixbuf.Pixbuf):
            item.set_image(Gtk.Image.new_from_pixbuf(image))
        else:
            item.set_image(Gtk.Image.new_from_icon_name(image, Gtk.IconSize.MENU))
        item.set_always_show_image(True)
        return item

    def _disabled(self, text: str, image=None) -> Gtk.MenuItem:
        item = self._image_item(text, image) if image else Gtk.MenuItem(label=text)
        item.set_sensitive(False)
        return item

    def _action(self, text: str, image, callback) -> Gtk.MenuItem:
        item = self._image_item(text, image) if image else Gtk.MenuItem(label=text)
        item.connect("activate", lambda _item: callback())
        return item

    def _submenu(self, text: str, image=None) -> tuple[Gtk.MenuItem, Gtk.Menu]:
        item = self._image_item(text, image) if image else Gtk.MenuItem(label=text)
        submenu = Gtk.Menu()
        item.set_submenu(submenu)
        return item, submenu

    def _dot(self, color: str) -> GdkPixbuf.Pixbuf:
        if color not in self._dots:
            self._dots[color] = dot_pixbuf(color)
        return self._dots[color]

    def _rebuild_menu(self) -> None:
        self._clear_menu()
        self.menu.append(self._disabled("AI Agent Quotas (Remaining %)"))
        self.menu.append(Gtk.SeparatorMenuItem())
        if not self.groups and self.refreshing:
            self.menu.append(self._disabled("Loading quotas…"))
        elif not self.groups:
            self.menu.append(self._disabled("No quota data"))
        else:
            for group in self.groups:
                self.menu.append(self._group_item(group))
                if group.error:
                    self.menu.append(
                        self._disabled(
                            "\u00a0\u00a0\u00a0⚠ " + group.error,
                            ICON_WARNING,
                        )
                    )
                else:
                    for window in group.windows:
                        self.menu.append(
                            Gtk.MenuItem(label="\u00a0\u00a0\u00a0" + window.row_text())
                        )
                self.menu.append(Gtk.SeparatorMenuItem())
        updated = self.updated.strftime("%H:%M:%S") if self.updated else "—"
        self.menu.append(self._disabled(f"Updated: {updated}"))
        if self.refreshing:
            self.menu.append(self._disabled("Refreshing…"))
        self.menu.append(
            self._action("Refresh Now", "view-refresh", self.refresh)
        )
        dashboards, dashboards_menu = self._submenu(
            "Open Dashboards", "applications-internet"
        )
        for name, url in DASHBOARDS.values():
            dashboards_menu.append(
                self._action(name, "applications-internet", lambda u=url: self._open_uri(u))
            )
        self.menu.append(dashboards)
        agy = ai_quotas.find_agy()
        if agy:
            agy_menu_item, agy_menu = self._submenu(
                "Run agy usage in Terminal", "utilities-terminal"
            )
            agy_menu.append(
                self._action(
                    "agy usage",
                    "utilities-terminal",
                    lambda: self._run_terminal(agy, ["usage"]),
                )
            )
            agy_menu.append(
                self._action(
                    "agy usage --json",
                    "utilities-terminal",
                    lambda: self._run_terminal(agy, ["usage", "--json"]),
                )
            )
            agy_menu.append(
                self._action(
                    "agy (interactive)",
                    "utilities-terminal",
                    lambda: self._run_terminal(agy, []),
                )
            )
            self.menu.append(agy_menu_item)
        self.menu.append(
            self._action("Quit AI Quotas", "application-exit", self._quit)
        )
        self.menu.show_all()

    def _group_item(self, group: ai_quotas.ProviderQuota) -> Gtk.MenuItem:
        image = (
            ICON_ERROR
            if group.error
            else self._dot(group.accent)
        )
        title = group.title + (" ⚠" if group.error else "")
        item, submenu = self._submenu(title, image)
        if group.error:
            submenu.append(self._disabled(group.error, ICON_WARNING))
        else:
            for detail in group.details:
                submenu.append(self._disabled(detail))
        provider = group.provider.split(":")[0]
        if provider in DASHBOARDS:
            name, url = DASHBOARDS[provider]
            submenu.append(Gtk.SeparatorMenuItem())
            submenu.append(
                self._action(
                    f"Open {name}", "applications-internet", lambda u=url: self._open_uri(u)
                )
            )
        if provider == "antigravity":
            agy = ai_quotas.find_agy()
            if agy:
                submenu.append(
                    self._action(
                        "Run agy usage in Terminal",
                        "utilities-terminal",
                        lambda: self._run_terminal(agy, ["usage"]),
                    )
                )
        elif provider == "codex" and group.error:
            codex = ai_quotas.find_codex()
            if codex:
                submenu.append(
                    self._action(
                        "Run codex login in Terminal",
                        "utilities-terminal",
                        lambda: self._run_terminal(codex, ["login"]),
                    )
                )
        elif provider == "opencode" and group.error:
            opencode = shutil.which("opencode") or str(ai_quotas.HOME / ".opencode/bin/opencode")
            if Path(opencode).is_file():
                submenu.append(
                    self._action(
                        "Run opencode auth login in Terminal",
                        "utilities-terminal",
                        lambda: self._run_terminal(opencode, ["auth", "login"]),
                    )
                )
        if not group.error:
            for window in group.windows:
                submenu.append(
                    self._disabled(
                        f"{window.label}: {ai_quotas.display_percent(window.remaining)}% remaining · "
                        f"resets {window.reset_at.astimezone().strftime('%Y-%m-%d %H:%M') if window.reset_at else '—'}"
                    )
                )
        return item

    def _open_uri(self, url: str) -> None:
        try:
            Gio.AppInfo.launch_default_for_uri(url, None)
        except Exception as exc:
            log(f"could not open {url}: {exc}")

    def _run_terminal(self, binary: str, args: list[str]) -> None:
        terminal = ai_quotas.find_terminal()
        if not terminal:
            log("no terminal emulator found")
            return
        command = " ".join([shlex.quote(binary), *(shlex.quote(arg) for arg in args)])
        script = (
            f"{command}; status=$?; echo; "
            "read -n 1 -s -r -p 'Press any key to close…'; echo; exit $status"
        )
        if Path(terminal).name == "gnome-terminal":
            argv = [terminal, "--", "bash", "-lc", script]
        elif Path(terminal).name == "kgx":
            argv = [terminal, "--", "bash", "-lc", script]
        else:
            argv = [terminal, "-e", "bash", "-lc", script]
        try:
            subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception as exc:
            log(f"could not launch terminal: {exc}")

    def _quit(self) -> None:
        Gtk.main_quit()


def build_indicator(library, interval: int):
    indicator = library.app_indicator_new(
        INDICATOR_ID,
        ICON_NORMAL.encode("utf-8"),
        0,
    )
    if not indicator:
        return None
    library.app_indicator_set_status(indicator, 1)
    return QuotaTrayApp(library, indicator, interval)


def main() -> int:
    parser = argparse.ArgumentParser(description="AI agent quota top-bar indicator")
    parser.add_argument("--dump", action="store_true", help="print the quota report and exit")
    parser.add_argument("--json", action="store_true", help="print quota data as JSON and exit")
    parser.add_argument("--interval", type=int, default=None, help="refresh interval in seconds")
    args = parser.parse_args()

    if args.dump or args.json:
        groups = ai_quotas.collect_all()
        if args.json:
            print(json.dumps(ai_quotas.to_json(groups), ensure_ascii=False, indent=2))
        else:
            print(ai_quotas.render_plain(groups))
        return 0

    library = load_indicator_library()
    if library is None:
        log("libayatana-appindicator3 is required (sudo apt install libayatana-appindicator3-1)")
        return 2

    lock_handle = acquire_lock()
    if lock_handle is None:
        log("AI Agent Quotas is already running")
        return 0

    config = ai_quotas.load_config()
    try:
        interval = args.interval or int(
            config.get("refresh_seconds", ai_quotas.DEFAULT_REFRESH_SECONDS)
        )
    except (TypeError, ValueError):
        interval = ai_quotas.DEFAULT_REFRESH_SECONDS

    indicator = library.app_indicator_new(
        INDICATOR_ID,
        ICON_NORMAL.encode("utf-8"),
        0,
    )
    if not indicator:
        log("could not create the app indicator")
        return 2
    library.app_indicator_set_status(indicator, 1)
    app = QuotaTrayApp(library, indicator, interval)
    app._lock_handle = lock_handle

    signal.signal(signal.SIGINT, signal.SIG_DFL)
    signal.signal(signal.SIGTERM, lambda *_: Gtk.main_quit())
    Gtk.main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
