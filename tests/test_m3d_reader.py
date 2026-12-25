import struct
import zlib

from core import m3d_reader


def test_reads_m3d_metadata_from_local_entry_without_central_directory(tmp_path):
    xml = '''<?xml version="1.0"?>
<document version="1.0">
  <infObject type="embodiment">
    <property id="name" value="Поперечина"/>
    <property id="marking"><property id="base" value="181126.99.14.453"/></property>
    <property id="material">
      <property id="name" value="Сталь Ст3пс ГОСТ 535-2005"/>
      <property id="density" value="7850"/>
    </property>
    <property id="mass" value="17.199324"/>
  </infObject>
</document>
'''
    payload = xml.encode("utf-16-be")
    compressor = zlib.compressobj(wbits=-15)
    compressed = compressor.compress(payload) + compressor.flush()
    name = b"MetaProductInfo"
    local_header = struct.pack(
        "<IHHHHHIIIHH",
        0x04034B50, 20, 0, 8, 0, 0,
        zlib.crc32(payload) & 0xFFFFFFFF,
        len(compressed), len(payload), len(name), 0,
    )
    path = tmp_path / "kompas_without_central_directory.m3d"
    path.write_bytes(local_header + name + compressed)

    info = m3d_reader.read_m3d(str(path))

    assert info is not None
    assert info.drawing_no == "181126.99.14.453"
    assert info.part_name == "Поперечина"
    assert info.material == "Сталь Ст3пс ГОСТ 535-2005"
    assert info.mass_kg == 17.1993
