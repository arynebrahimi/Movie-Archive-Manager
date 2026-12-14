# -*- coding: utf-8 -*-
"""
Movie Archive Manager - reusable Windows movie archive organizer with strict year matching.
TMDB title/year matching is deliberately strict: a different release year is never auto-accepted.
"""
from __future__ import annotations

import csv
import io
import json
import os
import queue
import subprocess
import stat
import re
import sys
import threading
import time
import unicodedata
import uuid
import ctypes
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import urlencode, urlparse

import requests
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

try:
    from PIL import Image, ImageOps, ImageTk
except ImportError:
    Image = ImageOps = ImageTk = None


APP_DIR = Path(__file__).resolve().parent
TOKEN_FILE = APP_DIR / "tmdb_token.txt"
DEFAULT_ROOT = ""  # No machine-specific path is hard-coded in the public release.
TMDB_API = "https://api.themoviedb.org/3"
TMDB_IMAGE = "https://image.tmdb.org/t/p/w500"
POSTER_NAME = "poster.jpg"
ICON_NAME = "poster.ico"
INI_NAME = "desktop.ini"
SETTINGS_FILE = APP_DIR / "settings.json"

# These are title-query corrections only. The expected year is ALWAYS read from
# the folder name and is never replaced by the year in this dictionary.
TITLE_ALIASES = {
    "MCU 1.2 The Incerdible Hulk": "The Incredible Hulk",
    "Final Destination (4)": "The Final Destination",
    "Rocky I": "Rocky",
}

FILE_ATTRIBUTE_READONLY = 0x01
FILE_ATTRIBUTE_HIDDEN = 0x02
FILE_ATTRIBUTE_SYSTEM = 0x04
INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF
FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
CATEGORY_FOLDERS = ("Directors", "Actors", "Collections", "Genres")
LIBRARY_SYSTEM_FOLDERS = set(CATEGORY_FOLDERS) | {"Database"}


def normalize_title(value: str) -> str:
    value = unicodedata.normalize("NFKD", value.casefold())
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = value.replace("&", " and ")
    value = re.sub(r"['’]", "", value)
    roman_to_arabic = {"ii": "2", "iii": "3", "iv": "4", "v": "5"}
    value = re.sub(
        r"\b(ii|iii|iv|v)\b",
        lambda m: roman_to_arabic[m.group(1)],
        value,
    )
    value = re.sub(r"[^a-z0-9]+", " ", value).strip()
    value = re.sub(r"^(the|a|an)\s+", "", value)
    return re.sub(r"\s+", " ", value)


def title_query_variants(title: str) -> list[str]:
    """Generate a small set of title variants for TMDB search; year remains separate."""
    candidates = [
        title,
        re.sub(r"\s*:\s*", " ", title).strip(),
        re.sub(r"\s*&\s*", " and ", title, flags=re.I),
        re.sub(r"\bPart\s+II\b", "Part 2", title, flags=re.I),
        re.sub(r"\bPart\s+2\b", "Part II", title, flags=re.I),
        re.sub(r"\bPart\s+II\b", "2", title, flags=re.I),
        re.sub(r"\bPart\s+2\b", "2", title, flags=re.I),
        re.sub(r"^The\s+", "", title, flags=re.I).strip(),
    ]
    unique, seen = [], set()
    for candidate in candidates:
        candidate = re.sub(r"\s+", " ", candidate).strip()
        key = candidate.casefold()
        if candidate and key and key not in seen:
            seen.add(key)
            unique.append(candidate)
    return unique[:6]


def parse_folder_name(folder_name: str):
    """Return (year, search_title, is_collection). Never infer a different year."""
    year_match = re.search(r"\s*\(((?:18|19|20)\d{2})\)\s*$", folder_name)
    year = int(year_match.group(1)) if year_match else None
    title = folder_name[:year_match.start()].strip() if year_match else folder_name.strip()

    is_collection = year is None and "collection" in folder_name.casefold()
    if title in TITLE_ALIASES:
        title = TITLE_ALIASES[title]
    else:
        title = re.sub(r"^MCU\s+\d+\.\d+\s+", "", title, flags=re.I)
        title = re.sub(r"^DC Extended Universe\s+\(\d+\)\s+", "", title, flags=re.I)
        title = re.sub(r"^Remake\s*-\s*", "", title, flags=re.I)
        # Parenthesized installment numbers are folder organization labels,
        # not years. The final (YYYY) was already removed above.
        title = re.sub(r"\s*\(\d+\)\s*", " ", title).strip()
        title = re.sub(r"\s+", " ", title)

    return year, title, is_collection


def resolve_library_layout(selected_path: Path | str, create_movies: bool = False):
    """Return (library_root, movies_root). Accept either the library root or its Movies folder."""
    selected = Path(selected_path).expanduser().resolve()
    if not selected.is_dir():
        raise FileNotFoundError(f"Library folder not found: {selected}")

    movies_child = selected / "Movies"
    if movies_child.is_dir():
        return selected, movies_child

    if selected.name.casefold() == "movies":
        return selected.parent, selected

    # An empty library root can be initialized safely. Do not silently relocate
    # existing movie folders if the user selected an old-style archive root.
    child_dirs = [p for p in selected.iterdir() if p.is_dir()]
    unexpected = [p for p in child_dirs if p.name.casefold() not in {n.casefold() for n in LIBRARY_SYSTEM_FOLDERS}]
    if unexpected:
        raise ValueError(
            f"'{selected}' contains folders but no 'Movies' subfolder. "
            "Select the parent library folder (which contains Movies), or select the existing folder named Movies. "
            "The program will not move your existing films automatically."
        )

    if create_movies:
        movies_child.mkdir(parents=True, exist_ok=True)
    if movies_child.is_dir():
        return selected, movies_child
    raise FileNotFoundError(
        f"No Movies folder exists inside '{selected}'. Select a library root or enable folder initialization."
    )


def is_directory_link(path: Path) -> bool:
    """Recognize Windows junctions/reparse points and POSIX directory symlinks."""
    try:
        st = os.lstat(path)
    except (FileNotFoundError, OSError):
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    return stat.S_ISLNK(st.st_mode) or bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)


def create_directory_junction(link_path: Path, target_path: Path) -> str:
    """Create a directory junction (Windows) or symlink (other OS); never copy files."""
    link_path = Path(link_path)
    target_path = Path(target_path).resolve()
    if not target_path.is_dir():
        raise FileNotFoundError(f"Junction target does not exist: {target_path}")
    link_path.parent.mkdir(parents=True, exist_ok=True)

    if os.path.lexists(link_path):
        if is_directory_link(link_path):
            try:
                if os.path.samefile(link_path, target_path):
                    return "EXISTS"
            except OSError:
                pass
            # Remove only the link object, never the target directory contents.
            if os.name == "nt":
                os.rmdir(link_path)
            else:
                link_path.unlink()
        else:
            raise FileExistsError(
                f"A normal folder/file already exists where a category link should be: {link_path}"
            )

    if os.name == "nt":
        result = subprocess.run(
            [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", "mklink", "/J", str(link_path), str(target_path)],
            capture_output=True,
            text=True,
            errors="replace",
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "mklink failed").strip()
            raise OSError(f"Could not create Windows directory junction: {detail}")
    else:
        os.symlink(target_path, link_path, target_is_directory=True)

    if not link_path.is_dir() or not os.path.samefile(link_path, target_path):
        raise OSError(f"Junction verification failed: {link_path} -> {target_path}")
    return "CREATED"


def remove_directory_junction(link_path: Path, expected_target: Path | None = None) -> bool:
    """Remove a junction/symlink itself only; never recursively delete its target."""
    link_path = Path(link_path)
    if not is_directory_link(link_path):
        return False
    if expected_target is not None:
        try:
            if not os.path.samefile(link_path, Path(expected_target)):
                return False
        except OSError:
            # A broken link can still be removed safely because it is a reparse point.
            pass
    if os.name == "nt":
        os.rmdir(link_path)
    else:
        link_path.unlink()
    return True


def extract_movie_category_metadata(details: dict, actor_limit: int = 10) -> dict:
    """Extract directors, top-billed actors, collection and genres from TMDB movie details."""
    credits = details.get("credits") or {}
    directors = []
    seen = set()
    for person in credits.get("crew", []) or []:
        if (person.get("job") or "").casefold() == "director":
            name = (person.get("name") or "").strip()
            key = name.casefold()
            if name and key not in seen:
                seen.add(key)
                directors.append(name)

    actors = []
    seen = set()
    for person in (credits.get("cast", []) or [])[:actor_limit]:
        name = (person.get("name") or "").strip()
        key = name.casefold()
        if name and key not in seen:
            seen.add(key)
            actors.append(name)

    genres = []
    seen = set()
    for genre in details.get("genres", []) or []:
        name = (genre.get("name") or "").strip()
        key = name.casefold()
        if name and key not in seen:
            seen.add(key)
            genres.append(name)

    collection_data = details.get("belongs_to_collection") or {}
    collection = (collection_data.get("name") or "").strip() or None
    return {
        "directors": directors,
        "actors": actors,
        "collection": collection,
        "genres": genres,
    }


def read_ini_text(path: Path):
    raw = path.read_bytes()
    if raw.startswith(b"\xff\xfe"):
        return raw[2:].decode("utf-16-le"), "utf-16-le-bom"
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be"), "utf-16-be-bom"
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8"), "utf-8-bom"
    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace"), "cp1252"


def encode_ini(text: str, encoding: str) -> bytes:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
    if encoding == "utf-16-le-bom":
        return b"\xff\xfe" + text.encode("utf-16-le")
    if encoding == "utf-16-be-bom":
        return b"\xfe\xff" + text.encode("utf-16-be")
    if encoding == "utf-8-bom":
        return b"\xef\xbb\xbf" + text.encode("utf-8")
    if encoding == "cp1252":
        return text.encode("cp1252", errors="replace")
    if encoding == "utf-8":
        return text.encode("utf-8")
    return b"\xff\xfe" + text.encode("utf-16-le")


def merge_shell_class_info(existing_text: str) -> str:
    """Preserve every existing INI section (including [ViewState]) and set icon keys."""
    lines = existing_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    section_start = None
    section_end = len(lines)

    for i, line in enumerate(lines):
        if line.strip().casefold() == "[.shellclassinfo]":
            section_start = i
            for j in range(i + 1, len(lines)):
                if re.match(r"^\s*\[.*\]\s*$", lines[j]):
                    section_end = j
                    break
            break

    icon_keys = {
        "iconresource": "IconResource=poster.ico,0",
        "iconfile": "IconFile=poster.ico",
        "iconindex": "IconIndex=0",
    }

    if section_start is None:
        while lines and lines[-1] == "":
            lines.pop()
        if lines:
            lines.append("")
        lines.extend(["[.ShellClassInfo]", *icon_keys.values()])
    else:
        before = lines[:section_start + 1]
        section = lines[section_start + 1:section_end]
        after = lines[section_end:]
        kept = []
        for line in section:
            key = line.split("=", 1)[0].strip().casefold() if "=" in line else ""
            if key not in icon_keys:
                kept.append(line)
        lines = before + list(icon_keys.values()) + kept + after

    return "\r\n".join(lines).rstrip("\r\n") + "\r\n"


def get_win_attributes(path: Path) -> int:
    if os.name != "nt":
        return 0
    kernel = ctypes.windll.kernel32
    kernel.GetFileAttributesW.argtypes = [ctypes.c_wchar_p]
    kernel.GetFileAttributesW.restype = ctypes.c_uint32
    attrs = kernel.GetFileAttributesW(str(path))
    if attrs == INVALID_FILE_ATTRIBUTES:
        raise OSError(f"Cannot read Windows attributes: {path}")
    return int(attrs)


def set_win_attributes(path: Path, add: int = 0, remove: int = 0):
    if os.name != "nt":
        return
    kernel = ctypes.windll.kernel32
    kernel.GetFileAttributesW.argtypes = [ctypes.c_wchar_p]
    kernel.GetFileAttributesW.restype = ctypes.c_uint32
    kernel.SetFileAttributesW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32]
    kernel.SetFileAttributesW.restype = ctypes.c_int
    current = kernel.GetFileAttributesW(str(path))
    if current == INVALID_FILE_ATTRIBUTES:
        raise OSError(f"Cannot read Windows attributes: {path}")
    updated = (current | add) & ~remove
    if not kernel.SetFileAttributesW(str(path), updated):
        raise OSError(f"Cannot set Windows attributes: {path}")


def notify_explorer(folder: Path):
    if os.name == "nt":
        try:
            ctypes.windll.shell32.SHChangeNotify(
                0x00002000, 0x0005, ctypes.c_wchar_p(str(folder)), None
            )
        except Exception:
            pass


def create_ico_from_image(image: Image.Image, destination: Path):
    im = ImageOps.exif_transpose(image).convert("RGB")
    # Keep portrait ratio; ICO rendering uses transparent padding around the poster.
    im.thumbnail((220, 220), Image.Resampling.LANCZOS)
    canvas = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
    canvas.alpha_composite(
        Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    )
    poster = ImageOps.contain(im, (220, 220), method=Image.Resampling.LANCZOS)
    poster = poster.convert("RGBA")
    x = (256 - poster.width) // 2
    y = (256 - poster.height) // 2
    canvas.alpha_composite(poster, (x, y))
    canvas.save(destination, format="ICO",
                sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])


def _verify_image_file(path: Path):
    if not path.is_file() or path.stat().st_size <= 0:
        raise RuntimeError(f"Image file was not created or is empty: {path.name}")
    if Image is None:
        raise RuntimeError("Pillow is not installed.")
    with Image.open(path) as image:
        image.verify()


def apply_poster_and_icon(
    folder: Path,
    image_bytes: bytes | None = None,
    local_image_path: Path | None = None,
    force_icon: bool = False,
):
    """
    Explicit image_bytes/local_image_path replaces the current poster and icon.
    With no new image, the existing poster.jpg is used to repair the icon/INI.
    Every written image is verified on disk before success is returned.
    """
    if Image is None:
        raise RuntimeError("Pillow is not installed. Run the launcher again.")
    if not folder.is_dir():
        raise RuntimeError(f"Movie folder does not exist: {folder}")

    poster_path = folder / POSTER_NAME
    icon_path = folder / ICON_NAME
    ini_path = folder / INI_NAME
    explicit_new_poster = image_bytes is not None or local_image_path is not None

    token = uuid.uuid4().hex[:10]
    temp_poster = folder / f".poster_{token}.jpg.tmp"
    temp_icon = folder / f".poster_{token}.ico.tmp"
    temp_ini = folder / f".desktop_{token}.ini.tmp"
    temp_files = [temp_poster, temp_icon, temp_ini]

    targets = [poster_path, icon_path, ini_path]
    backups, old_attrs = {}, {}
    folder_attrs = None

    try:
        # A newly selected/downloaded image takes precedence over any old poster.
        if image_bytes is not None:
            with Image.open(io.BytesIO(image_bytes)) as source:
                source.load()
                poster_image = ImageOps.exif_transpose(source).convert("RGB")
        elif local_image_path is not None:
            with Image.open(local_image_path) as source:
                source.load()
                poster_image = ImageOps.exif_transpose(source).convert("RGB")
        elif poster_path.is_file():
            with Image.open(poster_path) as source:
                source.load()
                poster_image = ImageOps.exif_transpose(source).convert("RGB")
        else:
            raise RuntimeError("No poster image was supplied and poster.jpg does not exist.")

        write_poster = explicit_new_poster or not poster_path.is_file()
        write_icon = explicit_new_poster or force_icon or not icon_path.is_file()

        if write_poster:
            poster_image.save(temp_poster, format="JPEG", quality=94, optimize=True)
        if write_icon:
            create_ico_from_image(poster_image, temp_icon)

        if ini_path.exists():
            existing_text, existing_encoding = read_ini_text(ini_path)
            ini_bytes = encode_ini(merge_shell_class_info(existing_text), existing_encoding)
        else:
            ini_bytes = encode_ini(merge_shell_class_info(""), "utf-16-le-bom")
        temp_ini.write_bytes(ini_bytes)

        for target in targets:
            if target.exists():
                backups[target] = target.read_bytes()
                old_attrs[target] = get_win_attributes(target) if os.name == "nt" else 0
            else:
                backups[target] = None
                old_attrs[target] = None

        if os.name == "nt":
            folder_attrs = get_win_attributes(folder)
            set_win_attributes(folder, remove=FILE_ATTRIBUTE_READONLY)
            for target in targets:
                if target.exists():
                    set_win_attributes(
                        target,
                        remove=FILE_ATTRIBUTE_READONLY | FILE_ATTRIBUTE_HIDDEN | FILE_ATTRIBUTE_SYSTEM,
                    )

        if write_poster:
            os.replace(temp_poster, poster_path)
        if write_icon:
            os.replace(temp_icon, icon_path)
        os.replace(temp_ini, ini_path)

        _verify_image_file(poster_path)
        _verify_image_file(icon_path)

        ini_check, _ = read_ini_text(ini_path)
        if not re.search(r"(?im)^\s*IconResource\s*=\s*poster\.ico\s*,?\s*0?\s*$", ini_check):
            raise RuntimeError("desktop.ini is missing IconResource=poster.ico,0.")

        set_win_attributes(ini_path, add=FILE_ATTRIBUTE_HIDDEN | FILE_ATTRIBUTE_SYSTEM)
        set_win_attributes(icon_path, add=FILE_ATTRIBUTE_HIDDEN)
        if os.name == "nt":
            set_win_attributes(folder, add=FILE_ATTRIBUTE_READONLY)
        notify_explorer(folder)

        for target in targets:
            if not target.is_file() or target.stat().st_size <= 0:
                raise RuntimeError(f"Final verification failed: {target.name} is missing or empty.")

        return {
            "poster": str(poster_path),
            "icon": str(icon_path),
            "desktop_ini": str(ini_path),
            "poster_bytes": poster_path.stat().st_size,
            "icon_bytes": icon_path.stat().st_size,
        }

    except Exception:
        for target in reversed(targets):
            backup = backups.get(target, None)
            try:
                if os.name == "nt" and target.exists():
                    set_win_attributes(
                        target,
                        remove=FILE_ATTRIBUTE_READONLY | FILE_ATTRIBUTE_HIDDEN | FILE_ATTRIBUTE_SYSTEM,
                    )
                if backup is None:
                    if target.exists():
                        target.unlink()
                else:
                    restore_path = folder / f".restore_{uuid.uuid4().hex[:10]}_{target.name}"
                    restore_path.write_bytes(backup)
                    os.replace(restore_path, target)
                    previous_attrs = old_attrs.get(target)
                    if os.name == "nt" and previous_attrs is not None:
                        ctypes.windll.kernel32.SetFileAttributesW(str(target), previous_attrs)
            except Exception:
                pass
        if os.name == "nt" and folder_attrs is not None:
            try:
                ctypes.windll.kernel32.SetFileAttributesW(str(folder), folder_attrs)
            except Exception:
                pass
        raise
    finally:
        for path in temp_files:
            try:
                if path.exists():
                    path.unlink()
            except Exception:
                pass


@dataclass
class MovieItem:
    folder_name: str
    year: int | None
    query_title: str
    is_collection: bool
    folder_path: Path
    status: str = "NOT_SCANNED"
    note: str = ""
    safe_match: dict | None = None
    candidates: list = field(default_factory=list)


def sanitize_movie_title(title: str) -> str:
    """Return a Windows-safe folder title while preserving the movie's readable name."""
    title = re.sub(r'[<>:"/\\|?*]', "-", title)
    title = re.sub(r"\s+", " ", title).strip().rstrip(". ")
    if not title:
        raise ValueError("Movie title cannot be empty.")
    if title in (".", ".."):
        raise ValueError("Movie title is not a valid folder name.")
    return title


def make_movie_folder_name(title: str, year: int | None = None) -> str:
    safe_title = sanitize_movie_title(title)
    if year is not None:
        if not 1888 <= int(year) <= 2099:
            raise ValueError("Release year must be between 1888 and 2099.")
        return f"{safe_title} ({int(year)})"
    return safe_title


def discover_movie_folders(root: Path) -> list[MovieItem]:
    """Discover immediate child directories in any selected archive root."""
    root = Path(root).expanduser()
    if not root.is_dir():
        raise FileNotFoundError(f"Movie archive folder not found: {root}")
    items = []
    for folder_path in sorted(
        (path for path in root.iterdir() if path.is_dir()),
        key=lambda path: path.name.casefold(),
    ):
        year, query_title, is_collection = parse_folder_name(folder_path.name)
        items.append(MovieItem(
            folder_name=folder_path.name,
            year=year,
            query_title=query_title,
            is_collection=is_collection,
            folder_path=folder_path,
        ))
    return items


def find_duplicate_movie(items: list[MovieItem], title: str, year: int | None):
    """Find same normalized title + same year; a different year is always distinct."""
    wanted = (normalize_title(title), year)
    return next((
        item for item in items
        if (normalize_title(item.query_title), item.year) == wanted
    ), None)


class TMDBClient:
    def __init__(self, token: str):
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "MovieArchiveManager/2.2.0",
        })

    def _get_json(self, url: str, params: dict | None = None):
        last_error = None
        for attempt in range(4):
            try:
                response = self.session.get(url, params=params, timeout=35)
                if response.status_code == 401:
                    raise RuntimeError("TMDB token is invalid or expired (HTTP 401).")
                if response.status_code == 429 or response.status_code in (500, 502, 503, 504):
                    retry_after = response.headers.get("Retry-After", "")
                    try:
                        wait = min(max(float(retry_after), 1.0), 12.0)
                    except (TypeError, ValueError):
                        wait = min(2 ** attempt, 8)
                    time.sleep(wait)
                    continue
                response.raise_for_status()
                return response.json()
            except RuntimeError:
                raise
            except requests.RequestException as exc:
                last_error = exc
                time.sleep(min(2 ** attempt, 8))
        if last_error:
            raise RuntimeError(f"TMDB request failed after retries: {last_error}")
        raise RuntimeError("TMDB rate limit or server error persisted after retries.")

    def _search_pages(self, query: str, year: int | None = None, page_limit: int = 3):
        params = {
            "query": query,
            "language": "en-US",
            "include_adult": "false",
            "page": 1,
        }
        if year is not None:
            params["year"] = str(year)
        first = self._get_json(f"{TMDB_API}/search/movie", params=params)
        results = list(first.get("results", []))
        total_pages = min(int(first.get("total_pages") or 1), page_limit)
        for page in range(2, total_pages + 1):
            page_params = dict(params)
            page_params["page"] = page
            results.extend(self._get_json(f"{TMDB_API}/search/movie", params=page_params).get("results", []))
        return results

    def search_movies(self, query: str, year: int):
        """Search variants and return ONLY results whose release_date year equals folder year."""
        variants = title_query_variants(query)
        collected = {}
        # First use TMDB's year filter.
        for variant in variants:
            for result in self._search_pages(variant, year=year, page_limit=3):
                if (result.get("release_date") or "")[:4] == str(year) and result.get("id") is not None:
                    collected[int(result["id"])] = result
            if collected:
                break
        # Fallback: omit server-side year filter, then enforce exact year locally.
        if not collected:
            for variant in variants:
                for result in self._search_pages(variant, year=None, page_limit=3):
                    if (result.get("release_date") or "")[:4] == str(year) and result.get("id") is not None:
                        collected[int(result["id"])] = result
                if collected:
                    break
        return list(collected.values())

    def search_movies_all_years(self, query: str):
        """Manual-review search across years. UI shows the release year and warns on mismatch."""
        collected = {}
        last_results = []
        for variant in title_query_variants(query):
            results = self._search_pages(variant, year=None, page_limit=3)
            last_results = results
            for result in results:
                if result.get("id") is not None:
                    collected[int(result["id"])] = result
            if collected:
                break
        return list(collected.values()) if collected else last_results

    def get_movie_details(self, movie_id: int):
        """Fetch movie metadata and credits used to build category indexes."""
        return self._get_json(
            f"{TMDB_API}/movie/{int(movie_id)}",
            params={"language": "en-US", "append_to_response": "credits"},
        )

    def download_poster(self, poster_path: str) -> bytes:
        url = TMDB_IMAGE + poster_path
        last_error = None
        for attempt in range(4):
            try:
                response = self.session.get(url, timeout=45)
                if response.status_code == 429 or response.status_code in (500, 502, 503, 504):
                    time.sleep(min(2 ** attempt, 8))
                    continue
                response.raise_for_status()
                data = response.content
                if not data:
                    raise RuntimeError("TMDB returned an empty poster file.")
                if Image is not None:
                    try:
                        with Image.open(io.BytesIO(data)) as im:
                            im.verify()
                    except Exception as exc:
                        raise RuntimeError(f"TMDB poster is not a valid image: {exc}")
                return data
            except requests.RequestException as exc:
                last_error = exc
                time.sleep(min(2 ** attempt, 8))
        raise RuntimeError(f"Could not download TMDB poster after retries: {last_error}")


def filter_exact_year_results(results: list[dict], expected_year: int):
    """Return only TMDB movie results whose release_date year equals the folder year."""
    expected = str(expected_year)
    return [
        result for result in results
        if (result.get("release_date") or "")[:4] == expected
    ]


def rank_candidates(query: str, candidates: list[dict]):
    nq = normalize_title(query)
    ranked = []
    for result in candidates:
        title = result.get("title") or ""
        original = result.get("original_title") or title
        score = max(
            SequenceMatcher(None, nq, normalize_title(title)).ratio(),
            SequenceMatcher(None, nq, normalize_title(original)).ratio(),
        )
        exact = nq in {
            normalize_title(title),
            normalize_title(original),
        }
        ranked.append((exact, score, float(result.get("popularity") or 0), result))
    ranked.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    return ranked


def find_best_exact_match(query: str, candidates: list[dict]):
    """
    Return (candidate, explanation).

    Safety rules:
    - candidates must already have been filtered to the folder's exact release year;
    - only normalized exact title/original-title matches are considered;
    - if multiple exact-title candidates remain, auto-select only when TMDB
      vote_count/popularity show a clear lead; otherwise leave for manual review.
    """
    ranked = rank_candidates(query, candidates)
    exact = [
        result for is_exact, _score, _pop, result in ranked
        if is_exact and result.get("poster_path")
    ]
    # Deduplicate repeated entries by TMDB ID.
    unique = {int(result["id"]): result for result in exact}
    options = list(unique.values())

    if not options:
        return None, "No exact-title candidate with a poster was found."

    if len(options) == 1:
        return options[0], "One exact-title candidate exists in the exact folder year."

    # For same-title/same-year duplicates, use community evidence as a tie-breaker.
    # A large, explicit lead is required; close results remain manual-review cases.
    options.sort(
        key=lambda result: (
            int(result.get("vote_count") or 0),
            float(result.get("popularity") or 0),
        ),
        reverse=True,
    )
    best = options[0]
    second = options[1]
    best_votes = int(best.get("vote_count") or 0)
    second_votes = int(second.get("vote_count") or 0)
    best_pop = float(best.get("popularity") or 0)
    second_pop = float(second.get("popularity") or 0)

    vote_lead_is_clear = (
        best_votes >= 30
        and best_votes >= max(second_votes * 1.75, second_votes + 25)
    )
    popularity_lead_is_clear = (
        best_votes >= 20
        and best_pop >= max(second_pop * 2.5, second_pop + 5.0)
    )

    if vote_lead_is_clear or popularity_lead_is_clear:
        return (
            best,
            f"Selected the strongest of {len(options)} exact-title/exact-year candidates "
            f"using TMDB votes ({best_votes} vs {second_votes}) and popularity "
            f"({best_pop:.2f} vs {second_pop:.2f}).",
        )

    return (
        None,
        f"{len(options)} exact-title candidates exist in the exact year, "
        "but TMDB vote/popularity data do not show a sufficiently clear winner.",
    )


def find_unique_exact_match(query: str, candidates: list[dict]):
    # Backward-compatible wrapper used by the earlier safe-search workflow.
    candidate, _reason = find_best_exact_match(query, candidates)
    return candidate


class MoviePosterManager:
    def __init__(self, root):
        self.root = root
        self.root.title("Movie Archive Manager v2.2.0 — Linked Categories")
        self.root.geometry("1320x850")
        self.root.minsize(1120, 740)

        remembered_root = DEFAULT_ROOT
        if SETTINGS_FILE.exists():
            try:
                saved_settings = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
                remembered_root = saved_settings.get("archive_root") or DEFAULT_ROOT
            except Exception:
                pass
        # Older versions stored the actual Movies folder. New versions store its parent library root.
        remembered_path = Path(remembered_root).expanduser()
        if (
            remembered_path.name.casefold() == "movies"
            and remembered_path.parent.is_dir()
            and not (remembered_path / "Movies").is_dir()
        ):
            remembered_root = str(remembered_path.parent)
        self.root_var = tk.StringVar(value=remembered_root)
        self.token_var = tk.StringVar()
        self.query_var = tk.StringVar()
        self.year_var = tk.StringVar(value="—")
        self.selected_info_var = tk.StringVar(value="Select a movie folder.")
        self.status_var = tk.StringVar(value="Choose an archive folder, then scan or add movies.")
        self.progress_var = tk.DoubleVar(value=0)

        self.items: list[MovieItem] = []
        self.item_by_name: dict[str, MovieItem] = {}
        self.auto_matches: dict[str, dict] = {}
        self.candidate_by_iid: dict[str, dict] = {}
        self.current_item: MovieItem | None = None
        self.tmdb: TMDBClient | None = None
        self.msg_queue = queue.Queue()
        self.worker_running = False
        self.preview_image = None
        self._build_ui()
        self._load_token()
        self.root.after(150, self._poll_queue)
        if self.root_var.get().strip():
            self.scan_targets()
        else:
            self.status_var.set("Choose a library root (the folder containing Movies), then scan the archive.")

    def _build_ui(self):
        style = ttk.Style()
        try:
            style.theme_use("vista")
        except Exception:
            pass

        top = ttk.Frame(self.root, padding=10)
        top.pack(fill="x")

        ttk.Label(top, text="Library root:").grid(row=0, column=0, sticky="w")
        ttk.Entry(top, textvariable=self.root_var, width=65).grid(row=0, column=1, sticky="ew", padx=6)
        ttk.Button(top, text="Browse…", command=self.browse_root).grid(row=0, column=2, padx=4)
        ttk.Button(top, text="Scan archive", command=self.scan_targets).grid(row=0, column=3, padx=4)
        ttk.Button(top, text="Add new movie…", command=self.add_new_movie).grid(row=0, column=4, padx=4)

        ttk.Label(top, text="TMDB Read Access Token:").grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.token_entry = ttk.Entry(top, textvariable=self.token_var, show="*", width=65)
        self.token_entry.grid(row=1, column=1, sticky="ew", padx=6, pady=(8, 0))
        ttk.Button(top, text="Save token", command=self.save_token).grid(row=1, column=2, padx=4, pady=(8, 0))
        ttk.Button(top, text="Test connection", command=self.test_connection).grid(row=1, column=3, padx=4, pady=(8, 0))
        ttk.Button(top, text="Update category folders", command=self.build_category_indexes).grid(row=1, column=4, padx=4, pady=(8, 0))
        ttk.Button(top, text="Edit movie metadata", command=self.edit_category_metadata).grid(row=1, column=5, padx=4, pady=(8, 0))
        top.columnconfigure(1, weight=1)

        note = ttk.Label(
            self.root,
            text="Library layout: Movies stores the only real copies. Directors / Actors / Collections / Genres contain directory links, not duplicate videos.",
            foreground="#9a4b00",
            padding=(10, 0, 10, 8),
        )
        note.pack(anchor="w")

        main = ttk.Panedwindow(self.root, orient="horizontal")
        main.pack(fill="both", expand=True, padx=10, pady=4)

        left = ttk.Frame(main, padding=(0, 0, 8, 0))
        right = ttk.Frame(main, padding=(8, 0, 0, 0))
        main.add(left, weight=3)
        main.add(right, weight=4)

        ttk.Label(left, text="Movies in the main Movies folder — select multiple with Ctrl / Shift").pack(anchor="w")
        cols = ("year", "status", "folder")
        self.folder_tree = ttk.Treeview(left, columns=cols, show="headings", selectmode="extended", height=24)
        self.folder_tree.heading("year", text="Year")
        self.folder_tree.heading("status", text="Status")
        self.folder_tree.heading("folder", text="Movie folder")
        self.folder_tree.column("year", width=58, anchor="center")
        self.folder_tree.column("status", width=125, anchor="center")
        self.folder_tree.column("folder", width=380, anchor="w")
        yscroll = ttk.Scrollbar(left, orient="vertical", command=self.folder_tree.yview)
        self.folder_tree.configure(yscrollcommand=yscroll.set)
        self.folder_tree.pack(side="left", fill="both", expand=True)
        yscroll.pack(side="right", fill="y")
        self.folder_tree.bind("<<TreeviewSelect>>", self.on_folder_select)

        # Right panel
        ttk.Label(right, textvariable=self.selected_info_var, wraplength=590).pack(anchor="w", pady=(0, 8))
        query_frame = ttk.Frame(right)
        query_frame.pack(fill="x")
        ttk.Label(query_frame, text="Search title:").pack(side="left")
        self.query_entry = ttk.Entry(query_frame, textvariable=self.query_var)
        self.query_entry.pack(side="left", fill="x", expand=True, padx=6)
        ttk.Label(query_frame, text="Year:").pack(side="left")
        ttk.Label(query_frame, textvariable=self.year_var, width=6, foreground="#1261a0").pack(side="left")
        search_buttons = ttk.Frame(right)
        search_buttons.pack(anchor="w", pady=6)
        self.search_btn = ttk.Button(
            search_buttons, text="Search exact year", command=self.search_selected
        )
        self.search_btn.pack(side="left", padx=(0, 6))
        ttk.Button(
            search_buttons, text="Search all years (manual)", command=self.search_selected_all_years
        ).pack(side="left")

        ttk.Label(right, text="TMDB results — check release year before applying").pack(anchor="w")
        candidate_frame = ttk.Frame(right)
        candidate_frame.pack(fill="x")
        cand_cols = ("title", "year", "rating", "original")
        self.candidate_tree = ttk.Treeview(candidate_frame, columns=cand_cols, show="headings", height=8, selectmode="browse")
        for col, label in [("title", "Title"), ("year", "Year"), ("rating", "Rating"), ("original", "Original title")]:
            self.candidate_tree.heading(col, text=label)
        self.candidate_tree.column("title", width=210)
        self.candidate_tree.column("year", width=55, anchor="center")
        self.candidate_tree.column("rating", width=55, anchor="center")
        self.candidate_tree.column("original", width=200)
        cys = ttk.Scrollbar(candidate_frame, orient="vertical", command=self.candidate_tree.yview)
        self.candidate_tree.configure(yscrollcommand=cys.set)
        self.candidate_tree.pack(side="left", fill="x", expand=True)
        cys.pack(side="right", fill="y")
        self.candidate_tree.bind("<<TreeviewSelect>>", self.on_candidate_select)

        preview_row = ttk.Frame(right)
        preview_row.pack(fill="both", expand=True, pady=8)
        self.preview_label = ttk.Label(preview_row, text="Poster preview", anchor="center", width=22)
        self.preview_label.pack(side="left", fill="y", padx=(0, 12))
        self.details_text = tk.Text(preview_row, height=8, wrap="word", state="disabled")
        self.details_text.pack(side="left", fill="both", expand=True)

        actions = ttk.Frame(right)
        actions.pack(fill="x", pady=4)
        ttk.Button(actions, text="Apply selected poster(s)", command=self.apply_selected_candidate).pack(side="left", padx=(0, 5))
        ttk.Button(actions, text="Import poster file…", command=self.choose_local_poster).pack(side="left", padx=5)
        ttk.Button(actions, text="Repair icon", command=self.build_icon_only).pack(side="left", padx=5)

        url_frame = ttk.Frame(right)
        url_frame.pack(fill="x", pady=(2, 6))
        ttk.Label(url_frame, text="Poster image URL:").pack(side="left")
        self.poster_url_var = tk.StringVar()
        ttk.Entry(url_frame, textvariable=self.poster_url_var).pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(url_frame, text="Import URL", command=self.import_poster_from_url).pack(side="left")

        batch = ttk.LabelFrame(right, text="Batch actions", padding=8)
        batch.pack(fill="x", pady=(8, 4))
        ttk.Button(batch, text="Complete selected safely", command=self.batch_apply_selected_safe).pack(side="left", padx=4)
        ttk.Button(batch, text="Find safe matches (all)", command=self.batch_find_safe).pack(side="left", padx=4)
        ttk.Button(batch, text="Download safe matches", command=self.batch_apply_safe).pack(side="left", padx=4)
        ttk.Label(batch, text="Selected batch: unique exact title + exact year only.").pack(side="left", padx=8)

        bottom = ttk.Frame(self.root, padding=(10, 6, 10, 10))
        bottom.pack(fill="x")
        ttk.Progressbar(bottom, variable=self.progress_var, maximum=100).pack(fill="x")
        ttk.Label(bottom, textvariable=self.status_var).pack(anchor="w", pady=(5, 0))
        ttk.Label(
            bottom,
            text="Uses TMDB data; this application is not endorsed or certified by TMDB.",
            foreground="#666666",
        ).pack(anchor="e")

    def _load_token(self):
        if TOKEN_FILE.exists():
            try:
                self.token_var.set(TOKEN_FILE.read_text(encoding="utf-8-sig").strip())
            except Exception:
                pass

    def save_token(self):
        token = self.token_var.get().strip()
        if not token:
            messagebox.showwarning("Missing token", "Paste your TMDB API Read Access Token first.")
            return
        try:
            TOKEN_FILE.write_text(token, encoding="utf-8")
            self.status_var.set(f"Token saved locally in {TOKEN_FILE.name}.")
            self.tmdb = TMDBClient(token)
            messagebox.showinfo("Saved", "TMDB token saved locally. It is not included in the program ZIP.")
        except Exception as exc:
            messagebox.showerror("Could not save token", str(exc))

    def get_client(self):
        token = self.token_var.get().strip()
        if not token and TOKEN_FILE.exists():
            token = TOKEN_FILE.read_text(encoding="utf-8-sig").strip()
        if not token:
            raise RuntimeError("Enter your TMDB API Read Access Token and click Save token.")
        if self.tmdb is None:
            self.tmdb = TMDBClient(token)
        return self.tmdb

    def test_connection(self):
        try:
            client = self.get_client()
        except Exception as exc:
            messagebox.showerror("TMDB token required", str(exc))
            return

        def work():
            try:
                response = client.session.get(f"{TMDB_API}/configuration", timeout=25)
                response.raise_for_status()
                self.msg_queue.put(("connection", True, "TMDB connection successful."))
            except Exception as exc:
                self.msg_queue.put(("connection", False, str(exc)))
        self._start_worker(work, "Testing TMDB connection…")

    def browse_root(self):
        initial = self.root_var.get().strip()
        if not initial or not Path(initial).is_dir():
            initial = str(Path.home())
        selected = filedialog.askdirectory(
            initialdir=initial,
            title="Select the library root (the folder containing Movies) or select Movies itself",
        )
        if selected:
            selected_path = Path(selected)
            # Normalize selecting ...\Movies to its parent library root.
            normalized = (
                selected_path.parent
                if selected_path.name.casefold() == "movies" and not (selected_path / "Movies").is_dir()
                else selected_path
            )
            self.root_var.set(str(normalized))
            try:
                SETTINGS_FILE.write_text(
                    json.dumps({"archive_root": str(normalized)}, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            except Exception:
                pass
            self.scan_targets()

    def load_targets(self):
        """Backward-compatible entry point; this version scans the chosen archive directly."""
        self.scan_targets()

    def _library_paths(self, create_movies: bool = False):
        selected_root = self.root_var.get().strip()
        if not selected_root:
            raise ValueError("Choose a library root first. It must be the folder containing Movies, or the Movies folder itself.")
        return resolve_library_layout(selected_root, create_movies=create_movies)

    @staticmethod
    def _safe_folder_title(title: str) -> str:
        return sanitize_movie_title(title)

    def add_new_movie(self):
        """Create a new movie folder under the currently selected archive root."""
        try:
            _library_root, root_path = self._library_paths(create_movies=True)
        except Exception as exc:
            messagebox.showerror("Library folder not ready", str(exc))
            return

        dialog = tk.Toplevel(self.root)
        dialog.title("Add a new movie to archive")
        dialog.transient(self.root)
        dialog.grab_set()
        dialog.resizable(False, False)
        frame = ttk.Frame(dialog, padding=16)
        frame.pack(fill="both", expand=True)

        title_var = tk.StringVar()
        year_var = tk.StringVar()
        ttk.Label(frame, text="Movie title:").grid(row=0, column=0, sticky="w", pady=5)
        title_entry = ttk.Entry(frame, textvariable=title_var, width=42)
        title_entry.grid(row=0, column=1, sticky="ew", pady=5)
        ttk.Label(frame, text="Release year (optional):").grid(row=1, column=0, sticky="w", pady=5)
        year_entry = ttk.Entry(frame, textvariable=year_var, width=12)
        year_entry.grid(row=1, column=1, sticky="w", pady=5)
        ttk.Label(
            frame,
            text="The folder will be created as Title (Year). Different years remain separate movies.",
            wraplength=390,
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(6, 12))

        def create():
            try:
                title = self._safe_folder_title(title_var.get())
                raw_year = year_var.get().strip()
                year = None
                if raw_year:
                    if not re.fullmatch(r"\d{4}", raw_year):
                        raise ValueError("Enter a four-digit release year, or leave it blank.")
                    year = int(raw_year)
                folder_name = make_movie_folder_name(title, year)
                target = root_path / folder_name

                # Detect same normalized title + same year, but never merge different years.
                duplicate = find_duplicate_movie(self.items, title, year)
                if duplicate:
                    if messagebox.askyesno(
                        "Movie already in archive",
                        f"A movie with this normalized title and year is already listed:\n"
                        f"{duplicate.folder_name}\n\nSelect the existing folder instead?",
                        parent=dialog,
                    ):
                        dialog.destroy()
                        self._select_movie_folder(duplicate.folder_name)
                    return
                if target.exists():
                    if target.is_dir():
                        messagebox.showinfo("Folder already exists", f"This folder already exists:\n{target}", parent=dialog)
                        dialog.destroy()
                        self.scan_targets()
                        self._select_movie_folder(folder_name)
                    else:
                        messagebox.showerror("Name conflict", f"A file already uses this name:\n{target}", parent=dialog)
                    return
                target.mkdir(parents=False, exist_ok=False)
                dialog.destroy()
                self.scan_targets()
                self._select_movie_folder(folder_name)
                self.status_var.set(f"Created movie folder: {folder_name}. Search TMDB or import a poster.")
            except Exception as exc:
                messagebox.showerror("Could not add movie", str(exc), parent=dialog)

        buttons = ttk.Frame(frame)
        buttons.grid(row=3, column=0, columnspan=2, sticky="e")
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(buttons, text="Create movie folder", command=create).pack(side="right")
        frame.columnconfigure(1, weight=1)
        title_entry.focus_set()
        dialog.bind("<Return>", lambda _event: create())

    def _metadata_file(self, library_root: Path) -> Path:
        database_dir = library_root / "Database"
        database_dir.mkdir(parents=True, exist_ok=True)
        return database_dir / "movie_metadata.json"

    def _load_metadata_cache(self, library_root: Path) -> dict:
        path = self._metadata_file(library_root)
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_metadata_cache(self, library_root: Path, cache: dict):
        path = self._metadata_file(library_root)
        temp = path.with_suffix(".json.tmp")
        temp.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, path)

    def edit_category_metadata(self):
        """Allow manual category metadata for films not found in TMDB."""
        item = self.selected_item()
        if not item:
            messagebox.showwarning("Select a movie", "Select one movie in the Movies list first.")
            return
        try:
            library_root, _movies_root = self._library_paths(create_movies=True)
            cache = self._load_metadata_cache(library_root)
        except Exception as exc:
            messagebox.showerror("Library error", str(exc))
            return

        existing = cache.get(item.folder_name, {})
        dialog = tk.Toplevel(self.root)
        dialog.title(f"Category metadata — {item.folder_name}")
        dialog.transient(self.root)
        dialog.grab_set()
        dialog.geometry("560x410")
        frame = ttk.Frame(dialog, padding=14)
        frame.pack(fill="both", expand=True)

        directors_var = tk.StringVar(value=", ".join(existing.get("directors", [])))
        actors_var = tk.StringVar(value=", ".join(existing.get("actors", [])))
        collection_var = tk.StringVar(value=existing.get("collection") or "")
        genres_var = tk.StringVar(value=", ".join(existing.get("genres", [])))

        ttk.Label(frame, text=f"Movie: {item.folder_name}", font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(0, 10))
        fields = [
            ("Directors (comma-separated)", directors_var),
            ("Actors (comma-separated)", actors_var),
            ("Collection (one name)", collection_var),
            ("Genres (comma-separated)", genres_var),
        ]
        for label, variable in fields:
            ttk.Label(frame, text=label).pack(anchor="w", pady=(5, 1))
            ttk.Entry(frame, textvariable=variable).pack(fill="x")
        ttk.Label(
            frame,
            text="Use this form if TMDB has no record or its credits are incomplete. Separate multiple names with commas.",
            wraplength=520,
            foreground="#666666",
        ).pack(anchor="w", pady=10)

        def save():
            def split_names(value):
                return list(dict.fromkeys(x.strip() for x in value.split(",") if x.strip()))
            record = dict(existing)
            record.update({
                "year": item.year,
                "directors": split_names(directors_var.get()),
                "actors": split_names(actors_var.get()),
                "collection": collection_var.get().strip() or None,
                "genres": split_names(genres_var.get()),
                "source": "manual",
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            })
            cache[item.folder_name] = record
            try:
                self._save_metadata_cache(library_root, cache)
                dialog.destroy()
                messagebox.showinfo(
                    "Metadata saved",
                    "Manual category metadata was saved. Now click 'Update category folders' to create the links."
                )
            except Exception as exc:
                messagebox.showerror("Could not save metadata", str(exc), parent=dialog)

        buttons = ttk.Frame(frame)
        buttons.pack(fill="x", pady=(8, 0))
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(buttons, text="Save metadata", command=save).pack(side="right")

    def build_category_indexes(self):
        """Create/update actor/director/collection/genre directory junctions without copying films."""
        if self.worker_running:
            messagebox.showinfo("Please wait", "Another operation is still running.")
            return
        try:
            library_root, movies_root = self._library_paths(create_movies=True)
            items = discover_movie_folders(movies_root)
            cache = self._load_metadata_cache(library_root)
        except Exception as exc:
            messagebox.showerror("Library error", str(exc))
            return
        if not items:
            messagebox.showinfo("No movies", "No movie folders were found inside the Movies folder.")
            return

        needs_tmdb = [
            item for item in items
            if not (
                cache.get(item.folder_name)
                and cache[item.folder_name].get("year") == item.year
                and (
                    cache[item.folder_name].get("source") == "manual"
                    or cache[item.folder_name].get("tmdb_id")
                )
            ) and item.year is not None
        ]
        client = None
        if needs_tmdb:
            try:
                client = self.get_client()
            except Exception as exc:
                messagebox.showerror(
                    "TMDB token required",
                    f"{len(needs_tmdb)} movie(s) need metadata from TMDB.\\n"
                    "Enter/save your TMDB token, or use 'Edit movie metadata' to enter their categories manually.\\n\\n"
                    f"{exc}"
                )
                return

        if not messagebox.askyesno(
            "Build category folders",
            f"Process {len(items)} movie folder(s)?\\n\\n"
            "The program will create Directors, Actors, Collections and Genres folders.\\n"
            "They contain directory junctions pointing to Movies; no video or poster files are copied.\\n"
            "TMDB supplies metadata when available. The first 10 billed actors are indexed.\\n"
            "Movies with no year or no safe TMDB match can be filled manually with 'Edit movie metadata'.\\n\\n"
            "Continue?"
        ):
            return

        def work():
            created = existing_count = skipped = errors = 0
            report_path = library_root / "Database" / f"category_index_report_{time.strftime('%Y%m%d_%H%M%S')}.csv"
            report_path.parent.mkdir(parents=True, exist_ok=True)
            fields = ["movie_folder", "year", "tmdb_id", "directors", "actors", "collection", "genres", "new_links", "existing_links", "status", "note"]
            with report_path.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=fields)
                writer.writeheader()

                for index, item in enumerate(items, 1):
                    record = cache.get(item.folder_name, {})
                    previous_link_paths = set(record.get("link_paths", []))
                    record_valid = (
                        record.get("year") == item.year
                        and (record.get("source") == "manual" or record.get("tmdb_id"))
                    )
                    status = ""
                    note = ""
                    movie_created = movie_existing = 0
                    tmdb_id = record.get("tmdb_id", "")
                    try:
                        if not record_valid:
                            if item.year is None:
                                status = "MANUAL_METADATA_REQUIRED"
                                note = "Folder has no release year. Use Edit movie metadata."
                                skipped += 1
                            else:
                                candidates = client.search_movies(item.query_title, item.year) if client else []
                                match, reason = find_best_exact_match(item.query_title, candidates)
                                if not match:
                                    status = "TMDB_MATCH_NOT_FOUND"
                                    note = reason or "No safe exact-title + exact-year TMDB match. Add metadata manually."
                                    skipped += 1
                                else:
                                    tmdb_id = int(match["id"])
                                    details = client.get_movie_details(tmdb_id)
                                    record = extract_movie_category_metadata(details, actor_limit=10)
                                    record.update({
                                        "year": item.year,
                                        "tmdb_id": tmdb_id,
                                        "source": "tmdb",
                                        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                                    })
                                    cache[item.folder_name] = record
                                    record_valid = True

                        if record_valid:
                            mapping = {
                                "Directors": record.get("directors", []),
                                "Actors": record.get("actors", []),
                                "Genres": record.get("genres", []),
                                "Collections": [record.get("collection")] if record.get("collection") else [],
                            }
                            new_link_rel_paths = []
                            for category, names in mapping.items():
                                for raw_name in dict.fromkeys(names or []):
                                    category_name = sanitize_movie_title(str(raw_name))
                                    link_path = library_root / category / category_name / item.folder_name
                                    try:
                                        outcome = create_directory_junction(link_path, item.folder_path)
                                        new_link_rel_paths.append(str(link_path.relative_to(library_root)))
                                        if outcome == "CREATED":
                                            movie_created += 1
                                        else:
                                            movie_existing += 1
                                    except FileExistsError as exc:
                                        errors += 1
                                        note += f" Link conflict: {exc};"
                                    except Exception as exc:
                                        errors += 1
                                        note += f" Link error: {exc};"

                            # Remove obsolete links previously managed by this app, but only link objects.
                            old_links = previous_link_paths | set(record.get("link_paths", []))
                            new_links = set(new_link_rel_paths)
                            for stale_rel in old_links - new_links:
                                stale_path = library_root / stale_rel
                                try:
                                    if remove_directory_junction(stale_path, expected_target=item.folder_path):
                                        pass
                                except Exception as exc:
                                    note += f" Could not remove stale link {stale_rel}: {exc};"
                            record["link_paths"] = sorted(new_links)
                            cache[item.folder_name] = record
                            if not status:
                                status = "INDEXED" if movie_created or movie_existing else "NO_CATEGORIES"
                                if not note:
                                    note = "Category links point to the one original movie folder; no media copied."
                        created += movie_created
                        existing_count += movie_existing

                    except Exception as exc:
                        errors += 1
                        status = "ERROR"
                        note = str(exc)

                    try:
                        self._save_metadata_cache(library_root, cache)
                    except Exception as exc:
                        errors += 1
                        note += f" Metadata cache save failed: {exc}"

                    writer.writerow({
                        "movie_folder": item.folder_name,
                        "year": item.year if item.year is not None else "",
                        "tmdb_id": tmdb_id,
                        "directors": "; ".join(record.get("directors", [])),
                        "actors": "; ".join(record.get("actors", [])),
                        "collection": record.get("collection") or "",
                        "genres": "; ".join(record.get("genres", [])),
                        "new_links": movie_created,
                        "existing_links": movie_existing,
                        "status": status,
                        "note": note,
                    })
                    self.msg_queue.put((
                        "category_progress",
                        index * 100 / len(items),
                        f"Indexing {index}/{len(items)}: {item.folder_name} — {status}"
                    ))
                    time.sleep(0.1)

            self.msg_queue.put(("category_done", created, existing_count, skipped, errors, str(report_path)))

        self._start_worker(work, f"Building linked category folders for {len(items)} movies…")

    def _select_movie_folder(self, folder_name: str):
        if folder_name in self.item_by_name and self.folder_tree.exists(folder_name):
            self.folder_tree.selection_set(folder_name)
            self.folder_tree.focus(folder_name)
            self.folder_tree.see(folder_name)
            self.on_folder_select()

    def _is_valid_image(self, path: Path):
        try:
            _verify_image_file(path)
            return True
        except Exception:
            return False

    def current_status(self, item: MovieItem):
        folder = item.folder_path
        if not folder.is_dir():
            return "NOT_FOUND", "Folder not found on selected drive"
        poster = folder / POSTER_NAME
        icon = folder / ICON_NAME
        ini = folder / INI_NAME
        poster_ok = False
        icon_ok = False
        try:
            _verify_image_file(poster)
            poster_ok = True
        except Exception:
            poster_ok = False
        try:
            _verify_image_file(icon)
            icon_ok = True
        except Exception:
            icon_ok = False
        configured = False
        if ini.is_file():
            try:
                txt, _enc = read_ini_text(ini)
                configured = bool(re.search(r"(?im)^\s*IconResource\s*=\s*poster\.ico", txt))
            except Exception:
                configured = False
        if poster_ok and icon_ok and configured:
            return "COMPLETE", "Poster and icon files are present"
        if not poster_ok and not icon_ok:
            return "BOTH_MISSING", "Poster and icon missing"
        if not poster_ok:
            return "POSTER_MISSING", "poster.jpg is missing"
        return "ICON_MISSING", "poster.ico or desktop.ini icon setting is missing"

    def scan_targets(self):
        """Scan only the canonical Movies folder; category link folders are never treated as movies."""
        if not self.root_var.get().strip():
            self.items = []
            self.item_by_name = {}
            if hasattr(self, "folder_tree"):
                self.folder_tree.delete(*self.folder_tree.get_children())
            self.status_var.set("Choose a library root (the folder containing Movies), then scan the archive.")
            return
        try:
            library_root, movies_root = self._library_paths(create_movies=True)
        except Exception as exc:
            self.items = []
            self.item_by_name = {}
            if hasattr(self, "folder_tree"):
                self.folder_tree.delete(*self.folder_tree.get_children())
            self.status_var.set(f"Library layout error: {exc}")
            return

        previous_selection = set(self.folder_tree.selection()) if hasattr(self, "folder_tree") else set()
        self.items = []
        self.item_by_name = {}
        try:
            self.items = discover_movie_folders(movies_root)
            for item in self.items:
                item.status, item.note = self.current_status(item)
                self.item_by_name[item.folder_name] = item

            self.folder_tree.delete(*self.folder_tree.get_children())
            for item in self.items:
                self.folder_tree.insert("", "end", iid=item.folder_name, values=(
                    item.year or "—", item.status, item.folder_name
                ))
            complete = sum(item.status == "COMPLETE" for item in self.items)
            missing = len(self.items) - complete
            self.status_var.set(
                f"Scanned {len(self.items)} movies in {movies_root}: {complete} complete, {missing} need attention."
            )
            for name in previous_selection:
                if name in self.item_by_name:
                    self._select_movie_folder(name)
                    break
        except PermissionError as exc:
            messagebox.showerror("Access denied", f"Cannot read this Movies folder:\n{exc}")
        except Exception as exc:
            messagebox.showerror("Archive scan failed", str(exc))

    def selected_item(self):
        selection = self.folder_tree.selection()
        if not selection:
            return None
        return self.item_by_name.get(selection[0])

    def on_folder_select(self, _event=None):
        item = self.selected_item()
        if not item:
            return
        self.current_item = item
        self.query_var.set(item.query_title)
        self.year_var.set(str(item.year) if item.year else "NO YEAR")
        self.selected_info_var.set(f"{item.folder_name}\n{item.note}")
        self.candidate_tree.delete(*self.candidate_tree.get_children())
        self.candidate_by_iid.clear()
        self.preview_label.configure(image="", text="Poster preview")
        self.preview_image = None
        self._set_details("")
        if item.year is None:
            self.search_btn.configure(state="disabled")
            self.selected_info_var.set(
                f"{item.folder_name}\nCollection folder without a release year: use a local collection poster."
            )
        else:
            self.search_btn.configure(state="normal")

    def _set_details(self, text):
        self.details_text.configure(state="normal")
        self.details_text.delete("1.0", "end")
        self.details_text.insert("1.0", text)
        self.details_text.configure(state="disabled")

    def _start_worker(self, func, message):
        if self.worker_running:
            messagebox.showinfo("Please wait", "Another operation is still running.")
            return False
        self.worker_running = True
        self.status_var.set(message)
        self.progress_var.set(0)
        threading.Thread(target=func, daemon=True).start()
        return True

    def _poll_queue(self):
        try:
            while True:
                message = self.msg_queue.get_nowait()
                kind = message[0]
                if kind == "connection":
                    self.worker_running = False
                    if message[1]:
                        messagebox.showinfo("TMDB", message[2])
                    else:
                        messagebox.showerror("TMDB connection failed", message[2])
                    self.status_var.set(message[2])
                elif kind == "progress":
                    self.progress_var.set(message[1])
                    self.status_var.set(message[2])
                elif kind == "batch_match":
                    _kind, name, status, match, note = message
                    item = self.item_by_name.get(name)
                    if item:
                        item.status = status
                        item.safe_match = match
                        item.note = note
                        self._refresh_item_row(item)
                        if match:
                            self.auto_matches[name] = match
                        else:
                            self.auto_matches.pop(name, None)
                elif kind == "batch_done":
                    self.worker_running = False
                    self.progress_var.set(100)
                    self.status_var.set(
                        f"Exact-year search finished. {len(self.auto_matches)} unique exact title + year matches are ready for review."
                    )
                    messagebox.showinfo(
                        "Search finished",
                        f"Unique exact title + exact year matches: {len(self.auto_matches)}\n"
                        "No poster files have been changed yet. Use 'Download safe matches' to apply them."
                    )
                elif kind == "manual_results":
                    self.worker_running = False
                    _kind, item_name, candidates, error = message
                    self._show_manual_results(item_name, candidates, error)
                elif kind == "preview":
                    # The preview download runs in a background worker. Release the
                    # worker lock as soon as its result reaches the UI thread, so the
                    # user can click "Apply selected TMDB poster" afterwards.
                    self.worker_running = False
                    _kind, candidate_id, image_bytes, error = message
                    self._show_preview(candidate_id, image_bytes, error)
                elif kind == "apply_done":
                    self.worker_running = False
                    _kind, name, success, text = message
                    item = self.item_by_name.get(name)
                    if item:
                        item.status, item.note = self.current_status(item)
                        self._refresh_item_row(item)
                    self.status_var.set(text)
                    if success:
                        messagebox.showinfo("Completed", text)
                    else:
                        messagebox.showerror("Could not apply poster", text)
                elif kind == "batch_apply_progress":
                    self.progress_var.set(message[1])
                    self.status_var.set(message[2])
                elif kind == "batch_apply_done":
                    self.worker_running = False
                    successes, failures, report_path = message[1], message[2], message[3]
                    self.progress_var.set(100)
                    self.scan_targets()
                    self.status_var.set(f"Batch finished: {successes} completed, {failures} errors.")
                    messagebox.showinfo(
                        "Batch completed",
                        f"Completed: {successes}\nErrors: {failures}\nReport: {report_path}"
                    )
                elif kind == "selected_batch_done":
                    self.worker_running = False
                    successes, manual, failures, skipped, report_path = message[1:]
                    self.progress_var.set(100)
                    self.scan_targets()
                    self.status_var.set(
                        f"Selected batch finished: {successes} completed, {manual} need review, {failures} errors."
                    )
                    messagebox.showinfo(
                        "Selected batch completed",
                        f"Successfully completed: {successes}\\n"
                        f"Need manual review: {manual}\\n"
                        f"Errors: {failures}\\n"
                        f"Skipped/already complete: {skipped}\\n\\n"
                        f"Report: {report_path}"
                    )
                elif kind == "category_progress":
                    self.progress_var.set(message[1])
                    self.status_var.set(message[2])
                elif kind == "category_done":
                    self.worker_running = False
                    created, existing, skipped, errors, report_path = message[1:]
                    self.progress_var.set(100)
                    self.status_var.set(
                        f"Category folders updated: {created} new links, {existing} existing, {skipped} skipped, {errors} errors."
                    )
                    messagebox.showinfo(
                        "Category folders updated",
                        f"New directory links: {created}\n"
                        f"Already existing: {existing}\n"
                        f"Skipped movies: {skipped}\n"
                        f"Link errors/conflicts: {errors}\n\n"
                        f"Report: {report_path}\n\n"
                        "No movie files were copied or moved."
                    )
        except queue.Empty:
            pass
        self.root.after(150, self._poll_queue)

    def _refresh_item_row(self, item):
        if self.folder_tree.exists(item.folder_name):
            self.folder_tree.item(item.folder_name, values=(
                item.year or "—", item.status, item.folder_name
            ))

    def batch_apply_selected_safe(self):
        """
        Multi-select workflow: search each selected folder independently.
        Only a unique exact-title + exact-release-year result is downloaded.
        Ambiguous, missing-year, and no-result cases remain for manual review.
        """
        if self.worker_running:
            return

        selected_names = list(self.folder_tree.selection())
        if not selected_names:
            messagebox.showinfo(
                "Select movie folders",
                "Select one or more rows first. Use Ctrl or Shift for multi-selection."
            )
            return

        selected_items = [self.item_by_name[name] for name in selected_names if name in self.item_by_name]
        targets = []
        skipped = 0
        for item in selected_items:
            if not item.folder_path.is_dir():
                skipped += 1
                continue
            status, _note = self.current_status(item)
            if status == "COMPLETE":
                skipped += 1
            else:
                targets.append(item)

        if not targets:
            messagebox.showinfo("Nothing to process", "Selected folders are already complete or unavailable.")
            return

        try:
            client = self.get_client()
        except Exception as exc:
            messagebox.showerror("TMDB token required", str(exc))
            return

        if not messagebox.askyesno(
            "Complete selected folders",
            f"Process {len(targets)} selected incomplete folder(s)?\\n\\n"
            "Each folder is searched separately using its own year.\\n"
            "Automatic download requires one unique exact-title + exact-year result.\\n"
            "Ambiguous/no-result/collection cases are left for manual review."
        ):
            return

        def work():
            successes = manual = failures = skipped_during = 0
            report = APP_DIR / "selected_batch_report.csv"
            fields = [
                "folder", "year", "query_title", "tmdb_id", "matched_title",
                "release_date", "vote_count", "popularity", "status", "note"
            ]
            with report.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=fields)
                writer.writeheader()

                for index, item in enumerate(targets, 1):
                    result = None
                    status = ""
                    note = ""
                    try:
                        current_status, _current_note = self.current_status(item)
                        if current_status == "COMPLETE":
                            status = "SKIPPED"
                            note = "Folder was already complete; no files changed."
                            skipped_during += 1
                        elif item.year is None or item.is_collection:
                            status = "MANUAL_COLLECTION"
                            note = "No single release year for this collection folder; choose a local poster."
                            manual += 1
                        else:
                            candidates = client.search_movies(item.query_title, item.year)
                            result = find_unique_exact_match(item.query_title, candidates)

                            if result is None:
                                if candidates:
                                    status = "MANUAL_REVIEW"
                                    note = (
                                        f"{len(candidates)} exact-year candidate(s), but no unique exact-title "
                                        "match; select the correct poster manually."
                                    )
                                else:
                                    status = "NO_EXACT_YEAR_MATCH"
                                    note = (
                                        f"No TMDB movie found for release year {item.year}. "
                                        "Other years were deliberately not considered."
                                    )
                                manual += 1
                            else:
                                release_year = (result.get("release_date") or "")[:4]
                                if release_year != str(item.year):
                                    raise RuntimeError("Safety stop: candidate year differs from folder year.")
                                if not result.get("poster_path"):
                                    status = "NO_POSTER_ON_TMDB"
                                    note = "Exact title/year match found, but TMDB has no poster image."
                                    manual += 1
                                else:
                                    image_bytes = client.download_poster(result["poster_path"])
                                    apply_poster_and_icon(item.folder_path, image_bytes=image_bytes)
                                    successes += 1
                                    status = "DONE"
                                    note = "Unique exact title + exact release year; poster and icon created."
                    except Exception as exc:
                        failures += 1
                        status = "ERROR"
                        note = str(exc)

                    writer.writerow({
                        "folder": item.folder_name,
                        "year": item.year if item.year is not None else "",
                        "query_title": item.query_title,
                        "tmdb_id": result.get("id") if result else "",
                        "matched_title": result.get("title") if result else "",
                        "release_date": result.get("release_date") if result else "",
                        "vote_count": result.get("vote_count") if result else "",
                        "popularity": result.get("popularity") if result else "",
                        "status": status,
                        "note": note,
                    })
                    self.msg_queue.put((
                        "batch_apply_progress",
                        index * 100 / len(targets),
                        f"Processing selected {index}/{len(targets)}: {item.folder_name} — {status}"
                    ))
                    time.sleep(0.15)

            self.msg_queue.put((
                "selected_batch_done", successes, manual, failures, skipped + skipped_during, str(report)
            ))

        self._start_worker(work, f"Processing {len(targets)} selected folders with exact-year matching…")

    def batch_find_safe(self):
        try:
            client = self.get_client()
        except Exception as exc:
            messagebox.showerror("TMDB token required", str(exc))
            return

        targets = [item for item in self.items if item.status != "COMPLETE" and item.folder_path.is_dir()]
        self.auto_matches.clear()
        for item in self.items:
            item.safe_match = None
        if not targets:
            messagebox.showinfo("Nothing to search", "All target folders are complete or missing.")
            return

        def work():
            for index, item in enumerate(targets, 1):
                if item.year is None or item.is_collection:
                    self.msg_queue.put(("batch_match", item.folder_name, "MANUAL_COLLECTION", None,
                                        "No single movie year; use a local collection poster."))
                    self.msg_queue.put(("progress", index * 100 / len(targets),
                                        f"Checking {index}/{len(targets)}: {item.folder_name}"))
                    continue
                try:
                    query = item.query_title
                    candidates = client.search_movies(query, item.year)
                    match = find_unique_exact_match(query, candidates)
                    if match:
                        status = "SAFE_MATCH"
                        note = f"Unique exact title and exact release year {item.year}: {match.get('title')}"
                    elif candidates:
                        status = "MANUAL_REVIEW"
                        note = f"{len(candidates)} candidates in exact year {item.year}; manual selection required."
                    else:
                        status = "NO_EXACT_YEAR_MATCH"
                        note = f"No TMDB result for exact year {item.year}. Other years were not considered."
                    self.msg_queue.put(("batch_match", item.folder_name, status, match, note))
                except Exception as exc:
                    self.msg_queue.put(("batch_match", item.folder_name, "SEARCH_ERROR", None, str(exc)))
                self.msg_queue.put(("progress", index * 100 / len(targets),
                                    f"Searching {index}/{len(targets)}: {item.folder_name}"))
                time.sleep(0.18)
            self.msg_queue.put(("batch_done",))

        self._start_worker(work, f"Searching {len(targets)} incomplete folders (exact year only)…")

    def batch_apply_safe(self):
        if self.worker_running:
            return
        matches = [(self.item_by_name[name], result) for name, result in self.auto_matches.items()
                   if name in self.item_by_name]
        if not matches:
            messagebox.showinfo("No safe matches", "Run 'Find safe exact title + year matches' first.")
            return
        if not messagebox.askyesno(
            "Confirm batch download",
            f"Download posters for {len(matches)} folders?\n\n"
            "Only a unique exact title + exact release year match is included.\n"
            "Folders with a different year, ambiguous matches, or no result are excluded."
        ):
            return
        try:
            client = self.get_client()
        except Exception as exc:
            messagebox.showerror("TMDB token required", str(exc))
            return

        def work():
            successes = failures = 0
            report = APP_DIR / "batch_apply_report.csv"
            with report.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=["folder", "year", "tmdb_id", "matched_title", "status", "note"])
                writer.writeheader()
                for index, (item, result) in enumerate(matches, 1):
                    try:
                        # Re-scan immediately before writing; never touch a folder that has become complete.
                        if self.current_status(item)[0] == "COMPLETE":
                            status, note = "SKIPPED", "Folder became complete before apply; no files changed."
                        else:
                            # Re-check strict year immediately before download.
                            release_year = (result.get("release_date") or "")[:4]
                            if release_year != str(item.year):
                                raise RuntimeError("Safety stop: candidate release year differs from folder year.")
                            if not result.get("poster_path"):
                                raise RuntimeError("TMDB candidate has no poster image.")
                            image_bytes = client.download_poster(result["poster_path"])
                            apply_poster_and_icon(item.folder_path, image_bytes=image_bytes)
                            successes += 1
                            status, note = "DONE", "Poster and icon created."
                    except Exception as exc:
                        failures += 1
                        status, note = "ERROR", str(exc)
                    writer.writerow({
                        "folder": item.folder_name,
                        "year": item.year,
                        "tmdb_id": result.get("id"),
                        "matched_title": result.get("title"),
                        "status": status,
                        "note": note,
                    })
                    self.msg_queue.put(("batch_apply_progress", index * 100 / len(matches),
                                        f"Applying {index}/{len(matches)}: {item.folder_name}"))
                    time.sleep(0.15)
            self.msg_queue.put(("batch_apply_done", successes, failures, str(report)))

        self._start_worker(work, f"Preparing {len(matches)} safe exact-year posters…")

    def search_selected(self):
        item = self.selected_item()
        if not item:
            messagebox.showwarning("Select a folder", "Select a movie folder first.")
            return
        if item.year is None:
            messagebox.showwarning("No year", "This is a collection folder without a single release year. Use a local poster.")
            return
        query = self.query_var.get().strip()
        if not query:
            messagebox.showwarning("Missing title", "Enter a search title.")
            return
        try:
            client = self.get_client()
        except Exception as exc:
            messagebox.showerror("TMDB token required", str(exc))
            return

        def work():
            try:
                candidates = client.search_movies(query, item.year)
                self.msg_queue.put(("manual_results", item.folder_name, candidates, ""))
            except Exception as exc:
                self.msg_queue.put(("manual_results", item.folder_name, [], str(exc)))

        self._start_worker(work, f"Searching '{query}' in exact year {item.year}…")

    def search_selected_all_years(self):
        item = self.selected_item()
        if not item:
            messagebox.showwarning("Select a folder", "Select one movie folder first.")
            return
        query = self.query_var.get().strip()
        if not query:
            messagebox.showwarning("Missing title", "Enter a search title.")
            return
        try:
            client = self.get_client()
        except Exception as exc:
            messagebox.showerror("TMDB token required", str(exc))
            return

        def work():
            try:
                candidates = client.search_movies_all_years(query)
                self.msg_queue.put(("manual_results", item.folder_name, candidates, ""))
            except Exception as exc:
                self.msg_queue.put(("manual_results", item.folder_name, [], str(exc)))

        self._start_worker(
            work,
            f"Manual search for '{query}' across all years — check release year before applying…"
        )

    def _show_manual_results(self, item_name, candidates, error):
        if error:
            messagebox.showerror("TMDB search failed", error)
            return
        self.candidate_tree.delete(*self.candidate_tree.get_children())
        self.candidate_by_iid.clear()
        item = self.item_by_name.get(item_name)
        if not item:
            return

        query = self.query_var.get().strip()
        ranked = rank_candidates(query, candidates)
        for _exact, score, _pop, result in ranked:
            iid = str(result["id"])
            self.candidate_by_iid[iid] = result
            title = result.get("title") or ""
            year = (result.get("release_date") or "")[:4] or "?"
            original = result.get("original_title") or ""
            rating = result.get("vote_average")
            self.candidate_tree.insert("", "end", iid=iid, values=(
                title, year, f"{float(rating or 0):.1f}", original
            ))

        if not candidates:
            self._set_details(
                f"No TMDB result was found for '{query}'.\n\n"
                "Try another search title, use Search all years (manual), "
                "import a poster file, or paste a direct poster image URL."
            )
            self.preview_label.configure(image="", text="No TMDB result")
        else:
            self._set_details(
                f"Found {len(candidates)} result(s).\n"
                f"Folder: {item.folder_name}\n"
                f"Expected year: {item.year or 'not specified'}\n\n"
                "Select a candidate to preview it. If its release year differs from the folder, "
                "the program will ask for explicit confirmation before applying it."
            )
            first = self.candidate_tree.get_children()
            if first:
                self.candidate_tree.selection_set(first[0])
                self.on_candidate_select()

    def on_candidate_select(self, _event=None):
        selection = self.candidate_tree.selection()
        if not selection:
            return
        candidate = self.candidate_by_iid.get(selection[0])
        if not candidate:
            return
        item = self.selected_item()
        if not item:
            return

        candidate_year = (candidate.get("release_date") or "")[:4] or "Unknown"
        expected_year = str(item.year) if item.year is not None else "Not specified"
        year_warning = ""
        if item.year is None or candidate_year != expected_year:
            year_warning = (
                f"\n\nYEAR MISMATCH: folder year = {expected_year}; "
                f"TMDB release year = {candidate_year}.\n"
                "This result will NOT be applied unless you explicitly confirm the mismatch."
            )

        overview = candidate.get("overview") or "(No overview)"
        self._set_details(
            f"Title: {candidate.get('title')}\n"
            f"Original title: {candidate.get('original_title')}\n"
            f"Release date: {candidate.get('release_date')}\n"
            f"TMDB ID: {candidate.get('id')}\n"
            f"Rating: {candidate.get('vote_average')}\n"
            f"Votes: {candidate.get('vote_count')}\n"
            f"Popularity: {candidate.get('popularity')}"
            f"{year_warning}\n\n{overview}"
        )

        poster_path = candidate.get("poster_path")
        if not poster_path:
            self.preview_label.configure(image="", text="No poster on TMDB")
            return

        try:
            client = self.get_client()
        except Exception as exc:
            self._set_details(str(exc))
            return

        def work():
            try:
                data = client.download_poster(poster_path)
                self.msg_queue.put(("preview", int(candidate["id"]), data, ""))
            except Exception as exc:
                self.msg_queue.put(("preview", int(candidate["id"]), None, str(exc)))
        self._start_worker(work, "Loading poster preview…")

    def _show_preview(self, candidate_id, image_bytes, error):
        if error or not image_bytes:
            self.preview_label.configure(image="", text="Preview unavailable")
            if error:
                self.status_var.set(error)
            return
        try:
            image = Image.open(io.BytesIO(image_bytes))
            image.thumbnail((180, 260), Image.Resampling.LANCZOS)
            self.preview_image = ImageTk.PhotoImage(image)
            self.preview_label.configure(image=self.preview_image, text="")
        except Exception as exc:
            self.preview_label.configure(image="", text=f"Preview error: {exc}")

    def apply_selected_candidate(self):
        """
        One selected folder:
            apply the currently highlighted exact-year TMDB candidate without a
            second confirmation dialog.
        Multiple selected folders:
            independently search each folder by its own title + exact year,
            then sequentially apply only a unique exact-title/exact-year match.
            The candidate highlighted in the right-hand panel is NOT reused.
        """
        selected_names = list(self.folder_tree.selection())
        if not selected_names:
            messagebox.showwarning("Select folders", "Select one or more movie folders first.")
            return

        # Multi-select means automatic per-folder matching and sequential apply.
        if len(selected_names) > 1:
            self.apply_selected_movies_automatically(selected_names)
            return

        item = self.item_by_name.get(selected_names[0])
        selection = self.candidate_tree.selection()
        if not item or not selection:
            messagebox.showwarning("Select candidate", "Select a movie folder and a TMDB candidate.")
            return

        result = self.candidate_by_iid.get(selection[0])
        if not result:
            return

        result_year = (result.get("release_date") or "")[:4]
        expected_year = str(item.year) if item.year is not None else ""
        if not expected_year or result_year != expected_year:
            if not messagebox.askyesno(
                "Confirm different release year",
                f"Folder: {item.folder_name}\n"
                f"Folder year: {expected_year or 'not specified'}\n"
                f"TMDB title: {result.get('title')}\n"
                f"TMDB release year: {result_year or 'unknown'}\n\n"
                "This result has a different/unknown year. If you confirm, it will be applied "
                "ONLY to this selected folder. It will not be used for other same-named folders.\n\n"
                "Are you sure this is the correct movie?"
            ):
                return
        if not result.get("poster_path"):
            messagebox.showwarning("No poster", "This TMDB result has no poster image.")
            return

        try:
            client = self.get_client()
        except Exception as exc:
            messagebox.showerror("TMDB token required", str(exc))
            return

        def work():
            try:
                # A cross-year result can reach this point only after explicit
                # user confirmation in the UI above.
                data = client.download_poster(result["poster_path"])
                apply_poster_and_icon(item.folder_path, image_bytes=data)
                self.msg_queue.put((
                    "apply_done", item.folder_name, True,
                    f"Poster and icon created for {item.folder_name}."
                ))
            except Exception as exc:
                self.msg_queue.put(("apply_done", item.folder_name, False, str(exc)))

        self._start_worker(work, f"Applying poster to {item.folder_name}…")

    def apply_selected_movies_automatically(self, selected_names):
        """
        Process all selected folders sequentially, with no per-folder confirmation.
        Each folder gets its own TMDB search using its own exact release year.
        Existing poster.jpg files are used to repair icon/desktop.ini without TMDB.
        Only unique exact-title + exact-year TMDB matches are auto-downloaded.
        """
        if self.worker_running:
            return

        selected_items = [
            self.item_by_name[name]
            for name in selected_names
            if name in self.item_by_name
        ]

        targets = []
        skipped = 0
        for item in selected_items:
            if not item.folder_path.is_dir():
                skipped += 1
                continue
            try:
                current_status, _note = self.current_status(item)
            except Exception:
                current_status = "STATUS_CHECK_ERROR"
            if current_status == "COMPLETE":
                skipped += 1
            else:
                targets.append(item)

        if not targets:
            messagebox.showinfo(
                "Nothing to apply",
                "The selected folders are already complete or could not be found."
            )
            return

        # Read Tk variables on the UI thread, not from the worker thread.
        token = self.token_var.get().strip()
        if not token and TOKEN_FILE.exists():
            try:
                token = TOKEN_FILE.read_text(encoding="utf-8-sig").strip()
            except Exception:
                token = ""

        needs_tmdb = any(not (item.folder_path / POSTER_NAME).is_file() for item in targets)
        if needs_tmdb and not token:
            messagebox.showerror(
                "TMDB token required",
                "Some selected folders do not have poster.jpg. Enter and save your TMDB Read Access Token first."
            )
            return

        client = TMDBClient(token) if token else None

        def work():
            successes = manual = failures = skipped_during = 0
            report = APP_DIR / f"selected_apply_report_{time.strftime('%Y%m%d_%H%M%S')}.csv"
            fields = [
                "folder", "year", "query_title", "tmdb_id", "matched_title",
                "release_date", "status", "note"
            ]

            with report.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=fields)
                writer.writeheader()

                for index, item in enumerate(targets, 1):
                    result = None
                    status = ""
                    note = ""

                    try:
                        # Re-check the folder before each write.
                        current_status, _current_note = self.current_status(item)

                        if current_status == "COMPLETE":
                            status = "SKIPPED_COMPLETE"
                            note = "Folder became complete before processing; no files changed."
                            skipped_during += 1

                        elif (item.folder_path / POSTER_NAME).is_file() and self._is_valid_image(item.folder_path / POSTER_NAME):
                            # Valid poster already exists: repair icon/INI from this folder's own JPG.
                            apply_poster_and_icon(item.folder_path, force_icon=True)
                            successes += 1
                            status = "ICON_REPAIRED"
                            note = "Used this folder's existing poster.jpg; no TMDB download was needed."

                        elif item.year is None or item.is_collection:
                            status = "MANUAL_REVIEW_COLLECTION"
                            note = "No single release year for this collection folder; automatic matching was skipped."
                            manual += 1

                        elif client is None:
                            status = "TMDB_TOKEN_MISSING"
                            note = "Poster is missing and no TMDB token is available."
                            manual += 1

                        else:
                            # Search this folder independently; never reuse another folder's candidate.
                            candidates = client.search_movies(item.query_title, item.year)
                            result, match_reason = find_best_exact_match(item.query_title, candidates)

                            if result is None:
                                if candidates:
                                    status = "MANUAL_REVIEW_AMBIGUOUS"
                                    note = match_reason + " No file was changed."
                                else:
                                    status = "NO_EXACT_YEAR_MATCH"
                                    note = (
                                        f"No TMDB result for exact year {item.year}. "
                                        "Other years were deliberately not considered."
                                    )
                                manual += 1

                            else:
                                release_year = (result.get("release_date") or "")[:4]
                                if release_year != str(item.year):
                                    raise RuntimeError(
                                        "Safety stop: TMDB candidate release year differs from folder year."
                                    )
                                if not result.get("poster_path"):
                                    status = "NO_POSTER_ON_TMDB"
                                    note = "Exact title/year match found, but TMDB has no poster image."
                                    manual += 1
                                else:
                                    image_bytes = client.download_poster(result["poster_path"])
                                    apply_poster_and_icon(item.folder_path, image_bytes=image_bytes)
                                    successes += 1
                                    status = "DONE"
                                    note = match_reason + " Own poster and icon created."

                    except Exception as exc:
                        failures += 1
                        status = "ERROR"
                        note = str(exc)

                    writer.writerow({
                        "folder": item.folder_name,
                        "year": item.year if item.year is not None else "",
                        "query_title": item.query_title,
                        "tmdb_id": result.get("id") if result else "",
                        "matched_title": result.get("title") if result else "",
                        "release_date": result.get("release_date") if result else "",
                        "status": status,
                        "note": note,
                    })
                    self.msg_queue.put((
                        "batch_apply_progress",
                        index * 100 / len(targets),
                        f"Applying {index}/{len(targets)}: {item.folder_name} — {status}"
                    ))
                    time.sleep(0.15)

            self.msg_queue.put((
                "selected_batch_done",
                successes,
                manual,
                failures,
                skipped + skipped_during,
                str(report)
            ))

        self._start_worker(
            work,
            f"Automatically applying posters to {len(targets)} selected folders, one by one…"
        )

    def choose_local_poster(self):
        selected = list(self.folder_tree.selection())
        if len(selected) != 1:
            messagebox.showwarning(
                "Select one folder",
                "For manual poster import, select exactly one movie folder."
            )
            return
        item = self.item_by_name.get(selected[0])
        if not item:
            return

        path = filedialog.askopenfilename(
            title=f"Choose poster for {item.folder_name}",
            filetypes=[
                ("Image files", "*.jpg *.jpeg *.png *.webp *.bmp"),
                ("All files", "*.*")
            ]
        )
        if not path:
            return

        if (item.folder_path / POSTER_NAME).is_file():
            if not messagebox.askyesno(
                "Replace existing poster?",
                f"A poster.jpg already exists in:\n{item.folder_name}\n\n"
                "The selected image will replace poster.jpg and poster.ico. Continue?"
            ):
                return

        image_path = Path(path)

        def work():
            try:
                result = apply_poster_and_icon(
                    item.folder_path,
                    local_image_path=image_path,
                )
                self.msg_queue.put((
                    "apply_done", item.folder_name, True,
                    f"Poster and icon verified for {item.folder_name}. "
                    f"JPG {result['poster_bytes']} bytes; ICO {result['icon_bytes']} bytes."
                ))
            except Exception as exc:
                self.msg_queue.put(("apply_done", item.folder_name, False, str(exc)))

        self._start_worker(work, f"Importing local poster for {item.folder_name}…")

    def import_poster_from_url(self):
        selected = list(self.folder_tree.selection())
        if len(selected) != 1:
            messagebox.showwarning(
                "Select one folder",
                "For URL poster import, select exactly one movie folder."
            )
            return
        item = self.item_by_name.get(selected[0])
        if not item:
            return

        url = self.poster_url_var.get().strip()
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            messagebox.showwarning(
                "Invalid image URL",
                "Paste a direct http:// or https:// URL to a poster image."
            )
            return

        if (item.folder_path / POSTER_NAME).is_file():
            if not messagebox.askyesno(
                "Replace existing poster?",
                f"Replace the existing poster for {item.folder_name} with this URL image?"
            ):
                return

        def work():
            try:
                response = requests.get(
                    url,
                    headers={"User-Agent": "Mozilla/5.0 MovieArchiveManager/2.2.0"},
                    timeout=45,
                )
                response.raise_for_status()
                data = response.content
                if not data:
                    raise RuntimeError("The URL returned an empty file.")
                if len(data) > 25 * 1024 * 1024:
                    raise RuntimeError("The image is larger than 25 MB.")
                result = apply_poster_and_icon(item.folder_path, image_bytes=data)
                self.msg_queue.put((
                    "apply_done", item.folder_name, True,
                    f"Poster imported from URL and verified for {item.folder_name}. "
                    f"JPG {result['poster_bytes']} bytes; ICO {result['icon_bytes']} bytes."
                ))
            except Exception as exc:
                self.msg_queue.put(("apply_done", item.folder_name, False, str(exc)))

        self._start_worker(work, f"Downloading poster URL for {item.folder_name}…")

    def build_icon_only(self):
        item = self.selected_item()
        if not item:
            messagebox.showwarning("Select folder", "Select a movie folder first.")
            return
        if not (item.folder_path / POSTER_NAME).is_file():
            messagebox.showwarning("Poster missing", "poster.jpg does not exist in this folder. Choose a local image or find a TMDB poster first.")
            return
        if not messagebox.askyesno("Build icon", f"Create missing icon from existing poster.jpg?\n\n{item.folder_name}"):
            return

        def work():
            try:
                apply_poster_and_icon(item.folder_path, force_icon=True)
                self.msg_queue.put(("apply_done", item.folder_name, True,
                                    f"Icon/configuration repaired for {item.folder_name}."))
            except Exception as exc:
                self.msg_queue.put(("apply_done", item.folder_name, False, str(exc)))
        self._start_worker(work, f"Building icon for {item.folder_name}…")


def main():
    if os.name != "nt":
        print("This tool is designed for Windows 10/11.")
        return
    if sys.version_info < (3, 10):
        print("Python 3.10 or newer is required.")
        return
    root = tk.Tk()
    app = MoviePosterManager(root)
    root.mainloop()


if __name__ == "__main__":
    main()
