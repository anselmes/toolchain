# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2025 Schubert Anselme <schubert@anselm.es>

"""Convert a ChatGPT export (conversations.json) into categorized Markdown files."""

import argparse
import json
import re
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from tools.common import (
    Settings,
    ToolError,
    add_common_arguments,
    configure_logging,
    entrypoint,
    load_config,
)

KEYWORDS = {
    "Networking": ["BGP", "WireGuard", "routing", "switch", "interface"],
    "Linux": ["ZFS", "kernel", "boot", "GRUB", "initramfs", "systemd"],
    "iOS": ["SwiftUI", "SwiftData", "HealthKit", "WidgetKit", "AppIntents"],
    "Python": ["python", "script", "argparse", "json"],
    "Security": ["LUKS", "encryption", "SOPS", "cert-manager"],
    "Containers": ["docker", "podman", "k8s", "container"],
    "General": [],
}


def infer_category(
    title: str,
    message_texts: list[str],
    keywords: dict[str, list[str]] | None = None,
) -> str:
    """Return the first category whose keywords appear in the title or messages."""
    keywords = parse_categories(KEYWORDS if keywords is None else keywords)
    content = title.lower() + " " + " ".join(message_texts).lower()
    for category, words in keywords.items():
        if any(kw.lower() in content for kw in words):
            return category
    return "General"


def sanitize_filename(name: str) -> str:
    """Replace characters that are invalid in filenames and cap the length at 100."""
    name = re.sub(r'[\\/*?:"<>|]', "_", name).strip()
    return name[:100]


def safe_directory(name: str) -> str:
    """A single directory name: path separators are replaced and ``.``/``..`` are refused."""
    cleaned = sanitize_filename(name.replace("\\", "_").replace("/", "_"))
    if cleaned in ("", ".", ".."):
        raise ToolError(f"category {name!r} is not usable as a directory name")
    return cleaned


def parse_categories(value: Any) -> dict[str, list[str]]:
    """Validate a category map; a JSON string (from the environment) is parsed first."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as error:
            raise ToolError(f"categories is not valid JSON: {error}") from error
    if not isinstance(value, dict) or not all(
        isinstance(name, str)
        and isinstance(words, list)
        and all(isinstance(word, str) for word in words)
        for name, words in value.items()
    ):
        raise ToolError(
            'categories must map each name to a list of words, e.g. {"Food": ["pasta"]}'
        )
    return value


def parse_chat_export(
    input_path: Path,
    output_dir: Path,
    keywords: dict[str, list[str]] | None = None,
) -> None:
    """Write one Markdown file per conversation under year/month/category."""
    if keywords is None:
        keywords = KEYWORDS
    # Reject unusable or colliding category names before anything is written; the "General"
    # fallback is a category too.
    owners: dict[str, str] = {}
    for category in (*keywords, "General"):
        directory = safe_directory(category)
        # casefold: macOS and Windows file systems treat Food and food as one directory
        if owners.setdefault(directory.casefold(), category) != category:
            raise ToolError(
                f"categories {owners[directory.casefold()]!r} and {category!r} would share the directory {directory!r}"
            )
    try:
        with open(input_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise ToolError(
            f"{input_path} is not a valid ChatGPT export ({error})"
        ) from error

    chats = data.get("conversations") if isinstance(data, dict) else data
    if not isinstance(chats, list) or not all(isinstance(chat, dict) for chat in chats):
        raise ToolError(
            f"{input_path} must hold a list of conversation objects or an object with a "
            "'conversations' list"
        )

    for chat in chats:
        mapping = chat.get("mapping", {})
        if not isinstance(mapping, dict) or not all(
            isinstance(node, dict) for node in mapping.values()
        ):
            raise ToolError(
                f"{input_path}: the mapping of conversation "
                f"{chat.get('title', 'untitled')!r} must be an object of message nodes"
            )

    written: set[str] = set()
    for chat in chats:
        title = sanitize_filename(chat.get("title", "untitled"))
        messages = chat.get("mapping", {})

        # Extract message content for category inference
        content_texts = []
        for node in messages.values():
            msg = node.get("message")
            if msg:
                parts = msg["content"].get("parts", [])
                for part in parts:
                    if isinstance(part, str):
                        content_texts.append(part)
                    elif isinstance(part, dict) and "text" in part:
                        content_texts.append(part["text"])

        # Date info
        create_time = chat.get("create_time") or 0
        dt = datetime.fromtimestamp(create_time)
        year = dt.strftime("%Y")
        month = dt.strftime("%B")  # "January", "February", etc.
        date_str = dt.strftime("%Y-%m-%d %H:%M:%S")

        category = safe_directory(infer_category(title, content_texts, keywords))
        output_path = output_dir / year / month / category / f"{title}.md"
        # Same title and category in the same month: keep both conversations instead of
        # overwriting one (compared case-insensitively, as macOS and Windows would).
        copy = 1
        while str(output_path).casefold() in written:
            copy += 1
            output_path = output_path.with_name(f"{title} ({copy}).md")
        written.add(str(output_path).casefold())
        output_path.parent.mkdir(parents=True, exist_ok=True)

        with open(output_path, "w", encoding="utf-8") as out:
            out.write(f"# {title}\n")
            out.write(f"_Created: {date_str}_\n")
            out.write(f"_Category: {category}_\n\n")

            for node in messages.values():
                msg = node.get("message")
                if msg:
                    role = msg["author"]["role"]
                    parts = msg["content"].get("parts", [])
                    prefix = "### User" if role == "user" else "### Assistant"
                    for part in parts:
                        if isinstance(part, str):
                            out.write(f"{prefix}\n\n{part.strip()}\n\n---\n\n")
                        elif isinstance(part, dict):
                            text = part.get("text") or json.dumps(part, indent=2)
                            out.write(f"{prefix}\n\n{text.strip()}\n\n---\n\n")


def cli(argv: Sequence[str] | None) -> int:
    parser = argparse.ArgumentParser(prog="chatgpt-export-parser", description=__doc__)
    add_common_arguments(parser)
    parser.add_argument(
        "--input", required=True, type=Path, help="Path to conversations.json"
    )
    parser.add_argument(
        "--output", required=True, type=Path, help="Directory to write markdown files"
    )
    args = parser.parse_args(argv)
    configure_logging(args.verbose)
    settings = Settings("chatgpt-export-parser", load_config(args.config))
    keywords = settings.get("categories", default=KEYWORDS, cast=parse_categories)
    parse_chat_export(
        args.input.expanduser().resolve(), args.output.expanduser().resolve(), keywords
    )
    return 0


main = entrypoint(cli)

if __name__ == "__main__":
    raise SystemExit(main())
