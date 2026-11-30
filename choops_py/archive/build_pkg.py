"""Build an experimental RPCS3 disc-category PKG from a rebuilt US 2K8 JB."""
import argparse
import hashlib
from io import BytesIO
import os
from pathlib import Path
import re
import shutil
import struct
from uuid import uuid4

from Crypto.Cipher import AES
from .manifests import build_destination

KEY = bytes.fromhex("2e7b71d7c9c9a14ea3221f188828b8f8")
TITLE_ID = b"BLUS30078"
CONTENT_ID = b"UP0001-" + TITLE_ID + b"_00-REBORNPKGTEST110"
OVERWRITE = 0x80000000
CHUNK = 8 * 1024**2
ENTRY = struct.Struct(">IIQQII")
HEADER = struct.Struct(">4sHHIIIIQQQ48s16s16s")
UPDATE_SHA1 = "721f1e986eb5402bf6e43e04ad9e780f833d66cf"


def cipher(iv, offset=0):
    return AES.new(KEY, AES.MODE_CTR, nonce=b"", initial_value=int.from_bytes(iv, "big") + offset // 16)


def align(size):
    return (size + 15) & ~15


def get_eboot(update):
    if update.stat().st_size != 52_502_112:
        raise ValueError("Expected the original BLUS30078 v1.10 update PKG")
    raw = update.read_bytes()
    if hashlib.sha1(raw).hexdigest() != UPDATE_SHA1:
        raise ValueError("Expected the original BLUS30078 v1.10 update PKG")
    _, _, _, _, _, _, count, _, offset, length, _, _, iv = HEADER.unpack_from(raw)
    data = cipher(iv).decrypt(raw[offset:offset + length])
    for i in range(count):
        start, size, position, payload_size, _, _ = ENTRY.unpack_from(data, i * ENTRY.size)
        if data[start:start + size] == b"USRDIR/EBOOT.BIN":
            result = data[position:position + payload_size]
            if result.startswith(b"SCE\0"):
                return result
    raise ValueError("Official update executable missing")


def game_sfo(raw, title, version):
    if not title.strip() or any(ord(character) < 32 for character in title):
        raise ValueError("Title must be nonempty and contain no control characters")
    if not re.fullmatch(r"[0-9]{1,2}\.[0-9]{2}", version):
        raise ValueError("Version must use the PS3 format 01.10 (1.10 is also accepted)")
    version_bytes = version.zfill(5).encode("ascii")
    raw = bytearray(raw)
    _, _, keys, data, count = struct.unpack_from("<5I", raw)
    changes = {
        b"APP_VER": (None, version_bytes),
        b"VERSION": (None, version_bytes),
        b"CATEGORY": (b"DG", b"DG"),
        b"TITLE": (None, title.encode("utf-8")),
        b"TITLE_ID": (TITLE_ID, TITLE_ID),
    }
    for i in range(count):
        index = 20 + 16 * i
        key_offset, fmt, length, capacity, offset = struct.unpack_from("<HHIII", raw, index)
        name = bytes(raw[keys + key_offset:raw.index(0, keys + key_offset, data)])
        if name in changes:
            expected, value = changes.pop(name)
            start = data + offset
            if fmt != 0x0204 or start + capacity > len(raw):
                raise ValueError(f"Invalid SFO slot: {name!r}")
            if len(value) >= capacity:
                raise ValueError(f"{name.decode()} must fit in {capacity - 1} UTF-8 bytes")
            if expected is not None and raw[start:start + length].rstrip(b"\0") != expected:
                raise ValueError(f"Unexpected source SFO value: {name!r}")
            raw[start:start + capacity] = value.ljust(capacity, b"\0")
            struct.pack_into("<I", raw, index + 4, len(value) + 1)
    if changes:
        raise ValueError(f"Missing SFO keys: {list(changes)}")
    return bytes(raw)


def package_icon(path):
    try:
        from PIL import Image
    except ImportError as error:
        raise ValueError("Custom PNG icons require the desktop extra (Pillow)") from error
    raw = path.read_bytes()
    with Image.open(BytesIO(raw)) as image:
        if image.format != "PNG" or image.width > 320 or image.height > 176:
            raise ValueError("Package icon must be a PNG no larger than 320 × 176 pixels")
        image.load()
    return raw


def build(game, update, output, *, title="College Hoops 2K8 Reborn", icon=None, version="01.10", job=None):
    output = build_destination(output, (game,))
    if output.suffix.lower() != ".pkg":
        raise ValueError("Choose an output filename ending in .pkg")
    if output.exists():
        raise FileExistsError(output)
    game = Path(game) / "PS3_GAME"
    update = Path(update)
    if job:
        job.check()
    first = game / "USRDIR" / "0A"
    with first.open("rb") as f:
        header = f.read(24)
        magic, _, count = struct.unpack_from(">III", header)
        if magic != 0xAA00B3BF or not 1 <= count <= 16:
            raise ValueError("Expected a rebuilt plain 2K8 archive")
        descriptors = f.read(count * 16)
    files = [("PARAM.SFO", game_sfo((game / "PARAM.SFO").read_bytes(), title, version), 3),
             ("ICON0.PNG", package_icon(Path(icon)) if icon else game / "ICON0.PNG", 3),
             ("PS3LOGO.DAT", game / "PS3LOGO.DAT", 3),
             ("USRDIR", None, 4),
             ("USRDIR/EBOOT.BIN", get_eboot(update), 1)]
    for sector_count, raw_name in struct.iter_unpack(">I4x8s", descriptors):
        name = raw_name.decode("utf-16-be").rstrip("\0")
        if not re.fullmatch("0[A-P]", name):
            raise ValueError(f"Unexpected archive bank name: {name!r}")
        path = game / "USRDIR" / name
        if path.stat().st_size != sector_count * 2048:
            raise ValueError(f"Bank size mismatch: {path}")
        files.append((f"USRDIR/{name}", path, 3))
    names = bytearray()
    index = bytearray()
    table_size = ENTRY.size * len(files)
    position = table_size + sum(align(len(name)) for name, _, _ in files)
    records = {}
    for name, payload, kind in files:
        if name in records:
            raise ValueError(f"Duplicate package path: {name}")
        size = payload.stat().st_size if isinstance(payload, Path) else len(payload or b"")
        name_bytes = name.encode("ascii")
        flags = kind | OVERWRITE if payload is not None else kind
        index += ENTRY.pack(table_size + len(names), len(name_bytes), position, size, flags, 0)
        names += name_bytes.ljust(align(len(name_bytes)), b"\0")
        records[name] = position, size, flags
        position += align(size)

    packets = [(1, struct.pack(">I", 3)), (2, struct.pack(">I", 4)),
               (3, struct.pack(">I", 0x0A)), (4, struct.pack(">Q", position))]
    metadata = b"".join(struct.pack(">II", kind, len(data)) + data for kind, data in packets)
    data_offset = align(0xC0 + len(metadata) + 0x40)
    size = data_offset + position + 0x60
    iv = os.urandom(16)
    prefix = HEADER.pack(b"\x7fPKG", 0x8000, 1, 0xC0, len(packets), data_offset - 0xC0,
                         len(files), size, data_offset, position, CONTENT_ID, bytes(16), iv)
    envelope = (prefix.ljust(0xC0, b"\0") + metadata).ljust(data_offset, b"\0")
    output.parent.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(output.parent).free < size:
        raise OSError("Insufficient space for the single PKG")
    temp = output.with_name(f".{output.name}.{uuid4().hex}.partial")
    expected = {}
    checked = 0
    try:
        enc = cipher(iv)
        with temp.open("xb") as out:
            out.write(envelope)
            out.write(enc.encrypt(index + names))
            for name, payload, _ in files:
                start, length, _ = records[name]
                assert out.tell() == data_offset + start
                digest = hashlib.sha256()
                if isinstance(payload, Path):
                    with payload.open("rb") as f:
                        remaining = length
                        while remaining:
                            if job:
                                job.check()
                            block = f.read(min(CHUNK, remaining))
                            if not block:
                                raise OSError(f"Unexpected EOF: {payload}")
                            remaining -= len(block)
                            digest.update(block)
                            out.write(enc.encrypt(block))
                            if job:
                                job.progress(out.tell(), 2 * size, f"Packing {name}")
                        if f.read(1):
                            raise OSError(f"Input grew during packaging: {payload}")
                elif payload is not None:
                    digest.update(payload)
                    out.write(enc.encrypt(payload))
                out.write(enc.encrypt(bytes(align(length) - length)))
                expected[name] = digest.digest()
                print(f"Packed {name} ({length:,} bytes)", flush=True)
            out.write(bytes(0x60))
        with temp.open("rb") as f:
            fields = HEADER.unpack(f.read(HEADER.size))
            if temp.stat().st_size != fields[7] or fields[6] != len(files):
                raise ValueError("PKG header verification failed")
            f.seek(fields[8])
            table = cipher(fields[-1]).decrypt(f.read(len(index) + len(names)))
            found = set()
            for i in range(fields[6]):
                name_offset, name_size, offset, length, kind, pad = ENTRY.unpack_from(table, i * ENTRY.size)
                name = table[name_offset:name_offset + name_size].decode("ascii")
                if name in found or (offset, length, kind) != records.get(name) or pad:
                    raise ValueError(f"PKG directory verification failed: {name}")
                found.add(name)
                f.seek(fields[8] + offset)
                dec = cipher(fields[-1], offset)
                digest = hashlib.sha256()
                remaining = length
                while remaining:
                    if job:
                        job.check()
                    block = f.read(min(CHUNK, remaining))
                    if not block:
                        raise OSError(f"Unexpected PKG EOF: {name}")
                    remaining -= len(block)
                    digest.update(dec.decrypt(block))
                    checked += len(block)
                    if job:
                        job.progress(size + checked, 2 * size, f"Verifying {name}")
                if digest.digest() != expected[name]:
                    raise ValueError(f"PKG payload verification failed: {name}")
                print(f"Verified {name} {digest.hexdigest()}", flush=True)
        if job:
            job.check()
        # Publish the verified file without replacing a competing output.
        if os.name == "nt":
            temp.rename(output)
        else:
            os.link(temp, output)
    finally:
        temp.unlink(missing_ok=True)
    print(f"Built {output} ({size:,} bytes)", flush=True)
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("game", type=Path, help="Existing rebuilt JB folder")
    parser.add_argument("update", type=Path, help="Official BLUS30078 v1.10 update PKG")
    parser.add_argument("output", type=Path, help="New output PKG path")
    parser.add_argument("--title", default="College Hoops 2K8 Reborn", help="Game-list title")
    parser.add_argument("--icon", type=Path, help="Custom PNG, up to 320 × 176 pixels")
    parser.add_argument("--version", default="01.10", help="Displayed version in PS3 format")
    args = parser.parse_args()
    try:
        build(args.game.resolve(), args.update.resolve(), args.output.resolve(),
              title=args.title, icon=args.icon, version=args.version)
    except (OSError, ValueError, struct.error) as error:
        parser.exit(1, f"Package build failed: {error}\n")


if __name__ == "__main__":
    main()
