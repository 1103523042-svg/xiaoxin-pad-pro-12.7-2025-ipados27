#!/usr/bin/env python3
"""Unit tests for pure-Python VFAT/LFN FAT16 & FAT32 builder/reader."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent


def _load_fat_tool():
    spec = importlib.util.spec_from_file_location("fat_tool_test", HERE / "fat_tool.py")
    if spec is None or spec.loader is None:
        raise ImportError("fat_tool.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["fat_tool_test"] = mod
    spec.loader.exec_module(mod)
    return mod


fat_tool = _load_fat_tool()


def _check_unixnu_ramdisk_bpb(img: bytes) -> None:
    """Mirror UniXNURamDiskDxe.c FindPayloadFat() validation checks verbatim."""
    assert len(img) <= 128 * 1024 * 1024
    assert img[510] == 0x55 and img[511] == 0xAA
    bps, = struct.unpack_from("<H", img, 11)
    assert bps == 512
    assert img[43:54] == b"TB375FCESP "
    assert img[54:62] in (b"FAT12   ", b"FAT16   ")
    spc = img[13]
    assert spc != 0 and spc <= 128 and (spc & (spc - 1)) == 0
    nfats = img[16]
    assert nfats in (1, 2)
    reserved, = struct.unpack_from("<H", img, 14)
    root_ent, = struct.unpack_from("<H", img, 17)
    fat_sz, = struct.unpack_from("<H", img, 22)
    assert reserved > 0 and root_ent > 0 and fat_sz > 0
    sectors, = struct.unpack_from("<H", img, 19)
    if sectors == 0:
        sectors, = struct.unpack_from("<I", img, 32)
    assert 0 < sectors <= len(img) // 512
    metadata = reserved + nfats * fat_sz + (root_ent * 32 + 511) // 512
    assert metadata < sectors


class FatToolTests(unittest.TestCase):
    def test_outer_fat16_fsck_and_readback(self):
        files = [
            ("/EFI/UniXNU/unixnu.toml", b'version = 1\ntitle = "TB375FC"\n'),
            ("/EFI/UniXNU/Payloads/XnuLz.efi", b"MZ" + bytes(range(256)) * 20),
            ("/EFI/UniXNU/Payloads/DarwinBoot.efi", b"MZ" + b"DB" * 4096),
            ("/EFI/UniXNU/Payloads/fatpart.lzma", b"\x5d\x00\x00\x10\x00" + b"F" * 8192),
            ("/EFI/UniXNU/Payloads/kernel.lzma", b"\x5d\x00\x00\x10\x00" + b"K" * 16384),
        ]
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "outer.img"
            info = fat_tool.build_fat_image(out, 24 << 20, "TB375FCESP", files, fat_type=16)
            self.assertEqual(info["fat_type"], 16)
            _check_unixnu_ramdisk_bpb(out.read_bytes())

            res = subprocess.run(["/usr/sbin/fsck.fat", "-n", str(out)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"fsck.fat FAT16 failed:\n{res.stdout}\n{res.stderr}")

            for rel, expected in files:
                self.assertEqual(fat_tool.read_fat_file(out, rel), expected, f"Mismatch for {rel}")

    def test_inner_fat32_fsck_and_readback(self):
        files = [
            ("/EFI/UniXNU/kernel.macho", b"\xcf\xfa\xed\xfe" + bytes(i % 251 for i in range(65536))),
            ("/EFI/UniXNU/kernel.macho.adt", b"ADT!" * 512),
            ("/EFI/UniXNU/kernel.macho.trustcache", b"TC01" * 1024),
            ("/EFI/UniXNU/kernel.macho.gpuaddon", b"NGPUADD2" + b"G" * 12000),
            ("/EFI/UniXNU/kernel.macho.vroot", b"VROOTB01" + b"V" * 1120),
            ("/EFI/UniXNU/md0-test.dbr", b"DBR1" * 2048),
        ]
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "inner.img"
            info = fat_tool.build_fat_image(out, 160 << 20, "TB375FCXNU", files, fat_type=32)
            self.assertEqual(info["fat_type"], 32)

            res = subprocess.run(["/usr/sbin/fsck.fat", "-n", str(out)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"fsck.fat FAT32 failed:\n{res.stdout}\n{res.stderr}")

            raw = out.read_bytes()
            for rel, expected in files:
                self.assertEqual(fat_tool.read_fat_file(out, rel), expected, f"Mismatch for {rel}")
                key = rel.lstrip("/")
                off = info["file_offsets"][key]
                self.assertEqual(raw[off : off + len(expected)], expected, f"Raw offset mismatch for {key}")


if __name__ == "__main__":
    unittest.main()
