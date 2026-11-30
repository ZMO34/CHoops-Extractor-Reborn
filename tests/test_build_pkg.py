"""Synthetic checks for the RPCS3 PKG exporter."""
import struct

import pytest
from PIL import Image

from choops_py.archive import build_pkg


def make_sfo():
    fields = {"TITLE_ID": "BLUS30078", "CATEGORY": "DG", "TITLE": "2K8",
              "APP_VER": "01.00", "VERSION": "01.02"}
    keys, values, entries = bytearray(), bytearray(), bytearray()
    for name, value in fields.items():
        entries.extend(struct.pack("<HHIII", len(keys), 0x204, len(value) + 1, 128, len(values)))
        keys.extend(name.encode() + b"\0")
        values.extend(value.encode().ljust(128, b"\0"))
    key_start = 20 + len(entries)
    return struct.pack("<5I", 0x46535000, 0x101, key_start, key_start + len(keys), len(fields)) + entries + keys + values


def test_build_pkg_retains_serial_and_branding(tmp_path, monkeypatch):
    game = tmp_path / "rebuilt"
    usr = game / "PS3_GAME" / "USRDIR"
    usr.mkdir(parents=True)
    (usr.parent / "PARAM.SFO").write_bytes(make_sfo())
    (usr.parent / "PS3LOGO.DAT").write_bytes(b"logo")
    bank = struct.pack(">6I", 0xaa00b3bf, 2048, 1, 0, 1, 0)
    bank += struct.pack(">I4x8s", 1, "0A".encode("utf-16-be").ljust(8, b"\0"))
    bank = bank.ljust(2048, b"\0")
    (usr / "0A").write_bytes(bank)
    icon = tmp_path / "custom.png"
    Image.new("RGB", (320, 176)).save(icon)
    output = tmp_path / "Reborn.pkg"
    monkeypatch.setattr(build_pkg, "get_eboot", lambda _: b"SCE\0verified fixture")
    build_pkg.build(game, tmp_path / "update.pkg", output, title="Reborn Test", icon=icon, version="2.34")

    package = output.read_bytes()
    assert package[55:64] == b"BLUS30078"
    header = build_pkg.HEADER.unpack_from(package)
    data = build_pkg.cipher(header[-1]).decrypt(package[header[8]:header[8] + header[9]])
    items = {}
    for entry in range(header[6]):
        name, length, offset, size, flags, _ = build_pkg.ENTRY.unpack_from(data, 32 * entry)
        items[data[name:name + length].decode()] = (data[offset:offset + size], flags)
    assert items["ICON0.PNG"] == (icon.read_bytes(), 0x80000003)
    assert items["USRDIR/0A"] == (bank, 0x80000003)
    assert items["USRDIR/EBOOT.BIN"] == (b"SCE\0verified fixture", 0x80000001)
    sfo, flags = items["PARAM.SFO"]
    assert flags == 0x80000003
    assert b"Reborn Test\0" in sfo and b"BLUS30078\0" in sfo
    assert sfo.count(b"02.34\0") == 2
    with pytest.raises(FileExistsError):
        build_pkg.build(game, tmp_path / "update.pkg", output)
