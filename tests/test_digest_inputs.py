import json
import unittest
from datetime import datetime

from agent.digest import (
    MAX_PROMPT_CHARS,
    _build_prompts,
    _parse_selection,
    _shortlist_candidates,
)
from agent.feeds import (
    normalize_source_url,
    parse_feed,
    parse_feed_title,
)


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
