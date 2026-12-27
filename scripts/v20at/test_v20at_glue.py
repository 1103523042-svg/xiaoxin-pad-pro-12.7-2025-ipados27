#!/usr/bin/env python3
"""Pure-Linux unit tests for reconstructed v20at glue modules."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
CI_REPO = HERE.parents[1]
UNIXNU_DIR = Path("/home/yuan/shuaji/repos/UniXNU")
STORAGE_BUILD = Path(
    "/home/yuan/shuaji/repos/UniXNU-tb375fc/drivers/ipados27-nativemali/mt6897-drivers/storage-build"
)
BINDINGS_REF = STORAGE_BUILD / "storage-24A446-bindings.S"
ABS_REF = STORAGE_BUILD / "storage-24A446-abs.S"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


s4 = _load("stage4_builder_test", HERE / "stage4_builder.py")
m2c = _load("m2c_builder_test", HERE / "m2c_builder.py")
adt_helpers = _load("adt_helpers_test", HERE / "adt_helpers.py")


def _parse_reference_abs(path: Path) -> dict[str, int]:
    """Invert storage-24A446-abs.S back to unslid 24A446 kernelcache VAs."""
    bindings: dict[str, int] = {}
    for line in path.read_text().splitlines():
        m = re.match(r"^\.set\s+([^,\s]+)\.original,\s+(0x[0-9a-fA-F]+)$", line)
        if m:
            slid = int(m.group(2), 16)
            unslid = (slid - s4.PRELINK_SLIDE) & ((1 << 64) - 1)
            bindings[m.group(1)] = unslid
    return bindings


def _parse_reference_parent_vt(path: Path) -> list[tuple[str, list[tuple[str, int]]]]:
    text = path.read_text()
    marker = ".globl __ZTV20IOBlockStorageDevice\n__ZTV20IOBlockStorageDevice:\n"
    idx = text.index(marker) + len(marker)
    specs: list[tuple[str, int]] = []
    zeros_seen = 0
    for line in text[idx:].splitlines():
        line = line.strip()
        if line == ".quad 0":
            zeros_seen += 1
            continue
        m = re.match(r"^\.quad\s+([^@]+)@AUTH\(ia,\s*(\d+),\s*addr\)$", line)
        if not m:
            break
        specs.append((m.group(1), int(m.group(2))))
    assert zeros_seen == 2
    return [("__ZTV20IOBlockStorageDevice", specs)]


def _build_synthetic_macho_vtable(
    vtable_sym: str,
    slot_specs: list[tuple[str, int]],
    extra_undef_syms: list[str] = (),
) -> bytes:
    """Create a minimal valid 64-bit ARM Mach-O relocatable .o with one vtable."""
    n_slots = len(slot_specs)
    vt_size = 16 + n_slots * 8
    sec_data = bytearray(vt_size)
    # Build symbol table: [vtable_sym (defined sect 1), unique slot syms + extra_undefs (N_UNDF|N_EXT)]
    undef_names: list[str] = []
    for sym, _ in slot_specs:
        if sym not in undef_names:
            undef_names.append(sym)
    for sym in extra_undef_syms:
        if sym not in undef_names:
            undef_names.append(sym)

    all_syms = [vtable_sym, *undef_names]
    sym_index = {nm: i for i, nm in enumerate(all_syms)}

    strtab = bytearray(b"\x00")
    strx_map: dict[str, int] = {}
    for nm in all_syms:
        strx_map[nm] = len(strtab)
        strtab.extend(nm.encode("ascii") + b"\x00")

    relocs = bytearray()
    for slot_idx, (sym, qword) in enumerate(slot_specs):
        r_addr = 16 + slot_idx * 8
        struct.pack_into("<Q", sec_data, r_addr, qword)
        r_symnum = sym_index[sym]
        # r_extern=1 (bit 27), r_length=3 (8-byte ptr, bits 26:25), r_pcrel=0
        r_word = (1 << 27) | (3 << 25) | r_symnum
        relocs.extend(struct.pack("<iI", r_addr, r_word))

    header_size = 32
    seg_cmd_size = 72 + 80
    sym_cmd_size = 24
    data_off = header_size + seg_cmd_size + sym_cmd_size
    reloff = data_off + len(sec_data)
    symoff = reloff + len(relocs)
    symtab_bytes = bytearray()
    # Symbol 0: defined vtable symbol in section 1 at vmaddr 0x100
    symtab_bytes.extend(struct.pack("<IBBHQ", strx_map[vtable_sym], 0x0F, 1, 0, 0x100))
    for nm in undef_names:
        symtab_bytes.extend(struct.pack("<IBBHQ", strx_map[nm], 0x01, 0, 0, 0))
    stroff = symoff + len(symtab_bytes)

    hdr = struct.pack("<8I", 0xFEEDFACF, 0x0100000C, 2, 1, 2, seg_cmd_size + sym_cmd_size, 0, 0)
    seg_cmd = struct.pack(
        "<II16sQQQQIIII",
        0x19, seg_cmd_size, b"",
        0x100, vt_size, data_off, vt_size,
        3, 3, 1, 0,
    )
    sect = struct.pack(
        "<16s16sQQIIIIIIII",
        b"__const", b"__DATA_CONST",
        0x100, vt_size, data_off, 3,
        reloff, n_slots, 0, 0, 0, 0,
    )
    sym_cmd = struct.pack("<6I", 0x02, sym_cmd_size, symoff, len(all_syms), stroff, len(strtab))
    return bytes(hdr + seg_cmd + sect + sym_cmd + sec_data + relocs + symtab_bytes + strtab)


class V20atGlueTests(unittest.TestCase):
    def test_emit_bti_stubs_exact_match(self):
        bindings = _parse_reference_abs(ABS_REF)
        parent_vt = _parse_reference_parent_vt(BINDINGS_REF)
        self.assertEqual(len(bindings), 14)
        self.assertEqual(len(parent_vt[0][1]), 190)

        stubs_asm, abs_asm = s4.emit_bti_stubs_asm(bindings, parent_vt)
        self.assertEqual(stubs_asm, BINDINGS_REF.read_text())
        self.assertEqual(abs_asm, ABS_REF.read_text())

    def test_parse_object_vtable_and_slot16_patch(self):
        legacy_sym = "__ZN15OSMetaClassBase25_RESERVEDOSMetaClassBase3Ev"
        dispatch_sym = "__ZN15OSMetaClassBase8DispatchE5IORPC"
        slots: list[tuple[str, int]] = []
        for i in range(18):
            pac = (1 << 63) | (1 << 48) | ((0x1000 + i) << 32)
            sym = legacy_sym if i == 16 else f"__slot_{i}"
            slots.append((sym, pac))

        obj = bytearray(_build_synthetic_macho_vtable("__ZTV10FakeDevice", slots, extra_undef_syms=[dispatch_sym]))
        compiled, vt_va, symoff, symcount, stroff = s4.parse_object_vtable(bytes(obj), "__ZTV10FakeDevice")
        self.assertEqual(vt_va, 0x100)
        self.assertEqual(len(compiled), 18)
        self.assertEqual(compiled[16][0], legacy_sym)
        self.assertEqual((compiled[16][1] >> 32) & 0xFFFF, 0x1010)
        self.assertEqual((compiled[16][1] >> 48) & 1, 1)
        self.assertEqual((compiled[16][1] >> 63) & 1, 1)

        # Verify reloc_off patches slot 16 symbol index exactly like build_m2d_storage.py
        dispatch_indices = []
        for idx in range(symcount):
            strx, kind, _, _, _ = struct.unpack_from("<IBBHQ", obj, symoff + 16 * idx)
            at = stroff + strx
            nm = obj[at : obj.index(b"\x00", at)].decode()
            if kind == 1 and nm == dispatch_sym:
                dispatch_indices.append(idx)
        self.assertEqual(len(dispatch_indices), 1)
        reloc_off = compiled[16][2]
        orig_word = struct.unpack_from("<I", obj, reloc_off)[0]
        struct.pack_into("<I", obj, reloc_off, (orig_word & 0xFF000000) | dispatch_indices[0])

        compiled2, _, _, _, _ = s4.parse_object_vtable(bytes(obj), "__ZTV10FakeDevice")
        self.assertEqual(compiled2[16][0], dispatch_sym)

    def test_parse_object_vtable_stops_before_trailing_padding(self):
        slots = [("_sym_0", 0x8001000000000000), ("_sym_1", 0x8001000100000000)]
        obj = bytearray(_build_synthetic_macho_vtable("__ZTV10PaddedFake", slots))
        # Append an 8-byte non-relocated trailing padding qword to section 1 (size += 8)
        seg_off = 32
        sect_off = seg_off + 72
        sec_size = struct.unpack_from("<Q", obj, sect_off + 40)[0]
        sec_fo = struct.unpack_from("<I", obj, sect_off + 48)[0]
        pad_fo = sec_fo + sec_size
        obj[pad_fo:pad_fo] = b"\x00" * 8
        struct.pack_into("<Q", obj, sect_off + 40, sec_size + 8)
        # Shift reloff and symoff/stroff after the inserted padding
        reloff = struct.unpack_from("<I", obj, sect_off + 56)[0]
        struct.pack_into("<I", obj, sect_off + 56, reloff + 8)
        symcmd_off = seg_off + 72 + 80
        symoff, nsyms, stroff, strsize = struct.unpack_from("<4I", obj, symcmd_off + 8)
        struct.pack_into("<4I", obj, symcmd_off + 8, symoff + 8, nsyms, stroff + 8, strsize)
        # Update segment filesize & vmsize
        vmsize, _fileoff, filesize = struct.unpack_from("<QQQ", obj, seg_off + 32)
        struct.pack_into("<Q", obj, seg_off + 32, vmsize + 8)
        struct.pack_into("<Q", obj, seg_off + 48, filesize + 8)

        compiled, _, _, _, _ = s4.parse_object_vtable(bytes(obj), "__ZTV10PaddedFake")
        self.assertEqual([s[0] for s in compiled], ["_sym_0", "_sym_1"])

    def test_m2c_builder_record_and_command_rewrite(self):
        with tempfile.TemporaryDirectory() as td:
            obj_dir = Path(td)
            rec_path = obj_dir / "bsd/DEVELOPMENT/bsd_init.o.json"
            rec_path.parent.mkdir(parents=True)
            sample = {
                "directory": "/tmp/xnu-build",
                "file": "/tmp/xnu/bsd/kern/bsd_init.c",
                "output": "/tmp/xnu-build/bsd_init.o",
                "arguments": [
                    "clang",
                    "-DXNU_NATIVE_LEGACY_DISPLAY=0",
                    "-DXNU_OWNER_ROOT_AUDIT=0",
                    "-MD",
                    "-MF", "/tmp/xnu-build/bsd_init.d",
                    "-MT", "/tmp/xnu-build/bsd_init.o",
                    "-c", "/tmp/xnu/bsd/kern/bsd_init.c",
                    "-o", "/tmp/xnu-build/bsd_init.o",
                ],
            }
            # Trailing comma like real XNU compile_commands fragments
            rec_path.write_text(json.dumps(sample) + ",\n")
            orig_obj_dir = m2c._s4.OBJ_DIR
            try:
                m2c._s4.OBJ_DIR = obj_dir
                rec = m2c.load_compile_record("bsd/DEVELOPMENT/bsd_init.o.json")
            finally:
                m2c._s4.OBJ_DIR = orig_obj_dir

            cmd = m2c.build_compile_command(
                rec,
                Path("/work/bsd_init.c"),
                Path("/work/bsd_init.o"),
                prepend_flags=["-I", "/work/va47-include"],
                append_flags=["-DXNU_NATIVE_LEGACY_DISPLAY=1", "-DXNU_OWNER_ROOT_AUDIT=1"],
                drop_prefixes=("-DXNU_NATIVE_LEGACY_DISPLAY=", "-DXNU_OWNER_ROOT_AUDIT="),
            )
            self.assertEqual(cmd[:3], ["clang", "-I", "/work/va47-include"])
            self.assertNotIn("-MD", cmd)
            self.assertNotIn("-MF", cmd)
            self.assertNotIn("-MT", cmd)
            self.assertNotIn("-DXNU_NATIVE_LEGACY_DISPLAY=0", cmd)
            self.assertNotIn("-DXNU_OWNER_ROOT_AUDIT=0", cmd)
            self.assertIn("/work/bsd_init.c", cmd)
            self.assertIn("/work/bsd_init.o", cmd)
            self.assertEqual(cmd[-2:], ["-DXNU_NATIVE_LEGACY_DISPLAY=1", "-DXNU_OWNER_ROOT_AUDIT=1"])

    def test_adt_helpers_roundtrip_real_tb375fc_dts(self):
        sys.path.insert(0, str(UNIXNU_DIR / "scripts"))
        from unixnu import devicetree  # noqa: E402

        with tempfile.TemporaryDirectory() as td:
            dtb = Path(td) / "tb375fc.dtb"
            dts = CI_REPO / "dts/tb375fc.dts"
            dts_inc = CI_REPO / "soc/mt6897/dts"
            subprocess.run(
                ["dtc", "-I", "dts", "-O", "dtb", "-i", str(dts_inc), "-o", str(dtb), str(dts)],
                check=True,
                capture_output=True,
            )
            config = {
                "adt": {
                    "root": {"string": {"model": "iPad17,3", "target-type": "J820", "compatible": "J820AP"}},
                    "defaults": {"u32": {"vmm-present": 1, "sleep-disabled": 1}},
                    "chosen": {"u32": {"kernel-ctrr-to-be-enabled": 0}},
                },
                "payload": {
                    "dram_size": "0x10bc00000",
                    "adt": {
                        "chip_id": "0x8142",
                        "owned_memory_size": "0x10000000",
                        "packed_data_ramdisk": True,
                        "persistent_data": True,
                    },
                },
            }
            raw_adt = devicetree.generate(
                dtb, config, unique_chip_id="0x893b0ec13e50", data=True, trust=True, root_policies=True
            )
            tree, end = adt_helpers.parse(raw_adt)
            self.assertEqual(end, len(raw_adt))
            reencoded = adt_helpers.encode(tree)
            self.assertEqual(reencoded, raw_adt)

    def test_verified_root_public_anchor(self):
        mod = _load("vr_manifest_test", UNIXNU_DIR / "kits/VerifiedRoot/tools/manifest.py")
        pub = CI_REPO / "package/root-key/owner-public.pem"
        anchor = mod.public_anchor(pub)
        self.assertEqual(len(anchor), 395)
        self.assertEqual(anchor[:8], b"VROOTKEY")


if __name__ == "__main__":
    unittest.main()
