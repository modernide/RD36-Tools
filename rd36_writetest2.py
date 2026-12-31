"""rd36_writetest2.py - SAFE diagnostic testing alternate raw-write paths on Windows.

Tests (reading sector 0 first and writing the EXACT same 512 bytes back):
  1. Volume handle (\\.\E: / \\?\Volume{GUID}) with FSCTL_LOCK_VOLUME +
     FSCTL_DISMOUNT_VOLUME + FSCTL_ALLOW_EXTENDED_DASD_IO + WriteFile
  2. IOCTL_SCSI_PASS_THROUGH_DIRECT (0x4D014): READ(10) then WRITE(10)
  3. IOCTL_SCSI_PASS_THROUGH buffered (0x4D004): READ(10) then WRITE(10)
  4. IOCTL_STORAGE_QUERY_PROPERTY (AdapterDescriptor & DeviceDescriptor)
  5. IOCTL_DISK_IS_WRITABLE + IOCTL_DISK_GET_LENGTH_INFO + GEOMETRY
"""

from __future__ import annotations

import ctypes
import struct
import sys
from ctypes import wintypes

from rd36_disk import (
    _FILE_SHARE_READ,
    _FILE_SHARE_WRITE,
    _FSCTL_DISMOUNT_VOLUME,
    _FSCTL_LOCK_VOLUME,
    _FSCTL_UNLOCK_VOLUME,
    _GENERIC_READ,
    _GENERIC_WRITE,
    _INVALID_HANDLE_VALUE,
    _IOCTL_DISK_IS_WRITABLE,
    _IOCTL_STORAGE_QUERY_PROPERTY,
    _MEM_COMMIT,
    _MEM_RELEASE,
    _MEM_RESERVE,
    _OPEN_EXISTING,
    _PAGE_READWRITE,
    _get_disk_volume_paths,
    _setup_win32_k32,
)

FSCTL_ALLOW_EXTENDED_DASD_IO = 0x00090083
IOCTL_SCSI_PASS_THROUGH = 0x0004D004
IOCTL_SCSI_PASS_THROUGH_DIRECT = 0x0004D014
IOCTL_DISK_GET_LENGTH_INFO = 0x0007405C

SCSI_IOCTL_DATA_OUT = 0
SCSI_IOCTL_DATA_IN = 1
SENSE_LEN = 32
SECTOR = 512


class SCSI_PASS_THROUGH_DIRECT(ctypes.Structure):
    _fields_ = [
        ("Length", wintypes.USHORT),
        ("ScsiStatus", wintypes.BYTE),
        ("PathId", wintypes.BYTE),
        ("TargetId", wintypes.BYTE),
        ("Lun", wintypes.BYTE),
        ("CdbLength", wintypes.BYTE),
        ("SenseInfoLength", wintypes.BYTE),
        ("DataIn", wintypes.BYTE),
        ("DataTransferLength", wintypes.ULONG),
        ("TimeOutValue", wintypes.ULONG),
        ("DataBuffer", ctypes.c_void_p),
        ("SenseInfoOffset", wintypes.ULONG),
        ("Cdb", wintypes.BYTE * 16),
    ]


class SPTD_WITH_SENSE(ctypes.Structure):
    _fields_ = [
        ("sptd", SCSI_PASS_THROUGH_DIRECT),
        ("SenseBuf", wintypes.BYTE * SENSE_LEN),
    ]


class SCSI_PASS_THROUGH(ctypes.Structure):
    _fields_ = [
        ("Length", wintypes.USHORT),
        ("ScsiStatus", wintypes.BYTE),
        ("PathId", wintypes.BYTE),
        ("TargetId", wintypes.BYTE),
        ("Lun", wintypes.BYTE),
        ("CdbLength", wintypes.BYTE),
        ("SenseInfoLength", wintypes.BYTE),
        ("DataIn", wintypes.BYTE),
        ("DataTransferLength", wintypes.ULONG),
        ("TimeOutValue", wintypes.ULONG),
        ("DataBufferOffset", ctypes.c_size_t),
        ("SenseInfoOffset", wintypes.ULONG),
        ("Cdb", wintypes.BYTE * 16),
    ]


def _fmt_sense(sense: bytes) -> str:
    if len(sense) >= 14 and sense[0] in (0x70, 0x71):
        sk = sense[2] & 0x0F
        asc = sense[12]
        ascq = sense[13]
        return f"SK={sk:#x} ASC={asc:#04x} ASCQ={ascq:#04x}"
    return sense[:16].hex()


def _open(k32, path: str, access: int = _GENERIC_READ | _GENERIC_WRITE, share: int = _FILE_SHARE_READ | _FILE_SHARE_WRITE, flags: int = 0):
    h = k32.CreateFileW(path, access, share, None, _OPEN_EXISTING, flags, None)
    if not h or h == _INVALID_HANDLE_VALUE:
        err = ctypes.get_last_error()
        raise OSError(err, f"CreateFileW({path}): {ctypes.FormatError(err)}")
    return h


def test_info(k32, path: str) -> None:
    print(f"\n=== Device Info: {path} ===")
    h = _open(k32, path)
    try:
        ret = wintypes.DWORD(0)
        ok_w = k32.DeviceIoControl(h, _IOCTL_DISK_IS_WRITABLE, None, 0, None, 0, ctypes.byref(ret), None)
        print(f"  IOCTL_DISK_IS_WRITABLE: ok={bool(ok_w)} err={ctypes.get_last_error() if not ok_w else 0}")

        lb = ctypes.create_string_buffer(8)
        if k32.DeviceIoControl(h, IOCTL_DISK_GET_LENGTH_INFO, None, 0, lb, 8, ctypes.byref(ret), None):
            print(f"  GET_LENGTH_INFO: {struct.unpack('<Q', lb.raw)[0]:,} bytes")

        q = struct.pack("<III", 1, 0, 0)  # StorageAdapterProperty
        ob = ctypes.create_string_buffer(128)
        if k32.DeviceIoControl(h, _IOCTL_STORAGE_QUERY_PROPERTY, q, len(q), ob, len(ob), ctypes.byref(ret), None):
            ver, sz, max_xfer, max_pages, align = struct.unpack_from("<IIIII", ob.raw, 0)
            bus_type = ob.raw[28] if len(ob.raw) > 28 else -1
            print(f"  Adapter: max_xfer={max_xfer} max_pages={max_pages} align_mask={align} bus_type={bus_type}")
    finally:
        k32.CloseHandle(h)


def test_volume_handle(k32, vpath: str, orig: bytes) -> None:
    print(f"\n=== Volume Handle Test: {vpath} ===")
    for flags_name, flags in [("buffered", 0), ("write-through+unbuffered", 0xA0000000)]:
        h = None
        locked = False
        try:
            h = _open(k32, vpath, flags=flags)
            ret = wintypes.DWORD(0)
            locked = bool(k32.DeviceIoControl(h, _FSCTL_LOCK_VOLUME, None, 0, None, 0, ctypes.byref(ret), None))
            lock_err = 0 if locked else ctypes.get_last_error()
            dism = bool(k32.DeviceIoControl(h, _FSCTL_DISMOUNT_VOLUME, None, 0, None, 0, ctypes.byref(ret), None))
            ext = bool(k32.DeviceIoControl(h, FSCTL_ALLOW_EXTENDED_DASD_IO, None, 0, None, 0, ctypes.byref(ret), None))
            print(f"  [{flags_name}] lock={locked}(err={lock_err}) dismount={dism} ext_dasd={ext}")

            buf = k32.VirtualAlloc(None, 4096, _MEM_COMMIT | _MEM_RESERVE, _PAGE_READWRITE)
            try:
                ctypes.memmove(buf, orig, SECTOR)
                pos = ctypes.c_longlong(0)
                k32.SetFilePointerEx(h, 0, ctypes.byref(pos), 0)
                wrote = wintypes.DWORD(0)
                ok = k32.WriteFile(h, buf, SECTOR, ctypes.byref(wrote), None)
                if ok and wrote.value == SECTOR:
                    print(f"  [OK!]   Volume WriteFile ({flags_name}) wrote {wrote.value} bytes!")
                else:
                    err = ctypes.get_last_error()
                    print(f"  [FAIL]  Volume WriteFile ({flags_name}): err={err} ({ctypes.FormatError(err).strip()})")
            finally:
                k32.VirtualFree(buf, 0, _MEM_RELEASE)
        except Exception as exc:
            print(f"  [FAIL]  {flags_name}: {exc}")
        finally:
            if h:
                if locked:
                    ret = wintypes.DWORD(0)
                    k32.DeviceIoControl(h, _FSCTL_UNLOCK_VOLUME, None, 0, None, 0, ctypes.byref(ret), None)
                k32.CloseHandle(h)


def _sptd_io(k32, h, opcode: int, lba: int, data_in: int, buf_ptr: int) -> tuple[bool, int, int, str]:
    ws = SPTD_WITH_SENSE()
    ctypes.memset(ctypes.byref(ws), 0, ctypes.sizeof(ws))
    s = ws.sptd
    s.Length = ctypes.sizeof(SCSI_PASS_THROUGH_DIRECT)
    s.CdbLength = 10
    s.SenseInfoLength = SENSE_LEN
    s.DataIn = data_in
    s.DataTransferLength = SECTOR
    s.TimeOutValue = 10
    s.DataBuffer = buf_ptr
    s.SenseInfoOffset = SPTD_WITH_SENSE.SenseBuf.offset
    s.Cdb[0] = opcode
    s.Cdb[2] = (lba >> 24) & 0xFF
    s.Cdb[3] = (lba >> 16) & 0xFF
    s.Cdb[4] = (lba >> 8) & 0xFF
    s.Cdb[5] = lba & 0xFF
    s.Cdb[8] = 1
    ret = wintypes.DWORD(0)
    ok = k32.DeviceIoControl(h, IOCTL_SCSI_PASS_THROUGH_DIRECT, ctypes.byref(ws), ctypes.sizeof(ws), ctypes.byref(ws), ctypes.sizeof(ws), ctypes.byref(ret), None)
    err = 0 if ok else ctypes.get_last_error()
    return bool(ok), err, s.ScsiStatus, _fmt_sense(bytes(ws.SenseBuf))


def _spt_buffered_io(k32, h, opcode: int, lba: int, data_in: int, payload: bytes) -> tuple[bool, int, int, str, bytes]:
    hdr_sz = ctypes.sizeof(SCSI_PASS_THROUGH)
    # Align sense and data buffer offsets to 8 bytes
    sense_off = (hdr_sz + 7) & ~7
    data_off = (sense_off + SENSE_LEN + 7) & ~7
    total_sz = data_off + SECTOR
    raw = ctypes.create_string_buffer(total_sz)
    s = SCSI_PASS_THROUGH.from_buffer(raw)
    s.Length = hdr_sz
    s.CdbLength = 10
    s.SenseInfoLength = SENSE_LEN
    s.DataIn = data_in
    s.DataTransferLength = SECTOR
    s.TimeOutValue = 10
    s.DataBufferOffset = data_off
    s.SenseInfoOffset = sense_off
    s.Cdb[0] = opcode
    s.Cdb[2] = (lba >> 24) & 0xFF
    s.Cdb[3] = (lba >> 16) & 0xFF
    s.Cdb[4] = (lba >> 8) & 0xFF
    s.Cdb[5] = lba & 0xFF
    s.Cdb[8] = 1
    if data_in == SCSI_IOCTL_DATA_OUT:
        ctypes.memmove(ctypes.addressof(raw) + data_off, payload, SECTOR)
    ret = wintypes.DWORD(0)
    ok = k32.DeviceIoControl(h, IOCTL_SCSI_PASS_THROUGH, raw, total_sz, raw, total_sz, ctypes.byref(ret), None)
    err = 0 if ok else ctypes.get_last_error()
    sense = bytes(raw[sense_off : sense_off + SENSE_LEN])
    out_data = bytes(raw[data_off : data_off + SECTOR])
    return bool(ok), err, s.ScsiStatus, _fmt_sense(sense), out_data


def test_scsi(k32, path: str, orig: bytes) -> None:
    print(f"\n=== SCSI Pass-Through Test: {path} ===")
    h = _open(k32, path)
    buf = k32.VirtualAlloc(None, 4096, _MEM_COMMIT | _MEM_RESERVE, _PAGE_READWRITE)
    try:
        # 1. SPTD READ(10)
        ok, err, st, sense = _sptd_io(k32, h, 0x28, 0, SCSI_IOCTL_DATA_IN, buf)
        got = ctypes.string_at(buf, SECTOR) if ok and st == 0 else b""
        print(f"  SPTD READ(10):  ok={ok} err={err} scsi={st} sense={sense} match={got == orig}")

        # 2. SPTD WRITE(10) - identical bytes back!
        if ok and st == 0 and got == orig:
            ctypes.memmove(buf, orig, SECTOR)
            ok2, err2, st2, sense2 = _sptd_io(k32, h, 0x2A, 0, SCSI_IOCTL_DATA_OUT, buf)
            tag = "[OK!]" if (ok2 and st2 == 0) else "[FAIL]"
            print(f"  {tag} SPTD WRITE(10): ok={ok2} err={err2} scsi={st2} sense={sense2}")
        else:
            ctypes.memmove(buf, orig, SECTOR)
            ok2, err2, st2, sense2 = _sptd_io(k32, h, 0x2A, 0, SCSI_IOCTL_DATA_OUT, buf)
            tag = "[OK!]" if (ok2 and st2 == 0) else "[FAIL]"
            print(f"  {tag} SPTD WRITE(10): ok={ok2} err={err2} scsi={st2} sense={sense2}")

        # 3. Buffered SPT READ(10) / WRITE(10)
        ok3, err3, st3, sense3, got3 = _spt_buffered_io(k32, h, 0x28, 0, SCSI_IOCTL_DATA_IN, b"")
        print(f"  SPT  READ(10):  ok={ok3} err={err3} scsi={st3} sense={sense3} match={got3 == orig}")
        ok4, err4, st4, sense4, _ = _spt_buffered_io(k32, h, 0x2A, 0, SCSI_IOCTL_DATA_OUT, orig)
        tag = "[OK!]" if (ok4 and st4 == 0) else "[FAIL]"
        print(f"  {tag} SPT  WRITE(10): ok={ok4} err={err4} scsi={st4} sense={sense4}")
    finally:
        k32.VirtualFree(buf, 0, _MEM_RELEASE)
        k32.CloseHandle(h)


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python -B rd36_writetest2.py <disk_number> [drive_letter]")
        sys.exit(1)
    num = int(sys.argv[1])
    phys = rf"\\.\PhysicalDrive{num}"
    k32 = _setup_win32_k32()

    # Read original sector 0 safely
    h = _open(k32, phys, access=_GENERIC_READ)
    buf = k32.VirtualAlloc(None, 4096, _MEM_COMMIT | _MEM_RESERVE, _PAGE_READWRITE)
    try:
        pos = ctypes.c_longlong(0)
        k32.SetFilePointerEx(h, 0, ctypes.byref(pos), 0)
        got = wintypes.DWORD(0)
        if not k32.ReadFile(h, buf, SECTOR, ctypes.byref(got), None):
            err = ctypes.get_last_error()
            raise OSError(err, f"ReadFile failed: {ctypes.FormatError(err)}")
        orig = ctypes.string_at(buf, SECTOR)
    finally:
        k32.VirtualFree(buf, 0, _MEM_RELEASE)
        k32.CloseHandle(h)
    print(f"Read {len(orig)} bytes from LBA 0 OK. Sig={orig[510:512].hex()}")

    test_info(k32, phys)
    test_scsi(k32, phys, orig)

    vpaths = []
    if len(sys.argv) >= 3:
        lt = sys.argv[2].rstrip(":\\")
        vpaths.append(rf"\\.\{lt}:")
    for vp in _get_disk_volume_paths(num):
        if vp not in vpaths:
            vpaths.append(vp)
    if not vpaths:
        print("\n(No volume paths reported for this disk.)")
    for vp in vpaths:
        test_volume_handle(k32, vp, orig)


if __name__ == "__main__":
    main()
