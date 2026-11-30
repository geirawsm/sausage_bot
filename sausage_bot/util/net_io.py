#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"net_io: Networking functions"

import discord
import re
import aiohttp
from urllib.parse import urlparse
from random import choice
import requests
from datetime import datetime
import json
from pprint import pformat
import spotipy
from spotipy.oauth2 import SpotifyClientCredentials, SpotifyOauthError
from requests.exceptions import ConnectionError
from bs4 import BeautifulSoup
from bs4 import element as bs4_element
from PIL import Image
from io import BytesIO
import httpx
from numpy import array as np_array
from hashlib import md5

from sausage_bot.util import config, envs, datetime_handling, db_helper
from sausage_bot.util import file_io, discord_commands
from sausage_bot.util.l10n import _t
from sausage_bot.util.args import args

logger = config.logger


try:
    _spotipy = spotipy.Spotify(
        auth_manager=SpotifyClientCredentials(
            client_id=config.SPOTIFY_ID, client_secret=config.SPOTIFY_SECRET
        ),
        requests_timeout=6,
    )
except (SpotifyOauthError, ConnectionError) as _error:
    _spotipy = None
    logger.error(f"Error when connecting to Spotify: {_error}")


def url_hostname_matches(url_in, domain):
    """
    Check whether the hostname in `url_in` is `domain` or a subdomain of it.

    Substring checks like `"youtube.com" in url` are fooled by urls where
    the domain shows up outside the hostname, like
    `https://evil.com/youtube.com` or `https://notyoutube.com.evil.net`.

    `url_in`:   The url to check
    `domain`:   The domain to check against
    """
    try:
        hostname = urlparse(url_in).hostname
    except ValueError, AttributeError:
        return False
    if not hostname:
        return False
    hostname = hostname.lower()
    domain = domain.lower()
    return hostname == domain or hostname.endswith(f".{domain}")


async def fetch_random_user_agent():
    # Check if API key is set
    if config.SCRAPEOPS_API_KEY is None:
        logger.error("SCRAPEOPS_API_KEY is not set")
        return
    file_io.ensure_file(envs.TEMP_DIR / "headers.json")
    # Get new headers if the file is older than 1 hour or does not exist
    if (
        file_io.file_age(envs.TEMP_DIR / "headers.json") > 60 * 60
        or file_io.file_exist(envs.TEMP_DIR / "headers.json") is False
    ):
        logger.debug("Headers file is older than an hour or does not exist")
        response = requests.get(envs.scrapeops_url.format(config.SCRAPEOPS_API_KEY))
        file_io.write_json(envs.TEMP_DIR / "headers.json", response.json())


def get_random_user_agent():
    """
    A scraped user-agent, or a built-in one when there are none.

    `SCRAPEOPS_API_KEY` is optional, and `fetch_random_user_agent()`
    writes nothing without it, so the headers file is regularly
    missing or empty. `file_io.read_json()` creates it as `{}` in
    that case, which used to raise `KeyError: 'result'` here and get
    reported as a url error by the caller's `except`.

    Falling back to `None` left aiohttp announcing itself as
    `Python/3.x aiohttp/x.y`, which Youtube throttles.
    """
    headers_file = envs.TEMP_DIR / "headers.json"
    scraped = file_io.read_json(headers_file) or {}
    results = scraped.get("result") or []
    if not results:
        logger.debug("No scraped user-agents available, using a built-in one")
        return choice(envs.DEFAULT_USER_AGENTS)
    return choice(results)["user-agent"]


async def get_link(url=None, mock_file=None, status_out=None):
    "Get contents of requests object from a `url`"

    if mock_file:
        logger.debug("Found mock file, returning it")
        return file_io.read_file(mock_file)
    content_out = None
    url_status = 0
    if type(url) is not str or url == "":
        logger.error(f"Input `{url}` is not a proper URL. Check spelling.")
        return None
    if re.search(r"^http(s)?\:", url):
        logger.debug("Found scheme in url")
    elif re.match(r"^((http\:\/\/|^https\:\/\/))?((www\.))?", url) is not None:
        logger.debug("Did not found scheme, adding")
        url = f"https://{url}"
    try:
        logger.debug(f"Trying `url`: {url}")
        session = aiohttp.ClientSession()
        # Get random user agent
        rand_user_agent = get_random_user_agent()
        logger.debug(f"Using user-agent: {rand_user_agent}")
        headers = {"user-agent": rand_user_agent}
        # async with session.get(url) as resp:
        async with session.get(url, headers=headers) as resp:
            url_status = resp.status
            logger.debug(f"Got status: {url_status}")
            content_out = await resp.text()
            logger.debug(f"Got content_out: {content_out[0:500]}...")
            if 399 < int(url_status) < 600:
                logger.error(f"Got error code {url_status}")
                file_io.ensure_folder(envs.TEMP_DIR / "HTTP_errors")
                file_io.write_file(
                    envs.LOG_DIR
                    / "HTTP_errors"
                    / "{}.log".format(
                        await datetime_handling.get_dt(
                            format="revdatetimefull", sep="-"
                        )
                    ),
                    str(content_out),
                )
        await session.close()
        if status_out:
            return {"status": url_status, "content": content_out}
        else:
            return content_out
    except Exception as e:
        logger.error(f"Error when getting `url` {url}: ({url_status}) {e}")
        # `status_out` callers index `req["status"]` straight away, so the
        # failure path has to keep the same shape as the success path.
        if status_out:
            return {"status": url_status, "content": None}
        # Nothing was fetched, so say so. This used to return `url_status`,
        # which is still 0 here - no response ever arrived - and callers
        # read that as a real HTTP status code.
        return None


async def get_bytes(url=None, max_bytes=None, status_out=None):
    """
    Download the raw content of `url` as `bytes`, for binary files like
    images, gifs and videos. `get_link()` is for text only.

    `max_bytes`:    Give up (return None) if the file is larger than this.
                    Defaults to `envs.MAX_DOWNLOAD_BYTES`.
    `status_out`:   Return `{"status": int, "content": bytes | None,
                    "content_type": str}` instead of just the bytes

    Returns None when the url is unusable, the request fails, the status
    is 4xx/5xx or the file is too large.
    """
    max_bytes = max_bytes or envs.MAX_DOWNLOAD_BYTES
    url_status = 0
    content_type = ""

    def _result(content):
        if status_out:
            return {
                "status": url_status,
                "content": content,
                "content_type": content_type,
            }
        return content

    if type(url) is not str or url == "":
        logger.error(f"Input `{url}` is not a proper URL. Check spelling.")
        return _result(None)
    if not re.search(r"^http(s)?\:", url):
        url = f"https://{url}"
    try:
        headers = {"user-agent": get_random_user_agent()}
        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, headers=headers) as resp:
                url_status = resp.status
                content_type = (
                    resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
                )
                logger.debug(f"Got status {url_status} ({content_type}) from `{url}`")
                if 399 < int(url_status) < 600:
                    logger.error(f"Got error code {url_status} for `{url}`")
                    return _result(None)
                if (resp.content_length or 0) > max_bytes:
                    logger.error(
                        f"`{url}` is too large ({resp.content_length} bytes, "
                        f"max {max_bytes})"
                    )
                    return _result(None)
                # Read in chunks so a missing/wrong Content-Length can't
                # make us hold an arbitrarily large file in memory
                data = bytearray()
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    data.extend(chunk)
                    if len(data) > max_bytes:
                        logger.error(f"`{url}` is larger than {max_bytes} bytes")
                        return _result(None)
        return _result(bytes(data))
    except Exception as e:
        logger.error(f"Error when downloading `{url}`: ({url_status}) {e}")
        return _result(None)


def enclosure_is_media(tag):
    "Check whether an `enclosure`/`media:content` tag points at audio or video"
    mime = str(tag.get("type") or "").lower()
    if mime.startswith(("audio/", "video/")):
        return True
    # Some aggregators serve a generic mime type, so fall back on the
    # file extension of the url
    url = str(tag.get("url") or "").lower().split("?")[0]
    return url.endswith(envs.PODCAST_MEDIA_EXTENSIONS)


def is_podcast_feed(soup):
    """
    Decide whether a parsed feed is a podcast feed.

    A feed counts as a podcast when most of its items are episodes, that
    is when they carry an audio or video enclosure. The iTunes namespace
    and channel level tags are supporting evidence, so feeds with badly
    labelled enclosures are still recognized, but they can never on
    their own turn a news feed into a podcast. That matters because
    ordinary news feeds regularly carry a single audio enclosure.

    Returns a tuple of `(is_podcast, ratio, signals)`.
    """
    items = soup.find_all("item") or soup.find_all("entry")
    if not items:
        return False, 0.0, []
    # How many of the items are actually episodes?
    with_media = 0
    for item in items:
        media = item.find_all("enclosure") + item.find_all("media:content")
        if any(enclosure_is_media(tag) for tag in media):
            with_media += 1
    ratio = with_media / len(items)
    # Look for podcast namespaces and channel level tags
    signals = []
    root = soup.find("rss") or soup.find("feed")
    if root:
        namespaces = [
            value for key, value in root.attrs.items() if key.startswith("xmlns")
        ]
        if envs.ITUNES_NAMESPACE in namespaces:
            signals.append("itunes-ns")
        if any("podcastindex.org/namespace" in value for value in namespaces):
            signals.append("podcast-ns")
    channel = soup.find("channel") or root
    if channel:
        for tag_name in envs.PODCAST_CHANNEL_TAGS:
            if channel.find(tag_name, recursive=False):
                signals.append(tag_name)
    podcast_status = ratio >= envs.PODCAST_RATIO_ALONE or (
        ratio >= envs.PODCAST_RATIO_WITH_SIGNALS and len(signals) > 0
    )
    logger.debug(
        "Podcast check: {} (ratio {:.2f} of {} items, signals: {})".format(
            podcast_status, ratio, len(items), ", ".join(signals) or "none"
        )
    )
    return podcast_status, ratio, signals


def get_channel_info(soup):
    """
    Get feed level title, description and image from a feed's `channel`,
    tolerating feeds that leave any of them out.

    Returns a tuple of `(feed_name, feed_description, feed_img)`.
    """
    channel = soup.find("channel") or soup.find("feed")
    if channel is None:
        return None, None, None

    def get_text(tag_name):
        tag = channel.find(tag_name, recursive=False)
        if tag is None or not tag.text:
            return None
        return tag.text.strip()

    feed_name = get_text("title")
    feed_description = (
        get_text("description") or get_text("itunes:summary") or get_text("subtitle")
    )
    feed_img = None
    itunes_img = channel.find("itunes:image", recursive=False)
    if itunes_img is not None and itunes_img.get("href"):
        feed_img = itunes_img["href"]
    else:
        # Fall back on the plain RSS `image` element
        img_tag = channel.find("image", recursive=False)
        if img_tag is not None:
            url_tag = img_tag.find("url")
            if url_tag is not None and url_tag.text:
                feed_img = url_tag.text.strip()
            elif img_tag.get("href"):
                feed_img = img_tag["href"]
    return feed_name, feed_description, feed_img


async def check_spotify_podcast(url, mock_file=None, guild=None):
    logger.debug("Checking podcast...")
    if mock_file:
        logger.debug("Found mock file, returning it")
        return file_io.read_file(mock_file)
    if _spotipy is None:
        _spotipy_error = "Spotipy has no credentials. Check README"
        logger.error(_spotipy_error)
        await discord_commands.log_to_bot_channel(guild, _spotipy_error)
        return None
    try:
        logger.debug(f"Looking up show ({url})...")
        _show = _spotipy.show(url)
        return _show["total_episodes"]
    except Exception as e:
        logger.error(f"ERROR: {e}")
        return False


# Per (guild_id, show_id) bookkeeping across ticks for
# `check_for_new_spotify_podcast_episodes`: when a show last checked out
# fine, and since when (if at all) it's been failing. Lets a degraded
# Spotify response be reported with real history instead of a bare
# repeat of the same per-podcast error on every tick. In-memory only -
# resets on restart, which is fine for a diagnostic aid.
_spotify_episode_check_state = {}
_spotify_episode_check_batch = 0


async def check_for_new_spotify_podcast_episodes(guild):
    """
    Create a dict of Spotify podcasts that have more available episodes
    than registered in the db
    """
    global _spotify_episode_check_batch
    logger.debug("Getting num of episodes...")
    if _spotipy is None:
        _spotipy_error = "Spotipy has no credentials. Check README"
        logger.error(_spotipy_error)
        await discord_commands.log_to_bot_channel(guild, _spotipy_error)
        return None
    spotify_feeds = await db_helper.get_output(
        template_info=envs.rss_db_schema,
        select=("uuid", "feed_name", "url", "channel", "num_episodes"),
        order_by=[("feed_name", "DESC")],
        where=[
            ("status_url", envs.FEEDS_URL_SUCCESS),
            ("status_channel", envs.CHANNEL_STATUS_SUCCESS),
            ("feed_type", "podcast"),
        ],
        like=("url", "spotify.com/show/"),
        guild_id=guild.id,
    )
    checklist = {}
    if len(spotify_feeds) == 0:
        return checklist
    for feed in spotify_feeds:
        pod_id = re.search(r".*/show/([a-zA-Z0-9]+).*", feed["url"]).group(1)
        checklist[pod_id] = {
            "name": feed["feed_name"],
            "num_episodes_old": feed["num_episodes"]
            if isinstance(feed["num_episodes"], int)
            else 0,
            "num_episodes_new": None,
            "uuid": feed["uuid"],
            "channel": feed["channel"],
        }
    _spotify_episode_check_batch += 1
    batch_no = _spotify_episode_check_batch
    try:
        show_ids = [feed for feed in checklist]
        _shows = _spotipy.shows(show_ids)["shows"]
        logger.debug(f"Got ({len(_shows)}) shows")
    except spotipy.SpotifyException as e:
        # The one case where we actually have HTTP-level detail: a
        # non-2xx response from Spotify's own API (rate limiting,
        # auth, etc).
        logger.error(
            f"Spotify API error on episode-check batch #{batch_no} "
            f"({len(checklist)} shows): {e} (http_status={e.http_status}, "
            f"reason={e.reason}, headers={dict(e.headers or {})})"
        )
        return False
    except Exception as e:
        logger.error(f"ERROR: {e}")
        return False
    now = await datetime_handling.get_dt(format="datetimefull")
    failed_shows = []
    for show in _shows:
        show_id = show["id"]
        checklist[show_id]["num_episodes_new"] = show["total_episodes"]
        _old_eps = checklist[show_id]["num_episodes_old"]
        logger.debug(f"Got `old_eps`: {_old_eps}")
        _new_eps = checklist[show_id]["num_episodes_new"]
        logger.debug(f"Got `new_eps`: {_new_eps}")
        state = _spotify_episode_check_state.setdefault(
            (guild.id, show_id), {"last_success": None, "failing_since": None}
        )
        if isinstance(_old_eps, int) and isinstance(_new_eps, int):
            if _new_eps > _old_eps:
                _old_eps = _new_eps
            else:
                checklist.pop(show_id)
            if state["failing_since"] is not None:
                logger.info(
                    f"`{checklist.get(show_id, {}).get('name', show.get('name'))}`: "
                    "episode-sjekk er OK igjen, etter å ha feilet "
                    f"sammenhengende siden {state['failing_since']} (forrige "
                    f"kjente suksess før det: {state['last_success'] or 'ukjent'})"
                )
                state["failing_since"] = None
            state["last_success"] = now
        else:
            if state["failing_since"] is None:
                state["failing_since"] = now
            failed_shows.append(
                {
                    "name": checklist[show_id]["name"],
                    "new_eps": _new_eps,
                    "last_success": state["last_success"] or "ukjent",
                }
            )
            # Don't let a show with an unusable episode count reach the
            # caller: it would be treated as having new episodes to post
            # and would overwrite `num_episodes` in the db with the bad
            # value. Skip it for this tick instead.
            checklist.pop(show_id)
    if failed_shows:
        _names = ", ".join(f"`{s['name']}`" for s in failed_shows)
        _msg = (
            f"Episode-sjekk batch #{batch_no} feilet for {len(failed_shows)} "
            f"av {len(_shows)} podcaster - Spotify svarte uten HTTP-feil, "
            f"men med et ugyldig episode-antall: {_names}"
        )
        logger.error(f"{_msg} - detaljer per podcast: {pformat(failed_shows)}")
        await discord_commands.log_to_bot_channel(guild, _msg)
    return checklist


async def check_other_podcast_episodes(guild):
    podcast_feeds = await db_helper.get_output(
        template_info=envs.rss_db_schema,
        select=("uuid", "feed_name", "url", "channel"),
        order_by=[("feed_name", "DESC")],
        where=[
            ("status_url", envs.FEEDS_URL_SUCCESS),
            ("status_channel", envs.CHANNEL_STATUS_SUCCESS),
            ("feed_type", "podcast"),
        ],
        not_like=("url", "spotify.com/show/"),
        guild_id=guild.id,
    )
    checklist = {}
    if len(podcast_feeds) == 0:
        return checklist
    for feed in podcast_feeds:
        checklist[feed["uuid"]] = {
            "name": feed["feed_name"],
            "uuid": feed["uuid"],
            "url": feed["url"],
            "channel": feed["channel"],
        }
    return checklist


async def get_spotify_podcast_links(feed_id=str, uuid=str, num_items=None, guild=None):
    """
    Returns a dict with filters_db, log_db and items.
    Items is a list of dicts with the following keys:
    feed_name, feed_description, feed_img, title, description, link, img, id,
    duration, type
    """
    if _spotipy is None:
        _spotipy_error = "Spotipy has no credentials. Check README"
        logger.info(_spotipy_error)
        await discord_commands.log_to_bot_channel(guild, _spotipy_error)
        return None
    logger.debug("Getting show info...")
    _show = _spotipy.show(feed_id)
    logger.debug("Getting DB filters")
    filters_db = await db_helper.get_output(
        template_info=envs.rss_db_filter_schema,
        select=("allow_or_deny", "filter"),
        where=[("uuid", uuid)],
        guild_id=guild.id,
    )
    logger.debug("Getting DB log")
    log_db = await db_helper.get_output(
        template_info=envs.rss_db_log_schema, where=[("uuid", uuid)], guild_id=guild.id
    )
    episodes = _show["episodes"]["items"] or []
    if isinstance(num_items, int) and num_items > 0:
        episodes = episodes[0:num_items]
    items_out = {"filters": filters_db, "items": [], "log": log_db}
    items_info = {
        "feed_name": _show["name"],
        "feed_description": _show["description"],
        "feed_img": _show["images"][0]["url"],
        "feed_uuid": uuid,
        "title": "",
        "description": "",
        "link": "",
        "hash": "",
        "img": "",
        "id": "",
        "duration": "",
        "type": "podcast",
    }
    logger.debug("Processing episodes")
    try:
        for ep in episodes:
            if ep is None:
                continue
            temp_info = items_info.copy()
            temp_info["title"] = ep["name"]
            temp_info["description"] = ep["description"]
            temp_info["link"] = ep["external_urls"]["spotify"]
            temp_info["hash"] = get_content_hash(
                temp_info["description"], temp_info["title"]
            )
            temp_info["img"] = ep["images"][0]["url"]
            temp_info["id"] = ep["id"]
            temp_info["duration"] = ep["duration_ms"] * 1000
            logger.debug(f"Populated `temp_info`:\n{pformat(temp_info)}")
            items_out["items"].append(temp_info)
        items_out = FilterLinks(items_out).filter_the_links()
        return items_out
    except TypeError as e:
        _msg = "Error processing episodes from {}: {}".format(
            items_info["feed_name"], e
        )
        logger.error(_msg)
        await discord_commands.log_to_bot_channel(guild, _msg)


async def get_other_podcast_links(req, url, uuid, num_items=None, guild=None):
    """
    Returns a dict with filters_db, log_db and items.
    Items is a list of dicts with the following keys:
    feed_name, feed_description, feed_img, title, description, link, img, id,
    duration, type
    """
    try:
        soup = BeautifulSoup(req, features="lxml")
        rss_status = False
        if (
            soup.find("feed")
            or soup.find("rss")
            or soup.find("link", attrs={"type": "application/rss+xml"})
        ):
            rss_status = True
        if rss_status is False:
            logger.error(f"No rss feed found in {url}")
            return None
        else:
            logger.debug(f"Found rss feed in {url}")
    except Exception as e:
        logger.error(f"Error when reading `soup` from {url}: {e}")
        return None
    logger.debug("Getting DB filters")
    filters_db = await db_helper.get_output(
        template_info=envs.rss_db_filter_schema,
        select=("allow_or_deny", "filter"),
        where=[("uuid", uuid)],
        guild_id=guild.id,
    )
    logger.debug("Getting DB log")
    log_db = await db_helper.get_output(
        template_info=envs.rss_db_log_schema,
        select=("url", "hash"),
        where=[("uuid", uuid)],
        guild_id=guild.id,
    )
    items_out = {"filters": filters_db, "items": [], "log": log_db}
    feed_name, feed_description, feed_img = get_channel_info(soup)
    items_info = {
        "feed_name": feed_name,
        "feed_description": feed_description,
        "feed_img": feed_img,
        "feed_uuid": uuid,
        "title": "",
        "description": "",
        "link": "",
        "hash": "",
        "img": "",
        "duration": "",
        "type": "podcast",
    }
    logger.debug("Processing episodes")
    # Gets podcast feed
    podcast_status, _ratio, _signals = is_podcast_feed(soup)
    if podcast_status:
        logger.debug("Found podcast feed")
        if isinstance(num_items, int) and num_items > 0:
            all_items = soup.find_all("item")[0:num_items]
        else:
            all_items = soup.find_all("item")
        try:
            for item in all_items:
                temp_info = items_info.copy()
                temp_info["title"] = (
                    item.find("title").text
                    if hasattr(item.find("title"), "text")
                    else item.find("title")
                )
                desc_in = (
                    str(item.find("description").text)
                    if hasattr(item.find("description"), "text")
                    else str(item.find("description"))
                )
                temp_info["description"] = clean_pod_description(desc_in)
                itunes_link = item.find("media:player")
                normal_link = item.find("link")
                if itunes_link:
                    temp_info["link"] = itunes_link["url"]
                if isinstance(normal_link, bs4_element.Tag) and "https://" in str(
                    normal_link.next
                ):
                    temp_info["link"] = str(normal_link.next)
                elif len(normal_link) > 0:
                    temp_info["link"] = (
                        normal_link.text
                        if hasattr(normal_link, "text")
                        else normal_link
                    )
                logger.debug("link is {}".format(temp_info["link"]))
                if temp_info["link"] is None or temp_info["link"] == "":
                    _msg = "No link found for item: {}".format(temp_info["title"])
                    logger.error(_msg)
                    await discord_commands.log_to_bot_channel(guild, _msg)
                    continue
                temp_info["hash"] = get_content_hash(
                    temp_info["description"], temp_info["title"]
                )
                try:
                    temp_info["img"] = item.find("itunes:image")["href"]
                except:
                    temp_info["img"] = feed_img
                items_out["items"].append(temp_info)
            items_out = FilterLinks(items_out).filter_the_links()
            return items_out
        except TypeError as e:
            _msg = "Error processing episodes from {}: {}".format(
                items_info["feed_name"], e
            )
            logger.error(_msg)
            await discord_commands.log_to_bot_channel(guild, _msg)
    else:
        _msg = "Found no podcast episodes in {} ({:.0f} % of items had audio)".format(
            url, _ratio * 100
        )
        logger.error(_msg)
        await discord_commands.log_to_bot_channel(guild, _msg)
    return None


class FilterLinks:
    """
    Filter incoming links based on active filters
    """

    def __init__(self, items) -> None:
        super().__init__()
        self.items = items

    @staticmethod
    def get_filter_priority():
        """
        Get the filter priority from env. Accepts `allow` or `deny`,
        defaulting to `allow`
        """
        priority = (
            str(config.env("FEED_FILTER_PRIORITY", default="allow")).strip().lower()
        )
        if priority not in ("allow", "deny"):
            logger.error(
                "`FEED_FILTER_PRIORITY` is `{}`, but has to be `allow` or "
                "`deny`. Using `deny`".format(priority)
            )
            priority = "deny"
        return priority

    @staticmethod
    def get_item_content(item):
        """
        Get the searchable content (title and description) of an item as
        a list of lowercase strings
        """
        content = []
        for key in ("title", "description"):
            value = item.get(key, None)
            if value is None or value == "":
                continue
            if not isinstance(value, str):
                logger.error(
                    "`{}` is not correct type: {} ({})".format(key, value, type(value))
                )
                continue
            content.append(value.lower())
        return content

    @staticmethod
    def get_matching_filters(content, filters_in):
        """
        Get the filters in `filters_in` that are found in `content`
        """
        hits = []
        for filter_in in filters_in:
            _filter = str(filter_in).strip().lower()
            if _filter == "":
                logger.error("Got an empty filter, skipping it")
                continue
            if any(_filter in text for text in content):
                hits.append(filter_in)
        return hits

    def post_based_on_filter(self, item, filters_in):
        """
        Decide if `item` should be posted or not, based on `filters_in` and
        the `FEED_FILTER_PRIORITY` setting in env.

        Priority `allow`: post everything - or only what matches an
        allow-filter, if any allow-filters are given - except what matches
        a deny-filter (deny wins on a double match).

        Priority `deny`: post nothing - or only deny what matches a
        deny-filter, if any deny-filters are given - except what matches
        an allow-filter (allow wins on a double match).
        """
        allow = []
        deny = []
        for filter_in in filters_in:
            allow_or_deny = str(filter_in["allow_or_deny"]).lower()
            if allow_or_deny == "allow":
                allow.append(filter_in["filter"])
            elif allow_or_deny == "deny":
                deny.append(filter_in["filter"])
            else:
                logger.error(
                    "Unknown `allow_or_deny` for filter `{}`: {}".format(
                        filter_in["filter"], filter_in["allow_or_deny"]
                    )
                )
        if len(allow) == 0 and len(deny) == 0:
            logger.debug("No usable filters, posting")
            return True
        priority = self.get_filter_priority()
        content = self.get_item_content(item)
        allow_hits = self.get_matching_filters(content, allow)
        deny_hits = self.get_matching_filters(content, deny)
        logger.debug(
            "Priority `{}`, allow {} (hits: {}), deny {} (hits: {})".format(
                priority, allow, allow_hits, deny, deny_hits
            )
        )
        if priority == "allow":
            if len(deny_hits) > 0:
                logger.info(
                    "{} - Found deny-filter(s) {} - not posting!".format(
                        item["title"], deny_hits
                    )
                )
                return False
            if len(allow) > 0 and len(allow_hits) == 0:
                logger.info("Found no allow-filter in item - not posting!")
                return False
            logger.info("Nothing is denying {} - posting".format(item["title"]))
            return True
        # priority == "deny"
        if len(allow_hits) > 0:
            logger.info(
                "Found allow-filter(s) {} - posting '{}'!".format(
                    allow_hits, item["title"]
                )
            )
            return True
        if len(deny) > 0 and len(deny_hits) == 0:
            logger.info("Found no deny-filter in '{}' - posting".format(item["title"]))
            return True
        logger.info("Nothing is allowing '{}' - not posting!".format(item["title"]))
        return False

    def filter_the_links(self):
        """
        Run every item through the active filters and return the items
        that should be posted
        """
        items_in = self.items["items"]
        filters_in = self.items["filters"]
        if len(items_in) == 0:
            logger.debug("Got no `items` to filter")
            return []
        logger.debug(
            "Got {} `items` (sample): {}".format(len(items_in), items_in[0]["title"])
        )
        if filters_in is None or len(filters_in) == 0:
            logger.debug("Found no active filters, posting all items")
            return list(items_in)
        logger.debug("Found active filters: {}".format(filters_in))
        links_out = []
        for item in items_in:
            logger.debug("Checking item: {}".format(item["title"]))
            if self.post_based_on_filter(item, filters_in):
                links_out.append(item)
        return links_out


async def make_event_start_stop(date, time=None):
    """
    Make datetime objects for the event based on the start date and time.
    The event will start 30 minutes prior to the match, and it will end 2
    hours and 30 minutes after

    `date`: The match date or a datetime-object
    `time`: The match start time (optional)
    """
    logger.debug(f"Got `date`: {date}")
    try:
        # Make the original startdate an object
        if time is None:
            start_dt = await datetime_handling.make_dt(date)
        else:
            start_dt = await datetime_handling.make_dt(f"{date} {time}")
        logger.debug(f"`start_dt` is {start_dt}")
    except Exception as e:
        logger.error(f"Got an error: {e}")
        return None
    try:
        start_date = await datetime_handling.get_dt("date", dt=start_dt)
        logger.debug(f"Making `start_date` {start_date}")
        start_time = await datetime_handling.get_dt("time", sep=":", dt=start_dt)
        logger.debug(f"Making `start_time` {start_time}")
        # Make a startdate for the event that starts 30 minutes before
        # the match
        start_event = datetime_handling.change_dt(start_dt, "remove", 30, "minutes")
        logger.debug(f"`start_event` is {start_event}")
        # Make an enddate for the event that should stop approximately
        # 30 minutes after the match is over
        end_dt = datetime_handling.change_dt(start_dt, "add", 2, "hours")
        logger.debug(f"`end_dt` is {end_dt}")
        # Make the epochs that the event will use
        event_start_epoch = await datetime_handling.get_dt(dt=start_event)
        event_end_epoch = await datetime_handling.get_dt(dt=end_dt)
        # Make a relative start object for the game
        start_epoch = await datetime_handling.get_dt(dt=start_dt)
        rel_start = discord.utils.format_dt(datetime.fromtimestamp(start_epoch), "R")
        # Make a relative start object for the event
        event_rel_start = discord.utils.format_dt(
            datetime.fromtimestamp(event_start_epoch), "R"
        )
        logger.debug("Returning event start stop info successfully")
        return {
            "start_date": start_date,
            "start_time": start_time,
            "start_dt": start_dt,
            "start_event": start_event,
            "event_start_epoch": event_start_epoch,
            "event_end_epoch": event_end_epoch,
            "rel_start": rel_start,
            "event_rel_start": event_rel_start,
            "end_dt": end_dt,
        }
    except Exception as e:
        logger.error("Error: {}".format(e))
        return None


async def parse(url: str = None, guild=None):
    """
    Parse `url` to get info about a football match
    Currently supports the following sites:
    - nifs.no
    - vglive.no
    - tv2.no/livesport

    Parameters
    ------------
    url: str
        The url to parse (default: None)

    Returns
    ------------
    dict with info about the match
    """
    if url is None:
        logger.error("Got None as url")
        return None
    PARSER = None
    if "nifs.no" in url:
        PARSER = "nifs"
    elif "vglive.vg.no" in url:
        PARSER = "vglive"
    elif "tv2.no/livesport" in url:
        PARSER = "tv2livesport"
    elif args.force_parser:
        PARSER = args.force_parser
    logger.debug(f"Got parser `{PARSER}`")
    if PARSER == "nifs":
        if "matchId=" not in url:
            # todo var msg
            logger.error("The NIFS url is not from a match page")
            return None
        try:
            parse = await parse_nifs(url)
            return parse
        except Exception as e:
            error_msg = f"Could not parse {url} - got the following error:\n{e}"
            logger.error(error_msg)
            return None
    elif PARSER == "vglive":
        if not re.fullmatch(
            r"http?s:\/\/vglive\.vg\.no\/.*/(rapport|info|tabell|statistikk)", url
        ):
            logger.error("The vglive url is not from a match page")
            return None
        try:
            parse = await parse_vglive(url, guild=guild)
            if parse is None:
                return None
            else:
                return parse
        except Exception as e:
            error_msg = f"Could not parse {url} - got the following error:\n{e}"
            logger.error(error_msg)
            return None
    elif PARSER == "tv2livesport":
        if "/kamper/" not in url:
            # todo var msg
            logger.error("The tv2 url is not from a match page")
            return None
        parse = await parse_tv2livesport(url)
        return parse
    else:
        logger.error("Linken er ikke kjent")
        return None


async def parse_nifs(url_in=None, mock_in=None):
    """
    Parse match ID from matchpage from nifs.no, then use that in an
    api call
    """
    base_url = "https://api.nifs.no/matches/{}"
    # Get info relevant for the event
    if url_in:
        _id = re.match(r".*matchId=(\d+)\b", url_in).group(1)
        match_json = await get_link(url_in=base_url.format(_id))
        match_json = json.loads(match_json)
    elif mock_in:
        match_json = await get_link(mock_file=mock_in)
    date_in = match_json["timestamp"]
    _date_obj = await datetime_handling.make_dt(date_in)
    dt_in = await make_event_start_stop(_date_obj)
    if dt_in is None:
        return None
    if "tvChannels" in match_json:
        tv = match_json["tvChannels"][0]["name"]
    else:
        tv = None
    return {
        "teams": {
            "home": match_json["homeTeam"]["name"],
            "away": match_json["awayTeam"]["name"],
        },
        "tournament": match_json["stage"]["fullName"],
        "tv": tv,
        "datetime": {
            "date": dt_in["start_date"],
            "time": dt_in["start_time"],
            "start_dt": dt_in["start_dt"],
            "start_event": dt_in["start_event"],
            "end_dt": dt_in["end_dt"],
            "event_start_epoch": dt_in["event_start_epoch"],
            "rel_start": dt_in["rel_start"],
            "event_rel_start": dt_in["event_rel_start"],
        },
        "stadium": match_json["stadium"]["name"],
    }


async def parse_vglive(url_in=None, mock_in=None, mock_in_tv=None, guild=None):
    """
    Parse match ID from matchpage from vglive.no, then use that in an
    api call
    """
    base_url = "https://vglive.vg.no/bff/vg/events/{}"
    tv_url = "https://vglive.vg.no/bff/vg/events/tv-channels?eventIds={}"

    # Get info relevant for the event
    if url_in:
        _id = re.match(r".*/(\d+)\/(rapport|info|tabell|statistikk)", url_in).group(1)
        _match_info = await get_link(base_url.format(_id))
        match_json = json.loads(_match_info)
    elif mock_in:
        match_json = await get_link(mock_file=mock_in)
        _id = match_json["event"]["id"]
    if isinstance(match_json, int):
        error_msg = "Link received HTTP status code {}".format(match_json)
        logger.error(error_msg)
        await discord_commands.log_to_bot_channel(
            guild,
            _t("common.error.http_status", code=match_json),
        )
        return None
    logger.debug(f"Got `match_json`:\n{pformat(match_json)}")
    if mock_in and mock_in_tv:
        tv_json = await get_link(mock_file=mock_in_tv)
    else:
        _tv_info = await get_link(tv_url.format(_id))
        tv_json = json.loads(_tv_info)
    logger.debug(f"Got `tv_json`:\n{pformat(tv_json)}")
    teams = match_json["event"]["participantIds"]
    logger.debug(
        "Fant kamp mellom {} og {}".format(
            match_json["participants"][str(teams[0])]["name"],
            match_json["participants"][str(teams[1])]["name"],
        )
    )
    if (
        "venue" in match_json["event"]["details"]
        and "name" in match_json["event"]["details"]["venue"]
    ):
        stadium = match_json["event"]["details"]["venue"]["name"]
    else:
        stadium = None
    logger.debug(f"Got `stadium`: {stadium}")
    logger.debug(
        "Channels ({}): {}".format(len(tv_json["tvChannels"]), tv_json["tvChannels"])
    )
    if len(tv_json["tvChannels"]) > 0:
        tv = tv_json["tvChannels"][_id][0]["name"]
    else:
        tv = None
    logger.debug(f"Got `tv`: {tv}")
    date_in = match_json["event"]["startDate"]
    _date_obj = await datetime_handling.make_dt(date_in)
    logger.debug(f"`_date_obj` is {_date_obj}")
    dt_in = await make_event_start_stop(_date_obj)
    if dt_in is None:
        logger.error("`dt_in` is None")
        return None
    return {
        "teams": {
            "home": match_json["participants"][str(teams[0])]["name"],
            "away": match_json["participants"][str(teams[1])]["name"],
        },
        "tournament": match_json["tournament"]["name"],
        "tv": tv,
        "datetime": {
            "date": dt_in["start_date"],
            "time": dt_in["start_time"],
            "start_dt": dt_in["start_dt"],
            "start_event": dt_in["start_event"],
            "end_dt": dt_in["end_dt"],
            "event_start_epoch": dt_in["event_start_epoch"],
            "rel_start": dt_in["rel_start"],
            "event_rel_start": dt_in["event_rel_start"],
        },
        "stadium": stadium,
    }


async def parse_tv2livesport(url_in=None, mock_in=None):
    """
    Parse match ID from matchpage from tv2.no/livesport, then use that
    in an API call
    """
    base_url = "https://livesport-api.alpha.tv2.no/v3/football/matches/{}/result"
    # Get info relevant for the event
    if url_in:
        _id = re.match(r".*tv2.no/livesport/.*/kamper/.*/([a-f0-9\-]+)", url_in).group(
            1
        )
        match_info = await get_link(base_url.format(_id))
        match_json = json.loads(match_info)
    elif mock_in:
        match_json = await get_link(mock_file=mock_in)
    home = match_json["teams"][0]["name"]
    away = match_json["teams"][1]["name"]
    if "venue" in match_json:
        stadium = match_json["venue"]["name"]
    else:
        stadium = None
    if "broadcast" in match_json:
        tv = match_json["broadcast"]["channelName"]
    else:
        tv = None
    date_in = match_json["startTime"]
    _date_obj = await datetime_handling.make_dt(date_in)
    dt_in = await make_event_start_stop(_date_obj)
    if dt_in is None:
        logger.error("Error with `dt_in`")
        return None
    return {
        "teams": {"home": home, "away": away},
        "tournament": match_json["competition"]["name"],
        "tv": tv,
        "datetime": {
            "date": dt_in["start_date"],
            "time": dt_in["start_time"],
            "start_dt": dt_in["start_dt"],
            "start_event": dt_in["start_event"],
            "end_dt": dt_in["end_dt"],
            "event_start_epoch": dt_in["event_start_epoch"],
            "rel_start": dt_in["rel_start"],
            "event_rel_start": dt_in["event_rel_start"],
        },
        "stadium": stadium,
    }


async def extract_color_from_image_url(image_url):
    async with httpx.AsyncClient() as client:
        response = await client.get(image_url)
    image = Image.open(BytesIO(response.content)).convert("RGB")
    image = image.resize((50, 50))  # Nedskalere for raskere prosessering

    pixels = np_array(image).reshape(-1, 3)
    avg_color = pixels.mean(axis=0).astype(int)

    return "{:02X}{:02X}{:02X}".format(*avg_color)


def clean_pod_description(desc_in):
    if ".]]>" in desc_in:
        desc_in = desc_in.split(".]]>")[0]
    desc_in = desc_in.replace("<p>", "\n")
    desc_in = re.sub(r"<(p|br)>", "\n", desc_in)
    desc_in = re.sub(r"<\/?\w+>|<\w+\s+.*?>", "", desc_in)
    if "hosted on acast. see" in desc_in.lower():
        desc_in = desc_in.split("Hosted on Acast")[0]
    if "nrss.deno" in desc_in.lower():
        desc_in = desc_in.replace("⬇️NRSS er avhengig av din Vipps-støtte⬇️", "")
        desc_in = re.sub(
            r"Takk for at du bruker NRSS.*Se mer på https://nrss.deno.dev/", "", desc_in
        )
    desc_in = desc_in.split("See omnystudio.com/listener for")[0]
    return desc_in.strip()


def clean_hash_text(text_in):
    "Strip markup, urls and stray whitespace from `text_in`"
    if text_in is None:
        return ""
    text_out = BeautifulSoup(str(text_in), features="html.parser").get_text(" ")
    text_out = re.sub(r"https?://\S+", " ", text_out)
    return re.sub(r"\s+", " ", text_out).strip()


def get_content_hash(description=None, title=None):
    """
    Hash the text that identifies a feed item across a link change.

    When a publisher fixes a typo in an url, the item comes back with a
    new link but the same text - so the text is what we can recognize it
    by, and it needs no web request to reproduce. Urls are stripped
    because the same typo usually sits inside the description too:

        "Les mer: https://x.no/artikel/1"  -> "Les mer:"
        "Les mer: https://x.no/artikkel/1" -> "Les mer:"

    Falls back to the title for feeds without descriptions.
    """
    text = clean_hash_text(description)
    if text == "":
        text = clean_hash_text(title)
    if text == "":
        return None
    return md5(text.encode("utf-8")).hexdigest()


async def get_page_hash(url, debug=False):
    "Get hash of page at `url`"
    req = await get_link(url)
    if req is None:
        logger.error("Could not get link")
        return None
    desc = None
    soup = BeautifulSoup(req, features="html.parser")
    if desc is None and url_hostname_matches(url, "open.spotify.com"):
        logger.debug(f"Trying spotify check on {url}")
        try:
            check_if_spotify = soup.find("meta", attrs={"content": "Spotify"})
            if check_if_spotify is not None:
                desc = soup.find("meta", attrs={"name": "description"})["content"]
                desc = re.search(
                    r".*Listen to this episode from .* on Spotify. (.*)", desc
                ).group(1)
                desc = re.sub(r"\b\.\b", "\n", desc)
        except TypeError:
            pass
    dt = await datetime_handling.get_dt(format="revdatetimefull", sep="-")
    if desc is None:
        logger.debug(f"Trying podcast check on {url}")
        if soup.find("enclosure"):
            desc = soup.find("description").text
    if desc is None:
        script_json = soup.find("script", attrs={"type": "application/json"})
        if script_json:
            info_json = json.loads(script_json.text)
            try:
                desc = info_json["props"]["pageProps"]["clip"]["Description"]
            except KeyError:
                desc = info_json["props"]["pageProps"]["episode"]["summary"]
            except TypeError:
                ep_info = soup.find("div", attrs={"class": "EpisodeWrapper"})
                desc = ep_info.find("p", attrs={"class": "e79qwfn0"}).text
    if desc is None:
        logger.debug(f"Trying common html on {url}")
        try:
            desc = soup.find("meta", attrs={"name": "description"})
            if desc is not None:
                desc = desc["content"]
            if desc is None:
                logger.info(
                    f"Error when trying to hash description in {url},"
                    "trying to find an article tag instead"
                )
                desc = soup.find("article").text
            if debug:
                file_io.write_file(envs.LOG_DIR / "HTTP_files" / f"{dt}.html", soup)
                return
            logger.debug(f"Got this description: {desc[0:200]}")
        except Exception as e:
            logger.error(f"Error when trying to hash RSS-desc {url}: {e}")
    if debug:
        file_io.write_file(envs.LOG_DIR / "HTTP_files" / f"{dt}.html", soup)
    if desc is None:
        hash = desc
        logger.debug(f"Using hash: {hash}")
    elif desc is not None:
        logger.debug(f"Got `desc`: {desc[0:200]}")
        hash = md5(str(desc).encode("utf-8")).hexdigest()
    logger.debug(f"Got `hash`: {hash}")
    return hash


if __name__ == "__main__":
    pass
