#!/usr/bin/env python3
"""Reconstructed m2c-base/build_m2c_kernel.py interface for TB375FC iPadOS 27.0.1 (24A446)."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import subprocess
import sys


def _load_stage4():
    mod = sys.modules.get("_tb375fc_stage4_builder")
    if mod is not None:
        return mod
    path = Path(__file__).resolve().parent / "stage4_builder.py"
    spec = importlib.util.spec_from_file_location("_tb375fc_stage4_builder", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load stage4_builder from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_tb375fc_stage4_builder"] = mod
    spec.loader.exec_module(mod)
    return mod


_s4 = _load_stage4()


def load_compile_record(rel: str) -> dict:
    """Load an XNU compile-command JSON record relative to stage4_builder.OBJ_DIR."""
    return _s4.load_compile_record(rel)


def build_compile_command(
    rec: dict,
    src: Path,
    out: Path,
    prepend_flags: list[str] | tuple[str, ...] = (),
    append_flags: list[str] | tuple[str, ...] = (),
    drop_prefixes: tuple[str, ...] = (),
) -> list[str]:
    """Build rewritten clang invocation from a compile record without executing it."""
    return _s4.build_compile_command(
        rec,
        Path(src),
        Path(out),
        prepend_flags=prepend_flags,
        append_flags=append_flags,
        drop_prefixes=drop_prefixes,
    )


def compile_from_record(
    rec: dict,
    src: Path,
    out: Path,
    prepend_flags: list[str] | tuple[str, ...] = (),
    append_flags: list[str] | tuple[str, ...] = (),
    drop_prefixes: tuple[str, ...] = (),
) -> Path:
    """Compile a patched XNU translation unit using its recorded flags."""
    src_p, out_p = Path(src), Path(out)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    cmd = build_compile_command(
        rec,
        src_p,
        out_p,
        prepend_flags=prepend_flags,
        append_flags=append_flags,
        drop_prefixes=drop_prefixes,
    )
    cwd = rec.get("directory") or str(_s4.OBJ_DIR)
    res = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Compile failed for {src_p.name}:\n{res.stderr}\n{res.stdout}")
    _s4.KERNEL_TARGET.check_object(out_p.read_bytes(), out_p.name)
    return out_p
