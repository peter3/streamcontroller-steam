from src.backend.PluginManager.ActionBase import ActionBase
from src.backend.DeckManagement.DeckController import DeckController
from src.backend.PageManagement.Page import Page
from src.backend.PluginManager.PluginBase import PluginBase

import os
import threading
import time

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk, Adw, GLib

from ...steam_utils import get_steam_library


# retry finding when not found (interval/attempts)
ICON_RETRY_SECONDS = 30
ICON_MAX_ATTEMPTS = 10


class LaunchGame(ActionBase):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.steam_library = get_steam_library()
        self._icon_loaded = False
        self._icon_fetching = False
        self._icon_attempts = 0
        self._last_icon_attempt = 0.0

    def on_ready(self) -> None:
        """Called when the action is ready"""
        settings = self.get_settings()
        app_id = settings.get("app_id", "")

        self._icon_loaded = False
        self._icon_attempts = 0
        self._last_icon_attempt = 0.0

        if app_id:
            # local lookup: never wait for the network
            icon_path = self.steam_library.get_game_icon_path(app_id, download=False)

            if icon_path and icon_path.exists():
                self.set_media(media_path=str(icon_path), size=1.0)
                self._icon_loaded = True
            else:
                default_icon = os.path.join(self.plugin_base.PATH, "assets", "steam.png")
                self.set_media(media_path=default_icon, size=0.75)
                self._start_icon_fetch(app_id)

            game_name = settings.get("game_name", "")
            if game_name:
                if len(game_name) > 15:
                    label = game_name[:12] + "..."
                else:
                    label = game_name
                self.set_bottom_label(label, font_size=12)
        else:
            default_icon = os.path.join(self.plugin_base.PATH, "assets", "steam.png")
            self.set_media(media_path=default_icon, size=0.75)
            self.set_bottom_label("No Game", font_size=12)

    def _start_icon_fetch(self, app_id: str) -> None:
        """Looks up / downloads the icon in a background thread."""
        if self._icon_fetching:
            return
        self._icon_fetching = True
        self._icon_attempts += 1
        self._last_icon_attempt = time.monotonic()
        threading.Thread(
            target=self._fetch_icon, args=(app_id,), name="steam-icon-fetch", daemon=True
        ).start()

    def _fetch_icon(self, app_id: str) -> None:
        try:
            icon_path = self.steam_library.get_game_icon_path(app_id)
            # ignore the result if the user picked another game in the meantime
            if (
                icon_path
                and icon_path.exists()
                and self.get_settings().get("app_id", "") == app_id
            ):
                # GTK must be updated from the main thread only
                GLib.idle_add(self._apply_icon, str(icon_path))
        except Exception as e:
            print(f"[LaunchGame] Error loading icon for {app_id}: {e}")
        finally:
            self._icon_fetching = False

    def _apply_icon(self, icon_path: str) -> bool:
        """Apply icon on the GTK main thread (called via GLib.idle_add)."""
        self.set_media(media_path=icon_path, size=1.0)
        self._icon_loaded = True
        return False  # run only once

    def on_tick(self) -> None:
        """Called every second: retry the icon if it is still missing"""
        if self._icon_loaded or self._icon_fetching:
            return
        if self._icon_attempts >= ICON_MAX_ATTEMPTS:
            return
        if time.monotonic() - self._last_icon_attempt < ICON_RETRY_SECONDS:
            return

        app_id = self.get_settings().get("app_id", "")
        if app_id:
            self._start_icon_fetch(app_id)

    def on_key_down(self) -> None:
        """Called when the key is pressed"""
        settings = self.get_settings()
        app_id = settings.get("app_id", "")
        big_picture = settings.get("big_picture", False)

        if app_id:
            self.set_center_label("Launching...", font_size=10)

            success = self.steam_library.launch_game(app_id, big_picture)

            if not success:
                self.set_center_label("Error!", font_size=12)

    def on_key_up(self) -> None:
        """Called when the key is released"""
        self.set_center_label("", font_size=12)

    def get_config_rows(self) -> list:
        """Returns configuration rows for the UI"""
        self.game_combo = Adw.ComboRow(title="Game")
        self.big_picture_switch = Adw.SwitchRow(
            title="Big Picture Mode",
            subtitle="Launch game in Big Picture mode"
        )

        self._load_games()
        self._load_config_values()

        self.game_combo.connect("notify::selected", self.on_game_changed)
        self.big_picture_switch.connect("notify::active", self.on_big_picture_changed)

        return [self.game_combo, self.big_picture_switch]

    def _load_games(self):
        """Loads the list of installed games into the ComboRow"""
        games = self.steam_library.get_installed_games()

        game_names = Gtk.StringList()
        self.game_list = []

        for game in games:
            game_names.append(game.name)
            self.game_list.append({
                'app_id': game.app_id,
                'name': game.name
            })

        self.game_combo.set_model(game_names)

    def _load_config_values(self):
        """Loads current configuration values"""
        settings = self.get_settings()
        app_id = settings.get("app_id", "")
        big_picture = settings.get("big_picture", False)

        selected = False
        if app_id:
            for idx, game in enumerate(self.game_list):
                if game['app_id'] == app_id:
                    self.game_combo.set_selected(idx)
                    selected = True
                    break

        if not selected and len(self.game_list) > 0:
            self.game_combo.set_selected(0)
            settings["app_id"] = self.game_list[0]['app_id']
            settings["game_name"] = self.game_list[0]['name']
            self.set_settings(settings)
            self.on_ready()

        self.big_picture_switch.set_active(big_picture)

    def on_game_changed(self, combo, *args):
        """Called when game selection changes"""
        selected_idx = combo.get_selected()

        if selected_idx == Gtk.INVALID_LIST_POSITION or selected_idx >= len(self.game_list):
            return

        if 0 <= selected_idx < len(self.game_list):
            game = self.game_list[selected_idx]
            settings = self.get_settings()
            settings["app_id"] = game['app_id']
            settings["game_name"] = game['name']
            self.set_settings(settings)

            self.on_ready()

    def on_big_picture_changed(self, switch, *args):
        """Called when Big Picture switch changes"""
        settings = self.get_settings()
        settings["big_picture"] = switch.get_active()
        self.set_settings(settings)

