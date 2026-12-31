# RD36 Tools

```
  ____  ____  _____ __     _____ ___   ___  _     ____
 |  _ \|  _ \|___ // /_   |_   _/ _ \ / _ \| |   / ___|
 | |_) | | | | |_ \ '_ \    | || | | | | | | |   \___ \
 |  _ <| |_| |___) | (_) |  | || |_| | |_| | |___ ___) |
 |_| \_\____/|____/ \___/   |_| \___/ \___/|_____|____/
```

A **zero-dependency Python CLI** for managing ROMs, screenshots, themes, home-screen consoles, backups, and SD card flashing for the **RD36_V1.2 R36S clone** handheld on Windows—without breaking its proprietary `TFGPT001` partition table.

---

## Why This Tool Exists

The **RD36_V1.2** is an Allwinner-based R36S clone running a custom Batocera Linux fork (`3.4.39`), **not** a Rockchip RK3326 unit running ArkOS. Standard Windows tools cannot read its microSD card or raw `.img` dumps because the manufacturer obfuscates the partition table signatures:

| Field | Standard GPT | RD36_V1.2 |
|---|---|---|
| Protective MBR signature (`0x1FE`) | `55 AA` | `54 46` (`TF`) |
| Primary & Backup GPT header signature | `EFI PART` | `TFGPT001` |

Inside that custom GPT, the **`GAMES`** partition (offset `0x8a100000` on stock 16 GB dumps) and **`rootfs`** partition (`BATOCERA`) are **plain, unencrypted FAT32**. RD36 Tools reads and edits those FAT32 partitions directly in place while leaving the `54 46` / `TFGPT001` boot headers and Allwinner bootloader completely untouched.

> **Important:** Standard Rockchip R36S firmware images (ArkOS, AmberELEC, ROCKNIX) will **not** boot on an RD36_V1.2. Always keep an untouched backup `.img` of your original card.

---

## Features

- **Zero external dependencies** — pure Python standard library (`tkinter` used optionally for Windows folder/file dialogs).
- **Direct `.img` and live SD card support** — works on raw `.img`/`.dd`/`.bin` files or removable USB/SD drives (`\\.\PhysicalDriveN`), while excluding internal OS/boot/NVMe/SATA drives.
- **Pure-Python FAT32 read/write engine (`rd36_fat32.py`)** — full LFN + unique 8.3 short-name generation, UTF-16/Unicode filename support, FAT1/FAT2 mirroring, FSInfo updates, multi-cluster directory expansion, fast batched deletes, recursive clears, and a full structural `verify()` checker.
- **Live progress bars & spinners** across scanning, copying, deleting, wiping, downloading, importing/exporting, verifying, backing up, and flashing.
- **Automatic session debug logging (`rd36_log.py`)** — writes timestamped logs to `logs/` (keeps the newest 20 sessions) with full tracebacks and optional `--debug` console mirroring.
- **Built-in Alcorlink `ampstor` PCIe SD reader bypass** — falls back to direct Win32 `IOCTL_SCSI_PASS_THROUGH_DIRECT` (`WRITE(10)` / `READ(10)`) when built-in card reader drivers fail `WriteFile` with `ERROR_INVALID_FUNCTION` (`Incorrect function`), followed by automatic post-flash readback verification of `0x0`, `0x100000`, and `0x8a100000`.

### Interactive Menu Overview

1. **Select Target** — Choose an `.img` file in the workspace, paste any path, or select a removable USB/SD card.
2. **Browse Systems & Storage Overview** — Shows console folders, top-level ROM counts, sizes, artwork folders, `gamelist.xml` presence, and free space.
3. **Add ROMs from PC** — Pick a console folder, enter a path (or type `browse` for a Windows folder dialog), search/filter (`/text`), multi-select (`1,3,5-8`, `a` for all), copy into `GAMES/roms/<system>/`, update `gamelist.xml`, and optionally download matching screenshots/box art.
4. **Remove ROMs (Selected or Wipe All)**
   - Batch-delete selected ROMs (plus optional matching PNG artwork and `gamelist.xml` entries).
   - **Remove ALL ROMs (start from scratch):** Clears `GAMES/roms/` while preserving every `roms/<system>/` folder, stock help files (`readme.txt`, `lisez-moi.txt`, `_info.txt`, `info.txt`), `GAMES/themes/`, `GAMES/screenshots/`, and the OS (with an option to keep save files). Requires typing **`WIPE ALL ROMS`** verbatim to confirm.
5. **Download Screenshots / Box Art** — Free, no-API-key downloads from [libretro-thumbnails](https://thumbnails.libretro.com/) (`Named_Snaps`, `Named_Boxarts`, or `Named_Titles`) with local index caching in `.rd36_cache/` and exact, normalized-title, and fuzzy matching. Also manages files in `GAMES/screenshots/`.
6. **Themes Manager** — List `GAMES/themes/`, import a theme folder from PC, export a theme to PC, edit theme `.xml` files in Notepad or via find/replace, delete themes, and edit default `ThemeSet`, `StartupSystem`, and `TransitionStyle` in `rootfs/preinstall/es_settings.cfg`.
7. **Backup / Flash / Image Tools**
   - Create a raw sector-by-sector `.img` backup (with optional `.sha256` sidecar).
   - Flash an `.img` to a removable SD card (requires Administrator rights and typing `FLASH <disk#>`).
   - Verify MBR/`TFGPT001` CRC32s and run FAT32 consistency checks on `rootfs` and `GAMES`.
   - Extract or inject the standalone `GAMES` FAT32 slice (e.g., for mounting in OSFMount).
   - Toggle `TFGPT001` ↔ `EFI PART` signatures on a working copy (always revert to `TFGPT001` / `54 46` before flashing back to the RD36).
8. **Maintenance & Extras** — Fast batched cleanup of duplicate ` - Copy` ROMs, dead `gamelist.xml` entry pruning, `rootfs/batocera-boot.conf` editing (`system.hostname`, `system.timezone`, splash/boot animation), and debug log viewer (`logs/`).
9. **Home Screen Consoles** — Edit `HiddenSystems` and `StartupSystem` in `rootfs/preinstall/es_settings.cfg` (toggle consoles shown/hidden, keep only selected consoles, clear hidden list, or pick the boot-highlighted system).

---

## Requirements

- **Windows 10 / 11** (core FAT32/image editing also works cross-platform on Python 3.9+, while physical SD card I/O uses Win32 APIs).
- **Python 3.9+** installed and available on `PATH` (tested with Python 3.11).
- **Administrator privileges** only when reading/writing or flashing a physical SD card (`\\.\PhysicalDriveN`).

---

## Quick Start

1. Clone or download this repository into a local folder.
2. Put a **working copy** of your RD36_V1.2 raw backup `.img` in the same folder (keep your original backup safe elsewhere).
3. Launch RD36 Tools:
   - Double-click **`rd36_tools.bat`** *(right-click → **Run as administrator** if flashing or writing directly to an SD card)*, **or**
   - Run from a terminal:
     ```cmd
     python -B rd36_tools.py
     ```

### CLI Flags

```cmd
# Show target GPT signature and GAMES space usage
python -B rd36_tools.py --target r36sModified.img --info

# Verify TFGPT001/MBR CRC32s and FAT32 consistency on rootfs & GAMES
python -B rd36_tools.py --target r36sModified.img --verify

# Mirror DEBUG log lines to the console (in addition to logs/)
python -B rd36_tools.py --debug
```

---

## Supported ROM Formats (Common Systems)

Because the RD36_V1.2 runs a Batocera-based EmulationStation setup:

| System Folder | Accepted Extensions |
|---|---|
| `gba` | `.gba`, `.zip`, `.7z` |
| `gb` / `gb2players` | `.gb`, `.zip`, `.7z` |
| `gbc` / `gbc2players` | `.gbc`, `.zip`, `.7z` |
| `nes` / `famicom` | `.nes`, `.zip`, `.7z` |
| `snes` / `sfc` | `.sfc`, `.smc`, `.zip`, `.7z` |
| `megadrive` / `genesis` | `.bin`, `.gen`, `.md`, `.sg`, `.smd`, `.zip`, `.7z` |
| `gamegear` / `mastersystem` | `.gg` / `.sms`, `.zip`, `.7z` |
| `n64` | `.n64`, `.z64`, `.v64`, `.zip` |
| `nds` | `.nds`, `.zip`, `.7z` |
| `psx` | `.chd`, `.pbp`, `.cue`/`.bin`, `.m3u` |
| `psp` | `.iso`, `.cso`, `.chd`, `.pbp` |
| `cps1`–`3` / `neogeo` / `mame2003` | `.zip` *(leave arcade ROMs zipped)* |

---

## Themes & Home Screen Notes

- **Theme compatibility:** Look for **Batocera / EmulationStation** themes built for **640×480 (4:3)** screens (same style as the stock `R36S-THEME-EPIC`, `theme.xml` `<formatVersion>4</formatVersion>`). Many 4:3 R36S/ArkOS EmulationStation themes work too. Avoid **ES-DE**, **OnionOS / GarlicOS / MuOS**, and heavy 16:9 / 1080p desktop themes.
- **First-boot config:** `rootfs/preinstall/es_settings.cfg` is copied on first boot when `/userdata/system/.userconfig_copied` does not exist. If a card has already been booted once, you can also switch themes or toggle systems right on the handheld via **Start → UI Settings / Game Collection Settings → Systems Displayed**.
- **Empty folders auto-hide:** Any console folder without ROMs is automatically hidden from the carousel.

---

## Troubleshooting SD Card Flashing

- **`[WinError 1] WriteFile failed ... Incorrect function.`:** Built-in PCIe SD card readers (such as Alcorlink `ampstor`) often reject raw `WriteFile` calls (and even `diskpart clean`). RD36 Tools `v1.4.1+` detects `ampstor` automatically and switches to **SCSI `WRITE(10)` pass-through** (`IOCTL_SCSI_PASS_THROUGH_DIRECT`), capped safely below the adapter's reported `MaximumTransferLength`.
- **Diagnostic scripts:** Run in an **Administrator** terminal (both are safe—they read sector 0 and write back the exact same 512 bytes):
  ```cmd
  python -B rd36_writetest.py <disk_number>
  python -B rd36_writetest2.py <disk_number> [drive_letter]
  ```
- **Logs:** Check the latest file in `logs\` (or **Menu 8 → 4**) for exact handle flags, transfer limits, SCSI sense codes, and tracebacks.
- **Stock SD cards:** Bundled clone cards are prone to wearing out and failing silently—always flash your modified image onto a **new, brand-name microSD card** (≥16 GB).

---

## Project Structure

```text
rd36_tools.py        Main interactive CLI & menus (v1.4.1)
rd36_tools.bat       Windows launcher (runs with python -B)
rd36_fat32.py        TFGPT001/GPT parser & read/write FAT32 engine + verifier
rd36_disk.py         Disk/image detection, Win32 & SCSI WRITE(10) raw I/O, XML helpers
rd36_scraper.py      libretro-thumbnails screenshot/box art downloader & index cache
rd36_log.py          Timestamped session logging to ./logs/
test_rd36_tools.py   Unit test suite (synthetic TFGPT001 + FAT32 disk image)
rd36_writetest.py    Safe LBA 0 WriteFile mode diagnostic
rd36_writetest2.py   Safe LBA 0 SCSI pass-through & volume handle diagnostic
```

### Suggested `.gitignore`

Do **not** commit disk images, ROMs, caches, or logs:

```gitignore
*.img
*.dd
*.bin
*.sha256
logs/
.rd36_cache/
__pycache__/
themes_export/
exported_screenshots/
```

---

## Running Tests

```cmd
python -B test_rd36_tools.py
```

Tests synthetic `TFGPT001` GPT parsing and CRC32 round-tripping, FAT32 long/Unicode/CJK filenames, multi-cluster directory expansion, multi-cluster overwrites, batch & recursive deletes, `clear_dir_fast()` (preserving info/save files), theme import/export, `gamelist.xml` updates, `FAT1 == FAT2` / `FSInfo` consistency, and scraper title normalization.

---

## Disclaimer

- This project does **not** include any firmware images, BIOS files, or copyrighted ROMs.
- Raw disk flashing overwrites the entire target drive. Always double-check the disk number and size before typing `FLASH <disk#>`, and maintain a separate backup of your original card.
