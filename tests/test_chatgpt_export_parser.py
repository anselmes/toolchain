# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2026 Schubert Anselme <schubert@anselm.es>

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import chatgpt_export_parser as parser
from tools.common import ToolError


class SymlinkTests(unittest.TestCase):
    """The export must stay inside the output directory, whatever the tree already holds."""

    chat = {"title": "plain", "create_time": 1_700_000_000, "mapping": {}}

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "c.json"
        self.source.write_text(json.dumps([self.chat]), encoding="utf-8")
        self.out = self.root / "out"
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.month = self.out / "2023" / "November"

    def export(self, out: Path | None = None) -> None:
        parser.parse_chat_export(self.source, out or self.out)

    def test_a_symlinked_category_directory_is_refused(self) -> None:
        self.month.mkdir(parents=True)
        (self.month / "General").symlink_to(self.outside)
        with self.assertRaises(ToolError) as caught:
            self.export()
        self.assertIn("symlink", str(caught.exception))
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_a_symlinked_year_directory_is_refused(self) -> None:
        self.out.mkdir()
        (self.out / "2023").symlink_to(self.outside)
        with self.assertRaises(ToolError):
            self.export()
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_a_symlinked_destination_file_is_not_overwritten(self) -> None:
        target = self.outside / "precious.txt"
        target.write_text("keep me", encoding="utf-8")
        (self.month / "General").mkdir(parents=True)
        (self.month / "General" / "plain.md").symlink_to(target)
        with self.assertRaises(ToolError):
            self.export()
        self.assertEqual(target.read_text(encoding="utf-8"), "keep me")

    def test_a_dangling_destination_symlink_is_not_followed(self) -> None:
        (self.month / "General").mkdir(parents=True)
        (self.month / "General" / "plain.md").symlink_to(self.outside / "new.txt")
        with self.assertRaises(ToolError):
            self.export()
        self.assertFalse((self.outside / "new.txt").exists())

    def test_a_symlinked_output_directory_is_the_users_choice(self) -> None:
        link = self.root / "link"
        link.symlink_to(self.outside)
        self.export(link)
        self.assertTrue(
            (self.outside / "2023" / "November" / "General" / "plain.md").is_file()
        )

    @unittest.skipUnless(hasattr(os, "O_NOFOLLOW"), "needs O_NOFOLLOW")
    def test_o_nofollow_alone_stops_a_symlinked_destination(self) -> None:
        target = self.outside / "precious.txt"
        target.write_text("keep me", encoding="utf-8")
        (self.month / "General").mkdir(parents=True)
        (self.month / "General" / "plain.md").symlink_to(target)
        # Blind the explicit checks: only O_NOFOLLOW is left to refuse, and open() fails.
        with mock.patch.object(Path, "is_symlink", return_value=False):
            with self.assertRaises(ToolError) as caught:
                self.export()
        self.assertIn("cannot write", str(caught.exception))
        self.assertEqual(target.read_text(encoding="utf-8"), "keep me")

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_a_new_file_is_private_to_its_owner(self) -> None:
        previous = os.umask(0)  # the worst case: nothing masked out
        self.addCleanup(os.umask, previous)
        self.export()
        written = self.month / "General" / "plain.md"
        self.assertEqual(written.stat().st_mode & 0o777, 0o600)

    def test_the_resolve_check_is_a_backstop_for_the_component_check(self) -> None:
        self.month.mkdir(parents=True)
        (self.month / "General").symlink_to(self.outside)
        with mock.patch.object(Path, "is_symlink", return_value=False):
            with self.assertRaises(ToolError) as caught:
                self.export()
        self.assertIn("resolves outside", str(caught.exception))
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_the_explicit_check_covers_platforms_without_o_nofollow(self) -> None:
        target = self.outside / "precious.txt"
        target.write_text("keep me", encoding="utf-8")
        (self.month / "General").mkdir(parents=True)
        (self.month / "General" / "plain.md").symlink_to(target)
        with mock.patch.object(os, "O_NOFOLLOW", 0, create=True):
            with self.assertRaises(ToolError):
                self.export()
        self.assertEqual(target.read_text(encoding="utf-8"), "keep me")

    def test_a_hard_linked_destination_is_not_rewritten(self) -> None:
        victim = self.outside / "victim.txt"
        victim.write_text("keep me", encoding="utf-8")
        (self.month / "General").mkdir(parents=True)
        os.link(victim, self.month / "General" / "plain.md")
        with self.assertRaises(ToolError) as caught:
            self.export()
        self.assertIn("single link", str(caught.exception))
        self.assertEqual(victim.read_text(encoding="utf-8"), "keep me")

    def test_an_existing_regular_file_is_still_overwritten(self) -> None:
        (self.month / "General").mkdir(parents=True)
        target = self.month / "General" / "plain.md"
        target.write_text(
            "old content that is longer than the new header", encoding="utf-8"
        )
        self.export()
        self.assertTrue(target.read_text(encoding="utf-8").startswith("# plain\n"))
        self.assertNotIn("old content", target.read_text(encoding="utf-8"))

    def test_a_symlink_planted_at_a_duplicate_name_is_refused(self) -> None:
        second = {**self.chat, "title": "plain"}
        self.source.write_text(json.dumps([self.chat, second]), encoding="utf-8")
        target = self.outside / "precious.txt"
        target.write_text("keep me", encoding="utf-8")
        (self.month / "General").mkdir(parents=True)
        (self.month / "General" / "plain (2).md").symlink_to(target)
        with self.assertRaises(ToolError):
            self.export()
        self.assertEqual(target.read_text(encoding="utf-8"), "keep me")

    def test_a_relative_output_directory_works(self) -> None:
        previous = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)
        parser.parse_chat_export(self.source, Path("rel"))
        self.assertTrue(
            (self.root / "rel" / "2023" / "November" / "General" / "plain.md").is_file()
        )

    def test_errors_creating_or_opening_are_tool_errors(self) -> None:
        self.out.mkdir()
        (self.out / "2023").write_text(
            "a file where a directory belongs", encoding="utf-8"
        )
        with self.assertRaises(ToolError) as caught:
            self.export()
        self.assertIn("cannot create", str(caught.exception))
        directory = self.out / "dir.md"
        directory.mkdir()
        with self.assertRaises(ToolError) as caught:
            parser.open_inside(self.out, directory)
        self.assertIn("cannot write", str(caught.exception))
        with self.assertRaises(ToolError):
            parser.open_inside(self.out, self.out / "a\x00b.md")

    def test_open_inside_checks_the_path_before_creating_anything(self) -> None:
        self.out.mkdir()
        with self.assertRaises(ToolError):
            parser.open_inside(self.out, self.out / ".." / "escaped" / "deep" / "x.md")
        self.assertFalse((self.root / "escaped").exists())
        with self.assertRaises(ToolError):
            parser.open_inside(self.out, self.outside / "x.md")  # not under root at all

    def test_open_inside_refuses_a_path_that_resolves_outside(self) -> None:
        self.out.mkdir()
        with self.assertRaises(ToolError):
            parser.open_inside(self.out, self.out / ".." / "outside" / "x.md")


class InferCategoryTests(unittest.TestCase):
    def test_matches_title_or_messages_case_insensitively(self) -> None:
        self.assertEqual(parser.infer_category("WireGuard setup", []), "Networking")
        self.assertEqual(parser.infer_category("x", ["fix my GRUB"]), "Linux")

    def test_falls_back_to_general(self) -> None:
        self.assertEqual(parser.infer_category("recipes", ["pasta"]), "General")

    def test_custom_keywords_replace_the_defaults(self) -> None:
        keywords = {"Food": ["pasta"], "General": []}
        self.assertEqual(parser.infer_category("t", ["pasta"], keywords), "Food")
        self.assertEqual(parser.infer_category("wireguard", [], keywords), "General")


class SanitizeFilenameTests(unittest.TestCase):
    def test_invalid_characters_and_length(self) -> None:
        self.assertEqual(parser.sanitize_filename('a/b:c*?"<>|d'), "a_b_c______d")
        self.assertEqual(len(parser.sanitize_filename("x" * 300)), 100)

    def test_windows_reserved_names_and_trailing_dots_are_made_safe(self) -> None:
        for reserved in ("CON", "nul", "Com1", "lpt9.txt", "aux.v2"):
            self.assertEqual(parser.sanitize_filename(reserved), f"_{reserved}")
        self.assertEqual(parser.sanitize_filename("foo."), "foo")
        self.assertEqual(parser.sanitize_filename("foo. . "), "foo")
        self.assertEqual(parser.sanitize_filename("console"), "console")
        self.assertEqual(parser.sanitize_filename("COM0"), "COM0")
        self.assertEqual(parser.safe_directory("CON"), "_CON")

    def test_control_characters_are_replaced(self) -> None:
        self.assertEqual(parser.sanitize_filename("a\x00b\nc\x7fd"), "a_b_c_d")
        self.assertEqual(parser.safe_directory("Bad\x00Name"), "Bad_Name")

    def test_a_nul_in_a_category_or_title_is_written_not_a_traceback(self) -> None:
        chat = {"title": "Nul\x00title", "create_time": 1_700_000_000, "mapping": {}}
        with tempfile.TemporaryDirectory() as tmp:
            source, out = Path(tmp, "c.json"), Path(tmp, "out")
            source.write_text(json.dumps([chat]), encoding="utf-8")
            parser.parse_chat_export(source, out, {"Bad\x00Name": ["nul"]})
            files = list(out.rglob("*.md"))
            self.assertEqual([f.name for f in files], ["Nul_title.md"])
            self.assertEqual(files[0].parent.name, "Bad_Name")


class ParseCategoriesTests(unittest.TestCase):
    def test_a_json_string_from_the_environment_is_parsed(self) -> None:
        self.assertEqual(
            parser.parse_categories('{"Food": ["pasta"]}'), {"Food": ["pasta"]}
        )

    def test_a_non_string_category_name_is_a_tool_error(self) -> None:
        with self.assertRaises(ToolError):
            parser.parse_categories({1: ["x"]})

    def test_bad_shapes_are_tool_errors(self) -> None:
        for bad in ("not json", '{"Food": 1}', '["a"]', {"Food": [1]}, '{"Food": "x"}'):
            with self.subTest(bad=bad), self.assertRaises(ToolError):
                parser.parse_categories(bad)


class ParseChatExportTests(unittest.TestCase):
    def test_writes_a_categorized_markdown_file(self) -> None:
        chat = {
            "title": "ZFS pool",
            "create_time": 1_700_000_000,
            "mapping": {
                "1": {
                    "message": {
                        "author": {"role": "user"},
                        "content": {"parts": ["how do I scrub?"]},
                    }
                },
                "2": {"message": None},
                "3": {
                    "message": {
                        "author": {"role": "assistant"},
                        "content": {"parts": [{"text": "zpool scrub"}]},
                    }
                },
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            source, out = Path(tmp, "c.json"), Path(tmp, "out")
            source.write_text(json.dumps([chat]), encoding="utf-8")
            parser.parse_chat_export(source, out)
            files = list(out.rglob("*.md"))
            self.assertEqual(len(files), 1)
            self.assertEqual(files[0].parent.name, "Linux")
            text = files[0].read_text()
        self.assertIn("### User\n\nhow do I scrub?", text)
        self.assertIn("### Assistant\n\nzpool scrub", text)

    def test_a_category_cannot_escape_the_output_directory(self) -> None:
        self.assertEqual(parser.safe_directory("a/b"), "a_b")
        for bad in ("..", ".", ""):
            with self.subTest(bad=bad), self.assertRaises(ToolError):
                parser.safe_directory(bad)
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp, "c.json")
            source.write_text(
                json.dumps([{"title": "t", "mapping": {}}]), encoding="utf-8"
            )
            with self.assertRaises(ToolError):
                parser.parse_chat_export(source, Path(tmp, "out"), {"..": []})
            parser.parse_chat_export(source, Path(tmp, "out2"), {"/escape/x": ["t"]})
            self.assertEqual(len(list(Path(tmp, "out2").rglob("_escape_x"))), 1)
            self.assertFalse(Path("/escape/x/t.md").exists())

    def test_categories_that_share_a_directory_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp, "export.json")
            source.write_text("[]", encoding="utf-8")
            cases: list[dict[str, list[str]]] = [
                {"a/b": ["x"], "a_b": ["y"]},
                {"General_": [], "General?": []},
            ]
            for categories in cases:
                with self.subTest(categories=categories), self.assertRaises(ToolError):
                    parser.parse_chat_export(source, Path(tmp, "out"), categories)
            self.assertFalse(Path(tmp, "out").exists())

    def test_conversations_with_the_same_title_are_both_kept(self) -> None:
        chat = {"title": "Same", "create_time": 1_700_000_000, "mapping": {}}
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp, "export.json")
            source.write_text(json.dumps([chat, chat]), encoding="utf-8")
            parser.parse_chat_export(source, Path(tmp, "out"))
            names = sorted(p.name for p in Path(tmp, "out").rglob("*.md"))
        self.assertEqual(names, ["Same (2).md", "Same.md"])

    def test_titles_that_differ_only_in_case_are_both_kept(self) -> None:
        chats = [
            {"title": "Same", "create_time": 1_700_000_000, "mapping": {}},
            {"title": "same", "create_time": 1_700_000_000, "mapping": {}},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp, "export.json")
            source.write_text(json.dumps(chats), encoding="utf-8")
            parser.parse_chat_export(source, Path(tmp, "out"))
            names = {p.name.casefold() for p in Path(tmp, "out").rglob("*.md")}
        self.assertEqual(names, {"same.md", "same (2).md"})

    def test_categories_that_differ_only_in_case_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp, "export.json")
            source.write_text("[]", encoding="utf-8")
            with self.assertRaises(ToolError):
                parser.parse_chat_export(
                    source, Path(tmp, "out"), {"Food": [], "food": []}
                )

    def test_exports_of_the_wrong_shape_or_encoding_are_tool_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp, "export.json")
            for content in (
                b'"x"',
                b"3",
                b'["not a chat"]',
                b"null",
                b'{"conversations": 1}',
                b"\xff\xfe\x00",
            ):
                source.write_bytes(content)
                with self.subTest(content=content), self.assertRaises(ToolError):
                    parser.parse_chat_export(source, Path(tmp, "out"))

    def test_a_malformed_mapping_is_a_tool_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp, "export.json")
            bad_mappings: list[object] = [[], "x", {"a": 1}, None]
            for mapping in bad_mappings:
                source.write_text(json.dumps([{"mapping": mapping}]), encoding="utf-8")
                with self.subTest(mapping=mapping), self.assertRaises(ToolError):
                    parser.parse_chat_export(source, Path(tmp, "out"))
            self.assertFalse(Path(tmp, "out").exists())

    def test_malformed_conversation_fields_are_tool_errors(self) -> None:
        node = {"message": {"author": {"role": "user"}, "content": {"parts": ["hi"]}}}
        bad_chats: list[dict[str, object]] = [
            {"title": 5},
            {"title": ["x"]},
            {"create_time": "yesterday"},
            {"create_time": True},
            {"create_time": 1e30},
            {"mapping": {"a": {"message": "text"}}},
            {"mapping": {"a": {"message": {"content": {}, "author": 1}}}},
            {
                "mapping": {
                    "a": {"message": {"content": [], "author": {"role": "user"}}}
                }
            },
            {"mapping": {"a": {"message": {"content": {}, "author": {"role": 3}}}}},
            {
                "mapping": {
                    "a": {
                        "message": {
                            "content": {"parts": "hi"},
                            "author": {"role": "user"},
                        }
                    }
                }
            },
            {
                "mapping": {
                    "a": {
                        "message": {
                            "content": {"parts": [{"text": 1}]},
                            "author": {"role": "user"},
                        }
                    }
                }
            },
        ]
        # scalar and null parts would be dropped from the Markdown without a word
        for part in (1, None, ["x"]):
            message = {"content": {"parts": [part]}, "author": {"role": "user"}}
            bad_chats.append({"mapping": {"a": {"message": message}}})
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp, "export.json")
            for chat in bad_chats:
                source.write_text(json.dumps([chat]), encoding="utf-8")
                with self.subTest(chat=chat), self.assertRaises(ToolError):
                    parser.parse_chat_export(source, Path(tmp, "out"))
            self.assertFalse(Path(tmp, "out").exists())
            good = {"title": None, "create_time": None, "mapping": {"a": node}}
            source.write_text(json.dumps([good]), encoding="utf-8")
            parser.parse_chat_export(source, Path(tmp, "out"))
            self.assertTrue(list(Path(tmp, "out").rglob("untitled.md")))

    def test_a_truncated_export_is_a_tool_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp, "export.json")
            source.write_text('[{"title": ', encoding="utf-8")
            with self.assertRaises(ToolError) as ctx:
                parser.parse_chat_export(source, Path(tmp, "out"))
        self.assertIn("export.json", str(ctx.exception))

    def test_accepts_the_conversations_wrapper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source, out = Path(tmp, "c.json"), Path(tmp, "out")
            source.write_text(
                json.dumps({"conversations": [{"title": "t", "mapping": {}}]}),
                encoding="utf-8",
            )
            parser.parse_chat_export(source, out)
            self.assertEqual(len(list(out.rglob("*.md"))), 1)


if __name__ == "__main__":
    unittest.main()
