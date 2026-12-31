"""RD36 Tools - Pure-Python GPT (TFGPT001/EFI PART) and FAT32 read/write engine.

Designed specifically for RD36_V1.2 Allwinner R36S clone SD cards and raw .img
backups, where the protective MBR ends in 0x5446 ('TF') and the GPT signature is
'TFGPT001' instead of 'EFI PART'.

Supports reading and safely mutating FAT32 volumes inside a fixed byte range
(offset, size) of either a regular file or a raw Windows PhysicalDrive device
without ever modifying the TFGPT001 / 5446 boot headers.
"""

from __future__ import annotations

import dataclasses
import datetime
import io
import os
import re
import struct
import zlib
from typing import BinaryIO, Callable, Dict, Iterable, List, Optional, Tuple

from rd36_log import get_logger

_log = get_logger("fat32")

SECTOR_SIZE = 512
MBR_SIG_TF = b"\x54\x46"
MBR_SIG_STD = b"\x55\xaa"
GPT_SIG_TF = b"TFGPT001"
GPT_SIG_STD = b"EFI PART"

FAT32_EOC = 0x0FFFFFFF
FAT32_EOC_MIN = 0x0FFFFFF8
FAT32_MASK = 0x0FFFFFFF

ATTR_READ_ONLY = 0x01
ATTR_HIDDEN = 0x02
ATTR_SYSTEM = 0x04
ATTR_VOLUME_ID = 0x08
ATTR_DIRECTORY = 0x10
ATTR_ARCHIVE = 0x20
ATTR_LFN = 0x0F

INVALID_SHORT_CHARS = set(' +.,;=[]"*/:<>?\\|')
INVALID_WIN_CHARS = set('<>:"/\\|?*')


class FAT32Error(Exception):
    """Raised on FAT32 parsing, validation, or allocation errors."""


class PartitionTableError(Exception):
    """Raised when no valid TFGPT001 or standard GPT partition table is found."""


@dataclasses.dataclass
class PartitionInfo:
    index: int
    name: str
    first_lba: int
    last_lba: int
    offset: int
    size: int
    attributes: int
    type_guid: bytes
    unique_guid: bytes

    @property
    def sector_count(self) -> int:
        return self.last_lba - self.first_lba + 1


@dataclasses.dataclass
class DiskLayout:
    total_size: int
    total_sectors: int
    mbr_sig: bytes
    primary_gpt_sig: bytes
    backup_gpt_sig: bytes
    primary_gpt_lba: int
    backup_gpt_lba: int
    entries_lba: int
    entry_count: int
    entry_size: int
    header_size: int
    primary_crc_ok: bool
    backup_crc_ok: bool
    entries_crc_ok: bool
    partitions: List[PartitionInfo]

    @property
    def is_rd36(self) -> bool:
        return self.primary_gpt_sig == GPT_SIG_TF

    def get_partition(self, name: str) -> Optional[PartitionInfo]:
        low = name.lower()
        for p in self.partitions:
            if p.name.lower() == low:
                return p
        return None


def _gpt_header_crc(raw_header: bytes, header_size: int) -> int:
    buf = bytearray(raw_header[:header_size])
    buf[16:20] = b"\x00\x00\x00\x00"
    return zlib.crc32(buf) & 0xFFFFFFFF


def _get_stream_size(fh: BinaryIO, hint_size: Optional[int] = None) -> int:
    if hint_size is not None and hint_size > 0:
        return hint_size
    cur = fh.tell()
    try:
        fh.seek(0, io.SEEK_END)
        size = fh.tell()
        if size > 0:
            return size
    except OSError:
        pass
    finally:
        fh.seek(cur)
    raise PartitionTableError("Unable to determine disk/image size.")


def parse_disk_layout(fh: BinaryIO, total_size: Optional[int] = None) -> DiskLayout:
    """Parse a TFGPT001 or standard EFI PART GPT table from an open stream."""
    size = _get_stream_size(fh, total_size)
    total_sectors = size // SECTOR_SIZE
    if total_sectors < 4:
        raise PartitionTableError("Image/device is too small to contain a GPT.")

    fh.seek(0)
    mbr = fh.read(SECTOR_SIZE)
    if len(mbr) < SECTOR_SIZE:
        raise PartitionTableError("Could not read sector 0 (MBR).")
    mbr_sig = mbr[510:512]

    fh.seek(SECTOR_SIZE)
    lba1 = fh.read(SECTOR_SIZE)
    if len(lba1) < SECTOR_SIZE:
        raise PartitionTableError("Could not read sector 1 (primary GPT header).")

    primary_sig = lba1[0:8]
    if primary_sig not in (GPT_SIG_TF, GPT_SIG_STD):
        raise PartitionTableError(
            f"No TFGPT001 or EFI PART GPT signature at LBA 1 (found {primary_sig!r})."
        )

    header_size, stored_hcrc = struct.unpack("<II", lba1[12:20])
    if header_size < 92 or header_size > SECTOR_SIZE:
        raise PartitionTableError(f"Invalid GPT header size: {header_size}.")
    primary_crc_ok = _gpt_header_crc(lba1, header_size) == stored_hcrc

    cur_lba, bak_lba = struct.unpack("<QQ", lba1[24:40])
    entries_lba, entry_count, entry_size, stored_ecrc = struct.unpack("<QIII", lba1[72:92])

    bak_sig = b""
    bak_crc_ok = False
    if 0 < bak_lba < total_sectors:
        fh.seek(bak_lba * SECTOR_SIZE)
        bak_raw = fh.read(SECTOR_SIZE)
        if len(bak_raw) == SECTOR_SIZE:
            bak_sig = bak_raw[0:8]
            bak_hsz, bak_stored_crc = struct.unpack("<II", bak_raw[12:20])
            if 92 <= bak_hsz <= SECTOR_SIZE:
                bak_crc_ok = _gpt_header_crc(bak_raw, bak_hsz) == bak_stored_crc

    entries_bytes = entry_count * entry_size
    read_len = ((entries_bytes + SECTOR_SIZE - 1) // SECTOR_SIZE) * SECTOR_SIZE
    fh.seek(entries_lba * SECTOR_SIZE)
    raw_entries = fh.read(read_len)[:entries_bytes]
    entries_crc_ok = (zlib.crc32(raw_entries) & 0xFFFFFFFF) == stored_ecrc

    partitions: List[PartitionInfo] = []
    for i in range(entry_count):
        ent = raw_entries[i * entry_size : (i + 1) * entry_size]
        if len(ent) < 128:
            break
        tguid = ent[0:16]
        if tguid == b"\x00" * 16:
            continue
        uguid = ent[16:32]
        slba, elba, attrs = struct.unpack("<QQQ", ent[32:56])
        name = ent[56:128].decode("utf-16le", errors="ignore").rstrip("\x00")
        p_off = slba * SECTOR_SIZE
        p_sz = (elba - slba + 1) * SECTOR_SIZE
        partitions.append(
            PartitionInfo(
                index=i + 1,
                name=name,
                first_lba=slba,
                last_lba=elba,
                offset=p_off,
                size=p_sz,
                attributes=attrs,
                type_guid=tguid,
                unique_guid=uguid,
            )
        )

    return DiskLayout(
        total_size=size,
        total_sectors=total_sectors,
        mbr_sig=mbr_sig,
        primary_gpt_sig=primary_sig,
        backup_gpt_sig=bak_sig,
        primary_gpt_lba=cur_lba,
        backup_gpt_lba=bak_lba,
        entries_lba=entries_lba,
        entry_count=entry_count,
        entry_size=entry_size,
        header_size=header_size,
        primary_crc_ok=primary_crc_ok,
        backup_crc_ok=bak_crc_ok,
        entries_crc_ok=entries_crc_ok,
        partitions=partitions,
    )


def toggle_gpt_signature(fh: BinaryIO, to_standard: bool, total_size: Optional[int] = None) -> DiskLayout:
    """Safely switch MBR & primary/backup GPT signatures between TFGPT001 and EFI PART.

    Updates header CRC32s so the resulting GPT is valid either way.
    """
    layout = parse_disk_layout(fh, total_size)
    new_mbr = MBR_SIG_STD if to_standard else MBR_SIG_TF
    new_gpt = GPT_SIG_STD if to_standard else GPT_SIG_TF

    # Update MBR signature at offset 510..512
    fh.seek(0)
    mbr = bytearray(fh.read(SECTOR_SIZE))
    mbr[510:512] = new_mbr
    fh.seek(0)
    fh.write(mbr)

    # Update primary GPT header
    fh.seek(layout.primary_gpt_lba * SECTOR_SIZE)
    prim = bytearray(fh.read(SECTOR_SIZE))
    prim[0:8] = new_gpt
    struct.pack_into("<I", prim, 16, _gpt_header_crc(prim, layout.header_size))
    fh.seek(layout.primary_gpt_lba * SECTOR_SIZE)
    fh.write(prim)

    # Update backup GPT header if valid location
    if 0 < layout.backup_gpt_lba < layout.total_sectors:
        fh.seek(layout.backup_gpt_lba * SECTOR_SIZE)
        bak = bytearray(fh.read(SECTOR_SIZE))
        if bak[0:8] in (GPT_SIG_TF, GPT_SIG_STD):
            bak[0:8] = new_gpt
            bak_hsz = struct.unpack("<I", bak[12:16])[0]
            if 92 <= bak_hsz <= SECTOR_SIZE:
                struct.pack_into("<I", bak, 16, _gpt_header_crc(bak, bak_hsz))
                fh.seek(layout.backup_gpt_lba * SECTOR_SIZE)
                fh.write(bak)

    fh.flush()
    return parse_disk_layout(fh, total_size)


# ---------------------------------------------------------------------------
# FAT32 helpers
# ---------------------------------------------------------------------------


def _dos_now() -> Tuple[int, int]:
    now = datetime.datetime.now()
    year = max(1980, min(2107, now.year))
    time_val = ((now.hour & 0x1F) << 11) | ((now.minute & 0x3F) << 5) | ((now.second // 2) & 0x1F)
    date_val = (((year - 1980) & 0x7F) << 9) | ((now.month & 0x0F) << 5) | (now.day & 0x1F)
    return time_val, date_val


def _lfn_checksum(short_name_11: bytes) -> int:
    s = 0
    for b in short_name_11:
        s = (((s & 1) << 7) | (s >> 1)) + b
        s &= 0xFF
    return s


def _needs_lfn(name: str) -> bool:
    if name in (".", ".."):
        return False
    try:
        raw = name.encode("ascii")
    except UnicodeEncodeError:
        return True
    if any(c in INVALID_SHORT_CHARS for c in name):
        return True
    if name.startswith(".") or name.endswith(".") or name.endswith(" "):
        return True
    if name.count(".") > 1:
        return True
    if "." in name:
        base, ext = name.rsplit(".", 1)
    else:
        base, ext = name, ""
    if len(base) == 0 or len(base) > 8 or len(ext) > 3:
        return True
    # Preserve lowercase / mixed case via LFN
    if raw.decode("ascii") != raw.decode("ascii").upper():
        return True
    return False


def _sanitize_short_component(text: str) -> str:
    out = []
    for ch in text.upper():
        if ord(ch) < 0x20 or ord(ch) > 0x7E or ch in INVALID_SHORT_CHARS:
            if ch not in (" ", "."):
                out.append("_")
        else:
            out.append(ch)
    return "".join(out)


def _generate_short_name(name: str, existing_short: set[bytes]) -> bytes:
    stripped = name.strip(" .")
    if "." in stripped:
        base_raw, ext_raw = stripped.rsplit(".", 1)
    else:
        base_raw, ext_raw = stripped, ""

    base = _sanitize_short_component(base_raw)
    ext = _sanitize_short_component(ext_raw)[:3]
    if not base:
        base = "FILE"

    if not _needs_lfn(name):
        cand = base[:8].ljust(8).encode("ascii") + ext.ljust(3).encode("ascii")
        if cand not in existing_short:
            return cand

    # First try clean basis without tail if ASCII & short & no invalid chars
    clean_base = base[:8]
    for n in range(1, 1000000):
        tail = f"~{n}"
        prefix = clean_base[: 8 - len(tail)]
        cand_str = (prefix + tail).ljust(8) + ext.ljust(3)
        cand = cand_str.encode("ascii")
        if cand not in existing_short:
            return cand
    raise FAT32Error(f"Could not generate unique 8.3 short name for {name!r}.")


def _build_lfn_entries(name: str, short_11: bytes) -> List[bytes]:
    """Return LFN directory entries in on-disk order (last sequence first)."""
    chk = _lfn_checksum(short_11)
    utf16 = name.encode("utf-16le") + b"\x00\x00"
    # Pad to multiple of 26 bytes (13 UTF-16LE chars) with 0xFFFF
    rem = len(utf16) % 26
    if rem:
        utf16 += b"\xff" * (26 - rem)
    # Trim trailing extra null-padded word pair? No, 1 NUL + rest 0xFF is standard.
    count = len(utf16) // 26
    entries: List[bytes] = []
    for seq in range(count, 0, -1):
        ord_byte = seq | (0x40 if seq == count else 0x00)
        chunk = utf16[(seq - 1) * 26 : seq * 26]
        ent = struct.pack(
            "<B10sBBB12sH4s",
            ord_byte,
            chunk[0:10],
            ATTR_LFN,
            0,
            chk,
            chunk[10:22],
            0,
            chunk[22:26],
        )
        entries.append(ent)
    return entries


def _build_short_entry(
    short_11: bytes,
    attr: int,
    first_cluster: int,
    file_size: int,
    time_val: Optional[int] = None,
    date_val: Optional[int] = None,
) -> bytes:
    if time_val is None or date_val is None:
        time_val, date_val = _dos_now()
    hi = (first_cluster >> 16) & 0xFFFF
    lo = first_cluster & 0xFFFF
    return struct.pack(
        "<11sBBBHHHHHHHI",
        short_11,
        attr,
        0,  # NTRes
        0,  # CrtTimeTenth
        time_val,
        date_val,
        date_val,
        hi,
        time_val,
        date_val,
        lo,
        file_size & 0xFFFFFFFF,
    )


def _decode_short_name(raw11: bytes, ntres: int = 0) -> str:
    base_b = raw11[0:8]
    if base_b[0] == 0x05:
        base_b = b"\xe5" + base_b[1:]
    base = base_b.decode("cp437", errors="replace").rstrip(" ")
    ext = raw11[8:11].decode("cp437", errors="replace").rstrip(" ")
    if ntres & 0x08:
        base = base.lower()
    if ntres & 0x10:
        ext = ext.lower()
    return f"{base}.{ext}" if ext else base


def sanitize_filename(name: str) -> str:
    out = "".join("_" if c in INVALID_WIN_CHARS or ord(c) < 0x20 else c for c in name)
    return out.strip(" .") or "unnamed"


@dataclasses.dataclass
class DirEntry:
    name: str
    short_raw: bytes
    attr: int
    first_cluster: int
    size: int
    # Exact slot indices (32-byte units) inside the directory's flattened cluster data
    slot_indices: List[int]
    parent_cluster: int

    @property
    def is_dir(self) -> bool:
        return bool(self.attr & ATTR_DIRECTORY)

    @property
    def is_volume_label(self) -> bool:
        return bool(self.attr & ATTR_VOLUME_ID)

    @property
    def is_dot(self) -> bool:
        return self.name in (".", "..")


class FAT32Volume:
    """In-place FAT32 reader/writer operating on a byte slice of an open stream."""

    def __init__(self, fh: BinaryIO, offset: int, size: int, writable: bool = False):
        self.fh = fh
        self.offset = offset
        self.size = size
        self.writable = writable

        # Read BPB
        self._seek(0)
        bpb = self.fh.read(SECTOR_SIZE)
        if len(bpb) < SECTOR_SIZE or bpb[510:512] != b"\x55\xaa":
            raise FAT32Error(f"Missing FAT32 boot signature at offset {offset:#x}.")

        self.bytes_per_sector = struct.unpack("<H", bpb[11:13])[0]
        self.sectors_per_cluster = bpb[13]
        self.reserved_sectors = struct.unpack("<H", bpb[14:16])[0]
        self.num_fats = bpb[16]
        self.root_entry_count = struct.unpack("<H", bpb[17:19])[0]
        tot16 = struct.unpack("<H", bpb[19:21])[0]
        tot32 = struct.unpack("<I", bpb[32:36])[0]
        self.total_sectors = tot32 if tot32 else tot16
        fatsz16 = struct.unpack("<H", bpb[22:24])[0]
        fatsz32 = struct.unpack("<I", bpb[36:40])[0]
        self.sectors_per_fat = fatsz32 if fatsz32 else fatsz16
        self.root_cluster = struct.unpack("<I", bpb[44:48])[0]
        self.fsinfo_sector = struct.unpack("<H", bpb[48:50])[0]
        self.backup_boot_sector = struct.unpack("<H", bpb[50:52])[0]
        self.volume_label = bpb[71:82].decode("ascii", errors="replace").rstrip(" ")
        fs_type = bpb[82:90]
        if self.root_entry_count != 0 or fatsz16 != 0 or not fs_type.startswith(b"FAT32"):
            raise FAT32Error(f"Volume at offset {offset:#x} is not FAT32 (type={fs_type!r}).")
        if self.bytes_per_sector == 0 or self.sectors_per_cluster == 0:
            raise FAT32Error("Invalid FAT32 geometry.")

        self.cluster_size = self.bytes_per_sector * self.sectors_per_cluster
        self.fat_bytes = self.sectors_per_fat * self.bytes_per_sector
        self.fat_offsets = [
            (self.reserved_sectors + i * self.sectors_per_fat) * self.bytes_per_sector
            for i in range(self.num_fats)
        ]
        self.data_offset = (
            self.reserved_sectors + self.num_fats * self.sectors_per_fat
        ) * self.bytes_per_sector
        data_sectors = self.total_sectors - self.reserved_sectors - self.num_fats * self.sectors_per_fat
        self.total_clusters = data_sectors // self.sectors_per_cluster
        self.max_cluster = 2 + self.total_clusters - 1

        # Load FAT1 into memory as bytearray for fast lookups and safe dirty-sector writes
        self._seek(self.fat_offsets[0])
        self._fat_raw = bytearray(self.fh.read(self.fat_bytes))
        self._dirty_fat_sectors: set[int] = set()

        # Load FSInfo
        self.has_fsinfo = False
        self.free_clusters = 0
        self.next_free = 2
        self._load_fsinfo()

    # -- Low-level I/O (sector-aligned safe for Windows raw disks) ----------

    def _seek(self, rel_offset: int) -> None:
        self.fh.seek(self.offset + rel_offset)

    def _cluster_offset(self, cluster: int) -> int:
        if cluster < 2 or cluster > self.max_cluster:
            raise FAT32Error(f"Cluster out of range: {cluster} (max {self.max_cluster}).")
        return self.data_offset + (cluster - 2) * self.cluster_size

    def _read_cluster(self, cluster: int) -> bytes:
        self._seek(self._cluster_offset(cluster))
        data = self.fh.read(self.cluster_size)
        if len(data) != self.cluster_size:
            raise FAT32Error(f"Short read at cluster {cluster}.")
        return data

    def _write_cluster(self, cluster: int, data: bytes) -> None:
        self._ensure_writable()
        if len(data) != self.cluster_size:
            raise FAT32Error("Cluster write length mismatch.")
        self._seek(self._cluster_offset(cluster))
        self.fh.write(data)

    def _ensure_writable(self) -> None:
        if not self.writable:
            raise FAT32Error("Volume is opened read-only.")

    def _load_fsinfo(self) -> None:
        if self.fsinfo_sector == 0 or self.fsinfo_sector >= self.reserved_sectors:
            return
        self._seek(self.fsinfo_sector * self.bytes_per_sector)
        buf = self.fh.read(self.bytes_per_sector)
        if len(buf) >= 512 and buf[0:4] == b"RRaA" and buf[484:488] == b"rrAa" and buf[508:512] == b"\x00\x00\x55\xaa":
            self.has_fsinfo = True
            self.free_clusters, self.next_free = struct.unpack("<II", buf[488:496])
            if self.free_clusters == 0xFFFFFFFF or self.free_clusters > self.total_clusters:
                self.free_clusters = self.count_free_clusters()
            if self.next_free < 2 or self.next_free > self.max_cluster:
                self.next_free = 2

    def _write_fsinfo(self) -> None:
        if not self.has_fsinfo:
            return
        self._ensure_writable()
        pos = self.fsinfo_sector * self.bytes_per_sector
        self._seek(pos)
        buf = bytearray(self.fh.read(self.bytes_per_sector))
        struct.pack_into("<II", buf, 488, self.free_clusters, self.next_free)
        self._seek(pos)
        self.fh.write(bytes(buf))

    # -- FAT table operations -----------------------------------------------

    def get_fat_entry(self, cluster: int) -> int:
        pos = cluster * 4
        return struct.unpack_from("<I", self._fat_raw, pos)[0] & FAT32_MASK

    def _set_fat_entry(self, cluster: int, value: int) -> None:
        pos = cluster * 4
        old = struct.unpack_from("<I", self._fat_raw, pos)[0]
        # Preserve top 4 reserved bits per FAT32 spec
        new = (old & 0xF0000000) | (value & FAT32_MASK)
        struct.pack_into("<I", self._fat_raw, pos, new)
        self._dirty_fat_sectors.add(pos // self.bytes_per_sector)

    def flush(self) -> None:
        """Flush all dirty FAT sectors to every FAT copy and update FSInfo."""
        if not self.writable:
            return
        if self._dirty_fat_sectors:
            bps = self.bytes_per_sector
            for sec in sorted(self._dirty_fat_sectors):
                chunk = bytes(self._fat_raw[sec * bps : (sec + 1) * bps])
                for fat_off in self.fat_offsets:
                    self._seek(fat_off + sec * bps)
                    self.fh.write(chunk)
            self._dirty_fat_sectors.clear()
        self._write_fsinfo()
        self.fh.flush()

    def count_free_clusters(self) -> int:
        free = 0
        raw = self._fat_raw
        for c in range(2, self.max_cluster + 1):
            if (struct.unpack_from("<I", raw, c * 4)[0] & FAT32_MASK) == 0:
                free += 1
        return free

    def space_info(self) -> Tuple[int, int, int]:
        """Return (total_bytes, used_bytes, free_bytes)."""
        free_c = self.free_clusters if self.has_fsinfo else self.count_free_clusters()
        total_b = self.total_clusters * self.cluster_size
        free_b = free_c * self.cluster_size
        return total_b, total_b - free_b, free_b

    def get_chain(self, start_cluster: int, max_len: Optional[int] = None) -> List[int]:
        if start_cluster == 0:
            return []
        chain: List[int] = []
        seen: set[int] = set()
        c = start_cluster
        limit = max_len if max_len is not None else self.total_clusters + 1
        while 2 <= c < FAT32_EOC_MIN:
            if c > self.max_cluster:
                raise FAT32Error(f"Cluster chain points past end of volume: {c}.")
            if c in seen:
                raise FAT32Error(f"Loop detected in cluster chain at cluster {c}.")
            if len(chain) >= limit:
                raise FAT32Error(f"Cluster chain exceeded expected length at {c}.")
            seen.add(c)
            chain.append(c)
            c = self.get_fat_entry(c)
        return chain

    def _allocate_clusters(self, count: int) -> List[int]:
        self._ensure_writable()
        if count <= 0:
            return []
        allocated: List[int] = []
        start = max(2, min(self.next_free, self.max_cluster))
        raw = self._fat_raw

        def scan(lo: int, hi: int) -> None:
            for c in range(lo, hi + 1):
                if len(allocated) >= count:
                    break
                if (struct.unpack_from("<I", raw, c * 4)[0] & FAT32_MASK) == 0:
                    allocated.append(c)

        scan(start, self.max_cluster)
        if len(allocated) < count:
            scan(2, start - 1)
        if len(allocated) < count:
            raise FAT32Error(
                f"Not enough free space on GAMES partition "
                f"(need {count} clusters = {count * self.cluster_size:,} bytes)."
            )

        for i, c in enumerate(allocated):
            nxt = allocated[i + 1] if i + 1 < len(allocated) else FAT32_EOC
            self._set_fat_entry(c, nxt)
        self.free_clusters = max(0, self.free_clusters - len(allocated))
        self.next_free = allocated[-1] + 1 if allocated[-1] < self.max_cluster else 2
        return allocated

    def _free_chain(self, start_cluster: int) -> int:
        self._ensure_writable()
        if start_cluster < 2:
            return 0
        chain = self.get_chain(start_cluster)
        for c in chain:
            self._set_fat_entry(c, 0)
        self.free_clusters = min(self.total_clusters, self.free_clusters + len(chain))
        if chain and min(chain) < self.next_free:
            self.next_free = min(chain)
        return len(chain)

    # -- Directory reading & slot management --------------------------------

    def _read_dir_raw(self, dir_cluster: int) -> Tuple[List[int], bytearray]:
        chain = self.get_chain(dir_cluster)
        buf = bytearray()
        for c in chain:
            buf.extend(self._read_cluster(c))
        return chain, buf

    def _write_dir_slots(self, chain: List[int], raw: bytearray, dirty_slots: Iterable[int]) -> None:
        per_cluster = self.cluster_size // 32
        dirty_clusters = {slot // per_cluster for slot in dirty_slots}
        for ci in sorted(dirty_clusters):
            if ci >= len(chain):
                raise FAT32Error("Directory slot index exceeds cluster chain.")
            c_start = ci * self.cluster_size
            self._write_cluster(chain[ci], bytes(raw[c_start : c_start + self.cluster_size]))

    def list_dir(self, dir_cluster: Optional[int] = None, include_dots: bool = False) -> List[DirEntry]:
        dc = self.root_cluster if dir_cluster is None else dir_cluster
        _, raw = self._read_dir_raw(dc)
        entries: List[DirEntry] = []
        lfn_parts: List[Tuple[int, bytes, int]] = []
        lfn_expected_chk: Optional[int] = None

        total_slots = len(raw) // 32
        for slot in range(total_slots):
            e = raw[slot * 32 : (slot + 1) * 32]
            first = e[0]
            if first == 0x00:
                break
            if first == 0xE5:
                lfn_parts = []
                lfn_expected_chk = None
                continue
            attr = e[11]
            if attr == ATTR_LFN:
                seq = first
                chk = e[13]
                if seq & 0x40:
                    lfn_parts = []
                    lfn_expected_chk = chk
                if lfn_expected_chk == chk:
                    part = bytes(e[1:11] + e[14:26] + e[28:32])
                    lfn_parts.append((seq & 0x3F, part, slot))
                else:
                    lfn_parts = []
                    lfn_expected_chk = None
                continue

            short_raw = bytes(e[0:11])
            ntres = e[12]
            used_slots: List[int] = []
            if lfn_parts and lfn_expected_chk == _lfn_checksum(short_raw):
                lfn_parts.sort(key=lambda x: x[0])
                name_bytes = b"".join(p for _, p, _ in lfn_parts)
                name = name_bytes.decode("utf-16le", errors="replace").split("\x00", 1)[0]
                used_slots = [s for _, _, s in lfn_parts] + [slot]
            else:
                name = _decode_short_name(short_raw, ntres)
                used_slots = [slot]
            lfn_parts = []
            lfn_expected_chk = None

            if attr & ATTR_VOLUME_ID:
                continue
            if not include_dots and name in (".", ".."):
                continue
            hi = struct.unpack_from("<H", e, 20)[0]
            lo = struct.unpack_from("<H", e, 26)[0]
            cl = (hi << 16) | lo
            sz = struct.unpack_from("<I", e, 28)[0]
            entries.append(
                DirEntry(
                    name=name,
                    short_raw=short_raw,
                    attr=attr,
                    first_cluster=cl,
                    size=sz,
                    slot_indices=used_slots,
                    parent_cluster=dc,
                )
            )
        return entries

    def _find_free_slots(self, dir_cluster: int, needed: int) -> Tuple[List[int], bytearray, int]:
        """Find `needed` contiguous free directory slots, expanding cluster chain if needed."""
        chain, raw = self._read_dir_raw(dir_cluster)
        total_slots = len(raw) // 32
        run_start = -1
        run_len = 0
        end_marker_seen = False

        for slot in range(total_slots):
            first = raw[slot * 32]
            if first == 0x00:
                end_marker_seen = True
                # All slots from here to end of directory are free
                if total_slots - slot >= needed:
                    return chain, raw, slot
                break
            elif first == 0xE5:
                if run_start == -1:
                    run_start = slot
                    run_len = 1
                else:
                    run_len += 1
                if run_len >= needed:
                    return chain, raw, run_start
            else:
                run_start = -1
                run_len = 0

        # Need to expand directory by allocating new cluster(s)
        per_cluster = self.cluster_size // 32
        extra_clusters = (needed + per_cluster - 1) // per_cluster
        new_clusters = self._allocate_clusters(extra_clusters)
        zero_buf = b"\x00" * self.cluster_size
        last = chain[-1]
        self._set_fat_entry(last, new_clusters[0])
        for c in new_clusters:
            self._write_cluster(c, zero_buf)
        chain.extend(new_clusters)
        insert_at = total_slots
        if end_marker_seen:
            # Find the first 0x00 slot so we don't leave a hole before it
            for slot in range(total_slots):
                if raw[slot * 32] == 0x00:
                    insert_at = slot
                    break
        raw.extend(zero_buf * extra_clusters)
        return chain, raw, insert_at

    # -- Path resolution ----------------------------------------------------

    def _split_path(self, path: str) -> List[str]:
        return [p for p in path.replace("\\", "/").split("/") if p and p != "."]

    def resolve(self, path: str) -> Optional[DirEntry]:
        parts = self._split_path(path)
        if not parts:
            return DirEntry(
                name="",
                short_raw=b" " * 11,
                attr=ATTR_DIRECTORY,
                first_cluster=self.root_cluster,
                size=0,
                slot_indices=[],
                parent_cluster=0,
            )
        cur_cluster = self.root_cluster
        entry: Optional[DirEntry] = None
        for idx, part in enumerate(parts):
            low = part.lower()
            found = None
            for e in self.list_dir(cur_cluster):
                if e.name.lower() == low:
                    found = e
                    break
            if found is None:
                return None
            if idx < len(parts) - 1:
                if not found.is_dir:
                    return None
                cur_cluster = found.first_cluster
            entry = found
        return entry

    def ensure_dir(self, path: str) -> int:
        parts = self._split_path(path)
        cur = self.root_cluster
        for part in parts:
            low = part.lower()
            found = None
            for e in self.list_dir(cur):
                if e.name.lower() == low:
                    found = e
                    break
            if found is not None:
                if not found.is_dir:
                    raise FAT32Error(f"Path component {part!r} exists and is not a directory.")
                cur = found.first_cluster
            else:
                cur = self._create_subdir(cur, part)
        return cur

    def _create_subdir(self, parent_cluster: int, name: str) -> int:
        self._ensure_writable()
        existing_short = {e.short_raw for e in self.list_dir(parent_cluster, include_dots=True)}
        short_11 = _generate_short_name(name, existing_short)
        lfn_ents = _build_lfn_entries(name, short_11) if _needs_lfn(name) else []
        new_cl = self._allocate_clusters(1)[0]
        tv, dv = _dos_now()

        # Initialize new directory cluster with '.' and '..'
        dir_buf = bytearray(self.cluster_size)
        dot_self = _build_short_entry(b".          ", ATTR_DIRECTORY, new_cl, 0, tv, dv)
        parent_ref = 0 if parent_cluster == self.root_cluster else parent_cluster
        dot_par = _build_short_entry(b"..         ", ATTR_DIRECTORY, parent_ref, 0, tv, dv)
        dir_buf[0:32] = dot_self
        dir_buf[32:64] = dot_par
        self._write_cluster(new_cl, bytes(dir_buf))

        short_ent = _build_short_entry(short_11, ATTR_DIRECTORY, new_cl, 0, tv, dv)
        all_ents = lfn_ents + [short_ent]
        chain, raw, start_slot = self._find_free_slots(parent_cluster, len(all_ents))
        dirty = []
        for i, ent in enumerate(all_ents):
            s = start_slot + i
            raw[s * 32 : (s + 1) * 32] = ent
            dirty.append(s)
        self._write_dir_slots(chain, raw, dirty)
        self.flush()
        return new_cl

    # -- High-level file operations -----------------------------------------

    def read_file(self, path: str, max_bytes: Optional[int] = None) -> bytes:
        ent = self.resolve(path)
        if ent is None or ent.is_dir:
            raise FileNotFoundError(f"File not found in FAT32 volume: {path}")
        if ent.size == 0 or ent.first_cluster == 0:
            return b""
        limit = ent.size if max_bytes is None else min(ent.size, max_bytes)
        out = bytearray()
        for c in self.get_chain(ent.first_cluster):
            out.extend(self._read_cluster(c))
            if len(out) >= limit:
                break
        return bytes(out[:limit])

    def extract_file(self, fat_path: str, local_path: str) -> int:
        ent = self.resolve(fat_path)
        if ent is None or ent.is_dir:
            raise FileNotFoundError(f"File not found in FAT32 volume: {fat_path}")
        os.makedirs(os.path.dirname(os.path.abspath(local_path)), exist_ok=True)
        remaining = ent.size
        with open(local_path, "wb") as dst:
            if remaining > 0 and ent.first_cluster >= 2:
                for c in self.get_chain(ent.first_cluster):
                    chunk = self._read_cluster(c)
                    take = min(len(chunk), remaining)
                    dst.write(chunk[:take])
                    remaining -= take
                    if remaining <= 0:
                        break
        return ent.size

    def write_file(
        self,
        fat_path: str,
        data: bytes,
        overwrite: bool = True,
    ) -> None:
        self.write_stream(fat_path, io.BytesIO(data), len(data), overwrite=overwrite)

    def write_local_file(
        self,
        local_path: str,
        fat_path: str,
        overwrite: bool = True,
        progress_cb: Optional[Callable[[int, int], None]] = None,
    ) -> int:
        total = os.path.getsize(local_path)
        with open(local_path, "rb") as src:
            self.write_stream(fat_path, src, total, overwrite=overwrite, progress_cb=progress_cb)
        return total

    def write_stream(
        self,
        fat_path: str,
        src: BinaryIO,
        total_size: int,
        overwrite: bool = True,
        progress_cb: Optional[Callable[[int, int], None]] = None,
    ) -> None:
        self._ensure_writable()
        if total_size > 0xFFFFFFFF:
            raise FAT32Error("File exceeds FAT32 4 GiB max file size.")

        parts = self._split_path(fat_path)
        if not parts:
            raise FAT32Error("Invalid destination path.")
        dir_parts, filename = parts[:-1], parts[-1]
        parent_cluster = self.ensure_dir("/".join(dir_parts)) if dir_parts else self.root_cluster

        existing = None
        for e in self.list_dir(parent_cluster):
            if e.name.lower() == filename.lower():
                existing = e
                break

        if existing is not None:
            if existing.is_dir:
                raise FAT32Error(f"Destination {fat_path!r} is a directory.")
            if not overwrite:
                raise FileExistsError(f"File already exists: {fat_path}")
            self._remove_entry_slots(parent_cluster, existing)

        clusters_needed = (total_size + self.cluster_size - 1) // self.cluster_size if total_size > 0 else 0
        chain = self._allocate_clusters(clusters_needed)
        first_cluster = chain[0] if chain else 0

        try:
            written = 0
            for c in chain:
                chunk = src.read(self.cluster_size)
                if len(chunk) < self.cluster_size:
                    chunk = chunk + b"\x00" * (self.cluster_size - len(chunk))
                self._write_cluster(c, chunk)
                written = min(total_size, written + self.cluster_size)
                if progress_cb:
                    progress_cb(written, total_size)

            existing_short = {e.short_raw for e in self.list_dir(parent_cluster, include_dots=True)}
            short_11 = _generate_short_name(filename, existing_short)
            lfn_ents = _build_lfn_entries(filename, short_11) if _needs_lfn(filename) else []
            short_ent = _build_short_entry(short_11, ATTR_ARCHIVE, first_cluster, total_size)
            all_ents = lfn_ents + [short_ent]

            dchain, raw, start_slot = self._find_free_slots(parent_cluster, len(all_ents))
            dirty = []
            for i, ent in enumerate(all_ents):
                s = start_slot + i
                raw[s * 32 : (s + 1) * 32] = ent
                dirty.append(s)
            self._write_dir_slots(dchain, raw, dirty)
            self.flush()
        except Exception:
            if first_cluster >= 2:
                try:
                    self._free_chain(first_cluster)
                    self.flush()
                except Exception as rb_exc:
                    _log.warning("rollback after write failure failed: %s", rb_exc)
            raise

    def _remove_entry_slots(self, parent_cluster: int, entry: DirEntry) -> None:
        dchain, raw = self._read_dir_raw(parent_cluster)
        for s in entry.slot_indices:
            raw[s * 32] = 0xE5
        self._write_dir_slots(dchain, raw, entry.slot_indices)
        if entry.first_cluster >= 2:
            self._free_chain(entry.first_cluster)

    def delete_many_in_dir(
        self,
        parent_cluster: int,
        names_lower: set[str],
        flush: bool = True,
    ) -> Tuple[int, int]:
        """Batch-delete multiple files in one directory in a single read/write pass.

        Much faster than calling delete() in a loop (avoids re-resolving paths,
        re-reading large directory chains, and flushing FAT1/FAT2 per file).
        Returns (files_deleted, bytes_freed).
        """
        self._ensure_writable()
        if not names_lower:
            return 0, 0
        entries = self.list_dir(parent_cluster)
        targets = [e for e in entries if not e.is_dir and e.name.lower() in names_lower]
        if not targets:
            return 0, 0

        dchain, raw = self._read_dir_raw(parent_cluster)
        dirty: List[int] = []
        deleted = 0
        freed_bytes = 0
        for ent in targets:
            for s in ent.slot_indices:
                raw[s * 32] = 0xE5
                dirty.append(s)
            if ent.first_cluster >= 2:
                self._free_chain(ent.first_cluster)
            deleted += 1
            freed_bytes += ent.size

        if dirty:
            self._write_dir_slots(dchain, raw, dirty)
        if flush:
            self.flush()
        _log.debug(
            "delete_many_in_dir cluster=%d requested=%d deleted=%d freed=%d flush=%s",
            parent_cluster, len(names_lower), deleted, freed_bytes, flush,
        )
        return deleted, freed_bytes

    def delete(self, fat_path: str, recursive: bool = False) -> int:
        """Delete a file or directory. Returns number of files deleted."""
        self._ensure_writable()
        parts = self._split_path(fat_path)
        if not parts:
            raise FAT32Error("Cannot delete root directory.")
        parent_cluster = self.root_cluster
        if len(parts) > 1:
            p_ent = self.resolve("/".join(parts[:-1]))
            if p_ent is None or not p_ent.is_dir:
                raise FileNotFoundError(f"Parent directory not found: {'/'.join(parts[:-1])}")
            parent_cluster = p_ent.first_cluster

        target_name = parts[-1].lower()
        target = next((e for e in self.list_dir(parent_cluster) if e.name.lower() == target_name), None)
        if target is None:
            raise FileNotFoundError(f"Entry not found: {fat_path}")

        count = 0
        if target.is_dir:
            children = self.list_dir(target.first_cluster)
            if children and not recursive:
                raise FAT32Error(f"Directory {fat_path!r} is not empty (use recursive=True).")
            count += self._delete_dir_contents(target.first_cluster)
        else:
            count = 1
        self._remove_entry_slots(parent_cluster, target)
        self.flush()
        return count

    def _delete_dir_contents(self, dir_cluster: int) -> int:
        removed = 0
        children = self.list_dir(dir_cluster)
        dchain, raw = self._read_dir_raw(dir_cluster)
        dirty: List[int] = []
        for ch in children:
            if ch.is_dir:
                removed += self._delete_dir_contents(ch.first_cluster)
            else:
                removed += 1
            for s in ch.slot_indices:
                raw[s * 32] = 0xE5
                dirty.append(s)
            if ch.first_cluster >= 2:
                self._free_chain(ch.first_cluster)
        if dirty:
            self._write_dir_slots(dchain, raw, dirty)
        return removed

    def clear_dir_fast(
        self,
        dir_cluster: int,
        keep_file_names: Optional[set[str]] = None,
        keep_file_exts: Optional[set[str]] = None,
    ) -> Tuple[int, int]:
        """Fast recursive clear of a directory's contents without deleting the folder itself.

        Keeps any file whose lowercased name is in `keep_file_names` or whose
        lowercased extension (including dot, e.g. '.srm') is in `keep_file_exts`.
        Subdirectories that end up empty are removed. Returns (files_deleted, bytes_freed).
        """
        self._ensure_writable()
        keep_names = {n.lower() for n in (keep_file_names or set())}
        keep_exts = {e.lower() for e in (keep_file_exts or set())}
        files_deleted = 0
        bytes_freed = 0

        def _clear(cluster: int) -> bool:
            """Clear entries inside `cluster`. Return True if anything remains."""
            nonlocal files_deleted, bytes_freed
            children = self.list_dir(cluster)
            if not children:
                return False
            dchain, raw = self._read_dir_raw(cluster)
            dirty: List[int] = []
            kept_any = False

            for ch in children:
                if ch.is_dir:
                    sub_has_kept = _clear(ch.first_cluster)
                    if sub_has_kept:
                        kept_any = True
                    else:
                        for s in ch.slot_indices:
                            raw[s * 32] = 0xE5
                            dirty.append(s)
                        if ch.first_cluster >= 2:
                            self._free_chain(ch.first_cluster)
                else:
                    lname = ch.name.lower()
                    ext = os.path.splitext(lname)[1]
                    if lname in keep_names or (ext and ext in keep_exts):
                        kept_any = True
                    else:
                        files_deleted += 1
                        bytes_freed += ch.size
                        for s in ch.slot_indices:
                            raw[s * 32] = 0xE5
                            dirty.append(s)
                        if ch.first_cluster >= 2:
                            self._free_chain(ch.first_cluster)

            if dirty:
                self._write_dir_slots(dchain, raw, dirty)
            return kept_any

        _clear(dir_cluster)
        self.flush()
        _log.debug("clear_dir_fast cluster=%d deleted=%d freed=%d", dir_cluster, files_deleted, bytes_freed)
        return files_deleted, bytes_freed

    def import_local_dir(
        self,
        local_dir: str,
        fat_dir: str,
        progress_cb: Optional[Callable[[str, int, int], None]] = None,
    ) -> Tuple[int, int]:
        """Recursively copy a local folder into `fat_dir`. Returns (files, bytes).

        If `progress_cb(label, done_bytes, total_bytes)` is supplied, it reports
        cumulative progress across the entire folder (0 -> 100%).
        """
        self._ensure_writable()
        self.ensure_dir(fat_dir)
        all_files: List[Tuple[str, str, str, int]] = []
        total_bytes = 0
        for root, _, files in os.walk(local_dir):
            rel = os.path.relpath(root, local_dir)
            cur_fat = fat_dir if rel == "." else f"{fat_dir}/{rel.replace(os.sep, '/')}"
            for fn in files:
                lp = os.path.join(root, fn)
                sz = os.path.getsize(lp)
                all_files.append((cur_fat, f"{cur_fat}/{fn}", lp, sz))
                total_bytes += sz

        files_copied = 0
        bytes_copied = 0
        created_dirs: set[str] = {fat_dir}
        for cur_fat, fp, lp, sz in all_files:
            if cur_fat not in created_dirs:
                self.ensure_dir(cur_fat)
                created_dirs.add(cur_fat)
            base_bytes = bytes_copied
            if progress_cb:
                progress_cb(os.path.basename(fp), base_bytes, max(total_bytes, 1))
            self.write_local_file(
                lp,
                fp,
                overwrite=True,
                progress_cb=(
                    lambda w, _t, b=base_bytes, n=os.path.basename(fp): progress_cb(
                        n, b + w, max(total_bytes, 1)
                    )
                )
                if progress_cb
                else None,
            )
            files_copied += 1
            bytes_copied += sz
        if progress_cb and total_bytes == 0:
            progress_cb("done", 1, 1)
        return files_copied, bytes_copied

    def export_dir(
        self,
        fat_dir: str,
        local_dir: str,
        progress_cb: Optional[Callable[[str, int, int], None]] = None,
    ) -> Tuple[int, int]:
        """Recursively copy a FAT32 directory to a local PC folder.

        If `progress_cb(label, done_bytes, total_bytes)` is supplied, it reports
        cumulative progress across the entire directory (0 -> 100%).
        """
        ent = self.resolve(fat_dir)
        if ent is None or not ent.is_dir:
            raise FileNotFoundError(f"Directory not found in FAT32: {fat_dir}")
        os.makedirs(local_dir, exist_ok=True)
        plan: List[Tuple[str, str, int]] = []
        total_bytes = 0
        prefix = fat_dir.rstrip("/")
        for path, _, _, files in self.walk_with_clusters(fat_dir):
            rel_dir = path[len(prefix) :].lstrip("/") if path.startswith(prefix) else path
            dst_dir = local_dir if not rel_dir else os.path.join(
                local_dir, *[sanitize_filename(p) for p in rel_dir.split("/")]
            )
            os.makedirs(dst_dir, exist_ok=True)
            for f in files:
                src_fp = f"{path}/{f.name}" if path else f.name
                dst_lp = os.path.join(dst_dir, sanitize_filename(f.name))
                plan.append((src_fp, dst_lp, f.size))
                total_bytes += f.size

        files_out = 0
        bytes_out = 0
        for src_fp, dst_lp, sz in plan:
            if progress_cb:
                progress_cb(os.path.basename(src_fp), bytes_out, max(total_bytes, 1))
            got = self.extract_file(src_fp, dst_lp)
            files_out += 1
            bytes_out += got
            if progress_cb:
                progress_cb(os.path.basename(src_fp), bytes_out, max(total_bytes, 1))
        if progress_cb and total_bytes == 0:
            progress_cb("done", 1, 1)
        return files_out, bytes_out

    def walk_with_clusters(
        self,
        fat_dir: str = "",
    ) -> Iterable[Tuple[str, int, List[DirEntry], List[DirEntry]]]:
        """Yield (path, dir_cluster, subdirs, files) recursively without re-resolving from root."""
        ent = self.resolve(fat_dir)
        if ent is None or not ent.is_dir:
            return

        def _rec(cur_path: str, cur_cluster: int):
            items = self.list_dir(cur_cluster)
            dirs = [x for x in items if x.is_dir]
            files = [x for x in items if not x.is_dir]
            yield cur_path, cur_cluster, dirs, files
            for d in dirs:
                sub = f"{cur_path}/{d.name}" if cur_path else d.name
                yield from _rec(sub, d.first_cluster)

        yield from _rec(fat_dir, ent.first_cluster)

    def walk(self, fat_dir: str = "") -> Iterable[Tuple[str, List[DirEntry], List[DirEntry]]]:
        """Yield (path, subdirs, files) recursively like os.walk."""
        for cur_path, _, dirs, files in self.walk_with_clusters(fat_dir):
            yield cur_path, dirs, files

    # -- Integrity checker --------------------------------------------------

    def verify(
        self,
        check_fat_mirror: bool = True,
        progress_cb: Optional[Callable[[str, int, int, str], None]] = None,
    ) -> List[str]:
        """Run a thorough structural consistency check. Returns list of issues.

        If `progress_cb(phase, dirs_done, files_done, cur_path)` is given, it is
        invoked as the check progresses.
        """
        issues: List[str] = []
        dirs_done = 0
        files_done = 0

        # 1. Check FAT1 == FAT2
        if check_fat_mirror and self.num_fats >= 2:
            if progress_cb:
                progress_cb("Comparing FAT1/FAT2", 0, 0, "")
            self._seek(self.fat_offsets[1])
            fat2 = self.fh.read(self.fat_bytes)
            if bytes(self._fat_raw) != fat2:
                issues.append("FAT1 and FAT2 do not match.")

        # 2. Traverse all directories, check chains, cross-links, LFN checksums, dot entries
        claimed: Dict[int, str] = {}

        def claim_chain(start: int, label: str, is_dir: bool) -> List[int]:
            if start == 0:
                if is_dir:
                    issues.append(f"Directory {label!r} has start cluster 0.")
                return []
            try:
                chain = self.get_chain(start)
            except FAT32Error as exc:
                issues.append(f"{label}: {exc}")
                return []
            for c in chain:
                if c in claimed:
                    issues.append(f"Cross-linked cluster {c} between {claimed[c]!r} and {label!r}.")
                else:
                    claimed[c] = label
            return chain

        visited_dirs: set[int] = set()

        def scan_dir(cluster: int, path: str, parent_cluster: int) -> None:
            nonlocal dirs_done, files_done
            if cluster in visited_dirs:
                issues.append(f"Directory loop at {path!r} (cluster {cluster}).")
                return
            visited_dirs.add(cluster)
            dirs_done += 1
            if progress_cb:
                progress_cb("Scanning", dirs_done, files_done, path or "/")
            chain = claim_chain(cluster, path or "/", True)
            if not chain:
                return

            buf = bytearray()
            for c in chain:
                buf.extend(self._read_cluster(c))

            # Validate LFN checksums & collect entries
            lfn_chk: Optional[int] = None
            lfn_seen = False
            short_names_seen: set[bytes] = set()
            dots_found: Dict[str, int] = {}
            sub_entries: List[Tuple[str, int, int, bool]] = []

            for slot in range(len(buf) // 32):
                e = buf[slot * 32 : (slot + 1) * 32]
                if e[0] == 0x00:
                    break
                if e[0] == 0xE5:
                    lfn_chk = None
                    lfn_seen = False
                    continue
                attr = e[11]
                if attr == ATTR_LFN:
                    if e[0] & 0x40:
                        lfn_chk = e[13]
                        lfn_seen = True
                    elif lfn_chk != e[13]:
                        issues.append(f"Broken LFN sequence in {path or '/'} at slot {slot}.")
                        lfn_chk = None
                        lfn_seen = False
                    continue
                short_raw = bytes(e[0:11])
                if lfn_seen and lfn_chk != _lfn_checksum(short_raw):
                    issues.append(f"LFN checksum mismatch in {path or '/'} at slot {slot}.")
                lfn_chk = None
                lfn_seen = False
                if attr & ATTR_VOLUME_ID:
                    continue
                if short_raw in short_names_seen:
                    issues.append(f"Duplicate 8.3 short name {short_raw!r} in {path or '/'}.")
                short_names_seen.add(short_raw)

                cl = (struct.unpack_from("<H", e, 20)[0] << 16) | struct.unpack_from("<H", e, 26)[0]
                sz = struct.unpack_from("<I", e, 28)[0]
                nm = _decode_short_name(short_raw, e[12])
                if nm in (".", ".."):
                    dots_found[nm] = cl
                    continue
                sub_entries.append((nm, cl, sz, bool(attr & ATTR_DIRECTORY)))

            if path != "":
                if dots_found.get(".") != cluster:
                    issues.append(f"Directory {path!r} '.' points to {dots_found.get('.')}, expected {cluster}.")
                expected_parent = 0 if parent_cluster == self.root_cluster else parent_cluster
                if dots_found.get("..") != expected_parent:
                    issues.append(
                        f"Directory {path!r} '..' points to {dots_found.get('..')}, expected {expected_parent}."
                    )

            for nm, cl, sz, is_d in sub_entries:
                cp = f"{path}/{nm}" if path else nm
                if is_d:
                    scan_dir(cl, cp, cluster)
                else:
                    files_done += 1
                    if progress_cb and (files_done % 250 == 0):
                        progress_cb("Scanning", dirs_done, files_done, path or "/")
                    fchain = claim_chain(cl, cp, False)
                    if sz > len(fchain) * self.cluster_size:
                        issues.append(
                            f"File {cp!r} size ({sz}) exceeds allocated chain ({len(fchain) * self.cluster_size})."
                        )

        scan_dir(self.root_cluster, "", 0)

        # 3. Check FSInfo free cluster count
        if progress_cb:
            progress_cb("Checking FSInfo", dirs_done, files_done, "")
        actual_free = self.count_free_clusters()
        if self.has_fsinfo and self.free_clusters != actual_free:
            issues.append(
                f"FSInfo free_clusters ({self.free_clusters}) != actual FAT free count ({actual_free})."
            )

        # 4. Check for orphaned allocated clusters
        allocated_in_fat = self.total_clusters - actual_free
        if allocated_in_fat != len(claimed):
            issues.append(
                f"Allocated clusters in FAT ({allocated_in_fat}) != reachable clusters ({len(claimed)})."
            )

        if progress_cb:
            progress_cb("Done", dirs_done, files_done, "")
        _log.info(
            "verify label=%s dirs=%d files=%d free=%d issues=%d",
            self.volume_label, dirs_done, files_done, actual_free, len(issues),
        )
        for iss in issues[:20]:
            _log.warning("verify issue: %s", iss)
        return issues
