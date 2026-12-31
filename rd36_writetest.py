# rd36_writetest.py - SAFE: reads sector 0 and writes the identical bytes back.
import sys
from rd36_disk import (
    WindowsRawDiskHandle,
    _FILE_FLAG_NO_BUFFERING,
    _FILE_FLAG_WRITE_THROUGH,
    _FILE_SHARE_READ,
    _FILE_SHARE_WRITE,
    _get_disk_path,
)

if len(sys.argv) < 2:
    print("Usage: python rd36_writetest.py <disk_number>")
    sys.exit(1)

num = int(sys.argv[1])
paths = [rf"\\.\PhysicalDrive{num}"]
dpath = _get_disk_path(num)
if dpath and dpath not in paths:
    paths.append(dpath)

share = _FILE_SHARE_READ | _FILE_SHARE_WRITE

with WindowsRawDiskHandle(paths[0], writable=False) as h:
    original = h.read(512)
print(f"Read {len(original)} bytes from sector 0 OK ({paths[0]}).")

modes = [
    ("unbuffered + write-through", _FILE_FLAG_WRITE_THROUGH | _FILE_FLAG_NO_BUFFERING, share, False),
    ("write-through",              _FILE_FLAG_WRITE_THROUGH, share, False),
    ("buffered",                   0, share, False),
    ("buffered + exclusive",       0, 0, False),
    ("buffered + OVERLAPPED",      0, share, True),
]

for p in paths:
    print(f"\nTesting path: {p}")
    for label, flags, sh, ov in modes:
        try:
            with WindowsRawDiskHandle(
                p,
                writable=True,
                flags=flags,
                share_mode=sh,
                use_overlapped_offset=ov,
                lock_volumes=False,
            ) as h:
                h.seek(0)
                h.write(original)
            print(f"  [OK]   {label}")
        except Exception as exc:
            print(f"  [FAIL] {label}: {exc}")
