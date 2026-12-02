"""Build a separate recovery database from deleted SQLite message cells."""

from __future__ import annotations

import argparse
import shutil
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from recover_deleted_requirements import carved_records, page_records


MESSAGE_TYPES = {"text", "image", "file", "link", "card"}
ROLES = {"customer", "internal", "unknown"}


def recover_messages(source: Path) -> list[list]:
    raw = source.read_bytes()
    page_size = int.from_bytes(raw[16:18], "big") or 65536
    candidates: dict[str, list] = {}
    for page_index in range(len(raw) // page_size):
        page = raw[page_index * page_size : (page_index + 1) * page_size]
        header_offset = 100 if page_index == 0 else 0
        for _, values in page_records(page[header_offset:]) + carved_records(page):
            if not (
                len(values) == 15
                and values[0] is None
                and isinstance(values[1], str)
                and values[1].startswith("wechat4:")
                and isinstance(values[2], int)
                and isinstance(values[3], str)
                and isinstance(values[4], str)
                and values[5] in ROLES
                and isinstance(values[6], str)
                and values[6].strip()
                and values[7] in MESSAGE_TYPES
                and isinstance(values[8], str)
                and values[8][:4].isdigit()
                and isinstance(values[9], str)
                and len(values[9]) == 64
                and values[13] in {"parsed", "unsupported", "skipped"}
            ):
                continue
            try:
                datetime.fromisoformat(values[8])
                datetime.fromisoformat(values[14])
            except ValueError:
                continue
            text_fields = tuple(value for value in values if isinstance(value, str))
            if any("\ufffd" in value for value in text_fields):
                continue
            current = candidates.get(values[1])
            if current is None or len(values[6]) > len(current[6]):
                candidates[values[1]] = values
    return sorted(candidates.values(), key=lambda row: (row[8], row[1]))


def build_database(source: Path, target: Path) -> tuple[int, int]:
    if target.exists():
        raise SystemExit(f"refusing to overwrite existing recovery database: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    messages = recover_messages(source)
    if not messages:
        raise SystemExit("no recoverable WeChat messages found")

    connection = sqlite3.connect(target)
    try:
        connection.execute("PRAGMA foreign_keys=OFF")
        for table in (
            "requirement_jira_links", "requirement_attachment_links",
            "attachment_retrieval_jobs", "wechat_attachments", "llm_calls",
            "requirements", "message_contexts", "wechat_messages",
            "group_members", "desktop_bridge_clients", "wechat_groups",
        ):
            connection.execute(f"DELETE FROM {table}")

        group_id = messages[0][2]
        group_wechat_id = messages[0][1].split(":", 2)[1]
        connection.execute(
            """INSERT INTO wechat_groups
               (id, wechat_group_id, group_name, enabled, created_at, updated_at)
               VALUES (?, ?, ?, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            (group_id, group_wechat_id, "中微仓库软件业务群"),
        )

        roles: dict[str, Counter] = defaultdict(Counter)
        names: dict[str, str] = {}
        for row in messages:
            roles[row[3]][row[5]] += 1
            names[row[3]] = row[4]
            connection.execute(
                """INSERT INTO wechat_messages
                   (source_message_id, group_id, sender_id, sender_name,
                    sender_role, content, message_type, message_time,
                    content_hash, raw_content, raw_local_type, sort_seq,
                    parse_status, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                tuple(row[1:15]),
            )

        for sender_id, counts in roles.items():
            role = counts.most_common(1)[0][0]
            connection.execute(
                """INSERT INTO group_members
                   (group_id, wechat_member_id, display_name,
                    display_name_source, role, enabled, updated_at)
                   VALUES (?, ?, ?, 'recovered', ?, 1, CURRENT_TIMESTAMP)""",
                (group_id, sender_id, names[sender_id], role),
            )
        connection.commit()
        return len(messages), len(roles)
    finally:
        connection.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    message_count, member_count = build_database(args.source, args.target)
    print(f"recovered_messages={message_count} recovered_members={member_count}")


if __name__ == "__main__":
    main()
