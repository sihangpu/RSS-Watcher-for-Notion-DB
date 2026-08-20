import http.client
import os
import unittest
import urllib.error
from unittest.mock import MagicMock, patch

import rss_watcher


def utf16_units(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


class NotionTextLimitTests(unittest.TestCase):
    def test_rich_text_truncates_by_utf16_units(self) -> None:
        value = "a" * 1996 + "\U0001f600" * 4

        parts = rss_watcher.rich_text(value)

        content = "".join(part["text"]["content"] for part in parts)
        self.assertEqual(content, "a" * 1996 + "\U0001f600" * 2)
        self.assertLessEqual(utf16_units(content), rss_watcher.NOTION_TEXT_LIMIT)

    def test_append_text_splits_without_losing_non_bmp_characters(self) -> None:
        value = "\U0001f600" * 1500
        parts: list[dict[str, object]] = []

        rss_watcher.append_text(parts, value)

        contents = [part["text"]["content"] for part in parts]
        self.assertEqual("".join(contents), value)
        self.assertTrue(all(utf16_units(content) <= rss_watcher.NOTION_TEXT_LIMIT for content in contents))

    def test_page_child_respects_notion_limit(self) -> None:
        item = rss_watcher.FeedItem(
            title="title",
            url="https://example.com/item",
            guid="item",
            published=None,
            summary="a" * 1996 + "\U0001f600" * 4,
            authors=[],
            categories=[],
        )

        child = rss_watcher.page_children(item)[0]
        contents = [part["text"]["content"] for part in child["paragraph"]["rich_text"]]
        self.assertTrue(all(utf16_units(content) <= rss_watcher.NOTION_TEXT_LIMIT for content in contents))


class NetworkRetryTests(unittest.TestCase):
    @staticmethod
    def response(body: bytes, content_type: str = "application/json") -> MagicMock:
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = body
        response.headers.get.return_value = content_type
        return response

    def test_safe_notion_request_retries_transient_failure(self) -> None:
        response = self.response(b'{"ok": true}')
        with patch.dict(
            os.environ,
            {"NOTION_REQUEST_RETRIES": "3", "NOTION_RETRY_DELAY_SECONDS": "0"},
        ), patch.object(
            rss_watcher.urllib.request,
            "urlopen",
            side_effect=[urllib.error.URLError("temporary"), response],
        ) as urlopen:
            result = rss_watcher.request_json("https://api.notion.com/v1/data_sources/id", "token")

        self.assertEqual(result, {"ok": True})
        self.assertEqual(urlopen.call_count, 2)

    def test_page_creation_does_not_retry_ambiguous_network_failure(self) -> None:
        with patch.dict(
            os.environ,
            {"NOTION_REQUEST_RETRIES": "3", "NOTION_RETRY_DELAY_SECONDS": "0"},
        ), patch.object(
            rss_watcher.urllib.request,
            "urlopen",
            side_effect=urllib.error.URLError("response lost"),
        ) as urlopen:
            with self.assertRaises(rss_watcher.TransientNotionAPIError):
                rss_watcher.request_json(
                    "https://api.notion.com/v1/pages",
                    "token",
                    "POST",
                    {"parent": {}},
                    retry_safe=False,
                )

        self.assertEqual(urlopen.call_count, 1)

    def test_rss_incomplete_read_is_retried(self) -> None:
        incomplete = self.response(b"", "application/rss+xml")
        incomplete.read.side_effect = http.client.IncompleteRead(b"", 10)
        complete = self.response(b"<rss></rss>", "application/rss+xml")
        with patch.dict(
            os.environ,
            {"RSS_FETCH_RETRIES": "3", "RSS_FETCH_RETRY_DELAY_SECONDS": "0"},
        ), patch.object(
            rss_watcher.urllib.request,
            "urlopen",
            side_effect=[incomplete, complete],
        ) as urlopen:
            result = rss_watcher.fetch_text("https://example.com/feed.xml")

        self.assertEqual(result, "<rss></rss>")
        self.assertEqual(urlopen.call_count, 2)


if __name__ == "__main__":
    unittest.main()
