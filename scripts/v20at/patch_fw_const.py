#!/usr/bin/env python3
"""Generate DMCA-clean non-zero firmware placeholder headers for cloud kernel builds
and patch real operator-local firmware blobs back into the compiled XNU kernelcache on Linux.

Subcommands:
  emit-placeholders --mali-header PATH --nvt-header PATH [--panel boe]
  patch-kernel --in KERNEL --out KERNEL_OUT --mali-fw PATH --nvt-fw PATH [--panel boe]
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import struct
import sys

MALI_SIZE = 290816
MALI_MAGIC_PREFIX = b"TB375FC_MALI_CSFFW_PLACEHOLDER_1"
MALI_SEED_TAG = b"mali_csffw_placeholder:"
MALI_ZERO_REMAP = 0xA5
MALI_EXPECTED_MAGIC = 0xC3F13A6E
MALI_EXPECTED_SHA256 = "4e41030636f730feef28e0dc00c98b9846beb5f98f0dc5836b616509f3d7d46c"

NVT_SIZE = 245760
NVT_MAGIC_PREFIX = b"TB375FC_NVT_BOE_FW_PLACEHOLDER_1"
NVT_SEED_TAG = b"nvt_boe_fw_placeholder:"
NVT_ZERO_REMAP = 0x5A


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def generate_placeholder(total_size: int, magic_prefix: bytes, seed_tag: bytes, zero_remap: int) -> bytes:
    """Build a deterministic strictly-non-zero placeholder byte array (never BSS-collapsed)."""
    assert len(magic_prefix) == 32, f"magic_prefix must be 32 bytes, got {len(magic_prefix)}"
    assert 0 < zero_remap <= 0xFF
    assert total_size >= len(magic_prefix)
    out = bytearray(magic_prefix)
    idx = 0
    while len(out) < total_size:
        digest = hashlib.sha256(seed_tag + struct.pack("<I", idx)).digest()
        remapped = bytes(zero_remap if b == 0 else b for b in digest)
        need = total_size - len(out)
        out.extend(remapped[:need])
        idx += 1
    result = bytes(out)
    assert len(result) == total_size
    assert 0 not in result, "Placeholder must remain strictly non-zero"
    return result


def _format_c_array_lines(data: bytes, per_line: int = 16) -> list[str]:
    return [
        "    " + ", ".join(f"0x{b:02x}" for b in data[i : i + per_line]) + ","
        for i in range(0, len(data), per_line)
    ]


def write_mali_placeholder_header(path: Path) -> str:
    data = generate_placeholder(MALI_SIZE, MALI_MAGIC_PREFIX, MALI_SEED_TAG, MALI_ZERO_REMAP)
    lines = [
        "/* SPDX-License-Identifier: MIT */",
        "/* Deterministic non-zero placeholder for mali_csffw.bin (patched locally on operator machine). */",
        "#ifndef TB375FC_MALI_CSFFW_EMBEDDED_H_",
        "#define TB375FC_MALI_CSFFW_EMBEDDED_H_",
        "#include <stddef.h>",
        "#include <stdint.h>",
        f"static const size_t kTb375fcMaliCsfFwSize = {MALI_SIZE}u;",
        f"__attribute__((used, aligned(64))) static const uint8_t kTb375fcMaliCsfFwData[{MALI_SIZE}] = {{",
        *_format_c_array_lines(data),
        "};",
        "#endif /* TB375FC_MALI_CSFFW_EMBEDDED_H_ */",
        "",
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines))
    return _sha256_bytes(data)


def write_nvt_placeholder_header(path: Path, panel: str = "boe") -> str:
    data = generate_placeholder(NVT_SIZE, NVT_MAGIC_PREFIX, NVT_SEED_TAG, NVT_ZERO_REMAP)
    lines = [
        "/* SPDX-License-Identifier: MIT */",
        f"/* Deterministic non-zero placeholder for novatek_ts_fw_{panel}.bin (patched locally on operator machine). */",
        "#ifndef TB375FC_NVT_FW_TM_EMBEDDED_H_",
        "#define TB375FC_NVT_FW_TM_EMBEDDED_H_",
        "#include <stddef.h>",
        "#include <stdint.h>",
        f'static const char kNvtFwVariant[] = "{panel}";',
        f"static const size_t kNvtFwTmLen = {NVT_SIZE}u;",
        f"__attribute__((used, aligned(64))) static const uint8_t kNvtFwTm[{NVT_SIZE}] = {{",
        *_format_c_array_lines(data),
        "};",
        "#endif /* TB375FC_NVT_FW_TM_EMBEDDED_H_ */",
        "",
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines))
    return _sha256_bytes(data)


def _find_unique(buf: bytes, needle: bytes, label: str) -> int:
    first = buf.find(needle)
    if first < 0:
        raise ValueError(f"{label}: placeholder not found")
    second = buf.find(needle, first + 1)
    if second >= 0:
        raise ValueError(f"{label}: placeholder found multiple times (first={first:#x}, second={second:#x})")
    return first


def patch_kernel_bytes(
    kernel_data: bytes,
    mali_fw: bytes,
    nvt_fw: bytes,
    *,
    strict_mali_sha256: bool = True,
) -> tuple[bytes, dict]:
    if len(mali_fw) != MALI_SIZE:
        raise ValueError(f"mali_csffw.bin size mismatch: got {len(mali_fw)}, expected {MALI_SIZE}")
    mali_magic = struct.unpack_from("<I", mali_fw, 0)[0]
    if mali_magic != MALI_EXPECTED_MAGIC:
        raise ValueError(f"mali_csffw.bin bad magic: got {mali_magic:#x}, expected {MALI_EXPECTED_MAGIC:#x}")
    mali_sha = _sha256_bytes(mali_fw)
    if strict_mali_sha256 and mali_sha != MALI_EXPECTED_SHA256:
        raise ValueError(f"mali_csffw.bin SHA-256 mismatch: got {mali_sha}, expected {MALI_EXPECTED_SHA256}")

    if len(nvt_fw) != NVT_SIZE:
        raise ValueError(f"novatek_ts_fw size mismatch: got {len(nvt_fw)}, expected {NVT_SIZE}")
    nvt_sha = _sha256_bytes(nvt_fw)

    mali_ph = generate_placeholder(MALI_SIZE, MALI_MAGIC_PREFIX, MALI_SEED_TAG, MALI_ZERO_REMAP)
    nvt_ph = generate_placeholder(NVT_SIZE, NVT_MAGIC_PREFIX, NVT_SEED_TAG, NVT_ZERO_REMAP)

    mali_off = _find_unique(kernel_data, mali_ph, "mali_csffw")
    nvt_off = _find_unique(kernel_data, nvt_ph, "novatek_ts_fw")
    if (mali_off < nvt_off + NVT_SIZE) and (nvt_off < mali_off + MALI_SIZE):
        raise ValueError(f"Placeholder spans overlap: mali={mali_off:#x}, nvt={nvt_off:#x}")

    out = bytearray(kernel_data)
    out[mali_off : mali_off + MALI_SIZE] = mali_fw
    out[nvt_off : nvt_off + NVT_SIZE] = nvt_fw
    result = bytes(out)

    assert len(result) == len(kernel_data)
    assert MALI_MAGIC_PREFIX not in result, "mali placeholder magic still present after patch"
    assert NVT_MAGIC_PREFIX not in result, "nvt placeholder magic still present after patch"
    assert _sha256_bytes(result[mali_off : mali_off + MALI_SIZE]) == mali_sha
    assert _sha256_bytes(result[nvt_off : nvt_off + NVT_SIZE]) == nvt_sha

    report = {
        "input_bytes": len(kernel_data),
        "output_bytes": len(result),
        "input_sha256": _sha256_bytes(kernel_data),
        "output_sha256": _sha256_bytes(result),
        "mali_offset": mali_off,
        "mali_size": MALI_SIZE,
        "mali_sha256": mali_sha,
        "nvt_offset": nvt_off,
        "nvt_size": NVT_SIZE,
        "nvt_sha256": nvt_sha,
    }
    return result, report


def cmd_emit_placeholders(args: argparse.Namespace) -> int:
    mali_sha = write_mali_placeholder_header(args.mali_header)
    nvt_sha = write_nvt_placeholder_header(args.nvt_header, panel=args.panel)
    print(json.dumps({
        "panel": args.panel,
        "mali_header": str(args.mali_header),
        "mali_placeholder_bytes": MALI_SIZE,
        "mali_placeholder_sha256": mali_sha,
        "nvt_header": str(args.nvt_header),
        "nvt_placeholder_bytes": NVT_SIZE,
        "nvt_placeholder_sha256": nvt_sha,
    }, indent=2))
    return 0


def cmd_patch_kernel(args: argparse.Namespace) -> int:
    kernel_data = args.input.read_bytes()
    mali_fw = args.mali_fw.read_bytes()
    nvt_fw = args.nvt_fw.read_bytes()
    patched, report = patch_kernel_bytes(kernel_data, mali_fw, nvt_fw, strict_mali_sha256=not args.allow_any_mali_sha)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(patched)
    print(json.dumps(report, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_emit = sub.add_parser("emit-placeholders", help="Emit deterministic non-zero placeholder C headers")
    p_emit.add_argument("--mali-header", type=Path, required=True)
    p_emit.add_argument("--nvt-header", type=Path, required=True)
    p_emit.add_argument("--panel", default="boe")
    p_emit.set_defaults(func=cmd_emit_placeholders)

    p_patch = sub.add_parser("patch-kernel", help="Replace placeholders in kernel.macho with real firmware blobs")
    p_patch.add_argument("--in", dest="input", type=Path, required=True)
    p_patch.add_argument("--out", dest="output", type=Path, required=True)
    p_patch.add_argument("--mali-fw", type=Path, required=True)
    p_patch.add_argument("--nvt-fw", type=Path, required=True)
    p_patch.add_argument("--panel", default="boe")
    p_patch.add_argument("--allow-any-mali-sha", action="store_true")
    p_patch.set_defaults(func=cmd_patch_kernel)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
