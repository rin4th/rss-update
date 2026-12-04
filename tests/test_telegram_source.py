"""Tests for the Telegram channel preview parser."""

from __future__ import annotations

import unittest

from telegram_source import channel_username, parse_channel_html

HTML = """
<div class="tgme_channel_info">
  <div class="tgme_channel_info_header_title">Test Channel</div>
</div>
<div class="tgme_widget_message_wrap">
  <div class="tgme_widget_message" data-post="testchan/12">
    <div class="tgme_widget_message_bubble">
      <div class="tgme_widget_message_text js-message_text" dir="auto">
        &#10071;&#65039; <b>Big breach</b> at Acme<br/>More details in the
        <a href="https://example.com/report">report</a>.
      </div>
      <div class="tgme_widget_message_footer">
        <a class="tgme_widget_message_date" href="https://t.me/testchan/12">
          <time datetime="2026-12-02T18:23:00+00:00" class="time">18:23</time>
        </a>
      </div>
    </div>
  </div>
</div>
<div class="tgme_widget_message_wrap">
  <div class="tgme_widget_message" data-post="testchan/13">
    <div class="tgme_widget_message_bubble">
      <div class="tgme_widget_message_text js-message_text">
        CVE-2026-1234 - Django RCE<br/>Critical severity, patch available.
      </div>
      <div class="tgme_widget_message_footer">
        <a class="tgme_widget_message_date" href="https://t.me/testchan/13">
          <time datetime="2026-12-02T19:05:00+00:00" class="time">19:05</time>
        </a>
      </div>
    </div>
  </div>
</div>
"""


class UsernameTests(unittest.TestCase):
    def test_username_forms(self) -> None:
        for raw, expected in [
            ("@CyberMonitum", "CyberMonitum"),
            ("CyberMonitum", "CyberMonitum"),
            ("https://t.me/CyberMonitum", "CyberMonitum"),
            ("t.me/CyberMonitum", "CyberMonitum"),
            ("https://t.me/s/CyberMonitum", "CyberMonitum"),
            ("https://t.me/CyberMonitum?ref=1", "CyberMonitum"),
            ("  @breachdetect  ", "breachdetect"),
        ]:
            self.assertEqual(channel_username(raw), expected)


class ParserTests(unittest.TestCase):
    def test_title_and_posts(self) -> None:
        title, posts = parse_channel_html(HTML, "testchan")
        self.assertEqual(title, "Test Channel")
        self.assertEqual(len(posts), 2)

        first = posts[0]
        self.assertEqual(first.post_id, "testchan/12")
        self.assertEqual(first.link, "https://t.me/testchan/12")
        self.assertEqual(first.title, "Big breach at Acme")
        self.assertIn("More details", first.summary)
        self.assertEqual(first.published, "Dec 02, 2026")

        self.assertEqual(posts[1].title, "CVE-2026-1234 - Django RCE")

    def test_page_without_posts(self) -> None:
        html = (
            '<div class="tgme_channel_info">'
            '<div class="tgme_channel_info_header_title">Disabled</div></div>'
        )
        title, posts = parse_channel_html(html, "disabled")
        self.assertEqual(title, "Disabled")
        self.assertEqual(posts, [])

    def test_post_without_text_is_skipped(self) -> None:
        html = (
            '<div class="tgme_widget_message" data-post="c/1">'
            '<div class="tgme_widget_message_photo"></div></div>'
        )
        _, posts = parse_channel_html(html, "c")
        self.assertEqual(posts, [])

    def test_content_only_json_envelope_uses_content_as_title(self) -> None:
        from telegram_source import _split_title

        text = (
            '{\n"Source": "ransomware[.]live",\n'
            '"Content": "\U0001f4a5 Qilin has just published a new victim : Tebrax",\n'
            '"Detection Date": "03 Dec 2026",\n"Type": "ransomware"\n}'
        )
        title, summary = _split_title(text)

        self.assertEqual(title, "Qilin has just published a new victim : Tebrax")
        self.assertIn("Qilin has just published", summary)

    def test_junk_first_line_is_not_used_as_title(self) -> None:
        from telegram_source import _split_title

        self.assertNotEqual(_split_title("{\n\"a\": 1}")[0], "{")

    def test_json_envelope_post_uses_title_field(self) -> None:
        from telegram_source import _split_title

        text = (
            '{\n"Source": "CVE FEED",\n'
            '"Title": "CVE-2026-126924 - IBM AIX Incorrect Authorization",\n'
            '"Content": "CVE ID :CVE-2026-126924\\nPublished : 3 Dec 2026\\n'
            'Description : IBM AIX could allow an authenticated attacker…",\n'
            '"Detection Date": "03 Dec 2026",\n"Type": "Vulnerability"\n}'
        )
        title, summary = _split_title(text)

        self.assertEqual(title, "CVE-2026-126924 - IBM AIX Incorrect Authorization")
        self.assertTrue(summary.startswith("CVE ID :CVE-2026-126924"))
        self.assertNotIn('"Source"', summary)


if __name__ == "__main__":
    unittest.main()
