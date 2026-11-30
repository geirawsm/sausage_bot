#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Tests for how quotes store images and klipy gifs as base64:
`get_imgs_to_db_format`, `convert_img_or_vids_to_b64`,
`convert_vid_to_b64` and `convert_b64_to_img_in_mem`.

Klipy serves its "gifs" as mp4 videos, so mp4 data must be stored as it
is (Pillow can't open it), and posted again with an `.mp4` file name.
"""

import base64
from io import BytesIO
from types import SimpleNamespace
from unittest import mock

import discord
from PIL import Image

from sausage_bot.cogs import quote
from sausage_bot.util import net_io

MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 20
KLIPY_PAGE = "https://klipy.com/gifs/beat-chest-bro"
PROXY_URL = "https://media.discordapp.net/external/abc/a.mp4"


def _image_bytes(fmt):
    buffer = BytesIO()
    Image.new("RGB", (2, 2), "red").save(buffer, fmt)
    return buffer.getvalue()


def _embed(url, video=None):
    data = {"url": url}
    if video:
        data["video"] = video
    return discord.Embed.from_dict(data)


def _msg(embeds=(), attachments=()):
    return SimpleNamespace(id=42, embeds=list(embeds), attachments=list(attachments))


# --- convert_vid_to_b64 / convert_img_or_vids_to_b64 -------------------


def test_an_mp4_is_stored_as_it_is():
    assert quote.convert_vid_to_b64(MP4) == base64.b64encode(MP4).decode()


def test_an_mp4_in_bytesio_is_stored_as_it_is():
    assert quote.convert_vid_to_b64(BytesIO(MP4)) == base64.b64encode(MP4).decode()


def test_data_that_is_not_an_mp4_is_not_stored_as_video():
    assert quote.convert_vid_to_b64(b"GIF89a-not-a-video") is None


def test_img_or_vid_converter_stores_an_mp4_without_pillow():
    assert quote.convert_img_or_vids_to_b64(MP4) == base64.b64encode(MP4).decode()


def test_img_or_vid_converter_stores_a_real_gif():
    gif = _image_bytes("GIF")
    assert quote.convert_img_or_vids_to_b64(gif) == base64.b64encode(gif).decode()


def test_img_or_vid_converter_rejects_data_that_is_neither_image_nor_video():
    assert quote.convert_img_or_vids_to_b64(b"<html>Just a moment...</html>") is None


# --- convert_b64_to_img_in_mem -----------------------------------------


def test_a_stored_mp4_is_posted_as_an_mp4_file():
    file_out = quote.convert_b64_to_img_in_mem(base64.b64encode(MP4).decode())
    assert file_out.filename == "image.mp4"


def test_a_stored_gif_is_posted_as_a_gif_file():
    gif_b64 = base64.b64encode(_image_bytes("GIF")).decode()
    assert quote.convert_b64_to_img_in_mem(gif_b64).filename == "image.gif"


def test_a_stored_png_is_posted_as_a_png_file():
    png_b64 = base64.b64encode(_image_bytes("PNG")).decode()
    assert quote.convert_b64_to_img_in_mem(png_b64).filename == "image.png"


def test_the_posted_file_can_still_be_read_after_the_function_returns():
    # The BytesIO used to be closed by a `with` block before discord.py
    # got to read it when sending the message
    file_out = quote.convert_b64_to_img_in_mem(base64.b64encode(MP4).decode())
    assert file_out.fp.read() == MP4


# --- get_imgs_to_db_format ----------------------------------------------


async def test_a_klipy_embed_is_downloaded_and_stored_as_base64_mp4():
    embed = _embed(KLIPY_PAGE, video={"url": "https://x/a.mp4", "proxy_url": PROXY_URL})
    get_bytes = mock.AsyncMock(return_value=MP4)
    with mock.patch.object(net_io, "get_bytes", get_bytes):
        rows = await quote.get_imgs_to_db_format(_msg(embeds=[embed]))
    assert rows == [("42", 1, base64.b64encode(MP4).decode())]
    # The proxied copy is preferred over the original url
    get_bytes.assert_awaited_once_with(PROXY_URL)


async def test_without_a_proxy_url_the_embeds_own_video_url_is_used():
    embed = _embed(KLIPY_PAGE, video={"url": "https://static.klipy.com/a.mp4"})
    get_bytes = mock.AsyncMock(return_value=MP4)
    with mock.patch.object(net_io, "get_bytes", get_bytes):
        await quote.get_imgs_to_db_format(_msg(embeds=[embed]))
    get_bytes.assert_awaited_once_with("https://static.klipy.com/a.mp4")


async def test_an_embed_from_another_site_is_ignored():
    embed = _embed("https://example.com/gifs/a", video={"url": "https://x/a.mp4"})
    get_bytes = mock.AsyncMock(return_value=MP4)
    with mock.patch.object(net_io, "get_bytes", get_bytes):
        rows = await quote.get_imgs_to_db_format(_msg(embeds=[embed]))
    assert rows == []
    get_bytes.assert_not_awaited()


async def test_a_lookalike_domain_is_not_treated_as_klipy():
    embed = _embed(
        "https://evil.example/klipy.com/gifs/a", video={"url": "https://x/a.mp4"}
    )
    get_bytes = mock.AsyncMock(return_value=MP4)
    with mock.patch.object(net_io, "get_bytes", get_bytes):
        rows = await quote.get_imgs_to_db_format(_msg(embeds=[embed]))
    assert rows == []
    get_bytes.assert_not_awaited()


async def test_a_failed_download_leaves_no_row_instead_of_a_none_row():
    embed = _embed(KLIPY_PAGE, video={"url": "https://x/a.mp4"})
    with mock.patch.object(net_io, "get_bytes", mock.AsyncMock(return_value=None)):
        rows = await quote.get_imgs_to_db_format(_msg(embeds=[embed]))
    assert rows == []


async def test_a_download_that_is_not_media_leaves_no_row():
    embed = _embed(KLIPY_PAGE, video={"url": "https://x/a.mp4"})
    html = b"<html>Just a moment...</html>"
    with mock.patch.object(net_io, "get_bytes", mock.AsyncMock(return_value=html)):
        rows = await quote.get_imgs_to_db_format(_msg(embeds=[embed]))
    assert rows == []


async def test_a_klipy_embed_without_any_media_is_skipped():
    get_bytes = mock.AsyncMock(return_value=MP4)
    with mock.patch.object(net_io, "get_bytes", get_bytes):
        rows = await quote.get_imgs_to_db_format(_msg(embeds=[_embed(KLIPY_PAGE)]))
    assert rows == []
    get_bytes.assert_not_awaited()


async def test_two_klipy_gifs_are_numbered_in_order():
    embeds = [
        _embed(KLIPY_PAGE, video={"url": "https://x/1.mp4"}),
        _embed(KLIPY_PAGE + "-2", video={"url": "https://x/2.mp4"}),
    ]
    with mock.patch.object(net_io, "get_bytes", mock.AsyncMock(return_value=MP4)):
        rows = await quote.get_imgs_to_db_format(_msg(embeds=embeds))
    assert [row[1] for row in rows] == [1, 2]
