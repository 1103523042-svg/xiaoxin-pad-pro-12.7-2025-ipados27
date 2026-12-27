#!/usr/bin/env python3
"""Pure-Python VFAT/LFN FAT16 & FAT32 image builder and reader (no mtools required).

Guarantees:
  - Exact FAT16/FAT32 BPB, reserved sectors, dual FAT tables, and power-of-2 cluster sizing.
  - Full VFAT Long File Name (LFN) entries with valid unique 8.3 short names & exact checksums.
  - Outer FAT16 images ('TB375FCESP') satisfy UniXNURamDiskDxe.c FindPayloadFat() checks.
  - Contiguous allocation for files so raw offset searches (e.g. XnuLz kernel_off) stay exact.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import struct

SECTOR_SIZE = 512
ATTR_READ_ONLY = 0x01
ATTR_VOLUME_ID = 0x08
ATTR_DIRECTORY = 0x10
ATTR_ARCHIVE = 0x20
ATTR_LFN = 0x0F

_VALID_SHORT_CHARS = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789$%'-_@~`!(){}^#&")


def _lfn_checksum(short_name_11: bytes) -> int:
    s = 0
    for b in short_name_11:
        s = (((s & 1) << 7) + (s >> 1) + b) & 0xFF
    return s


def _needs_lfn(name: str) -> bool:
    if len(name) == 0:
        raise ValueError("Empty path component")
    if name in (".", ".."):
        return False
    if any(ord(c) < 0x20 or ord(c) > 0x7E for c in name):
        return True
    if name != name.upper():
        return True
    parts = name.split(".")
    if len(parts) > 2:
        return True
    base = parts[0]
    ext = parts[1] if len(parts) == 2 else ""
    if not (1 <= len(base) <= 8) or len(ext) > 3:
        return True
    if any(c not in _VALID_SHORT_CHARS for c in base + ext):
        return True
    return False


def _make_short_name(name: str, used: set[bytes]) -> bytes:
    # Exact valid 8.3 name
    if not _needs_lfn(name):
        parts = name.split(".")
        base = parts[0].upper()
        ext = parts[1].upper() if len(parts) == 2 else ""
        cand = base.ljust(8, " ").encode("ascii") + ext.ljust(3, " ").encode("ascii")
        if cand not in used:
            used.add(cand)
            return cand

    # Sanitize base + ext for generated unique ~N short name
    dot = name.rfind(".")
    if dot > 0:
        raw_base, raw_ext = name[:dot], name[dot + 1 :]
    else:
        raw_base, raw_ext = name, ""
    clean_base = "".join(c.upper() for c in raw_base if c.upper() in _VALID_SHORT_CHARS and c != " ")
    if not clean_base:
        clean_base = "FILE"
    clean_ext = "".join(c.upper() for c in raw_ext if c.upper() in _VALID_SHORT_CHARS and c != " ")[:3]

    # Try exact base if short and unused
    if 1 <= len(clean_base) <= 8 and clean_base == raw_base.upper():
        cand = clean_base.ljust(8, " ").encode("ascii") + clean_ext.ljust(3, " ").encode("ascii")
        if cand not in used:
            used.add(cand)
            return cand

    for n in range(1, 100000):
        suffix = f"~{n}"
        prefix = clean_base[: 8 - len(suffix)]
        cand = (prefix + suffix).ljust(8, " ").encode("ascii") + clean_ext.ljust(3, " ").encode("ascii")
        if cand not in used:
            used.add(cand)
            return cand
    raise RuntimeError(f"Exhausted short names for {name!r}")


def _encode_lfn_entries(long_name: str, short_11: bytes) -> bytes:
    checksum = _lfn_checksum(short_11)
    utf16 = long_name.encode("utf-16le") + b"\x00\x00"
    # Pad last 13-char LFN slot (26 bytes) with 0xFF
    rem = len(utf16) % 26
    if rem:
        utf16 += b"\xff" * (26 - rem)
    chunks = [utf16[i : i + 26] for i in range(0, len(utf16), 26)]
    out = bytearray()
    for seq in range(len(chunks), 0, -1):
        ch = chunks[seq - 1]
        order = seq | (0x40 if seq == len(chunks) else 0)
        entry = struct.pack(
            "<B10sBBB12sH4s",
            order,
            ch[0:10],
            ATTR_LFN,
            0,
            checksum,
            ch[10:22],
            0,
            ch[22:26],
        )
        out.extend(entry)
    return bytes(out)


def _encode_short_entry(short_11: bytes, attr: int, first_cluster: int, file_size: int) -> bytes:
    # Deterministic DOS timestamp: 2026-01-01 00:00:00
    dos_time = 0
    dos_date = ((2026 - 1980) << 9) | (1 << 5) | 1
    return struct.pack(
        "<11sBBBHHHHHHHI",
        short_11,
        attr,
        0,          # nt_res
        0,          # crt_time_tenth
        dos_time,   # crt_time
        dos_date,   # crt_date
        dos_date,   # lst_acc_date
        (first_cluster >> 16) & 0xFFFF,
        dos_time,   # wrt_time
        dos_date,   # wrt_date
        first_cluster & 0xFFFF,
        file_size,
    )


@dataclass
class _Node:
    name: str
    is_dir: bool
    data: bytes = b""
    children: dict[str, "_Node"] = field(default_factory=dict)
    short_11: bytes = b""
    first_cluster: int = 0


def _choose_geometry(total_sectors: int, fat_type: int) -> tuple[int, int, int, int]:
    """Return (sectors_per_cluster, reserved_sectors, root_entry_count, fat_sectors)."""
    if fat_type == 16:
        reserved = 1
        root_entries = 512
        root_sectors = (root_entries * 32 + SECTOR_SIZE - 1) // SECTOR_SIZE
        for spc in (1, 2, 4, 8, 16, 32, 64, 128):
            # Solve iteratively for fat_sectors
            fat_sec = 1
            for _ in range(8):
                data_sec = total_sectors - reserved - 2 * fat_sec - root_sectors
                if data_sec <= 0:
                    break
                clusters = data_sec // spc
                fat_sec = ((clusters + 2) * 2 + SECTOR_SIZE - 1) // SECTOR_SIZE
            data_sec = total_sectors - reserved - 2 * fat_sec - root_sectors
            clusters = data_sec // spc
            if 4085 <= clusters <= 65524:
                return spc, reserved, root_entries, fat_sec
        raise ValueError(f"Cannot pick valid FAT16 geometry for {total_sectors} sectors")

    if fat_type == 32:
        reserved = 32
        root_entries = 0
        for spc in (1, 2, 4, 8, 16, 32, 64, 128):
            fat_sec = 1
            for _ in range(8):
                data_sec = total_sectors - reserved - 2 * fat_sec
                if data_sec <= 0:
                    break
                clusters = data_sec // spc
                fat_sec = ((clusters + 2) * 4 + SECTOR_SIZE - 1) // SECTOR_SIZE
            data_sec = total_sectors - reserved - 2 * fat_sec
            clusters = data_sec // spc
            if clusters >= 65525:
                return spc, reserved, root_entries, fat_sec
        raise ValueError(f"Cannot pick valid FAT32 geometry for {total_sectors} sectors")

    raise ValueError(f"Unsupported fat_type={fat_type}")


def build_fat_image(
    out_path: Path,
    size_bytes: int,
    volume_label: str,
    files: list[tuple[str, bytes]],
    fat_type: int | None = None,
) -> dict:
    """Build a FAT16 or FAT32 VFAT/LFN disk image without mounting or mtools."""
    if size_bytes % SECTOR_SIZE != 0 or size_bytes < 4 * 1024 * 1024:
        raise ValueError(f"Invalid FAT image size: {size_bytes}")
    total_sectors = size_bytes // SECTOR_SIZE
    if fat_type is None:
        fat_type = 16 if size_bytes <= 64 * 1024 * 1024 else 32
    label_11 = volume_label.upper().encode("ascii")[:11].ljust(11, b" ")
    spc, reserved, root_entries, fat_sectors = _choose_geometry(total_sectors, fat_type)
    root_sectors = (root_entries * 32 + SECTOR_SIZE - 1) // SECTOR_SIZE
    data_start_sector = reserved + 2 * fat_sectors + root_sectors
    total_clusters = (total_sectors - data_start_sector) // spc
    cluster_bytes = spc * SECTOR_SIZE

    # Build in-memory directory tree
    root = _Node(name="", is_dir=True)
    for rel_path, payload in files:
        norm = rel_path.replace("\\", "/").lstrip("/")
        if norm.startswith("::/"):
            norm = norm[3:]
        parts = [p for p in norm.split("/") if p]
        if not parts:
            raise ValueError(f"Invalid file path {rel_path!r}")
        cur = root
        for comp in parts[:-1]:
            key = comp.lower()
            if key not in cur.children:
                cur.children[key] = _Node(name=comp, is_dir=True)
            elif not cur.children[key].is_dir:
                raise ValueError(f"Path conflict at {comp!r} in {rel_path!r}")
            cur = cur.children[key]
        fname = parts[-1]
        cur.children[fname.lower()] = _Node(name=fname, is_dir=False, data=payload)

    # Assign unique 8.3 short names inside each directory
    def assign_short_names(dnode: _Node) -> None:
        used: set[bytes] = {label_11} if dnode is root else set()
        for child in dnode.children.values():
            child.short_11 = _make_short_name(child.name, used)
            if child.is_dir:
                assign_short_names(child)

    assign_short_names(root)

    # Cluster allocator (contiguous runs)
    next_cluster = 2
    fat_entries: dict[int, int] = {}
    eoc = 0xFFFF if fat_type == 16 else 0x0FFFFFFF

    def alloc_clusters(nbytes: int, min_one: bool = False) -> int:
        nonlocal next_cluster
        count = (nbytes + cluster_bytes - 1) // cluster_bytes
        if min_one and count == 0:
            count = 1
        if count == 0:
            return 0
        if next_cluster + count - 2 > total_clusters:
            raise RuntimeError(
                f"FAT image too small: need cluster {next_cluster + count - 1}, max {total_clusters + 1}"
            )
        first = next_cluster
        for i in range(count):
            c = first + i
            fat_entries[c] = eoc if i == count - 1 else (c + 1)
        next_cluster += count
        return first

    # Pre-calculate directory serialized sizes and allocate clusters for everything
    def dir_entry_bytes_len(dnode: _Node) -> int:
        total = 32 if dnode is root else 64  # volume label on root; . and .. on subdirs
        for child in dnode.children.values():
            if _needs_lfn(child.name):
                n_utf16 = len(child.name.encode("utf-16le")) + 2
                n_lfn = (n_utf16 + 25) // 26
                total += n_lfn * 32
            total += 32
        return total

    # Reserve root cluster 2 for FAT32
    if fat_type == 32:
        root.first_cluster = alloc_clusters(dir_entry_bytes_len(root), min_one=True)

    # Allocate subdir clusters first, then file data clusters (deterministic order)
    file_offsets: dict[str, int] = {}

    def allocate_tree(dnode: _Node, prefix: str = "") -> None:
        for child in dnode.children.values():
            full = f"{prefix}/{child.name}" if prefix else child.name
            if child.is_dir:
                child.first_cluster = alloc_clusters(dir_entry_bytes_len(child), min_one=True)
                allocate_tree(child, full)
            else:
                child.first_cluster = alloc_clusters(len(child.data), min_one=False)
                if child.first_cluster >= 2:
                    file_offsets[full] = (data_start_sector + (child.first_cluster - 2) * spc) * SECTOR_SIZE

    allocate_tree(root)

    img = bytearray(size_bytes)

    def write_cluster_chain(first: int, payload: bytes) -> None:
        if first < 2:
            return
        cur = first
        pos = 0
        while pos < len(payload):
            off = (data_start_sector + (cur - 2) * spc) * SECTOR_SIZE
            chunk = payload[pos : pos + cluster_bytes]
            img[off : off + len(chunk)] = chunk
            pos += len(chunk)
            nxt = fat_entries.get(cur, eoc)
            if nxt >= (0xFFF8 if fat_type == 16 else 0x0FFFFFF8):
                break
            cur = nxt

    def serialize_and_write_dir(dnode: _Node, parent_cluster: int) -> None:
        buf = bytearray()
        if dnode is root:
            buf.extend(_encode_short_entry(label_11, ATTR_VOLUME_ID, 0, 0))
        else:
            dot_c = dnode.first_cluster
            dd_c = 0 if (parent_cluster == 2 and fat_type == 32) else parent_cluster
            buf.extend(_encode_short_entry(b".          ", ATTR_DIRECTORY, dot_c, 0))
            buf.extend(_encode_short_entry(b"..         ", ATTR_DIRECTORY, dd_c, 0))
        for child in dnode.children.values():
            if _needs_lfn(child.name):
                buf.extend(_encode_lfn_entries(child.name, child.short_11))
            attr = ATTR_DIRECTORY if child.is_dir else ATTR_ARCHIVE
            fsize = 0 if child.is_dir else len(child.data)
            buf.extend(_encode_short_entry(child.short_11, attr, child.first_cluster, fsize))

        if dnode is root and fat_type == 16:
            max_root = root_entries * 32
            if len(buf) > max_root:
                raise RuntimeError(f"FAT16 root directory overflow: {len(buf)} > {max_root}")
            root_off = (reserved + 2 * fat_sectors) * SECTOR_SIZE
            img[root_off : root_off + len(buf)] = buf
        else:
            write_cluster_chain(dnode.first_cluster, bytes(buf))

        for child in dnode.children.values():
            if child.is_dir:
                serialize_and_write_dir(child, dnode.first_cluster)
            else:
                write_cluster_chain(child.first_cluster, child.data)

    serialize_and_write_dir(root, 0)

    # Write boot sector (BPB)
    bpb = bytearray(SECTOR_SIZE)
    bpb[0:3] = b"\xeb\x58\x90"
    bpb[3:11] = b"UNIXNU  "
    struct.pack_into("<H", bpb, 11, SECTOR_SIZE)
    bpb[13] = spc
    struct.pack_into("<H", bpb, 14, reserved)
    bpb[16] = 2
    struct.pack_into("<H", bpb, 17, root_entries)
    if total_sectors < 65536 and fat_type == 16:
        struct.pack_into("<H", bpb, 19, total_sectors)
        struct.pack_into("<I", bpb, 32, 0)
    else:
        struct.pack_into("<H", bpb, 19, 0)
        struct.pack_into("<I", bpb, 32, total_sectors)
    bpb[21] = 0xF8
    struct.pack_into("<H", bpb, 22, fat_sectors if fat_type == 16 else 0)
    struct.pack_into("<H", bpb, 24, 63)
    struct.pack_into("<H", bpb, 26, 255)
    struct.pack_into("<I", bpb, 28, 0)

    if fat_type == 16:
        bpb[36] = 0x80
        bpb[38] = 0x29
        struct.pack_into("<I", bpb, 39, 0x53484E47)
        bpb[43:54] = label_11
        bpb[54:62] = b"FAT16   "
    else:
        struct.pack_into("<I", bpb, 36, fat_sectors)
        struct.pack_into("<H", bpb, 40, 0)
        struct.pack_into("<H", bpb, 42, 0)
        struct.pack_into("<I", bpb, 44, root.first_cluster)
        struct.pack_into("<H", bpb, 48, 1)  # FSInfo sector
        struct.pack_into("<H", bpb, 50, 6)  # Backup boot sector
        bpb[64] = 0x80
        bpb[66] = 0x29
        struct.pack_into("<I", bpb, 67, 0x53484E47)
        bpb[71:82] = label_11
        bpb[82:90] = b"FAT32   "

        # FSInfo sector at LBA 1
        fsi = bytearray(SECTOR_SIZE)
        struct.pack_into("<I", fsi, 0, 0x41615252)
        struct.pack_into("<I", fsi, 484, 0x61417272)
        free_clusters = max(0, total_clusters - (next_cluster - 2))
        struct.pack_into("<I", fsi, 488, free_clusters)
        struct.pack_into("<I", fsi, 492, next_cluster)
        struct.pack_into("<H", fsi, 510, 0xAA55)
        img[SECTOR_SIZE : SECTOR_SIZE * 2] = fsi

    struct.pack_into("<H", bpb, 510, 0xAA55)
    img[0:SECTOR_SIZE] = bpb
    if fat_type == 32:
        img[6 * SECTOR_SIZE : 7 * SECTOR_SIZE] = bpb
        img[7 * SECTOR_SIZE : 8 * SECTOR_SIZE] = img[SECTOR_SIZE : SECTOR_SIZE * 2]

    # Write both FAT copies
    fat_buf = bytearray(fat_sectors * SECTOR_SIZE)
    if fat_type == 16:
        struct.pack_into("<HH", fat_buf, 0, 0xFFF8, 0xFFFF)
        for clus, val in fat_entries.items():
            struct.pack_into("<H", fat_buf, clus * 2, val)
    else:
        struct.pack_into("<III", fat_buf, 0, 0x0FFFFFF8, 0x0FFFFFFF, eoc)
        for clus, val in fat_entries.items():
            struct.pack_into("<I", fat_buf, clus * 4, val)

    for copy_idx in range(2):
        f_off = (reserved + copy_idx * fat_sectors) * SECTOR_SIZE
        img[f_off : f_off + len(fat_buf)] = fat_buf

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(bytes(img))
    return {
        "fat_type": fat_type,
        "bytes": size_bytes,
        "sectors_per_cluster": spc,
        "total_clusters": total_clusters,
        "used_clusters": next_cluster - 2,
        "file_offsets": file_offsets,
    }


def _decode_lfn_chunk(entry: bytes) -> str:
    raw = entry[1:11] + entry[14:26] + entry[28:32]
    out = []
    for i in range(0, 26, 2):
        u = struct.unpack_from("<H", raw, i)[0]
        if u == 0x0000 or u == 0xFFFF:
            break
        out.append(chr(u))
    return "".join(out)


def _format_short_name(entry: bytes) -> str:
    base = entry[0:8].decode("ascii", errors="replace").rstrip(" ")
    ext = entry[8:11].decode("ascii", errors="replace").rstrip(" ")
    return f"{base}.{ext}" if ext else base


def read_fat_file(img_path: Path, rel_path: str) -> bytes:
    """Read back a file from a FAT16 or FAT32 image by full VFAT/LFN path."""
    data = Path(img_path).read_bytes()
    bps, spc, reserved, nfats, root_entries = struct.unpack_from("<HBHBH", data, 11)
    if bps != SECTOR_SIZE or nfats < 1:
        raise ValueError("Invalid FAT BPB")
    fat_sz16, = struct.unpack_from("<H", data, 22)
    if fat_sz16 != 0:
        fat_type = 16
        fat_sectors = fat_sz16
        root_sectors = (root_entries * 32 + bps - 1) // bps
        root_cluster = 0
    else:
        fat_type = 32
        fat_sectors, = struct.unpack_from("<I", data, 36)
        root_cluster, = struct.unpack_from("<I", data, 44)
        root_sectors = 0

    fat_off = reserved * bps
    data_start = (reserved + nfats * fat_sectors + root_sectors) * bps
    cluster_bytes = spc * bps
    eoc_min = 0xFFF8 if fat_type == 16 else 0x0FFFFFF8

    def next_clus(c: int) -> int:
        if fat_type == 16:
            return struct.unpack_from("<H", data, fat_off + c * 2)[0]
        return struct.unpack_from("<I", data, fat_off + c * 4)[0] & 0x0FFFFFFF

    def read_chain(first: int, limit: int | None = None) -> bytes:
        if first < 2:
            return b""
        out = bytearray()
        cur = first
        seen: set[int] = set()
        while 2 <= cur < eoc_min:
            if cur in seen:
                raise ValueError(f"FAT cluster loop at {cur}")
            seen.add(cur)
            off = data_start + (cur - 2) * cluster_bytes
            out.extend(data[off : off + cluster_bytes])
            if limit is not None and len(out) >= limit:
                return bytes(out[:limit])
            cur = next_clus(cur)
        return bytes(out[:limit]) if limit is not None else bytes(out)

    def parse_dir(raw: bytes) -> dict[str, tuple[int, int, int]]:
        entries: dict[str, tuple[int, int, int]] = {}
        lfn_parts: dict[int, str] = {}
        lfn_csum: int | None = None
        for off in range(0, len(raw), 32):
            ent = raw[off : off + 32]
            first_b = ent[0]
            if first_b == 0x00:
                break
            if first_b == 0xE5:
                lfn_parts.clear()
                lfn_csum = None
                continue
            attr = ent[11]
            if attr == ATTR_LFN:
                order = first_b & 0x1F
                csum = ent[13]
                if first_b & 0x40:
                    lfn_parts.clear()
                    lfn_csum = csum
                if csum == lfn_csum:
                    lfn_parts[order] = _decode_lfn_chunk(ent)
                continue
            if attr & ATTR_VOLUME_ID:
                lfn_parts.clear()
                lfn_csum = None
                continue
            short_11 = ent[0:11]
            if lfn_parts and lfn_csum == _lfn_checksum(short_11):
                name = "".join(lfn_parts[k] for k in sorted(lfn_parts))
            else:
                name = _format_short_name(ent)
            lfn_parts.clear()
            lfn_csum = None
            hi_c, = struct.unpack_from("<H", ent, 20)
            lo_c, = struct.unpack_from("<H", ent, 26)
            fsize, = struct.unpack_from("<I", ent, 28)
            entries[name.lower()] = (attr, (hi_c << 16) | lo_c, fsize)
        return entries

    norm = rel_path.replace("\\", "/").lstrip("/")
    if norm.startswith("::/"):
        norm = norm[3:]
    parts = [p for p in norm.split("/") if p]
    if not parts:
        raise ValueError(f"Empty path {rel_path!r}")

    if fat_type == 16:
        cur_raw = data[(reserved + nfats * fat_sectors) * bps : data_start]
    else:
        cur_raw = read_chain(root_cluster)

    for idx, comp in enumerate(parts):
        table = parse_dir(cur_raw)
        if comp.lower() not in table:
            raise FileNotFoundError(f"{rel_path!r} not found (missing {comp!r})")
        attr, clus, fsize = table[comp.lower()]
        is_last = idx == len(parts) - 1
        if is_last:
            if attr & ATTR_DIRECTORY:
                raise IsADirectoryError(rel_path)
            return read_chain(clus, fsize)
        if not (attr & ATTR_DIRECTORY):
            raise NotADirectoryError(comp)
        cur_raw = read_chain(clus)
    raise AssertionError("unreachable")
