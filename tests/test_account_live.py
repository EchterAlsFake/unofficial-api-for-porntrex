"""Run against an existing account with PORNTREX_TEST_BRAVE=1."""

import os
from urllib.parse import urlsplit

import pytest
from base_api import BaseCore, DownloadConfigRAW, LoginFailed
from selectolax.lexbor import LexborHTMLParser

from porntrex_api import Album, Client, Image, Playlist, User, Video

pytestmark = pytest.mark.asyncio
SITE = "https://www.porntrex.com"


@pytest.fixture(scope="module")
def cookies():
    if os.getenv("PORNTREX_TEST_BRAVE") != "1":
        pytest.skip("Set PORNTREX_TEST_BRAVE=1 to use your signed-in PornTrex session.")
    import browser_cookie3

    return browser_cookie3.brave(domain_name="porntrex.com")


async def read(stream):
    async with stream:
        return [result.unwrap() async for result in stream]


async def page(core, url, jar=None):
    response = await core.session.get(url, cookies=jar, discard_cookies=True, allow_redirects=False)
    assert response.status_code == 200
    doc = LexborHTMLParser(response.content)
    if jar is not None:
        assert doc.css_first('a[href$="/logout/"]')
    return doc


async def test_live_library(cookies):
    async with BaseCore() as core:
        account = Client(core).get_account(cookies)
        await account.verify_session()
        for path, selector, method, model in (
            ("playlists", "#list_playlists_my_created_playlists_items .item > a", account.get_playlists, Playlist),
            ("favourites/albums", "#list_albums_my_favourite_albums_items .item > a", account.get_favorite_albums, Album),
            ("favourites/videos", "#list_videos_my_favourite_videos a.thumb", account.get_favorites, Video),
            ("subscriptions", "#list_members_subscriptions_my_subscriptions_items .friend > a",
             account.get_subscriptions, User),
            ("subscriptions", "#list_videos_videos_from_my_subscriptions a.thumb",
             account.get_subscription_videos, Video),
            ("subscriptions", "#list_albums_albums_from_my_subscriptions_items .item > a",
             account.get_subscription_albums, Album),
        ):
            doc = await page(core, f"{SITE}/my/{path}/", account.copy_session_cookies())
            expected = [node.attributes["href"] for node in doc.css(selector)]
            actual = await read(method())
            assert all(isinstance(item, model) for item in actual)
            assert [item.url for item in actual] == expected
            if not doc.css_first(selector.split()[0].removesuffix("_items") + " .pagination"):
                assert not await read(method(start_page=2))
        assert not core.session.cookies


async def test_live_subscription_pages(cookies):
    async with BaseCore() as core:
        account = Client(core).get_account(cookies)
        first = await read(account.get_subscription_videos())
        second = await read(account.get_subscription_videos(start_page=2))
        both = await read(account.get_subscription_videos(pages=2))
        assert [v.url for v in both] == [v.url for v in first + second]
        if second:
            assert [v.url for v in first] != [v.url for v in second]


async def test_live_session_lifecycle(cookies):
    async with BaseCore() as core:
        client = Client(core)
        account = client.get_account(cookies)
        saved = {c.name: c.value for c in account.copy_session_cookies()}
        account.clear_session()
        with pytest.raises(LoginFailed):
            await account.verify_session()
        await client.get_account(saved).verify_session()
        assert not core.session.cookies


async def test_guest_cannot_open_library():
    async with BaseCore() as core:
        account = Client(core).get_account({"confirmed": "1"})
        with pytest.raises(LoginFailed):
            await account.verify_session()


async def test_live_member_uploads(cookies):
    async with BaseCore() as core:
        client = Client(core)
        account = client.get_account(cookies)
        members = await read(account.get_subscriptions(pages="all"))
        for member in members:
            user = await client.get_user(member.url)
            assert user.name == member.name
            first = await page(core, user.url + "videos/")
            expected = [a.attributes["href"] for a in first.css("#list_videos_uploaded_videos a.thumb")]
            videos = await read(member.videos())
            assert [v.url for v in videos] == expected
            if videos:
                video = videos[0]
                doc = await page(core, video.url)
                labels = [a.text(strip=True) for a in doc.css(".video-info .download li a")]
                if len(labels) == 1 and "480p" in labels[0]:
                    await video.load_sources("html")
                    assert video.video_qualities == ["480"]
                    response = await core.request(video.direct_download_urls[0], headers={"Range": "bytes=0-1023"})
                    assert response.content[4:8] == b"ftyp"
            if first.css_first("#list_videos_uploaded_videos .pagination .next a"):
                second = await page(core, user.url + "videos/2/")
                expected = [a.attributes["href"] for a in second.css("#list_videos_uploaded_videos a.thumb")]
                assert [v.url for v in await read(user.videos(start_page=2))] == expected


async def test_live_playlists_and_video_metadata(cookies):
    async with BaseCore() as core:
        account = Client(core).get_account(cookies)
        playlists = await read(account.get_playlists())
        for playlist in playlists[:1]:
            doc = await page(core, playlist.url, account.copy_session_cookies())
            expected = [a.attributes["href"] for a in doc.css("#playlist_view_playlist_view_dev_items a.thumb")]
            videos = await read(playlist.videos())
            assert [v.url for v in videos] == expected
        favorites = await read(account.get_favorite_videos())
        if favorites:
            video = favorites[0]
            await video.load_sources("html")
            assert video.title and video.video_qualities and video.direct_download_urls
            assert video.video_id == urlsplit(video.url).path.split("/")[2]


async def test_live_album_images(cookies, tmp_path):
    async with BaseCore() as core:
        client = Client(core)
        account = client.get_account(cookies)
        albums = await read(account.get_favorite_albums())
        if not albums:
            pytest.skip("Favorite an album with a public photo to exercise image downloads.")
        album = albums[0]
        doc = await page(core, album.url, account.copy_session_cookies())
        expected = [urlsplit(a.attributes["href"]).path.rstrip("/").split("/")[-1]
                    for a in doc.css(".album-holder a[rel=images]")]
        photos = await read(album.images(pages="all"))
        assert all(isinstance(photo, Image) for photo in photos)
        assert [f"{photo.image_id}.jpg" for photo in photos] == expected
        assert photos and len(photos) == album.image_count
        image = await client.get_image(photos[0].url)
        await image.load_sources("dimensions")
        assert image.width and image.height
        out = tmp_path / "image.jpg"
        assert await image.download(DownloadConfigRAW(quality="best", path=out, no_title=True, callback=lambda *_: None))
        with out.open("rb") as file:
            assert file.read(3) == b"\xff\xd8\xff"
            file.seek(-2, 2)
            assert file.read() == b"\xff\xd9"
