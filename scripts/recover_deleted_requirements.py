"""Read deleted Requirement rows from intact SQLite table-leaf pages.

This is a narrow recovery helper for the collector's accidental test-data
overwrite. It never opens the database for writing and never changes a page.
"""

from __future__ import annotations

import argparse
import json
import struct
from pathlib import Path
from typing import Any


def read_varint(data: bytes, offset: int) -> tuple[int, int]:
    value = 0
    for index in range(9):
        byte = data[offset + index]
        if index == 8:
            return (value << 8) | byte, offset + 9
        value = (value << 7) | (byte & 0x7F)
        if not byte & 0x80:
            return value, offset + index + 1
    raise ValueError("invalid varint")


def decode_integer(raw: bytes) -> int:
    return int.from_bytes(raw, "big", signed=True)


def decode_record(payload: bytes) -> list[Any]:
    header_size, cursor = read_varint(payload, 0)
    serial_types: list[int] = []
    while cursor < header_size:
        serial_type, cursor = read_varint(payload, cursor)
        serial_types.append(serial_type)
    body_cursor = header_size
    values: list[Any] = []
    for serial_type in serial_types:
        if serial_type == 0:
            values.append(None)
            continue
        if serial_type in {8, 9}:
            values.append(serial_type - 8)
            continue
        sizes = {1: 1, 2: 2, 3: 3, 4: 4, 5: 6, 6: 8, 7: 8}
        if serial_type in sizes:
            size = sizes[serial_type]
            raw = payload[body_cursor : body_cursor + size]
            body_cursor += size
            values.append(struct.unpack(">d", raw)[0] if serial_type == 7 else decode_integer(raw))
            continue
        size = (serial_type - (12 if serial_type % 2 == 0 else 13)) // 2
        raw = payload[body_cursor : body_cursor + size]
        body_cursor += size
        values.append(raw if serial_type % 2 == 0 else raw.decode("utf-8", errors="replace"))
    return values


def page_records(page: bytes) -> list[tuple[int, list[Any]]]:
    if not page or page[0] != 0x0D:
        return []
    cell_count = int.from_bytes(page[3:5], "big")
    records: list[tuple[int, list[Any]]] = []
    for index in range(cell_count):
        pointer_offset = 8 + index * 2
        cell_offset = int.from_bytes(page[pointer_offset : pointer_offset + 2], "big")
        try:
            payload_size, cursor = read_varint(page, cell_offset)
            rowid, cursor = read_varint(page, cursor)
            payload = page[cursor : cursor + payload_size]
            if len(payload) == payload_size:
                records.append((rowid, decode_record(payload)))
        except (IndexError, UnicodeError, ValueError, struct.error):
            continue
    return records


def carved_records(page: bytes) -> list[tuple[int, list[Any]]]:
    """Find cells whose page header and pointer array were overwritten."""
    records: list[tuple[int, list[Any]]] = []
    for cell_offset in range(len(page)):
        try:
            payload_size, cursor = read_varint(page, cell_offset)
            if payload_size < 20 or payload_size > len(page) - cursor:
                continue
            rowid, cursor = read_varint(page, cursor)
            if rowid < 1 or rowid > 1_000_000:
                continue
            payload = page[cursor : cursor + payload_size]
            records.append((rowid, decode_record(payload)))
        except (IndexError, UnicodeError, ValueError, struct.error):
            continue
    return records


def requirement_candidate(rowid: int, values: list[Any], page_number: int) -> dict[str, Any] | None:
    # Requirement table columns:
    # id, context_id, problem, factory, department, user, date, confidence,
    # status, source ids, created, updated.
    if len(values) != 12:
        return None
    stored_id, context_id, problem, factory, department, user_name = values[:6]
    row_id = rowid if stored_id is None else stored_id
    if not (
        isinstance(row_id, int)
        and isinstance(context_id, int)
        and isinstance(problem, str)
        and isinstance(factory, str)
        and isinstance(department, str)
        and isinstance(user_name, str)
        and problem.strip()
    ):
        return None
    return {
        "page": page_number,
        "rowid": rowid,
        "id": row_id,
        "context_id": context_id,
        "problem_description": problem,
        "factory": factory,
        "department": department,
        "user_name": user_name,
        "requirement_date": values[6],
        "confidence": values[7],
        "status": values[8],
        "source_message_ids": values[9],
        "created_at": values[10],
        "updated_at": values[11],
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("database", type=Path)
    args = parser.parse_args()
    raw = args.database.read_bytes()
    page_size = int.from_bytes(raw[16:18], "big") or 65536
    candidates: list[dict[str, Any]] = []
    for page_index in range(len(raw) // page_size):
        start = page_index * page_size
        page = raw[start : start + page_size]
        header_offset = 100 if page_index == 0 else 0
        records = page_records(page[header_offset:])
        if not records:
            records = carved_records(page)
        for rowid, values in records:
            candidate = requirement_candidate(rowid, values, page_index + 1)
            if candidate:
                candidates.append(candidate)
    unique = {
        (
            item["id"], item["problem_description"], item["user_name"],
            item["requirement_date"], item["source_message_ids"],
        ): item
        for item in candidates
    }
    # ASCII escapes survive older Windows console code pages; JSON readers
    # still restore the original Chinese text exactly.
    print(json.dumps(list(unique.values()), ensure_ascii=True, indent=2, default=str))


if __name__ == "__main__":
    main()
