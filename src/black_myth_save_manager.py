from __future__ import annotations

import ctypes
import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import threading
import traceback
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from ctypes import wintypes
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath

import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

import trainer_core


APP_NAME = "黑猴 / 影之刃零存档、Mod 与修改器管理"
APP_VERSION = "1.9.7"
SETTINGS_VERSION = 4
DEFAULT_ARCHIVE_ROOT: Path | None = None
USER_SETTING_SAVE = "UserSettingSaveGame.sav"
BMW_GAME_KEY = "black_myth_wukong"
PBZ_GAME_KEY = "phantom_blade_zero"
PBZ_SAVE_FILE = "PBZSaveGame.sav"
ARCHIVE_SAVE_PREFIX = "archivesavefile"
BMW_SLIM_KEEP_FILE = "ArchiveSaveFile.2.sav"
MOD_SETTINGS_VERSION = 1
MOD_INSTALLATIONS_VERSION = 1
MOD_DEFAULT_LIBRARY_ROOT = Path(r"G:\games\mod")
MOD_LIBRARY_FOLDER_NAMES = {
    BMW_GAME_KEY: "黑猴",
    PBZ_GAME_KEY: "影之刃",
}
MOD_PAK_SUFFIXES = {".pak", ".utoc", ".ucas", ".sig"}
MOD_ZIP_SUFFIXES = {".zip"}
MOD_UNSUPPORTED_ARCHIVE_SUFFIXES = {".7z", ".rar"}
COLUMN_WIDTH_MIN = 40
COLUMN_WIDTH_MAX = 4000


@dataclass(frozen=True)
class GameProfile:
    key: str
    display_name: str
    steam_install_dir: str
    save_relative_paths: tuple[tuple[str, ...], ...]
    process_names: tuple[str, ...]
    exact_save_file: str | None = None
    steam_app_id: str | None = None

    @property
    def exact_file_mode(self) -> bool:
        return self.exact_save_file is not None

    @property
    def slim_keep_file(self) -> str:
        return self.exact_save_file or BMW_SLIM_KEEP_FILE

    def matches_save_name(self, name: str) -> bool:
        if self.exact_save_file is not None:
            return name.casefold() == self.exact_save_file.casefold()
        return Path(name).suffix.casefold() == ".sav"

    def matches_library_file(self, name: str) -> bool:
        if self.exact_save_file is not None:
            return self.matches_save_name(name)
        return True

    def matches_detection_save(self, name: str) -> bool:
        if self.exact_save_file is not None:
            return self.matches_save_name(name)
        return (
            name.casefold().startswith(ARCHIVE_SAVE_PREFIX)
            and Path(name).suffix.casefold() == ".sav"
        )

    def matches_slim_source(self, name: str) -> bool:
        return self.matches_detection_save(name)


BMW_GAME = GameProfile(
    key=BMW_GAME_KEY,
    display_name="黑神话：悟空",
    steam_install_dir="BlackMythWukong",
    save_relative_paths=(
        ("b1", "Saved", "SaveGames"),
        ("b1", "Saved", "SaveGames", "SaveGames"),
    ),
    process_names=("b1-Win64-Shipping.exe", "BlackMythWukong.exe"),
    steam_app_id="2358720",
)
PBZ_GAME = GameProfile(
    key=PBZ_GAME_KEY,
    display_name="影之刃零",
    steam_install_dir="PBZ",
    save_relative_paths=(
        ("ProjectPBZ", "Saved", "SaveGames", "Steam"),
        ("ProjectPBZ", "Saved", "SaveGames"),
    ),
    process_names=("PBZ.exe", "ProjectPBZ-Win64-Shipping.exe", "PBZ-Win64-Shipping.exe"),
    exact_save_file=PBZ_SAVE_FILE,
    steam_app_id="4115450",
)
GAME_PROFILES = {profile.key: profile for profile in (BMW_GAME, PBZ_GAME)}
GAME_BY_DISPLAY_NAME = {profile.display_name: profile for profile in GAME_PROFILES.values()}
DEFAULT_GAME = BMW_GAME


@dataclass(frozen=True)
class PBZInjectionResult:
    ok: bool
    message: str
    slots: int = 0
    injected: int = 0
    failed: int = 0
    log_path: Path | None = None


@dataclass(frozen=True)
class ModPayloadFile:
    source_name: str
    target_relative: str
    size: int


@dataclass(frozen=True)
class ModDescriptor:
    source: Path
    game_key: str
    name: str
    container_kind: str
    mod_type: str
    type_label: str
    target_root: str
    total_size: int
    files: tuple[ModPayloadFile, ...]
    warnings: tuple[str, ...] = ()
    error: str = ""

    @property
    def installable(self) -> bool:
        return bool(self.files) and not self.error and self.mod_type != "unknown"


@dataclass
class ModInstallation:
    id: str
    game_key: str
    source: str
    name: str
    mod_type: str
    type_label: str
    game_directory: str
    installed_at: str
    files: list[str]
    directories: list[str]
    backups: dict[str, str]
    status: str = "installed"
    last_error: str = ""

    @classmethod
    def from_dict(cls, raw: dict) -> "ModInstallation | None":
        if not isinstance(raw, dict):
            return None
        try:
            installation_id = str(raw.get("id") or "").strip()
            game_key = str(raw.get("game_key") or "").strip()
            source = str(raw.get("source") or "").strip()
            game_directory = str(raw.get("game_directory") or "").strip()
            if not installation_id or game_key not in GAME_PROFILES or not source or not game_directory:
                return None
            files = [str(item).replace("\\", "/") for item in raw.get("files", []) if str(item).strip()]
            directories = [
                str(item).replace("\\", "/") for item in raw.get("directories", []) if str(item).strip()
            ]
            raw_backups = raw.get("backups", {})
            backups = {
                str(key).replace("\\", "/"): str(value)
                for key, value in raw_backups.items()
                if str(key).strip() and str(value).strip()
            } if isinstance(raw_backups, dict) else {}
            return cls(
                id=installation_id,
                game_key=game_key,
                source=source,
                name=str(raw.get("name") or Path(source).stem),
                mod_type=str(raw.get("mod_type") or "unknown"),
                type_label=str(raw.get("type_label") or "未知"),
                game_directory=game_directory,
                installed_at=str(raw.get("installed_at") or ""),
                files=files,
                directories=directories,
                backups=backups,
                status=str(raw.get("status") or "installed"),
                last_error=str(raw.get("last_error") or ""),
            )
        except (TypeError, ValueError, OSError):
            return None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "game_key": self.game_key,
            "source": self.source,
            "name": self.name,
            "mod_type": self.mod_type,
            "type_label": self.type_label,
            "game_directory": self.game_directory,
            "installed_at": self.installed_at,
            "files": list(self.files),
            "directories": list(self.directories),
            "backups": dict(self.backups),
            "status": self.status,
            "last_error": self.last_error,
        }


@dataclass
class ModOperationResult:
    ok: bool
    message: str
    errors: list[str] = field(default_factory=list)
    installation: ModInstallation | None = None


def asset_path(name: str) -> Path:
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
    return root / "assets" / name


def app_data_dir() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home())
    path = Path(base) / "BlackMythSaveManager"
    path.mkdir(parents=True, exist_ok=True)
    return path


def backup_root_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    path = Path(base) / "BlackMythSaveManager" / "Backups"
    path.mkdir(parents=True, exist_ok=True)
    return path


def settings_file() -> Path:
    return app_data_dir() / "settings.json"


def load_settings() -> dict:
    path = settings_file()
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(data: dict) -> None:
    path = settings_file()
    tmp = path.with_suffix(".tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def normalize_game_settings(settings: dict) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    raw_games = settings.get("games")
    if isinstance(raw_games, dict):
        for game_key, raw_value in raw_games.items():
            if game_key not in GAME_PROFILES or not isinstance(raw_value, dict):
                continue
            result[game_key] = {
                name: str(raw_value.get(name) or "").strip()
                for name in ("source_directory", "current_save_directory")
            }

    legacy_source = str(settings.get("source_directory") or "").strip()
    legacy_current = str(settings.get("current_save_directory") or "").strip()
    if legacy_source or legacy_current:
        bmw = result.setdefault(BMW_GAME_KEY, {})
        if legacy_source and not bmw.get("source_directory"):
            bmw["source_directory"] = legacy_source
        if legacy_current and not bmw.get("current_save_directory"):
            bmw["current_save_directory"] = legacy_current

    for game_key in GAME_PROFILES:
        result.setdefault(game_key, {"source_directory": "", "current_save_directory": ""})
    return result


def default_mod_library_dir(game_key: str) -> Path:
    folder_name = MOD_LIBRARY_FOLDER_NAMES.get(game_key, game_key)
    return MOD_DEFAULT_LIBRARY_ROOT / folder_name


def normalize_mod_settings(settings: dict) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    raw_mods = settings.get("mods")
    if not isinstance(raw_mods, dict):
        raw_mods = {}
    for game_key in GAME_PROFILES:
        raw_value = raw_mods.get(game_key)
        config = raw_value if isinstance(raw_value, dict) else {}
        library_directory = str(config.get("library_directory") or "").strip()
        game_directory = str(config.get("game_directory") or "").strip()
        result[game_key] = {
            "library_directory": library_directory or str(default_mod_library_dir(game_key)),
            "game_directory": game_directory,
        }
    return result


def normalize_column_widths(raw: object) -> dict[str, dict[str, int]]:
    result: dict[str, dict[str, int]] = {}
    if not isinstance(raw, dict):
        return result
    for table_key, raw_columns in raw.items():
        if not isinstance(table_key, str) or not table_key.strip() or not isinstance(raw_columns, dict):
            continue
        columns: dict[str, int] = {}
        for column, raw_width in raw_columns.items():
            if not isinstance(column, str) or not column.strip():
                continue
            try:
                width = int(round(float(raw_width)))
            except (TypeError, ValueError, OverflowError):
                continue
            if COLUMN_WIDTH_MIN <= width <= COLUMN_WIDTH_MAX:
                columns[column] = width
        if columns:
            result[table_key] = columns
    return result


def initial_game_key(settings: dict) -> str:
    value = str(settings.get("game") or "").strip()
    return value if value in GAME_PROFILES else BMW_GAME_KEY


def game_for_display_name(display_name: str) -> GameProfile:
    return GAME_BY_DISPLAY_NAME.get(display_name, DEFAULT_GAME)


def natural_key(value: str):
    return [int(part) if part.isdigit() else part.casefold() for part in re.split(r"(\d+)", value)]


def format_size(size: int) -> str:
    value = float(max(0, size))
    units = ("B", "KB", "MB", "GB", "TB")
    for unit in units:
        if value < 1024 or unit == units[-1]:
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.2f} {unit}"
        value /= 1024
    return f"{size} B"


def format_time(timestamp: float) -> str:
    if not timestamp:
        return "-"
    return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M")


def safe_relative(path: Path, root: Path) -> str:
    try:
        rel = path.resolve().relative_to(root.resolve())
        return str(rel)
    except (OSError, ValueError):
        return str(path)


def parse_libraryfolders(path: Path) -> set[Path]:
    libraries: set[Path] = set()
    if not path.is_file():
        return libraries
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return libraries
    for match in re.finditer(r'"path"\s*"([^"]+)"', text, flags=re.IGNORECASE):
        raw = match.group(1).replace("\\\\", "\\")
        libraries.add(Path(os.path.expandvars(raw)))
    for match in re.finditer(r'^\s*"\d+"\s*"([A-Za-z]:[^"]+)"', text, flags=re.MULTILINE):
        raw = match.group(1).replace("\\\\", "\\")
        libraries.add(Path(os.path.expandvars(raw)))
    return libraries


def registry_steam_paths() -> set[Path]:
    if os.name != "nt":
        return set()
    paths: set[Path] = set()
    try:
        import winreg
    except ImportError:
        return paths

    locations = (
        (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", ("SteamPath", "InstallPath")),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", ("InstallPath", "SteamPath")),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", ("InstallPath", "SteamPath")),
    )
    for hive, key_name, value_names in locations:
        try:
            with winreg.OpenKey(hive, key_name) as key:
                for value_name in value_names:
                    try:
                        value, _ = winreg.QueryValueEx(key, value_name)
                        if value:
                            paths.add(Path(os.path.expandvars(str(value))))
                    except OSError:
                        continue
        except OSError:
            continue
    return paths


def discover_steam_libraries() -> set[Path]:
    libraries: set[Path] = set(registry_steam_paths())
    for steam_path in list(libraries):
        libraries.add(steam_path / "steamapps")
        libraries.update(parse_libraryfolders(steam_path / "steamapps" / "libraryfolders.vdf"))
        libraries.update(parse_libraryfolders(steam_path / "config" / "libraryfolders.vdf"))

    drive_mask = 0
    if os.name == "nt":
        try:
            drive_mask = ctypes.windll.kernel32.GetLogicalDrives()
        except Exception:
            drive_mask = 0
    for index in range(26):
        if drive_mask and not (drive_mask & (1 << index)):
            continue
        drive = Path(f"{chr(65 + index)}:\\")
        if not drive.exists():
            continue
        libraries.update(
            {
                drive / "SteamLibrary" / "steamapps",
                drive / "Steam" / "steamapps",
                drive / "Games" / "SteamLibrary" / "steamapps",
                drive / "Games" / "Steam" / "steamapps",
            }
        )
    return {path for path in libraries if path.exists()}


def parse_steam_appmanifest(path: Path) -> tuple[str, str] | None:
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    app_id_match = re.search(r'"appid"\s+"(\d+)"', text, flags=re.IGNORECASE)
    install_dir_match = re.search(r'"installdir"\s+"([^"]+)"', text, flags=re.IGNORECASE)
    if app_id_match is None or install_dir_match is None:
        return None
    return app_id_match.group(1), install_dir_match.group(1).replace("\\\\", "\\")


def steamapps_directories(libraries: set[Path] | None = None) -> set[Path]:
    result: set[Path] = set()
    for library in libraries if libraries is not None else discover_steam_libraries():
        if library.name.casefold() == "steamapps":
            result.add(library)
        elif (library / "steamapps").is_dir():
            result.add(library / "steamapps")
        elif library.is_dir():
            result.add(library)
    return result


def find_game_steam_app_id(
    game: GameProfile,
    steamapps_paths: set[Path] | None = None,
) -> str | None:
    for steamapps in sorted(steamapps_directories(steamapps_paths), key=lambda path: str(path).casefold()):
        for manifest in sorted(steamapps.glob("appmanifest_*.acf"), key=lambda path: path.name.casefold()):
            metadata = parse_steam_appmanifest(manifest)
            if metadata is None:
                continue
            app_id, install_dir = metadata
            if install_dir.casefold() == game.steam_install_dir.casefold():
                return app_id
    return game.steam_app_id


def find_steam_executable() -> Path | None:
    candidates = set(registry_steam_paths())
    candidates.update(
        {
            Path(r"C:\Program Files (x86)\Steam"),
            Path(r"C:\Program Files\Steam"),
        }
    )
    for root in sorted(candidates, key=lambda path: str(path).casefold()):
        executable = root / "steam.exe"
        if executable.is_file():
            return executable
    return None


def launch_game_from_steam(game: GameProfile) -> tuple[bool, str]:
    app_id = find_game_steam_app_id(game)
    if app_id is None:
        return False, f"未找到《{game.display_name}》对应的 Steam AppID。"

    launch_uri = f"steam://rungameid/{app_id}"
    protocol_error: OSError | None = None
    try:
        os.startfile(launch_uri)
        return True, f"已请求 Steam 启动《{game.display_name}》（AppID {app_id}）。"
    except OSError as error:
        protocol_error = error

    steam_executable = find_steam_executable()
    if steam_executable is None:
        return False, f"无法调用 Steam 启动游戏：{protocol_error}"
    try:
        subprocess.Popen(
            [str(steam_executable), "-applaunch", app_id],
            cwd=str(steam_executable.parent),
            close_fds=True,
        )
    except OSError as error:
        return False, f"无法通过 Steam 启动游戏：{error}"
    return True, f"已请求 Steam 启动《{game.display_name}》（AppID {app_id}）。"


def discover_savegames_roots(game: GameProfile = DEFAULT_GAME) -> list[Path]:
    roots: dict[str, Path] = {}
    candidates: set[Path] = set()
    install_roots: set[Path] = set()
    for library in discover_steam_libraries():
        install_roots.add(library / "common" / game.steam_install_dir)
    install_roots.add(Path(r"E:\SteamLibrary\steamapps\common") / game.steam_install_dir)
    install_roots.add(Path(r"C:\Program Files (x86)\Steam\steamapps\common") / game.steam_install_dir)

    for install_root in install_roots:
        for relative_parts in game.save_relative_paths:
            candidates.add(install_root.joinpath(*relative_parts))

    for candidate in candidates:
        if not candidate.is_dir():
            continue
        try:
            key = str(candidate.resolve()).casefold()
        except OSError:
            key = str(candidate).casefold()
        roots.setdefault(key, candidate)
    return sorted(roots.values(), key=lambda item: os.path.getmtime(item), reverse=True)


def direct_save_files(folder: Path) -> list[Path]:
    try:
        return sorted(
            (item for item in folder.iterdir() if item.is_file() and item.suffix.casefold() == ".sav"),
            key=lambda item: natural_key(item.name),
        )
    except OSError:
        return []


def valid_save_files(folder: Path, game: GameProfile = DEFAULT_GAME) -> list[Path]:
    return [item for item in direct_save_files(folder) if game.matches_save_name(item.name)]


def find_save_file(folder: Path, game: GameProfile = DEFAULT_GAME) -> Path | None:
    files = valid_save_files(folder, game)
    return files[0] if files else None


def is_archive_save_folder(folder: Path, game: GameProfile = DEFAULT_GAME) -> bool:
    try:
        return any(
            item.is_file() and game.matches_detection_save(item.name)
            for item in folder.iterdir()
        )
    except OSError:
        return False


def folder_score(folder: Path, depth: int = 0, game: GameProfile = DEFAULT_GAME) -> float:
    files = valid_save_files(folder, game)
    if not files:
        return float("-inf")
    archive_files = [item for item in files if game.matches_slim_source(item.name)]
    newest = 0.0
    for item in files:
        try:
            newest = max(newest, item.stat().st_mtime)
        except OSError:
            continue
    useful = len(archive_files) if archive_files else len(files)
    return useful * 1000000 + newest - depth * 500000


def detect_actual_save_folder(
    folder: Path,
    max_depth: int = 2,
    game: GameProfile = DEFAULT_GAME,
) -> Path | None:
    folder = Path(folder)
    if not folder.is_dir():
        return None
    candidates: list[tuple[float, Path]] = []
    try:
        children = [item for item in folder.iterdir() if item.is_dir()]
    except OSError:
        children = []
    for child in children:
        if child.name.startswith(".bmw_"):
            continue
        stack: list[tuple[Path, int]] = [(child, 1)]
        while stack:
            current, depth = stack.pop()
            if is_archive_save_folder(current, game):
                candidates.append((folder_score(current, depth, game), current))
            if depth >= max_depth:
                continue
            try:
                for sub in current.iterdir():
                    if sub.is_dir() and not sub.name.startswith(".bmw_"):
                        stack.append((sub, depth + 1))
            except OSError:
                continue

    if candidates:
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates[0][1]
    if is_archive_save_folder(folder, game):
        return folder
    return None


def resolve_current_save_folder(
    path: Path | str | None,
    game: GameProfile = DEFAULT_GAME,
) -> Path | None:
    if path is None:
        return None
    text = str(path).strip().strip('"')
    if not text:
        return None
    folder = Path(text)
    if not folder.is_dir():
        return None
    detected = detect_actual_save_folder(folder, game=game)
    if detected is not None:
        return detected
    return folder


def auto_detect_current_save(game: GameProfile = DEFAULT_GAME) -> Path | None:
    for root in discover_savegames_roots(game):
        detected = detect_actual_save_folder(root, game=game)
        if detected is not None:
            return detected
        if not game.exact_file_mode and root.name.casefold() == "savegames":
            try:
                children = [item for item in root.iterdir() if item.is_dir()]
            except OSError:
                children = []
            if len(children) == 1:
                return children[0]
    return None


def is_valid_game_directory(game: GameProfile, path: Path | str | None) -> bool:
    if path is None:
        return False
    folder = Path(str(path).strip().strip('"'))
    if not folder.is_dir():
        return False
    if game.key == BMW_GAME_KEY:
        return (folder / "b1" / "Binaries" / "Win64").is_dir() or (
            folder / "b1" / "Content" / "Paks"
        ).is_dir()
    if game.key == PBZ_GAME_KEY:
        return (folder / "ProjectPBZ").is_dir() and (folder / "platform" / "steam").is_dir()
    return False


def detect_game_install_dir(game: GameProfile = DEFAULT_GAME) -> Path | None:
    for save_root in discover_savegames_roots(game):
        candidate = save_root
        while candidate.parent != candidate:
            if candidate.name.casefold() == game.steam_install_dir.casefold() and is_valid_game_directory(game, candidate):
                return candidate
            candidate = candidate.parent

    candidates: set[Path] = set()
    for library in discover_steam_libraries():
        candidates.add(library / "common" / game.steam_install_dir)
        candidates.add(library.parent / "common" / game.steam_install_dir)
    candidates.add(Path(r"E:\SteamLibrary\steamapps\common") / game.steam_install_dir)
    candidates.add(Path(r"C:\Program Files (x86)\Steam\steamapps\common") / game.steam_install_dir)
    for candidate in sorted(candidates, key=lambda item: str(item).casefold()):
        if is_valid_game_directory(game, candidate):
            return candidate
    return None


def mod_installations_file() -> Path:
    return app_data_dir() / "mod_installations.json"


def _mod_backup_root_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    path = Path(base) / "BlackMythSaveManager" / "ModBackups"
    path.mkdir(parents=True, exist_ok=True)
    return path


def load_mod_installations(path: Path | str | None = None) -> list[ModInstallation]:
    target = Path(path) if path is not None else mod_installations_file()
    if not target.is_file():
        return []
    try:
        with target.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return []
    raw_items = data.get("installations", []) if isinstance(data, dict) else []
    if not isinstance(raw_items, list):
        return []
    result: list[ModInstallation] = []
    seen: set[str] = set()
    for raw in raw_items:
        installation = ModInstallation.from_dict(raw)
        if installation is None or installation.id in seen:
            continue
        seen.add(installation.id)
        result.append(installation)
    return result


def save_mod_installations(installations: list[ModInstallation], path: Path | str | None = None) -> None:
    target = Path(path) if path is not None else mod_installations_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    data = {
        "version": MOD_INSTALLATIONS_VERSION,
        "installations": [item.to_dict() for item in installations],
    }
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, target)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _normalize_mod_entry_name(name: str) -> str:
    text = name.replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _entry_parts(name: str) -> tuple[str, ...] | None:
    normalized = _normalize_mod_entry_name(name)
    path = PurePosixPath(normalized)
    parts = path.parts
    if (
        not parts
        or path.is_absolute()
        or path.drive
        or any(part in ("", ".", "..") or ":" in part for part in parts)
    ):
        return None
    return parts


def _find_parts(parts: tuple[str, ...], sequence: tuple[str, ...]) -> int:
    folded = tuple(part.casefold() for part in parts)
    wanted = tuple(part.casefold() for part in sequence)
    limit = len(folded) - len(wanted) + 1
    for index in range(max(0, limit)):
        if folded[index:index + len(wanted)] == wanted:
            return index
    return -1


def _common_target_root(targets: list[str]) -> str:
    if not targets:
        return ""
    paths = [PurePosixPath(target).parts for target in targets]
    common = list(paths[0])
    for parts in paths[1:]:
        limit = min(len(common), len(parts))
        index = 0
        while index < limit and common[index].casefold() == parts[index].casefold():
            index += 1
        common = common[:index]
    if len(paths) == 1 and common == list(paths[0]):
        common = common[:-1]
    return PurePosixPath(*common).as_posix() if common else ""


def _map_with_prefix(name: str, index: int, prefix: tuple[str, ...] = ()) -> str | None:
    parts = _entry_parts(name)
    if parts is None or index < 0 or index >= len(parts):
        return None
    target = PurePosixPath(*(prefix + parts[index:]))
    return target.as_posix()


def _detect_wrapped_ue4ss_mod(
    files: list[tuple[str, int]],
    mods_prefix: tuple[str, ...],
    fallback_name: str,
) -> list[tuple[str, str, int]]:
    wrappers: set[str] = set()
    direct_layout = False
    for name, _size in files:
        parts = _entry_parts(name)
        if parts is None:
            continue
        basenames = {part.casefold() for part in parts}
        looks_like_ue4ss = "scripts" in basenames and (
            "main.lua" in basenames or "main.dll" in basenames
        )
        if not looks_like_ue4ss:
            continue
        if len(parts) >= 2 and parts[1].casefold() == "scripts":
            wrappers.add(parts[0])
        elif parts[0].casefold() == "scripts":
            direct_layout = True

    if not wrappers and not direct_layout:
        return []
    payload: list[tuple[str, str, int]] = []
    for name, size in files:
        parts = _entry_parts(name)
        if parts is None:
            continue
        if wrappers:
            if parts[0] not in wrappers:
                continue
            target = (PurePosixPath(*mods_prefix) / PurePosixPath(*parts)).as_posix()
        else:
            target = (PurePosixPath(*mods_prefix) / fallback_name / PurePosixPath(*parts)).as_posix()
        payload.append((name, target, size))
    return payload


def _map_bmw_game_payload(name: str) -> str | None:
    parts = _entry_parts(name)
    if parts is None:
        return None
    b1_index = _find_parts(parts, ("b1",))
    binaries_index = _find_parts(parts, ("binaries", "win64"))
    loader_index = _find_parts(parts, ("csharploader",))
    content_index = _find_parts(parts, ("content",))
    if b1_index >= 0:
        return _map_with_prefix(name, b1_index)
    if binaries_index >= 0:
        return _map_with_prefix(name, binaries_index, ("b1",))
    if loader_index >= 0:
        return _map_with_prefix(name, loader_index, ("b1", "Binaries", "Win64"))
    if content_index >= 0:
        return _map_with_prefix(name, content_index, ("b1",))
    basename = parts[-1].casefold()
    if basename in {"version.dll", "hid.dll", "dwmapi.dll"}:
        return (PurePosixPath("b1") / "Binaries" / "Win64" / parts[-1]).as_posix()
    return None


def _detect_bmw_mod_type(
    files: list[tuple[str, int]],
    fallback_name: str = "UnknownMod",
) -> tuple[str, str, list[tuple[str, str, int]], list[str]]:
    csharp_payload: list[tuple[str, str, int]] = []
    csharp_targets: set[str] = set()
    for name, size in files:
        parts = _entry_parts(name)
        if parts is None or _find_parts(parts, ("csharploader",)) < 0:
            continue
        target = _map_bmw_game_payload(name)
        if target and target not in csharp_targets:
            csharp_payload.append((name, target, size))
            csharp_targets.add(target)
    if csharp_payload:
        targets = [target for _name, target, _size in csharp_payload]
        target_names = {PurePosixPath(target).name.casefold() for target in targets}
        has_loader_core = bool(target_names & {"csharpmanager.bin", "csharpmodbase.dll", "harmony.dll"})
        if has_loader_core:
            # Loader distributions also contain sibling proxy DLLs such as version.dll/hid.dll.
            # Treat every game-file entry in that archive as part of the loader bundle so the
            # proxy and any additional helper files are installed together with CSharpLoader.
            for name, size in files:
                target = _map_bmw_game_payload(name)
                if not target or target in csharp_targets:
                    continue
                csharp_payload.append((name, target, size))
                csharp_targets.add(target)
            targets = [target for _name, target, _size in csharp_payload]
            target_names = {PurePosixPath(target).name.casefold() for target in targets}
        has_loader_dll = any(
            target.casefold().endswith("/binaries/win64/version.dll")
            or target.casefold().endswith("/binaries/win64/hid.dll")
            or target.casefold().endswith("/binaries/win64/dwmapi.dll")
            for target in targets
        )
        has_mod_payload = any(
            "mods" in [part.casefold() for part in PurePosixPath(target).parts[:-1]]
            and len(PurePosixPath(target).parts) > 2
            for target in targets
        )
        if has_loader_core or has_loader_dll:
            label = "C# 加载器 / 整合包" if has_mod_payload else "C# 加载器"
            mod_type = "csharp_loader"
        else:
            label = "C# Mod"
            mod_type = "csharp_mod"
        warnings = ["检测到 CSharpLoader 本体，安装时会覆盖加载器文件。"] if has_loader_core or has_loader_dll else []
        return mod_type, label, csharp_payload, warnings

    ue4ss_payload: list[tuple[str, str, int]] = []
    for name, size in files:
        parts = _entry_parts(name)
        if parts is None:
            continue
        b1_index = _find_parts(parts, ("b1",))
        ue4ss_index = _find_parts(parts, ("ue4ss",))
        mods_index = _find_parts(parts, ("mods",))
        if ue4ss_index >= 0:
            if b1_index >= 0:
                target = _map_with_prefix(name, b1_index)
            else:
                target = _map_with_prefix(name, ue4ss_index, ("b1", "Binaries", "Win64"))
        elif mods_index == 0:
            target = _map_with_prefix(name, mods_index, ("b1", "Binaries", "Win64", "ue4ss"))
        else:
            target = None
        if target:
            ue4ss_payload.append((name, target, size))
    if ue4ss_payload:
        targets = [target for _name, target, _size in ue4ss_payload]
        has_core = any(PurePosixPath(target).name.casefold() in {"ue4ss.dll", "dwmapi.dll"} for target in targets)
        has_mod = any("mods" in [part.casefold() for part in PurePosixPath(target).parts] for target in targets)
        if has_core and has_mod:
            label = "UE4SS 本体 + Mod"
        elif has_core:
            label = "UE4SS 本体"
        else:
            label = "UE4SS Mod"
        return "ue4ss_core" if has_core else "ue4ss_mod", label, ue4ss_payload, []

    wrapped_ue4ss = _detect_wrapped_ue4ss_mod(
        files,
        ("b1", "Binaries", "Win64", "ue4ss", "Mods"),
        fallback_name,
    )
    if wrapped_ue4ss:
        return "ue4ss_mod", "UE4SS Mod", wrapped_ue4ss, []

    pak_payload: list[tuple[str, str, int]] = []
    for name, size in files:
        parts = _entry_parts(name)
        if parts is None or PurePosixPath(name).suffix.casefold() not in MOD_PAK_SUFFIXES:
            continue
        b1_index = _find_parts(parts, ("b1",))
        paks_index = _find_parts(parts, ("content", "paks"))
        if b1_index >= 0 and paks_index > b1_index:
            target = _map_with_prefix(name, b1_index)
        elif paks_index >= 0:
            target = _map_with_prefix(name, paks_index, ("b1",))
        else:
            target = (PurePosixPath("b1") / "Content" / "Paks" / "~mods" / parts[-1]).as_posix()
        pak_payload.append((name, target, size))
    if pak_payload:
        targets = [target for _name, target, _size in pak_payload]
        is_logic = any("logicmods" in [part.casefold() for part in PurePosixPath(target).parts] for target in targets)
        return ("logic_mod" if is_logic else "pak_mod"), ("Logic Mod" if is_logic else "Pak Mod"), pak_payload, []

    generic_payload: list[tuple[str, str, int]] = []
    for name, size in files:
        parts = _entry_parts(name)
        if parts is None:
            continue
        b1_index = _find_parts(parts, ("b1",))
        binaries_index = _find_parts(parts, ("binaries", "win64"))
        content_index = _find_parts(parts, ("content",))
        if b1_index >= 0:
            target = _map_with_prefix(name, b1_index)
        elif binaries_index >= 0:
            target = _map_with_prefix(name, binaries_index, ("b1",))
        elif content_index >= 0:
            target = _map_with_prefix(name, content_index, ("b1",))
        else:
            target = None
        if target:
            generic_payload.append((name, target, size))
    if generic_payload:
        return "game_files", "游戏文件", generic_payload, ["未匹配已知 Mod 类型，将按游戏目录结构安装。"]
    return "unknown", "未识别", [], []


def _detect_pbz_mod_type(
    files: list[tuple[str, int]],
    fallback_name: str = "UnknownMod",
) -> tuple[str, str, list[tuple[str, str, int]], list[str]]:
    ue4ss_payload: list[tuple[str, str, int]] = []
    has_ue4ss_anywhere = any(
        (parts := _entry_parts(name)) is not None and _find_parts(parts, ("ue4ss",)) >= 0
        for name, _size in files
    )
    for name, size in files:
        parts = _entry_parts(name)
        if parts is None:
            continue
        ue4ss_index = _find_parts(parts, ("ue4ss",))
        mods_index = _find_parts(parts, ("mods",))
        basename = parts[-1].casefold()
        if ue4ss_index >= 0:
            target = _map_with_prefix(name, ue4ss_index, ("platform", "steam"))
        elif mods_index >= 0 and mods_index + 1 < len(parts):
            target = _map_with_prefix(name, mods_index, ("platform", "steam", "ue4ss"))
        elif has_ue4ss_anywhere and basename in {"dwmapi.dll", "version.dll"}:
            target = (PurePosixPath("platform") / "steam" / parts[-1]).as_posix()
        else:
            target = None
        if target:
            ue4ss_payload.append((name, target, size))
    if ue4ss_payload:
        targets = [target for _name, target, _size in ue4ss_payload]
        has_core = any(PurePosixPath(target).name.casefold() == "ue4ss.dll" for target in targets)
        has_mod = any("mods" in [part.casefold() for part in PurePosixPath(target).parts] for target in targets)
        if has_core and has_mod:
            label = "UE4SS 本体 + Mod"
        elif has_core:
            label = "UE4SS 本体"
        else:
            label = "UE4SS Mod"
        return "ue4ss_core" if has_core else "ue4ss_mod", label, ue4ss_payload, []

    wrapped_ue4ss = _detect_wrapped_ue4ss_mod(
        files,
        ("platform", "steam", "ue4ss", "Mods"),
        fallback_name,
    )
    if wrapped_ue4ss:
        return "ue4ss_mod", "UE4SS Mod", wrapped_ue4ss, []

    pak_payload: list[tuple[str, str, int]] = []
    for name, size in files:
        parts = _entry_parts(name)
        if parts is None or PurePosixPath(name).suffix.casefold() not in MOD_PAK_SUFFIXES:
            continue
        project_index = _find_parts(parts, ("projectpbz",))
        paks_index = _find_parts(parts, ("content", "paks"))
        if project_index >= 0 and paks_index > project_index:
            target = _map_with_prefix(name, project_index)
        elif paks_index >= 0:
            target = _map_with_prefix(name, paks_index, ("ProjectPBZ",))
        else:
            target = (PurePosixPath("ProjectPBZ") / "Content" / "Paks" / "~mods" / parts[-1]).as_posix()
        pak_payload.append((name, target, size))
    if pak_payload:
        targets = [target for _name, target, _size in pak_payload]
        is_logic = any("logicmods" in [part.casefold() for part in PurePosixPath(target).parts] for target in targets)
        return ("logic_mod" if is_logic else "pak_mod"), ("Logic Mod" if is_logic else "Pak Mod"), pak_payload, []

    generic_payload: list[tuple[str, str, int]] = []
    for name, size in files:
        parts = _entry_parts(name)
        if parts is None:
            continue
        platform_index = _find_parts(parts, ("platform", "steam"))
        project_index = _find_parts(parts, ("projectpbz",))
        if platform_index >= 0:
            target = _map_with_prefix(name, platform_index)
        elif project_index >= 0:
            target = _map_with_prefix(name, project_index)
        else:
            target = None
        if target:
            generic_payload.append((name, target, size))
    if generic_payload:
        return "game_files", "游戏文件", generic_payload, ["未匹配已知 Mod 类型，将按游戏目录结构安装。"]
    return "unknown", "未识别", [], []


def _build_mod_descriptor(
    source: Path,
    game: GameProfile,
    container_kind: str,
    files: list[tuple[str, int]],
    warnings: list[str] | None = None,
) -> ModDescriptor:
    valid_files: list[tuple[str, int]] = []
    seen_names: set[str] = set()
    extra_warnings = list(warnings or [])
    for name, size in files:
        normalized = _normalize_mod_entry_name(name)
        if _entry_parts(normalized) is None:
            extra_warnings.append(f"已忽略不安全的压缩包路径：{name}")
            continue
        if normalized in seen_names:
            extra_warnings.append(f"压缩包包含重复文件，后出现的条目会被忽略：{normalized}")
            continue
        seen_names.add(normalized)
        valid_files.append((normalized, size))

    if game.key == BMW_GAME_KEY:
        mod_type, type_label, payload, detection_warnings = _detect_bmw_mod_type(valid_files, source.stem)
    elif game.key == PBZ_GAME_KEY:
        mod_type, type_label, payload, detection_warnings = _detect_pbz_mod_type(valid_files, source.stem)
    else:
        mod_type, type_label, payload, detection_warnings = "unknown", "未识别", [], []

    payload_files = tuple(
        ModPayloadFile(source_name=name, target_relative=target, size=size)
        for name, target, size in payload
    )
    target_root = _common_target_root([item.target_relative for item in payload_files])
    error = ""
    if not payload_files:
        error = "无法从包内结构识别安装位置。请确认压缩包未多套一层未知目录，或解压后使用文件夹模式。"
    return ModDescriptor(
        source=source,
        game_key=game.key,
        name=source.stem if source.is_file() else source.name,
        container_kind=container_kind,
        mod_type=mod_type,
        type_label=type_label,
        target_root=target_root,
        total_size=sum(item.size for item in payload_files),
        files=payload_files,
        warnings=tuple(extra_warnings + detection_warnings),
        error=error,
    )


def scan_mod_source(source: Path | str, game: GameProfile = DEFAULT_GAME) -> ModDescriptor:
    source = Path(source)
    if source.is_dir():
        files: list[tuple[str, int]] = []
        warnings: list[str] = []
        try:
            for path in source.rglob("*"):
                if not path.is_file():
                    continue
                try:
                    size = path.stat().st_size
                except OSError:
                    size = 0
                files.append((path.relative_to(source).as_posix(), size))
        except OSError as error:
            warnings.append(f"读取 Mod 文件夹失败：{error}")
        return _build_mod_descriptor(source, game, "directory", files, warnings)

    suffix = source.suffix.casefold()
    if suffix in MOD_ZIP_SUFFIXES:
        files = []
        warnings = []
        try:
            with zipfile.ZipFile(source) as archive:
                for info in archive.infolist():
                    if info.is_dir():
                        continue
                    files.append((info.filename, info.file_size))
        except (OSError, zipfile.BadZipFile) as error:
            return ModDescriptor(
                source=source,
                game_key=game.key,
                name=source.stem,
                container_kind="zip",
                mod_type="unknown",
                type_label="压缩包错误",
                target_root="",
                total_size=0,
                files=(),
                error=f"无法读取 ZIP：{error}",
            )
        return _build_mod_descriptor(source, game, "zip", files, warnings)

    if suffix in MOD_PAK_SUFFIXES and suffix != ".sig":
        return _build_mod_descriptor(source, game, "file", [(source.name, source.stat().st_size)])

    if suffix in MOD_UNSUPPORTED_ARCHIVE_SUFFIXES:
        error = f"暂不支持 {suffix} 压缩包，请先解压为文件夹或重新打包为 ZIP。"
    else:
        error = "不支持该文件类型。支持 ZIP、Pak 文件和已解压的 Mod 文件夹。"
    return ModDescriptor(
        source=source,
        game_key=game.key,
        name=source.stem,
        container_kind="unsupported",
        mod_type="unknown",
        type_label="不支持",
        target_root="",
        total_size=0,
        files=(),
        error=error,
    )


def scan_mod_library(library_directory: Path | str, game: GameProfile = DEFAULT_GAME) -> list[ModDescriptor]:
    root = Path(str(library_directory).strip().strip('"'))
    if not root.is_dir():
        return []
    supported_suffixes = MOD_ZIP_SUFFIXES | MOD_PAK_SUFFIXES | MOD_UNSUPPORTED_ARCHIVE_SUFFIXES
    descriptors: list[ModDescriptor] = []
    try:
        children = sorted(root.iterdir(), key=lambda item: natural_key(item.name))
    except OSError:
        return []
    for child in children:
        if child.name.startswith(".") or child.name.startswith("~$"):
            continue
        if child.is_dir() or child.suffix.casefold() in supported_suffixes:
            descriptors.append(scan_mod_source(child, game))
    return descriptors


def _resolve_mod_target(game_directory: Path, relative: str) -> Path:
    root = game_directory.resolve()
    target = (game_directory / Path(*PurePosixPath(relative).parts)).resolve()
    try:
        target.relative_to(root)
    except ValueError as error:
        raise ValueError(f"Mod 目标路径越过游戏目录：{relative}") from error
    return target


def _relative_to_game(game_directory: Path, path: Path) -> str:
    return path.resolve().relative_to(game_directory.resolve()).as_posix()


def _ensure_mod_parent_directories(game_directory: Path, target: Path, created_directories: list[str]) -> None:
    missing: list[Path] = []
    current = target.parent
    root = game_directory.resolve()
    while current != root:
        if current.exists():
            break
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    for folder in reversed(missing):
        folder.mkdir()
        created_directories.append(_relative_to_game(game_directory, folder))


def _write_payload_to_target(
    descriptor: ModDescriptor,
    payload: ModPayloadFile,
    target: Path,
    zip_handle: zipfile.ZipFile | None,
) -> None:
    temp_path: Path | None = None
    try:
        fd, raw_temp = tempfile.mkstemp(prefix=".bm-mod-", dir=str(target.parent))
        os.close(fd)
        temp_path = Path(raw_temp)
        if descriptor.container_kind == "zip":
            if zip_handle is None:
                raise ValueError("ZIP 文件未打开。")
            info = next(
                (
                    entry
                    for entry in zip_handle.infolist()
                    if _normalize_mod_entry_name(entry.filename) == payload.source_name
                ),
                None,
            )
            if info is None:
                raise FileNotFoundError(f"ZIP 内找不到文件：{payload.source_name}")
            with zip_handle.open(info) as source_handle, temp_path.open("wb") as target_handle:
                shutil.copyfileobj(source_handle, target_handle)
        elif descriptor.container_kind == "directory":
            shutil.copy2(descriptor.source / Path(*PurePosixPath(payload.source_name).parts), temp_path)
        elif descriptor.container_kind == "file":
            shutil.copy2(descriptor.source, temp_path)
        else:
            raise ValueError(f"不支持的 Mod 容器：{descriptor.container_kind}")
        os.replace(temp_path, target)
        temp_path = None
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _restore_backup(backup: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_temp = tempfile.mkstemp(prefix=".bm-restore-", dir=str(target.parent))
    os.close(fd)
    temp = Path(raw_temp)
    try:
        shutil.copy2(backup, temp)
        os.replace(temp, target)
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


def _format_mod_file_error(action: str, path: Path, error: OSError) -> str:
    winerror = getattr(error, "winerror", None)
    if isinstance(error, PermissionError) or winerror in {5, 32, 33}:
        reason = "文件被占用或没有权限"
    else:
        reason = "文件操作失败"
    suffix = f"（WinError {winerror}）" if winerror else ""
    return f"{reason}{suffix}：{path}\n{action}失败：{error}"


def _installation_source_key(path: Path | str) -> str:
    try:
        return str(Path(path).resolve()).casefold()
    except OSError:
        return str(Path(path)).casefold()


def _rollback_mod_install(
    game_directory: Path,
    created_files: list[str],
    backups: dict[str, str],
    created_directories: list[str],
) -> tuple[list[str], list[str], dict[str, str], list[str]]:
    errors: list[str] = []
    remaining_files: list[str] = []
    remaining_backups: dict[str, str] = {}
    for relative in reversed(created_files):
        target = _resolve_mod_target(game_directory, relative)
        try:
            target.unlink(missing_ok=True)
        except OSError as error:
            errors.append(_format_mod_file_error("回滚删除", target, error))
            remaining_files.append(relative)
    for relative, backup_text in backups.items():
        backup = Path(backup_text)
        target = _resolve_mod_target(game_directory, relative)
        if relative in remaining_files:
            remaining_backups[relative] = backup_text
            continue
        try:
            if backup.is_file():
                _restore_backup(backup, target)
                backup.unlink(missing_ok=True)
        except OSError as error:
            errors.append(_format_mod_file_error("回滚恢复", target, error))
            remaining_backups[relative] = backup_text
    remaining_directories: list[str] = []
    for relative in sorted(created_directories, key=lambda item: item.count("/"), reverse=True):
        folder = _resolve_mod_target(game_directory, relative)
        try:
            folder.rmdir()
        except FileNotFoundError:
            continue
        except OSError:
            remaining_directories.append(relative)
    return errors, remaining_files, remaining_backups, remaining_directories


def install_mod(
    descriptor: ModDescriptor,
    game_directory: Path | str,
    metadata_path: Path | str | None = None,
    backup_root: Path | str | None = None,
) -> ModOperationResult:
    game = GAME_PROFILES.get(descriptor.game_key)
    if game is None:
        return ModOperationResult(False, "未知游戏，无法安装。")
    game_root = Path(str(game_directory).strip().strip('"'))
    if not is_valid_game_directory(game, game_root):
        return ModOperationResult(False, f"游戏目录无效：{game_root}")
    if not descriptor.installable:
        return ModOperationResult(False, descriptor.error or "该 Mod 无法安装。")

    targets: list[str] = []
    for payload in descriptor.files:
        try:
            target = _resolve_mod_target(game_root, payload.target_relative)
        except ValueError as error:
            return ModOperationResult(False, str(error))
        if payload.target_relative in targets:
            return ModOperationResult(False, f"Mod 内包含重复目标文件：{payload.target_relative}")
        if target.exists() and target.is_dir():
            return ModOperationResult(False, f"目标文件位置已被文件夹占用：{target}")
        targets.append(payload.target_relative)

    installations = load_mod_installations(metadata_path)
    target_set = set(targets)
    for existing in installations:
        conflict = sorted(target_set & set(existing.files))
        if conflict:
            return ModOperationResult(
                False,
                f"目标文件已由已安装 Mod“{existing.name}”管理，请先卸载它：\n{conflict[0]}",
            )

    installation_id = uuid.uuid4().hex
    backups_root = Path(backup_root) if backup_root is not None else _mod_backup_root_dir()
    backup_directory = backups_root / installation_id
    created_files: list[str] = []
    created_directories: list[str] = []
    backups: dict[str, str] = {}
    zip_handle: zipfile.ZipFile | None = None
    try:
        if descriptor.container_kind == "zip":
            zip_handle = zipfile.ZipFile(descriptor.source)
        for payload in descriptor.files:
            target = _resolve_mod_target(game_root, payload.target_relative)
            _ensure_mod_parent_directories(game_root, target, created_directories)
            if target.exists() and payload.target_relative not in backups:
                backup = backup_directory / Path(*PurePosixPath(payload.target_relative).parts)
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, backup)
                backups[payload.target_relative] = str(backup)
            _write_payload_to_target(descriptor, payload, target, zip_handle)
            created_files.append(payload.target_relative)
    except Exception as error:
        rollback_errors, remaining_files, remaining_backups, remaining_directories = _rollback_mod_install(
            game_root, created_files, backups, created_directories
        )
        partial_installation: ModInstallation | None = None
        if remaining_files or remaining_backups or remaining_directories:
            partial_installation = ModInstallation(
                id=installation_id,
                game_key=game.key,
                source=str(descriptor.source),
                name=descriptor.name,
                mod_type=descriptor.mod_type,
                type_label=descriptor.type_label,
                game_directory=str(game_root),
                installed_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                files=remaining_files,
                directories=remaining_directories,
                backups=remaining_backups,
                status="partial",
                last_error="\n".join(rollback_errors + [str(error)]),
            )
            installations.append(partial_installation)
            save_mod_installations(installations, metadata_path)
        errors = [f"安装失败：{error}"] + rollback_errors
        return ModOperationResult(
            False,
            "安装失败，已尝试回滚。",
            errors=errors,
            installation=partial_installation,
        )
    finally:
        if zip_handle is not None:
            zip_handle.close()

    installation = ModInstallation(
        id=installation_id,
        game_key=game.key,
        source=str(descriptor.source),
        name=descriptor.name,
        mod_type=descriptor.mod_type,
        type_label=descriptor.type_label,
        game_directory=str(game_root),
        installed_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        files=sorted(created_files),
        directories=sorted(set(created_directories), key=lambda item: (item.count("/"), item)),
        backups=backups,
        status="installed",
    )
    installations.append(installation)
    save_mod_installations(installations, metadata_path)
    return ModOperationResult(
        True,
        f"已安装 {descriptor.name}，共 {len(created_files)} 个文件。",
        installation=installation,
    )


def uninstall_mod(
    installation: ModInstallation,
    metadata_path: Path | str | None = None,
) -> ModOperationResult:
    installations = load_mod_installations(metadata_path)
    stored = next((item for item in installations if item.id == installation.id), installation)
    game_root = Path(stored.game_directory)
    errors: list[str] = []
    remaining_files: list[str] = []
    backup_files = list(stored.backups.values())

    for relative in list(stored.files):
        try:
            target = _resolve_mod_target(game_root, relative)
        except ValueError as error:
            errors.append(str(error))
            remaining_files.append(relative)
            continue
        try:
            if target.exists() or target.is_symlink():
                if target.is_dir():
                    raise IsADirectoryError(f"目标是文件夹，拒绝自动删除：{target}")
                target.unlink()
        except FileNotFoundError:
            continue
        except OSError as error:
            errors.append(_format_mod_file_error("删除", target, error))
            remaining_files.append(relative)

    remaining_backups: dict[str, str] = {}
    for relative, backup_text in list(stored.backups.items()):
        backup = Path(backup_text)
        try:
            target = _resolve_mod_target(game_root, relative)
        except ValueError as error:
            errors.append(str(error))
            remaining_backups[relative] = backup_text
            continue
        if relative in remaining_files:
            remaining_backups[relative] = backup_text
            continue
        if not backup.is_file():
            errors.append(f"备份文件不存在，无法恢复原文件：{backup}")
            continue
        try:
            _restore_backup(backup, target)
            backup.unlink(missing_ok=True)
        except OSError as error:
            errors.append(_format_mod_file_error("恢复原文件", target, error))
            remaining_backups[relative] = backup_text

    remaining_directories: list[str] = []
    if not remaining_files and not remaining_backups:
        for relative in sorted(stored.directories, key=lambda item: item.count("/"), reverse=True):
            try:
                folder = _resolve_mod_target(game_root, relative)
                folder.rmdir()
            except FileNotFoundError:
                continue
            except OSError:
                remaining_directories.append(relative)
    else:
        remaining_directories = list(stored.directories)

    complete = not remaining_files and not remaining_backups
    stored.files = remaining_files
    stored.backups = remaining_backups
    stored.directories = remaining_directories
    stored.status = "installed" if complete else "partial"
    stored.last_error = "\n".join(errors)
    if complete:
        installations = [item for item in installations if item.id != stored.id]
        for backup_text in backup_files:
            try:
                backup = Path(backup_text)
                if backup.parent.is_dir() and not any(backup.parent.iterdir()):
                    backup.parent.rmdir()
            except OSError:
                pass
    elif not any(item.id == stored.id for item in installations):
        installations.append(stored)
    save_mod_installations(installations, metadata_path)
    if complete:
        return ModOperationResult(True, f"已卸载 {stored.name}。", errors=errors)
    return ModOperationResult(
        False,
        f"卸载未完成：仍有 {len(remaining_files)} 个文件，{len(remaining_backups)} 个原文件备份待恢复。",
        errors=errors,
        installation=stored,
    )


@dataclass
class ScanFile:
    path: Path
    name: str
    size: int
    modified: float


@dataclass
class SaveNode:
    path: Path
    name: str
    parent: "SaveNode | None" = None
    children: list["SaveNode"] = field(default_factory=list)
    direct_files: list[ScanFile] = field(default_factory=list)
    total_files: int = 0
    total_size: int = 0
    total_save_dirs: int = 0
    modified: float = 0.0
    game: GameProfile = DEFAULT_GAME

    @property
    def is_save_dir(self) -> bool:
        return any(self.game.matches_save_name(item.name) for item in self.direct_files)

    @property
    def display_files(self) -> list[ScanFile]:
        return [item for item in self.direct_files if self.game.matches_library_file(item.name)]

    @property
    def direct_save_count(self) -> int:
        return sum(1 for item in self.direct_files if self.game.matches_slim_source(item.name))

    def relative_path(self, root: Path) -> str:
        return safe_relative(self.path, root)


def scan_save_tree(
    root: Path,
    game: GameProfile = DEFAULT_GAME,
) -> tuple[SaveNode, dict[str, SaveNode]]:
    root = Path(root)
    if not root.is_dir():
        raise NotADirectoryError(str(root))
    nodes: dict[str, SaveNode] = {}
    errors: list[str] = []

    def onerror(error: OSError) -> None:
        errors.append(str(error))

    for current_text, dir_names, file_names in os.walk(root, topdown=True, onerror=onerror):
        current = Path(current_text)
        dir_names[:] = sorted(
            (name for name in dir_names if not name.startswith(".bmw_")),
            key=natural_key,
        )
        file_names.sort(key=natural_key)
        files: list[ScanFile] = []
        newest = 0.0
        for name in file_names:
            path = current / name
            try:
                stat = path.stat()
            except OSError:
                continue
            newest = max(newest, stat.st_mtime)
            files.append(ScanFile(path=path, name=name, size=stat.st_size, modified=stat.st_mtime))
        try:
            folder_modified = current.stat().st_mtime
        except OSError:
            folder_modified = newest
        nodes[str(current)] = SaveNode(
            path=current,
            name=current.name or str(current),
            direct_files=files,
            modified=max(newest, folder_modified),
            game=game,
        )

    root_node = nodes[str(root)]
    for current_text, node in list(nodes.items()):
        current = Path(current_text)
        if current == root:
            continue
        parent = nodes.get(str(current.parent), root_node)
        node.parent = parent
        parent.children.append(node)

    def aggregate(node: SaveNode) -> tuple[int, int, int]:
        total_files = len(node.direct_files)
        total_size = sum(item.size for item in node.direct_files)
        save_dirs = 1 if node.is_save_dir else 0
        for child in node.children:
            child_files, child_size, child_saves = aggregate(child)
            total_files += child_files
            total_size += child_size
            save_dirs += child_saves
        node.total_files = total_files
        node.total_size = total_size
        node.total_save_dirs = save_dirs
        return total_files, total_size, save_dirs

    aggregate(root_node)
    return root_node, nodes


def node_has_slim_source(node: SaveNode) -> bool:
    if any(node.game.matches_slim_source(item.name) for item in node.direct_files):
        return True
    return any(node_has_slim_source(child) for child in node.children)


def node_has_slim_target(node: SaveNode) -> bool:
    keep_name = node.game.slim_keep_file.casefold()
    if any(item.name.casefold() == keep_name for item in node.direct_files):
        return True
    return any(node_has_slim_target(child) for child in node.children)


def collect_slim_targets(node: SaveNode) -> list[Path]:
    keep_name = node.game.slim_keep_file.casefold()
    targets = [item.path for item in node.direct_files if item.name.casefold() != keep_name]
    for child in node.children:
        targets.extend(collect_slim_targets(child))
    return targets


def backup_current_save(
    source: Path,
    destination: Path,
    game: GameProfile = DEFAULT_GAME,
) -> Path:
    destination = Path(destination)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
    folder_name = destination.name or "SaveGames"
    backup_path = backup_root_dir() / f"{folder_name}_{timestamp}"
    counter = 1
    while backup_path.exists():
        backup_path = backup_root_dir() / f"{folder_name}_{timestamp}_{counter}"
        counter += 1
    shutil.copytree(destination, backup_path)
    metadata = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "game": game.key,
        "game_name": game.display_name,
        "source_archive": str(source),
        "original_current_path": str(destination),
    }
    try:
        (backup_path / "_backup_info.json").write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError:
        pass
    return backup_path


def is_subpath(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except (OSError, ValueError):
        return False


def configure_tk_scaling(root: tk.Tk) -> float:
    try:
        dpi = float(root.winfo_fpixels("1i"))
    except tk.TclError:
        dpi = 96.0
    if dpi <= 0:
        dpi = 96.0
    scale = max(1.0, min(3.0, dpi / 96.0))
    try:
        root.tk.call("tk", "scaling", dpi / 72.0)
    except tk.TclError:
        pass
    return scale


def copy_tree_in_place(source: Path, destination: Path) -> list[str]:
    warnings: list[str] = []
    for current_text, _dir_names, file_names in os.walk(source):
        current = Path(current_text)
        relative = current.relative_to(source)
        target_dir = destination / relative
        target_dir.mkdir(parents=True, exist_ok=True)
        for name in file_names:
            target = target_dir / name
            if name.casefold() == USER_SETTING_SAVE.casefold() and target.exists():
                continue
            shutil.copy2(current / name, target)

    for current_text, dir_names, file_names in os.walk(destination, topdown=False):
        current = Path(current_text)
        relative = current.relative_to(destination)
        for name in file_names:
            if name.casefold() == USER_SETTING_SAVE.casefold():
                continue
            source_file = source / relative / name
            if source_file.is_file():
                continue
            target = current / name
            try:
                target.unlink()
            except OSError as error:
                warnings.append(f"无法删除旧文件 {target}: {error}")
        for name in dir_names:
            source_dir = source / relative / name
            if source_dir.is_dir():
                continue
            target = current / name
            try:
                target.rmdir()
            except OSError as error:
                warnings.append(f"无法删除旧目录 {target}: {error}")
    return warnings


def copy_exact_save_file(source_file: Path, target: Path, allow_locked: bool = False) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f".save_manager_{uuid.uuid4().hex[:10]}.tmp")
    try:
        shutil.copy2(source_file, temp)
        try:
            os.replace(temp, target)
        except OSError:
            if not allow_locked:
                raise
            shutil.copy2(source_file, target)
    finally:
        temp.unlink(missing_ok=True)


def copy_save_folder(
    source: Path,
    destination: Path,
    game: GameProfile = DEFAULT_GAME,
) -> None:
    source = Path(source)
    destination = Path(destination)
    if game.exact_save_file is None:
        shutil.copytree(source, destination)
        return
    source_file = find_save_file(source, game)
    if source_file is None:
        raise FileNotFoundError(f"源存档目录中没有 {game.slim_keep_file}。")
    destination.mkdir(parents=True, exist_ok=False)
    copy_exact_save_file(source_file, destination / game.exact_save_file)


def apply_save_folder(
    source: Path,
    destination: Path,
    allow_locked: bool = False,
    game: GameProfile = DEFAULT_GAME,
) -> list[str]:
    source = Path(source).resolve()
    destination = Path(destination).resolve()
    if not source.is_dir():
        raise FileNotFoundError(f"源存档目录不存在: {source}")
    source_file = find_save_file(source, game) if game.exact_file_mode else None
    if game.exact_file_mode and source_file is None:
        raise ValueError(f"所选目录中没有 {game.slim_keep_file}。")
    if not game.exact_file_mode and not direct_save_files(source):
        raise ValueError("所选目录中没有 .sav 存档文件。")
    if destination.exists() and not destination.is_dir():
        raise NotADirectoryError(f"当前存档路径不是文件夹: {destination}")
    if source == destination:
        raise ValueError("源存档和当前存档是同一个目录，无需覆盖。")
    if is_subpath(destination, source) or is_subpath(source, destination):
        raise ValueError("源存档与当前存档存在包含关系，拒绝执行以避免递归覆盖。")

    destination.parent.mkdir(parents=True, exist_ok=True)
    if game.exact_save_file is not None:
        destination.mkdir(parents=True, exist_ok=True)
        assert source_file is not None
        copy_exact_save_file(
            source_file,
            destination / game.exact_save_file,
            allow_locked=allow_locked,
        )
        return []

    if not destination.exists():
        shutil.copytree(source, destination)
        return []

    if allow_locked:
        return copy_tree_in_place(source, destination)

    if destination.name.casefold() == "savegames":
        sync_tree_in_place(source, destination)
        return []

    token = uuid.uuid4().hex[:10]
    temp = destination.parent / f".bmw_new_{destination.name}_{token}"
    old = destination.parent / f".bmw_old_{destination.name}_{token}"
    if temp.exists():
        shutil.rmtree(temp)
    shutil.copytree(source, temp)
    preserved_setting = destination / USER_SETTING_SAVE
    if preserved_setting.is_file():
        shutil.copy2(preserved_setting, temp / USER_SETTING_SAVE)
    moved_old = False
    try:
        os.replace(destination, old)
        moved_old = True
        os.replace(temp, destination)
    except OSError as error:
        if moved_old and old.exists() and not destination.exists():
            os.replace(old, destination)
        if temp.exists():
            shutil.rmtree(temp, ignore_errors=True)
        winerror = getattr(error, "winerror", None)
        if allow_locked and (isinstance(error, PermissionError) or winerror in (5, 32, 33)):
            return copy_tree_in_place(source, destination)
        raise
    else:
        shutil.rmtree(old, ignore_errors=True)
        return []


def sync_tree_in_place(source: Path, destination: Path) -> None:
    token = uuid.uuid4().hex[:10]
    staging = destination.parent / f".bmw_stage_{destination.name}_{token}"
    if staging.exists():
        shutil.rmtree(staging)
    shutil.copytree(source, staging)
    preserved_setting = destination / USER_SETTING_SAVE
    if preserved_setting.is_file():
        shutil.copy2(preserved_setting, staging / USER_SETTING_SAVE)
    try:
        for item in list(destination.iterdir()):
            if item.is_dir() and not item.is_symlink():
                shutil.rmtree(item)
            else:
                item.unlink()
        for item in staging.iterdir():
            os.replace(item, destination / item.name)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def is_game_running(game: GameProfile = DEFAULT_GAME) -> bool:
    try:
        return find_game_process_id(game) is not None
    except (OSError, ctypes.ArgumentError):
        return False


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


class MODULEENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("th32ModuleID", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("GlblcntUsage", wintypes.DWORD),
        ("ProccntUsage", wintypes.DWORD),
        ("modBaseAddr", ctypes.c_void_p),
        ("modBaseSize", wintypes.DWORD),
        ("hModule", ctypes.c_void_p),
        ("szModule", wintypes.WCHAR * 256),
        ("szExePath", wintypes.WCHAR * 260),
    ]


_KERNEL32 = None


def _kernel32():
    global _KERNEL32
    if _KERNEL32 is not None:
        return _KERNEL32
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.Module32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MODULEENTRY32W)]
    kernel32.Module32FirstW.restype = wintypes.BOOL
    kernel32.Module32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MODULEENTRY32W)]
    kernel32.Module32NextW.restype = wintypes.BOOL
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.VirtualAllocEx.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        ctypes.c_size_t,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    kernel32.VirtualAllocEx.restype = ctypes.c_void_p
    kernel32.VirtualFreeEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_size_t, wintypes.DWORD]
    kernel32.VirtualFreeEx.restype = wintypes.BOOL
    kernel32.WriteProcessMemory.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    kernel32.WriteProcessMemory.restype = wintypes.BOOL
    kernel32.GetProcAddress.argtypes = [wintypes.HMODULE, ctypes.c_char_p]
    kernel32.GetProcAddress.restype = ctypes.c_void_p
    kernel32.CreateRemoteThread.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.CreateRemoteThread.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.GetExitCodeThread.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeThread.restype = wintypes.BOOL
    _KERNEL32 = kernel32
    return kernel32


_USER32 = None


def _user32():
    global _USER32
    if _USER32 is not None:
        return _USER32
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.EnumWindows.argtypes = [
        ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM),
        wintypes.LPARAM,
    ]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    _USER32 = user32
    return user32


def native_root_dir() -> Path:
    bundle_root = getattr(sys, "_MEIPASS", None)
    if bundle_root:
        return Path(bundle_root) / "native"
    candidates = [
        Path(__file__).resolve().parents[1] / "native",
        Path(sysconfig.get_path("data")) / "native",
        Path(sys.prefix) / "native",
    ]
    for candidate in candidates:
        if (candidate / "pbz_bridge.dll").is_file() or (candidate / "pbz_bridge" / "pbz_bridge.dll").is_file():
            return candidate
    return candidates[0]


def pbz_bridge_source_paths() -> tuple[Path, Path]:
    native = native_root_dir()
    bridge_candidates = [
        native / "pbz_bridge.dll",
        native / "pbz_bridge" / "pbz_bridge.dll",
        native / "pbz_bridge" / "build" / "pbz_bridge.dll",
    ]
    oodle_candidates = [
        native / "oo2core_9_win64.dll",
        native / "pbz_bridge" / "oo2core_9_win64.dll",
    ]
    bridge = next((path for path in bridge_candidates if path.is_file()), None)
    oodle = next((path for path in oodle_candidates if path.is_file()), None)
    if bridge is None or oodle is None:
        raise FileNotFoundError("缺少 PBZ 内存桥接组件（pbz_bridge.dll / oo2core_9_win64.dll）。")
    return bridge, oodle


def _cleanup_stale_runtime_versions(base: Path, current: Path, prefix: str) -> None:
    try:
        base_resolved = base.resolve()
        candidates = list(base.iterdir())
    except OSError:
        return
    for candidate in candidates:
        if candidate.name == current.name or not candidate.name.startswith(prefix):
            continue
        try:
            if candidate.is_symlink() or not candidate.is_dir():
                continue
            if candidate.resolve().parent != base_resolved:
                continue
            shutil.rmtree(candidate, ignore_errors=True)
        except OSError:
            continue


def ensure_pbz_bridge_runtime() -> tuple[Path, Path]:
    if os.name != "nt":
        raise RuntimeError("PBZ 内存注入仅支持 Windows。")
    bridge, oodle = pbz_bridge_source_paths()
    digest = hashlib.sha256(bridge.read_bytes()).hexdigest()[:12]
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "BlackMythSaveManager" / "PBZBridge"
    runtime = base / f"bridge-{digest}"
    runtime.mkdir(parents=True, exist_ok=True)
    bridge_target = runtime / f"pbz_bridge_{digest}.dll"
    oodle_target = runtime / "oo2core_9_win64.dll"
    for source, target in ((bridge, bridge_target), (oodle, oodle_target)):
        source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
        target_hash = hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else ""
        if source_hash != target_hash:
            shutil.copy2(source, target)
    _cleanup_stale_runtime_versions(base, runtime, "bridge-")
    return bridge_target, oodle_target


def ensure_speedhack_runtime() -> Path:
    if os.name != "nt":
        raise RuntimeError("游戏速度修改仅支持 Windows。")
    native = native_root_dir()
    candidates = [
        native / "TrSpeedHack_x64.dll",
        native / "speedhack" / "TrSpeedHack_x64.dll",
    ]
    source = next((path for path in candidates if path.is_file()), None)
    if source is None:
        raise FileNotFoundError("缺少游戏速度组件 TrSpeedHack_x64.dll。")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()[:12]
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "BlackMythSaveManager" / "SpeedHack"
    runtime = base / f"speedhack-{digest}"
    runtime.mkdir(parents=True, exist_ok=True)
    target = runtime / "TrSpeedHack_x64.dll"
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    target_hash = hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else ""
    if source_hash != target_hash:
        shutil.copy2(source, target)
    _cleanup_stale_runtime_versions(base, runtime, "speedhack-")
    return target


def _process_has_visible_window(pid: int) -> bool:
    user32 = _user32()
    found = False

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def callback(window, _parameter):
        nonlocal found
        window_pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(window, ctypes.byref(window_pid))
        if window_pid.value == pid and user32.IsWindowVisible(window):
            found = True
            return False
        return True

    user32.EnumWindows(callback, 0)
    return found


def find_game_process_id(game: GameProfile = DEFAULT_GAME) -> int | None:
    if os.name != "nt":
        return None
    kernel32 = _kernel32()
    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:
        return None
    matches: list[int] = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        names = {name.casefold() for name in game.process_names}
        if kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            while True:
                if entry.szExeFile.casefold() in names:
                    matches.append(int(entry.th32ProcessID))
                if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snapshot)
    for candidate in matches:
        if _process_has_visible_window(candidate):
            return candidate
    return matches[0] if matches else None


def _remote_modules(pid: int) -> list[tuple[str, Path | None, int]]:
    kernel32 = _kernel32()
    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000008 | 0x00000010, pid)
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:
        return []
    modules: list[tuple[str, Path | None, int]] = []
    try:
        entry = MODULEENTRY32W()
        entry.dwSize = ctypes.sizeof(MODULEENTRY32W)
        if kernel32.Module32FirstW(snapshot, ctypes.byref(entry)):
            while True:
                module_path = Path(str(entry.szExePath)) if str(entry.szExePath) else None
                modules.append((str(entry.szModule), module_path, int(entry.modBaseAddr or 0)))
                if not kernel32.Module32NextW(snapshot, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snapshot)
    return modules


def _find_remote_module_base(pid: int, module_path: Path) -> int | None:
    target_path = str(module_path.resolve()).casefold()
    target_name = module_path.name.casefold()
    for module_name, module_file, base in _remote_modules(pid):
        same_path = module_file is not None and str(module_file.resolve()).casefold() == target_path
        if same_path or (module_file is None and module_name.casefold() == target_name):
            return base
    return None


def _remote_module_loaded(pid: int, module_name: str) -> bool:
    target = module_name.casefold()
    return any(name.casefold() == target for name, _path, _base in _remote_modules(pid))


def _remote_write(process: int, data: bytes) -> int | None:
    kernel32 = _kernel32()
    address = kernel32.VirtualAllocEx(process, None, len(data), 0x00003000, 0x00000004)
    if not address:
        return None
    written = ctypes.c_size_t()
    buffer = ctypes.create_string_buffer(data, len(data))
    if not kernel32.WriteProcessMemory(
        process,
        address,
        ctypes.cast(buffer, ctypes.c_void_p),
        len(data),
        ctypes.byref(written),
    ):
        kernel32.VirtualFreeEx(process, address, 0, 0x00008000)
        return None
    return int(address)


def _remote_call(process: int, start_address: int, parameter: int, timeout_ms: int) -> tuple[bool, int | None, str]:
    kernel32 = _kernel32()
    thread_id = wintypes.DWORD()
    thread = kernel32.CreateRemoteThread(process, None, 0, start_address, parameter, 0, ctypes.byref(thread_id))
    if not thread:
        return False, None, f"创建远程线程失败（Windows 错误 {ctypes.get_last_error()}）"
    try:
        wait = kernel32.WaitForSingleObject(thread, timeout_ms)
        if wait != 0:
            return False, None, "等待游戏进程响应超时"
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeThread(thread, ctypes.byref(exit_code)):
            return False, None, f"读取远程线程结果失败（Windows 错误 {ctypes.get_last_error()}）"
        return True, int(exit_code.value), ""
    finally:
        kernel32.CloseHandle(thread)


def _parse_pbz_result(text: str, log_path: Path) -> PBZInjectionResult:
    line = text.strip().splitlines()[0] if text.strip() else ""
    match = re.search(
        r"^(ok|fail) slots=(\d+) injected=(\d+) failed=(\d+) error=(.*)$",
        line,
    )
    if match is None:
        return PBZInjectionResult(False, line or "桥接返回格式无效。", log_path=log_path)
    status, slots_text, injected_text, failed_text, error = match.groups()
    ok = status == "ok"
    slots = int(slots_text)
    injected = int(injected_text)
    failed = int(failed_text)
    if ok:
        message = f"已写入游戏内存：{injected}/{slots} 个槽位。"
    else:
        message = error or "桥接返回失败。"
    return PBZInjectionResult(ok, message, slots, injected, failed, log_path)


def inject_pbz_save_to_memory(
    save_file: Path,
    game: GameProfile = PBZ_GAME,
    timeout_ms: int = 30000,
) -> PBZInjectionResult:
    if os.name != "nt":
        return PBZInjectionResult(False, "PBZ 内存注入仅支持 Windows。")
    pid = find_game_process_id(game)
    if pid is None:
        return PBZInjectionResult(False, "未找到正在运行的 PBZ.exe。")
    try:
        bridge_path, oodle_path = ensure_pbz_bridge_runtime()
    except Exception as error:
        return PBZInjectionResult(False, str(error))

    job_dir = app_data_dir() / "pbz_bridge_jobs"
    job_dir.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    job_path = job_dir / f"{token}.ini"
    result_path = job_dir / f"{token}.result.txt"
    log_path = job_dir / f"{token}.log.txt"
    job_path.write_text(
        "\n".join(
            [
                f"save={save_file.resolve()}",
                f"oodle={oodle_path.resolve()}",
                f"result={result_path.resolve()}",
                f"log={log_path.resolve()}",
                "delay_ms=50",
                "",
            ]
        ),
        encoding="utf-8",
    )

    kernel32 = _kernel32()
    process = kernel32.OpenProcess(0x001F0FFF, False, pid)
    if not process:
        return PBZInjectionResult(False, f"无法打开 PBZ.exe（Windows 错误 {ctypes.get_last_error()}；如游戏以管理员运行，请同样以管理员运行本程序）。")

    remote_job = None
    remote_dll = None
    exit_code: int | None = None
    try:
        remote_base = _find_remote_module_base(pid, bridge_path)
        if remote_base is None and _remote_module_loaded(pid, bridge_path.name):
            return PBZInjectionResult(
                False,
                "检测到游戏内已加载另一个版本的 PBZ 桥接。请重启游戏后再执行覆盖，避免重复 Hook。",
            )
        if remote_base is None:
            load_library = kernel32.GetProcAddress(kernel32._handle, b"LoadLibraryW")
            dll_text = str(bridge_path.resolve()).encode("utf-16-le") + b"\x00\x00"
            remote_dll = _remote_write(process, dll_text)
            if not remote_dll:
                return PBZInjectionResult(False, f"无法写入远程 DLL 路径（Windows 错误 {ctypes.get_last_error()}）。")
            ok, exit_code, error = _remote_call(process, int(load_library), remote_dll, 15000)
            if not ok or not exit_code:
                return PBZInjectionResult(False, error or "LoadLibraryW 注入失败。")
            remote_base = _find_remote_module_base(pid, bridge_path)
            if remote_base is None:
                return PBZInjectionResult(False, "桥接 DLL 已加载，但无法定位其模块基址。")

        local_library = ctypes.WinDLL(str(bridge_path))
        local_base = int(local_library._handle)
        local_export = ctypes.cast(local_library.PBZ_RunJobW, ctypes.c_void_p).value
        if not local_export:
            return PBZInjectionResult(False, "桥接 DLL 缺少 PBZ_RunJobW 导出。")
        remote_function = remote_base + (int(local_export) - local_base)

        job_text = str(job_path.resolve()).encode("utf-16-le") + b"\x00\x00"
        remote_job = _remote_write(process, job_text)
        if not remote_job:
            return PBZInjectionResult(False, f"无法写入远程任务路径（Windows 错误 {ctypes.get_last_error()}）。")
        ok, exit_code, error = _remote_call(process, remote_function, remote_job, timeout_ms)
        if not ok:
            return PBZInjectionResult(False, error, log_path=log_path)
    finally:
        if remote_job:
            kernel32.VirtualFreeEx(process, remote_job, 0, 0x00008000)
        if remote_dll:
            kernel32.VirtualFreeEx(process, remote_dll, 0, 0x00008000)
        kernel32.CloseHandle(process)

    try:
        result_text = result_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        result_text = ""
    if not result_text:
        return PBZInjectionResult(False, "桥接进程未返回结果。", log_path=log_path)
    result = _parse_pbz_result(result_text, log_path)
    if not result.ok and exit_code not in (None, 0, 1):
        return PBZInjectionResult(
            False,
            f"桥接线程异常退出码 {exit_code}。",
            result.slots,
            result.injected,
            result.failed,
            log_path,
        )
    return result


class PBZInjectDialog(tk.Toplevel):
    def __init__(self, parent: tk.Misc, save_file: Path):
        super().__init__(parent)
        self.result: PBZInjectionResult | None = None
        self._queue: queue.Queue = queue.Queue()
        self.title("写入游戏内存")
        self.resizable(False, False)
        self.transient(parent)
        self.protocol("WM_DELETE_WINDOW", lambda: None)
        frame = ttk.Frame(self, padding=18)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="正在把存档写入游戏内存", style="DialogTitle.TLabel").pack(anchor="w")
        ttk.Label(
            frame,
            text="桥接正在解密存档，并在游戏线程逐槽调用 ReplaceSaveString。请不要关闭游戏。",
            style="Muted.TLabel",
            wraplength=520,
        ).pack(anchor="w", pady=(6, 12))
        progress = ttk.Progressbar(frame, mode="indeterminate", length=480)
        progress.pack(fill="x")
        progress.start(12)
        self._progress = progress
        self.update_idletasks()
        x = parent.winfo_rootx() + max(0, (parent.winfo_width() - self.winfo_width()) // 2)
        y = parent.winfo_rooty() + max(0, (parent.winfo_height() - self.winfo_height()) // 3)
        self.geometry(f"+{x}+{y}")
        self.grab_set()
        threading.Thread(target=self._worker, args=(save_file,), daemon=True).start()
        self.after(100, self._poll)

    def _worker(self, save_file: Path) -> None:
        try:
            self._queue.put(inject_pbz_save_to_memory(save_file))
        except Exception as error:
            self._queue.put(PBZInjectionResult(False, str(error)))

    def _poll(self) -> None:
        try:
            self.result = self._queue.get_nowait()
        except queue.Empty:
            self.after(100, self._poll)
            return
        self._progress.stop()
        self.destroy()


class SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("wFunc", ctypes.c_uint),
        ("pFrom", ctypes.c_wchar_p),
        ("pTo", ctypes.c_wchar_p),
        ("fFlags", ctypes.c_ushort),
        ("fAnyOperationsAborted", ctypes.c_int),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", ctypes.c_wchar_p),
    ]


def send_paths_to_recycle_bin(paths: list[Path]) -> list[Path]:
    if os.name != "nt":
        return [Path(path) for path in paths]
    existing: list[Path] = []
    seen: set[str] = set()
    for path in paths:
        item = Path(path)
        key = str(item).casefold()
        if key in seen or not item.exists():
            continue
        seen.add(key)
        existing.append(item)
    if not existing:
        return []

    path_buffer = ctypes.create_unicode_buffer("\0".join(str(path) for path in existing) + "\0\0")
    operation = SHFILEOPSTRUCTW()
    operation.wFunc = 3
    operation.pFrom = ctypes.cast(path_buffer, ctypes.c_wchar_p)
    operation.fFlags = 0x0040 | 0x0010 | 0x0004 | 0x0400
    try:
        result = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(operation))
    except Exception:
        return existing
    if result == 0 and not operation.fAnyOperationsAborted:
        return []
    return existing


def send_to_recycle_bin(path: Path) -> bool:
    return not send_paths_to_recycle_bin([Path(path)])


def recycle_paths_in_thread(paths: list[Path]) -> list[Path]:
    initialized = False
    if os.name == "nt":
        try:
            result = ctypes.windll.ole32.CoInitializeEx(None, 0x2)
            initialized = result in (0, 1)
        except Exception:
            initialized = False
    try:
        return send_paths_to_recycle_bin(paths)
    finally:
        if initialized:
            try:
                ctypes.windll.ole32.CoUninitialize()
            except Exception:
                pass


def delete_paths_permanently_in_thread(paths: list[Path]) -> list[str]:
    errors: list[str] = []
    for path in paths:
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            elif path.exists():
                path.unlink()
        except OSError as error:
            errors.append(f"{path}: {error}")
    return errors


class BackupPrompt(tk.Toplevel):
    def __init__(self, parent: tk.Misc, source: Path, destination: Path, game_running: bool = False):
        super().__init__(parent)
        self.result: str | None = None
        self.remember = False
        self.title("覆盖前确认")
        self.resizable(False, False)
        self.transient(parent)
        self.protocol("WM_DELETE_WINDOW", self._cancel)

        frame = ttk.Frame(self, padding=18)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="即将覆盖当前存档", style="DialogTitle.TLabel").pack(anchor="w")
        ttk.Label(
            frame,
            text="建议先备份当前存档，若覆盖结果不符合预期可以恢复。",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(6, 10 if game_running else 14))
        if game_running:
            ttk.Label(
                frame,
                text="检测到游戏正在运行：覆盖后会直接写入游戏内存；建议先回到标题界面。",
                style="Warning.TLabel",
                wraplength=520,
            ).pack(anchor="w", pady=(0, 14))

        info = ttk.Frame(frame)
        info.pack(fill="x")
        info.columnconfigure(1, weight=1)
        ttk.Label(info, text="来源：").grid(row=0, column=0, sticky="nw", pady=2)
        ttk.Label(info, text=str(source), wraplength=500).grid(row=0, column=1, sticky="w", pady=2)
        ttk.Label(info, text="目标：").grid(row=1, column=0, sticky="nw", pady=2)
        ttk.Label(info, text=str(destination), wraplength=500).grid(row=1, column=1, sticky="w", pady=2)

        self.remember_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            frame,
            text="本次运行不再提醒（记住本次选择，重启后恢复提醒）",
            variable=self.remember_var,
        ).pack(anchor="w", pady=(16, 14))

        buttons = ttk.Frame(frame)
        buttons.pack(fill="x")
        ttk.Button(buttons, text="取消", command=self._cancel).pack(side="right", padx=(8, 0))
        ttk.Button(buttons, text="直接覆盖", command=lambda: self._finish("direct")).pack(side="right", padx=(8, 0))
        ttk.Button(buttons, text="备份并覆盖", style="Accent.TButton", command=lambda: self._finish("backup")).pack(side="right")

        self.update_idletasks()
        x = parent.winfo_rootx() + max(0, (parent.winfo_width() - self.winfo_width()) // 2)
        y = parent.winfo_rooty() + max(0, (parent.winfo_height() - self.winfo_height()) // 3)
        self.geometry(f"+{x}+{y}")
        self.grab_set()
        self.focus_force()
        self.bind("<Escape>", lambda _event: self._cancel())

    def _finish(self, result: str) -> None:
        self.result = result
        self.remember = bool(self.remember_var.get())
        self.destroy()

    def _cancel(self) -> None:
        self.result = None
        self.destroy()


class SlimProgressDialog(tk.Toplevel):
    def __init__(self, parent: tk.Misc, total: int, worker_count: int, permanent: bool = False):
        super().__init__(parent)
        self.title("永久删除存档文件" if permanent else "存档瘦身")
        self.resizable(False, False)
        self.transient(parent)
        self.protocol("WM_DELETE_WINDOW", lambda: None)
        self.total = max(1, total)
        self.done = 0
        self.worker_count = worker_count

        frame = ttk.Frame(self, padding=18)
        frame.pack(fill="both", expand=True)
        ttk.Label(
            frame,
            text="正在永久删除剩余文件…" if permanent else "正在后台执行存档瘦身…",
            style="DialogTitle.TLabel",
        ).pack(anchor="w")
        self.detail_var = tk.StringVar(
            value=f"0 / {total}，线程数：{worker_count}（CPU逻辑线程数的一半）"
        )
        ttk.Label(frame, textvariable=self.detail_var, style="Muted.TLabel").pack(anchor="w", pady=(6, 10))
        self.progress = ttk.Progressbar(frame, mode="determinate", maximum=self.total, length=430)
        self.progress.pack(fill="x")
        ttk.Label(frame, text="窗口仍可移动；任务完成前请勿关闭主程序。", style="Muted.TLabel").pack(
            anchor="w", pady=(10, 0)
        )

        self.update_idletasks()
        x = parent.winfo_rootx() + max(0, (parent.winfo_width() - self.winfo_width()) // 2)
        y = parent.winfo_rooty() + max(0, (parent.winfo_height() - self.winfo_height()) // 3)
        self.geometry(f"+{x}+{y}")

    def update_progress(self, done: int) -> None:
        self.done = max(0, min(done, self.total))
        self.progress["value"] = self.done
        self.detail_var.set(
            f"{self.done} / {self.total}，线程数：{self.worker_count}（CPU逻辑线程数的一半）"
        )
        self.update_idletasks()


class ModManagerPanel(ttk.Frame):
    def __init__(
        self,
        parent: tk.Misc,
        parent_app,
        mod_settings: dict[str, dict[str, str]],
        initial_game_key: str,
        persist_callback,
    ) -> None:
        super().__init__(parent)
        self.parent_app = parent_app
        self.mod_settings = mod_settings
        self.persist_callback = persist_callback
        self.active_game_key = initial_game_key if initial_game_key in GAME_PROFILES else DEFAULT_GAME.key
        self.rows: dict[str, tuple[ModDescriptor | None, ModInstallation | None]] = {}
        self.source_keys: dict[str, str] = {}
        self.library_var = tk.StringVar()
        self.game_directory_var = tk.StringVar()
        self.status_var = tk.StringVar(value="正在读取 Mod 库…")

        self._build_ui()
        self._load_game_settings()
        self.after(80, self._refresh)

    def _px(self, value: int | float) -> int:
        scale = getattr(self.parent_app, "dpi_scale", 1.0)
        return max(1, int(round(float(value) * float(scale))))

    @property
    def current_game(self) -> GameProfile:
        return GAME_PROFILES.get(self.active_game_key, DEFAULT_GAME)

    def _game_config(self, game_key: str | None = None) -> dict[str, str]:
        key = game_key or self.active_game_key
        config = self.mod_settings.setdefault(key, {})
        config.setdefault("library_directory", str(default_mod_library_dir(key)))
        config.setdefault("game_directory", "")
        return config

    def _build_ui(self) -> None:
        outer = ttk.Frame(self, padding=self._px(14))
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(2, weight=1)

        paths = ttk.LabelFrame(outer, text=" Mod 库与游戏目录 ", padding=(10, 8))
        paths.grid(row=0, column=0, sticky="ew", pady=(10, 10))
        paths.columnconfigure(1, weight=1)

        ttk.Label(paths, text="Mod 库：").grid(row=0, column=0, sticky="w", pady=3)
        library_entry = ttk.Entry(paths, textvariable=self.library_var)
        library_entry.grid(row=0, column=1, sticky="ew", padx=(0, 8), pady=3)
        library_entry.bind("<Return>", lambda _event: self._refresh())
        ttk.Button(paths, text="浏览…", command=self._browse_library).grid(row=0, column=2, padx=(0, 6), pady=3)
        ttk.Button(paths, text="读取/刷新", command=self._refresh).grid(row=0, column=3, pady=3)

        ttk.Label(paths, text="游戏安装目录：").grid(row=1, column=0, sticky="w", pady=3)
        game_entry = ttk.Entry(paths, textvariable=self.game_directory_var)
        game_entry.grid(row=1, column=1, sticky="ew", padx=(0, 8), pady=3)
        game_entry.bind("<Return>", lambda _event: self._remember_game_paths())
        ttk.Button(paths, text="浏览…", command=self._browse_game_directory).grid(
            row=1, column=2, padx=(0, 6), pady=3
        )
        ttk.Button(paths, text="自动识别", command=self._auto_detect_game_directory).grid(row=1, column=3, pady=3)
        ttk.Label(
            paths,
            text="提示：支持 ZIP、Pak 文件与已解压的 Mod 文件夹；7z/RAR 请先解压。",
            style="Muted.TLabel",
            wraplength=self._px(820),
        ).grid(row=2, column=1, columnspan=3, sticky="w", pady=(4, 0))

        toolbar = ttk.Frame(outer)
        toolbar.grid(row=1, column=0, sticky="new", pady=(0, 8))
        self.install_button = ttk.Button(
            toolbar, text="安装所选 Mod", style="Accent.TButton", command=self._install_selected, state="disabled"
        )
        self.install_button.pack(side="left", padx=(0, 8))
        self.uninstall_button = ttk.Button(
            toolbar, text="卸载所选 Mod", command=self._uninstall_selected, state="disabled"
        )
        self.uninstall_button.pack(side="left", padx=(0, 8))
        ttk.Button(toolbar, text="打开 Mod 库", command=self._open_library).pack(side="left", padx=(0, 8))
        ttk.Button(toolbar, text="打开游戏目录", command=self._open_game_directory).pack(side="left", padx=(0, 8))
        ttk.Button(toolbar, text="打开 Mod 备份目录", command=self._open_mod_backup_root).pack(
            side="left", padx=(0, 8)
        )
        ttk.Button(toolbar, text="刷新", command=self._refresh).pack(side="left")

        paned = ttk.Panedwindow(outer, orient="horizontal")
        paned.grid(row=2, column=0, sticky="nsew")

        list_frame = ttk.Frame(paned, padding=(0, 0, 6, 0))
        list_frame.rowconfigure(0, weight=1)
        list_frame.columnconfigure(0, weight=1)
        paned.add(list_frame, weight=4)

        columns = ("name", "type", "target", "size", "status")
        self.mod_tree = ttk.Treeview(list_frame, columns=columns, show="headings", selectmode="browse")
        headings = {
            "name": "Mod",
            "type": "识别类型",
            "target": "安装位置",
            "size": "大小",
            "status": "状态",
        }
        widths = {"name": 235, "type": 145, "target": 315, "size": 85, "status": 120}
        for column in columns:
            self.mod_tree.heading(column, text=headings[column])
            anchor = "e" if column == "size" else "w"
            self.mod_tree.column(
                column,
                width=self.parent_app._table_column_width_px("mod_tree", column, widths[column]),
                minwidth=self._px(70),
                anchor=anchor,
                stretch=False,
            )
        self.mod_tree.grid(row=0, column=0, sticky="nsew")
        tree_y = ttk.Scrollbar(list_frame, orient="vertical", command=self.mod_tree.yview)
        tree_y.grid(row=0, column=1, sticky="ns")
        tree_x = ttk.Scrollbar(list_frame, orient="horizontal", command=self.mod_tree.xview)
        tree_x.grid(row=1, column=0, sticky="ew")
        self.mod_tree.configure(yscrollcommand=tree_y.set, xscrollcommand=tree_x.set)
        self.mod_tree.tag_configure("installed", foreground="#147a3d", font=("Microsoft YaHei UI", 10, "bold"))
        self.mod_tree.tag_configure("partial", foreground="#b45309", font=("Microsoft YaHei UI", 10, "bold"))
        self.mod_tree.tag_configure("error", foreground="#b91c1c")
        self.mod_tree.tag_configure("ready", foreground="#1f4f82")
        self.mod_tree.bind("<<TreeviewSelect>>", self._on_mod_select)
        self.parent_app._bind_tree_column_widths("mod_tree", self.mod_tree)

        detail_frame = ttk.Frame(paned, padding=(8, 0, 0, 0))
        detail_frame.rowconfigure(1, weight=1)
        detail_frame.columnconfigure(0, weight=1)
        paned.add(detail_frame, weight=3)
        ttk.Label(detail_frame, text="Mod 详情", style="Section.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 6))
        self.detail_text = tk.Text(
            detail_frame,
            wrap="word",
            height=20,
            relief="solid",
            borderwidth=1,
            font=("Microsoft YaHei UI", 9),
            padx=self._px(8),
            pady=self._px(7),
        )
        self.detail_text.grid(row=1, column=0, sticky="nsew")
        detail_y = ttk.Scrollbar(detail_frame, orient="vertical", command=self.detail_text.yview)
        detail_y.grid(row=1, column=1, sticky="ns")
        self.detail_text.configure(yscrollcommand=detail_y.set, state="disabled")

        status = ttk.Frame(outer)
        status.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        status.columnconfigure(0, weight=1)
        ttk.Label(status, textvariable=self.status_var, style="Status.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(
            status,
            text="卸载失败的文件会保留安装记录，退出游戏后可再次卸载。",
            style="Muted.TLabel",
        ).grid(row=0, column=1, sticky="e")

    def _load_game_settings(self) -> None:
        config = self._game_config()
        self.library_var.set(str(config.get("library_directory") or default_mod_library_dir(self.active_game_key)))
        game_directory = str(config.get("game_directory") or "").strip()
        if not game_directory:
            detected = detect_game_install_dir(self.current_game)
            if detected is not None:
                game_directory = str(detected)
                config["game_directory"] = game_directory
        self.game_directory_var.set(game_directory)

    def _remember_game_paths(self) -> None:
        config = self._game_config()
        config["library_directory"] = self.library_var.get().strip()
        config["game_directory"] = self.game_directory_var.get().strip()

    def _persist(self) -> None:
        self._remember_game_paths()
        try:
            self.persist_callback(self.mod_settings)
        except Exception:
            pass

    def set_game(self, game_key: str) -> None:
        if game_key not in GAME_PROFILES or game_key == self.active_game_key:
            return
        self._persist()
        self.active_game_key = game_key
        self._load_game_settings()
        self._refresh()

    def _browse_library(self) -> None:
        initial = self.library_var.get().strip()
        if not Path(initial).is_dir():
            initial = str(default_mod_library_dir(self.active_game_key))
        selected = filedialog.askdirectory(
            parent=self,
            title=f"选择《{self.current_game.display_name}》的 Mod 库",
            initialdir=initial if Path(initial).is_dir() else None,
        )
        if selected:
            self.library_var.set(selected)
            self._refresh()

    def _browse_game_directory(self) -> None:
        initial = self.game_directory_var.get().strip()
        selected = filedialog.askdirectory(
            parent=self,
            title=f"选择《{self.current_game.display_name}》的游戏安装目录",
            initialdir=initial if Path(initial).is_dir() else None,
        )
        if selected:
            self.game_directory_var.set(selected)
            self._persist()
            self._refresh()

    def _auto_detect_game_directory(self, show_message: bool = True) -> bool:
        detected = detect_game_install_dir(self.current_game)
        if detected is None:
            if show_message:
                messagebox.showwarning(
                    "未找到游戏目录",
                    "未能通过 Steam 库或存档路径定位游戏安装目录，请手动选择。",
                    parent=self,
                )
            return False
        self.game_directory_var.set(str(detected))
        self._persist()
        if show_message:
            messagebox.showinfo("已识别游戏目录", str(detected), parent=self)
        self._refresh()
        return True

    def _installation_source_key(self, installation: ModInstallation) -> str:
        return _installation_source_key(installation.source)

    def _refresh(self) -> None:
        selection = self._selected_source_key()
        self._remember_game_paths()
        self._persist()
        for item in self.mod_tree.get_children():
            self.mod_tree.delete(item)
        self.rows.clear()
        self.source_keys.clear()

        library = Path(self.library_var.get().strip().strip('"'))
        if not library.is_dir():
            self.status_var.set(f"Mod 库不存在：{library}")
            self._set_details("Mod 库路径无效。\n\n请点击“浏览…”选择包含 ZIP、Pak 或已解压 Mod 文件夹的目录。")
            self._update_action_buttons()
            return

        self.status_var.set("正在读取 Mod 库…")
        self.update_idletasks()
        descriptors = scan_mod_library(library, self.current_game)
        installations = [item for item in load_mod_installations() if item.game_key == self.active_game_key]
        by_source = {self._installation_source_key(item): item for item in installations}
        used_installations: set[str] = set()
        inserted = 0

        for descriptor in descriptors:
            source_key = _installation_source_key(descriptor.source)
            installation = by_source.get(source_key)
            if installation is not None:
                used_installations.add(installation.id)
            self._insert_mod_row(descriptor, installation, source_key)
            inserted += 1

        for installation in installations:
            if installation.id in used_installations:
                continue
            self._insert_mod_row(None, installation, self._installation_source_key(installation))
            inserted += 1

        installed_count = len(installations)
        partial_count = sum(1 for item in installations if item.status == "partial" or item.files or item.backups)
        summary = f"已读取 {inserted} 个 Mod；已安装 {installed_count} 个"
        if partial_count:
            summary += f"，其中 {partial_count} 个卸载/回滚未完成"
        self.status_var.set(summary)
        target_selection = next(
            (item for item in self.mod_tree.get_children() if self.source_keys.get(item) == selection),
            None,
        )
        children = self.mod_tree.get_children()
        if target_selection is not None:
            self.mod_tree.selection_set(target_selection)
            self.mod_tree.focus(target_selection)
            self.mod_tree.see(target_selection)
        elif children:
            self.mod_tree.selection_set(children[0])
            self.mod_tree.focus(children[0])
        else:
            self._set_details("当前 Mod 库中没有可显示的 Mod。")
            self._update_action_buttons()

    def _insert_mod_row(
        self,
        descriptor: ModDescriptor | None,
        installation: ModInstallation | None,
        source_key: str,
    ) -> None:
        if descriptor is not None:
            name = descriptor.name
            type_label = descriptor.type_label
            target = descriptor.target_root.replace("/", "\\") if descriptor.target_root else "—"
            size = descriptor.total_size
            if installation is not None and installation.status == "partial":
                status, tag = "卸载未完成", "partial"
            elif installation is not None:
                status, tag = "已安装", "installed"
            elif descriptor.error or not descriptor.installable:
                status, tag = "无法识别", "error"
            else:
                status, tag = "未安装", "ready"
        else:
            assert installation is not None
            name = f"{installation.name}（库文件已移走）"
            type_label = installation.type_label
            target_root = _common_target_root(installation.files)
            target = target_root.replace("/", "\\") if target_root else "—"
            size = 0
            partial = installation.status == "partial" or bool(installation.files or installation.backups)
            status, tag = ("卸载未完成", "partial") if partial else ("已安装", "installed")
        item = self.mod_tree.insert(
            "",
            "end",
            values=(name, type_label, target, format_size(size) if size else "—", status),
            tags=(tag,),
        )
        self.rows[item] = (descriptor, installation)
        self.source_keys[item] = source_key

    def _selected_source_key(self) -> str | None:
        selection = self.mod_tree.selection()
        if not selection:
            return None
        return self.source_keys.get(selection[0])

    def _on_mod_select(self, _event=None) -> None:
        selection = self.mod_tree.selection()
        if not selection:
            self._set_details("请选择一个 Mod。")
            self._update_action_buttons()
            return
        descriptor, installation = self.rows.get(selection[0], (None, None))
        self._show_mod_details(descriptor, installation)
        self._update_action_buttons()

    def _absolute_mod_target(self, target_root: str) -> str:
        game_directory = self.game_directory_var.get().strip()
        if not target_root:
            return "—"
        relative = Path(*PurePosixPath(target_root).parts)
        if game_directory:
            return str(Path(game_directory) / relative)
        return f"<游戏目录>\\{relative}"

    def _set_details(self, text: str) -> None:
        self.detail_text.configure(state="normal")
        self.detail_text.delete("1.0", "end")
        self.detail_text.insert("1.0", text)
        self.detail_text.configure(state="disabled")

    def _show_mod_details(
        self,
        descriptor: ModDescriptor | None,
        installation: ModInstallation | None,
    ) -> None:
        lines: list[str] = []
        if descriptor is not None:
            lines.extend(
                [
                    f"名称：{descriptor.name}",
                    f"来源：{descriptor.source}",
                    f"识别类型：{descriptor.type_label}",
                    f"安装位置：{self._absolute_mod_target(descriptor.target_root)}",
                    f"包内文件：{len(descriptor.files)} 个，{format_size(descriptor.total_size)}",
                ]
            )
            if descriptor.error:
                lines.extend(["", f"识别失败：{descriptor.error}"])
            if descriptor.warnings:
                lines.append("")
                lines.extend(f"注意：{warning}" for warning in descriptor.warnings)
        if installation is not None:
            lines.extend(
                [
                    "",
                    f"安装状态：{'卸载未完成' if installation.status == 'partial' else '已安装'}",
                    f"安装时间：{installation.installed_at or '—'}",
                    f"游戏目录：{installation.game_directory}",
                    f"安装文件：{len(installation.files)} 个；待恢复备份：{len(installation.backups)} 个",
                ]
            )
            if installation.last_error:
                lines.extend(["", "最近错误：", installation.last_error])
        if descriptor is not None and descriptor.files:
            lines.extend(["", f"将安装的文件（最多显示 100 个，共 {len(descriptor.files)} 个）："])
            for payload in descriptor.files[:100]:
                lines.append(f"  {payload.target_relative}")
            if len(descriptor.files) > 100:
                lines.append(f"  …其余 {len(descriptor.files) - 100} 个文件未显示")
        elif installation is not None:
            pending = installation.files[:100]
            if pending:
                lines.extend(["", "尚未删除的文件："])
                lines.extend(f"  {relative}" for relative in pending)
            backup_rels = sorted(installation.backups)[:100]
            if backup_rels:
                lines.extend(["", "等待恢复的原文件备份："])
                lines.extend(f"  {relative}" for relative in backup_rels)
        if not lines:
            lines.append("没有可显示的 Mod 信息。")
        self._set_details("\n".join(lines))

    def _update_action_buttons(self) -> None:
        selection = self.mod_tree.selection()
        descriptor, installation = self.rows.get(selection[0], (None, None)) if selection else (None, None)
        can_install = bool(descriptor is not None and descriptor.installable and installation is None)
        can_uninstall = installation is not None
        self.install_button.configure(state="normal" if can_install else "disabled")
        self.uninstall_button.configure(state="normal" if can_uninstall else "disabled")

    def _select_source(self, source_key: str | None) -> None:
        if source_key is None:
            return
        for item in self.mod_tree.get_children():
            if self.source_keys.get(item) == source_key:
                self.mod_tree.selection_set(item)
                self.mod_tree.focus(item)
                self.mod_tree.see(item)
                return

    def _install_selected(self) -> None:
        selection = self.mod_tree.selection()
        descriptor, installation = self.rows.get(selection[0], (None, None)) if selection else (None, None)
        if descriptor is None:
            return
        if installation is not None:
            messagebox.showinfo("已经安装", "该 Mod 已有安装记录，如需更新请先卸载再安装。", parent=self)
            return
        if not descriptor.installable:
            messagebox.showwarning("无法安装", descriptor.error or "该 Mod 结构无法识别。", parent=self)
            return

        game_directory = Path(self.game_directory_var.get().strip().strip('"'))
        if not is_valid_game_directory(self.current_game, game_directory):
            if self._auto_detect_game_directory(show_message=False):
                game_directory = Path(self.game_directory_var.get().strip())
            if not is_valid_game_directory(self.current_game, game_directory):
                messagebox.showwarning(
                    "游戏目录无效",
                    "请先选择正确的游戏安装目录。\n\n"
                    "黑猴应包含 b1 文件夹；影之刃应包含 ProjectPBZ 和 platform\\steam。",
                    parent=self,
                )
                return

        target = self._absolute_mod_target(descriptor.target_root)
        warnings = "".join(f"\n注意：{warning}" for warning in descriptor.warnings)
        message = (
            f"Mod：{descriptor.name}\n"
            f"类型：{descriptor.type_label}\n"
            f"文件：{len(descriptor.files)} 个（{format_size(descriptor.total_size)}）\n"
            f"安装到：{target}{warnings}\n\n"
            "是否继续安装？已有同名文件会先备份，卸载时恢复。"
        )
        if is_game_running(self.current_game):
            message += "\n\n游戏正在运行，安装可能因文件占用失败。建议先完全退出游戏。"
        if not messagebox.askyesno("安装 Mod", message, parent=self):
            return

        source_key = self.source_keys.get(selection[0])
        self.configure(cursor="watch")
        self.status_var.set(f"正在安装 {descriptor.name}…")
        self.update_idletasks()
        try:
            result = install_mod(descriptor, game_directory)
        except Exception as error:
            result = ModOperationResult(False, "安装时发生未处理错误。", errors=[str(error)])
        finally:
            self.configure(cursor="")

        self._refresh()
        self._select_source(source_key)
        if result.ok:
            self.status_var.set(result.message)
            messagebox.showinfo("安装完成", result.message, parent=self)
            return
        details = "\n".join(result.errors[:12]) if result.errors else result.message
        self.status_var.set(result.message)
        if result.installation is not None:
            messagebox.showwarning(
                "安装失败，回滚未完成",
                f"{result.message}\n\n{details}\n\n"
                "已保留卸载记录。请退出游戏或关闭占用文件的程序后，在列表中点击“卸载所选 Mod”重试。",
                parent=self,
            )
        else:
            messagebox.showerror("安装失败", f"{result.message}\n\n{details}", parent=self)

    def _uninstall_selected(self) -> None:
        selection = self.mod_tree.selection()
        descriptor, installation = self.rows.get(selection[0], (None, None)) if selection else (None, None)
        if installation is None:
            return
        running = is_game_running(self.current_game)
        message = (
            f"确定卸载 Mod“{installation.name}”吗？\n\n"
            f"将删除 {len(installation.files)} 个由本程序安装的文件"
        )
        if installation.backups:
            message += f"，并恢复 {len(installation.backups)} 个安装前备份"
        message += "。\n\n只会处理安装清单中的文件，不会删除整个共享目录。"
        if running:
            message += "\n\n游戏正在运行，DLL/Pak 等文件可能被占用；即使卸载失败也会保留记录以便重试。"
        if not messagebox.askyesno("卸载 Mod", message, parent=self):
            return

        source_key = self.source_keys.get(selection[0])
        self.configure(cursor="watch")
        self.status_var.set(f"正在卸载 {installation.name}…")
        self.update_idletasks()
        try:
            result = uninstall_mod(installation)
        except Exception as error:
            result = ModOperationResult(False, "卸载时发生未处理错误。", errors=[str(error)])
        finally:
            self.configure(cursor="")

        self._refresh()
        self._select_source(source_key)
        if result.ok:
            self.status_var.set(result.message)
            if result.errors:
                messagebox.showwarning(
                    "卸载完成，但有警告",
                    f"{result.message}\n\n" + "\n".join(result.errors[:12]),
                    parent=self,
                )
            else:
                messagebox.showinfo("卸载完成", result.message, parent=self)
            return

        details = "\n".join(result.errors[:12]) if result.errors else result.message
        self.status_var.set(result.message)
        messagebox.showwarning(
            "卸载未完成",
            f"{result.message}\n\n{details}\n\n"
            "文件占用通常会在完全退出游戏、关闭 Mod 工具或稍等杀毒软件扫描结束后解除。"
            "安装记录和未完成的备份均已保留，可稍后再次点击“卸载所选 Mod”。",
            parent=self,
        )

    def _open_library(self) -> None:
        path = Path(self.library_var.get().strip().strip('"'))
        if path.is_dir():
            try:
                os.startfile(str(path))
            except OSError as error:
                messagebox.showerror("打开失败", str(error), parent=self)

    def _open_game_directory(self) -> None:
        path = Path(self.game_directory_var.get().strip().strip('"'))
        if path.is_dir():
            try:
                os.startfile(str(path))
            except OSError as error:
                messagebox.showerror("打开失败", str(error), parent=self)

    def _open_mod_backup_root(self) -> None:
        try:
            os.startfile(str(_mod_backup_root_dir()))
        except OSError as error:
            messagebox.showerror("打开失败", str(error), parent=self)


class SaveManagerApp:
    def __init__(self) -> None:
        self.settings = load_settings()
        self.game_settings = normalize_game_settings(self.settings)
        self.mod_settings = normalize_mod_settings(self.settings)
        self.trainer_settings = trainer_core.normalize_trainer_settings(self.settings.get("trainers"))
        self.column_widths = normalize_column_widths(self.settings.get("column_widths"))
        self.active_game_key = initial_game_key(self.settings)
        self.runtime_backup_preference: str | None = None
        self.source_root: Path | None = None
        self.root_node: SaveNode | None = None
        self.tree_game_key: str | None = None
        self.nodes: dict[str, SaveNode] = {}
        self.tree_items: dict[str, str] = {}
        self.item_nodes: dict[str, SaveNode] = {}
        self.selected_node: SaveNode | None = None
        self.slim_running = False
        self.slim_queue: queue.Queue | None = None
        self.slim_dialog: SlimProgressDialog | None = None
        self.slim_target_root: Path | None = None
        self.trainer_panel: trainer_core.TrainerPanel | None = None
        self._suppress_settings = True

        self.root = tk.Tk()
        self.root.title(f"{APP_NAME} {APP_VERSION}")
        icon_ico = asset_path("logo.ico")
        if icon_ico.is_file():
            try:
                self.root.iconbitmap(str(icon_ico))
                self.root.iconbitmap(default=str(icon_ico))
            except tk.TclError:
                pass
        self.dpi_scale = configure_tk_scaling(self.root)
        desired_width = min(self._px(1480), max(self._px(980), self.root.winfo_screenwidth() - self._px(40)))
        desired_height = min(self._px(820), max(self._px(560), self.root.winfo_screenheight() - self._px(100)))
        self.root.minsize(min(self._px(980), desired_width), min(self._px(620), desired_height))
        self.root.geometry(f"{desired_width}x{desired_height}")
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self.game_var = tk.StringVar(value=self.current_game.display_name)
        self.source_var = tk.StringVar()
        self.current_var = tk.StringVar()
        self.path_hint_var = tk.StringVar()
        self.overwrite_hint_var = tk.StringVar()
        self.status_var = tk.StringVar(value="正在初始化…")
        self.summary_var = tk.StringVar(value="请选择存档库")
        self._build_ui()
        self._configure_style()
        self._load_initial_settings()
        self._suppress_settings = False
        self.root.after_idle(self._set_initial_sash)
        self.root.after(120, self._startup_scan)

    @property
    def current_game(self) -> GameProfile:
        return GAME_PROFILES.get(self.active_game_key, DEFAULT_GAME)

    def _configure_style(self) -> None:
        style = ttk.Style(self.root)
        available = style.theme_names()
        if "vista" in available:
            style.theme_use("vista")
        elif "clam" in available:
            style.theme_use("clam")
        try:
            style.configure(".", font=("Microsoft YaHei UI", 10))
            style.configure("Title.TLabel", font=("Microsoft YaHei UI", 18, "bold"))
            style.configure("Section.TLabel", font=("Microsoft YaHei UI", 11, "bold"))
            style.configure("Muted.TLabel", foreground="#5d6675", font=("Microsoft YaHei UI", 9))
            style.configure("DialogTitle.TLabel", font=("Microsoft YaHei UI", 14, "bold"))
            style.configure("Accent.TButton", font=("Microsoft YaHei UI", 10, "bold"))
            style.configure("Warning.TLabel", foreground="#b45309", font=("Microsoft YaHei UI", 10, "bold"))
            style.configure("Treeview", rowheight=self._px(27))
            style.configure("Treeview.Heading", font=("Microsoft YaHei UI", 9, "bold"))
            style.configure("Status.TLabel", foreground="#475569")
        except tk.TclError:
            pass


    def _px(self, value: int | float) -> int:
        return max(1, int(round(float(value) * self.dpi_scale)))

    def _table_column_width_px(self, table_key: str, column: str, default: int) -> int:
        width = self.column_widths.get(table_key, {}).get(column, default)
        return self._px(width)

    def _remember_table_column_width(self, table_key: str, column: str, physical_width: int) -> None:
        if physical_width <= 1:
            return
        logical_width = int(round(float(physical_width) / max(self.dpi_scale, 0.01)))
        logical_width = max(COLUMN_WIDTH_MIN, min(COLUMN_WIDTH_MAX, logical_width))
        columns = self.column_widths.setdefault(table_key, {})
        if columns.get(column) == logical_width:
            return
        columns[column] = logical_width
        self._persist_settings()

    def _tree_columns(self, tree: ttk.Treeview) -> list[str]:
        columns = [str(column) for column in tree["columns"]]
        if "tree" in str(tree.cget("show")).split():
            columns.insert(0, "#0")
        return columns

    def _remember_tree_column_widths(self, table_key: str, tree: ttk.Treeview) -> None:
        if not tree.winfo_exists():
            return
        columns = self.column_widths.setdefault(table_key, {})
        changed = False
        for column in self._tree_columns(tree):
            try:
                physical_width = int(tree.column(column, "width"))
            except (tk.TclError, TypeError, ValueError):
                continue
            logical_width = int(round(float(physical_width) / max(self.dpi_scale, 0.01)))
            logical_width = max(COLUMN_WIDTH_MIN, min(COLUMN_WIDTH_MAX, logical_width))
            if columns.get(column) != logical_width:
                columns[column] = logical_width
                changed = True
        if changed:
            self._persist_settings()

    def _bind_tree_column_widths(self, table_key: str, tree: ttk.Treeview) -> None:
        def capture(_event=None) -> None:
            self.root.after_idle(lambda: self._remember_tree_column_widths(table_key, tree))

        tree.bind("<ButtonRelease-1>", capture, add="+")

    def _set_initial_sash(self) -> None:
        try:
            width = self.paned.winfo_width()
            if width <= 1:
                self.root.after(30, self._set_initial_sash)
                return
            target = max(self._px(820), int(width * 0.64))
            self.paned.sashpos(0, min(target, max(self._px(650), width - self._px(380))))
        except tk.TclError:
            pass

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=self._px(14))
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(1, weight=1)

        header = ttk.Frame(outer)
        header.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        header.columnconfigure(0, weight=1)
        ttk.Label(header, text=APP_NAME, style="Title.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(
            header,
            text="双游戏存档库 · Mod 安装与安全卸载 · 修改器自动连接",
            style="Muted.TLabel",
        ).grid(row=1, column=0, sticky="w", pady=(2, 0))
        header_tools = ttk.Frame(header)
        header_tools.grid(row=0, column=1, rowspan=2, sticky="e")
        ttk.Label(header_tools, text="当前游戏：").pack(side="left", padx=(0, 6))
        self.game_combo = ttk.Combobox(
            header_tools,
            textvariable=self.game_var,
            values=tuple(profile.display_name for profile in GAME_PROFILES.values()),
            state="readonly",
            width=20,
        )
        self.game_combo.pack(side="left", padx=(0, 10))
        self.game_combo.bind("<<ComboboxSelected>>", self._on_game_changed)
        self.launch_button = ttk.Button(header_tools, text="启动游戏", command=self._launch_game)
        self.launch_button.pack(side="left")

        self.notebook = ttk.Notebook(outer)
        self.notebook.grid(row=1, column=0, sticky="nsew")
        self.save_tab = ttk.Frame(self.notebook)
        self.save_tab.columnconfigure(0, weight=1)
        self.save_tab.rowconfigure(2, weight=1)
        self.mod_tab = ttk.Frame(self.notebook)
        self.mod_tab.columnconfigure(0, weight=1)
        self.mod_tab.rowconfigure(0, weight=1)
        self.trainer_tab = ttk.Frame(self.notebook)
        self.trainer_tab.columnconfigure(0, weight=1)
        self.trainer_tab.rowconfigure(0, weight=1)
        self.notebook.add(self.save_tab, text="存档管理")
        self.notebook.add(self.mod_tab, text="Mod 管理")
        self.notebook.add(self.trainer_tab, text="修改器")
        self.notebook.bind("<<NotebookTabChanged>>", self._on_notebook_tab_changed)

        paths = ttk.LabelFrame(self.save_tab, text=" 存档路径设置 ", padding=(10, 8))
        paths.grid(row=0, column=0, sticky="ew", pady=(10, 10))
        paths.columnconfigure(1, weight=1)

        ttk.Label(paths, text="存档库：").grid(row=0, column=0, sticky="w", pady=3)
        source_entry = ttk.Entry(paths, textvariable=self.source_var)
        source_entry.grid(row=0, column=1, sticky="ew", padx=(0, 8), pady=3)
        source_entry.bind("<Return>", lambda _event: self._load_source())
        ttk.Button(paths, text="浏览…", command=self._browse_source).grid(row=0, column=2, padx=(0, 6), pady=3)
        ttk.Button(paths, text="读取/刷新", command=self._load_source).grid(row=0, column=3, pady=3)

        ttk.Label(paths, text="当前存档目录：").grid(row=1, column=0, sticky="w", pady=3)
        current_entry = ttk.Entry(paths, textvariable=self.current_var)
        current_entry.grid(row=1, column=1, sticky="ew", padx=(0, 8), pady=3)
        current_entry.bind("<Return>", lambda _event: self._normalize_current_path(show_message=True))
        ttk.Button(paths, text="浏览…", command=self._browse_current).grid(row=1, column=2, padx=(0, 6), pady=3)
        ttk.Button(paths, text="自动识别", command=self._auto_detect_current).grid(row=1, column=3, pady=3)
        ttk.Label(
            paths,
            textvariable=self.path_hint_var,
            style="Muted.TLabel",
            wraplength=self._px(820),
        ).grid(row=2, column=1, columnspan=3, sticky="w", pady=(4, 0))

        toolbar = ttk.Frame(self.save_tab)
        toolbar.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        self.overwrite_button = ttk.Button(
            toolbar,
            text="覆盖当前存档",
            style="Accent.TButton",
            command=self._overwrite_current,
            state="disabled",
        )
        self.overwrite_button.pack(side="left", padx=(0, 8))
        self.new_button = ttk.Button(toolbar, text="新建存档", command=self._new_save, state="disabled")
        self.new_button.pack(side="left", padx=(0, 8))
        self.new_folder_button = ttk.Button(toolbar, text="新建文件夹", command=self._new_folder, state="disabled")
        self.new_folder_button.pack(side="left", padx=(0, 8))
        self.slim_button = ttk.Button(toolbar, text="存档瘦身", command=self._slim_selected, state="disabled")
        self.slim_button.pack(side="left", padx=(0, 8))
        self.copy_button = ttk.Button(toolbar, text="复制存档", command=self._copy_save, state="disabled")
        self.copy_button.pack(side="left", padx=(0, 8))
        self.delete_button = ttk.Button(toolbar, text="删除存档", command=self._delete_save, state="disabled")
        self.delete_button.pack(side="left", padx=(0, 8))
        self.delete_folder_button = ttk.Button(toolbar, text="删除文件夹", command=self._delete_folder, state="disabled")
        self.delete_folder_button.pack(side="left", padx=(0, 8))
        ttk.Button(toolbar, text="打开所在目录", command=self._open_selected).pack(side="right")
        ttk.Button(toolbar, text="打开备份目录", command=self._open_backup_root).pack(
            side="right", padx=(0, 8)
        )

        self.paned = ttk.Panedwindow(self.save_tab, orient="horizontal")
        self.paned.grid(row=2, column=0, sticky="nsew")

        tree_frame = ttk.Frame(self.paned, padding=(0, 0, 6, 0))
        tree_frame.rowconfigure(0, weight=1)
        tree_frame.columnconfigure(0, weight=1)
        self.paned.add(tree_frame, weight=4)

        columns = ("total_size", "modified")
        self.tree = ttk.Treeview(tree_frame, columns=columns, show="tree headings", selectmode="browse")
        self.tree.heading("#0", text="存档名称")
        self.tree.heading("total_size", text="总大小")
        self.tree.heading("modified", text="修改时间")
        self.tree.column(
            "#0", width=self._table_column_width_px("save_tree", "#0", 360), minwidth=self._px(220), stretch=True
        )
        self.tree.column(
            "total_size",
            width=self._table_column_width_px("save_tree", "total_size", 85),
            minwidth=self._px(75),
            anchor="e",
            stretch=False,
        )
        self.tree.column(
            "modified",
            width=self._table_column_width_px("save_tree", "modified", 135),
            minwidth=self._px(115),
            anchor="center",
            stretch=False,
        )
        self.tree.grid(row=0, column=0, sticky="nsew")
        tree_y = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree.yview)
        tree_y.grid(row=0, column=1, sticky="ns")
        tree_x = ttk.Scrollbar(tree_frame, orient="horizontal", command=self.tree.xview)
        tree_x.grid(row=1, column=0, sticky="ew")
        self.tree.configure(yscrollcommand=tree_y.set, xscrollcommand=tree_x.set)
        self.tree.tag_configure("save", foreground="#147a3d", font=("Microsoft YaHei UI", 10, "bold"))
        self.tree.tag_configure("container", foreground="#2f3b4c")
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)
        self.tree.bind("<Double-1>", self._on_tree_double_click)
        self.tree.bind("<Button-3>", self._show_context_menu)
        self._bind_tree_column_widths("save_tree", self.tree)

        self.context_menu = tk.Menu(self.root, tearoff=0)
        self.context_menu_indices: dict[str, int] = {}

        def add_context_command(label: str, command) -> None:
            self.context_menu.add_command(label=label, command=command)
            self.context_menu_indices[label] = int(self.context_menu.index("end"))

        add_context_command("覆盖当前存档", self._overwrite_current)
        add_context_command("新建存档", self._new_save)
        add_context_command("新建文件夹", self._new_folder)
        add_context_command("存档瘦身", self._slim_selected)
        self.context_menu.add_separator()
        add_context_command("复制存档", self._copy_save)
        add_context_command("删除存档", self._delete_save)
        add_context_command("删除文件夹", self._delete_folder)
        add_context_command("重命名文件夹/存档", self._rename_node)
        self.context_menu.add_separator()
        add_context_command("在资源管理器中打开", self._open_selected)
        add_context_command("刷新目录树", self._load_source)
        add_context_command("自动识别当前存档", self._auto_detect_current)
        add_context_command("打开备份目录", self._open_backup_root)

        detail_frame = ttk.Frame(self.paned, padding=(8, 0, 0, 0))
        detail_frame.rowconfigure(4, weight=1)
        detail_frame.columnconfigure(0, weight=1)
        self.paned.add(detail_frame, weight=1)

        ttk.Label(detail_frame, text="目录详情", style="Section.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(detail_frame, textvariable=self.summary_var, style="Muted.TLabel", wraplength=380).grid(
            row=1, column=0, sticky="ew", pady=(4, 8)
        )
        ttk.Separator(detail_frame, orient="horizontal").grid(row=2, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(detail_frame, text="本目录文件", style="Section.TLabel").grid(row=3, column=0, sticky="w", pady=(0, 5))
        file_columns = ("size", "modified")
        self.file_tree = ttk.Treeview(detail_frame, columns=file_columns, show="tree headings", selectmode="browse")
        self.file_tree.heading("#0", text="文件名")
        self.file_tree.heading("size", text="大小")
        self.file_tree.heading("modified", text="修改时间")
        self.file_tree.column(
            "#0", width=self._table_column_width_px("save_files", "#0", 250), minwidth=self._px(170), stretch=True
        )
        self.file_tree.column(
            "size",
            width=self._table_column_width_px("save_files", "size", 95),
            minwidth=self._px(80),
            anchor="e",
            stretch=False,
        )
        self.file_tree.column(
            "modified",
            width=self._table_column_width_px("save_files", "modified", 165),
            minwidth=self._px(145),
            anchor="center",
            stretch=False,
        )
        self.file_tree.grid(row=4, column=0, sticky="nsew")
        file_y = ttk.Scrollbar(detail_frame, orient="vertical", command=self.file_tree.yview)
        file_y.grid(row=4, column=1, sticky="ns")
        self.file_tree.configure(yscrollcommand=file_y.set)
        self._bind_tree_column_widths("save_files", self.file_tree)

        status = ttk.Frame(self.save_tab)
        status.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        status.columnconfigure(0, weight=1)
        ttk.Label(status, textvariable=self.status_var, style="Status.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(status, textvariable=self.overwrite_hint_var, style="Muted.TLabel").grid(row=0, column=1, sticky="e")

        self.mod_panel = ModManagerPanel(
            self.mod_tab,
            self,
            self.mod_settings,
            self.active_game_key,
            self._persist_mod_settings,
        )
        self.mod_panel.grid(row=0, column=0, sticky="nsew")
        try:
            trainer_bridge_path = ensure_pbz_bridge_runtime()[0]
        except (OSError, RuntimeError, FileNotFoundError):
            trainer_bridge_path = Path()
        try:
            trainer_speedhack_path = ensure_speedhack_runtime()
        except (OSError, RuntimeError, FileNotFoundError):
            trainer_speedhack_path = Path()
        self.trainer_panel = trainer_core.TrainerPanel(
            self.trainer_tab,
            self,
            self.trainer_settings,
            self.active_game_key,
            self._persist_trainer_settings,
            self._px,
            trainer_bridge_path,
            trainer_speedhack_path,
        )
        self.trainer_panel.grid(row=0, column=0, sticky="nsew")


    def _load_initial_settings(self) -> None:
        geometry = self.settings.get("geometry")
        saved_scale = self.settings.get("ui_scale")
        try:
            scale_matches = saved_scale is not None and abs(float(saved_scale) - self.dpi_scale) <= 0.05
        except (TypeError, ValueError):
            scale_matches = False
        if scale_matches and isinstance(geometry, str) and re.match(r"^\d+x\d+[+-]\d+[+-]\d+$", geometry):
            try:
                self.root.geometry(geometry)
            except tk.TclError:
                pass

        self.game_var.set(self.current_game.display_name)
        self._restore_game_paths()
        self._update_path_hint()

    def _remember_active_paths(self) -> None:
        self.game_settings[self.active_game_key] = {
            "source_directory": self.source_var.get().strip(),
            "current_save_directory": self.current_var.get().strip(),
        }

    def _restore_game_paths(self) -> None:
        config = self.game_settings.get(self.active_game_key, {})
        source_text = str(config.get("source_directory") or "").strip()
        if source_text and Path(source_text).is_dir():
            self.source_var.set(source_text)
        elif DEFAULT_ARCHIVE_ROOT is not None and DEFAULT_ARCHIVE_ROOT.is_dir():
            self.source_var.set(str(DEFAULT_ARCHIVE_ROOT))
        else:
            self.source_var.set("")

        current_text = str(config.get("current_save_directory") or "").strip()
        self.current_var.set(current_text if current_text and Path(current_text).is_dir() else "")

    def _update_path_hint(self) -> None:
        if self.current_game.exact_file_mode:
            self.path_hint_var.set(
                f"提示：可选择影之刃零的 SaveGames、Steam 或不同 SteamID 文件夹；"
                f"仅识别 {PBZ_SAVE_FILE}，其他文件不会显示或参与覆盖。"
            )
            self.overwrite_hint_var.set("覆盖仅替换 PBZSaveGame.sav；游戏运行时自动写入内存")
        else:
            self.path_hint_var.set(
                "提示：可直接选择 Steam 的 SaveGames 文件夹，程序会自动定位实际 SteamID 存档目录。"
            )
            self.overwrite_hint_var.set("覆盖会完全替换当前存档内容（UserSetting 设置文件除外）")

    def _reset_game_view(self) -> None:
        self.source_root = None
        self.root_node = None
        self.tree_game_key = None
        self.nodes = {}
        self.tree_items = {}
        self.item_nodes = {}
        self.selected_node = None
        for item in self.tree.get_children():
            self.tree.delete(item)
        self._clear_details()
        self.summary_var.set("请选择存档库")
        self._update_action_buttons()

    def _on_game_changed(self, _event=None) -> None:
        if self.slim_running:
            self.game_var.set(self.current_game.display_name)
            messagebox.showinfo("任务进行中", "存档瘦身正在后台执行，完成后再切换游戏。", parent=self.root)
            return
        profile = game_for_display_name(self.game_var.get())
        if profile.key == self.active_game_key:
            return

        self._remember_active_paths()
        self.active_game_key = profile.key
        self.runtime_backup_preference = None
        self._reset_game_view()
        self._restore_game_paths()
        self._update_path_hint()
        self._set_status(f"已切换到《{profile.display_name}》，正在恢复该游戏配置…")
        if self.mod_panel is not None:
            self.mod_panel.set_game(profile.key)
        if self.trainer_panel is not None:
            self.trainer_panel.set_game(profile.key)
        self._persist_settings()
        self.root.after_idle(lambda game_key=profile.key: self._start_game_scan(game_key))

    def _on_notebook_tab_changed(self, _event=None) -> None:
        if self.trainer_panel is None:
            return
        try:
            selected = self.notebook.select()
        except tk.TclError:
            return
        if selected == str(self.trainer_tab):
            self.trainer_panel.activate()

    def _startup_scan(self) -> None:
        self._start_game_scan(self.active_game_key)

    def _start_game_scan(self, game_key: str) -> None:
        if game_key != self.active_game_key:
            return
        if self.source_var.get().strip():
            self._load_source(select_saved=True)
        if not self._normalize_current_path(show_message=False):
            self._auto_detect_current(show_message=False)

    def _persist_settings(self) -> None:
        if self._suppress_settings:
            return
        self._remember_active_paths()
        data = {
            "version": SETTINGS_VERSION,
            "mods_version": MOD_SETTINGS_VERSION,
            "game": self.active_game_key,
            "games": self.game_settings,
            "mods": self.mod_settings,
            "trainers": self.trainer_settings,
            "trainers_version": trainer_core.TRAINER_SETTINGS_VERSION,
            "column_widths": self.column_widths,
            "geometry": self.root.geometry(),
            "ui_scale": self.dpi_scale,
        }
        save_settings(data)
        self.settings = data

    def _set_status(self, text: str) -> None:
        self.status_var.set(text)

    def _browse_source(self) -> None:
        initial = self.source_var.get().strip() or str(
            DEFAULT_ARCHIVE_ROOT if DEFAULT_ARCHIVE_ROOT is not None and DEFAULT_ARCHIVE_ROOT.exists() else Path.home()
        )
        selected = filedialog.askdirectory(title="选择存档库文件夹", initialdir=initial, mustexist=True)
        if selected:
            self.source_var.set(selected)
            self._load_source()

    def _browse_current(self) -> None:
        initial = self.current_var.get().strip()
        if not initial:
            detected_roots = discover_savegames_roots(self.current_game)
            initial = str(detected_roots[0]) if detected_roots else str(Path.home())
        selected = filedialog.askdirectory(title="选择当前存档文件夹", initialdir=initial, mustexist=True)
        if not selected:
            return
        detected = resolve_current_save_folder(selected, self.current_game)
        self.current_var.set(str(detected or selected))
        if detected and str(detected) != selected:
            self._set_status(f"已从所选目录自动定位实际存档：{detected}")
        else:
            self._set_status(f"当前存档已设置为：{self.current_var.get()}")
        self._persist_settings()
        self._update_action_buttons()

    def _normalize_current_path(self, show_message: bool) -> bool:
        text = self.current_var.get().strip().strip('"')
        if not text:
            return False
        path = Path(text)
        if not path.is_dir():
            if show_message:
                messagebox.showerror("路径无效", f"当前存档文件夹不存在：\n{text}", parent=self.root)
            return False
        game = self.current_game
        detected = resolve_current_save_folder(path, game)
        if detected is None:
            if show_message:
                messagebox.showerror("路径无效", f"无法识别当前存档目录：\n{text}", parent=self.root)
            return False
        if str(detected) != text:
            self.current_var.set(str(detected))
            if show_message:
                self._set_status(f"已自动定位实际存档：{detected}")
        self._persist_settings()
        return True

    def _auto_detect_current(self, show_message: bool = True) -> None:
        game = self.current_game
        self._set_status(f"正在扫描 Steam 库并识别《{game.display_name}》当前存档…")
        self.root.update_idletasks()
        self.root.configure(cursor="watch")
        try:
            detected = auto_detect_current_save(game)
        except Exception:
            detected = None
        finally:
            self.root.configure(cursor="")
        if detected is None:
            self.current_var.set("")
            self._set_status(f"未找到《{game.display_name}》当前存档，请手动选择存档目录。")
            self._persist_settings()
            if show_message:
                if game.exact_file_mode:
                    detail = f"请选择 SaveGames、Steam 或其中的 SteamID 文件夹，目录内需包含 {PBZ_SAVE_FILE}。"
                else:
                    detail = "请点击“浏览…”手动选择 SaveGames 文件夹或其中的 SteamID 文件夹。"
                messagebox.showinfo(
                    "未自动识别",
                    f"没有找到《{game.display_name}》的当前存档。\n\n{detail}",
                    parent=self.root,
                )
        else:
            self.current_var.set(str(detected))
            self._set_status(f"已自动识别当前存档：{detected}")
            self._persist_settings()
        self._update_action_buttons()

    def _load_source(self, select_saved: bool = False) -> None:
        text = self.source_var.get().strip().strip('"')
        if not text:
            self._set_status("请先选择存档库文件夹。")
            return
        root = Path(text)
        if not root.is_dir():
            self._set_status("存档库路径无效。")
            messagebox.showerror("路径无效", f"存档库文件夹不存在：\n{root}", parent=self.root)
            return

        game = self.current_game
        same_root = (
            self.tree_game_key == game.key
            and self.source_root is not None
            and self.source_root == root
        )
        selected_path = self.selected_node.path if same_root and self.selected_node is not None else None
        expanded_paths = set()
        yview = self.tree.yview()
        xview = self.tree.xview()
        top_item = self.tree.identify_row(1)
        top_node = self.item_nodes.get(top_item)
        top_path = top_node.path if top_node is not None else None
        if same_root:
            for item, node in self.item_nodes.items():
                if self.tree.exists(item) and self.tree.item(item, "open"):
                    expanded_paths.add(node.path)

        self.root.configure(cursor="watch")
        self._set_status("正在读取存档目录树…")
        self.root.update_idletasks()
        try:
            root_node, nodes = scan_save_tree(root, game)
        except Exception as error:
            self.root.configure(cursor="")
            self._set_status("读取存档库失败。")
            messagebox.showerror("读取失败", f"无法读取存档库：\n{error}", parent=self.root)
            return
        finally:
            self.root.configure(cursor="")

        self.source_root = root
        self.root_node = root_node
        self.tree_game_key = game.key
        self.nodes = nodes
        self.selected_node = None
        self._populate_tree(
            root_node,
            selected_path=selected_path if same_root else None,
            expanded_paths=expanded_paths if same_root else None,
            top_path=top_path if same_root else None,
            yview=yview if same_root else None,
            xview=xview if same_root else None,
        )
        self.source_var.set(str(root))
        self._persist_settings()

        save_dirs = root_node.total_save_dirs
        self._set_status(f"已读取 {save_dirs} 套存档，共 {root_node.total_files} 个文件。")
        if save_dirs == 0:
            if game.exact_file_mode:
                self.summary_var.set(
                    f"未发现 {PBZ_SAVE_FILE}，但空文件夹和目录结构仍会保留。"
                )
            else:
                self.summary_var.set("未发现 .sav 存档文件，但空文件夹和目录结构仍会保留。")
        self._update_action_buttons()

    def _nearest_tree_item(self, path: Path | None) -> str | None:
        if path is None:
            return None
        candidate = Path(path)
        while True:
            item = self.tree_items.get(str(candidate))
            if item is not None and self.tree.exists(item):
                return item
            if self.source_root is None or candidate == self.source_root or candidate.parent == candidate:
                return None
            candidate = candidate.parent

    def _populate_tree(
        self,
        root_node: SaveNode,
        selected_path: Path | None = None,
        expanded_paths: set[Path] | None = None,
        top_path: Path | None = None,
        yview: tuple[float, float] | None = None,
        xview: tuple[float, float] | None = None,
    ) -> None:
        for item in self.tree.get_children():
            self.tree.delete(item)
        self.tree_items.clear()
        self.item_nodes.clear()

        def insert(node: SaveNode, parent_item: str = "") -> str:
            suffix = "  [存档]" if node.is_save_dir else ""
            item = self.tree.insert(
                parent_item,
                "end",
                text=f"{node.name}{suffix}",
                values=(format_size(node.total_size), format_time(node.modified)),
                tags=("save",) if node.is_save_dir else ("container",),
                open=node is root_node,
            )
            self.tree_items[str(node.path)] = item
            self.item_nodes[item] = node
            for child in node.children:
                insert(child, item)
            return item

        root_item = insert(root_node)
        if expanded_paths is not None:
            for path in expanded_paths:
                item = self.tree_items.get(str(path))
                if item is not None and self.tree.exists(item):
                    self.tree.item(item, open=True)

        selected_item = self._nearest_tree_item(selected_path) or root_item
        self.tree.selection_set(selected_item)
        self.tree.focus(selected_item)
        selected_node = self.item_nodes.get(selected_item, root_node)
        self.selected_node = selected_node
        self._show_node(selected_node)

        def restore_view() -> None:
            top_item = self._nearest_tree_item(top_path)
            if top_item is not None:
                self.tree.see(top_item)
                self.root.update_idletasks()
            if yview is not None:
                self.tree.yview_moveto(max(0.0, min(1.0, yview[0])))
            if xview is not None:
                self.tree.xview_moveto(max(0.0, min(1.0, xview[0])))

        self.root.after_idle(restore_view)

    def _select_path(self, path: Path) -> None:
        item = self.tree_items.get(str(path))
        if item and self.tree.exists(item):
            self.tree.selection_set(item)
            self.tree.focus(item)
            self.tree.see(item)

    def _on_tree_double_click(self, event) -> str | None:
        item = self.tree.identify_row(event.y)
        if not item:
            return None
        node = self.item_nodes.get(item)
        if node is None:
            return None
        self.tree.selection_set(item)
        self.tree.focus(item)
        self.selected_node = node
        self._show_node(node)
        self._update_action_buttons()
        if node.is_save_dir:
            self._open_path(node.path)
        else:
            self.tree.item(item, open=not bool(self.tree.item(item, "open")))
        return "break"

    def _show_context_menu(self, event) -> str | None:
        item = self.tree.identify_row(event.y)
        if item:
            self.tree.selection_set(item)
            self.tree.focus(item)
            node = self.item_nodes.get(item)
            if node is not None:
                self.selected_node = node
                self._show_node(node)
        self._update_action_buttons()
        x_root = event.x_root
        y_root = event.y_root
        self.root.after_idle(lambda: self._post_context_menu(x_root, y_root))
        return "break"

    def _post_context_menu(self, x_root: int, y_root: int) -> None:
        if not self.root.winfo_exists():
            return
        try:
            self.context_menu.tk_popup(x_root, y_root)
        finally:
            self.context_menu.grab_release()

    def _node_has_archive_save(self, node: SaveNode) -> bool:
        return node_has_slim_source(node)

    def _on_tree_select(self, _event=None) -> None:
        selection = self.tree.selection()
        if not selection:
            self.selected_node = None
            self._clear_details()
            self._update_action_buttons()
            return
        node = self.item_nodes.get(selection[0])
        self.selected_node = node
        if node is not None:
            self._show_node(node)
        self._update_action_buttons()

    def _clear_details(self) -> None:
        self.summary_var.set("请选择目录")
        for item in self.file_tree.get_children():
            self.file_tree.delete(item)

    def _show_node(self, node: SaveNode) -> None:
        visible_files = node.display_files
        ignored_count = len(node.direct_files) - len(visible_files)
        summary = (
            f"{node.path}\n"
            f"本目录 {len(visible_files)} 个可见文件；子树共 {node.total_files} 个文件，"
            f"{format_size(node.total_size)}；包含 {node.total_save_dirs} 套存档。"
        )
        if ignored_count:
            summary += f"\n已忽略 {ignored_count} 个非存档文件，仅显示 {node.game.slim_keep_file}。"
        self.summary_var.set(summary)
        for item in self.file_tree.get_children():
            self.file_tree.delete(item)
        for file_info in visible_files:
            self.file_tree.insert(
                "",
                "end",
                text=file_info.name,
                values=(format_size(file_info.size), format_time(file_info.modified)),
            )

    def _update_action_buttons(self) -> None:
        has_tree = self.root_node is not None and self.tree_game_key == self.active_game_key
        node = self.selected_node
        node_matches_game = bool(has_tree and node is not None and node.game.key == self.active_game_key)
        if not node_matches_game:
            node = None
        can_save = bool(node and node.is_save_dir and node.path != self.source_root)
        can_mutate = not self.slim_running
        can_delete_folder = bool(
            can_mutate and node and self.source_root is not None
            and node.path != self.source_root and node.total_save_dirs == 0
        )
        can_rename = bool(
            can_mutate and has_tree and node and self.source_root is not None and node.path != self.source_root
        )
        can_slim = bool(can_mutate and has_tree and node and self._node_has_archive_save(node))
        can_create = has_tree and can_mutate
        can_save = bool(can_save and can_mutate)
        self.overwrite_button.configure(state="normal" if can_save else "disabled")
        self.new_button.configure(state="normal" if can_create else "disabled")
        self.new_folder_button.configure(state="normal" if can_create else "disabled")
        self.slim_button.configure(state="normal" if can_slim else "disabled")
        self.copy_button.configure(state="normal" if can_save else "disabled")
        self.delete_button.configure(state="normal" if can_save else "disabled")
        self.delete_folder_button.configure(state="normal" if can_delete_folder else "disabled")
        menu_states = {
            "覆盖当前存档": can_save,
            "新建存档": can_create,
            "新建文件夹": can_create,
            "存档瘦身": can_slim,
            "复制存档": can_save,
            "删除存档": can_save,
            "删除文件夹": can_delete_folder,
            "重命名文件夹/存档": can_rename,
            "在资源管理器中打开": bool(has_tree),
            "刷新目录树": bool(has_tree),
            "自动识别当前存档": True,
            "打开备份目录": True,
        }
        for label, enabled in menu_states.items():
            index = self.context_menu_indices.get(label)
            if index is not None:
                self.context_menu.entryconfigure(index, state="normal" if enabled else "disabled")
        self.game_combo.configure(state="disabled" if self.slim_running else "readonly")


    def _overwrite_current(self) -> None:
        game = self.current_game
        source = self.selected_node
        if (
            source is None
            or source.game.key != game.key
            or not source.is_save_dir
            or source.path == self.source_root
        ):
            messagebox.showinfo("请选择存档", "请在左侧选择标记为“[存档]”的目录。", parent=self.root)
            return
        if not self._normalize_current_path(show_message=False):
            self._set_status("当前存档路径为空或无效，请先指定或自动识别。")
            messagebox.showwarning(
                "需要当前存档路径",
                f"尚未识别到《{game.display_name}》的当前存档。\n\n"
                "请点击“自动识别”，或手动选择存档目录。",
                parent=self.root,
            )
            return

        destination = Path(self.current_var.get())
        game_running = is_game_running(game)

        preference = self.runtime_backup_preference
        remembered = preference is not None
        if preference is None:
            dialog = BackupPrompt(self.root, source.path, destination, game_running=game_running)
            self.root.wait_window(dialog)
            if dialog.result is None:
                self._set_status("已取消覆盖。")
                return
            preference = dialog.result
            if dialog.remember:
                self.runtime_backup_preference = preference
        else:
            will_backup = "自动备份" if preference == "backup" else "直接覆盖"
            self._set_status(f"按本次运行记住的方式执行：{will_backup}")

        backup_path: Path | None = None
        self.root.configure(cursor="watch")
        self._set_status("正在应用存档…")
        self.root.update_idletasks()
        try:
            if preference == "backup":
                self._set_status("正在备份当前存档…")
                self.root.update_idletasks()
                backup_path = backup_current_save(source.path, destination, game)
            self._set_status("正在覆盖当前存档…")
            self.root.update_idletasks()
            warnings = apply_save_folder(source.path, destination, allow_locked=game_running, game=game)
        except Exception as error:
            self._set_status("覆盖失败，当前存档已尽量保持原状。")
            messagebox.showerror(
                "覆盖失败",
                f"{error}\n\n如果已经生成备份，可在备份目录中找到：\n{backup_path or backup_root_dir()}",
                parent=self.root,
            )
            return
        finally:
            self.root.configure(cursor="")

        inject_result: PBZInjectionResult | None = None
        if game.exact_file_mode and game_running:
            self._set_status("正在将新存档写入游戏内存…")
            self.root.update_idletasks()
            inject_dialog = PBZInjectDialog(self.root, source.path / game.slim_keep_file)
            self.root.wait_window(inject_dialog)
            inject_result = inject_dialog.result or PBZInjectionResult(False, "写入游戏内存未返回结果。")
            if inject_result.ok:
                self._set_status(
                    f"覆盖并写入内存完成：{source.name}，"
                    f"{inject_result.injected}/{inject_result.slots} 个槽位"
                )
            else:
                self._set_status("磁盘存档已覆盖，但写入游戏内存失败。")

        if backup_path is not None:
            message = f"存档：{source.name}\n覆盖完成，原当前存档已备份到：\n{backup_path}"
            if inject_result is None or inject_result.ok:
                self._set_status(f"覆盖完成：{source.name}，已备份到 {backup_path}")
        else:
            message = f"存档：{source.name}\n覆盖完成。"
            if inject_result is None or inject_result.ok:
                self._set_status(f"覆盖完成：{source.name} -> {destination}")
        if game.exact_file_mode:
            message += f"\n\n已仅更新 {game.slim_keep_file}，当前目录中的其他文件未改动。"
        if game_running and game.exact_file_mode and inject_result is not None:
            if inject_result.ok:
                message += (
                    f"\n\n已直接写入游戏内存：{inject_result.injected}/{inject_result.slots} 个槽位。"
                    "\n请回到标题界面，继续/读取会立即显示新存档。"
                )
            else:
                message += (
                    f"\n\n磁盘存档已覆盖，但写入游戏内存失败：\n{inject_result.message}"
                    "\n\n请重启游戏，或进入标题界面后重新覆盖一次。"
                )
                if inject_result.log_path is not None:
                    message += f"\n\n桥接日志：\n{inject_result.log_path}"
        elif game_running:
            message += "\n\n游戏当前正在运行：请回到标题界面并重新读取存档。"
        if warnings:
            message += "\n\n以下旧文件未能清理（通常正在被游戏占用）：\n" + "\n".join(warnings[:8])
        injection_failed = bool(
            game_running and game.exact_file_mode and inject_result is not None and not inject_result.ok
        )
        if warnings or injection_failed:
            messagebox.showwarning("操作完成", message, parent=self.root)
        elif not remembered:
            messagebox.showinfo("操作完成", message, parent=self.root)

    def _valid_save_name(self, name: str) -> str | None:
        name = name.strip()
        if not name:
            return "名称不能为空。"
        if name in {".", ".."} or Path(name).name != name:
            return "名称不能包含路径分隔符。"
        if re.search(r'[<>:"/\\|?*]', name):
            return '名称不能包含 < > : " / \\ | ? * 等字符。'
        if name.endswith((" ", ".")):
            return "名称不能以空格或句点结尾。"
        if name.casefold() in {
            "con", "prn", "aux", "nul",
            "com1", "com2", "com3", "com4", "com5", "com6", "com7", "com8", "com9",
            "lpt1", "lpt2", "lpt3", "lpt4", "lpt5", "lpt6", "lpt7", "lpt8", "lpt9",
        }:
            return "该名称是 Windows 保留名称。"
        return None

    def _new_folder(self) -> None:
        if self.root_node is None or self.source_root is None or self.tree_game_key != self.active_game_key:
            return
        selected = self.selected_node or self.root_node
        if selected.is_save_dir and selected.path != self.source_root:
            parent = selected.path.parent
        else:
            parent = selected.path

        name = simpledialog.askstring(
            "新建文件夹",
            f"空文件夹将创建在：\n{parent}\n\n请输入文件夹名称：",
            parent=self.root,
        )
        if name is None:
            return
        error = self._valid_save_name(name)
        if error:
            messagebox.showerror("名称无效", error, parent=self.root)
            return
        new_path = parent / name.strip()
        if new_path.exists():
            messagebox.showerror("名称已存在", f"目标已存在：\n{new_path}", parent=self.root)
            return
        try:
            new_path.mkdir(parents=False, exist_ok=False)
        except OSError as error_message:
            messagebox.showerror("新建失败", str(error_message), parent=self.root)
            return

        self._load_source(select_saved=True)
        parent_item = self.tree_items.get(str(parent))
        if parent_item is not None:
            self.tree.item(parent_item, open=True)
        self._select_path(new_path)
        self._set_status(f"已新建空文件夹：{new_path}")

    def _rename_node(self) -> None:
        node = self.selected_node
        if (
            node is None
            or node.game.key != self.active_game_key
            or self.source_root is None
            or node.path == self.source_root
        ):
            return
        name = simpledialog.askstring(
            "重命名文件夹/存档",
            f"请输入新的名称：\n{node.path}",
            initialvalue=node.name,
            parent=self.root,
        )
        if name is None:
            return
        error = self._valid_save_name(name)
        if error:
            messagebox.showerror("名称无效", error, parent=self.root)
            return
        name = name.strip()
        if name == node.name:
            return
        new_path = node.path.with_name(name)
        if new_path.exists():
            messagebox.showerror("名称已存在", f"目标已存在：\n{new_path}", parent=self.root)
            return
        old_path = node.path
        try:
            old_path.rename(new_path)
        except OSError as error_message:
            messagebox.showerror("重命名失败", str(error_message), parent=self.root)
            return
        self._load_source(select_saved=True)
        self._select_path(new_path)
        self._set_status(f"已重命名：{old_path.name} -> {name}")

    def _new_save(self) -> None:
        game = self.current_game
        if self.root_node is None or self.source_root is None or self.tree_game_key != game.key:
            return
        selected = self.selected_node or self.root_node
        if selected.is_save_dir and selected.path != self.source_root:
            parent = selected.path.parent
        else:
            parent = selected.path

        name = simpledialog.askstring(
            "新建存档",
            f"新存档将创建在：\n{parent}\n\n请输入文件夹名称：",
            parent=self.root,
        )
        if name is None:
            return
        error = self._valid_save_name(name)
        if error:
            messagebox.showerror("名称无效", error, parent=self.root)
            return
        name = name.strip()
        new_path = parent / name
        if new_path.exists():
            messagebox.showerror("名称已存在", f"目标已存在：\n{new_path}", parent=self.root)
            return
        if not self._normalize_current_path(show_message=False):
            messagebox.showwarning(
                "需要当前存档",
                "尚未识别到当前存档，无法复制其内容来新建存档。\n\n请先指定当前存档路径。",
                parent=self.root,
            )
            return

        current = Path(self.current_var.get())
        self.root.configure(cursor="watch")
        self._set_status(f"正在从当前存档新建：{name}")
        self.root.update_idletasks()
        try:
            copy_save_folder(current, new_path, game)
        except Exception as error_message:
            shutil.rmtree(new_path, ignore_errors=True)
            self._set_status("新建存档失败。")
            messagebox.showerror("新建失败", f"{error_message}", parent=self.root)
            return
        finally:
            self.root.configure(cursor="")

        self._load_source(select_saved=False)
        self._select_path(new_path)
        self._set_status(f"已新建存档：{new_path}")
        if game.exact_file_mode:
            detail = f"已从当前存档复制 {game.slim_keep_file}"
        else:
            detail = "已从当前存档复制内容"
        messagebox.showinfo("新建完成", f"{detail}：\n{new_path}", parent=self.root)

    def _copy_save(self) -> None:
        game = self.current_game
        source = self.selected_node
        if (
            source is None
            or source.game.key != game.key
            or not source.is_save_dir
            or source.path == self.source_root
        ):
            return
        parent = source.path.parent
        base_name = f"{source.name} - 副本"
        destination = parent / base_name
        counter = 2
        while destination.exists():
            destination = parent / f"{base_name} {counter}"
            counter += 1
        self.root.configure(cursor="watch")
        self._set_status(f"正在复制存档：{source.name}")
        self.root.update_idletasks()
        try:
            copy_save_folder(source.path, destination, game)
        except Exception as error:
            shutil.rmtree(destination, ignore_errors=True)
            self._set_status("复制失败。")
            messagebox.showerror("复制失败", str(error), parent=self.root)
            return
        finally:
            self.root.configure(cursor="")
        self._load_source(select_saved=False)
        self._select_path(destination)
        self._set_status(f"已复制存档：{destination}")

    def _delete_folder(self) -> None:
        game = self.current_game
        node = self.selected_node
        if (
            node is None
            or node.game.key != game.key
            or self.source_root is None
            or node.path == self.source_root
        ):
            return
        if node.total_save_dirs > 0:
            messagebox.showwarning(
                "不能删除",
                "所选文件夹的子树中包含存档文件。\n\n请先删除其中的存档，或将存档移动到其他位置。",
                parent=self.root,
            )
            return
        confirmed = messagebox.askyesno(
            "确认删除文件夹",
            f"确定删除该文件夹吗？\n\n{node.path}\n\n"
            f"子树共 {node.total_files} 个文件、{format_size(node.total_size)}，"
            f"其中不包含任何{game.display_name}存档。\n删除后会先移入 Windows 回收站。",
            parent=self.root,
        )
        if not confirmed:
            return
        parent = node.path.parent
        if not send_to_recycle_bin(node.path):
            permanent = messagebox.askyesno(
                "回收站操作失败",
                "无法移入回收站。是否永久删除该文件夹？",
                parent=self.root,
            )
            if not permanent:
                return
            try:
                shutil.rmtree(node.path)
            except Exception as error:
                messagebox.showerror("删除失败", str(error), parent=self.root)
                return
        self._load_source(select_saved=True)
        self._select_path(parent)
        self._set_status(f"已删除文件夹：{node.path}")

    def _slim_selected(self) -> None:
        game = self.current_game
        node = self.selected_node
        if node is None or node.game.key != game.key or self.tree_game_key != game.key:
            return
        if not node_has_slim_source(node):
            if game.exact_file_mode:
                message = f"所选目录及其子目录中没有 {game.slim_keep_file}。"
            else:
                message = "所选目录及其子目录中没有 ArchiveSaveFile.*.sav。"
            messagebox.showinfo("没有可瘦身内容", message, parent=self.root)
            return
        if not node_has_slim_target(node):
            messagebox.showinfo(
                "没有目标存档",
                f"所选目录及其子目录中没有 {game.slim_keep_file}。\n"
                "瘦身会删除其他文件，因此已取消。",
                parent=self.root,
            )
            return

        targets = collect_slim_targets(node)
        if not targets:
            messagebox.showinfo(
                "无需瘦身",
                f"所选目录已经只保留 {game.slim_keep_file}。",
                parent=self.root,
            )
            return
        total_size = 0
        for target in targets:
            try:
                total_size += target.stat().st_size
            except OSError:
                pass
        confirmed = messagebox.askyesno(
            "确认存档瘦身",
            f"瘦身范围：\n{node.path}\n\n"
            f"将保留每个目录中的 {game.slim_keep_file}。\n"
            f"将删除 {len(targets)} 个其他文件，约 {format_size(total_size)}。\n\n"
            "删除内容会先移入 Windows 回收站。是否继续？",
            parent=self.root,
        )
        if not confirmed:
            return

        self.slim_target_root = node.path
        self._start_slim_operation(targets, permanent=False)

    def _start_slim_operation(self, targets: list[Path], permanent: bool) -> None:
        if not targets:
            self.slim_running = False
            return
        cpu_count = os.cpu_count() or 2
        worker_count = max(1, cpu_count // 2)
        self.slim_running = True
        self.slim_queue = queue.Queue()
        self.slim_dialog = SlimProgressDialog(
            self.root,
            total=len(targets),
            worker_count=worker_count,
            permanent=permanent,
        )
        self._set_status(
            f"{'正在永久删除' if permanent else '正在后台瘦身'}，线程数：{worker_count}/{cpu_count}"
        )
        self._update_action_buttons()
        threading.Thread(
            target=self._slim_worker,
            args=(targets, worker_count, self.slim_queue, permanent),
            daemon=True,
            name="save-manager-slim-dispatcher",
        ).start()
        self.root.after(60, self._poll_slim_queue)

    def _slim_worker(
        self,
        targets: list[Path],
        worker_count: int,
        events: queue.Queue,
        permanent: bool,
    ) -> None:
        total = len(targets)
        task_target = max(1, worker_count * 4)
        chunk_size = max(1, (total + task_target - 1) // task_target)
        chunks = [targets[index:index + chunk_size] for index in range(0, total, chunk_size)]
        failed: list[Path] = []
        errors: list[str] = []
        done = 0
        try:
            with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="save-manager-slim") as executor:
                futures = {
                    executor.submit(
                        delete_paths_permanently_in_thread if permanent else recycle_paths_in_thread,
                        chunk,
                    ): chunk
                    for chunk in chunks
                }
                for future in as_completed(futures):
                    chunk = futures[future]
                    try:
                        result = future.result()
                    except Exception as error:
                        errors.append(str(error))
                        failed.extend(chunk)
                    else:
                        if permanent:
                            if result:
                                errors.extend(result)
                                failed.extend(chunk)
                        else:
                            failed.extend(result)
                    done += len(chunk)
                    events.put(("progress", done, total))
        except Exception as error:
            events.put(("error", f"{error}\n{traceback.format_exc()}"))
            return
        events.put(("done", failed, errors, permanent))

    def _poll_slim_queue(self) -> None:
        if self.slim_queue is None:
            return
        finished = False
        try:
            while True:
                event = self.slim_queue.get_nowait()
                event_type = event[0]
                if event_type == "progress":
                    if self.slim_dialog is not None and self.slim_dialog.winfo_exists():
                        self.slim_dialog.update_progress(event[1])
                elif event_type == "error":
                    finished = True
                    self.slim_running = False
                    if self.slim_dialog is not None:
                        self.slim_dialog.destroy()
                        self.slim_dialog = None
                    self._update_action_buttons()
                    messagebox.showerror("存档瘦身失败", event[1], parent=self.root)
                elif event_type == "done":
                    finished = True
                    self.slim_running = False
                    if self.slim_dialog is not None:
                        self.slim_dialog.destroy()
                        self.slim_dialog = None
                    self._handle_slim_done(event[1], event[2], event[3])
                    break
        except queue.Empty:
            pass
        if self.slim_running and not finished:
            self.root.after(60, self._poll_slim_queue)

    def _handle_slim_done(self, failed: list[Path], errors: list[str], permanent: bool) -> None:
        node_path = self.slim_target_root
        failed_remaining = False
        if failed and not permanent:
            ask_permanent = messagebox.askyesno(
                "部分文件无法移入回收站",
                f"{len(failed)} 个文件无法移入回收站。是否使用后台线程永久删除这些文件？",
                parent=self.root,
            )
            if ask_permanent:
                self._load_source(select_saved=True)
                self._start_slim_operation(failed, permanent=True)
                return
            failed_remaining = True
        elif failed and permanent:
            failed_remaining = True
            if errors:
                messagebox.showerror("部分文件删除失败", "\n".join(errors[:10]), parent=self.root)

        if node_path is not None:
            self._load_source(select_saved=True)
            self._select_path(node_path)
        if failed_remaining:
            self._set_status(f"存档瘦身部分完成：{node_path}")
        else:
            self._set_status(f"存档瘦身完成：{node_path}")
        self.slim_queue = None
        self._update_action_buttons()

    def _delete_save(self) -> None:
        game = self.current_game
        node = self.selected_node
        if (
            node is None
            or node.game.key != game.key
            or not node.is_save_dir
            or node.path == self.source_root
        ):
            return
        confirmed = messagebox.askyesno(
            "确认删除",
            f"确定删除该存档吗？\n\n{node.path}\n\n"
            f"包含 {len(node.direct_files)} 个本层文件，子树共 {node.total_files} 个文件、{format_size(node.total_size)}。\n"
            "删除后会先移入 Windows 回收站。",
            parent=self.root,
        )
        if not confirmed:
            return
        parent = node.path.parent
        if not send_to_recycle_bin(node.path):
            permanent = messagebox.askyesno(
                "回收站操作失败",
                "无法移入回收站。是否永久删除该存档？",
                parent=self.root,
            )
            if not permanent:
                return
            try:
                shutil.rmtree(node.path)
            except Exception as error:
                messagebox.showerror("删除失败", str(error), parent=self.root)
                return
        self._load_source(select_saved=False)
        self._select_path(parent)
        self._set_status(f"已删除存档：{node.path}")

    def _open_path(self, target: Path | str) -> None:
        if not Path(target).exists():
            return
        try:
            os.startfile(str(target))
        except OSError as error:
            messagebox.showerror("打开失败", str(error), parent=self.root)

    def _open_selected(self) -> None:
        target = self.selected_node.path if self.selected_node is not None else self.source_root
        if target is not None:
            self._open_path(target)

    def _open_backup_root(self) -> None:
        try:
            os.startfile(str(backup_root_dir()))
        except OSError as error:
            messagebox.showerror("打开失败", str(error), parent=self.root)

    def _launch_game(self) -> None:
        ok, message = launch_game_from_steam(self.current_game)
        self._set_status(message)
        if not ok:
            messagebox.showerror("启动游戏失败", message, parent=self.root)

    def _persist_mod_settings(self, mod_settings: dict[str, dict[str, str]]) -> None:
        self.mod_settings = mod_settings
        self._persist_settings()

    def _persist_trainer_settings(self, trainer_settings: dict[str, dict]) -> None:
        self.trainer_settings = trainer_core.normalize_trainer_settings(trainer_settings)
        self._persist_settings()

    def _on_close(self) -> None:
        if self.slim_running:
            messagebox.showinfo("任务进行中", "存档瘦身正在后台执行，请等待任务完成后再关闭程序。", parent=self.root)
            return
        if self.trainer_panel is not None:
            self.trainer_panel.close()
        self._persist_settings()
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def set_dpi_awareness() -> None:
    if os.name != "nt":
        return
    try:
        if ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def main() -> int:
    set_dpi_awareness()
    try:
        app = SaveManagerApp()
        app.run()
    except Exception:
        error_text = traceback.format_exc()
        try:
            root = tk.Tk()
            root.withdraw()
            messagebox.showerror(APP_NAME, f"程序发生错误：\n\n{error_text}")
            root.destroy()
        except Exception:
            print(error_text, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
