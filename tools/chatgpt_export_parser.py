# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2025 Schubert Anselme <schubert@anselm.es>

"""Convert a ChatGPT export (conversations.json) into categorized Markdown files."""

import argparse
import json
import os
import re
import stat
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import IO, Any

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


WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"{device}{n}" for device in ("COM", "LPT") for n in range(1, 10)}
)


def sanitize_filename(name: str) -> str:
    """Replace characters that are invalid in filenames and cap the length at 100."""
    # Control characters (NUL included) cannot be part of a file name on any platform
    name = re.sub(r'[\\/*?:"<>|\x00-\x1f\x7f]', "_", name).strip()
    name = name[:100].rstrip(
        ". "
    )  # Windows drops trailing dots and spaces, so "foo." collides
    if name.split(".", 1)[0].upper() in WINDOWS_RESERVED:
        name = f"_{name}"  # CON, NUL, COM1 ... are devices on Windows, with or without an extension
    return name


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


def validate_conversation(chat: dict, source: Path) -> None:
    """Reject a conversation whose fields the parser reads in a shape it cannot handle.

    ChatGPT exports carry ``"title": null`` for untitled chats, which is accepted. Everything
    else must have the documented type, so a damaged export fails with a message that names the
    conversation instead of a traceback halfway through writing.
    """
    label = chat.get("title") if isinstance(chat.get("title"), str) else "untitled"

    def fail(problem: str) -> ToolError:
        return ToolError(f"{source}: conversation {label!r} {problem}")

    if chat.get("title") is not None and not isinstance(chat["title"], str):
        raise fail("has a title that is not a string")
    create_time = chat.get("create_time")
    if create_time is not None:
        if isinstance(create_time, bool) or not isinstance(create_time, (int, float)):
            raise fail("has a create_time that is not a number")
        try:
            datetime.fromtimestamp(create_time)
        except (OverflowError, OSError, ValueError) as error:
            raise fail(
                f"has a create_time outside the supported range ({error})"
            ) from error
    mapping = chat.get("mapping", {})
    if not isinstance(mapping, dict) or not all(
        isinstance(node, dict) for node in mapping.values()
    ):
        raise fail("has a mapping that is not an object of message nodes")
    for node in mapping.values():
        message = node.get("message")
        if message is None:
            continue
        content = message.get("content") if isinstance(message, dict) else None
        author = message.get("author") if isinstance(message, dict) else None
        if not isinstance(content, dict) or not isinstance(author, dict):
            raise fail("has a message without a content object and an author object")
        if not isinstance(author.get("role"), str):
            raise fail("has a message whose author role is not a string")
        parts = content.get("parts", [])
        if not isinstance(parts, list):
            raise fail("has a message whose content parts are not a list")
        for part in parts:
            if not isinstance(part, (str, dict)):
                raise fail("has a content part that is neither text nor an object")
            if isinstance(part, dict) and not isinstance(part.get("text", ""), str):
                raise fail("has a content part whose text is not a string")


def open_inside(root: Path, path: Path) -> IO[str]:
    """Open ``path`` under ``root`` for writing, refusing to go through symlinks or links.

    ``safe_directory`` only keeps names from climbing out lexically; a symlink that already sits
    in the output tree (a year, month or category directory, or the file itself) would still
    send the export somewhere else. In order: ``path`` must lie lexically under ``root`` with no
    ``..`` part; no existing component below ``root`` may be a symlink (missing ones are
    created); as a backstop the resolved parent must lie inside the resolved ``root``; the
    destination may not be a symlink; and it is opened with O_NOFOLLOW where the platform has
    it, which also closes the race on the last component. An existing regular file is truncated
    and rewritten, as with ``open(path, "w")``, but a file with other hard links or a special
    file is refused. ``root`` itself may be a symlink (it is followed): the user chose it.

    Not covered: a local attacker who swaps a directory for a symlink between these checks
    and the open, which only a ``dir_fd`` walk would stop.

    A new file is created with mode 0o600, readable by its owner only: it holds private chat
    history. An existing file keeps its mode.

    Returns a UTF-8 text file the caller owns and closes. Raises ``ToolError`` for every
    refusal and for any error creating the directories or opening the file.
    """
    try:
        parts = path.relative_to(root).parts[:-1]
    except ValueError as error:
        raise ToolError(f"{path} is not inside {root}") from error
    if ".." in parts:
        raise ToolError(f"{path} climbs out of {root}; refusing to write there")
    current = root
    for part in parts:
        current /= part
        if current.is_symlink():
            raise ToolError(
                f"{current} is a symlink; refusing to write the export through it"
            )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        parent_inside = path.parent.resolve().is_relative_to(root.resolve())
    except OSError as error:
        raise ToolError(
            f"cannot create {path.parent}: {error.strerror or error}"
        ) from error
    if not parent_inside:
        raise ToolError(
            f"{path.parent} resolves outside {root}; refusing to write there"
        )
    # explicit check for a clear message and for platforms without O_NOFOLLOW
    if path.is_symlink():
        raise ToolError(f"{path} is a symlink; refusing to write the export through it")
    # No O_TRUNC yet: it would rewrite a hard-linked file before it can be checked. O_BINARY
    # (Windows only) keeps the C runtime from translating newlines a second time.
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        descriptor = os.open(path, flags, 0o600)
    except (OSError, ValueError) as error:  # ValueError: an embedded NUL in the name
        raise ToolError(
            f"cannot write {path}: {getattr(error, 'strerror', None) or error}"
        ) from error
    try:
        status = os.fstat(descriptor)
        if not stat.S_ISREG(status.st_mode) or status.st_nlink > 1:
            raise ToolError(
                f"{path} is not a plain file with a single link; refusing to overwrite it"
            )
        os.ftruncate(descriptor, 0)
        return os.fdopen(descriptor, "w", encoding="utf-8")
    except BaseException:
        os.close(descriptor)
        raise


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
        validate_conversation(chat, input_path)

    written: set[str] = set()
    for chat in chats:
        title = sanitize_filename(chat.get("title") or "") or "untitled"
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

        with open_inside(output_dir, output_path) as out:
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
