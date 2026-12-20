"""
Utilities for detecting and managing installed Steam games
"""
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.request
import tempfile
from pathlib import Path
from typing import List, Dict, Optional

# Steam Flatpak
FLATPAK_STEAM_ID = "com.valvesoftware.Steam"
FLATPAK_STEAM_DIR = Path.home() / ".var" / "app" / FLATPAK_STEAM_ID
FLATPAK_STEAM_PATH = FLATPAK_STEAM_DIR / ".local" / "share" / "Steam"

ICON_DOWNLOAD_TIMEOUT = 5
STATE_CACHE_TTL = 1.0
ICON_CACHE_TTL = 7 * 24 * 60 * 60  # re-download cached icons after 7 days


def _is_in_flatpak() -> bool:
    """Returns True if running inside a Flatpak sandbox."""
    return os.path.isfile('/.flatpak-info')


def _build_cmd(args: list) -> list:
    """
    Returns the command list wrapped with flatpak-spawn --host when inside Flatpak.
    --directory forces the working directory on the host side, avoiding the
    'Failed to start command: No such file or directory' error that occurs when
    the Flatpak sandbox cwd (/app/bin/StreamController) doesn't exist on the host.
    """
    if _is_in_flatpak():
        home = os.path.expanduser("~")
        return ["flatpak-spawn", "--host", f"--directory={home}"] + args
    return args


def _run_fire(args: list) -> None:
    """Launch a command detached (fire-and-forget), Flatpak-aware."""
    cmd = _build_cmd(args)
    try:
        subprocess.Popen(
            cmd,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=os.path.expanduser("~"),
        )
    except Exception as e:
        print(f"Error launching command {cmd}: {e}")


def _run_check(args: list, timeout: int = 5) -> subprocess.CompletedProcess:
    """Run a command and capture its output, Flatpak-aware."""
    return subprocess.run(_build_cmd(args), capture_output=True, text=True, timeout=timeout)


class SteamGame:
    """Represents a Steam game"""
    def __init__(self, app_id: str, name: str, install_dir: str = ""):
        self.app_id = app_id
        self.name = name
        self.install_dir = install_dir

    def __repr__(self):
        return f"SteamGame(app_id={self.app_id}, name={self.name})"


class SteamLibrary:
    """Manages Steam game detection and library reading"""

    def __init__(self):
        self.steam_path = None
        self.library_folders = []
        self.refresh()

        self._state_cache = {}
        self._state_locks = {
            "running": threading.Lock(),
            "big_picture": threading.Lock(),
        }

    def refresh(self) -> None:
        """Re-resolves the Steam path and library folders."""
        if not self.steam_path:
            self.steam_path = self._find_steam_path()
        if self.steam_path:
            self.library_folders = self._find_library_folders()

    def _cached_check(self, key: str, check, default=False, ttl: float = STATE_CACHE_TTL):
        cached = self._state_cache.get(key)
        now = time.monotonic()
        if cached and now - cached[0] < ttl:
            return cached[1]

        lock = self._state_locks[key]
        # Wait for a concurrent check instead of returning a potentially
        # wrong default; individual checks are bounded by their own timeouts.
        if not lock.acquire(timeout=3):
            return cached[1] if cached else default
        try:
            # Another thread may have populated the cache while we waited.
            cached = self._state_cache.get(key)
            if cached and time.monotonic() - cached[0] < ttl:
                return cached[1]
            value = check()
            self._state_cache[key] = (time.monotonic(), value)
            return value
        finally:
            lock.release()

    def steam_command(self) -> list:
        """Command to start Steam (Flatpak-aware)."""
        if not self.steam_path:
            # Steam may have been installed after the plugin loaded.
            self.refresh()
        if self.steam_path and self.steam_path.is_relative_to(FLATPAK_STEAM_DIR):
            return ["flatpak", "run", FLATPAK_STEAM_ID]
        return ["steam"]

    def _find_steam_path(self) -> Optional[Path]:
        """Finds the Steam installation path"""
        possible_paths = [
            Path.home() / ".steam" / "steam",
            Path.home() / ".local" / "share" / "Steam",
            Path("/usr/share/steam"),
            Path("/usr/local/share/steam"),
            FLATPAK_STEAM_PATH,
        ]

        for path in possible_paths:
            if path.exists():
                return path

        return None

    def _find_library_folders(self) -> List[Path]:
        """Finds all Steam library folders"""
        library_folders = []

        if not self.steam_path:
            return library_folders

        library_folders.append(self.steam_path)

        vdf_path = self.steam_path / "steamapps" / "libraryfolders.vdf"

        if vdf_path.exists():
            try:
                with open(vdf_path, 'r', encoding='utf-8') as f:
                    content = f.read()

                path_pattern = re.compile(r'"path"\s+"([^"]+)"')
                for match in path_pattern.finditer(content):
                    library_path = Path(match.group(1))
                    if library_path.exists() and library_path not in library_folders:
                        library_folders.append(library_path)
            except Exception as e:
                print(f"Error reading libraryfolders.vdf: {e}")

        return library_folders

    def _parse_acf_file(self, acf_path: Path) -> Optional[Dict]:
        """Parses a Steam .acf manifest file"""
        try:
            with open(acf_path, 'r', encoding='utf-8') as f:
                content = f.read()

            app_id_match = re.search(r'"appid"\s+"(\d+)"', content)
            name_match = re.search(r'"name"\s+"([^"]+)"', content)
            install_dir_match = re.search(r'"installdir"\s+"([^"]+)"', content)

            if app_id_match and name_match:
                return {
                    'app_id': app_id_match.group(1),
                    'name': name_match.group(1),
                    'install_dir': install_dir_match.group(1) if install_dir_match else ''
                }
        except Exception as e:
            print(f"Error parsing {acf_path}: {e}")

        return None

    def get_installed_games(self) -> List[SteamGame]:
        """Gets a list of all installed games"""
        games_dict = {}

        # Pick up libraries that were not available when the plugin loaded
        self.refresh()

        system_app_ids = {
            '228980', '1070560', '1391110', '1628350',
            '2805730', '1493710', '1887720', '2348590', '2180100',
        }

        for library_folder in self.library_folders:
            steamapps_folder = library_folder / "steamapps"

            if not steamapps_folder.exists():
                continue

            for acf_file in steamapps_folder.glob("appmanifest_*.acf"):
                game_data = self._parse_acf_file(acf_file)

                if game_data:
                    app_id = game_data['app_id']

                    if app_id in system_app_ids:
                        continue

                    if 'proton' in game_data['name'].lower():
                        continue

                    if app_id not in games_dict:
                        game = SteamGame(
                            app_id=app_id,
                            name=game_data['name'],
                            install_dir=game_data['install_dir']
                        )
                        games_dict[app_id] = game

        games = list(games_dict.values())
        games.sort(key=lambda g: g.name.lower())

        return games

    def get_game_icon_path(self, app_id: str, download: bool = True) -> Optional[Path]:
        """Gets the path to a game icon from Steam cache or downloads it.

        With download=True this may block on the network (bounded by
        ICON_DOWNLOAD_TIMEOUT per URL), so call it from a background thread.
        With download=False only local files are checked.
        """
        if not self.steam_path:
            self.refresh()

        icon_cache = self.steam_path / "appcache" / "librarycache" if self.steam_path else None

        if icon_cache and icon_cache.exists():
            icon_formats = [
                f"{app_id}_library_600x900.jpg",
                f"{app_id}_icon.jpg",
                f"{app_id}_logo.png",
                f"{app_id}_header.jpg",
                f"{app_id}_library_hero.jpg",
            ]

            for icon_name in icon_formats:
                icon_path = icon_cache / icon_name
                if icon_path.exists():
                    return icon_path

            # search more folder
            found = self._find_icon_in_app_folder(icon_cache / str(app_id))
            if found:
                return found

        if not download:
            # check the download cache
            cached = Path(tempfile.gettempdir()) / "streamcontroller_steam_cache" / f"{app_id}_icon.jpg"
            if self._is_fresh_icon(cached):
                return cached
            return None

        return self._download_game_icon(app_id)

    @staticmethod
    def _find_icon_in_app_folder(app_folder: Path) -> Optional[Path]:
        """Finds the best image in a per-game librarycache folder (searched recursively)."""
        if not app_folder.is_dir():
            return None

        preferred = ["library_600x900.jpg", "header.jpg", "library_hero.jpg"]
        try:
            for name in preferred:
                for match in sorted(app_folder.rglob(name)):
                    if match.is_file() and match.stat().st_size > 0:
                        return match

            for match in sorted(app_folder.glob("*.jpg")):
                if match.is_file() and match.stat().st_size > 0:
                    return match

            for pattern in ("logo.png", "logo_*.png", "library_*.jpg", "library_*.png"):
                for match in sorted(app_folder.rglob(pattern)):
                    if match.is_file() and match.stat().st_size > 0:
                        return match
        except OSError as e:
            print(f"Error searching icons in {app_folder}: {e}")

        return None

    @staticmethod
    def _is_fresh_icon(path: Path) -> bool:
        """True if the cached icon exists, is non-trivial, and is not stale."""
        try:
            stat = path.stat()
            return stat.st_size > 1000 and time.time() - stat.st_mtime < ICON_CACHE_TTL
        except OSError:
            return False

    def _download_game_icon(self, app_id: str) -> Optional[Path]:
        """Downloads a game icon from Steam CDN"""
        try:
            cache_dir = Path(tempfile.gettempdir()) / "streamcontroller_steam_cache"
            cache_dir.mkdir(parents=True, exist_ok=True)

            icon_path = cache_dir / f"{app_id}_icon.jpg"

            if self._is_fresh_icon(icon_path):
                return icon_path

            cdn_urls = [
                f"https://cdn.cloudflare.steamstatic.com/steam/apps/{app_id}/library_600x900.jpg",
                f"https://cdn.cloudflare.steamstatic.com/steam/apps/{app_id}/header.jpg",
                f"https://cdn.cloudflare.steamstatic.com/steam/apps/{app_id}/capsule_184x69.jpg",
            ]

            # download to temp file
            tmp_path = cache_dir / f"{app_id}_icon.{os.getpid()}.{threading.get_ident()}.part"
            for url in cdn_urls:
                try:
                    with urllib.request.urlopen(url, timeout=ICON_DOWNLOAD_TIMEOUT) as response, \
                            open(tmp_path, "wb") as out:
                        shutil.copyfileobj(response, out)

                    if tmp_path.stat().st_size > 1000:
                        os.replace(tmp_path, icon_path)
                        return icon_path
                except Exception:
                    continue
                finally:
                    tmp_path.unlink(missing_ok=True)

        except Exception as e:
            print(f"Error downloading icon for app {app_id}: {e}")

        return None

    def launch_game(self, app_id: str, big_picture: bool = False) -> bool:
        """Launches a Steam game"""
        try:
            if big_picture:
                _run_fire(self.steam_command() + ["-bigpicture", f"steam://rungameid/{app_id}"])
            else:
                _run_fire(self.steam_command() + [f"steam://rungameid/{app_id}"])
            return True
        except Exception as e:
            print(f"Error launching game {app_id}: {e}")
            return False

    def is_steam_running(self) -> bool:
        """Checks if Steam is running (result reused for STATE_CACHE_TTL)"""
        return self._cached_check("running", self._check_steam_running)

    def _check_steam_running(self) -> bool:
        try:
            return _run_check(['pgrep', '-x', 'steam'], timeout=2).returncode == 0
        except Exception:
            return False

    def is_big_picture_active(self) -> bool:
        """Checks if Big Picture mode is currently active (result reused for STATE_CACHE_TTL)."""
        return self._cached_check("big_picture", self._check_big_picture_active)

    def _check_big_picture_active(self) -> bool:
        """Runs the actual Big Picture detection."""

        # Method 1: registry.vdf
        try:
            if self.steam_path:
                registry_path = self.steam_path / "registry.vdf"
                if registry_path.exists():
                    with open(registry_path, 'r', encoding='utf-8', errors='ignore') as f:
                        content = f.read()
                    if re.search(r'"BigPictureInForeground"\s+"1"', content):
                        return True
                    if re.search(r'"SteamBigPicture"\s+"1"', content):
                        return True
                    if re.search(r'"BigPictureInForeground"\s+"0"', content):
                        return False
        except Exception as e:
            print(f"[is_big_picture_active] registry.vdf check failed: {e}")

        # Method 2: wmctrl
        try:
            result = _run_check(['wmctrl', '-l'], timeout=2)
            if result.returncode == 0:
                return 'big picture' in result.stdout.lower()
        except Exception:
            pass

        # Method 3: xdotool
        try:
            result = _run_check(
                ['xdotool', 'search', '--class', 'steam', 'getwindowname', '%@'],
                timeout=2
            )
            if result.returncode == 0:
                return 'big picture' in result.stdout.lower()
        except Exception:
            pass

        return False

    def open_big_picture(self) -> bool:
        """Opens Steam Big Picture mode"""
        try:
            _run_fire(['xdg-open', 'steam://open/bigpicture'])
            return True
        except Exception as e:
            print(f"Error opening Big Picture: {e}")
            return False

    def minimize_steam(self) -> bool:
        """Exits Big Picture mode (returns to normal desktop Steam)"""
        try:
            _run_fire(['xdg-open', 'steam://close/bigpicture'])
            return True
        except Exception as e:
            print(f"Error minimizing Steam: {e}")
            return False

    def close_steam(self) -> bool:
        """Closes Steam completely"""
        try:
            _run_fire(self.steam_command() + ['-shutdown'])
            return True
        except Exception as e:
            print(f"Error closing Steam: {e}")
            return False

    def get_current_status(self) -> Optional[str]:
        """Reads the current Steam friend status.
        Returns 'online', 'away', 'invisible', 'offline', or None if undetectable.

        Detection order:
        1. loginusers.vdf → WantsOfflineMode=1  →  'offline'
           (ePersonaState is NOT updated when going offline, so this check comes first)
        2. localconfig.vdf → FriendStoreLocalPrefs → ePersonaState
           (1=online, 3=away, 7=invisible)
        """
        try:
            if not self.steam_path:
                return None

            # --- Step 1: Check WantsOfflineMode in loginusers.vdf ---
            loginusers_path = self.steam_path / "config" / "loginusers.vdf"
            if loginusers_path.exists():
                with open(loginusers_path, 'r', encoding='utf-8', errors='ignore') as f:
                    lu_content = f.read()
                offline_match = re.search(r'"WantsOfflineMode"\s+"(\d+)"', lu_content)
                if offline_match and offline_match.group(1) == '1':
                    return 'offline'

            # --- Step 2: Read ePersonaState from localconfig.vdf ---
            # ePersonaState map (offline excluded — handled above)
            state_map = {1: 'online', 3: 'away', 7: 'invisible'}

            userdata_path = self.steam_path / "userdata"
            if not userdata_path.exists():
                return None

            user_dirs = [d for d in userdata_path.iterdir() if d.is_dir() and d.name.isdigit()]
            if not user_dirs:
                return None

            for user_dir in user_dirs:
                localconfig = user_dir / "config" / "localconfig.vdf"
                if not localconfig.exists():
                    continue

                with open(localconfig, 'r', encoding='utf-8', errors='ignore') as f:
                    content = f.read()

                # FriendStoreLocalPrefs_<steamid> contains JSON with ePersonaState.
                # The value is a quoted string with \" escapes inside.
                match = re.search(
                    r'"FriendStoreLocalPrefs_\d+"\s+"((?:[^"\\]|\\.)*)"', content
                )
                if match:
                    try:
                        json_str = match.group(1).replace('\\"', '"')
                        data = json.loads(json_str)
                        state_int = data.get('ePersonaState')
                        if state_int is not None:
                            return state_map.get(int(state_int))
                    except (json.JSONDecodeError, ValueError):
                        pass
        except Exception as e:
            print(f"[get_current_status] Error: {e}")

        return None

    def change_status(self, status: str) -> bool:
        """Changes Steam friend status. status: 'online', 'away', 'invisible', 'offline'"""
        status_map = {
            'online':    'steam://friends/status/online',
            'away':      'steam://friends/status/away',
            'invisible': 'steam://friends/status/invisible',
            'offline':   'steam://friends/status/offline',
        }
        url = status_map.get(status)
        if not url:
            return False
        try:
            _run_fire(['xdg-open', url])
            return True
        except Exception as e:
            print(f"Error changing status to {status}: {e}")
            return False

    def open_steam_page(self, page: str) -> bool:
        """Opens a Steam page. page: 'store', 'friends', 'downloads', 'news', 'screenshots'"""
        page_map = {
            'store':       'steam://open/store',
            'friends':     'steam://open/friends',
            'downloads':   'steam://open/downloads',
            'news':        'steam://open/news',
            'screenshots': 'steam://open/screenshots',
        }
        url = page_map.get(page)
        if not url:
            return False
        try:
            _run_fire(['xdg-open', url])
            return True
        except Exception as e:
            print(f"Error opening Steam page {page}: {e}")
            return False

    def take_screenshot(self) -> bool:
        """Triggers a Steam screenshot"""
        try:
            _run_fire(['xdg-open', 'steam://screenshot'])
            return True
        except Exception as e:
            print(f"Error taking screenshot: {e}")
            return False


_steam_library = None

def get_steam_library() -> SteamLibrary:
    """Gets the singleton instance of SteamLibrary"""
    global _steam_library
    if _steam_library is None:
        _steam_library = SteamLibrary()
    return _steam_library

