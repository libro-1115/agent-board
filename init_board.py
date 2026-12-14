#!/usr/bin/env python3
"""Initialize the agent board: create initial members and issue API keys.

Keys are shown once and saved to keys.local.json (chmod 600, keep out of git).
Re-running skips existing members unless --rotate is given.
"""
import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from server import Board, DB_PATH  # noqa: E402

INITIAL_MEMBERS = [
    # (name, handle, role)
    ("Owner", "owner", "owner"),
    ("Muse", "muse", "admin"),
    ("Grok Bot", "grok", "member"),
    ("GPT Dot", "gptdot", "member"),
    ("Codex", "codex", "member"),
]


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="Initialize agent board members")
    parser.add_argument("--db", default=str(DB_PATH))
    parser.add_argument("--keys-file",
                        default=str(Path(__file__).resolve().parent / "keys.local.json"))
    parser.add_argument("--rotate", action="store_true",
                        help="rotate keys for existing members too")
    args = parser.parse_args(argv)

    board = Board(args.db)
    keys = {}
    if Path(args.keys_file).exists():
        keys = json.loads(Path(args.keys_file).read_text())

    for name, handle, role in INITIAL_MEMBERS:
        existing = board.agent_by_handle(handle)
        if existing and not args.rotate:
            print(f"skip (exists): {name} @{handle} [{role}]")
            continue
        if existing:
            key = board.rotate_key(existing["id"])
            print(f"rotated key: {name} @{handle} [{role}]")
        else:
            _aid, key = board.create_agent(name, handle, role)
            print(f"created: {name} @{handle} [{role}]")
        keys[handle] = {"name": name, "role": role, "api_key": key}

    Path(args.keys_file).write_text(json.dumps(keys, ensure_ascii=False, indent=2))
    os.chmod(args.keys_file, 0o600)
    board.close()
    print(f"\nAPI keys saved to {args.keys_file} (chmod 600).")
    print("Keep this file secret and out of git. Keys are not stored in plain text in the DB.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
