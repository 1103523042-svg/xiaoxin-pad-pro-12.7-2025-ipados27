#!/usr/bin/env python3
"""Pure-Linux TB375FC (BOE) iPadOS 27.0.1 (24A446) vendor_boot_a packer & verifier.

Zero macOS / mtools dependency:
  - Builds inner FAT32 ('TB375FCXNU') and outer FAT16 ('TB375FCESP') via pure-Python fat_tool.py
  - Builds XnuLz.efi natively on Linux via EDK2 CLANGPDB + ci-repo/uefi/XnuLzPkg
  - Generates ADT via dtc + UniXNU devicetree.py + adt_helpers.py
  - Compresses fatpart.lzma & kernel.lzma (LZMA-Alone, 1 MiB dict) and verifies both via EDK2 LzmaDec.c
  - Packs 64 MiB Android vendor_boot v4 preserving stock fragments & vbmeta via pack_vendor_fat.py
  - Verifies full end-to-end readback, fsck.fat -n on both FAT images, DarwinBoot.c C harness, and test-kernel-parser.py
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import importlib.util
import json
import lzma
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import tomllib
import zlib

HERE = Path(__file__).resolve().parent
CI_REPO = HERE.parents[1]
SHUAJI = CI_REPO.parent
UNIXNU = SHUAJI / "repos/UniXNU"
DARWINBOOT_DRV = UNIXNU / "drivers/DarwinBoot/DarwinBootPkg/Driver"
TEST_KERNEL_PARSER = UNIXNU / "drivers/DarwinBoot/Test/test-kernel-parser.py"
TRUST_APPEND = UNIXNU / "scripts/trust-append-module.py"
PROFILE_TOML = UNIXNU / "profiles/os/ipados-27.0.1-24A446/profile.toml"
DTS_SRC = CI_REPO / "dts/tb375fc.dts"
MT6897_DTS_DIR = CI_REPO / "soc/mt6897/dts"
XNULZ_PKG_SRC = CI_REPO / "uefi/XnuLzPkg"
AUDIO_INFO_PLIST = CI_REPO / "nativemali/drivers/ipados27-nativemali/mt6897-drivers/audio-m9/ref/Info.plist"
CRYPTEX_APPOS_JSON = CI_REPO / "nativemali/drivers/ipados27-nativemali/m2d-scripts/cryptex-appos-cdhashes.json"

MU_BASECORE = SHUAJI / "work/uefi-tb375fc/Mu_Basecore"
EDK2_CONF = SHUAJI / "work/edk2-conf"
VERIFY_LZMADEC = SHUAJI / "tools/bin/verify_lzmadec"

WIN_SIZE = 0x100000000

sys.path.insert(0, str(UNIXNU / "scripts"))
sys.path.insert(0, str(HERE))
from unixnu import devicetree  # noqa: E402
import adt_helpers  # noqa: E402
import fat_tool  # noqa: E402
import pack_vendor_fat  # noqa: E402

_orig_hardware_properties = devicetree.hardware_properties


def _hardware_properties_with_aapl_phandle(entry, handles, base=0):
    props = _orig_hardware_properties(entry, handles, base)
    for key in ("phandle", "linux,phandle"):
        if key in entry.properties:
            handle = entry.scalar(key)
            if handle and not any(k == "AAPL,phandle" for k, _ in props):
                props.append(("AAPL,phandle", struct.pack("<I", handle)))
            break
    return props


devicetree.hardware_properties = _hardware_properties_with_aapl_phandle


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def lzma_compress_explicit(raw: bytes, dict_size: int = 1 << 20) -> bytes:
    stream = lzma.compress(
        raw,
        format=lzma.FORMAT_ALONE,
        filters=[{"id": lzma.FILTER_LZMA1, "dict_size": dict_size, "lc": 3, "lp": 0, "pb": 2}],
    )
    out = stream[:5] + struct.pack("<Q", len(raw)) + stream[13:]
    assert struct.unpack("<BIQ", out[:13]) == (0x5D, dict_size, len(raw))
    assert lzma.decompress(out, format=lzma.FORMAT_ALONE) == raw
    return out


def fsck_fat_check(img_path: Path, label: str) -> None:
    fsck = shutil.which("fsck.fat") or "/usr/sbin/fsck.fat"
    res = subprocess.run([fsck, "-n", str(img_path)], capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"fsck.fat -n FAILED on {label} ({img_path}):\n{res.stdout}\n{res.stderr}")


def dump_adt_nodes(buf: bytes, pos: int = 0, path: str = ""):
    nprop, nch = struct.unpack_from("<II", buf, pos)
    pos += 8
    props = {}
    for _ in range(nprop):
        k = buf[pos : pos + 32].split(b"\x00", 1)[0].decode("latin1")
        pos += 32
        plen = struct.unpack_from("<I", buf, pos)[0] & 0x7FFFFFFF
        pos += 4
        v = buf[pos : pos + plen]
        pos += (plen + 3) & ~3
        props[k] = v
    name = props.get("name", b"?").rstrip(b"\x00").decode("latin1")
    cur = f"{path}/{name}" if path else f"/{name}"
    out = {cur: props}
    for _ in range(nch):
        pos, child = dump_adt_nodes(buf, pos, cur)
        out.update(child)
    return pos, out


def compute_owner_boot_manifest_hash(roots_dir: Path) -> bytes:
    def env_sha384(role: str) -> bytes:
        h = hashlib.sha384()
        h.update((roots_dir / "policies" / role / "manifest.header.bin").read_bytes())
        with (roots_dir / "policies" / role / "hashes.bin").open("rb") as f:
            while chunk := f.read(4 << 20):
                h.update(chunk)
        return h.digest()

    bmh = hashlib.sha384()
    bmh.update(b"VerifiedRoot.OwnerBootSet.v1\x00")
    bmh.update(b"\x01")
    bmh.update(env_sha384("OS"))
    bmh.update(b"\x02")
    bmh.update(env_sha384("SystemOS"))
    digest = bmh.digest()
    assert len(digest) == 48
    return digest


def build_boe_adt(work_dir: Path, os_uuid: str, boot_manifest_hash: bytes) -> bytes:
    print("[1/5] Building BOE 7.65 GiB ADT (PackedRAMDisk + RootPolicies + GpuAddon + E/P clusters)...", flush=True)
    dtb = work_dir / "tb375fc-boe.dtb"
    subprocess.run(
        ["dtc", "-I", "dts", "-O", "dtb", "-i", str(MT6897_DTS_DIR), "-o", str(dtb), str(DTS_SRC)],
        check=True,
    )

    profile = tomllib.loads(PROFILE_TOML.read_text())
    adt_cfg = json.loads(json.dumps(profile["adt"]))
    adt_cfg.setdefault("defaults", {}).setdefault("u32", {})["vmm-present"] = 1
    adt_cfg.setdefault("defaults", {}).setdefault("u32", {})["sleep-disabled"] = 1
    adt_cfg.setdefault("defaults", {}).setdefault("u32", {})["kern.maxvnodes"] = 66560
    adt_cfg.setdefault("chosen", {}).setdefault("u32", {})["kernel-ctrr-to-be-enabled"] = 0
    adt_cfg.setdefault("chosen", {}).setdefault("u32", {})["display-scale"] = 2
    adt_cfg.setdefault("chosen", {}).setdefault("u32", {})["display-rotation"] = 270
    adt_cfg.setdefault("chosen", {}).setdefault("bytes", {})["boot-manifest-hash"] = boot_manifest_hash.hex()
    prod_str = adt_cfg.setdefault("product", {}).setdefault("string", {})
    prod_str.setdefault("product-name", "iPad Pro (13-inch)")
    prod_str.setdefault("product-description", "iPad Pro (13-inch)")
    prod_str.setdefault("artwork-device-idiom", "pad")
    prod_str["artwork-display-gamut"] = "sRGB"
    prod_str["ideal-screen-colorspace"] = "sRGB"
    prod_u32 = adt_cfg.setdefault("product", {}).setdefault("u32", {})
    prod_u32["artwork-scale-factor"] = 2
    prod_u32.pop("artwork-device-subtype", None)
    prod_u32["oled-display"] = 0
    prod_u32["thin-bezel"] = 1
    prod_u32["supports-apple-pencil"] = 1

    config = {
        "adt": adt_cfg,
        "payload": {
            "dram_size": "0x10BC00000",
            "adt": {
                "chip_id": "0x8142",
                "owned_memory_size": "0x10000000",
                "root_match_volume_uuid": os_uuid,
                "packed_data_ramdisk": True,
                "persistent_data": True,
            },
        },
    }
    base_adt = devicetree.generate(
        dtb, config, unique_chip_id="0x893b0ec13e50", data=True, trust=True, root_policies=True
    )
    tree, end = adt_helpers.parse(base_adt)
    assert end == len(base_adt)

    ch_idx = next(i for i, c in enumerate(tree[1]) if dict(c[0]).get("name", b"").rstrip(b"\0") == b"chosen")
    ch_props = [
        (k, v)
        for k, v in tree[1][ch_idx][0]
        if k not in ("darwinboot-memory-size", "boot-manifest-hash")
    ]
    ch_props.append(("boot-manifest-hash", boot_manifest_hash))
    ch_props.append(("mac-address-wifi0", bytes([0x02, 0x37, 0x5F, 0xC0, 0x00, 0x01])))
    ch_props.append(("mac-address-bluetooth0", bytes([0x02, 0x37, 0x5F, 0xC0, 0x00, 0x02])))
    ch_props.append(("darwinboot-memory-size", struct.pack("<Q", WIN_SIZE)))

    ch_children = list(tree[1][ch_idx][1])
    mm_idx = next(i for i, c in enumerate(ch_children) if dict(c[0]).get("name", b"").rstrip(b"\0") == b"memory-map")
    mm_props = [
        (k, v)
        for k, v in ch_children[mm_idx][0]
        if k not in ("RAMDisk", "PackedRAMDisk", "GpuAddon", "RootPolicies")
    ]
    mm_props.append(("PackedRAMDisk", bytes(16)))
    mm_props.append(("GpuAddon", bytes(16)))
    mm_props.append(("RootPolicies", bytes(16)))
    ch_children[mm_idx] = (mm_props, ch_children[mm_idx][1])
    tree[1][ch_idx] = (ch_props, ch_children)

    # Heterogeneous E/P cluster tags (cpu0..3 = E A510, cpu4..7 = P A715)
    c_idx = next(i for i, c in enumerate(tree[1]) if dict(c[0]).get("name", b"").rstrip(b"\0") == b"cpus")
    new_cpus = []
    for child in tree[1][c_idx][1]:
        cname = dict(child[0]).get("name", b"").rstrip(b"\0").decode()
        cprops = [(k, v) for k, v in child[0] if k != "cluster-type"]
        if cname in ("cpu0", "cpu1", "cpu2", "cpu3"):
            cprops.append(("cluster-type", struct.pack("<I", ord("E"))))
        elif cname in ("cpu4", "cpu5", "cpu6", "cpu7"):
            cprops.append(("cluster-type", struct.pack("<I", ord("P"))))
        new_cpus.append((cprops, child[1]))
    tree[1][c_idx] = (tree[1][c_idx][0], new_cpus)

    armio_idx = next(i for i, c in enumerate(tree[1]) if dict(c[0]).get("name", b"").rstrip(b"\0") == b"arm-io")
    armio_children = list(tree[1][armio_idx][1])
    if not any(dict(ch[0]).get("name", b"").rstrip(b"\0") == b"disp0" for ch in armio_children):
        armio_children.append((
            [
                ("name", b"disp0\x00"),
                ("device_type", b"display-subsystem\x00"),
                ("compatible", b"tb375fc,display\x00"),
            ],
            [],
        ))
    if not any(dict(ch[0]).get("name", b"").rstrip(b"\0") == b"wlan" for ch in armio_children):
        armio_children.append((
            [
                ("name", b"wlan\x00"),
                ("device_type", b"wlan\x00"),
                ("compatible", b"tb375fc,wlan\x00"),
                ("local-mac-address", bytes([0x02, 0x37, 0x5F, 0xC0, 0x00, 0x01])),
            ],
            [],
        ))
    if not any(dict(ch[0]).get("name", b"").rstrip(b"\0") == b"bluetooth" for ch in armio_children):
        armio_children.append((
            [
                ("name", b"bluetooth\x00"),
                ("device_type", b"bluetooth\x00"),
                ("compatible", b"mediatek,mt6897-bt\x00"),
                ("transport-encoding", struct.pack("<I", 1)),
                ("transport-speed", struct.pack("<I", 3200000)),
                ("local-mac-address", bytes([0x02, 0x37, 0x5F, 0xC0, 0x00, 0x02])),
                ("status", b"okay\x00"),
            ],
            [],
        ))
    tree[1][armio_idx] = (tree[1][armio_idx][0], armio_children)

    if not any(dict(c[0]).get("name", b"").rstrip(b"\0") == b"buttons" for c in tree[1]):
        tree[1].append((
            [
                ("name", b"buttons\x00"),
                ("compatible", b"buttons\x00"),
                ("device_type", b"buttons\x00"),
                ("button-names", b"hold\x00voldown\x00volup\x00"),
                ("home-button-type", struct.pack("<I", 2)),
            ],
            [],
        ))

    adt = adt_helpers.encode(tree)
    assert b"ephemeral-storage" not in adt, "ADT must NOT contain ephemeral-storage!"
    adt_path = work_dir / "kernel.macho.adt"
    adt_path.write_bytes(adt)
    print(f"      PASS: {adt_path.name} ({len(adt):,} B, sha256={sha256_bytes(adt)[:16]}...)", flush=True)
    return adt


def build_xnulz_linux(
    work_dir: Path,
    vol_size: int,
    kernel_off: int,
    kernel_size: int,
    adt_off: int,
    adt_size: int,
    boot_args: str,
) -> Path:
    print("[2/5] Building XnuLz.efi natively on Linux (EDK2 CLANGPDB)...", flush=True)
    build_root = work_dir / "xnulz-build"
    if build_root.exists():
        shutil.rmtree(build_root)
    shutil.copytree(XNULZ_PKG_SRC, build_root / "XnuLzPkg")

    (build_root / "XnuLzPkg/Application/XnuLz/Layout.h").write_text(
        "// FAT layout for the iPadOS 27.0.1 (24A446) TB375FC BOE payload.\n"
        "#ifndef XNULZ_LAYOUT_H_\n"
        "#define XNULZ_LAYOUT_H_\n"
        f"#define KNULZ_VOLUME_SIZE {vol_size}ULL\n"
        f"#define KNULZ_KERNEL_OFF  {kernel_off}ULL\n"
        f"#define KNULZ_KERNEL_SIZE {kernel_size}ULL\n"
        f"#define KNULZ_ADT_OFF     {adt_off}ULL\n"
        f"#define KNULZ_ADT_SIZE    {adt_size}ULL\n"
        "#endif\n"
    )
    xnulz_c = build_root / "XnuLzPkg/Application/XnuLz/XnuLz.c"
    src = xnulz_c.read_text()
    old_args = '#define XNULZ_KERNEL_ARGS    L"-v serial=3 timebase-hz=24000000 keepsyms=1 use_contiguous_hint=0"'
    assert old_args in src, "Expected default XNULZ_KERNEL_ARGS define in XnuLz.c"
    src = src.replace(old_args, f'#define XNULZ_KERNEL_ARGS    L"{boot_args}"', 1)
    src = src.replace(
        'Print (L"\\nXNULZ: TB375FC iPadOS27 XNU preloader start\\n");',
        'Print (L"\\nXNULZ: TB375FC iPadOS27 BOE (Verified OS+SystemOS + 64G Persist Data) start\\n");',
        1,
    )
    xnulz_c.write_text(src)

    env = dict(os.environ)
    env["PATH"] = f"{MU_BASECORE / 'BaseTools/BinWrappers/PosixLike'}:{env.get('PATH', '')}"
    env["WORKSPACE"] = str(build_root)
    env["PACKAGES_PATH"] = f"{build_root}:{UNIXNU / 'package'}:{MU_BASECORE}"
    env["EDK_TOOLS_PATH"] = str(MU_BASECORE / "BaseTools")
    env["CONF_PATH"] = str(EDK2_CONF)
    env["PYTHON_COMMAND"] = "python3"

    log_path = build_root / "build-xnulz.log"
    with log_path.open("w") as logf:
        res = subprocess.run(
            ["build", "-a", "AARCH64", "-t", "CLANGPDB", "-b", "RELEASE", "-p", "XnuLzPkg/XnuLzPkg.dsc"],
            cwd=build_root,
            env=env,
            stdout=logf,
            stderr=subprocess.STDOUT,
        )
    if res.returncode != 0:
        raise RuntimeError(f"XnuLz.efi build FAILED:\n{log_path.read_text()[-4000:]}")
    dst = work_dir / "XnuLz.efi"
    shutil.copy2(build_root / "Build/XnuLzPkg/RELEASE_CLANGPDB/AARCH64/XnuLz.efi", dst)
    assert (boot_args + "\0").encode("utf-16le") in dst.read_bytes(), "boot_args missing from XnuLz.efi"
    print(f"      PASS: {dst.name} ({dst.stat().st_size:,} B, UTF-16LE boot-args verified)", flush=True)
    return dst


def build_gpu_addon(
    work_dir: Path,
    bundle_dir: Path,
    wallpaper_bg: Path | None,
    wallpaper_floating: Path | None,
    ipa_installer_dir: Path | None,
) -> Path:
    assert (bundle_dir / "NativeAdrenoMetal").is_file(), f"Missing {bundle_dir}/NativeAdrenoMetal"
    assert not (bundle_dir / "libvulkan_panfrost.dylib").exists(), "native-mali must NOT ship libvulkan_panfrost.dylib!"

    files: list[tuple[str, int, bytes]] = []
    for p in sorted(x for x in bundle_dir.rglob("*") if x.is_file()):
        rel = p.relative_to(bundle_dir).as_posix()
        mode = 0o755 if p.name in ("NativeAdrenoMetal", "ShengAudio.bin") else 0o644
        files.append((f"addons/NativeAdrenoMetal.bundle/{rel}", mode, p.read_bytes()))
    files.append(("addons/NativeAdrenoMetal.publish", 0o644, b"1\n"))

    # Stage ShengAudio.driver cleanly for AudioServerPlugIn loading
    sheng_bin = bundle_dir / "audio/ShengAudio.bin"
    sheng_cr = bundle_dir / "audio/CodeResources"
    if sheng_bin.is_file() and sheng_cr.is_file() and AUDIO_INFO_PLIST.is_file():
        files.append(("audio/ShengAudio.driver/ShengAudio", 0o755, sheng_bin.read_bytes()))
        files.append(("audio/ShengAudio.driver/Info.plist", 0o644, AUDIO_INFO_PLIST.read_bytes()))
        files.append(("audio/ShengAudio.driver/_CodeSignature/CodeResources", 0o644, sheng_cr.read_bytes()))

    for src_dir, dst_prefix in ((wallpaper_bg, "wallpaper"), (wallpaper_floating, "wallpaper-floating")):
        if src_dir is not None and src_dir.is_dir():
            for p in sorted(x for x in src_dir.rglob("*") if x.is_file()):
                rel = p.relative_to(src_dir).as_posix()
                files.append((f"{dst_prefix}/{rel}", 0o644, p.read_bytes()))

    if ipa_installer_dir is not None:
        ipa_bin = ipa_installer_dir / "tb375fc-ipa-install"
        if ipa_bin.is_file():
            files.append(("preboot/Cryptexes/App/usr/libexec/webinspectord", 0o755, ipa_bin.read_bytes()))

    body = bytearray()
    for name, mode, data in files:
        enc = name.encode() + b"\x00"
        assert len(enc) <= 160 and ".." not in name.split("/") and not name.startswith("/")
        packed = zlib.compress(data, 9)
        body.extend(struct.pack("<IIQQ", len(enc), mode, len(data), len(packed)))
        body.extend(enc + bytes(-len(enc) % 8))
        body.extend(packed + bytes(-len(packed) % 8))
    blob = b"NGPUADD2" + struct.pack("<IIQ", len(files), 0, 24 + len(body)) + bytes(body)
    out = work_dir / "kernel.macho.gpuaddon"
    out.write_bytes(blob)
    print(f"      Built {out.name}: {len(files)} files, {len(blob):,} B (compressed NGPUADD2)", flush=True)
    return out


def build_trustcache(
    work_dir: Path,
    base_tc: Path,
    trust_json: Path,
    ipa_installer_dir: Path | None,
    appsync_report: Path | None,
) -> Path:
    trust = json.loads(trust_json.read_text())
    hashes: list[str] = [trust["bundle_cdhash"]]
    for k in ("audio_hal_cdhash", "panvk_cdhash"):
        if k in trust:
            hashes.append(trust[k])
    if CRYPTEX_APPOS_JSON.is_file():
        hashes.extend(json.loads(CRYPTEX_APPOS_JSON.read_text()))
    if ipa_installer_dir is not None and (ipa_installer_dir / "build.json").is_file():
        hashes.append(json.loads((ipa_installer_dir / "build.json").read_text())["cdhash"])
    if appsync_report is not None and appsync_report.is_file():
        rep = json.loads(appsync_report.read_text())
        for info in rep.get("files", {}).values():
            hashes.append(info["cdhash"])
    # Deduplicate preserving order
    uniq = list(dict.fromkeys(h.lower() for h in hashes))
    out = work_dir / "kernel.macho.trustcache"
    subprocess.run([sys.executable, str(TRUST_APPEND), str(base_tc), str(out), *uniq], check=True)
    return out


def verify_all_with_darwinboot_c(
    work_dir: Path,
    kernel: bytes,
    adt: bytes,
    tc: bytes,
    dbr: bytes,
    gpuaddon: bytes,
    vroot: bytes,
) -> dict:
    source = (DARWINBOOT_DRV / "DarwinBoot.c").read_text()
    parse_hdr_src = source[source.index("STATIC\nEFI_STATUS\nParseKernelHeader (") : source.index("STATIC\nBOOLEAN\nAdtNode (")]
    adt_node_src = source[source.index("STATIC\nBOOLEAN\nAdtNode (") : source.index("STATIC\nEFI_STATUS\nGetMap (")]

    c_src = (
        """
#include <stdint.h>
#include <stddef.h>
#include <stdlib.h>
#include <string.h>
#include "WindowSize.h"
typedef uint8_t UINT8; typedef uint32_t UINT32; typedef uint64_t UINT64;
typedef size_t UINTN; typedef int BOOLEAN; typedef char CHAR8; typedef uint64_t EFI_STATUS;
#define STATIC static
#define CONST const
#define VOID void
#define TRUE 1
#define FALSE 0
#define MAX_UINTN SIZE_MAX
#define MAX_UINT64 UINT64_MAX
#define EFI_SUCCESS 0ULL
#define EFI_LOAD_ERROR 1ULL
#define EFI_UNSUPPORTED 3ULL
#define EFI_ERROR(x) ((x) != 0)
#define EFI_PAGE_SIZE 4096ULL
#define EFI_PAGE_MASK 4095ULL
#define SIZE_16KB (16ULL << 10)
#define SIZE_2MB (2ULL << 20)
#define SIZE_256MB (256ULL << 20)
#define WINDOW_SIZE SIZE_256MB
#define BLOCK_SIZE SIZE_2MB
#define MAX_SEGMENTS 64
#define ALIGN_VALUE(a,b) (((a)+(b)-1)&~((b)-1))
#define MIN(a,b) (((a)<(b))?(a):(b))
#define MAX(a,b) (((a)>(b))?(a):(b))
#define AsciiStrCmp strcmp
#define CompareMem memcmp
#define CopyMem memcpy
#define ZeroMem(p,n) memset((p),0,(n))
static const void *ScanMem8(const void *p, size_t n, int v) { return memchr(p, v, n); }
static BOOLEAN IsZeroBuffer(const void *p, size_t n) { const UINT8 *b = p; while (n--) { if (*b++) return FALSE; } return TRUE; }
static UINT32 ReadUnaligned32(const UINT32 *p) { UINT32 v; memcpy(&v, p, 4); return v; }
static UINT64 ReadUnaligned64(const UINT64 *p) { UINT64 v; memcpy(&v, p, 8); return v; }
static UINT32 U32(const void *p) { UINT32 v; memcpy(&v, p, 4); return v; }
static UINT64 U64(const void *p) { UINT64 v; memcpy(&v, p, 8); return v; }
#include "PackedRamdisk.h"

typedef struct { UINT64 Address, Size, FileOffset, FileSize; UINT32 Protection; } SEGMENT;
typedef struct { SEGMENT Segments[MAX_SEGMENTS]; UINTN Count; UINT64 Base, End, Entry; } KERNEL;
"""
        + parse_hdr_src
        + "\n"
        + adt_node_src
        + """
int full_check_m2d(
    const UINT8 *k, UINTN k_sz,
    const UINT8 *adt, UINTN adt_sz,
    const UINT8 *tc, UINTN tc_sz,
    const UINT8 *dbr, UINTN dbr_sz,
    const UINT8 *ad, UINTN ad_sz,
    const UINT8 *pol, UINTN pol_sz,
    UINT64 *out_vals
) {
    KERNEL kern;
    if (ParseKernel(k, k_sz, &kern) != EFI_SUCCESS) return -1;
    UINTN at = 0, rd_off = MAX_UINTN, tc_off = MAX_UINTN, ad_off = MAX_UINTN, pol_off = MAX_UINTN;
    UINT64 win = 0;
    BOOLEAN keep_packed = FALSE;
    if (!AdtNode(adt, adt_sz, &at, 0, 3, &rd_off, &tc_off, &ad_off, &pol_off, &win, &keep_packed) || at != adt_sz) return -2;
    if (win != 0x100000000ULL) return -9;
    if (rd_off == MAX_UINTN || tc_off == MAX_UINTN || ad_off == MAX_UINTN || pol_off == MAX_UINTN || !keep_packed) return -3;
    if (!ValidTrustCaches(tc, tc_sz)) return -4;
    UINTN rd_exp = 0;
    BOOLEAN rd_packed = FALSE;
    if (!RamdiskLayout(dbr, dbr_sz, &rd_exp, &rd_packed) || !rd_packed) return -5;
    if (ad_sz < 24 || memcmp(ad, "NGPUADD2", 8) != 0 || U64(ad + 16) != ad_sz) return -12;
    if (pol_sz < 32 || memcmp(pol, "VROOTB01", 8) != 0 || U64(pol + 8) != 1 || U64(pol + 16) == 0 || U64(pol + 16) > 16 || U64(pol + 24) != pol_sz) return -11;
    UINT64 addr = 0x80000000ULL + (kern.Base & (BLOCK_SIZE - 1));
    UINT64 args_addr = ALIGN_VALUE(addr + kern.End - kern.Base, SIZE_16KB);
    UINT64 tree_addr = args_addr + EFI_PAGE_SIZE;
    UINT64 rd_addr = ALIGN_VALUE(tree_addr + adt_sz, EFI_PAGE_SIZE);
    UINT64 rd_bytes = ALIGN_VALUE(dbr_sz, EFI_PAGE_SIZE);
    UINT64 tc_addr = rd_addr + rd_bytes;
    UINT64 ad_addr = ALIGN_VALUE(tc_addr + tc_sz, SIZE_16KB);
    UINT64 pol_addr = ALIGN_VALUE(ad_addr + ad_sz, SIZE_16KB);
    UINT64 used = ALIGN_VALUE(pol_addr + pol_sz, SIZE_16KB) - addr;
    if (used > win - BLOCK_SIZE) return -6;
    out_vals[0] = kern.Base;
    out_vals[1] = kern.End;
    out_vals[2] = kern.Entry;
    out_vals[3] = win;
    out_vals[4] = rd_exp;
    out_vals[5] = used;
    out_vals[6] = rd_off;
    out_vals[7] = tc_off;
    out_vals[8] = pol_off;
    out_vals[9] = ad_off;
    return 1;
}
"""
    )
    with tempfile.TemporaryDirectory(prefix="darwinboot-boe-check-", dir=str(work_dir)) as td:
        work = Path(td)
        (work / "full.c").write_text(c_src)
        subprocess.run(
            [
                "clang", "-Wall", "-Wextra", "-Werror", "-Wno-unused-function",
                "-shared", "-fPIC", "-I", str(DARWINBOOT_DRV),
                str(work / "full.c"), "-o", str(work / "full.so"),
            ],
            check=True,
        )
        lib = ctypes.CDLL(str(work / "full.so"))
        lib.full_check_m2d.argtypes = [
            ctypes.c_char_p, ctypes.c_size_t,
            ctypes.c_char_p, ctypes.c_size_t,
            ctypes.c_char_p, ctypes.c_size_t,
            ctypes.c_char_p, ctypes.c_size_t,
            ctypes.c_char_p, ctypes.c_size_t,
            ctypes.c_char_p, ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_uint64),
        ]
        lib.full_check_m2d.restype = ctypes.c_int
        vals = (ctypes.c_uint64 * 10)()
        rc = lib.full_check_m2d(kernel, len(kernel), adt, len(adt), tc, len(tc), dbr, len(dbr), gpuaddon, len(gpuaddon), vroot, len(vroot), vals)
        assert rc == 1, f"DarwinBoot C validation failed with rc={rc}"
        return {
            "kernel_base": hex(vals[0]),
            "kernel_end": hex(vals[1]),
            "kernel_entry": hex(vals[2]),
            "window_hex": hex(vals[3]),
            "packed_ramdisk_logical_bytes": vals[4],
            "window_used_bytes": vals[5],
            "adt_packed_ramdisk_offset": vals[6],
            "adt_trustcache_offset": vals[7],
            "adt_root_policies_offset": vals[8],
            "adt_gpu_addon_offset": vals[9],
        }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kernel", type=Path, required=True)
    parser.add_argument("--out-img", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--roots-dir", type=Path, default=SHUAJI / "work/roots-24A446")
    parser.add_argument("--dbr", type=Path, default=SHUAJI / "work/ci-downloads/data-seed-64g/data.dbr")
    parser.add_argument("--bundle-dir", type=Path, default=SHUAJI / "work/ci-downloads/nativemali-bundle/NativeAdrenoMetal.bundle")
    parser.add_argument("--trust-json", type=Path, default=SHUAJI / "work/ci-downloads/nativemali-bundle/trust.json")
    parser.add_argument("--base-trustcache", type=Path, default=SHUAJI / "work/roots-24A446/base-24A446.trustcache")
    parser.add_argument("--stock-vendor-boot", type=Path, default=SHUAJI / "backups/HA2CXN73/vendor_boot_a.img")
    parser.add_argument("--darwinboot-efi", type=Path, default=SHUAJI / "out/DarwinBoot-nobar.efi")
    parser.add_argument("--wallpaper-bg", type=Path, default=None)
    parser.add_argument("--wallpaper-floating", type=Path, default=None)
    parser.add_argument("--ipa-installer-dir", type=Path, default=None)
    parser.add_argument("--appsync-report", type=Path, default=None)
    parser.add_argument("--data-persist", type=int, choices=(0, 1, 2), default=2)
    parser.add_argument("--dsi-144hz", type=int, choices=(0, 1), default=1)
    parser.add_argument("--dsi-sleep", type=int, choices=(0, 1), default=0)
    parser.add_argument("--vsync", type=int, choices=(60, 120), default=60)
    parser.add_argument("--early-retire", type=int, choices=(0, 1), default=1)
    parser.add_argument("--ca-triple-buffer", type=int, choices=(0, 1), default=1)
    parser.add_argument("--bt", type=int, choices=(0, 1), default=0)
    parser.add_argument("--audio", type=int, choices=(0, 1), default=0)
    parser.add_argument("--diag-console", action="store_true", help="enable -v -uketextconsole (no serial=) for live framebuffer text console")
    parser.add_argument("--extra-boot-args", default="")
    args = parser.parse_args()

    work_dir = args.work_dir.resolve()
    work_dir.mkdir(parents=True, exist_ok=True)

    console_args = "-v -uketextconsole" if args.diag_console else "serial=3"
    boot_args = (
        f"{console_args} debug=0x14e timebase-hz=24000000 keepsyms=1 wdt=-1 "
        f"use_contiguous_hint=0 kt_fixed_zones=120 -no_slto_panic "
        f"sched_preemption_disable_debug_mode=0 interrupt-masked-debug-mode=0 "
        f"validation_disables=0x11040 timeouts_are_fatal=0 "
        f"smp=1 native-aes=1 aks=1 aicr=2500 data-persist={args.data_persist} "
        f"owner-dataprotect=1 vm_compressor=2 vm_compression_limit=393216 sheng-no-lc=1 "
        f"offline-apfs-load=1 wipe-fb=1 "
        f"offline-legacy-register=1 offline-legacy-gop=1 offline-legacy-pm=1 "
        f"offline-legacy-phase=4 offline-legacy-validate=1 offline-legacy-transfer=1 "
        f"offline-legacy-retire=1 offline-legacy-cpu-present=1 early-retire={args.early_retire} "
        f"dsi-144hz={args.dsi_144hz} dsi-sleep={args.dsi_sleep} mtk-zerocopy=0 "
        f"vsync={args.vsync} vsync-fixed=1 ca-triple-buffer={args.ca_triple_buffer} backlight=1 "
        f"init-orient=3 rotation-hid=1 "
        f"touch=4 touch-log=0 buttons=1 mali=4 connsys=5 bt={args.bt} audio={args.audio} "
        f"sheng-gpu-addon=1 sheng-fb-bgra=1 owner-staged-apps=1"
    )
    if args.extra_boot_args.strip():
        boot_args = f"{boot_args} {args.extra_boot_args.strip()}"
    assert len(boot_args) < 960, f"boot_args too long ({len(boot_args)} >= 960): {boot_args}"

    os_uuid = json.loads((args.roots_dir / "policies/OS/verification.json").read_text())["volume_uuid"]
    boot_manifest_hash = compute_owner_boot_manifest_hash(args.roots_dir)
    print(f"      Computed OwnerBootSet.v1 boot-manifest-hash: {boot_manifest_hash.hex()}", flush=True)

    tc_path = build_trustcache(work_dir, args.base_trustcache, args.trust_json, args.ipa_installer_dir, args.appsync_report)
    addon_path = build_gpu_addon(work_dir, args.bundle_dir, args.wallpaper_bg, args.wallpaper_floating, args.ipa_installer_dir)
    vroot_path = args.roots_dir / "ipados27-root-policies.bin"

    kernel = args.kernel.read_bytes()
    tc = tc_path.read_bytes()
    gpuaddon = addon_path.read_bytes()
    dbr = args.dbr.read_bytes()
    vroot = vroot_path.read_bytes()
    adt = build_boe_adt(work_dir, os_uuid, boot_manifest_hash)

    need = len(kernel) + len(adt) + len(tc) + len(gpuaddon) + len(dbr) + len(vroot) + (32 << 20)
    vol_size = max(160 << 20, ((need + (16 << 20) - 1) // (16 << 20)) * (16 << 20))
    inner_path = work_dir / "inner.img"
    fat_tool.build_fat_image(
        inner_path,
        vol_size,
        "TB375FCXNU",
        [
            ("EFI/UniXNU/kernel.macho", kernel),
            ("EFI/UniXNU/kernel.macho.adt", adt),
            ("EFI/UniXNU/kernel.macho.trustcache", tc),
            ("EFI/UniXNU/kernel.macho.gpuaddon", gpuaddon),
            ("EFI/UniXNU/md0-test.dbr", dbr),
            ("EFI/UniXNU/kernel.macho.vroot", vroot),
        ],
        fat_type=32,
    )
    fsck_fat_check(inner_path, "inner FAT32")

    inner = bytearray(inner_path.read_bytes())
    kernel_off = inner.find(kernel)
    assert kernel_off > 0 and inner.find(kernel, kernel_off + 1) == -1
    adt_off = inner.find(adt)
    assert adt_off > 0 and inner.find(adt, adt_off + 1) == -1

    xnulz_efi = build_xnulz_linux(work_dir, vol_size, kernel_off, len(kernel), adt_off, len(adt), boot_args)
    xnulz = xnulz_efi.read_bytes()
    darwinboot = args.darwinboot_efi.read_bytes()

    inner[kernel_off : kernel_off + len(kernel)] = bytes(len(kernel))
    inner_zero_bytes = bytes(inner)

    print("[3/5] Compressing fatpart.lzma & kernel.lzma + verifying with EDK2 LzmaDec.c...", flush=True)
    fatpart_lzma = lzma_compress_explicit(inner_zero_bytes, 1 << 20)
    kernel_lzma = lzma_compress_explicit(kernel, 1 << 20)
    (work_dir / "fatpart.lzma").write_bytes(fatpart_lzma)
    (work_dir / "kernel.lzma").write_bytes(kernel_lzma)

    for lz_path, expected, label in (
        (work_dir / "kernel.lzma", kernel, "kernel.lzma"),
        (work_dir / "fatpart.lzma", inner_zero_bytes, "fatpart.lzma"),
    ):
        dec_out = work_dir / f"verify-{label}.raw"
        subprocess.run([str(VERIFY_LZMADEC), str(lz_path), str(dec_out)], check=True, stdout=subprocess.DEVNULL)
        assert dec_out.read_bytes() == expected, f"verify_lzmadec mismatch for {label}"
        dec_out.unlink()

    print("[4/5] Packing outer FAT16 + 64 MiB vendor_boot_a image...", flush=True)
    cfg_text = """version = 1

[boot]
timeout = 3

[ui]
title = "TB375FC BOE iPadOS 27.0.1 - NativeMali"

[[entry]]
id = "xnu"
title = "iPadOS 27.0.1 (24A446) - BOE + NativeMali + 64G Persist"
type = "efi"
path = "Payloads/XnuLz.efi"

[[entry]]
id = "reset"
title = "Restart"
type = "action"
action = "reset"

[[entry]]
id = "shutdown"
title = "Power off"
type = "action"
action = "shutdown"
"""
    cfg_bytes = cfg_text.encode()
    needed_bytes = len(xnulz) + len(darwinboot) + len(fatpart_lzma) + len(kernel_lzma) + len(cfg_bytes)
    outer_mib = max(24, (needed_bytes + (3 << 20)) >> 20)
    assert outer_mib <= 35, f"outer_mib={outer_mib} MiB exceeds MT6897 LK vendor_boot ramdisk limit (<=35 MiB)!"
    outer_path = work_dir / "payload.img"
    fat_tool.build_fat_image(
        outer_path,
        outer_mib << 20,
        "TB375FCESP",
        [
            ("EFI/UniXNU/unixnu.toml", cfg_bytes),
            ("EFI/UniXNU/Payloads/XnuLz.efi", xnulz),
            ("EFI/UniXNU/Payloads/DarwinBoot.efi", darwinboot),
            ("EFI/UniXNU/Payloads/fatpart.lzma", fatpart_lzma),
            ("EFI/UniXNU/Payloads/kernel.lzma", kernel_lzma),
        ],
        fat_type=16,
    )
    fsck_fat_check(outer_path, "outer FAT16")

    stock = args.stock_vendor_boot.read_bytes()
    fat = outer_path.read_bytes()
    img, report = pack_vendor_fat.pack(stock, fat)
    assert len(img) == len(stock) == (64 << 20), f"Unexpected vendor_boot size: {len(img)}"
    args.out_img.parent.mkdir(parents=True, exist_ok=True)
    args.out_img.write_bytes(img)

    print("[5/5] Full end-to-end readback + fsck.fat + LzmaDec.c + DarwinBoot.c + kernel-parser check...", flush=True)
    rb_dir = work_dir / "readback"
    if rb_dir.exists():
        shutil.rmtree(rb_dir)
    rb_dir.mkdir()
    parts = pack_vendor_fat.vendor_boot.parse(img)
    at = report["fat_offset_in_ramdisk"]
    rb_fat = parts["ramdisk"][at : at + len(fat)]
    assert rb_fat == fat
    rb_outer = rb_dir / "payload.img"
    rb_outer.write_bytes(rb_fat)
    fsck_fat_check(rb_outer, "readback outer FAT16")
    for name in ("XnuLz.efi", "DarwinBoot.efi", "fatpart.lzma", "kernel.lzma"):
        (rb_dir / name).write_bytes(fat_tool.read_fat_file(rb_outer, f"EFI/UniXNU/Payloads/{name}"))

    rb_iz_p = rb_dir / "inner-zero.img"
    rb_k_p = rb_dir / "kernel-raw.macho"
    subprocess.run([str(VERIFY_LZMADEC), str(rb_dir / "fatpart.lzma"), str(rb_iz_p)], check=True, stdout=subprocess.DEVNULL)
    subprocess.run([str(VERIFY_LZMADEC), str(rb_dir / "kernel.lzma"), str(rb_k_p)], check=True, stdout=subprocess.DEVNULL)
    rb_iz = rb_iz_p.read_bytes()
    rb_k = rb_k_p.read_bytes()
    assert rb_k == kernel
    rb_inner = rb_dir / "inner.img"
    rb_inner.write_bytes(rb_iz[:kernel_off] + rb_k + rb_iz[kernel_off + len(kernel) :])
    fsck_fat_check(rb_inner, "readback inner FAT32")

    rb_files = {}
    for fname in ("kernel.macho", "kernel.macho.adt", "kernel.macho.trustcache", "kernel.macho.gpuaddon", "md0-test.dbr", "kernel.macho.vroot"):
        data = fat_tool.read_fat_file(rb_inner, f"EFI/UniXNU/{fname}")
        (rb_dir / fname).write_bytes(data)
        rb_files[fname] = data

    assert rb_files["kernel.macho"] == kernel
    assert rb_files["kernel.macho.adt"] == adt
    assert rb_files["kernel.macho.trustcache"] == tc
    assert rb_files["kernel.macho.gpuaddon"] == gpuaddon
    assert rb_files["md0-test.dbr"] == dbr
    assert rb_files["kernel.macho.vroot"] == vroot

    end_pos, nodes = dump_adt_nodes(rb_files["kernel.macho.adt"])
    assert end_pos == len(adt)
    assert nodes["/device-tree/chosen"].get("boot-manifest-hash") == boot_manifest_hash
    mm = nodes["/device-tree/chosen/memory-map"]
    assert "PackedRAMDisk" in mm and "RAMDisk" not in mm and "GpuAddon" in mm and "RootPolicies" in mm

    db_layout = verify_all_with_darwinboot_c(
        work_dir, rb_k, rb_files["kernel.macho.adt"], rb_files["kernel.macho.trustcache"],
        rb_files["md0-test.dbr"], rb_files["kernel.macho.gpuaddon"], rb_files["kernel.macho.vroot"],
    )
    subprocess.run([sys.executable, str(TEST_KERNEL_PARSER), str(rb_dir / "kernel.macho")], check=True)

    for p in (rb_iz_p, rb_k_p, rb_inner, rb_dir / "kernel.macho", inner_path):
        p.unlink(missing_ok=True)

    report.update(
        target="ipados-27.0.1-24A446",
        panel="boe",
        image_path=str(args.out_img),
        image_bytes=len(img),
        image_sha256=sha256_bytes(img),
        fat_mib=outer_mib,
        inner_mib=vol_size >> 20,
        kernel_bytes=len(kernel),
        kernel_sha256=sha256_bytes(kernel),
        kernel_lzma_bytes=len(kernel_lzma),
        fatpart_lzma_bytes=len(fatpart_lzma),
        needed_outer_bytes=needed_bytes,
        xnulz_boot_args=boot_args,
        darwinboot_c_verification=db_layout,
        readback_verified=True,
        hardware_tested=False,
    )
    (work_dir / "verification.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({
        "status": "PASS",
        "image_path": str(args.out_img),
        "image_bytes": len(img),
        "image_sha256": report["image_sha256"],
        "outer_mib": outer_mib,
        "needed_outer_bytes": needed_bytes,
        "kernel_lzma_bytes": len(kernel_lzma),
        "fatpart_lzma_bytes": len(fatpart_lzma),
        "darwinboot_c_verification": db_layout,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
