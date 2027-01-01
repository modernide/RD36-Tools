"""RD36 Tools - Disk/image detection, backup/flash, and XML config helpers."""

from __future__ import annotations

import ctypes
import dataclasses
import hashlib
import json
import os
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from typing import BinaryIO, Callable, Dict, List, Optional, Tuple

from rd36_fat32 import (
    SECTOR_SIZE,
    DiskLayout,
    FAT32Volume,
    parse_disk_layout,
    toggle_gpt_signature,
)
from rd36_log import get_logger

_log = get_logger("disk")

CHUNK_SIZE = 4 * 1024 * 1024       # 4 MiB for regular image files
RAW_CHUNK_SIZE = 1 * 1024 * 1024   # 1 MiB for USB/SD card readers (avoids transfer limit errors)

ROM_EXTENSIONS = {
    ".zip", ".7z", ".rar",
    ".nes", ".unf", ".unif", ".fds",
    ".sfc", ".smc", ".swc", ".fig", ".bs",
    ".gb", ".gbc", ".gba", ".sgb", ".min",
    ".n64", ".z64", ".v64", ".ndd",
    ".nds", ".dsi",
    ".md", ".gen", ".smd", ".bin", ".gg", ".sms", ".sg", ".32x",
    ".pce", ".sgx",
    ".chd", ".pbp", ".cue", ".iso", ".cso", ".img", ".m3u", ".gdi", ".cdi",
    ".a26", ".a52", ".a78", ".lnx", ".st", ".stx", ".atr", ".xex", ".car",
    ".ngp", ".ngc", ".ws", ".wsc", ".vb", ".vec", ".col", ".int",
    ".mx1", ".mx2", ".rom", ".dsk", ".dim", ".hdf",
    ".p8", ".png", ".tic", ".easyrpg", ".scummvm", ".dosz", ".exe", ".com", ".bat",
}

IMAGE_DIR_CANDIDATES = ("downloaded_images", "images", "image", "snap", "media")


def is_admin() -> bool:
    if os.name != "nt":
        return os.geteuid() == 0
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def format_bytes(num: int) -> str:
    n = float(num)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024.0 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} TiB"


@dataclasses.dataclass
class TargetInfo:
    path: str
    is_device: bool
    label: str
    size: int
    bus_type: str = "File"


def list_image_files(folder: str) -> List[TargetInfo]:
    out: List[TargetInfo] = []
    if not os.path.isdir(folder):
        return out
    for name in sorted(os.listdir(folder)):
        full = os.path.join(folder, name)
        if os.path.isfile(full) and name.lower().endswith((".img", ".dd", ".bin")):
            sz = os.path.getsize(full)
            out.append(TargetInfo(path=full, is_device=False, label=name, size=sz, bus_type="Image"))
    return out


_BUS_TYPE_NAMES = {
    0: "Unknown", 1: "SCSI", 2: "ATAPI", 3: "ATA", 4: "1394", 5: "SSA",
    6: "Fibre", 7: "USB", 8: "RAID", 9: "iSCSI", 10: "SAS", 11: "SATA",
    12: "SD", 13: "MMC", 14: "Virtual", 15: "FileBacked", 16: "Spaces", 17: "NVMe",
}

_REMOVABLE_BUS_NAMES = {"usb", "sd", "mmc", "unknown", "7", "12", "13", "0"}
_CARD_KEYWORDS = ("sdhc", "sdxc", "sd reader", "card reader", "sdcard", "sd card", "mmc", "transflash", "usb flash", "microsd", "pcie sd")
_IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS = 0x00560000
_IOCTL_DISK_GET_LENGTH_INFO = 0x0007405C


def _looks_like_card_reader(text: str) -> bool:
    low = text.lower()
    if any(k in low for k in _CARD_KEYWORDS):
        return True
    # Match standalone token "sd" (e.g. "Generic SD/MMC")
    return bool(re.search(r"\b(sd|mmc|tf|usb)\b", low))


def _get_os_disk_numbers_win32() -> set[int]:
    """Return disk number(s) hosting %SystemDrive% (e.g. C:) via Win32 IOCTL (no PowerShell)."""
    import struct
    from ctypes import wintypes

    protected: set[int] = set()
    if os.name != "nt":
        return protected
    sys_drive = os.environ.get("SystemDrive", "C:").rstrip("\\")
    k32 = _setup_win32_k32()
    h = k32.CreateFileW(rf"\\.\{sys_drive}", 0, 3, None, 3, 0, None)
    if not h or h == _INVALID_HANDLE_VALUE:
        return protected
    try:
        out_buf = ctypes.create_string_buffer(256)
        ret = wintypes.DWORD(0)
        ok = k32.DeviceIoControl(
            h, _IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS, None, 0,
            out_buf, len(out_buf), ctypes.byref(ret), None,
        )
        if ok and ret.value >= 12:
            count = struct.unpack_from("<I", out_buf.raw, 0)[0]
            for i in range(min(count, 8)):
                off = 8 + i * 24
                if off + 4 <= ret.value:
                    protected.add(struct.unpack_from("<I", out_buf.raw, off)[0])
    finally:
        k32.CloseHandle(h)
    return protected


def _probe_disks_win32(protected: set[int], include_all_non_os: bool) -> List[TargetInfo]:
    """Tier-3 pure-Win32 probe of \\\\.\\PhysicalDrive0..15 (works even if PowerShell/WMI is broken)."""
    import struct
    from ctypes import wintypes

    out: List[TargetInfo] = []
    if os.name != "nt":
        return out
    k32 = _setup_win32_k32()
    q = struct.pack("<III", 0, 0, 0)  # StorageDeviceProperty, PropertyStandardQuery

    for num in range(16):
        if num in protected:
            _log.debug("tier3 skip disk %d (OS/system disk)", num)
            continue
        path = rf"\\.\PhysicalDrive{num}"
        # Try GENERIC_READ first (needed for exact length); fall back to 0 (works unprivileged for query)
        h = k32.CreateFileW(path, _GENERIC_READ, 3, None, 3, 0, None)
        readable = bool(h and h != _INVALID_HANDLE_VALUE)
        if not readable:
            h = k32.CreateFileW(path, 0, 3, None, 3, 0, None)
        if not h or h == _INVALID_HANDLE_VALUE:
            continue
        try:
            ob = ctypes.create_string_buffer(512)
            ret = wintypes.DWORD(0)
            ok = k32.DeviceIoControl(
                h, _IOCTL_STORAGE_QUERY_PROPERTY, q, len(q),
                ob, len(ob), ctypes.byref(ret), None,
            )
            if not ok or ret.value < 32:
                continue
            raw = ob.raw[: ret.value]
            removable = bool(raw[10])
            vendor_off, prod_off = struct.unpack_from("<II", raw, 12)
            bus_num = raw[28]
            bus_name = _BUS_TYPE_NAMES.get(bus_num, f"Bus{bus_num}")

            def _cstr(off: int) -> str:
                if 0 < off < len(raw):
                    end = raw.find(b"\x00", off)
                    chunk = raw[off:] if end == -1 else raw[off:end]
                    return chunk.decode("ascii", errors="ignore").strip()
                return ""

            vendor = _cstr(vendor_off)
            prod = _cstr(prod_off)
            name = " ".join(x for x in (vendor, prod) if x) or f"Disk {num}"

            sz = 0
            if readable:
                lb = ctypes.create_string_buffer(8)
                if k32.DeviceIoControl(
                    h, _IOCTL_DISK_GET_LENGTH_INFO, None, 0, lb, 8, ctypes.byref(ret), None
                ) and ret.value >= 8:
                    sz = struct.unpack("<Q", lb.raw)[0]

            is_cand = (
                include_all_non_os
                or removable
                or bus_num in (7, 12, 13, 0)
                or _looks_like_card_reader(name)
            )
            _log.debug(
                "tier3 disk %d: name=%r bus=%s(%d) removable=%s size=%d keep=%s",
                num, name, bus_name, bus_num, removable, sz, is_cand,
            )
            if not is_cand:
                continue
            if sz == 0 and readable:
                # Empty card-reader slot with no media inserted
                continue
            label = f"Disk {num}: {name} ({bus_name})" + (" [Admin needed for size]" if sz == 0 else "")
            out.append(TargetInfo(path=path, is_device=True, label=label, size=sz, bus_type=bus_name))
        finally:
            k32.CloseHandle(h)
    return out


def list_removable_disks(include_all_non_os: bool = False) -> List[TargetInfo]:
    """Enumerate removable USB/SD/MMC disks on Windows using a 3-tier detector.

    Tier 1: PowerShell Get-Disk (Storage module)
    Tier 2: PowerShell Get-CimInstance Win32_DiskDrive (catches MMC/SCSI/Unknown readers)
    Tier 3: Direct Win32 PhysicalDrive0..15 IOCTL probe (works without PowerShell/WMI)

    Boot/system/OS disks (including %SystemDrive%) are ALWAYS excluded.
    """
    if os.name != "nt":
        return []

    protected: set[int] = _get_os_disk_numbers_win32()
    found_by_num: Dict[int, TargetInfo] = {}

    # Tier 1: Get-Disk (query ALL disks so we can log them & track IsBoot/IsSystem)
    ps_tier1 = (
        "Get-Disk -ErrorAction Stop | "
        "Select-Object Number, FriendlyName, Size, @{N='BusType';E={[string]$_.BusType}}, "
        "IsBoot, IsSystem, @{N='Status';E={[string]$_.OperationalStatus}} | "
        "ConvertTo-Json -Compress"
    )
    tier1_ok = False
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_tier1],
            capture_output=True,
            text=True,
            timeout=25,
        )
        if res.returncode == 0 and res.stdout.strip():
            raw_json = json.loads(res.stdout)
            if isinstance(raw_json, dict):
                raw_json = [raw_json]
            tier1_ok = True
            for item in raw_json:
                num = int(item["Number"])
                is_boot = bool(item.get("IsBoot"))
                is_sys = bool(item.get("IsSystem"))
                if is_boot or is_sys:
                    protected.add(num)
                    _log.debug("tier1 skip disk %d (IsBoot=%s IsSystem=%s)", num, is_boot, is_sys)
                    continue
                if num in protected:
                    _log.debug("tier1 skip disk %d (hosts SystemDrive)", num)
                    continue
                sz = int(item.get("Size") or 0)
                name = str(item.get("FriendlyName") or f"Disk {num}").strip()
                bus = str(item.get("BusType") or "Unknown").strip()
                status = str(item.get("Status") or "").strip()
                is_cand = (
                    include_all_non_os
                    or bus.lower() in _REMOVABLE_BUS_NAMES
                    or _looks_like_card_reader(name)
                )
                _log.debug(
                    "tier1 disk %d: name=%r bus=%r size=%d status=%r keep=%s",
                    num, name, bus, sz, status, is_cand,
                )
                if is_cand and sz > 0:
                    extra = f", {status}" if status and status.lower() != "online" else ""
                    found_by_num[num] = TargetInfo(
                        path=rf"\\.\PhysicalDrive{num}",
                        is_device=True,
                        label=f"Disk {num}: {name} ({bus}{extra})",
                        size=sz,
                        bus_type=bus,
                    )
        else:
            err_txt = (res.stderr or "").strip()[:300]
            _log.warning("tier1 Get-Disk failed rc=%s stderr=%r", res.returncode, err_txt)
            if "invalid namespace" in err_txt.lower() or "invalid class" in err_txt.lower():
                global _WMI_BROKEN
                _WMI_BROKEN = True
    except Exception as exc:
        _log.warning("tier1 Get-Disk exception: %s", exc)

    # Tier 2: Win32_DiskDrive (catches readers Get-Disk misses or labels MMC/SCSI/Fixed)
    if not tier1_ok or not found_by_num or include_all_non_os:
        ps_tier2 = (
            "Get-CimInstance Win32_DiskDrive -ErrorAction Stop | "
            "Select-Object Index, Model, Caption, InterfaceType, MediaType, Size | "
            "ConvertTo-Json -Compress"
        )
        try:
            res2 = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_tier2],
                capture_output=True,
                text=True,
                timeout=25,
            )
            if res2.returncode == 0 and res2.stdout.strip():
                raw2 = json.loads(res2.stdout)
                if isinstance(raw2, dict):
                    raw2 = [raw2]
                for item in raw2:
                    num = int(item["Index"])
                    if num in protected or num in found_by_num:
                        continue
                    sz = int(item.get("Size") or 0)
                    name = str(item.get("Model") or item.get("Caption") or f"Disk {num}").strip()
                    iface = str(item.get("InterfaceType") or "Unknown").strip()
                    media = str(item.get("MediaType") or "").strip()
                    is_rem = "removable" in media.lower()
                    is_cand = (
                        include_all_non_os
                        or is_rem
                        or iface.lower() in _REMOVABLE_BUS_NAMES
                        or _looks_like_card_reader(name)
                    )
                    _log.debug(
                        "tier2 disk %d: name=%r iface=%r media=%r size=%d keep=%s",
                        num, name, iface, media, sz, is_cand,
                    )
                    if is_cand and sz > 0:
                        bus_tag = iface if iface and iface.lower() != "unknown" else ("Removable" if is_rem else "Disk")
                        found_by_num[num] = TargetInfo(
                            path=rf"\\.\PhysicalDrive{num}",
                            is_device=True,
                            label=f"Disk {num}: {name} ({bus_tag})",
                            size=sz,
                            bus_type=bus_tag,
                        )
            else:
                _log.warning("tier2 Win32_DiskDrive failed rc=%s stderr=%r", res2.returncode, (res2.stderr or "").strip()[:300])
        except Exception as exc:
            _log.warning("tier2 Win32_DiskDrive exception: %s", exc)

    # Tier 3: Pure Win32 IOCTL probe (if PowerShell/WMI returned nothing or failed)
    if not found_by_num or not tier1_ok:
        for t in _probe_disks_win32(protected, include_all_non_os=include_all_non_os):
            num = _get_windows_disk_numbers(t.path)
            if num is not None and num not in found_by_num:
                found_by_num[num] = t

    result = [found_by_num[k] for k in sorted(found_by_num)]
    _log.info("list_removable_disks(all=%s) protected=%s -> %d disk(s)", include_all_non_os, sorted(protected), len(result))
    return result


def _get_windows_disk_numbers(path: str) -> Optional[int]:
    m = re.match(r"^\\\\\.\\PhysicalDrive(\d+)$", path, re.IGNORECASE)
    return int(m.group(1)) if m else None


_WMI_BROKEN = False


def _get_disk_volume_paths_win32(disk_number: int) -> List[str]:
    """Enumerate all volume GUID paths on `disk_number` via pure Win32 (no PowerShell/WMI)."""
    import struct
    from ctypes import wintypes

    if os.name != "nt":
        return []
    k32 = _setup_win32_k32()
    k32.FindFirstVolumeW.restype = wintypes.HANDLE
    k32.FindFirstVolumeW.argtypes = [wintypes.LPWSTR, wintypes.DWORD]
    k32.FindNextVolumeW.restype = wintypes.BOOL
    k32.FindNextVolumeW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD]
    k32.FindVolumeClose.restype = wintypes.BOOL
    k32.FindVolumeClose.argtypes = [wintypes.HANDLE]

    buf = ctypes.create_unicode_buffer(512)
    vh = k32.FindFirstVolumeW(buf, len(buf))
    if not vh or vh == _INVALID_HANDLE_VALUE:
        return []
    matches: List[str] = []
    try:
        while True:
            vol_path = buf.value.rstrip("\\")
            h = k32.CreateFileW(vol_path, 0, 3, None, 3, 0, None)
            if h and h != _INVALID_HANDLE_VALUE:
                try:
                    out_buf = ctypes.create_string_buffer(256)
                    ret = wintypes.DWORD(0)
                    if k32.DeviceIoControl(
                        h, _IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS, None, 0,
                        out_buf, len(out_buf), ctypes.byref(ret), None,
                    ) and ret.value >= 12:
                        count = struct.unpack_from("<I", out_buf.raw, 0)[0]
                        for i in range(min(count, 8)):
                            off = 8 + i * 24
                            if off + 4 <= ret.value and struct.unpack_from("<I", out_buf.raw, off)[0] == disk_number:
                                matches.append(vol_path)
                                break
                finally:
                    k32.CloseHandle(h)
            if not k32.FindNextVolumeW(vh, buf, len(buf)):
                break
    finally:
        k32.FindVolumeClose(vh)
    return matches


def get_disk_volumes(disk_number: int) -> List[str]:
    """Return Windows drive letters currently mounted on a physical disk."""
    global _WMI_BROKEN
    if os.name != "nt":
        return []
    if _WMI_BROKEN:
        return []
    ps_cmd = (
        f"Get-Partition -DiskNumber {disk_number} -ErrorAction SilentlyContinue "
        "| Where-Object { $_.DriveLetter } | Select-Object -ExpandProperty DriveLetter"
    )
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if res.returncode != 0 and ("invalid namespace" in (res.stderr or "").lower() or "invalid class" in (res.stderr or "").lower()):
            _WMI_BROKEN = True
            return []
        return [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
    except Exception:
        return []


# Win32 constants for raw disk I/O
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_FILE_SHARE_READ = 0x00000001
_FILE_SHARE_WRITE = 0x00000002
_OPEN_EXISTING = 3
_FILE_FLAG_NO_BUFFERING = 0x20000000
_FILE_FLAG_WRITE_THROUGH = 0x80000000
_MEM_COMMIT = 0x1000
_MEM_RESERVE = 0x2000
_MEM_RELEASE = 0x8000
_PAGE_READWRITE = 0x04
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_FILE_BEGIN = 0
_ERROR_INVALID_FUNCTION = 1
_ERROR_WRITE_PROTECT = 19
_ERROR_INVALID_PARAMETER = 87


class WriteProtectError(PermissionError):
    """Raised explicitly when IOCTL_DISK_IS_WRITABLE reports ERROR_WRITE_PROTECT."""


class RawIOError(Exception):
    """Win32 raw disk I/O error (avoids Python turning errno=1 into PermissionError)."""

    def __init__(self, winerror: int, msg: str):
        super().__init__(f"[WinError {winerror}] {msg}")
        self.winerror = winerror
        self.errno = winerror

_FSCTL_LOCK_VOLUME = 0x00090018
_FSCTL_UNLOCK_VOLUME = 0x0009001C
_FSCTL_DISMOUNT_VOLUME = 0x00090020
_IOCTL_DISK_IS_WRITABLE = 0x00070024
_IOCTL_DISK_DELETE_DRIVE_LAYOUT = 0x0007C100
_IOCTL_DISK_UPDATE_PROPERTIES = 0x00070140
_IOCTL_STORAGE_QUERY_PROPERTY = 0x002D1400
_IOCTL_SCSI_PASS_THROUGH = 0x0004D004
_IOCTL_SCSI_PASS_THROUGH_DIRECT = 0x0004D014
_SCSI_IOCTL_DATA_OUT = 0
_SCSI_IOCTL_DATA_IN = 1
_SCSI_IOCTL_DATA_UNSPECIFIED = 2
_SCSI_SENSE_LEN = 32
_SCSI_MAX_CHUNK = 256 * 1024  # 256 KiB (512 sectors) - safe under Alcorlink's 512 KiB max_xfer


class _SCSI_PASS_THROUGH_DIRECT(ctypes.Structure):
    _fields_ = [
        ("Length", ctypes.c_uint16),
        ("ScsiStatus", ctypes.c_uint8),
        ("PathId", ctypes.c_uint8),
        ("TargetId", ctypes.c_uint8),
        ("Lun", ctypes.c_uint8),
        ("CdbLength", ctypes.c_uint8),
        ("SenseInfoLength", ctypes.c_uint8),
        ("DataIn", ctypes.c_uint8),
        ("DataTransferLength", ctypes.c_uint32),
        ("TimeOutValue", ctypes.c_uint32),
        ("DataBuffer", ctypes.c_void_p),
        ("SenseInfoOffset", ctypes.c_uint32),
        ("Cdb", ctypes.c_uint8 * 16),
    ]


class _SPTD_WITH_SENSE(ctypes.Structure):
    _fields_ = [
        ("sptd", _SCSI_PASS_THROUGH_DIRECT),
        ("SenseBuf", ctypes.c_uint8 * _SCSI_SENSE_LEN),
    ]


def _fmt_scsi_sense(sense: bytes) -> str:
    if len(sense) >= 14 and sense[0] in (0x70, 0x71):
        return f"SK={sense[2] & 0x0F:#x} ASC={sense[12]:#04x} ASCQ={sense[13]:#04x}"
    return sense[:16].hex()


class _OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ("Internal", ctypes.c_size_t),
        ("InternalHigh", ctypes.c_size_t),
        ("Offset", ctypes.c_uint32),
        ("OffsetHigh", ctypes.c_uint32),
        ("hEvent", ctypes.c_void_p),
    ]


def _get_disk_path(disk_number: int) -> Optional[str]:
    """Return Windows device interface path (e.g. \\\\?\\ampstor#...) for a disk."""
    if os.name != "nt" or _WMI_BROKEN:
        return None
    ps_cmd = f"(Get-Disk -Number {disk_number} -ErrorAction SilentlyContinue).Path"
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=10,
        )
        p = res.stdout.strip()
        return p if p.startswith("\\\\?\\") else None
    except Exception:
        return None


def _get_disk_volume_paths(disk_number: int) -> List[str]:
    """Return all volume device paths (drive letters AND unlettered Volume GUIDs) on a disk."""
    if os.name != "nt":
        return []
    # Pure Win32 first — works even when WMI/CIM is broken (and takes <2 ms)
    w32_vols = _get_disk_volume_paths_win32(disk_number)
    if _WMI_BROKEN:
        return w32_vols
    ps_cmd = (
        f"$p = Get-Partition -DiskNumber {disk_number} -ErrorAction SilentlyContinue; "
        "if ($p) { "
        "  $p | ForEach-Object { "
        "    if ($_.DriveLetter) { '\\\\.\\' + $_.DriveLetter + ':' }; "
        "    if ($_.AccessPaths) { $_.AccessPaths | ForEach-Object { $_.TrimEnd('\\') } } "
        "  } | Select-Object -Unique "
        "}"
    )
    out = list(w32_vols)
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=10,
        )
        for ln in res.stdout.splitlines():
            s = ln.strip()
            if (s.startswith("\\\\.\\") or s.startswith("\\\\?\\Volume{")) and s not in out:
                out.append(s)
    except Exception:
        pass
    return out


def _query_adapter_max_transfer(k32, handle) -> Optional[int]:
    """Query STORAGE_ADAPTER_DESCRIPTOR.MaximumTransferLength (bytes)."""
    import struct
    from ctypes import wintypes

    query = struct.pack("<III", 1, 0, 0)  # StorageAdapterProperty, PropertyStandardQuery
    out_buf = ctypes.create_string_buffer(64)
    ret = wintypes.DWORD(0)
    ok = k32.DeviceIoControl(
        handle,
        _IOCTL_STORAGE_QUERY_PROPERTY,
        query,
        len(query),
        out_buf,
        len(out_buf),
        ctypes.byref(ret),
        None,
    )
    if ok and ret.value >= 20:
        _, _, max_xfer, _, _ = struct.unpack_from("<IIIII", out_buf.raw, 0)
        if 512 <= max_xfer <= 64 * 1024 * 1024:
            return max_xfer
    return None


def _check_disk_writable(k32, handle) -> Tuple[bool, Optional[int]]:
    from ctypes import wintypes

    ret = wintypes.DWORD(0)
    ok = k32.DeviceIoControl(
        handle, _IOCTL_DISK_IS_WRITABLE, None, 0, None, 0, ctypes.byref(ret), None
    )
    if ok:
        return True, None
    return False, ctypes.get_last_error()


def _setup_win32_k32():
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    k32.SetFilePointerEx.restype = wintypes.BOOL
    k32.SetFilePointerEx.argtypes = [
        wintypes.HANDLE, ctypes.c_longlong, ctypes.POINTER(ctypes.c_longlong), wintypes.DWORD,
    ]
    k32.ReadFile.restype = wintypes.BOOL
    k32.ReadFile.argtypes = [
        wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
    ]
    k32.WriteFile.restype = wintypes.BOOL
    k32.WriteFile.argtypes = [
        wintypes.HANDLE, wintypes.LPCVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
    ]
    k32.DeviceIoControl.restype = wintypes.BOOL
    k32.DeviceIoControl.argtypes = [
        wintypes.HANDLE, wintypes.DWORD,
        wintypes.LPVOID, wintypes.DWORD,
        wintypes.LPVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
    ]
    k32.FlushFileBuffers.restype = wintypes.BOOL
    k32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.VirtualAlloc.restype = wintypes.LPVOID
    k32.VirtualAlloc.argtypes = [wintypes.LPVOID, ctypes.c_size_t, wintypes.DWORD, wintypes.DWORD]
    k32.VirtualFree.restype = wintypes.BOOL
    k32.VirtualFree.argtypes = [wintypes.LPVOID, ctypes.c_size_t, wintypes.DWORD]
    return k32


class WindowsRawDiskHandle:
    """Native Win32 raw I/O wrapper for `\\.\PhysicalDriveN` and device paths.

    Uses CreateFileW + VirtualAlloc + Lock/Dismount Volume + multi-strategy flags
    (unbuffered write-through -> write-through -> buffered -> exclusive -> OVERLAPPED)
    plus automatic chunk-size stepping and stale-layout clearing on stubborn USB/PCIe
    SD card readers (such as Alcorlink ampstor).
    """

    def __init__(
        self,
        path: str,
        writable: bool = False,
        size: int = 0,
        flags: Optional[int] = None,
        share_mode: int = _FILE_SHARE_READ | _FILE_SHARE_WRITE,
        use_overlapped_offset: bool = False,
        lock_volumes: bool = True,
        vol_paths_override: Optional[List[str]] = None,
    ):
        from ctypes import wintypes

        self.path = path
        self.writable = writable
        self.size = size
        self._pos = 0
        self._handle = None
        self._vol_handles: List[int] = []
        self._k32 = _setup_win32_k32()
        self._use_overlapped = use_overlapped_offset
        self._open_flags = (
            (_FILE_FLAG_WRITE_THROUGH | _FILE_FLAG_NO_BUFFERING) if flags is None else flags
        )
        self._max_xfer = RAW_CHUNK_SIZE
        self._aligned_buf_size = 4 * 1024 * 1024
        self._aligned_buf = self._k32.VirtualAlloc(
            None, self._aligned_buf_size, _MEM_COMMIT | _MEM_RESERVE, _PAGE_READWRITE
        )
        if not self._aligned_buf:
            err = ctypes.get_last_error()
            raise OSError(err, f"VirtualAlloc failed: {ctypes.FormatError(err)}")

        # Lock & dismount any mounted volumes (lettered or Volume GUID) before writing
        if writable and lock_volumes:
            if vol_paths_override is not None:
                vpaths = vol_paths_override
            else:
                disk_num = _get_windows_disk_numbers(path)
                vpaths = []
                if disk_num is not None:
                    vpaths = _get_disk_volume_paths(disk_num)
                    if not vpaths:
                        vpaths = [rf"\\.\{lt}:" for lt in get_disk_volumes(disk_num)]
                for vpath in vpaths:
                    vh = self._k32.CreateFileW(
                        vpath,
                        _GENERIC_READ | _GENERIC_WRITE,
                        _FILE_SHARE_READ | _FILE_SHARE_WRITE,
                        None,
                        _OPEN_EXISTING,
                        0,
                        None,
                    )
                    if vh and vh != _INVALID_HANDLE_VALUE:
                        ret = wintypes.DWORD(0)
                        locked = False
                        for _ in range(3):
                            if self._k32.DeviceIoControl(
                                vh, _FSCTL_LOCK_VOLUME, None, 0, None, 0, ctypes.byref(ret), None
                            ):
                                locked = True
                                break
                            time.sleep(0.25)
                        self._k32.DeviceIoControl(
                            vh, _FSCTL_DISMOUNT_VOLUME, None, 0, None, 0, ctypes.byref(ret), None
                        )
                        if locked:
                            self._vol_handles.append(vh)
                        else:
                            self._k32.CloseHandle(vh)
                        _log.debug(
                            "volume %s lock=%s dismount=attempted",
                            vpath, locked,
                        )

        access = _GENERIC_READ | (_GENERIC_WRITE if writable else 0)
        h = self._k32.CreateFileW(
            path,
            access,
            share_mode,
            None,
            _OPEN_EXISTING,
            self._open_flags,
            None,
        )
        if not h or h == _INVALID_HANDLE_VALUE:
            err = ctypes.get_last_error()
            if flags is None:
                # Fallback to buffered mode if driver rejects NO_BUFFERING / WRITE_THROUGH
                for fb_flags in (_FILE_FLAG_WRITE_THROUGH, 0):
                    h = self._k32.CreateFileW(
                        path, access, share_mode, None, _OPEN_EXISTING, fb_flags, None
                    )
                    if h and h != _INVALID_HANDLE_VALUE:
                        self._open_flags = fb_flags
                        break
            if not h or h == _INVALID_HANDLE_VALUE:
                err2 = ctypes.get_last_error()
                self._release_resources()
                raise OSError(
                    err2,
                    f"CreateFileW({path}) failed: {ctypes.FormatError(err2)} "
                    f"(initial: {ctypes.FormatError(err)})",
                )
        self._handle = h
        _log.info(
            "opened raw handle path=%s writable=%s flags=%#x share=%#x ov=%s size=%d",
            path, writable, self._open_flags, share_mode, use_overlapped_offset, size,
        )

        # Respect adapter maximum transfer length if reported by driver
        adapter_max = _query_adapter_max_transfer(self._k32, self._handle)
        _log.debug("adapter MaximumTransferLength=%s", adapter_max)
        if adapter_max and adapter_max < self._max_xfer:
            # Round down to sector multiple (minimum 512 bytes)
            self._max_xfer = max(SECTOR_SIZE, (adapter_max // SECTOR_SIZE) * SECTOR_SIZE)

        # Check write-protect status early when opening writable
        if writable:
            ok_w, w_err = _check_disk_writable(self._k32, self._handle)
            _log.debug("IOCTL_DISK_IS_WRITABLE ok=%s err=%s", ok_w, w_err)
            if not ok_w and w_err == _ERROR_WRITE_PROTECT:
                self._release_resources()
                raise WriteProtectError(
                    "SD card or card reader is WRITE-PROTECTED (check the physical Lock switch "
                    "on the adapter, or the card may have locked itself read-only)."
                )

    def delete_drive_layout(self) -> Tuple[bool, Optional[int]]:
        """Clear stale partition table (like diskpart clean) via IOCTL_DISK_DELETE_DRIVE_LAYOUT."""
        from ctypes import wintypes

        if not self.writable or not self._handle:
            return False, None
        ret = wintypes.DWORD(0)
        ok = self._k32.DeviceIoControl(
            self._handle, _IOCTL_DISK_DELETE_DRIVE_LAYOUT, None, 0, None, 0, ctypes.byref(ret), None
        )
        err = None if ok else ctypes.get_last_error()
        self._k32.DeviceIoControl(
            self._handle, _IOCTL_DISK_UPDATE_PROPERTIES, None, 0, None, 0, ctypes.byref(ret), None
        )
        return bool(ok), err

    def try_lock_self(self) -> bool:
        from ctypes import wintypes

        ret = wintypes.DWORD(0)
        ok = self._k32.DeviceIoControl(
            self._handle, _FSCTL_LOCK_VOLUME, None, 0, None, 0, ctypes.byref(ret), None
        )
        if ok:
            self._k32.DeviceIoControl(
                self._handle, _FSCTL_DISMOUNT_VOLUME, None, 0, None, 0, ctypes.byref(ret), None
            )
        return bool(ok)

    def _ensure_buf(self, size: int) -> None:
        if size <= self._aligned_buf_size:
            return
        new_sz = ((size + 4095) // 4096) * 4096
        new_buf = self._k32.VirtualAlloc(None, new_sz, _MEM_COMMIT | _MEM_RESERVE, _PAGE_READWRITE)
        if not new_buf:
            err = ctypes.get_last_error()
            raise OSError(err, f"VirtualAlloc({new_sz}) failed: {ctypes.FormatError(err)}")
        self._k32.VirtualFree(self._aligned_buf, 0, _MEM_RELEASE)
        self._aligned_buf = new_buf
        self._aligned_buf_size = new_sz

    def _win_seek(self, pos: int) -> None:
        new_pos = ctypes.c_longlong(0)
        if not self._k32.SetFilePointerEx(self._handle, pos, ctypes.byref(new_pos), _FILE_BEGIN):
            err = ctypes.get_last_error()
            raise OSError(err, f"SetFilePointerEx({pos}) failed: {ctypes.FormatError(err)}")

    def _make_overlapped(self, pos: int) -> _OVERLAPPED:
        ov = _OVERLAPPED()
        ov.Offset = pos & 0xFFFFFFFF
        ov.OffsetHigh = (pos >> 32) & 0xFFFFFFFF
        return ov

    def _win_read_aligned(self, aligned_start: int, aligned_len: int) -> bytes:
        from ctypes import wintypes

        self._ensure_buf(min(aligned_len, self._max_xfer))
        out = bytearray()
        done = 0
        while done < aligned_len:
            take = min(self._max_xfer, aligned_len - done)
            cur_off = aligned_start + done
            got = wintypes.DWORD(0)
            if self._use_overlapped:
                ov = self._make_overlapped(cur_off)
                ok = self._k32.ReadFile(self._handle, self._aligned_buf, take, ctypes.byref(got), ctypes.byref(ov))
            else:
                self._win_seek(cur_off)
                ok = self._k32.ReadFile(self._handle, self._aligned_buf, take, ctypes.byref(got), None)
            if not ok:
                err = ctypes.get_last_error()
                if err in (_ERROR_INVALID_PARAMETER, _ERROR_INVALID_FUNCTION) and self._max_xfer > SECTOR_SIZE:
                    self._max_xfer = max(SECTOR_SIZE, self._max_xfer // 2)
                    continue
                raise RawIOError(err, f"ReadFile failed at offset {cur_off}: {ctypes.FormatError(err)}")
            if got.value == 0:
                break
            out.extend(ctypes.string_at(self._aligned_buf, got.value))
            done += got.value
        return bytes(out)

    def _win_write_aligned(self, aligned_start: int, data: bytes) -> int:
        from ctypes import wintypes

        total = len(data)
        self._ensure_buf(min(total, self._max_xfer))
        done = 0
        while done < total:
            take = min(self._max_xfer, total - done)
            cur_off = aligned_start + done
            ctypes.memmove(self._aligned_buf, bytes(data[done : done + take]), take)
            wrote = wintypes.DWORD(0)
            if self._use_overlapped:
                ov = self._make_overlapped(cur_off)
                ok = self._k32.WriteFile(self._handle, self._aligned_buf, take, ctypes.byref(wrote), ctypes.byref(ov))
            else:
                self._win_seek(cur_off)
                ok = self._k32.WriteFile(self._handle, self._aligned_buf, take, ctypes.byref(wrote), None)
            if not ok:
                err = ctypes.get_last_error()
                if err in (_ERROR_INVALID_PARAMETER, _ERROR_INVALID_FUNCTION) and self._max_xfer > SECTOR_SIZE:
                    old_x = self._max_xfer
                    self._max_xfer = max(SECTOR_SIZE, self._max_xfer // 2)
                    _log.debug("WriteFile err=%d at off=%d, stepping chunk %d -> %d", err, cur_off, old_x, self._max_xfer)
                    continue
                _log.warning("WriteFile failed path=%s off=%d len=%d err=%d (%s)", self.path, cur_off, take, err, ctypes.FormatError(err).strip())
                raise RawIOError(err, f"WriteFile failed at offset {cur_off}: {ctypes.FormatError(err)}")
            if wrote.value == 0:
                raise OSError(f"WriteFile wrote 0 bytes at offset {cur_off}.")
            done += wrote.value
        return done

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            new_pos = offset
        elif whence == 1:
            new_pos = self._pos + offset
        elif whence == 2:
            if self.size <= 0:
                raise OSError("Unknown raw disk size for SEEK_END.")
            new_pos = self.size + offset
        else:
            raise ValueError(f"Invalid whence: {whence}")
        if new_pos < 0:
            raise ValueError(f"Negative seek offset: {new_pos}")
        self._pos = new_pos
        return self._pos

    def read(self, n: int = -1) -> bytes:
        if n == 0:
            return b""
        if n < 0:
            n = max(0, self.size - self._pos) if self.size else SECTOR_SIZE
        aligned_start = (self._pos // SECTOR_SIZE) * SECTOR_SIZE
        delta = self._pos - aligned_start
        total_need = delta + n
        aligned_len = ((total_need + SECTOR_SIZE - 1) // SECTOR_SIZE) * SECTOR_SIZE
        raw = self._win_read_aligned(aligned_start, aligned_len)
        out = raw[delta : delta + n]
        self._pos += len(out)
        return out

    def write(self, data: bytes) -> int:
        if not self.writable:
            raise OSError("Raw disk opened read-only.")
        if not data:
            return 0
        n = len(data)
        aligned_start = (self._pos // SECTOR_SIZE) * SECTOR_SIZE
        delta = self._pos - aligned_start
        if delta == 0 and (n % SECTOR_SIZE == 0):
            written = self._win_write_aligned(aligned_start, data)
            self._pos += written
            return written

        # Read-modify-write boundary sectors so non-aligned writes stay valid
        total_span = delta + n
        aligned_len = ((total_span + SECTOR_SIZE - 1) // SECTOR_SIZE) * SECTOR_SIZE
        buf = bytearray(self._win_read_aligned(aligned_start, aligned_len))
        if len(buf) < aligned_len:
            buf.extend(b"\x00" * (aligned_len - len(buf)))
        buf[delta : delta + n] = data
        self._win_write_aligned(aligned_start, bytes(buf))
        self._pos += n
        return n

    def flush(self) -> None:
        if self.writable and self._handle:
            self._k32.FlushFileBuffers(self._handle)

    def _release_resources(self) -> None:
        from ctypes import wintypes

        if self._handle:
            if self.writable:
                self._k32.FlushFileBuffers(self._handle)
                ret = wintypes.DWORD(0)
                self._k32.DeviceIoControl(
                    self._handle, _IOCTL_DISK_UPDATE_PROPERTIES, None, 0, None, 0, ctypes.byref(ret), None
                )
            self._k32.CloseHandle(self._handle)
            self._handle = None
        for vh in self._vol_handles:
            ret = wintypes.DWORD(0)
            self._k32.DeviceIoControl(vh, _FSCTL_UNLOCK_VOLUME, None, 0, None, 0, ctypes.byref(ret), None)
            self._k32.CloseHandle(vh)
        self._vol_handles.clear()
        if self._aligned_buf:
            self._k32.VirtualFree(self._aligned_buf, 0, _MEM_RELEASE)
            self._aligned_buf = None

    def close(self) -> None:
        self._release_resources()

    def __enter__(self) -> "WindowsRawDiskHandle":
        return self

    def __exit__(self, *args) -> None:
        self.close()


class ScsiPassThroughDiskHandle:
    """Raw Windows disk reader/writer using IOCTL_SCSI_PASS_THROUGH_DIRECT (READ/WRITE(10)).

    Bypasses broken miniport/disk.sys IRP_MJ_WRITE handlers (like Alcorlink ampstor
    PCIe SD card readers that return ERROR_INVALID_FUNCTION on WriteFile).
    """

    def __init__(
        self,
        path: str,
        writable: bool = False,
        size: int = 0,
        vol_paths_override: Optional[List[str]] = None,
    ):
        from ctypes import wintypes

        self.path = path
        self.writable = writable
        self.size = size
        self._pos = 0
        self._handle = None
        self._vol_handles: List[int] = []
        self._k32 = _setup_win32_k32()
        self._max_xfer = _SCSI_MAX_CHUNK
        self._aligned_buf_size = 512 * 1024
        self._aligned_buf = self._k32.VirtualAlloc(
            None, self._aligned_buf_size, _MEM_COMMIT | _MEM_RESERVE, _PAGE_READWRITE
        )
        if not self._aligned_buf:
            err = ctypes.get_last_error()
            raise RawIOError(err, f"VirtualAlloc failed: {ctypes.FormatError(err)}")

        if writable:
            if vol_paths_override is not None:
                vpaths = vol_paths_override
            else:
                disk_num = _get_windows_disk_numbers(path)
                vpaths = []
                if disk_num is not None:
                    vpaths = _get_disk_volume_paths(disk_num)
                    if not vpaths:
                        vpaths = [rf"\\.\{lt}:" for lt in get_disk_volumes(disk_num)]
            for vpath in vpaths:
                vh = self._k32.CreateFileW(
                    vpath,
                    _GENERIC_READ | _GENERIC_WRITE,
                    _FILE_SHARE_READ | _FILE_SHARE_WRITE,
                    None,
                    _OPEN_EXISTING,
                    0,
                    None,
                )
                if vh and vh != _INVALID_HANDLE_VALUE:
                    ret = wintypes.DWORD(0)
                    locked = False
                    for _ in range(3):
                        if self._k32.DeviceIoControl(
                            vh, _FSCTL_LOCK_VOLUME, None, 0, None, 0, ctypes.byref(ret), None
                        ):
                            locked = True
                            break
                        time.sleep(0.25)
                    self._k32.DeviceIoControl(
                        vh, _FSCTL_DISMOUNT_VOLUME, None, 0, None, 0, ctypes.byref(ret), None
                    )
                    if locked:
                        self._vol_handles.append(vh)
                    else:
                        self._k32.CloseHandle(vh)
                    _log.debug("SCSI volume %s lock=%s dismount=attempted", vpath, locked)

        access = _GENERIC_READ | (_GENERIC_WRITE if writable else 0)
        h = self._k32.CreateFileW(
            path,
            access,
            _FILE_SHARE_READ | _FILE_SHARE_WRITE,
            None,
            _OPEN_EXISTING,
            0,
            None,
        )
        if not h or h == _INVALID_HANDLE_VALUE:
            err = ctypes.get_last_error()
            self._release_resources()
            raise RawIOError(err, f"CreateFileW({path}) failed: {ctypes.FormatError(err)}")
        self._handle = h

        adapter_max = _query_adapter_max_transfer(self._k32, self._handle)
        if adapter_max and adapter_max < self._max_xfer:
            self._max_xfer = max(SECTOR_SIZE, (adapter_max // SECTOR_SIZE) * SECTOR_SIZE)
        # Keep safe margin below adapter max transfer (e.g. 256 KiB when max_xfer=512 KiB)
        if adapter_max and self._max_xfer == adapter_max and adapter_max > 64 * 1024:
            self._max_xfer = max(SECTOR_SIZE, ((adapter_max // 2) // SECTOR_SIZE) * SECTOR_SIZE)
        _log.info(
            "opened SCSI pass-through handle path=%s writable=%s adapter_max=%s chunk=%d",
            path, writable, adapter_max, self._max_xfer,
        )

        if writable:
            ok_w, w_err = _check_disk_writable(self._k32, self._handle)
            _log.debug("SCSI IOCTL_DISK_IS_WRITABLE ok=%s err=%s", ok_w, w_err)
            if not ok_w and w_err == _ERROR_WRITE_PROTECT:
                self._release_resources()
                raise WriteProtectError(
                    "SD card or card reader is WRITE-PROTECTED (check the physical Lock switch)."
                )

    def _scsi_cmd_rw(self, opcode: int, lba: int, block_count: int, data_in: int, buf_ptr: int) -> Tuple[bool, int, int, str]:
        from ctypes import wintypes

        if lba < 0 or lba > 0xFFFFFFFF:
            raise RawIOError(_ERROR_INVALID_PARAMETER, f"LBA out of 32-bit WRITE(10) range: {lba}")
        if block_count <= 0 or block_count > 0xFFFF:
            raise RawIOError(_ERROR_INVALID_PARAMETER, f"Invalid SCSI block count: {block_count}")

        ws = _SPTD_WITH_SENSE()
        ctypes.memset(ctypes.byref(ws), 0, ctypes.sizeof(ws))
        s = ws.sptd
        s.Length = ctypes.sizeof(_SCSI_PASS_THROUGH_DIRECT)
        s.CdbLength = 10
        s.SenseInfoLength = _SCSI_SENSE_LEN
        s.DataIn = data_in
        s.DataTransferLength = block_count * SECTOR_SIZE
        s.TimeOutValue = 30
        s.DataBuffer = buf_ptr
        s.SenseInfoOffset = _SPTD_WITH_SENSE.SenseBuf.offset
        s.Cdb[0] = opcode
        s.Cdb[2] = (lba >> 24) & 0xFF
        s.Cdb[3] = (lba >> 16) & 0xFF
        s.Cdb[4] = (lba >> 8) & 0xFF
        s.Cdb[5] = lba & 0xFF
        s.Cdb[7] = (block_count >> 8) & 0xFF
        s.Cdb[8] = block_count & 0xFF

        ret = wintypes.DWORD(0)
        ok = self._k32.DeviceIoControl(
            self._handle,
            _IOCTL_SCSI_PASS_THROUGH_DIRECT,
            ctypes.byref(ws),
            ctypes.sizeof(ws),
            ctypes.byref(ws),
            ctypes.sizeof(ws),
            ctypes.byref(ret),
            None,
        )
        err = 0 if ok else ctypes.get_last_error()
        return bool(ok), err, s.ScsiStatus, _fmt_scsi_sense(bytes(ws.SenseBuf))

    def _scsi_sync_cache(self) -> None:
        from ctypes import wintypes

        ws = _SPTD_WITH_SENSE()
        ctypes.memset(ctypes.byref(ws), 0, ctypes.sizeof(ws))
        s = ws.sptd
        s.Length = ctypes.sizeof(_SCSI_PASS_THROUGH_DIRECT)
        s.CdbLength = 10
        s.SenseInfoLength = _SCSI_SENSE_LEN
        s.DataIn = _SCSI_IOCTL_DATA_UNSPECIFIED
        s.DataTransferLength = 0
        s.TimeOutValue = 15
        s.SenseInfoOffset = _SPTD_WITH_SENSE.SenseBuf.offset
        s.Cdb[0] = 0x35  # SYNCHRONIZE CACHE (10)
        ret = wintypes.DWORD(0)
        self._k32.DeviceIoControl(
            self._handle,
            _IOCTL_SCSI_PASS_THROUGH_DIRECT,
            ctypes.byref(ws),
            ctypes.sizeof(ws),
            ctypes.byref(ws),
            ctypes.sizeof(ws),
            ctypes.byref(ret),
            None,
        )

    def _read_aligned_blocks(self, start_lba: int, total_blocks: int) -> bytes:
        out = bytearray()
        done_blocks = 0
        while done_blocks < total_blocks:
            max_blocks = max(1, self._max_xfer // SECTOR_SIZE)
            nblocks = min(max_blocks, total_blocks - done_blocks)
            ok, err, st, sense = self._scsi_cmd_rw(
                0x28, start_lba + done_blocks, nblocks, _SCSI_IOCTL_DATA_IN, self._aligned_buf
            )
            if not ok or st != 0:
                if nblocks > 1 and (err in (_ERROR_INVALID_PARAMETER, _ERROR_INVALID_FUNCTION) or st != 0):
                    old_x = self._max_xfer
                    self._max_xfer = max(SECTOR_SIZE, self._max_xfer // 2)
                    _log.debug("SCSI READ(10) err=%d scsi=%d sense=%s, stepping %d -> %d", err, st, sense, old_x, self._max_xfer)
                    continue
                raise RawIOError(err or st, f"SCSI READ(10) failed at LBA {start_lba + done_blocks}: err={err} scsi={st} sense={sense}")
            out.extend(ctypes.string_at(self._aligned_buf, nblocks * SECTOR_SIZE))
            done_blocks += nblocks
        return bytes(out)

    def _write_aligned_blocks(self, start_lba: int, data: bytes) -> int:
        total_blocks = len(data) // SECTOR_SIZE
        done_blocks = 0
        while done_blocks < total_blocks:
            max_blocks = max(1, self._max_xfer // SECTOR_SIZE)
            nblocks = min(max_blocks, total_blocks - done_blocks)
            byte_off = done_blocks * SECTOR_SIZE
            byte_len = nblocks * SECTOR_SIZE
            ctypes.memmove(self._aligned_buf, bytes(data[byte_off : byte_off + byte_len]), byte_len)
            ok, err, st, sense = self._scsi_cmd_rw(
                0x2A, start_lba + done_blocks, nblocks, _SCSI_IOCTL_DATA_OUT, self._aligned_buf
            )
            if not ok or st != 0:
                if nblocks > 1 and (err in (_ERROR_INVALID_PARAMETER, _ERROR_INVALID_FUNCTION) or st != 0):
                    old_x = self._max_xfer
                    self._max_xfer = max(SECTOR_SIZE, self._max_xfer // 2)
                    _log.debug("SCSI WRITE(10) err=%d scsi=%d sense=%s, stepping %d -> %d", err, st, sense, old_x, self._max_xfer)
                    continue
                _log.warning("SCSI WRITE(10) failed at LBA %d blocks=%d err=%d scsi=%d sense=%s", start_lba + done_blocks, nblocks, err, st, sense)
                raise RawIOError(err or st, f"SCSI WRITE(10) failed at LBA {start_lba + done_blocks}: err={err} scsi={st} sense={sense}")
            done_blocks += nblocks
        return total_blocks * SECTOR_SIZE

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            new_pos = offset
        elif whence == 1:
            new_pos = self._pos + offset
        elif whence == 2:
            if self.size <= 0:
                raise OSError("Unknown raw disk size for SEEK_END.")
            new_pos = self.size + offset
        else:
            raise ValueError(f"Invalid whence: {whence}")
        if new_pos < 0:
            raise ValueError(f"Negative seek offset: {new_pos}")
        self._pos = new_pos
        return self._pos

    def read(self, n: int = -1) -> bytes:
        if n == 0:
            return b""
        if n < 0:
            n = max(0, self.size - self._pos) if self.size else SECTOR_SIZE
        aligned_start = (self._pos // SECTOR_SIZE) * SECTOR_SIZE
        delta = self._pos - aligned_start
        total_need = delta + n
        total_blocks = (total_need + SECTOR_SIZE - 1) // SECTOR_SIZE
        raw = self._read_aligned_blocks(aligned_start // SECTOR_SIZE, total_blocks)
        out = raw[delta : delta + n]
        self._pos += len(out)
        return out

    def write(self, data: bytes) -> int:
        if not self.writable:
            raise OSError("SCSI disk handle opened read-only.")
        if not data:
            return 0
        n = len(data)
        aligned_start = (self._pos // SECTOR_SIZE) * SECTOR_SIZE
        delta = self._pos - aligned_start
        if delta == 0 and (n % SECTOR_SIZE == 0):
            written = self._write_aligned_blocks(aligned_start // SECTOR_SIZE, data)
            self._pos += written
            return written

        total_span = delta + n
        total_blocks = (total_span + SECTOR_SIZE - 1) // SECTOR_SIZE
        buf = bytearray(self._read_aligned_blocks(aligned_start // SECTOR_SIZE, total_blocks))
        buf[delta : delta + n] = data
        self._write_aligned_blocks(aligned_start // SECTOR_SIZE, bytes(buf))
        self._pos += n
        return n

    def flush(self) -> None:
        if self.writable and self._handle:
            self._scsi_sync_cache()

    def _release_resources(self) -> None:
        from ctypes import wintypes

        if self._handle:
            if self.writable:
                self._scsi_sync_cache()
                ret = wintypes.DWORD(0)
                self._k32.DeviceIoControl(
                    self._handle, _IOCTL_DISK_UPDATE_PROPERTIES, None, 0, None, 0, ctypes.byref(ret), None
                )
            self._k32.CloseHandle(self._handle)
            self._handle = None
        for vh in self._vol_handles:
            ret = wintypes.DWORD(0)
            self._k32.DeviceIoControl(vh, _FSCTL_UNLOCK_VOLUME, None, 0, None, 0, ctypes.byref(ret), None)
            self._k32.CloseHandle(vh)
        self._vol_handles.clear()
        if self._aligned_buf:
            self._k32.VirtualFree(self._aligned_buf, 0, _MEM_RELEASE)
            self._aligned_buf = None

    def close(self) -> None:
        self._release_resources()

    def __enter__(self) -> "ScsiPassThroughDiskHandle":
        return self

    def __exit__(self, *args) -> None:
        self.close()


_SCSI_READER_KEYWORDS = (
    "ampstor", "realtek", "pcie", "alcor", "card reader", "bayhub", "o2micro", "genesys",
)
_SCSI_PREF_CACHE: Dict[str, bool] = {}


def _prefers_scsi_passthrough(device_path: str, label: str = "") -> bool:
    """Return True for SD/PCIe card readers known to reject raw WriteFile (err=1)."""
    lbl_low = label.lower()
    if any(k in lbl_low for k in _SCSI_READER_KEYWORDS):
        return True
    key = device_path.lower()
    if key in _SCSI_PREF_CACHE:
        return _SCSI_PREF_CACHE[key]
    res = any(k in key for k in _SCSI_READER_KEYWORDS)
    if not res:
        disk_num = _get_windows_disk_numbers(device_path)
        if disk_num is not None:
            dpath = _get_disk_path(disk_num)
            res = bool(dpath and any(k in dpath.lower() for k in _SCSI_READER_KEYWORDS))
    _SCSI_PREF_CACHE[key] = res
    return res


class _AutoFailoverDiskHandle:
    """Starts with WindowsRawDiskHandle and transparently switches to
    ScsiPassThroughDiskHandle if WriteFile fails with WinError 1 or 87."""

    def __init__(self, path: str, size: int):
        self.path = path
        self.size = size
        self._pos = 0
        self._inner = WindowsRawDiskHandle(path, writable=True, size=size)
        self._using_scsi = False

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = 0) -> int:
        self._pos = self._inner.seek(offset, whence)
        return self._pos

    def read(self, n: int = -1) -> bytes:
        data = self._inner.read(n)
        self._pos = self._inner.tell()
        return data

    def write(self, data: bytes) -> int:
        try:
            n = self._inner.write(data)
            self._pos = self._inner.tell()
            return n
        except RawIOError as exc:
            if self._using_scsi or exc.winerror not in (_ERROR_INVALID_FUNCTION, _ERROR_INVALID_PARAMETER):
                raise
            _log.warning(
                "WriteFile failed (%s) on %s; auto-switching to SCSI WRITE(10) pass-through!",
                exc, self.path,
            )
            saved_pos = self._pos
            self._inner.close()
            self._inner = ScsiPassThroughDiskHandle(self.path, writable=True, size=self.size)
            self._using_scsi = True
            self._inner.seek(saved_pos)
            n = self._inner.write(data)
            self._pos = self._inner.tell()
            return n

    def flush(self) -> None:
        self._inner.flush()

    def close(self) -> None:
        self._inner.close()

    def __enter__(self) -> "_AutoFailoverDiskHandle":
        return self

    def __exit__(self, *args) -> None:
        self.close()


def open_target(target: TargetInfo, writable: bool = False):
    """Open either a regular image file or a Windows PhysicalDrive safely.

    Automatically uses ScsiPassThroughDiskHandle (SCSI WRITE(10)) for Alcorlink
    ampstor, Realtek PCIe, and similar card readers—and auto-fails over to SCSI
    pass-through if any other reader rejects WriteFile with WinError 1 or 87.
    """
    if target.is_device:
        if os.name == "nt" and writable and not is_admin():
            raise PermissionError(
                "Writing to a physical SD card requires running RD36 Tools as Administrator."
            )
        if os.name == "nt" and writable:
            if _prefers_scsi_passthrough(target.path, target.label):
                _log.debug(
                    "open_target using ScsiPassThroughDiskHandle for %s (%s)",
                    target.path, target.label,
                )
                return ScsiPassThroughDiskHandle(target.path, writable=True, size=target.size)
            return _AutoFailoverDiskHandle(target.path, size=target.size)
        return WindowsRawDiskHandle(target.path, writable=False, size=target.size)
    mode = "r+b" if writable else "rb"
    return open(target.path, mode)


def inspect_target(target: TargetInfo) -> Tuple[DiskLayout, Optional[Tuple[int, int, int]]]:
    """Return (DiskLayout, (total, used, free) of GAMES or None)."""
    with open_target(target, writable=False) as fh:
        layout = parse_disk_layout(fh, total_size=target.size)
        games_space = None
        gp = layout.get_partition("GAMES")
        if gp is not None:
            vol = FAT32Volume(fh, gp.offset, gp.size, writable=False)
            games_space = vol.space_info()
        return layout, games_space


def stream_copy(
    src_fh: BinaryIO,
    dst_fh: BinaryIO,
    total_bytes: int,
    src_offset: int = 0,
    dst_offset: int = 0,
    compute_sha256: bool = False,
    progress_cb: Optional[Callable[[int, int, float], None]] = None,
    chunk_size: int = CHUNK_SIZE,
) -> Optional[str]:
    hasher = hashlib.sha256() if compute_sha256 else None
    src_fh.seek(src_offset)
    dst_fh.seek(dst_offset)
    copied = 0
    t0 = time.monotonic()
    last_cb = 0.0
    while copied < total_bytes:
        take = min(chunk_size, total_bytes - copied)
        data = src_fh.read(take)
        if not data:
            raise IOError(f"Unexpected EOF after {copied:,} of {total_bytes:,} bytes.")
        dst_fh.write(data)
        if hasher:
            hasher.update(data)
        copied += len(data)
        now = time.monotonic()
        if progress_cb and (now - last_cb >= 0.1 or copied == total_bytes):
            speed = copied / max(now - t0, 1e-6)
            progress_cb(copied, total_bytes, speed)
            last_cb = now
    dst_fh.flush()
    return hasher.hexdigest() if hasher else None


def backup_target(
    target: TargetInfo,
    dest_img_path: str,
    compute_sha256: bool = True,
    progress_cb: Optional[Callable[[int, int, float], None]] = None,
) -> Tuple[int, Optional[str]]:
    """Create a raw sector-by-sector .img backup (and optional .sha256 sidecar)."""
    os.makedirs(os.path.dirname(os.path.abspath(dest_img_path)), exist_ok=True)
    with open_target(target, writable=False) as src, open(dest_img_path, "wb") as dst:
        digest = stream_copy(
            src,
            dst,
            target.size,
            compute_sha256=compute_sha256,
            progress_cb=progress_cb,
            chunk_size=RAW_CHUNK_SIZE if target.is_device else CHUNK_SIZE,
        )
    if digest:
        with open(dest_img_path + ".sha256", "w", encoding="ascii") as sf:
            sf.write(f"{digest}  {os.path.basename(dest_img_path)}\n")
    return target.size, digest


def _probe_and_open_flash_handle(
    device: TargetInfo,
    first_chunk: bytes,
    status_cb: Optional[Callable[[str], None]] = None,
    prefer_scsi: bool = False,
):
    """Try multiple Win32 raw-disk open/write modes, preferring SCSI WRITE(10) on ampstor."""
    disk_num = _get_windows_disk_numbers(device.path)
    paths = [device.path]
    dpath: Optional[str] = None
    cached_vpaths: List[str] = []
    if disk_num is not None:
        dpath = _get_disk_path(disk_num)
        if dpath and dpath not in paths:
            paths.append(dpath)
        cached_vpaths = _get_disk_volume_paths(disk_num)
        if not cached_vpaths:
            cached_vpaths = [rf"\\.\{lt}:" for lt in get_disk_volumes(disk_num)]

    # Alcorlink ampstor, Realtek PCIe, and similar SD readers intermittently fail WriteFile (err=1),
    # whereas IOCTL_SCSI_PASS_THROUGH_DIRECT WRITE(10) is rock-solid.
    prefers_scsi = _prefers_scsi_passthrough(device.path, device.label) or bool(dpath and "ampstor" in dpath.lower())
    use_scsi_first = prefer_scsi or prefers_scsi
    _log.info("flash probe paths=%s prefers_scsi=%s use_scsi_first=%s", paths, prefers_scsi, use_scsi_first)

    attempts: List[str] = []
    probe_len = (len(first_chunk) // SECTOR_SIZE) * SECTOR_SIZE
    probe_data = first_chunk[:probe_len]

    def _try_scsi():
        for p in paths:
            sh: Optional[ScsiPassThroughDiskHandle] = None
            try:
                sh = ScsiPassThroughDiskHandle(
                    p,
                    writable=True,
                    size=device.size,
                    vol_paths_override=cached_vpaths,
                )
                sh.seek(0)
                sh.write(probe_data)
                msg = f"Using raw mode: SCSI WRITE(10) pass-through (chunk={format_bytes(sh._max_xfer)}) on {p}"
                if status_cb:
                    status_cb(msg)
                _log.info("flash probe SUCCEEDED: path=%s mode=SCSI_SPTD_WRITE10 chunk=%d", p, sh._max_xfer)
                return sh
            except WriteProtectError as exc:
                _log.error("SCSI flash probe write-protected: %s", exc)
                if sh:
                    sh.close()
                raise
            except Exception as exc:
                if sh:
                    sh.close()
                _log.warning("SCSI flash probe FAILED: path=%s err=%s", p, exc)
                attempts.append(f"{p} [SCSI WRITE(10)]: {exc}")
        return None

    if use_scsi_first:
        res = _try_scsi()
        if res is not None:
            return res

    # Fast WriteFile strategies (for standard USB readers, or fallback if SCSI unavailable)
    if not prefer_scsi:
        fast_strategies = [
            ("write-through+unbuffered", _FILE_FLAG_WRITE_THROUGH | _FILE_FLAG_NO_BUFFERING, _FILE_SHARE_READ | _FILE_SHARE_WRITE, False),
            ("buffered (Win32DiskImager mode)", 0, _FILE_SHARE_READ | _FILE_SHARE_WRITE, False),
            ("buffered + OVERLAPPED offset", 0, _FILE_SHARE_READ | _FILE_SHARE_WRITE, True),
        ]
        for p in paths:
            for label, flags, share, use_ov in fast_strategies:
                h: Optional[WindowsRawDiskHandle] = None
                try:
                    h = WindowsRawDiskHandle(
                        p,
                        writable=True,
                        size=device.size,
                        flags=flags,
                        share_mode=share,
                        use_overlapped_offset=use_ov,
                        vol_paths_override=cached_vpaths,
                    )
                    h.try_lock_self()
                    h.seek(0)
                    h.write(probe_data)
                    if status_cb:
                        status_cb(f"Using raw mode: {label} (chunk={format_bytes(h._max_xfer)}) on {p}")
                    _log.info("flash probe SUCCEEDED: path=%s mode=%s chunk=%d", p, label, h._max_xfer)
                    return h
                except WriteProtectError as exc:
                    _log.error("flash probe write-protected: %s", exc)
                    if h:
                        h.close()
                    raise
                except Exception as exc:
                    if h:
                        h.close()
                    _log.warning("flash probe FAILED: path=%s mode=%s err=%s", p, label, exc)
                    attempts.append(f"{p} [{label}]: {exc}")

    if not use_scsi_first:
        res = _try_scsi()
        if res is not None:
            return res

    detail = "\n    ".join(attempts)
    _log.error("all flash probe strategies failed on %s", device.path)
    raise OSError(
        "All Win32 raw-write strategies (including SCSI WRITE(10)) failed on this SD card reader:\n    "
        + detail
    )


def flash_image_to_device(
    src_img_path: str,
    device: TargetInfo,
    progress_cb: Optional[Callable[[int, int, float], None]] = None,
    status_cb: Optional[Callable[[str], None]] = None,
) -> int:
    """Write a raw .img file to a removable SD card device."""
    if not device.is_device:
        raise ValueError("Destination must be a physical removable device.")
    img_size = os.path.getsize(src_img_path)
    if img_size > device.size:
        raise ValueError(
            f"Image ({format_bytes(img_size)}) is larger than SD card ({format_bytes(device.size)})."
        )
    if os.name == "nt" and not is_admin():
        raise PermissionError("Flashing an SD card requires Administrator privileges.")
    with open(src_img_path, "rb") as src:
        if os.name == "nt":
            first_chunk = src.read(min(RAW_CHUNK_SIZE, img_size))
            if not first_chunk:
                raise IOError("Source image is empty.")
            last_logged_pct = -10

            def _wrapped_cb(done_b: int, total_b: int, speed: float) -> None:
                nonlocal last_logged_pct
                pct = int((done_b * 100) / max(total_b, 1))
                if pct >= last_logged_pct + 10 or done_b == total_b:
                    last_logged_pct = (pct // 10) * 10
                    _log.info("flash progress: %d%% (%d/%d bytes) %.1f MB/s", pct, done_b, total_b, speed / (1024 * 1024))
                if progress_cb:
                    progress_cb(done_b, total_b, speed)

            def _write_with_handle(dst, start_off: int) -> None:
                if start_off > 0 and progress_cb:
                    progress_cb(start_off, img_size, 0.0)
                rem = img_size - start_off
                if rem > 0:
                    csz = max(SECTOR_SIZE, min(RAW_CHUNK_SIZE, dst._max_xfer))
                    stream_copy(
                        src,
                        dst,
                        rem,
                        src_offset=start_off,
                        dst_offset=start_off,
                        progress_cb=lambda d, _t, sp: _wrapped_cb(start_off + d, img_size, sp),
                        chunk_size=csz,
                    )
                else:
                    dst.flush()

            def _verify_samples(dst) -> None:
                if status_cb:
                    status_cb("Verifying written MBR, TFGPT001, and GAMES boot sector...")
                # Verify sectors 0-1, 0x100000 (2048), and 0x8a100000 (GAMES VBR if within img)
                check_offsets = [0, 0x100000, 0x8A100000]
                for off in check_offsets:
                    if off + 1024 > img_size:
                        continue
                    src.seek(off)
                    expected = src.read(1024)
                    dst.seek(off)
                    got = dst.read(1024)
                    if got != expected:
                        _log.error("Post-flash readback mismatch at offset %#x!", off)
                        raise IOError(
                            f"Post-flash verification FAILED at offset {off:#x}: SD card data does not match source image!"
                        )
                _log.info("Post-flash readback verification PASSED across sample offsets.")

            already = (len(first_chunk) // SECTOR_SIZE) * SECTOR_SIZE
            dst = _probe_and_open_flash_handle(device, first_chunk, status_cb=status_cb)
            used_scsi = isinstance(dst, ScsiPassThroughDiskHandle)
            try:
                try:
                    _write_with_handle(dst, already)
                except Exception as exc:
                    if used_scsi:
                        raise
                    _log.warning("WriteFile failed mid-stream (%s); failing over to SCSI WRITE(10) from offset 0...", exc)
                    if status_cb:
                        status_cb(f"WriteFile failed mid-stream ({exc}); switching to SCSI WRITE(10)...")
                    dst.close()
                    dst = _probe_and_open_flash_handle(device, first_chunk, status_cb=status_cb, prefer_scsi=True)
                    used_scsi = True
                    _write_with_handle(dst, already)
                _verify_samples(dst)
            finally:
                dst.close()
        else:
            with open_target(device, writable=True) as dst:
                stream_copy(src, dst, img_size, progress_cb=progress_cb, chunk_size=RAW_CHUNK_SIZE)
    return img_size


def extract_games_slice(
    target: TargetInfo,
    out_path: str,
    progress_cb: Optional[Callable[[int, int, float], None]] = None,
) -> Tuple[int, int]:
    """Extract raw GAMES FAT32 partition into a standalone .img for OSFMount."""
    with open_target(target, writable=False) as src:
        layout = parse_disk_layout(src, total_size=target.size)
        gp = layout.get_partition("GAMES")
        if gp is None:
            raise ValueError("No GAMES partition found.")
        with open(out_path, "wb") as dst:
            stream_copy(src, dst, gp.size, src_offset=gp.offset, progress_cb=progress_cb)
        return gp.offset, gp.size


def inject_games_slice(
    slice_path: str,
    target: TargetInfo,
    progress_cb: Optional[Callable[[int, int, float], None]] = None,
) -> Tuple[int, int]:
    """Write a modified standalone GAMES FAT32 .img back into the exact partition slot."""
    slice_size = os.path.getsize(slice_path)
    with open_target(target, writable=True) as dst:
        layout = parse_disk_layout(dst, total_size=target.size)
        gp = layout.get_partition("GAMES")
        if gp is None:
            raise ValueError("No GAMES partition found in target.")
        if slice_size != gp.size:
            raise ValueError(
                f"GAMES slice size mismatch: got {slice_size:,} bytes, expected {gp.size:,} bytes."
            )
        # Sanity-check FAT32 header in slice before writing
        with open(slice_path, "rb") as chk:
            _ = FAT32Volume(chk, 0, slice_size, writable=False)
        with open(slice_path, "rb") as src:
            stream_copy(src, dst, gp.size, dst_offset=gp.offset, progress_cb=progress_cb)
        return gp.offset, gp.size


def toggle_target_gpt(target: TargetInfo, to_standard: bool) -> DiskLayout:
    with open_target(target, writable=True) as fh:
        return toggle_gpt_signature(fh, to_standard=to_standard, total_size=target.size)


# ---------------------------------------------------------------------------
# EmulationStation gamelist.xml & config helpers
# ---------------------------------------------------------------------------


def detect_image_subdir(vol: FAT32Volume, system_name: str) -> str:
    """Detect the existing screenshot/boxart subdir for a system, else 'downloaded_images'."""
    sys_ent = vol.resolve(f"roms/{system_name}")
    if sys_ent is None or not sys_ent.is_dir:
        return "downloaded_images"
    existing = {e.name.lower(): e.name for e in vol.list_dir(sys_ent.first_cluster) if e.is_dir}
    for cand in IMAGE_DIR_CANDIDATES:
        if cand in existing:
            return existing[cand]
    return "downloaded_images"


def load_gamelist(vol: FAT32Volume, system_name: str) -> Tuple[Optional[ET.ElementTree], Dict[str, ET.Element]]:
    """Parse `roms/<sys>/gamelist.xml` if present. Returns (tree, {norm_rel_path: <game>})."""
    path = f"roms/{system_name}/gamelist.xml"
    ent = vol.resolve(path)
    if ent is None or ent.is_dir:
        root = ET.Element("gameList")
        return ET.ElementTree(root), {}
    raw = vol.read_file(path)
    try:
        root = ET.fromstring(raw.decode("utf-8", errors="replace"))
    except ET.ParseError:
        root = ET.Element("gameList")
        return ET.ElementTree(root), {}
    tree = ET.ElementTree(root)
    mapping: Dict[str, ET.Element] = {}
    for g in root.findall("game"):
        p_el = g.find("path")
        if p_el is not None and p_el.text:
            mapping[_norm_xml_path(p_el.text)] = g
    return tree, mapping


def _norm_xml_path(p: str) -> str:
    s = p.strip().replace("\\", "/")
    if s.startswith("./"):
        s = s[2:]
    return s.lower()


def save_gamelist(vol: FAT32Volume, system_name: str, tree: ET.ElementTree) -> None:
    root = tree.getroot()
    try:
        ET.indent(tree, space="\t")
    except AttributeError:
        pass
    xml_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"
    vol.write_file(f"roms/{system_name}/gamelist.xml", xml_bytes, overwrite=True)


def pretty_title_from_filename(filename: str) -> str:
    stem = os.path.splitext(filename)[0]
    cleaned = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", stem).strip()
    return cleaned or stem


def upsert_gamelist_entry(
    tree: ET.ElementTree,
    mapping: Dict[str, ET.Element],
    rel_rom_path: str,
    title: Optional[str] = None,
    rel_image_path: Optional[str] = None,
) -> None:
    rel_norm = _norm_xml_path(rel_rom_path)
    disp_path = rel_rom_path if rel_rom_path.startswith("./") else f"./{rel_rom_path}"
    game = mapping.get(rel_norm)
    if game is None:
        game = ET.SubElement(tree.getroot(), "game")
        p_el = ET.SubElement(game, "path")
        p_el.text = disp_path
        n_el = ET.SubElement(game, "name")
        n_el.text = title or pretty_title_from_filename(os.path.basename(rel_rom_path))
        mapping[rel_norm] = game
    elif title:
        n_el = game.find("name")
        if n_el is None:
            n_el = ET.SubElement(game, "name")
        n_el.text = title

    if rel_image_path:
        img_disp = rel_image_path if rel_image_path.startswith("./") else f"./{rel_image_path}"
        i_el = game.find("image")
        if i_el is None:
            i_el = ET.SubElement(game, "image")
        i_el.text = img_disp


def remove_gamelist_entry(
    tree: ET.ElementTree,
    mapping: Dict[str, ET.Element],
    rel_rom_path: str,
) -> bool:
    rel_norm = _norm_xml_path(rel_rom_path)
    game = mapping.pop(rel_norm, None)
    if game is not None:
        tree.getroot().remove(game)
        return True
    return False


def read_es_settings(fh, layout: DiskLayout) -> Dict[str, str]:
    """Read key-value pairs from `rootfs/preinstall/es_settings.cfg`."""
    rp = layout.get_partition("rootfs")
    if rp is None:
        return {}
    rvol = FAT32Volume(fh, rp.offset, rp.size, writable=False)
    ent = rvol.resolve("preinstall/es_settings.cfg")
    if ent is None:
        return {}
    raw = rvol.read_file("preinstall/es_settings.cfg").decode("utf-8", errors="replace")
    root = ET.fromstring(raw)
    out: Dict[str, str] = {}
    for child in root:
        name = child.attrib.get("name")
        val = child.attrib.get("value", "")
        if name:
            out[name] = val
    return out


def write_es_settings(fh, layout: DiskLayout, updates: Dict[str, str]) -> None:
    rp = layout.get_partition("rootfs")
    if rp is None:
        raise ValueError("No rootfs partition found.")
    rvol = FAT32Volume(fh, rp.offset, rp.size, writable=True)
    path = "preinstall/es_settings.cfg"
    ent = rvol.resolve(path)
    if ent is not None:
        raw = rvol.read_file(path).decode("utf-8", errors="replace")
        root = ET.fromstring(raw)
    else:
        root = ET.Element("config")

    existing = {c.attrib.get("name"): c for c in root if "name" in c.attrib}
    for k, v in updates.items():
        if k in existing:
            existing[k].attrib["value"] = v
        else:
            ET.SubElement(root, "string", {"name": k, "value": v})
    tree = ET.ElementTree(root)
    try:
        ET.indent(tree, space="  ")
    except AttributeError:
        pass
    xml_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"
    rvol.write_file(path, xml_bytes, overwrite=True)
