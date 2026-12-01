"""Read enum constants from bounded CLI metadata without loading the assembly."""
from __future__ import annotations

import struct


def enum_names(data: bytes, namespace: str, name: str) -> set[str]:
    def number(buffer, at, width):
        return struct.unpack_from({2: "<H", 4: "<I", 8: "<Q"}[width], buffer, at)[0]

    def string(heap, at):
        return heap[at:heap.index(b"\0", at)].decode("utf-8")

    if not data.startswith(b"MZ"):
        raise ValueError("Not a PE assembly")
    pe = number(data, 60, 4)
    if data[pe:pe + 4] != b"PE\0\0":
        raise ValueError("Invalid PE signature")
    optional = pe + 24
    magic = number(data, optional, 2)
    directory = {0x10B: 96, 0x20B: 112}.get(magic)
    if directory is None:
        raise ValueError("Unknown PE layout")
    section_start = optional + number(data, pe + 20, 2)

    def map_rva(rva):
        for index in range(number(data, pe + 6, 2)):
            at = section_start + index * 40
            address, length, raw = struct.unpack_from("<III", data, at + 12)
            if address <= rva < address + length:
                return raw + rva - address
        raise ValueError("Unmapped CLI metadata address")

    cli = map_rva(number(data, optional + directory + 14 * 8, 4))
    root = map_rva(number(data, cli + 8, 4))
    metadata = data[root:root + number(data, cli + 12, 4)]
    if not metadata.startswith(b"BSJB"):
        raise ValueError("Missing CLI metadata root")
    cursor = (16 + number(metadata, 12, 4) + 3) & ~3
    streams = {}
    count = number(metadata, cursor + 2, 2)
    cursor += 4
    for _ in range(count):
        offset, length = struct.unpack_from("<II", metadata, cursor)
        stream = string(metadata, cursor + 8)
        cursor = (cursor + 8 + len(stream) + 4) & ~3
        streams[stream] = metadata[offset:offset + length]
    tables, strings = streams["#~"], streams["#Strings"]
    heap = tables[6]
    if heap & 0x40:
        raise ValueError("Unsupported CLI metadata tables header")
    str_width, guid_width, blob_width = (4 if heap & mask else 2 for mask in (1, 2, 4))
    valid, cursor = number(tables, 8, 8), 24
    rows = {}
    for table in range(64):
        if valid & (1 << table):
            rows[table] = number(tables, cursor, 4)
            cursor += 4
    if rows.get(3) or not 0 < rows.get(2, 0) <= 32768 or not rows.get(4):
        raise ValueError("Unsupported CLI type or field tables")

    def coded(bits, *ids):
        return 4 if max(rows.get(table, 0) for table in ids) >= 1 << (16 - bits) else 2

    resolver = coded(2, 0, 26, 35, 1)
    extends = coded(2, 2, 1, 27)
    f_width, m_width = (4 if rows.get(table, 0) >= 65536 else 2 for table in (4, 6))
    type_ref_size = resolver + 2 * str_width
    type_def_size = 4 + 2 * str_width + extends + f_width + m_width
    type_ref = cursor + rows.get(0, 0) * (2 + str_width + 3 * guid_width)
    type_def = type_ref + rows.get(1, 0) * type_ref_size
    field_table = type_def + rows[2] * type_def_size
    field_size = 2 + str_width + blob_width
    if field_table + rows[4] * field_size > len(tables):
        raise ValueError("CLI field tables exceed the metadata stream")
    for index in range(rows[2]):
        at = type_def + index * type_def_size + 4
        if (string(strings, number(tables, at, str_width)) != name or
                string(strings, number(tables, at + str_width, str_width)) != namespace):
            continue
        parent = number(tables, at + 2 * str_width, extends)
        if parent & 3 != 1 or not 0 < parent >> 2 <= rows.get(1, 0):
            raise ValueError("Type does not extend System.Enum")
        reference = type_ref + ((parent >> 2) - 1) * type_ref_size + resolver
        if (string(strings, number(tables, reference, str_width)) != "Enum" or
                string(strings, number(tables, reference + str_width, str_width)) != "System"):
            raise ValueError("Type does not extend System.Enum")
        field_pointer = at + 2 * str_width + extends
        first = number(tables, field_pointer, f_width)
        end = number(tables, field_pointer + type_def_size, f_width) if index + 1 < rows[2] else rows[4] + 1
        if not 0 < first <= end <= rows[4] + 1 or end - first > 512:
            raise ValueError("Invalid enum field bounds")
        result = set()
        for field in range(first, end):
            row = field_table + (field - 1) * field_size
            if number(tables, row, 2) & 0x57 == 0x56:  # Public, static, literal.
                result.add(string(strings, number(tables, row + 2, str_width)))
        return result
    raise ValueError("CLI enum was not found")
