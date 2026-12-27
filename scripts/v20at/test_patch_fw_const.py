#!/usr/bin/env python3
"""Unit tests for patch_fw_const.py (placeholder header emission, clang compilation, exact patching)."""
from __future__ import annotations

import hashlib
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest

import patch_fw_const as pfc

REAL_MALI_FW = Path("/home/yuan/shuaji/device-extract/HA2CXN73/firmware/mali_csffw.bin")
REAL_NVT_BOE_FW = Path("/home/yuan/shuaji/device-extract/HA2CXN73/firmware/novatek_ts_fw_boe.bin")


class PatchFwConstTests(unittest.TestCase):
    def test_placeholder_compile_and_contiguous_rodata(self):
        mali_ph = pfc.generate_placeholder(pfc.MALI_SIZE, pfc.MALI_MAGIC_PREFIX, pfc.MALI_SEED_TAG, pfc.MALI_ZERO_REMAP)
        nvt_ph = pfc.generate_placeholder(pfc.NVT_SIZE, pfc.NVT_MAGIC_PREFIX, pfc.NVT_SEED_TAG, pfc.NVT_ZERO_REMAP)
        self.assertEqual(len(mali_ph), pfc.MALI_SIZE)
        self.assertEqual(len(nvt_ph), pfc.NVT_SIZE)
        self.assertNotIn(0, mali_ph)
        self.assertNotIn(0, nvt_ph)

        clang = shutil.which("clang")
        if not clang:
            self.skipTest("clang not available")
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            pfc.write_mali_placeholder_header(d / "mali_csffw_embedded.h")
            pfc.write_nvt_placeholder_header(d / "nvt_fw_tm_embedded.h", panel="boe")
            (d / "tu.c").write_text(
                '#include "mali_csffw_embedded.h"\n'
                '#include "nvt_fw_tm_embedded.h"\n'
                'size_t get_mali_sz(void) { return kTb375fcMaliCsfFwSize + kTb375fcMaliCsfFwData[0]; }\n'
                'size_t get_nvt_sz(void) { return kNvtFwTmLen + kNvtFwTm[0] + (size_t)kNvtFwVariant[0]; }\n'
            )
            obj = d / "tu.o"
            subprocess.run([clang, "-O2", "-c", str(d / "tu.c"), "-o", str(obj)], check=True)
            obj_bytes = obj.read_bytes()
            self.assertEqual(obj_bytes.count(mali_ph), 1)
            self.assertEqual(obj_bytes.count(nvt_ph), 1)

    def test_patch_synthetic_rejects_missing_and_duplicate(self):
        mali_ph = pfc.generate_placeholder(pfc.MALI_SIZE, pfc.MALI_MAGIC_PREFIX, pfc.MALI_SEED_TAG, pfc.MALI_ZERO_REMAP)
        nvt_ph = pfc.generate_placeholder(pfc.NVT_SIZE, pfc.NVT_MAGIC_PREFIX, pfc.NVT_SEED_TAG, pfc.NVT_ZERO_REMAP)
        fake_mali = struct.pack("<I", pfc.MALI_EXPECTED_MAGIC) + b"\x11" * (pfc.MALI_SIZE - 4)
        fake_nvt = b"\x22" * pfc.NVT_SIZE

        with self.assertRaisesRegex(ValueError, "mali_csffw: placeholder not found"):
            pfc.patch_kernel_bytes(b"\x00" * 1024 + nvt_ph, fake_mali, fake_nvt, strict_mali_sha256=False)

        with self.assertRaisesRegex(ValueError, "mali_csffw: placeholder found multiple times"):
            pfc.patch_kernel_bytes(mali_ph + b"\x00" * 64 + mali_ph + nvt_ph, fake_mali, fake_nvt, strict_mali_sha256=False)

        kernel = b"\xAA" * 128 + mali_ph + b"\xBB" * 64 + nvt_ph + b"\xCC" * 32
        patched, report = pfc.patch_kernel_bytes(kernel, fake_mali, fake_nvt, strict_mali_sha256=False)
        self.assertEqual(len(patched), len(kernel))
        self.assertEqual(report["mali_offset"], 128)
        self.assertEqual(report["nvt_offset"], 128 + pfc.MALI_SIZE + 64)
        self.assertEqual(patched[128 : 128 + pfc.MALI_SIZE], fake_mali)
        self.assertEqual(patched[report["nvt_offset"] : report["nvt_offset"] + pfc.NVT_SIZE], fake_nvt)

    @unittest.skipUnless(REAL_MALI_FW.is_file() and REAL_NVT_BOE_FW.is_file(), "local firmware blobs absent")
    def test_patch_with_real_local_firmware(self):
        mali_ph = pfc.generate_placeholder(pfc.MALI_SIZE, pfc.MALI_MAGIC_PREFIX, pfc.MALI_SEED_TAG, pfc.MALI_ZERO_REMAP)
        nvt_ph = pfc.generate_placeholder(pfc.NVT_SIZE, pfc.NVT_MAGIC_PREFIX, pfc.NVT_SEED_TAG, pfc.NVT_ZERO_REMAP)
        mali_fw = REAL_MALI_FW.read_bytes()
        nvt_fw = REAL_NVT_BOE_FW.read_bytes()
        kernel = b"\x01" * 4096 + nvt_ph + b"\x02" * 4096 + mali_ph + b"\x03" * 4096
        patched, report = pfc.patch_kernel_bytes(kernel, mali_fw, nvt_fw)
        self.assertEqual(report["mali_sha256"], hashlib.sha256(mali_fw).hexdigest())
        self.assertEqual(report["nvt_sha256"], hashlib.sha256(nvt_fw).hexdigest())
        self.assertEqual(len(patched), len(kernel))
        self.assertNotIn(pfc.MALI_MAGIC_PREFIX, patched)
        self.assertNotIn(pfc.NVT_MAGIC_PREFIX, patched)


if __name__ == "__main__":
    unittest.main()
