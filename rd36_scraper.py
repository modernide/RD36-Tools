"""RD36 Tools - Screenshot, box art & title screen downloader.

Uses the official, free, no-API-key libretro-thumbnails archive:
  https://thumbnails.libretro.com/<System>/<Named_Snaps|Named_Boxarts|Named_Titles>/

Caches directory listings locally in `.rd36_cache/` so batch lookups are fast.
"""

from __future__ import annotations

import difflib
import html
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Tuple

from rd36_log import get_logger

_log = get_logger("scraper")

BASE_URL = "https://thumbnails.libretro.com"
CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".rd36_cache")
CACHE_MAX_AGE = 7 * 24 * 3600  # 7 days

ART_TYPES = {
    "1": ("Named_Snaps", "In-Game Screenshots (Named_Snaps)"),
    "2": ("Named_Boxarts", "Box Art Covers (Named_Boxarts)"),
    "3": ("Named_Titles", "Title Screens (Named_Titles)"),
}

# Map RD36 / Batocera rom folder names -> libretro-thumbnails repository folder(s)
SYSTEM_MAP: Dict[str, List[str]] = {
    "nes": ["Nintendo - Nintendo Entertainment System"],
    "famicom": ["Nintendo - Nintendo Entertainment System", "Nintendo - Family Computer Disk System"],
    "fds": ["Nintendo - Family Computer Disk System"],
    "snes": ["Nintendo - Super Nintendo Entertainment System"],
    "sfc": ["Nintendo - Super Nintendo Entertainment System"],
    "snes-msu1": ["Nintendo - Super Nintendo Entertainment System"],
    "sfc-msu1": ["Nintendo - Super Nintendo Entertainment System"],
    "satellaview": ["Nintendo - Satellaview"],
    "sufami": ["Nintendo - Sufami Turbo"],
    "n64": ["Nintendo - Nintendo 64"],
    "n64dd": ["Nintendo - Nintendo 64DD"],
    "gb": ["Nintendo - Game Boy"],
    "gb2players": ["Nintendo - Game Boy"],
    "gbc": ["Nintendo - Game Boy Color"],
    "gbc2players": ["Nintendo - Game Boy Color"],
    "gba": ["Nintendo - Game Boy Advance"],
    "sgb": ["Nintendo - Game Boy"],
    "nds": ["Nintendo - Nintendo DS"],
    "pokemini": ["Nintendo - Pokemon Mini"],
    "virtualboy": ["Nintendo - Virtual Boy"],
    "gameandwatch": ["Handheld Electronic Game"],
    "megadrive": ["Sega - Mega Drive - Genesis"],
    "genesis": ["Sega - Mega Drive - Genesis"],
    "msu-md": ["Sega - Mega Drive - Genesis"],
    "mastersystem": ["Sega - Master System - Mark III"],
    "gamegear": ["Sega - Game Gear"],
    "sega32x": ["Sega - 32X"],
    "megacd": ["Sega - Mega-CD - Sega CD"],
    "sg1000": ["Sega - SG-1000"],
    "sg-1000": ["Sega - SG-1000"],
    "dreamcast": ["Sega - Dreamcast"],
    "psx": ["Sony - PlayStation"],
    "psp": ["Sony - PlayStation Portable"],
    "pspminis": ["Sony - PlayStation Portable"],
    "pcengine": ["NEC - PC Engine - TurboGrafx 16"],
    "pcenginecd": ["NEC - PC Engine CD - TurboGrafx-CD"],
    "supergrafx": ["NEC - PC Engine SuperGrafx"],
    "atari2600": ["Atari - 2600"],
    "atari5200": ["Atari - 5200"],
    "atari7800": ["Atari - 7800"],
    "atari800": ["Atari - 8-bit"],
    "atarilynx": ["Atari - Lynx"],
    "atarist": ["Atari - ST"],
    "colecovision": ["Coleco - ColecoVision"],
    "intellivision": ["Mattel - Intellivision"],
    "channelf": ["Fairchild - Channel F"],
    "neogeo": ["SNK - Neo Geo"],
    "neogeocd": ["SNK - Neo Geo CD"],
    "ngp": ["SNK - Neo Geo Pocket"],
    "ngpc": ["SNK - Neo Geo Pocket Color"],
    "wswan": ["Bandai - WonderSwan"],
    "wswanc": ["Bandai - WonderSwan Color"],
    "cps1": ["FBNeo - Arcade Games", "MAME"],
    "cps2": ["FBNeo - Arcade Games", "MAME"],
    "cps3": ["FBNeo - Arcade Games", "MAME"],
    "fbneo": ["FBNeo - Arcade Games"],
    "mame": ["MAME", "FBNeo - Arcade Games"],
    "mame2003": ["MAME", "FBNeo - Arcade Games"],
    "arcade": ["FBNeo - Arcade Games", "MAME"],
    "atomiswave": ["Atomiswave"],
    "naomi": ["Sega - Naomi"],
    "msx": ["Microsoft - MSX"],
    "msx1": ["Microsoft - MSX"],
    "msx2": ["Microsoft - MSX2"],
    "x68000": ["Sharp - X68000"],
    "scummvm": ["ScummVM"],
    "dos": ["DOS"],
    "tic80": ["TIC-80"],
    "pico8": ["PICO-8"],
    "pico-8": ["PICO-8"],
    "spectravideo": ["Spectravideo - SVI-318 - SVI-328"],
}

_LIBRETRO_BAD_CHARS = re.compile(r'[&*/:<>?\\|"]')
_TAG_RE = re.compile(r"\s*[\(\[][^\)\]]*[\)\]]")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_LINK_RE = re.compile(r'<a\s+href="([^"]+\.png)"', re.IGNORECASE)


def sanitize_libretro_name(name: str) -> str:
    return _LIBRETRO_BAD_CHARS.sub("_", name)


def normalize_title(name: str) -> str:
    stem = os.path.splitext(name)[0]
    # Remove leading numeric prefixes like "001 " or "001 - "
    stem = re.sub(r"^\d{3,4}\s*[-_.]*\s*", "", stem)
    # Strip region/language/dump tags in () or []
    base = _TAG_RE.sub("", stem)
    base = base.lower().replace("&", " and ")
    # Move trailing ", the" (including before subtitle " - " or ": ") -> "the ..."
    m = re.match(r"^([^:-]+?),\s*(the|a|an)(?=\s*[-:]|\s*$)(.*)$", base.strip())
    if m:
        base = f"{m.group(2)} {m.group(1)}{m.group(3)}"
    return _NON_ALNUM_RE.sub(" ", base).strip()


def _http_get(url: str, timeout: int = 25) -> bytes:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "RD36Tools/1.0 (+local retro handheld tool)"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _cache_path(repo_name: str, art_type: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{repo_name}__{art_type}")
    return os.path.join(CACHE_DIR, f"{safe}.json")


def fetch_index(repo_name: str, art_type: str, force_refresh: bool = False) -> List[str]:
    """Fetch list of PNG filenames in a libretro-thumbnails folder (cached)."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    cp = _cache_path(repo_name, art_type)
    if not force_refresh and os.path.isfile(cp):
        age = time.time() - os.path.getmtime(cp)
        if age < CACHE_MAX_AGE:
            try:
                with open(cp, "r", encoding="utf-8") as f:
                    items = json.load(f)
                _log.debug("index cache hit %s/%s (%d files)", repo_name, art_type, len(items))
                return items
            except Exception as exc:
                _log.warning("index cache read failed %s: %s", cp, exc)

    quoted_repo = urllib.parse.quote(repo_name)
    url = f"{BASE_URL}/{quoted_repo}/{art_type}/"
    _log.info("fetching thumbnail index: %s", url)
    raw = _http_get(url, timeout=45).decode("utf-8", errors="replace")
    files: List[str] = []
    for href in _LINK_RE.findall(raw):
        name = urllib.parse.unquote(html.unescape(href))
        if name.startswith("./"):
            name = name[2:]
        if "/" in name:
            name = name.rsplit("/", 1)[-1]
        if name.lower().endswith(".png"):
            files.append(name)
    with open(cp, "w", encoding="utf-8") as f:
        json.dump(files, f, ensure_ascii=False)
    _log.info("fetched thumbnail index %s/%s: %d files", repo_name, art_type, len(files))
    return files


class ThumbnailMatcher:
    """Fast exact + normalized + fuzzy matcher over one or more thumbnail repos."""

    def __init__(
        self,
        system_key: str,
        art_type: str = "Named_Snaps",
        force_refresh: bool = False,
        progress_cb=None,
    ):
        self.system_key = system_key.lower()
        self.art_type = art_type
        self.repos = SYSTEM_MAP.get(self.system_key, [])
        self.entries: List[Tuple[str, str]] = []  # (repo_name, filename)
        self.exact_stem: Dict[str, Tuple[str, str]] = {}
        self.norm_map: Dict[str, List[Tuple[str, str]]] = {}
        self.norm_keys: List[str] = []
        self.errors: List[str] = []
        self._load(force_refresh, progress_cb=progress_cb)

    def _load(self, force_refresh: bool, progress_cb=None) -> None:
        total = max(len(self.repos), 1)
        for idx, repo in enumerate(self.repos, start=1):
            if progress_cb:
                progress_cb(idx - 1, total, repo)
            try:
                files = fetch_index(repo, self.art_type, force_refresh=force_refresh)
            except Exception as exc:
                self.errors.append(f"{repo}: {exc}")
                continue
            for fn in files:
                pair = (repo, fn)
                self.entries.append(pair)
                stem = os.path.splitext(fn)[0].lower()
                self.exact_stem.setdefault(stem, pair)
                nk = normalize_title(fn)
                if nk:
                    self.norm_map.setdefault(nk, []).append(pair)
            if progress_cb:
                progress_cb(idx, total, repo)
        self.norm_keys = list(self.norm_map.keys())

    @property
    def total_available(self) -> int:
        return len(self.entries)

    def _pick_preferred(self, candidates: List[Tuple[str, str]]) -> Tuple[str, str]:
        # Prefer USA, then World, then Europe, then shortest name
        def score(item: Tuple[str, str]) -> Tuple[int, int]:
            fn = item[1].lower()
            if "(usa" in fn:
                r = 0
            elif "(world" in fn:
                r = 1
            elif "(europe" in fn:
                r = 2
            elif "(en" in fn:
                r = 3
            else:
                r = 4
            return (r, len(fn))

        return sorted(candidates, key=score)[0]

    def match(self, rom_filename: str, min_fuzzy: float = 0.78) -> Optional[Tuple[str, str, float, str]]:
        """Return (repo, remote_png_name, score, method) or None."""
        stem = os.path.splitext(rom_filename)[0]
        # 1. Exact stem match (with libretro illegal-char substitution)
        for cand in (stem.lower(), sanitize_libretro_name(stem).lower()):
            if cand in self.exact_stem:
                repo, fn = self.exact_stem[cand]
                return repo, fn, 1.0, "exact"

        # 2. Normalized title match (ignores region tags, punctuation, ', The')
        nk = normalize_title(rom_filename)
        if nk and nk in self.norm_map:
            repo, fn = self._pick_preferred(self.norm_map[nk])
            return repo, fn, 0.98, "title"

        # 3. Fuzzy match on normalized title
        if nk and self.norm_keys:
            hits = difflib.get_close_matches(nk, self.norm_keys, n=1, cutoff=min_fuzzy)
            if hits:
                best_k = hits[0]
                ratio = difflib.SequenceMatcher(None, nk, best_k).ratio()
                repo, fn = self._pick_preferred(self.norm_map[best_k])
                return repo, fn, ratio, "fuzzy"
        return None


def download_thumbnail(repo_name: str, art_type: str, remote_png_name: str, timeout: int = 25) -> bytes:
    url = (
        f"{BASE_URL}/{urllib.parse.quote(repo_name)}/"
        f"{art_type}/{urllib.parse.quote(remote_png_name)}"
    )
    data = _http_get(url, timeout=timeout)
    if not data.startswith(b"\x89PNG"):
        raise ValueError("Downloaded data is not a valid PNG image.")
    return data


def supported_systems() -> List[str]:
    return sorted(SYSTEM_MAP.keys())
