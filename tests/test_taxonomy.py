"""Tests for the source category taxonomy and its exposure in /help."""

from __future__ import annotations

import unittest

from taxonomy import CATEGORIES, describe, help_lines, is_valid, normalize


class TaxonomyTests(unittest.TestCase):
    def test_normalize(self) -> None:
        self.assertEqual(normalize("  Threat-Intel "), "threat-intel")
        self.assertEqual(normalize(""), "")

    def test_is_valid(self) -> None:
        self.assertTrue(is_valid("news"))
        self.assertTrue(is_valid(""))
        self.assertFalse(is_valid("vuln"))
        self.assertFalse(is_valid("security"))

    def test_describe(self) -> None:
        self.assertIn("ransomware", describe("breach"))
        self.assertEqual(describe("unknown"), "")

    def test_help_lines_cover_every_category(self) -> None:
        lines = help_lines()
        self.assertEqual(len(lines), len(CATEGORIES))
        for line in lines:
            self.assertIn(" - ", line)

    def test_help_message_lists_categories(self) -> None:
        from telegram_bot import HELP_MESSAGE

        self.assertIn("Categories", HELP_MESSAGE)
        for name in CATEGORIES:
            self.assertIn(name, HELP_MESSAGE)


class CommandMenuTests(unittest.TestCase):
    def test_menu_lists_every_command(self) -> None:
        from telegram_bot import BOT_COMMANDS

        names = {command.command for command in BOT_COMMANDS}
        self.assertEqual(
            names,
            {
                "start",
                "help",
                "add_feed",
                "add_channel",
                "list_feeds",
                "remove_feed",
                "set_category",
                "set_prompt",
                "chatid",
                "set_digest_chat",
                "digest_now",
                "status",
            },
        )

    def test_every_menu_command_is_in_help(self) -> None:
        from telegram_bot import BOT_COMMANDS, HELP_MESSAGE

        for command in BOT_COMMANDS:
            self.assertIn(f"/{command.command}", HELP_MESSAGE)


if __name__ == "__main__":
    unittest.main()
