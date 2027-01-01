#!/usr/bin/env python3
"""RD36 Tools - Interactive CLI manager for RD36_V1.2 R36S clone SD cards & images."""

from __future__ import annotations

import argparse
import ctypes
import datetime
import os
import re
import sys
import tempfile
import traceback
from typing import List, Optional, Sequence, Tuple

from rd36_disk import (
    ROM_EXTENSIONS,
    TargetInfo,
    backup_target,
    detect_image_subdir,
    extract_games_slice,
    flash_image_to_device,
    format_bytes,
    get_disk_volumes,
    inject_games_slice,
    inspect_target,
    is_admin,
    list_image_files,
    list_removable_disks,
    load_gamelist,
    open_target,
    read_es_settings,
    remove_gamelist_entry,
    save_gamelist,
    toggle_target_gpt,
    upsert_gamelist_entry,
    write_es_settings,
)
from rd36_fat32 import (
    DirEntry,
    DiskLayout,
    FAT32Volume,
    PartitionTableError,
    parse_disk_layout,
)
from rd36_log import (
    LOG_DIR,
    current_log_path,
    get_logger,
    init_logging,
    log_exception,
)
from rd36_scraper import (
    ART_TYPES,
    SYSTEM_MAP,
    ThumbnailMatcher,
    download_thumbnail,
)

VERSION = "1.4.4"
APP_DIR = os.path.dirname(os.path.abspath(__file__))
_log = get_logger("cli")

# ---------------------------------------------------------------------------
# Console styling & ASCII banner
# ---------------------------------------------------------------------------


def _enable_windows_ansi() -> bool:
    if os.name != "nt":
        return sys.stdout.isatty()
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))
    except Exception:
        return False


USE_COLOR = _enable_windows_ansi()


def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if USE_COLOR else text


def cyan(t: str) -> str: return _c("96", t)
def green(t: str) -> str: return _c("92", t)
def yellow(t: str) -> str: return _c("93", t)
def red(t: str) -> str: return _c("91", t)
def magenta(t: str) -> str: return _c("95", t)
def bold(t: str) -> str: return _c("1", t)
def dim(t: str) -> str: return _c("2", t)


ASCII_BANNER = r"""
  ____  ____  _____ __     _____ ___   ___  _     ____
 |  _ \|  _ \|___ // /_   |_   _/ _ \ / _ \| |   / ___|
 | |_) | | | | |_ \ '_ \    | || | | | | | | |   \___ \
 |  _ <| |_| |___) | (_) |  | || |_| | |_| | |___ ___) |
 |_| \_\____/|____/ \___/   |_| \___/ \___/|_____|____/
"""


def clear_screen() -> None:
    if sys.stdout.isatty():
        os.system("cls" if os.name == "nt" else "clear")


def print_banner(target: Optional[TargetInfo] = None, status_line: str = "") -> None:
    print(cyan(ASCII_BANNER.rstrip("\n")))
    print(dim(f"  RD36_V1.2 R36S Clone Manager  •  v{VERSION}  •  TFGPT001 / FAT32"))
    print(dim("  " + "─" * 62))
    if target is not None:
        tag = yellow("SD CARD") if target.is_device else cyan("IMAGE")
        print(f"  Active Target : [{tag}] {bold(target.label)} ({format_bytes(target.size)})")
        if status_line:
            print(f"  Status        : {status_line}")
        if target.is_device and not is_admin():
            print(f"  {red('Note: Not running as Administrator (SD card access is read-only).')}")
    else:
        print(f"  Active Target : {yellow('None selected')}")
    print(dim("  " + "─" * 62))


def pause(msg: str = "Press Enter to continue...") -> None:
    try:
        input(dim(f"\n{msg}"))
    except (EOFError, KeyboardInterrupt):
        print()


def prompt(text: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        ans = input(f"{bold(text)}{suffix}: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return ""
    return ans if ans else default


def confirm(text: str, default: bool = False) -> bool:
    hint = "Y/n" if default else "y/N"
    ans = prompt(f"{text} ({hint})").lower()
    if not ans:
        return default
    return ans in ("y", "yes")


_SPINNER_FRAMES = ("|", "/", "-", "\\")
_spinner_idx = 0


def _write_progress_line(line: str, done: bool = False) -> None:
    clear_tail = "\033[K" if USE_COLOR else "   "
    sys.stdout.write(f"\r  {line}{clear_tail}")
    sys.stdout.flush()
    if done:
        print()


def render_progress(label: str, done: int, total: int, speed: float = 0.0, suffix: str = "") -> None:
    width = 26
    ratio = min(1.0, done / total) if total > 0 else 1.0
    filled = int(width * ratio)
    bar = "█" * filled + "░" * (width - filled)
    pct = ratio * 100.0
    extra = ""
    if speed > 0:
        eta = (total - done) / speed if total > done else 0
        extra = f"  {speed / (1024 * 1024):5.1f} MB/s  ETA {int(eta)}s"
    if suffix:
        extra += f"  {suffix}"
    _write_progress_line(
        f"{label}: [{cyan(bar)}] {pct:5.1f}% ({format_bytes(done)}/{format_bytes(total)}){extra}",
        done=(done >= total),
    )


def render_count_progress(label: str, done: int, total: int, suffix: str = "") -> None:
    width = 26
    ratio = min(1.0, done / total) if total > 0 else 1.0
    filled = int(width * ratio)
    bar = "█" * filled + "░" * (width - filled)
    pct = ratio * 100.0
    extra = f"  {suffix}" if suffix else ""
    _write_progress_line(
        f"{label}: [{cyan(bar)}] {pct:5.1f}% ({done:,}/{total:,}){extra}",
        done=(done >= total),
    )


def render_activity(label: str, detail: str = "", done: bool = False) -> None:
    global _spinner_idx
    if done:
        _write_progress_line(f"{label}: {detail}", done=True)
        return
    frame = _SPINNER_FRAMES[_spinner_idx % len(_SPINNER_FRAMES)]
    _spinner_idx += 1
    _write_progress_line(f"[{cyan(frame)}] {label}: {detail}", done=False)


def parse_selection(spec: str, count: int) -> List[int]:
    """Parse selection like '1,3,5-8' or 'a' / 'all' into sorted 0-based indices."""
    s = spec.strip().lower()
    if not s or s in ("q", "cancel", "back", "n", "none"):
        return []
    if s in ("a", "all", "*"):
        return list(range(count))
    chosen: set[int] = set()
    for part in s.replace(" ", "").split(","):
        if not part:
            continue
        if "-" in part:
            bits = part.split("-", 1)
            if bits[0].isdigit() and bits[1].isdigit():
                lo, hi = int(bits[0]), int(bits[1])
                if lo > hi:
                    lo, hi = hi, lo
                for i in range(max(1, lo), min(count, hi) + 1):
                    chosen.add(i - 1)
        elif part.isdigit():
            idx = int(part)
            if 1 <= idx <= count:
                chosen.add(idx - 1)
    return sorted(chosen)


def _select_from_paginated_list(
    items: Sequence[str],
    title: str,
    page_size: int = 25,
    allow_multi: bool = True,
) -> List[int]:
    """Interactive paginated selector with search filter ('/term')."""
    if not items:
        print(yellow("  (No items found.)"))
        return []
    filtered: List[int] = list(range(len(items)))
    query = ""
    page = 0

    while True:
        total_pages = max(1, (len(filtered) + page_size - 1) // page_size)
        page = max(0, min(page, total_pages - 1))
        start = page * page_size
        end = min(len(filtered), start + page_size)

        print(f"\n  {bold(title)}  ({len(filtered)} items" + (f", filter={cyan(query)}" if query else "") + f") — Page {page + 1}/{total_pages}")
        for pos, orig_idx in enumerate(filtered[start:end], start=start + 1):
            print(f"    {cyan(f'{pos:4d}')}. {items[orig_idx]}")

        cmds = ["numbers (e.g. 1,3,5-8)" if allow_multi else "number"]
        if allow_multi:
            cmds.append("'a'=all")
        if total_pages > 1:
            cmds.append("'n'=next, 'p'=prev")
        cmds.append("'/text'=filter, 'c'=clear, 'q'=cancel")
        ans = prompt("Select [" + ", ".join(cmds) + "]")
        low = ans.lower()
        if not ans or low in ("q", "quit", "cancel", "back"):
            return []
        if low == "n" and page + 1 < total_pages:
            page += 1
            continue
        if low == "p" and page > 0:
            page -= 1
            continue
        if low == "c":
            query = ""
            filtered = list(range(len(items)))
            page = 0
            continue
        if ans.startswith("/"):
            query = ans[1:].strip()
            ql = query.lower()
            filtered = [i for i, txt in enumerate(items) if ql in txt.lower()] if ql else list(range(len(items)))
            page = 0
            continue
        if allow_multi and low in ("a", "all", "*"):
            return list(filtered)
        picked_rel = parse_selection(ans, len(filtered))
        if picked_rel:
            if not allow_multi:
                return [filtered[picked_rel[0]]]
            return [filtered[r] for r in picked_rel]
        print(yellow("  Invalid selection. Try again."))


# ---------------------------------------------------------------------------
# Target & helper actions
# ---------------------------------------------------------------------------


def open_games_vol(target: TargetInfo, writable: bool = False):
    fh = open_target(target, writable=writable)
    try:
        layout = parse_disk_layout(fh, total_size=target.size)
        gp = layout.get_partition("GAMES")
        if gp is None:
            raise PartitionTableError("No GAMES partition found in target.")
        vol = FAT32Volume(fh, gp.offset, gp.size, writable=writable)
        return fh, layout, vol
    except Exception:
        fh.close()
        raise


def get_target_status(target: TargetInfo) -> str:
    try:
        layout, space = inspect_target(target)
        sig = layout.primary_gpt_sig.decode("ascii", errors="replace")
        sig_col = green(sig) if layout.is_rd36 else yellow(sig)
        if space:
            total, used, free = space
            return f"GPT={sig_col}  •  GAMES: {format_bytes(used)} used / {green(format_bytes(free) + ' free')} ({format_bytes(total)} total)"
        return f"GPT={sig_col}  •  {yellow('No GAMES partition')}"
    except Exception as exc:
        return red(f"Unreadable: {exc}")


def _print_no_disks_help() -> None:
    print(yellow("\n  (No removable USB/SD/MMC disks detected.)"))
    if not is_admin() and os.name == "nt":
        print(yellow("  Tip: Try closing and right-clicking rd36_tools.bat -> 'Run as administrator'."))
    print(dim("  Tip: Press 's' to show ALL non-OS disks (for card readers that report as fixed/SCSI),"))
    print(dim("       or 'r' to rescan after replugging the reader."))
    print(dim("       If Windows Disk Management itself doesn't show the SD card size, check Device Manager / driver."))
    lp = current_log_path()
    if lp:
        print(dim(f"       Disk detection details logged to: logs\\{os.path.basename(lp)}"))


def action_select_target(current: Optional[TargetInfo]) -> Optional[TargetInfo]:
    show_all = False
    while True:
        clear_screen()
        print_banner(current)
        print(f"\n  {bold('SELECT TARGET IMAGE OR SD CARD')}\n")

        imgs = list_image_files(APP_DIR)
        disks = list_removable_disks(include_all_non_os=show_all)
        options: List[TargetInfo] = []

        if imgs:
            print(f"  {cyan('Image files in workspace:')}")
            for im in imgs:
                options.append(im)
                print(f"    {len(options):2d}. [IMG] {im.label}  ({format_bytes(im.size)})")
        else:
            print(dim("  (No .img/.dd/.bin files found in workspace folder.)"))

        if disks:
            heading = "ALL non-OS disks (OS/boot excluded!):" if show_all else "Removable USB / SD / MMC disks:"
            print(f"\n  {yellow(heading)}")
            for dk in disks:
                options.append(dk)
                print(f"    {len(options):2d}. [DEV] {dk.label}  ({format_bytes(dk.size)})")
        else:
            _print_no_disks_help()

        print(f"\n    {len(options) + 1:2d}. Enter custom .img file path...")
        print("     r. Rescan disks")
        if not show_all:
            print("     s. Show ALL non-OS disks (if reader reports as fixed/SCSI/RAID)")
        print("     0. Cancel")

        choice = prompt("Choose target").lower()
        if not choice or choice == "0":
            return current
        if choice == "r":
            continue
        if choice == "s":
            show_all = True
            continue
        if choice.isdigit():
            idx = int(choice)
            if 1 <= idx <= len(options):
                picked = options[idx - 1]
                print(f"\n  Selected: {bold(picked.label)}")
                if picked.is_device:
                    print(f"  {yellow('Warning: Editing a live SD card writes directly to disk sectors.')}")
                    print(f"  {dim('Consider creating a backup .img first (Menu -> Backup / Restore).')}")
                pause()
                return picked
            if idx == len(options) + 1:
                custom = prompt("Full path to .img file").strip('"')
                if custom and os.path.isfile(custom):
                    return TargetInfo(
                        path=os.path.abspath(custom),
                        is_device=False,
                        label=os.path.basename(custom),
                        size=os.path.getsize(custom),
                        bus_type="Image",
                    )
                print(red("  File not found."))
                pause()
        return current


def _list_systems(vol: FAT32Volume) -> List[Tuple[str, DirEntry]]:
    roms_ent = vol.resolve("roms")
    if roms_ent is None or not roms_ent.is_dir:
        return []
    dirs = [e for e in vol.list_dir(roms_ent.first_cluster) if e.is_dir]
    dirs.sort(key=lambda e: e.name.lower())
    return [(d.name, d) for d in dirs]


def _pick_system(vol: FAT32Volume, prompt_title: str = "Select System", only_non_empty: bool = False) -> Optional[str]:
    systems = _list_systems(vol)
    if not systems:
        print(red("  No roms/ folder found on GAMES partition."))
        return None
    rows: List[Tuple[str, int, int, bool]] = []
    for idx, (name, d_ent) in enumerate(systems, start=1):
        render_count_progress("Scanning systems", idx, len(systems), suffix=name[:18])
        items = vol.list_dir(d_ent.first_cluster)
        rom_files = [
            f for f in items
            if not f.is_dir and os.path.splitext(f.name)[1].lower() in ROM_EXTENSIONS
        ]
        has_gl = any(not f.is_dir and f.name.lower() == "gamelist.xml" for f in items)
        total_sz = sum(f.size for f in rom_files)
        if only_non_empty and not rom_files:
            continue
        rows.append((name, len(rom_files), total_sz, has_gl))

    labels = [
        f"{name:16s}  {cnt:4d} ROMs  {format_bytes(sz):>10s}  {'[xml]' if gl else ''}"
        for name, cnt, sz, gl in rows
    ]
    picked = _select_from_paginated_list(labels, prompt_title, page_size=24, allow_multi=False)
    if not picked:
        return None
    return rows[picked[0]][0]


def _rom_files_in_dir(vol: FAT32Volume, dir_path: str) -> List[Tuple[str, DirEntry]]:
    ent = vol.resolve(dir_path)
    if ent is None or not ent.is_dir:
        return []
    out: List[Tuple[str, DirEntry]] = []
    for ch in vol.list_dir(ent.first_cluster):
        if not ch.is_dir and os.path.splitext(ch.name)[1].lower() in ROM_EXTENSIONS:
            out.append((ch.name, ch))
    out.sort(key=lambda x: x[0].lower())
    return out


# ---------------------------------------------------------------------------
# Menu 2: Browse systems & storage
# ---------------------------------------------------------------------------


def action_browse_systems(target: TargetInfo) -> None:
    clear_screen()
    print_banner(target)
    print(f"\n  {bold('SYSTEMS & STORAGE OVERVIEW')}\n")
    fh, layout, vol = open_games_vol(target, writable=False)
    try:
        total, used, free = vol.space_info()
        print(f"  GAMES partition: {format_bytes(used)} used  |  {green(format_bytes(free) + ' free')}  |  {format_bytes(total)} total\n")
        show_empty = confirm("Include empty system folders?", default=False)
        systems = _list_systems(vol)
        table_rows: List[Tuple[str, int, int, str, bool]] = []
        for idx, (name, d_ent) in enumerate(systems, start=1):
            render_count_progress("Scanning systems", idx, len(systems), suffix=name[:18])
            items = vol.list_dir(d_ent.first_cluster)
            roms = [f for f in items if not f.is_dir and os.path.splitext(f.name)[1].lower() in ROM_EXTENSIONS]
            has_gl = any(not f.is_dir and f.name.lower() == "gamelist.xml" for f in items)
            subdirs = [d.name for d in items if d.is_dir]
            if not show_empty and not roms and not any(s in ("gab", "gbd", "gcb") for s in subdirs):
                continue
            sz = sum(f.size for f in roms)
            img_dir = next((s for s in subdirs if s.lower() in ("downloaded_images", "images", "image", "snap", "media")), "-")
            table_rows.append((name, len(roms), sz, img_dir, has_gl))
        print(f"\n  {'System':18s} {'ROMs':>6s} {'ROM Size':>11s} {'Img Dir':>18s} {'gamelist':>9s}")
        print("  " + "─" * 68)
        for name, cnt, sz, img_dir, has_gl in table_rows:
            print(f"  {cyan(f'{name:18s}')} {cnt:6d} {format_bytes(sz):>11s} {img_dir:>18s} {'yes' if has_gl else '-':>9s}")
        pop_count = len(table_rows)
        print(f"\n  Shown {pop_count} / {len(systems)} system folders.")
        print(dim("  (Counts top-level ROM files; some stock clones nest extra ROMs in subdirs like gba/gab.)"))
    finally:
        fh.close()
    pause()


# ---------------------------------------------------------------------------
# Menu 3: Add ROMs from PC
# ---------------------------------------------------------------------------


def _browse_local_folder(start_dir: str) -> Optional[str]:
    """Let user enter a PC folder path (with native Windows folder picker fallback)."""
    print(f"\n  Enter PC folder containing ROM files (or {cyan('browse')} for folder dialog, blank to cancel).")
    ans = prompt("PC folder path", default="").strip('"')
    if not ans:
        return None
    if ans.lower() == "browse":
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            folder = filedialog.askdirectory(initialdir=start_dir, title="Select ROMs folder on PC")
            root.destroy()
            return folder if folder else None
        except Exception as exc:
            print(yellow(f"  Could not open folder dialog ({exc}). Please type the path."))
            ans = prompt("PC folder path").strip('"')
    if not ans or not os.path.isdir(ans):
        print(red(f"  Folder does not exist: {ans}"))
        return None
    return ans


def action_add_roms(target: TargetInfo) -> None:
    clear_screen()
    print_banner(target)
    print(f"\n  {bold('ADD ROMS FROM PC')}\n")

    fh, layout, vol = open_games_vol(target, writable=False)
    try:
        system = _pick_system(vol, "Choose destination console/system")
        if not system:
            return
        total, used, free = vol.space_info()
    finally:
        fh.close()

    print(f"\n  Target system: {cyan('roms/' + system)}  ({green(format_bytes(free) + ' free')})")
    pc_dir = _browse_local_folder(os.path.expanduser("~"))
    if not pc_dir:
        pause()
        return

    only_rom_ext = confirm("Filter to known ROM/archive extensions only?", default=True)
    found: List[Tuple[str, str, int]] = []
    for entry in sorted(os.listdir(pc_dir), key=lambda s: s.lower()):
        fp = os.path.join(pc_dir, entry)
        if not os.path.isfile(fp):
            continue
        ext = os.path.splitext(entry)[1].lower()
        if only_rom_ext and ext not in ROM_EXTENSIONS:
            continue
        found.append((entry, fp, os.path.getsize(fp)))

    if not found:
        print(yellow("  No matching files found in that folder."))
        pause()
        return

    labels = [f"{fn}  ({format_bytes(sz)})" for fn, _, sz in found]
    picked = _select_from_paginated_list(labels, f"ROMs in {pc_dir}", page_size=25, allow_multi=True)
    if not picked:
        return

    selected = [found[i] for i in picked]
    total_need = sum(sz for _, _, sz in selected)
    print(f"\n  Selected {bold(str(len(selected)))} file(s), total size: {bold(format_bytes(total_need))}")
    if total_need > free:
        print(red(f"  ERROR: Not enough free space! Need {format_bytes(total_need)}, only {format_bytes(free)} free."))
        pause()
        return

    dl_art = False
    art_type = "Named_Snaps"
    if system.lower() in SYSTEM_MAP:
        dl_art = confirm("Also download screenshots/box art for added games?", default=True)
        if dl_art:
            print("    1. In-Game Screenshots (Named_Snaps)")
            print("    2. Box Art Covers (Named_Boxarts)")
            print("    3. Title Screens (Named_Titles)")
            at = prompt("Art type", default="1")
            art_type = ART_TYPES.get(at, ART_TYPES["1"])[0]

    if not confirm(f"Write {len(selected)} ROM(s) to {target.label} -> roms/{system}/?", default=True):
        return

    matcher = None
    if dl_art:
        print()
        matcher = ThumbnailMatcher(
            system,
            art_type=art_type,
            progress_cb=lambda i, t, r: render_count_progress("Art index", i, t, suffix=r[:26]),
        )
        if matcher.errors:
            for err in matcher.errors:
                print(yellow(f"  [art] {err}"))
        print(dim(f"  Indexed {matcher.total_available:,} artwork files."))

    fh, layout, vol = open_games_vol(target, writable=True)
    try:
        tree, gmap = load_gamelist(vol, system)
        img_subdir = detect_image_subdir(vol, system)
        added = 0
        art_ok = 0
        bytes_done = 0
        for fidx, (fn, lp, sz) in enumerate(selected, start=1):
            dest = f"roms/{system}/{fn}"
            print(f"\n  [{fidx}/{len(selected)}] {cyan(fn)} ({format_bytes(sz)})")
            vol.write_local_file(
                lp,
                dest,
                overwrite=True,
                progress_cb=lambda w, t, b=bytes_done: render_progress(
                    "Writing",
                    w,
                    max(t, 1),
                    suffix=f"overall {(b + w) / max(total_need, 1):.0%}",
                ),
            )
            if sz == 0:
                render_progress("Writing", 1, 1, suffix=f"overall {bytes_done / max(total_need, 1):.0%}")
            bytes_done += sz
            rel_img = None
            if matcher and matcher.total_available > 0:
                hit = matcher.match(fn)
                if hit:
                    repo, remote_png, score, method = hit
                    try:
                        png = download_thumbnail(repo, art_type, remote_png)
                        local_png_name = os.path.splitext(fn)[0] + ".png"
                        img_fat_path = f"roms/{system}/{img_subdir}/{local_png_name}"
                        vol.write_file(img_fat_path, png, overwrite=True)
                        rel_img = f"./{img_subdir}/{local_png_name}"
                        art_ok += 1
                        print(f"    {green('✓ Art downloaded')} ({method}, {score:.0%}): {remote_png}")
                    except Exception as exc:
                        print(f"    {yellow('! Art download failed:')} {exc}")
                else:
                    print(f"    {dim('  No matching art found.')}")
            upsert_gamelist_entry(tree, gmap, f"./{fn}", rel_image_path=rel_img)
            added += 1

        save_gamelist(vol, system, tree)
        _, _, free_after = vol.space_info()
        print(f"\n  {green(f'Done! Added {added} ROM(s)')}" + (f", {art_ok} image(s)." if dl_art else "."))
        print(f"  Remaining free space on GAMES: {green(format_bytes(free_after))}")
    finally:
        fh.close()
    pause()


# ---------------------------------------------------------------------------
# Menu 4: Remove ROMs
# ---------------------------------------------------------------------------

SAVE_EXTENSIONS = {
    ".srm", ".sav", ".state", ".state0", ".state1", ".state2", ".state3",
    ".state4", ".state5", ".state6", ".state7", ".state8", ".state9",
    ".nv", ".fs", ".mcr", ".mem", ".hi",
}

KEEP_SYSTEM_INFO_FILES = {"readme.txt", "lisez-moi.txt", "_info.txt", "info.txt"}


def action_remove_roms(target: TargetInfo) -> None:
    clear_screen()
    print_banner(target)
    print(f"\n  {bold('REMOVE ROMS')}\n")
    print("    1. Remove selected ROMs from a system")
    print(f"    2. {red('Remove ALL ROMs (wipe all games & start from scratch)')}")
    print("    0. Back")
    mode = prompt("Choose option")
    if mode == "2":
        action_wipe_all_roms(target)
        return
    if mode != "1":
        return

    fh, layout, vol = open_games_vol(target, writable=False)
    try:
        system = _pick_system(vol, "Select system to remove ROMs from", only_non_empty=False)
        if not system:
            return
        sys_ent = vol.resolve(f"roms/{system}")
        sub_choice = f"roms/{system}"
        if sys_ent:
            subdirs = [e.name for e in vol.list_dir(sys_ent.first_cluster) if e.is_dir and e.name.lower() not in ("downloaded_images", "images", "image", "snap", "media", "downloaded_videos")]
            if subdirs:
                print(f"\n  Folder options inside {cyan('roms/' + system)}:")
                print(f"    1. (Top-level) roms/{system}")
                for i, sd in enumerate(subdirs, start=2):
                    print(f"    {i}. roms/{system}/{sd}")
                pick = prompt("Choose folder", default="1")
                if pick.isdigit() and 2 <= int(pick) <= len(subdirs) + 1:
                    sub_choice = f"roms/{system}/{subdirs[int(pick) - 2]}"
        roms = _rom_files_in_dir(vol, sub_choice)
        if not roms:
            print(yellow(f"  No ROM files found in {sub_choice}."))
            pause()
            return
        labels = [f"{fn}  ({format_bytes(ent.size)})" for fn, ent in roms]
    finally:
        fh.close()

    picked = _select_from_paginated_list(labels, f"ROMs in {sub_choice}", page_size=25, allow_multi=True)
    if not picked:
        return

    selected = [roms[i] for i in picked]
    freed_est = sum(ent.size for _, ent in selected)
    print(f"\n  Will delete {red(str(len(selected)))} ROM(s) (~{format_bytes(freed_est)}).")
    del_art = confirm("Also delete matching screenshot/box art PNG if found?", default=True)
    if not confirm("Confirm permanent deletion?", default=False):
        return

    fh, layout, vol = open_games_vol(target, writable=True)
    try:
        tree, gmap = load_gamelist(vol, system)
        gl_changed = False
        rel_prefix = "" if sub_choice == f"roms/{system}" else sub_choice[len(f"roms/{system}/"):] + "/"
        sub_ent = vol.resolve(sub_choice)
        if sub_ent is None or not sub_ent.is_dir:
            print(red(f"  Folder not found: {sub_choice}"))
            pause()
            return
        total_steps = 3 + (1 if del_art else 0)
        render_count_progress("Removing", 1, total_steps, suffix=f"deleting {len(selected)} ROM(s)")
        rom_names_lower = {fn.lower() for fn, _ in selected}
        deleted, _ = vol.delete_many_in_dir(sub_ent.first_cluster, rom_names_lower, flush=False)
        for fn, _ in selected:
            rel_rom = f"./{rel_prefix}{fn}"
            if remove_gamelist_entry(tree, gmap, rel_rom):
                gl_changed = True
        step = 2
        art_deleted = 0
        if del_art:
            render_count_progress("Removing", step, total_steps, suffix="deleting matching art")
            stems = {os.path.splitext(fn)[0].lower() for fn, _ in selected}
            for img_dir in ("downloaded_images", "images", "image", "snap"):
                i_ent = vol.resolve(f"roms/{system}/{img_dir}")
                if i_ent and i_ent.is_dir:
                    art_names = set()
                    for st in stems:
                        art_names.add(f"{st}.png")
                        art_names.add(f"{st}-image.png")
                    n_art, _ = vol.delete_many_in_dir(i_ent.first_cluster, art_names, flush=False)
                    art_deleted += n_art
            step += 1
        render_count_progress("Removing", step, total_steps, suffix="updating gamelist.xml")
        if gl_changed:
            save_gamelist(vol, system, tree)
        else:
            vol.flush()
        render_count_progress("Removing", total_steps, total_steps, suffix="done")
        _, _, free_after = vol.space_info()
        print(f"\n  {green(f'Deleted {deleted} ROM(s) and {art_deleted} image(s).')}")
        print(f"  Free space on GAMES: {green(format_bytes(free_after))}")
    finally:
        fh.close()
    pause()


def action_wipe_all_roms(target: TargetInfo) -> None:
    clear_screen()
    print_banner(target)
    print(f"\n  {red(bold('⚠  REMOVE ALL ROMS — START FROM SCRATCH  ⚠'))}\n")
    print(dim("  Scanning GAMES/roms/ across all systems..."))

    fh, _, vol = open_games_vol(target, writable=False)
    try:
        systems = _list_systems(vol)
        if not systems:
            print(red("  No roms/ folder found on GAMES partition."))
            pause()
            return
        total_files = 0
        total_bytes = 0
        save_files = 0
        info_files = 0
        non_empty_systems = 0
        for s_idx, (name, d_ent) in enumerate(systems, start=1):
            render_count_progress("Scanning roms", s_idx, len(systems), suffix=f"{name[:14]} ({total_files:,} files)")
            sys_files = 0
            for _, _, files in vol.walk(f"roms/{name}"):
                for f in files:
                    total_files += 1
                    total_bytes += f.size
                    sys_files += 1
                    ln = f.name.lower()
                    if ln in KEEP_SYSTEM_INFO_FILES:
                        info_files += 1
                    elif os.path.splitext(ln)[1] in SAVE_EXTENSIONS:
                        save_files += 1
            if sys_files > 0:
                non_empty_systems += 1
        _, used_before, free_before = vol.space_info()
    finally:
        fh.close()

    print(f"\n  Target          : {bold(target.label)}")
    print(f"  System folders  : {len(systems)} total ({non_empty_systems} currently have files)")
    print(f"  Files in roms/  : {red(f'{total_files:,}')} ({bold(format_bytes(total_bytes))})")
    print(f"  Help/info files : {info_files} (readme.txt / _info.txt — kept)")
    print(f"  Save files      : {save_files} (.srm / .sav / .state / .nv / etc.)")
    print(f"\n  {green('KEPT untouched:')} all roms/<system>/ folders, GAMES/themes/, GAMES/screenshots/, and OS.")
    print(f"  {yellow('Make sure you have a separate backup .img before doing this!')}\n")

    if total_files == 0:
        print(yellow("  roms/ is already empty."))
        pause()
        return

    keep_saves = confirm("Keep existing save files (.srm, .sav, .state, .nv, etc.)?", default=False)
    keep_exts = SAVE_EXTENSIONS if keep_saves else set()

    expected = "WIPE ALL ROMS"
    print(f"\n  {red(bold('FINAL CONFIRMATION'))}")
    print(f"  This will permanently delete ALL games, artwork, and gamelists inside {bold('GAMES/roms/')}"
          + (" (keeping save files)." if keep_saves else " (including save files)."))
    typed = prompt(f"Type exactly '{expected}' to proceed (anything else cancels)")
    if typed != expected:
        print(yellow("\n  Cancelled. Nothing was deleted."))
        pause()
        return

    fh, _, vol = open_games_vol(target, writable=True)
    try:
        systems = _list_systems(vol)
        deleted_total = 0
        bytes_total = 0
        print()
        for idx, (name, d_ent) in enumerate(systems, start=1):
            render_count_progress("Wiping roms", idx, len(systems), suffix=f"{name[:14]} ({deleted_total:,} deleted)")
            nf, nb = vol.clear_dir_fast(
                d_ent.first_cluster,
                keep_file_names=KEEP_SYSTEM_INFO_FILES,
                keep_file_exts=keep_exts,
            )
            if nf > 0:
                deleted_total += nf
                bytes_total += nb
        _, used_after, free_after = vol.space_info()
    finally:
        fh.close()

    print(f"\n  {green(bold('Wipe complete!'))}")
    print(f"  Deleted   : {deleted_total:,} file(s) ({format_bytes(bytes_total)})")
    print(f"  Free now  : {green(format_bytes(free_after))} (was {format_bytes(free_before)})")
    print(dim("  All system folders (roms/<system>/) are intact and ready for fresh ROMs."))
    pause()


# ---------------------------------------------------------------------------
# Menu 5: Screenshots & Box Art Downloader
# ---------------------------------------------------------------------------


def action_screenshots(target: TargetInfo) -> None:
    clear_screen()
    print_banner(target)
    print(f"\n  {bold('SCREENSHOTS & BOX ART MANAGER')}\n")
    print("    1. Download missing game screenshots / box art for a system")
    print("    2. Download artwork for selected games in a system")
    print("    3. Browse / export / delete files in GAMES/screenshots")
    print("    0. Back")
    ch = prompt("Choose option")
    if ch in ("", "0"):
        return

    if ch == "3":
        _manage_user_screenshots(target)
        return

    if ch not in ("1", "2"):
        return

    print("\n  Select artwork type (from thumbnails.libretro.com, free & no API key):")
    for k, (_, desc) in ART_TYPES.items():
        print(f"    {k}. {desc}")
    at_key = prompt("Type", default="1")
    art_type, art_label = ART_TYPES.get(at_key, ART_TYPES["1"])

    fh, layout, vol = open_games_vol(target, writable=False)
    try:
        system = _pick_system(vol, "Select system", only_non_empty=True)
        if not system:
            return
        if system.lower() not in SYSTEM_MAP:
            print(yellow(f"  System '{system}' has no libretro-thumbnails mapping."))
            pause()
            return
        roms = _rom_files_in_dir(vol, f"roms/{system}")
        img_subdir = detect_image_subdir(vol, system)
        existing_imgs: set[str] = set()
        img_ent = vol.resolve(f"roms/{system}/{img_subdir}")
        if img_ent and img_ent.is_dir:
            existing_imgs = {e.name.lower() for e in vol.list_dir(img_ent.first_cluster) if not e.is_dir}
    finally:
        fh.close()

    if ch == "1":
        todo = [
            (fn, ent) for fn, ent in roms
            if (os.path.splitext(fn)[0].lower() + ".png") not in existing_imgs
            and (os.path.splitext(fn)[0].lower() + "-image.png") not in existing_imgs
        ]
        print(f"\n  Found {bold(str(len(todo)))} / {len(roms)} ROMs missing art in {cyan(f'roms/{system}/{img_subdir}')}.")
        if not todo:
            print(green("  Everything already has artwork!"))
            pause()
            return
        lim = prompt("Max games to fetch (0 = all)", default=str(min(len(todo), 50)))
        if lim.isdigit() and int(lim) > 0:
            todo = todo[: int(lim)]
    else:
        labels = [
            f"{fn}  " + (green("[has img]") if (os.path.splitext(fn)[0].lower() + ".png") in existing_imgs else dim("[missing]"))
            for fn, _ in roms
        ]
        picked = _select_from_paginated_list(labels, f"Pick games in {system}", page_size=25, allow_multi=True)
        if not picked:
            return
        todo = [roms[i] for i in picked]

    force_refresh = confirm("Refresh cached thumbnail index from server?", default=False)
    print()
    matcher = ThumbnailMatcher(
        system,
        art_type=art_type,
        force_refresh=force_refresh,
        progress_cb=lambda i, t, r: render_count_progress("Art index", i, t, suffix=r[:26]),
    )
    for err in matcher.errors:
        print(yellow(f"  Warning: {err}"))
    if matcher.total_available == 0:
        print(red("  Could not retrieve thumbnail index (check internet connection)."))
        pause()
        return
    print(green(f"  Indexed {matcher.total_available:,} images."))

    fh, layout, vol = open_games_vol(target, writable=True)
    try:
        tree, gmap = load_gamelist(vol, system)
        ok = 0
        missed = 0
        misses: List[str] = []
        for idx, (fn, _) in enumerate(todo, start=1):
            hit = matcher.match(fn)
            if not hit:
                missed += 1
                misses.append(fn)
                render_count_progress("Downloading", idx, len(todo), suffix=f"ok={ok} miss={missed}")
                continue
            repo, remote_png, score, method = hit
            try:
                png = download_thumbnail(repo, art_type, remote_png)
                local_png = os.path.splitext(fn)[0] + ".png"
                vol.write_file(f"roms/{system}/{img_subdir}/{local_png}", png, overwrite=True)
                upsert_gamelist_entry(tree, gmap, f"./{fn}", rel_image_path=f"./{img_subdir}/{local_png}")
                ok += 1
            except Exception:
                missed += 1
                misses.append(fn)
            render_count_progress("Downloading", idx, len(todo), suffix=f"ok={ok} miss={missed}")
        if ok > 0:
            render_activity("Saving", f"roms/{system}/gamelist.xml")
            save_gamelist(vol, system, tree)
            render_activity("Saving", f"roms/{system}/gamelist.xml done", done=True)
        print(f"\n  {green(f'Downloaded {ok} image(s)')}, {missed} missed/failed.")
        if misses:
            print(dim(f"  First missed: {', '.join(misses[:5])}" + (" ..." if len(misses) > 5 else "")))
    finally:
        fh.close()
    pause()


def _manage_user_screenshots(target: TargetInfo) -> None:
    fh, layout, vol = open_games_vol(target, writable=False)
    try:
        ent = vol.resolve("screenshots")
        if not ent or not ent.is_dir:
            print(yellow("  No screenshots/ directory found."))
            pause()
            return
        files = [e for e in vol.list_dir(ent.first_cluster) if not e.is_dir]
    finally:
        fh.close()

    if not files:
        print(yellow("  screenshots/ is empty."))
        pause()
        return

    print(f"\n  {bold('GAMES/screenshots')} ({len(files)} file(s)):")
    for i, f in enumerate(files, start=1):
        print(f"    {i:3d}. {f.name} ({format_bytes(f.size)})")
    print("\n    e. Export all to PC folder")
    print("    d. Delete selected file(s)")
    print("    0. Back")
    ans = prompt("Choice").lower()
    if ans == "e":
        dest = prompt("Destination PC folder", default=os.path.join(APP_DIR, "exported_screenshots")).strip('"')
        fh, _, vol = open_games_vol(target, writable=False)
        try:
            nf, nb = vol.export_dir(
                "screenshots",
                dest,
                progress_cb=lambda n, w, t: render_progress("Exporting", w, t, suffix=n[:18]),
            )
            print(green(f"  Exported {nf} file(s) ({format_bytes(nb)}) to {dest}"))
        finally:
            fh.close()
        pause()
    elif ans == "d":
        idxs = parse_selection(prompt("Numbers to delete"), len(files))
        if idxs and confirm(f"Delete {len(idxs)} file(s)?", default=False):
            fh, _, vol = open_games_vol(target, writable=True)
            try:
                for step, i in enumerate(idxs, start=1):
                    render_count_progress("Deleting", step, len(idxs), suffix=files[i].name[:20])
                    vol.delete(f"screenshots/{files[i].name}")
            finally:
                fh.close()
            pause()


# ---------------------------------------------------------------------------
# Menu 6: Themes Manager
# ---------------------------------------------------------------------------


def action_themes(target: TargetInfo) -> None:
    while True:
        clear_screen()
        print_banner(target)
        print(f"\n  {bold('THEMES & APPEARANCE MANAGER')}\n")

        fh = open_target(target, writable=False)
        try:
            layout = parse_disk_layout(fh, total_size=target.size)
            es_cfg = read_es_settings(fh, layout)
            gp = layout.get_partition("GAMES")
            themes: List[DirEntry] = []
            if gp:
                vol = FAT32Volume(fh, gp.offset, gp.size, writable=False)
                t_ent = vol.resolve("themes")
                if t_ent and t_ent.is_dir:
                    themes = [e for e in vol.list_dir(t_ent.first_cluster) if e.is_dir]
                    themes.sort(key=lambda e: e.name.lower())
        finally:
            fh.close()

        print(f"  Default ThemeSet (preinstall) : {cyan(es_cfg.get('ThemeSet', '(not set)'))}")
        print(f"  StartupSystem (preinstall)    : {cyan(es_cfg.get('StartupSystem', '(not set)'))}")
        print(f"  TransitionStyle (preinstall)  : {cyan(es_cfg.get('TransitionStyle', '(not set)'))}")
        print(dim("  (Note: preinstall applies on first boot; if already booted, also switch in handheld menu.)"))

        print(f"\n  Custom themes in {cyan('GAMES/themes/')} ({len(themes)}):")
        if themes:
            for i, t in enumerate(themes, start=1):
                print(f"    {i:2d}. {t.name}")
        else:
            print(dim("    (none installed yet)"))

        print("\n    1. Import theme folder from PC -> GAMES/themes/")
        print("    2. Export a theme to PC for full editing")
        print("    3. Edit a theme's XML file (theme.xml / colors / text)")
        print("    4. Delete a custom theme")
        print("    5. Change default ThemeSet / StartupSystem / TransitionStyle (rootfs/preinstall)")
        print("    0. Back")

        ch = prompt("Choose option")
        if ch in ("", "0"):
            return

        if ch == "1":
            pc_theme = _browse_local_folder(APP_DIR)
            if not pc_theme:
                pause()
                continue
            default_name = os.path.basename(pc_theme.rstrip("\\/"))
            theme_name = prompt("Theme folder name on SD card", default=default_name)
            if not theme_name:
                continue
            if not os.path.isfile(os.path.join(pc_theme, "theme.xml")):
                print(yellow("  Warning: No theme.xml found at root of that folder."))
                if not confirm("Import anyway?", default=False):
                    continue
            fh, _, vol = open_games_vol(target, writable=True)
            try:
                nf, nb = vol.import_local_dir(
                    pc_theme,
                    f"themes/{theme_name}",
                    progress_cb=lambda p, w, t: render_progress("Importing", w, t, suffix=p[:18]),
                )
                print(green(f"\n  Imported {nf} file(s) ({format_bytes(nb)}) into themes/{theme_name}/"))
            finally:
                fh.close()
            pause()

        elif ch == "2" and themes:
            pick = prompt("Theme number to export")
            if pick.isdigit() and 1 <= int(pick) <= len(themes):
                tname = themes[int(pick) - 1].name
                dest = prompt("Export destination folder", default=os.path.join(APP_DIR, "themes_export", tname)).strip('"')
                fh, _, vol = open_games_vol(target, writable=False)
                try:
                    nf, nb = vol.export_dir(
                        f"themes/{tname}",
                        dest,
                        progress_cb=lambda p, w, t: render_progress("Exporting", w, t, suffix=p[:18]),
                    )
                    print(green(f"  Exported {nf} file(s) ({format_bytes(nb)}) to {dest}"))
                finally:
                    fh.close()
                pause()

        elif ch == "3" and themes:
            pick = prompt("Theme number to edit XML")
            if pick.isdigit() and 1 <= int(pick) <= len(themes):
                tname = themes[int(pick) - 1].name
                _edit_theme_xml(target, tname)

        elif ch == "4" and themes:
            pick = prompt("Theme number to delete")
            if pick.isdigit() and 1 <= int(pick) <= len(themes):
                tname = themes[int(pick) - 1].name
                if confirm(f"Recursively delete themes/{tname}/?", default=False):
                    fh, _, vol = open_games_vol(target, writable=True)
                    try:
                        render_activity("Deleting theme", f"themes/{tname}/...")
                        n = vol.delete(f"themes/{tname}", recursive=True)
                        render_activity("Deleted", f"themes/{tname}/ ({n} files removed)", done=True)
                    finally:
                        fh.close()
                    pause()

        elif ch == "5":
            new_theme = prompt("ThemeSet name", default=es_cfg.get("ThemeSet", "R36S-THEME-EPIC"))
            new_start = prompt("StartupSystem", default=es_cfg.get("StartupSystem", "cps1"))
            new_trans = prompt("TransitionStyle (instant/fade/slide/auto)", default=es_cfg.get("TransitionStyle", "instant"))
            if confirm("Write changes to rootfs/preinstall/es_settings.cfg?", default=True):
                fh = open_target(target, writable=True)
                try:
                    layout = parse_disk_layout(fh, total_size=target.size)
                    write_es_settings(
                        fh,
                        layout,
                        {
                            "ThemeSet": new_theme,
                            "StartupSystem": new_start,
                            "TransitionStyle": new_trans,
                        },
                    )
                    print(green("  Updated rootfs/preinstall/es_settings.cfg!"))
                finally:
                    fh.close()
                pause()


def _edit_theme_xml(target: TargetInfo, theme_name: str) -> None:
    fh, _, vol = open_games_vol(target, writable=False)
    try:
        xml_files = []
        for path, _, files in vol.walk(f"themes/{theme_name}"):
            render_activity("Scanning XMLs", path[:36])
            for f in files:
                if f.name.lower().endswith(".xml"):
                    xml_files.append(f"{path}/{f.name}")
        render_activity("Scanning XMLs", f"{len(xml_files)} found", done=True)
    finally:
        fh.close()

    if not xml_files:
        print(yellow(f"  No .xml files found inside themes/{theme_name}."))
        pause()
        return

    picked = _select_from_paginated_list(xml_files, f"XML files in {theme_name}", page_size=20, allow_multi=False)
    if not picked:
        return
    xml_path = xml_files[picked[0]]

    fh, _, vol = open_games_vol(target, writable=False)
    try:
        content = vol.read_file(xml_path).decode("utf-8", errors="replace")
    finally:
        fh.close()

    print(f"\n  {bold(xml_path)} ({len(content)} chars)")
    print("    1. Edit in Notepad / default editor (auto-saves back on Enter)")
    print("    2. Find & replace text (e.g. hex color FFFFFF -> 00FFAA)")
    print("    0. Cancel")
    mode = prompt("Choice", default="1")
    if mode == "1":
        fd, tmp_path = tempfile.mkstemp(suffix=".xml", prefix="rd36_theme_")
        os.close(fd)
        try:
            with open(tmp_path, "w", encoding="utf-8", newline="") as tf:
                tf.write(content)
            if os.name == "nt":
                os.system(f'notepad "{tmp_path}"')
            else:
                editor = os.environ.get("EDITOR", "nano")
                os.system(f'{editor} "{tmp_path}"')
            with open(tmp_path, "r", encoding="utf-8") as tf:
                updated = tf.read()
            if updated == content:
                print(dim("  No changes made."))
            elif confirm("Save edited XML back to target?", default=True):
                fh, _, vol = open_games_vol(target, writable=True)
                try:
                    vol.write_file(xml_path, updated.encode("utf-8"), overwrite=True)
                    print(green(f"  Saved {xml_path}!"))
                finally:
                    fh.close()
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
    elif mode == "2":
        find_s = prompt("Text to find")
        if find_s and find_s in content:
            count = content.count(find_s)
            repl_s = prompt(f"Replace {count} occurrence(s) with")
            if confirm(f"Replace {count} occurrence(s) of {find_s!r} with {repl_s!r}?", default=True):
                new_content = content.replace(find_s, repl_s)
                fh, _, vol = open_games_vol(target, writable=True)
                try:
                    vol.write_file(xml_path, new_content.encode("utf-8"), overwrite=True)
                    print(green(f"  Updated {xml_path}!"))
                finally:
                    fh.close()
        else:
            print(yellow("  Text not found."))
    pause()


# ---------------------------------------------------------------------------
# Menu 7: Backup / Restore / Image Tools
# ---------------------------------------------------------------------------


def action_backup_tools(target: Optional[TargetInfo]) -> Optional[TargetInfo]:
    while True:
        clear_screen()
        print_banner(target)
        print(f"\n  {bold('BACKUP, FLASH & IMAGE TOOLS')}\n")
        print("    1. Create raw backup .img file (from active target or SD card)")
        print("    2. Flash .img file to a removable SD card (CAREFUL!)")
        print("    3. Verify image / GPT (TFGPT001) CRC32s & FAT32 integrity")
        print("    4. Extract GAMES FAT32 slice (for OSFMount / Windows Explorer)")
        print("    5. Inject modified GAMES FAT32 slice back into image")
        print("    6. Toggle GPT signature: TFGPT001 <-> EFI PART (working copy only!)")
        print("    0. Back")
        ch = prompt("Choose option")
        if ch in ("", "0"):
            return target

        if ch == "1":
            src = target
            if src is None or confirm("Backup from a physical SD card instead of active target?", default=False):
                picked_src = _pick_disk_interactive("source SD card to back up")
                if picked_src is None:
                    continue
                src = picked_src
            stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            default_out = os.path.join(APP_DIR, f"rd36_backup_{stamp}.img")
            out_path = prompt("Save backup .img to", default=default_out).strip('"')
            if not out_path:
                continue
            if os.path.abspath(out_path) == os.path.abspath(src.path):
                print(red("  Cannot overwrite the source file itself!"))
                pause()
                continue
            do_sha = confirm("Generate SHA-256 checksum sidecar (.sha256)?", default=True)
            print(f"\n  Backing up {bold(src.label)} ({format_bytes(src.size)}) -> {cyan(out_path)}")
            try:
                sz, digest = backup_target(
                    src,
                    out_path,
                    compute_sha256=do_sha,
                    progress_cb=lambda d, t, sp: render_progress("Backup", d, t, sp),
                )
                print(green(f"\n  Backup complete! {format_bytes(sz)} written."))
                if digest:
                    print(f"  SHA-256: {cyan(digest)}")
                if confirm("Switch active target to this new backup/working copy?", default=True):
                    target = TargetInfo(
                        path=os.path.abspath(out_path),
                        is_device=False,
                        label=os.path.basename(out_path),
                        size=os.path.getsize(out_path),
                    )
            except Exception as exc:
                print(red(f"\n  Backup failed: {exc}"))
            pause()

        elif ch == "2":
            _action_flash_sd(target)

        elif ch == "3":
            if target is None:
                print(yellow("  Select a target first."))
                pause()
                continue
            _action_verify_target(target)

        elif ch == "4":
            if target is None:
                print(yellow("  Select a target first."))
                pause()
                continue
            out_slice = prompt("Save GAMES FAT32 slice to", default=os.path.join(APP_DIR, "games_fat32.img")).strip('"')
            if out_slice:
                try:
                    off, sz = extract_games_slice(
                        target,
                        out_slice,
                        progress_cb=lambda d, t, sp: render_progress("Extract", d, t, sp),
                    )
                    print(green(f"\n  Extracted GAMES ({format_bytes(sz)} from offset {off:#x}) -> {out_slice}"))
                    print(dim("  You can mount games_fat32.img read/write in OSFMount, edit files, unmount, then inject (Option 5)."))
                except Exception as exc:
                    print(red(f"\n  Extract failed: {exc}"))
                pause()

        elif ch == "5":
            if target is None:
                print(yellow("  Select a target first."))
                pause()
                continue
            in_slice = prompt("Path to modified GAMES slice", default=os.path.join(APP_DIR, "games_fat32.img")).strip('"')
            if in_slice and os.path.isfile(in_slice):
                if confirm(f"Write {in_slice} back into {target.label}'s GAMES partition?", default=False):
                    try:
                        off, sz = inject_games_slice(
                            in_slice,
                            target,
                            progress_cb=lambda d, t, sp: render_progress("Inject", d, t, sp),
                        )
                        print(green(f"\n  Injected GAMES ({format_bytes(sz)} at offset {off:#x})!"))
                    except Exception as exc:
                        print(red(f"\n  Inject failed: {exc}"))
                    pause()

        elif ch == "6":
            if target is None:
                print(yellow("  Select a target first."))
                pause()
                continue
            print(f"\n  {yellow('WARNING:')} Only toggle on a working copy!")
            print(f"  {yellow('Always revert back to TFGPT001 / 5446 before flashing to the RD36!')}")
            print("    1. Convert TFGPT001 -> EFI PART (so Windows / DiskGenius mounts it)")
            print("    2. Revert  EFI PART -> TFGPT001 (for booting on RD36_V1.2)")
            opt = prompt("Choice")
            if opt in ("1", "2") and confirm("Apply signature toggle?", default=False):
                new_layout = toggle_target_gpt(target, to_standard=(opt == "1"))
                print(green(f"  Done! MBR={new_layout.mbr_sig.hex()}  GPT={new_layout.primary_gpt_sig.decode()}  CRC OK={new_layout.primary_crc_ok and new_layout.backup_crc_ok}"))
                pause()


def _pick_disk_interactive(purpose: str) -> Optional[TargetInfo]:
    show_all = False
    while True:
        disks = list_removable_disks(include_all_non_os=show_all)
        if not disks:
            _print_no_disks_help()
            opts = "r=rescan, s=show all non-OS disks, 0=cancel" if not show_all else "r=rescan, 0=cancel"
            ans = prompt(f"Choice [{opts}]").lower()
            if ans == "r":
                continue
            if ans == "s" and not show_all:
                show_all = True
                continue
            return None
        heading = "ALL non-OS disks (OS/boot excluded!):" if show_all else "Removable USB / SD / MMC disks:"
        print(f"\n  {bold(heading)}  ({purpose})")
        for i, dk in enumerate(disks, start=1):
            num_m = re.search(r"PhysicalDrive(\d+)", dk.path)
            vols = get_disk_volumes(int(num_m.group(1))) if num_m else []
            vstr = f"  [Mounted: {', '.join(v + ':' for v in vols)}]" if vols else ""
            print(f"    {i}. {dk.label}  ({format_bytes(dk.size)}){vstr}")
        if not show_all:
            print("    s. Show ALL non-OS disks (if reader reports as fixed/SCSI/RAID)")
        print("    r. Rescan disks")
        print("    0. Cancel")
        pick = prompt("Choose disk number").lower()
        if not pick or pick == "0":
            return None
        if pick == "r":
            continue
        if pick == "s":
            show_all = True
            continue
        if pick.isdigit() and 1 <= int(pick) <= len(disks):
            return disks[int(pick) - 1]
        return None


def _action_flash_sd(target: Optional[TargetInfo]) -> None:
    if not is_admin() and os.name == "nt":
        print(red("\n  Flashing a physical SD card requires running as Administrator."))
        pause()
        return
    imgs = list_image_files(APP_DIR)
    print(f"\n  {bold('Source image to flash:')}")
    if imgs:
        for i, im in enumerate(imgs, start=1):
            print(f"    {i}. {im.label}  ({format_bytes(im.size)})")
    else:
        print(dim("    (No .img/.dd/.bin files found in workspace folder.)"))
    print(f"    b. Browse for .img file (Windows file dialog)")
    print("    0. Cancel")

    default_choice = ""
    if target and not target.is_device:
        for i, im in enumerate(imgs, start=1):
            if os.path.abspath(im.path) == os.path.abspath(target.path):
                default_choice = str(i)
                break
        if not default_choice:
            default_choice = target.path
    elif len(imgs) == 1:
        default_choice = "1"

    ans = prompt("Choose image number, 'b', or paste full path", default=default_choice).strip('"')
    if not ans or ans == "0":
        return
    if ans.lower() in ("b", "browse"):
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            src_img = filedialog.askopenfilename(
                initialdir=APP_DIR,
                title="Select .img file to flash",
                filetypes=[("Disk images", "*.img *.dd *.bin"), ("All files", "*.*")],
            )
            root.destroy()
        except Exception as exc:
            print(yellow(f"  Could not open file dialog ({exc}). Please paste the path."))
            src_img = prompt("Full path to .img file").strip('"')
    elif ans.isdigit() and 1 <= int(ans) <= len(imgs):
        src_img = imgs[int(ans) - 1].path
    else:
        src_img = ans

    if not src_img or not os.path.isfile(src_img):
        print(red("  Image file not found."))
        pause()
        return

    dest = _pick_disk_interactive("destination to OVERWRITE")
    if dest is None:
        return
    print(f"\n  {red('DANGER: ALL DATA ON')} {bold(dest.label)} ({format_bytes(dest.size)}) {red('WILL BE OVERWRITTEN!')}")
    print(f"  Source image: {cyan(src_img)} ({format_bytes(os.path.getsize(src_img))})")
    num_m = re.search(r"PhysicalDrive(\d+)", dest.path)
    expected = f"FLASH {num_m.group(1)}" if num_m else "FLASH"
    typed = prompt(f"Type '{expected}' to proceed")
    if typed.strip().upper() != expected:
        print(yellow("  Cancelled."))
        pause()
        return
    try:
        print(dim(f"\n  Probing raw write modes on {dest.label}..."))
        sz = flash_image_to_device(
            src_img,
            dest,
            progress_cb=lambda d, t, sp: render_progress("Flashing", d, t, sp),
            status_cb=lambda msg: print(dim(f"  {msg}")),
        )
        print(green(f"\n  Successfully flashed {format_bytes(sz)} to {dest.label}!"))
    except Exception as exc:
        print(red(f"\n  Flash failed: {exc}"))
    pause()


def _action_verify_target(target: TargetInfo) -> int:
    print(f"\n  Verifying {bold(target.label)}...")
    errors = 0
    with open_target(target, writable=False) as fh:
        layout = parse_disk_layout(fh, total_size=target.size)
        print(f"  MBR sig         : {layout.mbr_sig.hex()} " + (green("(RD36 TF)") if layout.mbr_sig == b"\x54\x46" else yellow("(Standard/Other)")))
        print(f"  Primary GPT sig : {layout.primary_gpt_sig!r}  CRC={'OK' if layout.primary_crc_ok else red('BAD')}")
        print(f"  Backup GPT sig  : {layout.backup_gpt_sig!r}  CRC={'OK' if layout.backup_crc_ok else red('BAD')}")
        print(f"  Entries CRC     : {'OK' if layout.entries_crc_ok else red('BAD')}")
        if not (layout.primary_crc_ok and layout.backup_crc_ok and layout.entries_crc_ok):
            errors += 1

        print("\n  Partitions:")
        for p in layout.partitions:
            print(f"    [{p.index}] {p.name:14s} off={p.offset:#11x}  size={format_bytes(p.size):>10s}")

        for pname in ("rootfs", "GAMES"):
            part = layout.get_partition(pname)
            if part is None:
                print(yellow(f"\n  Partition '{pname}' not found."))
                continue
            print(f"\n  Checking FAT32 consistency of {cyan(pname)}...")
            vol = FAT32Volume(fh, part.offset, part.size, writable=False)
            issues = vol.verify(
                progress_cb=lambda phase, dd, fd, cp: render_activity(
                    f"Verify {pname}",
                    f"{phase} | dirs={dd:,} files={fd:,} {cp[:22]}",
                    done=(phase == "Done"),
                )
            )
            if issues:
                errors += len(issues)
                print(red(f"  Found {len(issues)} issue(s) in {pname}:"))
                for iss in issues[:20]:
                    print(f"    - {iss}")
                if len(issues) > 20:
                    print(f"    ... and {len(issues) - 20} more.")
            else:
                total, used, free = vol.space_info()
                print(green(f"  ✓ {pname} FAT32 OK!") + f" ({format_bytes(used)} used, {format_bytes(free)} free)")
    if not sys.argv[1:]:
        pause()
    return errors


# ---------------------------------------------------------------------------
# Menu 8: Maintenance & Extras
# ---------------------------------------------------------------------------


def action_extras(target: Optional[TargetInfo]) -> None:
    while True:
        clear_screen()
        print_banner(target)
        print(f"\n  {bold('MAINTENANCE & EXTRAS')}\n")
        print("    1. Find & delete duplicate ' - Copy' ROM files (e.g. inside roms/gba/gab)")
        print("    2. Clean dead entries in a system's gamelist.xml")
        print("    3. Edit rootfs/batocera-boot.conf (hostname / timezone / splash)")
        print("    4. View debug logs / open logs folder")
        print("    0. Back")
        ch = prompt("Choose option")
        if ch in ("", "0"):
            return
        if ch == "4":
            _action_view_logs()
            continue
        if target is None:
            print(yellow("\n  Please select a target first (Main Menu -> Option 1)."))
            pause()
            continue

        if ch == "1":
            fh, _, vol = open_games_vol(target, writable=False)
            dup_groups: List[Tuple[str, int, List[Tuple[str, int]]]] = []
            dups_total = 0
            total_dup_sz = 0
            try:
                systems = _list_systems(vol)
                for s_idx, (sys_name, _) in enumerate(systems, start=1):
                    render_count_progress("Scanning dups", s_idx, len(systems), suffix=f"{sys_name[:14]} ({dups_total:,} found)")
                    for path, d_cluster, _, files in vol.walk_with_clusters(f"roms/{sys_name}"):
                        found_here: List[Tuple[str, int]] = []
                        for f in files:
                            stem = os.path.splitext(f.name)[0]
                            if stem.lower().endswith(" - copy"):
                                found_here.append((f.name, f.size))
                                dups_total += 1
                                total_dup_sz += f.size
                        if found_here:
                            dup_groups.append((path, d_cluster, found_here))
            finally:
                fh.close()
            if not dup_groups:
                print(green("  No ' - Copy' duplicates found!"))
                pause()
                continue
            print(f"  Found {yellow(str(dups_total))} duplicate file(s) in {len(dup_groups)} folder(s), totaling {bold(format_bytes(total_dup_sz))}.")
            shown = 0
            for path, _, items in dup_groups:
                print(f"    {cyan(path)}: {len(items)} file(s)")
                for fn, sz in items[:3]:
                    print(f"      - {fn} ({format_bytes(sz)})")
                    shown += 1
                if len(items) > 3:
                    print(f"      ... and {len(items) - 3} more in this folder.")
                if shown >= 15:
                    break
            if confirm(f"\nDelete ALL {dups_total} ' - Copy' files to reclaim {format_bytes(total_dup_sz)}?", default=False):
                fh, _, vol = open_games_vol(target, writable=True)
                try:
                    removed = 0
                    freed = 0
                    for idx, (path, d_cluster, items) in enumerate(dup_groups, start=1):
                        render_count_progress("Deleting dups", idx, len(dup_groups), suffix=f"{path[:20]} ({removed:,} removed)")
                        names_lower = {fn.lower() for fn, _ in items}
                        nf, nb = vol.delete_many_in_dir(d_cluster, names_lower, flush=False)
                        removed += nf
                        freed += nb
                    render_activity("Flushing", "FAT1/FAT2 & FSInfo")
                    vol.flush()
                    render_activity("Flushing", "done", done=True)
                    print(green(f"\n  Done! Deleted {removed:,} duplicate file(s) ({format_bytes(freed)} freed)!"))
                finally:
                    fh.close()
            pause()

        elif ch == "2":
            fh, _, vol = open_games_vol(target, writable=False)
            try:
                system = _pick_system(vol, "Select system gamelist.xml to clean", only_non_empty=False)
                if not system:
                    continue
                tree, gmap = load_gamelist(vol, system)
                games = list(tree.getroot().findall("game"))
                dead: List[str] = []
                for g_idx, g in enumerate(games, start=1):
                    render_count_progress("Checking XML", g_idx, max(len(games), 1), suffix=f"{len(dead)} dead")
                    p_el = g.find("path")
                    if p_el is None or not p_el.text:
                        continue
                    rel = p_el.text.strip().replace("\\", "/")
                    if rel.startswith("./"):
                        rel = rel[2:]
                    if vol.resolve(f"roms/{system}/{rel}") is None:
                        dead.append(p_el.text.strip())
            finally:
                fh.close()
            if not dead:
                print(green(f"  No dead entries in roms/{system}/gamelist.xml."))
                pause()
                continue
            print(f"  Found {yellow(str(len(dead)))} dead entry/entries in roms/{system}/gamelist.xml.")
            for d in dead[:15]:
                print(f"    - {d}")
            if confirm("Remove dead entries and save gamelist.xml?", default=False):
                fh, _, vol = open_games_vol(target, writable=True)
                try:
                    tree, gmap = load_gamelist(vol, system)
                    for d in dead:
                        remove_gamelist_entry(tree, gmap, d)
                    save_gamelist(vol, system, tree)
                    print(green(f"  Cleaned {len(dead)} dead entries!"))
                finally:
                    fh.close()
            pause()

        elif ch == "3":
            _edit_batocera_boot_conf(target)


def _edit_batocera_boot_conf(target: TargetInfo) -> None:
    keys = ["system.hostname", "system.timezone", "splash.screen.enabled", "bootanimation.enabled", "bootanimation.shutdown"]
    fh = open_target(target, writable=False)
    try:
        layout = parse_disk_layout(fh, total_size=target.size)
        rp = layout.get_partition("rootfs")
        if rp is None:
            print(red("  No rootfs partition found."))
            pause()
            return
        rvol = FAT32Volume(fh, rp.offset, rp.size, writable=False)
        text = rvol.read_file("batocera-boot.conf").decode("utf-8", errors="replace")
    finally:
        fh.close()

    lines = text.splitlines()
    vals = {}
    for ln in lines:
        s = ln.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        vals[k.strip()] = v.strip()

    print(f"\n  {bold('Current batocera-boot.conf settings:')}")
    updates = {}
    for k in keys:
        cur = vals.get(k, "")
        nv = prompt(f"  {k}", default=cur)
        if nv != cur:
            updates[k] = nv

    if not updates:
        print(dim("  No changes."))
        pause()
        return
    if confirm("Save updates to rootfs/batocera-boot.conf?", default=True):
        new_lines = []
        done = set()
        for ln in lines:
            s = ln.strip()
            if s and not s.startswith("#") and "=" in s:
                k = s.split("=", 1)[0].strip()
                if k in updates:
                    new_lines.append(f"{k}={updates[k]}")
                    done.add(k)
                    continue
            new_lines.append(ln)
        for k, v in updates.items():
            if k not in done:
                new_lines.append(f"{k}={v}")
        fh = open_target(target, writable=True)
        try:
            layout = parse_disk_layout(fh, total_size=target.size)
            rp = layout.get_partition("rootfs")
            rvol = FAT32Volume(fh, rp.offset, rp.size, writable=True)
            rvol.write_file("batocera-boot.conf", ("\n".join(new_lines) + "\n").encode("utf-8"), overwrite=True)
            print(green("  Saved rootfs/batocera-boot.conf!"))
        finally:
            fh.close()
    pause()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _action_view_logs() -> None:
    lp = current_log_path()
    print(f"\n  Logs folder : {cyan(LOG_DIR)}")
    print(f"  Current log : {cyan(os.path.basename(lp)) if lp else yellow('(disabled)')}")
    print("\n    1. Print last 40 lines of current log")
    print("    2. Open current log in Notepad")
    print("    3. Open logs folder in Explorer")
    print("    0. Back")
    opt = prompt("Choice", default="1")
    if opt == "1" and lp and os.path.isfile(lp):
        with open(lp, "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
        print()
        for ln in lines[-40:]:
            print(dim("  " + ln))
    elif opt == "2" and lp and os.path.isfile(lp):
        if os.name == "nt":
            os.system(f'notepad "{lp}"')
    elif opt == "3":
        os.makedirs(LOG_DIR, exist_ok=True)
        if os.name == "nt":
            os.startfile(LOG_DIR)
    pause()


# ---------------------------------------------------------------------------
# Menu 9: Home Screen Consoles (Show / Hide / StartupSystem)
# ---------------------------------------------------------------------------


def action_home_consoles(target: TargetInfo) -> None:
    while True:
        clear_screen()
        print_banner(target)
        print(f"\n  {bold('HOME SCREEN CONSOLES (SHOW / HIDE / STARTUP)')}\n")

        fh = open_target(target, writable=False)
        try:
            layout = parse_disk_layout(fh, total_size=target.size)
            es_cfg = read_es_settings(fh, layout)
            gp = layout.get_partition("GAMES")
            sys_rows: List[Tuple[str, int]] = []
            if gp:
                vol = FAT32Volume(fh, gp.offset, gp.size, writable=False)
                systems = _list_systems(vol)
                for idx, (name, d_ent) in enumerate(systems, start=1):
                    render_count_progress("Scanning systems", idx, len(systems), suffix=name[:16])
                    items = vol.list_dir(d_ent.first_cluster)
                    rom_cnt = sum(
                        1 for f in items
                        if not f.is_dir and os.path.splitext(f.name)[1].lower() in ROM_EXTENSIONS
                    )
                    sys_rows.append((name, rom_cnt))
        finally:
            fh.close()

        hidden_raw = es_cfg.get("HiddenSystems", "")
        hidden: set[str] = {s.strip().lower() for s in hidden_raw.split(";") if s.strip()}
        startup = es_cfg.get("StartupSystem", "")
        all_names = [n for n, _ in sys_rows]
        shown_with_roms = [n for n, c in sys_rows if c > 0 and n.lower() not in hidden]

        print(f"  StartupSystem (highlighted on boot) : {cyan(startup or '(default/first)')}")
        print(f"  Explicitly hidden (HiddenSystems)   : {yellow(str(len(hidden)))}" + (f" ({', '.join(sorted(hidden)[:6])}{'...' if len(hidden) > 6 else ''})" if hidden else ""))
        print(f"  Visible with ROMs right now         : {green(str(len(shown_with_roms)))}" + (f" ({', '.join(shown_with_roms[:8])}{'...' if len(shown_with_roms) > 8 else ''})" if shown_with_roms else ""))
        print(dim("  Note: Empty console folders auto-hide in Batocera/EmulationStation."))
        print(dim("  preinstall/es_settings.cfg applies on first boot; on an already-booted card,"))
        print(dim("  also toggle via Start -> Game Collection Settings -> Systems Displayed."))

        print("\n    1. Toggle specific consoles Shown / Hidden (multi-select)")
        print("    2. Show ONLY selected consoles (hide all others)")
        print("    3. Show ALL consoles (clear HiddenSystems)")
        print("    4. Set StartupSystem (console selected on boot)")
        print("    0. Back")
        ch = prompt("Choose option")
        if ch in ("", "0"):
            return

        new_hidden: Optional[set[str]] = None
        new_startup: Optional[str] = None

        if ch == "1":
            labels = []
            for name, cnt in sys_rows:
                low = name.lower()
                if low in hidden:
                    tag = red("[HIDDEN]    ")
                elif cnt == 0:
                    tag = dim("[EMPTY/auto]")
                else:
                    tag = green("[SHOWN]     ")
                labels.append(f"{tag}  {name:16s}  ({cnt} ROMs)")
            picked = _select_from_paginated_list(labels, "Toggle Shown/Hidden", page_size=24, allow_multi=True)
            if not picked:
                continue
            new_hidden = set(hidden)
            for i in picked:
                nm = sys_rows[i][0].lower()
                if nm in new_hidden:
                    new_hidden.remove(nm)
                else:
                    new_hidden.add(nm)

        elif ch == "2":
            labels = [f"{name:16s}  ({cnt} ROMs)" for name, cnt in sys_rows]
            picked = _select_from_paginated_list(labels, "Select consoles to KEEP visible", page_size=24, allow_multi=True)
            if not picked:
                continue
            keep = {sys_rows[i][0].lower() for i in picked}
            new_hidden = {n.lower() for n in all_names if n.lower() not in keep}
            if startup and startup.lower() not in keep:
                new_startup = sorted(keep)[0]
                print(dim(f"  (StartupSystem '{startup}' was hidden — will switch it to '{new_startup}'.)"))

        elif ch == "3":
            if not hidden:
                print(green("  No consoles are explicitly hidden."))
                pause()
                continue
            new_hidden = set()

        elif ch == "4":
            print(dim("  Pick a console to highlight on boot (or leave blank to clear)."))
            labels = [f"{name:16s}  ({cnt} ROMs)" + (red(" [HIDDEN]") if name.lower() in hidden else "") for name, cnt in sys_rows]
            picked = _select_from_paginated_list(labels, "Select StartupSystem", page_size=24, allow_multi=False)
            if not picked:
                if confirm("Clear StartupSystem (use default first console)?", default=False):
                    new_startup = ""
                else:
                    continue
            else:
                new_startup = sys_rows[picked[0]][0]

        else:
            continue

        updates = {}
        if new_hidden is not None:
            updates["HiddenSystems"] = ";".join(sorted(new_hidden))
        if new_startup is not None:
            updates["StartupSystem"] = new_startup
        if not updates:
            continue

        if confirm(f"Save {list(updates.keys())} to rootfs/preinstall/es_settings.cfg?", default=True):
            fh = open_target(target, writable=True)
            try:
                layout = parse_disk_layout(fh, total_size=target.size)
                write_es_settings(fh, layout, updates)
            finally:
                fh.close()
            _log.info("Updated home screen console settings: %s", updates)
            print(green("  Saved to rootfs/preinstall/es_settings.cfg!"))
            pause()


def main() -> None:
    parser = argparse.ArgumentParser(description="RD36 Tools - RD36_V1.2 R36S Clone SD/Image Manager")
    parser.add_argument("--target", help="Path to raw .img file or \\\\.\\PhysicalDriveN")
    parser.add_argument("--info", action="store_true", help="Print target info and exit")
    parser.add_argument("--verify", action="store_true", help="Verify GPT and FAT32 integrity and exit")
    parser.add_argument("--list-disks", action="store_true", help="List detected removable and non-OS disks (diagnostic)")
    parser.add_argument("--debug", action="store_true", help="Echo debug logs to console as well as log file")
    args = parser.parse_args()

    echo_dbg = args.debug or bool(os.environ.get("RD36_DEBUG"))
    log_path = init_logging(VERSION, admin=is_admin(), echo_debug=echo_dbg)

    if args.list_disks:
        print_banner(None)
        print(f"\n  {bold('DISK DETECTION DIAGNOSTIC')}  (admin={is_admin()})")
        rem = list_removable_disks(include_all_non_os=False)
        all_d = list_removable_disks(include_all_non_os=True)
        print(f"\n  Removable USB/SD/MMC disks ({len(rem)}):")
        for d in rem:
            print(f"    - {d.path}  {d.label}  ({format_bytes(d.size)})")
        print(f"\n  All non-OS disks ({len(all_d)}):")
        for d in all_d:
            print(f"    - {d.path}  {d.label}  ({format_bytes(d.size)})")
        if log_path:
            print(dim(f"\n  Details logged to: {log_path}"))
        sys.exit(0)

    target: Optional[TargetInfo] = None
    if args.target:
        p = args.target
        if p.lower().startswith(r"\\.\physicaldrive"):
            disks = {d.path.lower(): d for d in list_removable_disks(include_all_non_os=True)}
            target = disks.get(p.lower())
            if target is None:
                print(red(f"Device not found or is a protected OS/system disk: {p}"))
                sys.exit(1)
        elif os.path.isfile(p):
            target = TargetInfo(os.path.abspath(p), False, os.path.basename(p), os.path.getsize(p))
        else:
            print(red(f"Target not found: {p}"))
            sys.exit(1)
    else:
        imgs = list_image_files(APP_DIR)
        if len(imgs) == 1:
            target = imgs[0]

    if args.info:
        if not target:
            print(red("No target specified."))
            sys.exit(1)
        print_banner(target, get_target_status(target))
        sys.exit(0)

    if args.verify:
        if not target:
            print(red("No target specified."))
            sys.exit(1)
        print_banner(target)
        _log.info("CLI --verify target=%s", target.path)
        errs = _action_verify_target(target)
        sys.exit(1 if errs else 0)

    if log_path:
        _log.info("Log file active: %s", log_path)

    # Interactive main loop
    while True:
        clear_screen()
        status = get_target_status(target) if target else ""
        print_banner(target, status)
        if log_path:
            print(dim(f"  Debug Log     : logs\\{os.path.basename(log_path)}"))
        print(f"""
  {bold('MAIN MENU')}

    {cyan('1')}. Select Target (.img file or SD card)
    {cyan('2')}. Browse Systems & Storage Overview
    {cyan('3')}. Add ROMs from PC (pick folder -> multi-select)
    {cyan('4')}. Remove ROMs (selected or wipe all)
    {cyan('5')}. Download Screenshots / Box Art (libretro-thumbnails)
    {cyan('6')}. Themes Manager (import / export / edit XML / default)
    {cyan('7')}. Backup / Flash / Image Tools (backup .img, verify, slice)
    {cyan('8')}. Maintenance & Extras (duplicates, gamelist, boot conf, logs)
    {cyan('9')}. Home Screen Consoles (show / hide / startup system)
    {cyan('0')}. Exit
""")
        choice = prompt("Choose option")
        _log.info("menu choice=%s target=%s", choice, target.path if target else None)
        try:
            if choice == "0" or choice.lower() in ("q", "exit", "quit"):
                _log.info("=== RD36 Tools exiting normally ===")
                print(cyan("\n  Happy retro gaming! Goodbye.\n"))
                break
            elif choice == "1":
                target = action_select_target(target)
                _log.info("active target now: %s", target.path if target else None)
            elif choice == "7":
                target = action_backup_tools(target)
            elif choice == "8":
                action_extras(target)
            elif target is None:
                print(yellow("\n  Please select a target first (Option 1)."))
                pause()
            elif choice == "2":
                action_browse_systems(target)
            elif choice == "3":
                action_add_roms(target)
            elif choice == "4":
                action_remove_roms(target)
            elif choice == "5":
                action_screenshots(target)
            elif choice == "6":
                action_themes(target)
            elif choice == "9":
                action_home_consoles(target)
            else:
                print(yellow("  Unknown option."))
                pause()
        except Exception as exc:
            log_exception(_log, f"Unhandled error in menu option {choice!r}", exc)
            print(red(f"\n  ERROR: {exc}"))
            if log_path:
                print(dim(f"  Full debug trace saved to: {log_path}"))
            if echo_dbg:
                traceback.print_exc()
            pause()


if __name__ == "__main__":
    main()
