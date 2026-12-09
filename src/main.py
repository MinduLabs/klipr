import sys
import os
os.environ["GDK_BACKEND"] = "x11"
import ast
import subprocess
import threading

import gi
gi.require_version('Gtk', '4.0')
from gi.repository import Gtk, GLib, Gio

Gtk.Window.set_default_icon_name("klipr")

import settings
import update_checker
from database import (
    init_db, add_item, get_history, get_favorites,
    delete_history_item, delete_favorite_item,
    add_to_favorites, remove_from_favorites, is_favorite,
    update_favorite_name,
    clear_history, clear_favorites, get_counts,
    prune_orphaned_images, close_connection
)
from clipboard_manager import ClipboardManager
from ui.window import ClipboardWindow
from tray import TrayIcon


SHORTCUT_BASE = "org.gnome.settings-daemon.plugins.media-keys"
SHORTCUT_CUSTOM_BASE = f"{SHORTCUT_BASE}.custom-keybinding"
SHORTCUT_PATH = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/klipr/"

is_snap = bool(os.environ.get("SNAP"))
APP_ID = "snap.klipr" if is_snap else "io.github.nguyenduc2309.klipr"
OBJECT_PATH = "/snap/klipr" if is_snap else "/io/github/nguyenduc2309/klipr"

# Hits the already-running instance's "toggle-window" GAction over D-Bus
# instead of relaunching a whole new python3 + GTK4 process just to hand off
# to this one via the ordinary --toggle command-line path. Measured through
# the actual `sh -c "gdbus call ..."` a keybinding daemon really spawns
# (calling GLib in-process, with no new process, measures a misleadingly
# fast ~5ms — most of the real cost is spawning `sh` and the `gdbus` binary
# and their own from-scratch D-Bus handshake, not the RPC itself): ~40-80ms,
# against ~140ms for the old `klipr --toggle` relaunch — a real but modest
# win, not the 30x the in-process number would suggest.
# `sh -c` is required because gsettings custom-keybinding commands are parsed
# by g_shell_parse_argv, which has no || operator of its own. The fallback
# only fires when nothing owns the D-Bus name yet (measured ~0.5ms to fail)
# — i.e. before autostart has run once this login — since an unknown action
# name on a name that *is* owned is not a D-Bus error, it's a silent no-op.
SHORTCUT_COMMAND = (
    f'sh -c "gdbus call --session --dest {APP_ID} '
    f'--object-path {OBJECT_PATH} '
    "--method org.gtk.Actions.Activate toggle-window '[]' '{}' "
    '2>/dev/null || klipr --toggle"'
)


class ClipboardApp(Gtk.Application):
    def __init__(self):
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE,
        )
        self.window = None
        self.clipboard_manager = None
        self.tray_icon = None
        self._start_hidden = False
        self._pending_toggle = False
        self._registered_shortcut = None

        self.add_main_option(
            "hidden",
            0,
            GLib.OptionFlags.NONE,
            GLib.OptionArg.NONE,
            "Start Klipr hidden (do not present the window)",
            None,
        )
        self.add_main_option(
            "toggle",
            ord("t"),
            GLib.OptionFlags.NONE,
            GLib.OptionArg.NONE,
            "Toggle window visibility",
            None,
        )

        # Exposed over D-Bus as org.gtk.Actions so the global shortcut can hit
        # a running instance directly (~5ms measured) instead of relaunching a
        # whole new python3 + GTK4 process just to hand off to this one via
        # the ordinary --toggle command-line path (~140ms measured for that
        # relaunch alone) — see _setup_shortcut() for the command this backs.
        toggle_action = Gio.SimpleAction.new("toggle-window", None)
        toggle_action.connect("activate", lambda action, param: self._toggle_window())
        self.add_action(toggle_action)

        ocr_action = Gio.SimpleAction.new("ocr-image", GLib.VariantType.new("s"))
        ocr_action.connect("activate", self._on_ocr_action)
        self.add_action(ocr_action)

    def do_command_line(self, command_line: Gio.ApplicationCommandLine):
        options = command_line.get_options_dict()

        is_toggle = False
        try:
            is_toggle = bool(options.contains("toggle"))
        except Exception:
            argv = command_line.get_arguments() or []
            is_toggle = "--toggle" in argv or "-t" in argv

        if is_toggle:
            if self.window:
                self._toggle_window()
            else:
                self._pending_toggle = True
                self.activate()
            return 0

        try:
            self._start_hidden = bool(options.contains("hidden"))
        except Exception:
            argv = command_line.get_arguments() or []
            self._start_hidden = "--hidden" in argv

        self.activate()
        return 0

    def do_activate(self):
        settings.load()
        self.hold()
        if is_snap:
            GLib.timeout_add_seconds(5, self._check_snap_revision_gone)
        if self.window:
            if self._pending_toggle:
                self._pending_toggle = False
                GLib.idle_add(self._toggle_window)
            elif not self._start_hidden:
                self.window.present()
            return

        try:
            init_db()
        except Exception:
            pass

        self.clipboard_manager = ClipboardManager(self._on_clipboard_update)

        self.window = ClipboardWindow(
            self,
            self._create_db_interface(),
            self._on_user_copy,
        )

        self.tray_icon = TrayIcon(
            self,
            on_open=self._tray_open,
            on_quit=self.quit,
        )


        self._monitor_settings()

        self._setup_shortcut()

        if self._pending_toggle:
            self._pending_toggle = False
            GLib.idle_add(self._show_window)
        elif not self._start_hidden:
            self.window.present()

        # Reclaim cache files left behind by older versions. Deferred so it
        # never delays the first frame, which is what made a cold start after
        # boot feel slow.
        GLib.timeout_add_seconds(5, self._sweep_image_cache)

        # Check for newer releases in the background (skipped on Snap since
        # snapd handles updates automatically).
        if not is_snap:
            GLib.timeout_add_seconds(5, self._check_for_updates)

    def _check_for_updates(self):
        try:
            current_version = settings.get("version")
            update_checker.check_for_update_async(
                current_version,
                self._on_update_available,
            )
        except Exception:
            pass
        return False  # one-shot

    def _on_update_available(self, update_info):
        if self.window:
            self.window.set_update_available(update_info)
        return False  # GLib.idle_add one-shot

    def _sweep_image_cache(self):
        try:
            prune_orphaned_images()
        except Exception:
            pass
        return False  # one-shot

    def _check_snap_revision_gone(self):
        """snapd never signals a `command:` app on `snap remove`/refresh — it just
        unmounts the squashfs. Poll for that so we self-quit and release our last
        reference (cwd, mmap'd .py files), letting the kernel free the orphaned
        loop device instead of leaving it for udisks to misdetect as a volume."""
        if os.path.exists(os.path.join(os.environ["SNAP"], "meta", "snap.yaml")):
            return True
        print("Klipr: snap revision unmounted (removed or refreshed) — exiting.")
        self.quit()
        return False

    def _monitor_settings(self):
        """Watch setting.json for changes and reload."""
        settings_path = settings.get_settings_file()
        if not settings_path.exists():
             return

        f = Gio.File.new_for_path(str(settings_path))
        try:
            self.settings_monitor = f.monitor_file(Gio.FileMonitorFlags.NONE, None)
            self.settings_monitor.connect("changed", self._on_settings_file_changed)
        except Exception:
            pass

    def _on_settings_file_changed(self, monitor, file, other_file, event_type):
        if event_type == Gio.FileMonitorEvent.CHANGES_DONE_HINT:
            GLib.idle_add(self._reload_settings)

    def _reload_settings(self):
        settings.reload()
        
        if self.window:
            self.window.update_from_settings()
        
        self._setup_shortcut()
        return False

    def do_shutdown(self):
        if self.tray_icon:
            self.tray_icon.shutdown()
        if hasattr(self, 'css_monitors'):
            for monitor in self.css_monitors:
                monitor.cancel()
        if hasattr(self, 'settings_monitor'):
            self.settings_monitor.cancel()
        close_connection()

        Gtk.Application.do_shutdown(self)

    def _tray_open(self):
        if self.window:
            self.window.present()
        return False

    def _toggle_window(self):
        """Toggle window visibility (called by global shortcut)."""
        if not self.window:
            return False

        if self.window.get_visible():
            if hasattr(self.window, '_dismiss_popovers'):
                self.window._dismiss_popovers()
            self.window.set_visible(False)
        else:
            self.window.set_visible(True)
            self.window.present()
        return False

    def _show_window(self):
        if self.window:
            self.window.set_visible(True)
            self.window.present()
        return False

    def _setup_shortcut(self):
        """Register global hotkey via GNOME gsettings custom keybindings.

        This is the only reliable method that works on both X11 and Wayland.
        It registers SHORTCUT_COMMAND — D-Bus first, `klipr --toggle` as a
        fallback — as a GNOME custom keyboard shortcut.
        """
        shortcut_str = settings.get("shortcut")
        if shortcut_str == self._registered_shortcut:
            return

        if not shortcut_str:
            self._disable_shortcut()
            self._registered_shortcut = shortcut_str
            return

        accel = self._shortcut_to_accel(shortcut_str)
        if not accel:
            return

        try:
            self._ensure_shortcut_path()
            self._set_shortcut_property("name", "Klipr Toggle")
            self._set_shortcut_property("command", SHORTCUT_COMMAND)
            self._set_shortcut_property("binding", accel)
            self._registered_shortcut = shortcut_str
            print(f"Global shortcut registered via GNOME: {shortcut_str} → {accel}")
        except FileNotFoundError:
            print("Shortcut: gsettings not found; shortcut not registered (non-GNOME desktop).")
        except Exception as e:
            print(f"Shortcut setup error: {e}")

    def _shortcut_to_accel(self, shortcut_str):
        raw = shortcut_str.strip()
        parts = [p.strip() for p in raw.replace("-", "+").split("+") if p.strip()]

        accel_parts = []
        key_part = None
        for p in parts:
            pl = p.lower()
            if pl in ("ctrl", "control"):
                accel_parts.append("<Control>")
            elif pl == "shift":
                accel_parts.append("<Shift>")
            elif pl == "alt":
                accel_parts.append("<Alt>")
            elif pl in ("super", "win", "cmd"):
                accel_parts.append("<Super>")
            else:
                key_part = p.lower()

        if not key_part:
            print(f"Shortcut: no key part found in '{shortcut_str}'")
            return None

        return "".join(accel_parts) + key_part

    def _ensure_shortcut_path(self):
        result = subprocess.run(
            ["gsettings", "get", SHORTCUT_BASE, "custom-keybindings"],
            capture_output=True, text=True, timeout=3, check=True
        )
        existing_raw = result.stdout.strip()
        if existing_raw.startswith("@as"):
            existing = []
        else:
            try:
                existing = ast.literal_eval(existing_raw)
            except Exception:
                existing = []

        if SHORTCUT_PATH in existing:
            return

        existing.append(SHORTCUT_PATH)
        new_list = "[" + ", ".join(f"'{p}'" for p in existing) + "]"
        subprocess.run(
            ["gsettings", "set", SHORTCUT_BASE, "custom-keybindings", new_list],
            capture_output=True, text=True, timeout=3, check=True
        )

    def _set_shortcut_property(self, key, value):
        subprocess.run(
            ["gsettings", "set", f"{SHORTCUT_CUSTOM_BASE}:{SHORTCUT_PATH}", key, value],
            capture_output=True, text=True, timeout=3, check=True
        )

    def _disable_shortcut(self):
        try:
            self._set_shortcut_property("binding", "")
        except FileNotFoundError:
            print("Shortcut: gsettings not found; shortcut not registered (non-GNOME desktop).")
        except Exception as e:
            print(f"Shortcut disable error: {e}")

    def _create_db_interface(self):
        class DBInterface:
            def add_item(self, content):
                return add_item(content)
            def get_history(self, query=None):
                return get_history(query)
            def get_favorites(self, query=None):
                return get_favorites(query)
            def get_counts(self):
                return get_counts()
            def delete_history_item(self, item_id):
                delete_history_item(item_id)
            def delete_favorite_item(self, item_id):
                delete_favorite_item(item_id)
            def add_to_favorites(self, content):
                add_to_favorites(content)
            def remove_from_favorites(self, content):
                remove_from_favorites(content)
            def is_favorite(self, content):
                return is_favorite(content)
            def update_favorite_name(self, item_id, name):
                update_favorite_name(item_id, name)
            def clear_history(self):
                return clear_history()
            def clear_favorites(self):
                return clear_favorites()
        return DBInterface()

    def _notify(self, title, body):
        """Send desktop notification (pops up on Linux desktop)."""
        try:
            notif = Gio.Notification.new(title)
            notif.set_body(body)
            notif.set_icon(Gio.ThemedIcon.new("klipr"))
            self.send_notification("klipr-status", notif)
            return
        except Exception:
            pass

        try:
            subprocess.Popen(["notify-send", "-a", "Klipr", "-i", "klipr", title, body])
        except Exception:
            pass

    def _on_ocr_action(self, action, param):
        """Executed when user triggers OCR action."""
        if not param:
            return
        image_path = param.get_string()
        if not image_path or not os.path.exists(image_path):
            print(f"[Klipr OCR Error] Image path invalid from action: {image_path}")
            return

        print(f"[Klipr OCR] Background OCR triggered for: {image_path}")

        def worker():
            try:
                from ai import AIService
                extracted_text = AIService.extract(image_path)
                if extracted_text and extracted_text.strip():
                    print(f"[Klipr AI Success] Background AI extracted {len(extracted_text)} chars")
                    GLib.idle_add(self._on_background_ocr_success, extracted_text.strip())
                else:
                    print("[Klipr AI] No text found in image")

            except Exception as e:
                import traceback
                print("[Klipr OCR Exception in background action]")
                traceback.print_exc()

        threading.Thread(target=worker, daemon=True).start()

    def _on_background_ocr_success(self, text):
        """Save extracted text into clipboard & history, then notify user."""
        self.clipboard_manager.set_content(text)
        add_item(text)
        if self.window:
            self.window.mark_history_dirty()
        conf = settings.load()
        if conf.get("ocrNotifyOnExtract", True):
            snippet = text[:60].replace("\n", " ") + ("..." if len(text) > 60 else "")
            self._notify("Text Extracted", snippet)

    def _on_clipboard_update(self, text):
        add_item(text)
        if self.window:
            # Rebuilds only when the window is actually on screen; otherwise
            # the refresh is deferred to the next time it is shown.
            GLib.idle_add(self.window.mark_history_dirty)

    def _on_user_copy(self, content):
        self.clipboard_manager.set_content(content)


if __name__ == "__main__":
    try:
        app = ClipboardApp()
        sys.exit(app.run(sys.argv))
    except SystemExit:
        # sys.exit() above raises SystemExit on every ordinary exit, success
        # included — it must pass through untouched, or the handler below
        # logs a "crash" and prints one to the terminal on every normal run.
        raise
    except BaseException as e:
        import traceback
        # Report first: a problem writing the log must never end up hiding the
        # crash that triggered it.
        print(f"CRASH: {e}")
        traceback.print_exc()
        # The log goes under the user's own state directory rather than a fixed
        # path in /tmp, which is writable by everyone: another local user could
        # leave a symlink there and have this handler truncate a file for them.
        try:
            state_home = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
            crash_dir = os.path.join(state_home, "klipr")
            os.makedirs(crash_dir, exist_ok=True)
            crash_log = os.path.join(crash_dir, "crash.log")
            with open(crash_log, "w") as f:
                f.write(f"Type: {type(e).__name__}\n")
                f.write(f"Error: {str(e)}\n\n")
                f.write(traceback.format_exc())
                f.flush()
                os.fsync(f.fileno())
            print(f"Crash log: {crash_log}")
        except OSError as log_error:
            print(f"Could not write crash log: {log_error}")
        sys.exit(1)
#
