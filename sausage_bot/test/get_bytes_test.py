#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Tests for `net_io.get_bytes()`: the binary counterpart of `get_link()`,
used to download gifs/videos for quotes.
"""

from unittest import mock

from sausage_bot.util import net_io

URL = "https://media.discordapp.net/attachments/1/2/a.mp4"
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 20


class _FakeContent:
    def __init__(self, data):
        self._data = data

    async def iter_chunked(self, size):
        for i in range(0, len(self._data), size):
            yield self._data[i : i + size]


class _FakeResponse:
    def __init__(self, data=MP4, status=200, content_type="video/mp4", length="data"):
        self.status = status
        self.headers = {"Content-Type": content_type}
        # `length="data"`: a server that tells the truth about the size
        self.content_length = len(data) if length == "data" else length
        self.content = _FakeContent(data)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


class _FakeSession:
    def __init__(self, response):
        self._response = response
        self.headers_seen = []

    def get(self, url, headers=None):
        self.headers_seen.append(headers)
        return self._response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


def _serve(response):
    session = _FakeSession(response)
    patch = mock.patch.object(net_io.aiohttp, "ClientSession", lambda **kw: session)
    return session, patch


async def test_returns_the_downloaded_bytes_unchanged():
    session, patch = _serve(_FakeResponse(MP4))
    with patch:
        result = await net_io.get_bytes(URL)
    assert result == MP4


async def test_sends_a_user_agent():
    session, patch = _serve(_FakeResponse(MP4))
    with patch, mock.patch.object(net_io, "get_random_user_agent", lambda: "ua/1.0"):
        await net_io.get_bytes(URL)
    assert session.headers_seen == [{"user-agent": "ua/1.0"}]


async def test_status_out_gives_status_content_and_content_type():
    _, patch = _serve(_FakeResponse(MP4))
    with patch:
        result = await net_io.get_bytes(URL, status_out=True)
    assert result == {"status": 200, "content": MP4, "content_type": "video/mp4"}


async def test_content_type_parameters_are_stripped():
    _, patch = _serve(_FakeResponse(MP4, content_type="Video/MP4; codecs=avc1"))
    with patch:
        result = await net_io.get_bytes(URL, status_out=True)
    assert result["content_type"] == "video/mp4"


async def test_an_error_status_returns_none_with_the_status():
    _, patch = _serve(_FakeResponse(b"nope", status=404))
    with patch:
        result = await net_io.get_bytes(URL, status_out=True)
    assert result == {"status": 404, "content": None, "content_type": "video/mp4"}


async def test_a_file_larger_than_max_bytes_by_content_length_returns_none():
    _, patch = _serve(_FakeResponse(b"x" * 100))
    with patch:
        result = await net_io.get_bytes(URL, max_bytes=50)
    assert result is None


async def test_a_file_that_lies_about_its_size_is_still_stopped():
    # No Content-Length header: the limit has to hold while reading
    _, patch = _serve(_FakeResponse(b"x" * 100, length=None))
    with patch:
        result = await net_io.get_bytes(URL, max_bytes=50)
    assert result is None


async def test_a_file_exactly_at_max_bytes_is_allowed():
    _, patch = _serve(_FakeResponse(b"x" * 50))
    with patch:
        result = await net_io.get_bytes(URL, max_bytes=50)
    assert result == b"x" * 50


async def test_a_request_that_blows_up_returns_none():
    def _explode(**kw):
        raise OSError("no route to host")

    with mock.patch.object(net_io.aiohttp, "ClientSession", _explode):
        result = await net_io.get_bytes(URL, status_out=True)
    assert result == {"status": 0, "content": None, "content_type": ""}


async def test_an_unusable_url_returns_none_without_a_request():
    with mock.patch.object(net_io.aiohttp, "ClientSession") as session:
        assert await net_io.get_bytes("") is None
        assert await net_io.get_bytes(None) is None
    session.assert_not_called()
