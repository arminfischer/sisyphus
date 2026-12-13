import json
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from agent.digest import (
    MAX_PROMPT_CHARS,
    _build_prompts,
    _parse_selection,
    _shortlist_candidates,
)
from agent.email_delivery import _format_email
from agent.feeds import (
    normalize_source_url,
    parse_feed,
    parse_feed_title,
    parse_private_reddit_listing,
)
from agent.memory.db import Digest


class SourceNormalizationTests(unittest.TestCase):
    def test_unwraps_feedly_subscription_url(self):
        source = normalize_source_url(
            "https://feedly.com/i/subscription/content/"
            "feed%2Fhttps%3A%2F%2Fexample.com%2Fupdates.atom"
        )
        self.assertEqual(source.url, "https://example.com/updates.atom")
        self.assertEqual(source.kind, "rss")

    def test_rejects_reddit_subreddit_url(self):
        with self.assertRaisesRegex(ValueError, "Reddit sources are no longer supported"):
            normalize_source_url("https://www.reddit.com/r/Munich/")

    def test_rejects_unsafe_source_schemes_and_credentials(self):
        for value in ("file:///etc/passwd", "https://user:pass@example.com/feed"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_source_url(value)


class FeedParsingTests(unittest.TestCase):
    def test_extracts_the_feed_title_for_source_import(self):
        xml = """<rss><channel>
          <title>The Real Feed Name</title>
          <item><title>A story</title></item>
        </channel></rss>"""
        self.assertEqual(parse_feed_title(xml), "The Real Feed Name")

    def test_extracts_atom_title_for_source_import(self):
        xml = """<feed xmlns="http://www.w3.org/2005/Atom">
          <title>The Atom Feed</title>
        </feed>"""
        self.assertEqual(parse_feed_title(xml), "The Atom Feed")

    def test_parses_atom_and_strips_embedded_html(self):
        xml = """<?xml version="1.0"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <id>https://example.com/story-1</id>
            <title>New finding</title>
            <link href="https://example.com/story-1" />
            <updated>2026-12-13T10:00:00Z</updated>
            <summary><![CDATA[<p>Useful <b>context</b> &amp; detail.</p>]]></summary>
          </entry>
        </feed>"""
        entry = parse_feed(xml, "https://example.com/feed.atom")[0]
        self.assertEqual(entry.title, "New finding")
        self.assertEqual(entry.summary, "Useful context & detail.")
        self.assertEqual(entry.published_at, datetime(2026, 12, 13, 10, 0))

    def test_parses_rss_and_removes_tracking_query(self):
        xml = """<rss><channel><item>
          <guid>story-2</guid>
          <title>Local update</title>
          <link>https://example.com/story-2?utm_source=feed</link>
          <description><![CDATA[An update with <em>details</em>.]]></description>
          <pubDate>Sun, 13 Dec 2026 10:00:00 +0000</pubDate>
        </item></channel></rss>"""
        entry = parse_feed(xml, "https://example.com/feed.xml")[0]
        self.assertEqual(entry.external_id, "story-2")
        self.assertEqual(entry.url, "https://example.com/story-2")
        self.assertEqual(entry.summary, "An update with details.")


class PrivateRedditListingTests(unittest.TestCase):
    def test_imports_posts_and_skips_comments(self):
        created = datetime(2026, 12, 13, 10, tzinfo=timezone.utc).timestamp()
        payload = {
            "kind": "Listing",
            "data": {
                "children": [
                    {
                        "kind": "t3",
                        "data": {
                            "name": "t3_post",
                            "title": "Readable post",
                            "subreddit_name_prefixed": "r/ClaudeAI",
                            "selftext": "Post body from the private JSON feed.",
                            "permalink": "/r/ClaudeAI/comments/post/readable/",
                            "created_utc": created,
                        },
                    },
                    {
                        "kind": "t1",
                        "data": {"id": "comment", "body": "Skip this comment."},
                    },
                ]
            },
        }
        entries = parse_private_reddit_listing(json.dumps(payload))
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].title, "r/ClaudeAI: Readable post")
        self.assertEqual(entries[0].summary, "Post body from the private JSON feed.")

    def test_imports_external_link_only_when_page_is_readable(self):
        payload = {
            "kind": "Listing",
            "data": {
                "children": [
                    {
                        "kind": "t3",
                        "data": {
                            "name": "t3_link",
                            "title": "External story",
                            "subreddit": "Munich",
                            "selftext": "",
                            "url": "https://example.com/story",
                            "permalink": "/r/Munich/comments/link/story/",
                        },
                    }
                ]
            },
        }
        with patch(
            "agent.feeds.read_webpage",
            return_value="Page content (text/html):\n\nReadable article content.",
        ):
            entries = parse_private_reddit_listing(json.dumps(payload))
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].url, "https://example.com/story")
        self.assertEqual(entries[0].summary, "Readable article content.")

        with patch(
            "agent.feeds.read_webpage",
            return_value="Page request failed with HTTP 403.",
        ):
            self.assertEqual(parse_private_reddit_listing(json.dumps(payload)), [])


class EmailFormattingTests(unittest.TestCase):
    def test_digest_email_contains_story_summary_and_reason(self):
        digest = Digest(
            title="Your daily brief",
            intro="One useful update today.",
            reading_minutes=4,
            created_at=datetime(2026, 12, 13, 8),
        )
        with patch("agent.email_delivery.settings.gmail_user", "sender@example.com"):
            message = _format_email(
                digest,
                [
                    {
                        "title": "A local project",
                        "sources": ["Munich"],
                        "summary": "A community project opened today.",
                        "reason": "It matches a source you follow.",
                        "url": "https://example.com/story",
                    }
                ],
                ["reader@example.com"],
            )
        body = message.get_content()
        self.assertIn("Subject: Sisyphus Daily Digest", str(message))
        self.assertIn("To: reader@example.com", str(message))
        self.assertIn("A community project opened today.", body)
        self.assertIn("It matches a source you follow.", body)
        self.assertIn("https://example.com/story", body)


class DigestSelectionTests(unittest.TestCase):
    def test_prompt_stays_inside_request_character_limit(self):
        timestamp = datetime(2026, 12, 13, 10)
        candidates = [
            {
                "item_id": item_id,
                "source_names": ["Daily source"],
                "source_kind": "rss",
                "title": "A story title " * 12,
                "excerpt": "A short source excerpt. " * 20,
                "published_at": timestamp,
                "fetched_at": timestamp,
            }
            for item_id in range(1, 61)
        ]
        system, user, sent = _build_prompts(
            candidates,
            " ".join(["preference"] * 100),
            {"liked": ["liked story"] * 12, "disliked": ["disliked story"] * 12},
        )
        self.assertLessEqual(len(system) + len(user), MAX_PROMPT_CHARS)
        self.assertEqual(len(sent), len(candidates))

    def test_shortlist_round_robins_sources_before_deferring(self):
        timestamp = datetime(2026, 12, 13, 10)
        candidates = [
            {
                "item_id": item_id,
                "source_id": source_id,
                "published_at": timestamp,
                "fetched_at": timestamp,
                "duplicates": [],
            }
            for item_id, source_id in [
                *((index, 1) for index in range(1, 65)),
                (65, 2),
            ]
        ]
        selected, deferred = _shortlist_candidates(candidates)
        self.assertEqual(len(selected), 60)
        self.assertEqual(
            [selected[0]["source_id"], selected[1]["source_id"]],
            [1, 2],
        )
        self.assertEqual(len(deferred), 5)

    def test_validates_one_decision_for_every_candidate(self):
        candidates = [{"item_id": 1}, {"item_id": 2}]
        response = {
            "intro": "A concise update.",
            "items": [
                {
                    "id": "1",
                    "summary": "A useful story.",
                    "reason": "It matches a source you follow.",
                    "importance": 4,
                }
            ],
            "not_selected": [{"id": "2", "reason": "low_relevance"}],
        }
        selected, skipped, intro = _parse_selection(
            json.dumps(response),
            candidates,
        )
        self.assertEqual(selected[0]["item_id"], 1)
        self.assertEqual(skipped, {2: "low_relevance"})
        self.assertEqual(intro, "A concise update.")

        response["not_selected"] = []
        with self.assertRaisesRegex(ValueError, "every supplied candidate"):
            _parse_selection(json.dumps(response), candidates)


if __name__ == "__main__":
    unittest.main()
