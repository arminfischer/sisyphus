from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
import json
import logging
import re
from urllib.parse import (
    parse_qsl,
    unquote,
    urlencode,
    urljoin,
    urlsplit,
    urlunsplit,
)
import xml.etree.ElementTree as ET

import httpx

from agent.config import settings
from agent.memory.db import FeedSource, get_session
from agent.tools.web_page import (
    _PinnedNetworkBackend,
    _PinnedTransport,
    _allowed_url,
    read_webpage,
)

log = logging.getLogger("sisyphus.feeds")

_MAX_RESPONSE_BYTES = 1_000_000
_MAX_REDIRECTS = 3
_MAX_ENTRIES = 100
_TRACKING_QUERY_KEYS = {"fbclid", "gclid", "ref", "source"}
PRIVATE_REDDIT_SOURCE_URL = "private://reddit-json"

INITIAL_SOURCES = (
    (
        "The Conversation",
        "https://theconversation.com/uk/home-page/articles.atom",
    ),
    ("TLDR Newsletter", "https://www.tldrnewsletter.com/rss"),
    ("Hunter Jerusalem", "http://hunterjerusalem.blogspot.com/atom.xml"),
    (
        "Inogic",
        "http://inogic.blogspot.com/feeds/posts/default",
    ),
    ("Microsoft Dynamics CRM", "http://blogs.msdn.com/b/crm/rss.aspx"),
    ("Nishant Rana", "http://nishantrana.wordpress.com/feed/"),
)


@dataclass(frozen=True)
class SourceSpec:
    name: str
    url: str
    kind: str


@dataclass(frozen=True)
class FeedEntry:
    external_id: str
    title: str
    summary: str
    url: str
    published_at: datetime | None


class FeedFetchError(ValueError):
    pass


class _HTMLText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"br", "div", "li", "p"}:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"div", "li", "p"}:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _plain_text(value: str) -> str:
    parser = _HTMLText()
    parser.feed(value)
    return re.sub(r"\s+", " ", "".join(parser.parts)).strip()


def _safe_http_url(value: str, base_url: str | None = None) -> str:
    value = urljoin(base_url, value.strip()) if base_url else value.strip()
    try:
        parsed = urlsplit(value)
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("URL has an invalid port.") from exc

    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Only absolute HTTP and HTTPS URLs are accepted.")
    if parsed.username or parsed.password:
        raise ValueError("URLs containing credentials are not accepted.")

    query = [
        (key, item)
        for key, item in parse_qsl(parsed.query, keep_blank_values=True)
        if key.lower() not in _TRACKING_QUERY_KEYS
        and not key.lower().startswith("utm_")
    ]
    return urlunsplit(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            parsed.path or "/",
            urlencode(query, doseq=True),
            "",
        )
    )


def canonical_item_url(value: str) -> str:
    return _safe_http_url(value)


def normalize_source_url(value: str) -> SourceSpec:
    candidate = value.strip()
    if not candidate:
        raise ValueError("Source URL cannot be empty.")

    parsed = urlsplit(candidate)
    hostname = parsed.hostname.lower() if parsed.hostname else ""
    if hostname == "feedly.com" or hostname.endswith(".feedly.com"):
        decoded_path = unquote(parsed.path)
        if "/content/" in decoded_path:
            candidate = decoded_path.split("/content/", 1)[1]
            if candidate.startswith("feed/"):
                candidate = candidate[len("feed/") :]

    candidate = _safe_http_url(candidate)
    parsed = urlsplit(candidate)
    host = parsed.hostname.lower() if parsed.hostname else ""

    if host == "reddit.com" or host.endswith(".reddit.com"):
        raise ValueError(
            "Reddit sources are no longer supported. Import an RSS or Atom feed instead."
        )

    host_label = host.removeprefix("www.")
    path_label = parsed.path.rstrip("/").rsplit("/", 1)[-1]
    name = path_label or host_label
    return SourceSpec(name[:256], candidate, "rss")


def ensure_initial_sources() -> None:
    with get_session() as session:
        if session.query(FeedSource.id).filter(FeedSource.kind != "reddit").first():
            return
        for name, url in INITIAL_SOURCES:
            spec = normalize_source_url(url)
            session.add(FeedSource(name=name, url=spec.url, kind=spec.kind))
        session.commit()


def ensure_private_reddit_source(*, restore_deleted: bool = False) -> int | None:
    if not settings.reddit_private_json_url.strip():
        return None

    with get_session() as session:
        source = (
            session.query(FeedSource)
            .filter(FeedSource.kind == "private_json")
            .first()
        )
        if source is not None:
            changed = False
            if restore_deleted and source.deleted_at is not None:
                source.deleted_at = None
                changed = True
            if restore_deleted and not source.enabled:
                source.enabled = True
                changed = True
            if changed:
                session.commit()
            return source.id

        source = FeedSource(
            name="Private Reddit JSON",
            url=PRIVATE_REDDIT_SOURCE_URL,
            kind="private_json",
        )
        session.add(source)
        session.commit()
        session.refresh(source)
        return source.id


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _child(element: ET.Element, *names: str) -> ET.Element | None:
    wanted = {name.lower() for name in names}
    return next(
        (item for item in list(element) if _local_name(item.tag) in wanted),
        None,
    )


def _element_text(element: ET.Element | None) -> str:
    if element is None:
        return ""
    return _plain_text("".join(element.itertext()))


def _entry_link(element: ET.Element, feed_url: str) -> str:
    for child in list(element):
        if _local_name(child.tag) != "link":
            continue
        href = child.attrib.get("href")
        rel = child.attrib.get("rel", "alternate").lower()
        value = href if href and rel == "alternate" else child.text
        if value and value.strip():
            return _safe_http_url(value, feed_url)

    identifier = _element_text(_child(element, "id"))
    if identifier.startswith(("http://", "https://")):
        return _safe_http_url(identifier, feed_url)
    raise ValueError("Feed item has no valid HTTP(S) link.")


def _parse_date(value: str) -> datetime | None:
    if not value:
        return None
    parsed: datetime
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).replace(tzinfo=None)


def parse_feed(document: bytes | str, feed_url: str) -> list[FeedEntry]:
    try:
        root = ET.fromstring(document)
    except ET.ParseError as exc:
        raise ValueError("Response is not valid RSS/Atom XML.") from exc

    root_name = _local_name(root.tag)
    if root_name in {"feed"}:
        entries = [item for item in list(root) if _local_name(item.tag) == "entry"]
    elif root_name in {"rss", "rdf"}:
        entries = [item for item in root.iter() if _local_name(item.tag) == "item"]
    else:
        raise ValueError("Response is not an RSS or Atom feed.")

    parsed_entries: list[FeedEntry] = []
    for element in entries[:_MAX_ENTRIES]:
        title = _element_text(_child(element, "title"))[:512]
        if not title:
            continue
        try:
            url = _entry_link(element, feed_url)
        except ValueError:
            continue

        external_id = (
            _element_text(_child(element, "guid", "id"))
            or url
        )[:1024]
        summary = _element_text(
            _child(element, "description", "summary", "content", "encoded")
        )[:2000]
        published_at = _parse_date(
            _element_text(
                _child(element, "pubDate", "published", "updated", "date")
            )
        )
        parsed_entries.append(
            FeedEntry(
                external_id=external_id,
                title=title,
                summary=summary,
                url=url,
                published_at=published_at,
            )
        )
    return parsed_entries


def parse_feed_title(document: bytes | str) -> str:
    try:
        root = ET.fromstring(document)
    except ET.ParseError as exc:
        raise ValueError("Response is not valid RSS/Atom XML.") from exc

    root_name = _local_name(root.tag)
    if root_name == "feed":
        title_element = _child(root, "title")
    elif root_name in {"rss", "rdf"}:
        channel = _child(root, "channel")
        title_element = _child(channel, "title") if channel is not None else None
    else:
        raise ValueError("Response is not an RSS or Atom feed.")

    title = _element_text(title_element)
    if not title:
        raise ValueError("Feed does not provide a title.")
    return title[:256]


def _fetch_document(
    feed_url: str,
    *,
    timeout_seconds: float = 20.0,
) -> tuple[str, str]:
    current_url = feed_url
    backend = _PinnedNetworkBackend()
    try:
        with httpx.Client(
            timeout=httpx.Timeout(
                timeout_seconds,
                connect=min(5.0, timeout_seconds),
            ),
            follow_redirects=False,
            trust_env=False,
            transport=_PinnedTransport(backend),
        ) as client:
            for redirect_count in range(_MAX_REDIRECTS + 1):
                allowed, reason = _allowed_url(current_url, backend)
                if not allowed:
                    raise FeedFetchError(reason)

                with client.stream(
                    "GET",
                    current_url,
                    headers={
                        "Accept": "application/atom+xml,application/rss+xml,"
                        "application/json,application/xml,text/xml;q=0.9,*/*;q=0.1",
                        "User-Agent": "SisyphusDigest/1.0 (RSS reader)",
                    },
                ) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location or redirect_count == _MAX_REDIRECTS:
                            raise FeedFetchError("Feed redirect limit reached.")
                        current_url = urljoin(current_url, location)
                        continue

                    response.raise_for_status()
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        remaining = _MAX_RESPONSE_BYTES - len(body)
                        if len(chunk) > remaining:
                            raise FeedFetchError(
                                f"Feed response exceeded {_MAX_RESPONSE_BYTES} bytes."
                            )
                        body.extend(chunk)
                    encoding = response.encoding or "utf-8"
                return (
                    bytes(body).decode(encoding, errors="replace"),
                    current_url,
                )
    except httpx.TimeoutException as exc:
        raise FeedFetchError("Feed request timed out.") from exc
    except httpx.HTTPStatusError as exc:
        raise FeedFetchError(f"Feed returned HTTP {exc.response.status_code}.") from exc
    except httpx.HTTPError as exc:
        host = urlsplit(feed_url).hostname or "unknown host"
        log.warning("Feed request failed for %s: %s", host, type(exc).__name__)
        raise FeedFetchError(f"Feed request failed: {type(exc).__name__}.") from exc

    raise FeedFetchError("Feed redirect limit reached.")


def fetch_feed(feed_url: str) -> list[FeedEntry]:
    document, final_url = _fetch_document(feed_url)
    return parse_feed(document, final_url)


def fetch_feed_title(feed_url: str) -> str:
    document, _final_url = _fetch_document(feed_url, timeout_seconds=5.0)
    return parse_feed_title(document)


def fetch_source(source_url: str, kind: str) -> list[FeedEntry]:
    if kind != "private_json":
        return fetch_feed(source_url)
    if not settings.reddit_private_json_url.strip():
        raise FeedFetchError("REDDIT_PRIVATE_JSON_URL is not configured.")
    document, _final_url = _fetch_document(settings.reddit_private_json_url.strip())
    return parse_private_reddit_listing(document)


def parse_private_reddit_listing(document: str) -> list[FeedEntry]:
    try:
        listing = json.loads(document)
    except json.JSONDecodeError as exc:
        raise FeedFetchError("Private Reddit feed returned invalid JSON.") from exc
    if not isinstance(listing, dict) or listing.get("kind") != "Listing":
        raise FeedFetchError("Private Reddit feed is not a Reddit Listing.")
    try:
        children = listing["data"]["children"]
    except (KeyError, TypeError) as exc:
        raise FeedFetchError("Private Reddit Listing has no children.") from exc
    if not isinstance(children, list):
        raise FeedFetchError("Private Reddit Listing children must be a list.")

    entries: list[FeedEntry] = []
    for child in children[:_MAX_ENTRIES]:
        if not isinstance(child, dict) or child.get("kind") != "t3":
            continue
        post = child.get("data")
        if not isinstance(post, dict):
            continue

        title = post.get("title")
        post_id = post.get("name") or post.get("id")
        if not isinstance(title, str) or not title.strip() or not isinstance(post_id, str):
            continue

        subreddit = post.get("subreddit_name_prefixed")
        if not isinstance(subreddit, str) or not subreddit:
            subreddit_name = post.get("subreddit")
            subreddit = f"r/{subreddit_name}" if isinstance(subreddit_name, str) else ""
        if not subreddit:
            continue

        permalink = post.get("permalink")
        post_url = ""
        if isinstance(permalink, str) and permalink.startswith("/r/"):
            post_url = _safe_http_url(f"https://www.reddit.com{permalink}")

        selftext = post.get("selftext")
        if isinstance(selftext, str) and selftext.strip():
            if not post_url:
                continue
            summary = selftext.strip()
            url = post_url
        else:
            external_url = post.get("url_overridden_by_dest") or post.get("url")
            if not isinstance(external_url, str) or not external_url:
                continue
            try:
                url = _safe_http_url(external_url)
            except ValueError:
                continue
            host = urlsplit(url).hostname or ""
            if host == "reddit.com" or host.endswith(".reddit.com"):
                continue
            page = read_webpage(url)
            if not page.startswith("Page content ("):
                log.info(
                    "Skipping Reddit post %s from %s because its linked page was unreadable.",
                    post_id,
                    subreddit,
                )
                continue
            summary = page.partition("\n\n")[2].strip()
            if not summary:
                continue

        try:
            published_at = datetime.fromtimestamp(
                float(post["created_utc"]),
                timezone.utc,
            ).replace(tzinfo=None)
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            published_at = None

        entries.append(
            FeedEntry(
                external_id=post_id,
                title=f"{subreddit}: {title}"[:512],
                summary=summary[:2000],
                url=url,
                published_at=published_at,
            )
        )
    return entries


