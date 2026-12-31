"""Automated test suite for RD36 Tools (GPT TFGPT001 + FAT32 read/write + scraper)."""

from __future__ import annotations

import os
import struct
import tempfile
import zlib

from rd36_disk import (
    load_gamelist,
    remove_gamelist_entry,
    save_gamelist,
    upsert_gamelist_entry,
)
from rd36_fat32 import (
    ATTR_DIRECTORY,
    FAT32_EOC,
    FAT32Volume,
    GPT_SIG_STD,
    GPT_SIG_TF,
    MBR_SIG_STD,
    MBR_SIG_TF,
    SECTOR_SIZE,
    parse_disk_layout,
    toggle_gpt_signature,
)
from rd36_scraper import ThumbnailMatcher, normalize_title


def _build_synthetic_rd36_image(path: str) -> None:
    """Create a small (40 MiB) TFGPT001 disk image containing a valid FAT32 GAMES partition."""
    total_sectors = 81920  # 40 MiB
    part_start = 2048      # 1 MiB
    part_last = total_sectors - 34
    part_sectors = part_last - part_start + 1

    # FAT32 geometry (cluster = 8 sectors = 4 KiB)
    bps = 512
    spc = 8
    rsv = 32
    nfats = 2
    # Approximate sectors per FAT
    fatsz = 80
    root_cluster = 2

    buf = bytearray(total_sectors * bps)

    # Build partition entry 1: GAMES
    entries = bytearray(128 * 128)
    type_guid = bytes.fromhex("a2a0d0ebe5b9334487c068b6b72699c7")
    uniq_guid = bytes(range(1, 17))
    name_utf16 = "GAMES".encode("utf-16le").ljust(72, b"\x00")
    entries[0:128] = struct.pack("<16s16sQQQ72s", type_guid, uniq_guid, part_start, part_last, 0, name_utf16)
    entries_crc = zlib.crc32(entries) & 0xFFFFFFFF

    # MBR (protective, with 0x5446 signature)
    buf[446 + 4] = 0xEE
    struct.pack_into("<II", buf, 446 + 8, 1, total_sectors - 1)
    buf[510:512] = MBR_SIG_TF

    def write_gpt_hdr(lba: int, alt_lba: int, ent_lba: int) -> None:
        hdr = bytearray(512)
        hdr[0:8] = GPT_SIG_TF
        struct.pack_into("<II", hdr, 8, 0x00010000, 92)
        struct.pack_into("<QQQQ", hdr, 24, lba, alt_lba, 34, total_sectors - 34)
        hdr[56:72] = b"\xAA" * 16
        struct.pack_into("<QIII", hdr, 72, ent_lba, 128, 128, entries_crc)
        tmp = bytearray(hdr[:92])
        tmp[16:20] = b"\x00\x00\x00\x00"
        struct.pack_into("<I", hdr, 16, zlib.crc32(tmp) & 0xFFFFFFFF)
        buf[lba * 512 : (lba + 1) * 512] = hdr

    write_gpt_hdr(1, total_sectors - 1, 2)
    buf[2 * 512 : 2 * 512 + len(entries)] = entries
    bak_ent_lba = total_sectors - 33
    buf[bak_ent_lba * 512 : bak_ent_lba * 512 + len(entries)] = entries
    write_gpt_hdr(total_sectors - 1, 1, bak_ent_lba)

    # Build FAT32 BPB at part_start
    p_off = part_start * bps
    bpb = bytearray(512)
    bpb[0:3] = b"\xeb\x58\x90"
    bpb[3:11] = b"MSDOS5.0"
    struct.pack_into("<HBHB", bpb, 11, bps, spc, rsv, nfats)
    struct.pack_into("<B", bpb, 21, 0xF8)
    struct.pack_into("<I", bpb, 32, part_sectors)
    struct.pack_into("<I", bpb, 36, fatsz)
    struct.pack_into("<I", bpb, 44, root_cluster)
    struct.pack_into("<HH", bpb, 48, 1, 6)
    bpb[66] = 0x29
    bpb[71:82] = b"GAMES      "
    bpb[82:90] = b"FAT32   "
    bpb[510:512] = b"\x55\xaa"
    buf[p_off : p_off + 512] = bpb
    buf[p_off + 6 * 512 : p_off + 7 * 512] = bpb

    data_sectors = part_sectors - rsv - nfats * fatsz
    total_clusters = data_sectors // spc

    # Initialize FAT1 & FAT2 (entries 0, 1, 2=root EOC)
    fat = bytearray(fatsz * bps)
    struct.pack_into("<III", fat, 0, 0x0FFFFFF8, 0x0FFFFFFF, FAT32_EOC)
    for fi in range(nfats):
        fo = p_off + (rsv + fi * fatsz) * bps
        buf[fo : fo + len(fat)] = fat

    # FSInfo at sector 1
    fsi = bytearray(512)
    fsi[0:4] = b"RRaA"
    fsi[484:488] = b"rrAa"
    struct.pack_into("<II", fsi, 488, total_clusters - 1, 3)
    fsi[508:512] = b"\x00\x00\x55\xaa"
    buf[p_off + 512 : p_off + 1024] = fsi

    with open(path, "wb") as f:
        f.write(buf)


def test_fat32_and_gpt() -> None:
    with tempfile.TemporaryDirectory() as td:
        img = os.path.join(td, "test_rd36.img")
        _build_synthetic_rd36_image(img)

        # 1. Verify initial layout
        with open(img, "r+b") as fh:
            layout = parse_disk_layout(fh)
            assert layout.is_rd36
            assert layout.mbr_sig == MBR_SIG_TF
            assert layout.primary_crc_ok and layout.backup_crc_ok and layout.entries_crc_ok
            gp = layout.get_partition("GAMES")
            assert gp is not None

            vol = FAT32Volume(fh, gp.offset, gp.size, writable=True)
            assert vol.verify() == []

            # 2. Add files: short, long, mixed case, Unicode/CJK, 0-byte, multi-cluster
            vol.write_file("roms/gba/GAME.GBA", b"A" * 100)
            vol.write_file("roms/gba/ZeroByte.zip", b"")
            big_data = os.urandom(50 * 1024 + 123)
            vol.write_file("roms/gba/Super Mario Advance 2 (USA, Europe).zip", big_data)
            vol.write_file("roms/psp/实况足球2012.cso", b"CSO!" * 5000)

            # Duplicate-prefix short names (~1, ~2, ~3)
            for i in range(5):
                vol.write_file(f"roms/nes/SuperLongGameTitle_{i:02d} (USA).nes", f"rom{i}".encode())

            assert vol.read_file("roms/gba/Super Mario Advance 2 (USA, Europe).zip") == big_data
            assert vol.read_file("roms/psp/实况足球2012.cso") == b"CSO!" * 5000
            assert vol.read_file("roms/gba/ZeroByte.zip") == b""
            assert vol.verify() == [], vol.verify()

            # 3. Directory expansion across multiple clusters (add 80 long-named files)
            for i in range(80):
                vol.write_file(f"roms/snes/Awesome Retro Game Title Number {i:03d} (USA) [!].smc", bytes([i]) * 200)
            issues = vol.verify()
            assert issues == [], f"After dir expansion: {issues}"
            snes_items = vol.list_dir(vol.resolve("roms/snes").first_cluster)
            assert len(snes_items) == 80

            # 4. Overwrite (shrink + grow)
            vol.write_file("roms/gba/Super Mario Advance 2 (USA, Europe).zip", b"tiny", overwrite=True)
            assert vol.read_file("roms/gba/Super Mario Advance 2 (USA, Europe).zip") == b"tiny"
            vol.write_file("roms/gba/GAME.GBA", b"X" * 20000, overwrite=True)
            assert len(vol.read_file("roms/gba/GAME.GBA")) == 20000
            assert vol.verify() == []

            # 5. gamelist.xml upsert & remove
            tree, gmap = load_gamelist(vol, "gba")
            upsert_gamelist_entry(tree, gmap, "./GAME.GBA", rel_image_path="./downloaded_images/GAME.png")
            upsert_gamelist_entry(tree, gmap, "./ZeroByte.zip")
            save_gamelist(vol, "gba", tree)
            tree2, gmap2 = load_gamelist(vol, "gba")
            assert "./game.gba" in {"./" + k for k in gmap2}
            assert remove_gamelist_entry(tree2, gmap2, "./ZeroByte.zip")
            save_gamelist(vol, "gba", tree2)

            # 6. Delete files & recursive dir delete
            n_del = vol.delete("roms/snes", recursive=True)
            assert n_del == 80
            assert vol.resolve("roms/snes") is None
            assert vol.verify() == [], vol.verify()

            # 7. Import & export theme directory
            local_theme = os.path.join(td, "my_theme")
            os.makedirs(os.path.join(local_theme, "art"))
            with open(os.path.join(local_theme, "theme.xml"), "w", encoding="utf-8") as tf:
                tf.write("<theme><formatVersion>4</formatVersion></theme>")
            with open(os.path.join(local_theme, "art", "bg.png"), "wb") as bf:
                bf.write(b"\x89PNG" + b"\x00" * 5000)
            nf, nb = vol.import_local_dir(local_theme, "themes/my_theme")
            assert nf == 2
            export_dir = os.path.join(td, "out_theme")
            ef, eb = vol.export_dir("themes/my_theme", export_dir)
            assert ef == 2 and eb == nb
            assert os.path.isfile(os.path.join(export_dir, "theme.xml"))
            assert vol.verify() == []

            # 7b. Test batch delete_many_in_dir (fast duplicate removal)
            vol.write_file("roms/snes/Alpha - Copy.smc", b"dup1")
            vol.write_file("roms/snes/Beta - Copy.smc", b"dup2")
            vol.write_file("roms/snes/Alpha.smc", b"keep")
            snes_cl = vol.resolve("roms/snes").first_cluster
            bd, bb = vol.delete_many_in_dir(snes_cl, {"alpha - copy.smc", "beta - copy.smc"})
            assert bd == 2 and bb == 8
            assert vol.resolve("roms/snes/Alpha.smc") is not None
            assert vol.resolve("roms/snes/Alpha - Copy.smc") is None
            assert vol.resolve("roms/snes/Beta - Copy.smc") is None
            assert vol.verify() == [], vol.verify()

            # 8. Test clear_dir_fast (wipe all ROMs while keeping readme.txt & saves)
            vol.write_file("roms/gba/readme.txt", b"help text")
            vol.write_file("roms/gba/save.srm", b"save data")
            vol.write_file("roms/gba/sub/nested.gba", b"nested rom" * 100)
            vol.write_file("roms/gba/downloaded_images/game.png", b"\x89PNG" * 10)
            gba_cl = vol.resolve("roms/gba").first_cluster
            nf_del, _ = vol.clear_dir_fast(
                gba_cl,
                keep_file_names={"readme.txt"},
                keep_file_exts={".srm"},
            )
            assert nf_del >= 4
            assert vol.resolve("roms/gba/readme.txt") is not None
            assert vol.resolve("roms/gba/save.srm") is not None
            assert vol.resolve("roms/gba/sub") is None
            assert vol.resolve("roms/gba/downloaded_images") is None
            assert vol.verify() == [], vol.verify()

            # Now wipe without keeping saves (only readme.txt stays)
            vol.clear_dir_fast(gba_cl, keep_file_names={"readme.txt"})
            assert vol.resolve("roms/gba/readme.txt") is not None
            assert vol.resolve("roms/gba/save.srm") is None
            assert vol.resolve("roms/gba") is not None
            assert vol.verify() == [], vol.verify()

            # 9. Re-open fresh from disk and re-verify
            fh.flush()
        with open(img, "rb") as fh2:
            layout2 = parse_disk_layout(fh2)
            gp2 = layout2.get_partition("GAMES")
            vol2 = FAT32Volume(fh2, gp2.offset, gp2.size, writable=False)
            assert vol2.verify() == []

        # 9. Toggle TFGPT001 -> EFI PART -> TFGPT001
        with open(img, "r+b") as fh3:
            l_std = toggle_gpt_signature(fh3, to_standard=True)
            assert l_std.mbr_sig == MBR_SIG_STD and l_std.primary_gpt_sig == GPT_SIG_STD
            assert l_std.primary_crc_ok and l_std.backup_crc_ok and l_std.entries_crc_ok
            l_tf = toggle_gpt_signature(fh3, to_standard=False)
            assert l_tf.mbr_sig == MBR_SIG_TF and l_tf.primary_gpt_sig == GPT_SIG_TF
            assert l_tf.primary_crc_ok and l_tf.backup_crc_ok and l_tf.entries_crc_ok

    print("PASS: test_fat32_and_gpt")


def test_scraper_normalization() -> None:
    assert normalize_title("Super Mario Advance 2 (USA, Europe) [!].zip") == "super mario advance 2"
    assert normalize_title("Legend of Zelda, The - A Link to the Past (USA).sfc") == "the legend of zelda a link to the past"
    assert normalize_title("001 - Metroid Fusion (En,Fr,De).gba") == "metroid fusion"
    print("PASS: test_scraper_normalization")


if __name__ == "__main__":
    test_fat32_and_gpt()
    test_scraper_normalization()
    print("ALL TESTS PASSED")
