"""Zero-quota YouTube channel watcher using public Atom RSS feeds."""

from __future__ import annotations

import json
import logging
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from urllib.parse import urljoin, urlparse

import httpx

from better_chapters.models import ChannelConfig, FeedEntry

logger = logging.getLogger(__name__)

RSS_URL_TEMPLATE = "https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
ATOM_NS = {"atom": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
_EXTERNAL_CHANNEL_ID_RE = re.compile(r'"(?:channelId|externalId)"\s*:\s*"(UC[\w-]{22})"')
_AUTHOR_NAME_RE = re.compile(r'"(?:author|ownerChannelName)"\s*:\s*"([^"]+)"')
_ALLOWED_YOUTUBE_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"})


def _validate_youtube_url(raw_url: str) -> str:
    """Validate that a user-supplied URL points strictly to an allowed YouTube host over HTTPS."""
    parsed = urlparse(raw_url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme for YouTube channel lookup: {parsed.scheme!r}")
    host = (parsed.hostname or "").lower()
    if host not in _ALLOWED_YOUTUBE_HOSTS:
        raise ValueError(f"Refusing non-YouTube host for channel lookup: {host!r}")
    if parsed.username or parsed.password or parsed.port not in (None, 80, 443):
        raise ValueError("Refusing YouTube URL with credentials or non-standard port.")
    # Always upgrade to HTTPS on allowed YouTube hosts
    return parsed._replace(scheme="https").geturl()


def _fetch_youtube_html_safe(url: str, *, headers: dict[str, str], timeout: float) -> str:
    """Fetch a YouTube page while validating every redirect hop stays on YouTube."""
    current = _validate_youtube_url(url)
    with httpx.Client(follow_redirects=False, timeout=timeout) as client:
        for _ in range(5):
            resp = client.get(current, headers=headers)
            if resp.is_redirect and "location" in resp.headers:
                current = _validate_youtube_url(urljoin(current, resp.headers["location"]))
                continue
            resp.raise_for_status()
            return resp.text
    raise ValueError(f"Too many redirects resolving YouTube URL: {url}")


def resolve_channel_public(handle_or_url: str, timeout: float = 15.0) -> tuple[str, str]:
    """Resolve a YouTube video URL, channel URL, or @handle to (channel_id, name) without an API key."""
    raw = handle_or_url.strip()
    if raw.startswith(("http://", "https://")):
        url = _validate_youtube_url(raw)
    elif raw.startswith("UC") and len(raw) == 24:
        url = f"https://www.youtube.com/channel/{raw}"
    else:
        handle = raw if raw.startswith("@") else f"@{raw}"
        url = f"https://www.youtube.com/{handle}"

    headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"}
    html = _fetch_youtube_html_safe(url, headers=headers, timeout=timeout)

    ch_match = _EXTERNAL_CHANNEL_ID_RE.search(html)
    if not ch_match:
        raise ValueError(f"Could not find UC... channel ID on page {url}")
    channel_id = ch_match.group(1)

    name_match = _AUTHOR_NAME_RE.search(html)
    if name_match:
        raw_name = name_match.group(1)
        try:
            name = str(json.loads(f'"{raw_name}"'))
        except json.JSONDecodeError:
            name = raw_name
    else:
        # Fallback to Atom feed title
        feed_resp = httpx.get(
            RSS_URL_TEMPLATE.format(channel_id=channel_id),
            headers={"User-Agent": "BetterChaptersBot/0.1"},
            timeout=timeout,
        )
        feed_resp.raise_for_status()
        root = ET.fromstring(feed_resp.text)
        title_el = root.find("atom:title", ATOM_NS)
        name = (title_el.text or channel_id).strip() if title_el is not None else channel_id

    return channel_id, name


def parse_feed_xml(xml_text: str, channel: ChannelConfig) -> list[FeedEntry]:
    """Parse YouTube's Atom XML feed into FeedEntry objects (newest first)."""
    root = ET.fromstring(xml_text)
    entries: list[FeedEntry] = []

    for entry_el in root.findall("atom:entry", ATOM_NS):
        video_id_el = entry_el.find("yt:videoId", ATOM_NS)
        title_el = entry_el.find("atom:title", ATOM_NS)
        published_el = entry_el.find("atom:published", ATOM_NS)
        link_el = entry_el.find("atom:link", ATOM_NS)

        if video_id_el is None or not video_id_el.text:
            continue

        video_id = video_id_el.text.strip()
        title = (title_el.text or "").strip() if title_el is not None else ""
        url = (
            link_el.attrib.get("href", f"https://www.youtube.com/watch?v={video_id}")
            if link_el is not None
            else f"https://www.youtube.com/watch?v={video_id}"
        )

        published_raw = (published_el.text or "").strip() if published_el is not None else ""
        if published_raw:
            published_at = datetime.fromisoformat(published_raw)
        else:
            published_at = datetime.now(UTC)

        entries.append(
            FeedEntry(
                video_id=video_id,
                channel_id=channel.channel_id,
                channel_name=channel.name,
                title=title,
                published_at=published_at,
                url=url,
            )
        )

    entries.sort(key=lambda e: e.published_at, reverse=True)
    return entries


def fetch_channel_feed(
    channel: ChannelConfig,
    http_client: httpx.Client | None = None,
    timeout: float = 15.0,
) -> list[FeedEntry]:
    """Fetch and parse a single YouTube channel's Atom RSS feed."""
    url = RSS_URL_TEMPLATE.format(channel_id=channel.channel_id)
    headers = {"User-Agent": "BetterChaptersBot/0.1 (+https://github.com)"}

    if http_client is not None:
        resp = http_client.get(url, headers=headers, timeout=timeout)
        resp.raise_for_status()
        return parse_feed_xml(resp.text, channel)

    with httpx.Client(follow_redirects=True, timeout=timeout) as client:
        resp = client.get(url, headers=headers)
        resp.raise_for_status()
        return parse_feed_xml(resp.text, channel)
