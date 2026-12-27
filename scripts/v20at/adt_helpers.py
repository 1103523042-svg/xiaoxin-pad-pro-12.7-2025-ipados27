#!/usr/bin/env python3
"""Reconstructed generate_manifest_adt.py Apple Device Tree (ADT) parse/encode helpers."""
from __future__ import annotations

import struct

Node = tuple[list[tuple[str, bytes]], list["Node"]]
_TEMPLATE_FLAG = 0x80000000


def parse(buf: bytes, pos: int = 0) -> tuple[Node, int]:
    """Parse an Apple Device Tree node starting at byte offset `pos`.

    Returns `((properties, children), end_pos)` where `properties` is a list of
    `(name, raw_value_bytes)` tuples and `children` is a list of child nodes.
    """
    if pos + 8 > len(buf):
        raise ValueError(f"Truncated ADT node header at offset {pos}")
    nprop, nch = struct.unpack_from("<II", buf, pos)
    pos += 8
    props: list[tuple[str, bytes]] = []
    for _ in range(nprop):
        if pos + 36 > len(buf):
            raise ValueError(f"Truncated ADT property header at offset {pos}")
        name = buf[pos : pos + 32].split(b"\x00", 1)[0].decode("latin1")
        pos += 32
        raw_len, = struct.unpack_from("<I", buf, pos)
        pos += 4
        plen = raw_len & ~_TEMPLATE_FLAG
        if pos + plen > len(buf):
            raise ValueError(f"Truncated ADT property {name!r} value (len={plen}) at offset {pos}")
        val = bytes(buf[pos : pos + plen])
        pos += (plen + 3) & ~3
        if pos > len(buf):
            raise ValueError(f"Truncated ADT property {name!r} alignment padding at offset {pos}")
        props.append((name, val))
    children: list[Node] = []
    for _ in range(nch):
        child, pos = parse(buf, pos)
        children.append(child)
    return (props, children), pos


def encode(tree: Node) -> bytes:
    """Serialize a `(properties, children)` ADT node tree back to binary format."""
    props, children = tree
    out = bytearray(struct.pack("<II", len(props), len(children)))
    for key, data in props:
        encoded_key = key.encode("latin1")
        if len(encoded_key) > 31:
            raise ValueError(f"ADT property name exceeds 31 bytes: {key!r}")
        out.extend(struct.pack("<32sI", encoded_key, len(data)))
        out.extend(data)
        pad = (-len(data)) % 4
        if pad:
            out.extend(bytes(pad))
    for child in children:
        out.extend(encode(child))
    return bytes(out)
