from __future__ import annotations

from base_api import paginated_stream, PageInfo, validate_pagination
from base_api.modules.pagination import linked_page, http_status_is
from urllib.parse import parse_qs

import re
import json5
import asyncio
import logging

from typing import AsyncGenerator, ClassVar
from dataclasses import dataclass, field
from functools import partial
from http.cookiejar import CookieJar
from pathlib import Path
from selectolax.lexbor import LexborHTMLParser
from base_api.modules.config import IteratorConfig, RuntimeConfig
from base_api import (
    BaseCore,
    BaseMedia,
    DownloadConfigRAW,
    ErrorAction,
    ErrorMode,
    Helper,
    MediaLoadError,
    MediaLoadErrors,
    RetryPolicy,
    ScrapeErrorContext,
    ScrapeResult,
    ScrapeStream,
    media_field,
    make_iterator_config,
    is_resource_gone,
    default_on_error,
    scrape_stream,
)
import argparse

from porntrex_api.modules import account as library, errors as provider_errors
from base_api import update_url_query
from urllib.parse import urlsplit, quote
from base_api import profile_base_url
from base_api.modules.provider import fetch_content, download_errors, prepare_download_config
from base_api.modules.logger import configure_app_logging, get_logger
from base_api.modules.static_functions import choose_quality_from_list, normalize_quality_value, str_to_bool

from porntrex_api.modules.errors import (NetworkError, NotFound, UnknownNetworkError, BotDetection, ProxyError,
                                         DownloadFailed)
from porntrex_api.modules.consts import (PATTERN_MP4, PATTERN_URL_KEY, PATTERN_RESOLUTION_IN_URL,
                                         PATTERN_RESOLUTION_TEXT, extractor_html)


logger = get_logger(__name__)

_contains_resource_gone = is_resource_gone
on_error = default_on_error



async def get_html_content(core: BaseCore, url: str, *, owner=None) -> str:
    return await fetch_content(core, url, logger=logger, owner=owner,
                               error_types=provider_errors)


@dataclass(kw_only=True, slots=True)
class Video(BaseMedia):
    url: str
    core: BaseCore
    title: str | None = media_field("html")
    video_id: str | None = media_field("html")
    categories: list[str] | None = media_field("html")
    tags: list[str] | None = media_field("html")
    license_code: str | None = media_field("html")
    lrc: str | None = media_field("html")
    rnd: str | None = media_field("html")
    author: str | None = media_field("html")
    publish_date: str | None = media_field("html")
    views: str | None = media_field("html")
    duration: str | None = media_field("html")
    description: str | None = media_field("html")
    subscribers_count: str | None = media_field("html")
    thumbnail: str | None = media_field("html")
    direct_download_urls: list[str] | None = media_field("html")
    video_qualities: list[str] | None = media_field("html")
    advertised_quality: str | None = None
    screenshots: list[str] | None = None

    loader_methods: ClassVar[dict[str, str]] = {"html": "_load_html"}

    async def _load_html(self) -> dict[str, object]:
        html_content = await get_html_content(core=self.core, url=self.url, owner=self)
        return await asyncio.to_thread(self._extract_data, html_content)

    def _extract_data(self, html_content: str) -> dict:
        parser = LexborHTMLParser(html_content)

        # Layout anchors: 'div.video-info' and 'div.block-video' are expected on all video pages
        if not parser.css_first("div.video-info") and not parser.css_first("div.block-video"):
            logger.warning(
                "Video container anchor ('div.video-info' / 'div.block-video') not found for %s; page layout may have changed.",
                self.url,
            )

        json_data: dict = {}
        m = re.search(r"var\s+flashvars\s*=\s*({.*?})\s*;", html_content, re.S)
        if m:
            try:
                json_data = json5.loads(m.group(1))
            except Exception as e:
                logger.warning("Failed to parse flashvars JSON for %s: %s", self.url, e, exc_info=True)
        else:
            logger.warning("flashvars script block not found for %s; layout may have changed.", self.url)

        # Title: flashvars -> HTML p.title-video
        title = json_data.get("video_title")
        if not title:
            title_node = parser.css_first("p.title-video")
            title = title_node.text(strip=True) if title_node else None
        if not title:
            logger.warning("Title not found for %s", self.url)

        # Video ID: flashvars -> HTML input[name="video_id"] -> URL regex
        video_id = json_data.get("video_id")
        if not video_id:
            vid_node = parser.css_first("input[name='video_id']")
            if vid_node:
                video_id = vid_node.attributes.get("value")
            elif m_id := re.search(r"/video/(\d+)", self.url):
                video_id = m_id.group(1)
        if not video_id:
            logger.warning("Video ID not found for %s", self.url)

        # Categories: flashvars -> HTML .js-categories
        if raw_cats := json_data.get("video_categories"):
            categories = [c.strip() for c in raw_cats.split(",") if c.strip()]
        else:
            categories = [
                a.text(strip=True)
                for a in parser.css("div.js-categories a.js-cat")
                if a.text(strip=True)
            ]
        if not categories:
            logger.warning("Categories not found for %s", self.url)

        # Tags: flashvars -> HTML tag links
        if raw_tags := json_data.get("video_tags"):
            tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
        else:
            tags = [
                a.text(strip=True)
                for a in parser.css("div.items-holder a[href*='/tags/']")
                if a.text(strip=True)
            ]
        if not tags:
            logger.warning("Tags not found for %s", self.url)

        license_code = json_data.get("license_code")
        lrc = json_data.get("lrc")
        rnd = json_data.get("rnd")

        # Author: div.username a -> div.username
        author_node = parser.css_first("div.username a") or parser.css_first("div.username")
        author = author_node.text(strip=True) if author_node else None
        if not author:
            logger.warning("Author not found for %s", self.url)

        # Metadata items (publish_date, views, duration): div.info-block div.item em
        ems = parser.css("div.info-block div.item em") or parser.css("div.video-info div.item em")
        publish_date = ems[0].text(strip=True) if len(ems) > 0 else None
        views = ems[1].text(strip=True) if len(ems) > 1 else None
        duration = ems[2].text(strip=True) if len(ems) > 2 else None
        if not ems:
            logger.warning("Metadata items (publish_date, views, duration) not found for %s", self.url)

        # Description: em.des-link -> div.videodesc
        desc_node = parser.css_first("em.des-link") or parser.css_first("div.videodesc .items-holder")
        description = desc_node.text(strip=True) if desc_node else None
        if not description:
            logger.warning("Description not found for %s", self.url)

        # Subscribers count: div.button-infow
        sub_node = parser.css_first("div.button-infow")
        subscribers_count = sub_node.text(strip=True) if sub_node else None
        if not subscribers_count:
            logger.warning("Subscribers count not found for %s", self.url)

        # Thumbnail: flashvars preview_url -> poster/player img
        image = json_data.get("preview_url")
        if not image:
            img_node = parser.css_first("div.fp-poster img") or parser.css_first("div.premium-player img")
            if img_node:
                image = img_node.attributes.get("src") or img_node.attributes.get("data-src")

        if image:
            thumbnail = f"https:{image}" if image.startswith("//") else image
        else:
            thumbnail = None
            logger.warning("Thumbnail not found for %s", self.url)

        # Single-stream players sometimes omit the quality in flashvars.
        # Use the page's sole download label for the public player file.
        if not json_data.get("video_url_text") and not any(key.startswith("video_alt_url") for key in json_data):
            labels = {match[1] for node in parser.css(".video-info .download li a")
                      if (match := PATTERN_RESOLUTION_TEXT.search(node.text(strip=True)))}
            if len(labels) == 1:
                json_data["video_url_text"] = f"{labels.pop()}p"
        pairs = self._collect_height_url_pairs(json_data)
        video_qualities = [str(h) for h, _ in pairs]
        direct_download_urls = [url for _, url in pairs]
        if not direct_download_urls:
            logger.warning("Direct download URLs not found for %s", self.url)

        return {
            "title": title,
            "video_id": video_id,
            "categories": categories,
            "tags": tags,
            "license_code": license_code,
            "lrc": lrc,
            "rnd": rnd,
            "author": author,
            "publish_date": publish_date,
            "views": views,
            "duration": duration,
            "description": description,
            "subscribers_count": subscribers_count,
            "thumbnail": thumbnail,
            "direct_download_urls": direct_download_urls,
            "video_qualities": video_qualities,
        }

    @staticmethod
    def _extract_height_for_key(key: str, url: str, json_data: dict) -> int | None:
        """
        Try to get the numeric height from "<key>_text" first, then from the URL pattern.
        """
        # 1) From "<key>_text" if present (e.g., "720p HD", "480p")
        label = json_data.get(f"{key}_text")
        if label:
            m = PATTERN_RESOLUTION_TEXT.search(str(label))
            if m:
                return int(m.group(1))

        # 2) From the URL itself if it ends with "..._720p.mp4"
        m = PATTERN_RESOLUTION_IN_URL.search(url)
        if m:
            return int(m.group(1))

        return None

    @classmethod
    def _collect_height_url_pairs(cls, json_data: dict) -> list[tuple[int, str]]:
        """
        Build (height, url) pairs from the JSON payload.
        Only keeps valid .mp4 URLs that have a resolvable height.
        Deduplicates by height (last one wins if duplicates found).
        """
        by_height: dict[int, str] = {}
        for k, v in json_data.items():
            if not isinstance(v, str):
                continue
            if not PATTERN_URL_KEY.match(k):
                continue
            if not PATTERN_MP4.search(v):
                continue

            h = cls._extract_height_for_key(k, v, json_data)
            if h is not None:
                by_height[h] = f"https:{v}" if v.startswith("//") else v

        # Sort by ascending height
        return sorted(by_height.items(), key=lambda kv: kv[0])

    @classmethod
    def get_video_qualities(cls, json_data: dict) -> list[str]:
        """
        :return: (list[str]) available qualities as e.g. ["480", "720", "1080", "2160"]
        """
        return [str(h) for h, _ in cls._collect_height_url_pairs(json_data)]

    @classmethod
    def get_direct_download_urls(cls, json_data: dict) -> list[str]:
        """
        :return: (list[str]) direct MP4 URLs aligned in ascending order of quality.
                 Ordering matches the sorted `video_qualities`.
        """
        return [url for _, url in cls._collect_height_url_pairs(json_data)]

    @download_errors(DownloadFailed)
    async def download(self, configuration: DownloadConfigRAW) -> bool:
        await self.load_fields("direct_download_urls", "video_qualities", "title")
        config = prepare_download_config(configuration, self.title)
        cdn_urls = self.direct_download_urls or []
        quals = self.video_qualities or []

        if not cdn_urls or not quals:
            logger.error("No download URLs or qualities available for %s", self.url)
            raise DownloadFailed(f"No download URLs available for {self.url}")

        qn = normalize_quality_value(config.quality)
        chosen_height = choose_quality_from_list(quals, qn)

        quality_url_map = {int(q): url for q, url in zip(quals, cdn_urls)}
        download_url = quality_url_map.get(chosen_height)
        if not download_url:
            logger.error("Chosen quality %s not found in available URLs for %s", chosen_height, self.url)
            raise DownloadFailed(f"Quality {chosen_height} not found for {self.url}")


        return await self.core.legacy_download(url=download_url, configuration=config)


@dataclass(kw_only=True, slots=True)
class ChannelModelHelper(BaseMedia):

    def __post_init__(self):
        profile_base_url(self.url, depth=2)

    url: str
    core: BaseCore
    name: str | None = media_field("html")
    information: dict | None = media_field("html")
    thumbnail: str | None = media_field("html")

    loader_methods: ClassVar[dict[str, str]] = {"html": "_load_html"}

    async def _load_html(self) -> dict[str, object]:
        html_content = await get_html_content(core=self.core, url=self.url, owner=self)
        return await asyncio.to_thread(self._extract_html, html_content)

    def _extract_html(self, html_content: str) -> dict:
        parser = LexborHTMLParser(html_content)

        # Layout anchors: 'div.profile-model' and 'div.sidebar' are expected on channel/model pages
        if not parser.css_first("div.profile-model") and not parser.css_first("div.sidebar"):
            logger.warning(
                "Channel/Model container anchor ('div.profile-model' / 'div.sidebar') not found for %s; page layout may have changed.",
                self.url,
            )

        # Name: div.name a -> div.name h1 -> h1
        name_node = parser.css_first("div.name a") or parser.css_first("div.name h1") or parser.css_first("h1")
        name = name_node.text(strip=True) if name_node else None
        if not name:
            logger.warning("Channel/Model name not found for %s", self.url)

        # Information: div.sidebar div.info -> div.info
        information = {}
        info_container = parser.css_first("div.sidebar div.info") or parser.css_first("div.info")
        if info_container:
            for p in info_container.css("p"):
                text = p.text().strip()
                if ":" not in text:
                    continue
                parts = text.split(":", 1)
                k = " ".join(parts[0].split())
                v = " ".join(parts[1].split()) if "\n" in parts[1] else parts[1].strip()
                if k and v:
                    information[k] = v
        else:
            logger.warning("Information container ('div.sidebar div.info') not found for %s", self.url)

        # Thumbnail: div.profile-model-info img -> div.profile-model img
        img_node = parser.css_first("div.profile-model-info img") or parser.css_first("div.profile-model img")
        image = (img_node.attributes.get("data-src") or img_node.attributes.get("src")) if img_node else None
        if image:
            thumbnail = f"https:{image}" if image.startswith("//") else image
        else:
            thumbnail = None
            logger.warning("Channel/Model thumbnail not found for %s", self.url)

        return {
            "name": name,
            "information": information,
            "thumbnail": thumbnail,
        }

    def videos(
        self,
        pages: int | str = 1,
        iterator_config: IteratorConfig | None = None,
        *,
        start_page: int = 1,
    ) -> AsyncGenerator[ScrapeResult[Video], None]:
        validate_pagination(pages, start_page)
        from urllib.parse import parse_qs

        url = self.resolved_url or self.url
        sort_by = parse_qs(urlsplit(url).query).get("sort_by", ["post_date"])[0]
        page_url = lambda page: update_url_query(
            url,
            mode="async",
            function="get_block",
            block_id="list_videos_common_videos_list_norm",
            sort_by=sort_by,
            **{"from": f"{page:02d}", "_": None},
        )
        return paginated_stream(
            core=self.core,
            constructor=Video,
            item_extractor=extractor_html,
            iterator_config=iterator_config,
            page_url=page_url,
            pages=pages,
            start_page=start_page,
            page_info=lambda content, page, rows: _pagination_info(
                content, page, rows, page_url=page_url
            ),
            verify_first=True,
            terminal_error=lambda error, page: page > 1 and http_status_is(error, 404),
        )


@dataclass(kw_only=True, slots=True)
class Model(ChannelModelHelper):
    pass


@dataclass(kw_only=True, slots=True)
class Channel(ChannelModelHelper):
    pass


def _video(*, core, **fields):
    return Video(core=library.media_core(core), **fields)


@dataclass(kw_only=True, slots=True)
class User(BaseMedia):
    """A PornTrex member. Only their uploaded videos belong in this feed."""

    name: str | None = media_field("html")
    loader_methods: ClassVar[dict[str, str]] = {"html": "_load_html"}

    async def _load_html(self):
        content = await self.core.fetch_text(self.url + "videos/")
        node = LexborHTMLParser(content).css_first(".user-name .value, .user-name")
        if not node:
            raise NotFound("PornTrex member profile missing.")
        return {"name": node.text(strip=True)}

    def videos(
        self, pages: int | str = 1, iterator_config: IteratorConfig | None = None, *, start_page: int = 1,
    ) -> ScrapeStream[Video]:
        return library.stream(self.core, self.url + "videos/", library.UPLOADS, _video, library.video_rows,
                              pages, iterator_config, start_page)


@dataclass(kw_only=True, slots=True)
class Playlist(BaseMedia):
    name: str | None = media_field("html")
    video_count: int | None = media_field("html")
    thumbnail: str | None = media_field("html")
    loader_methods: ClassVar[dict[str, str]] = {"html": "_load_html"}

    async def _load_html(self):
        content = await self.core.fetch_text(self.url)
        root = library.listing(content, library.PLAYLIST_ITEMS)
        title = LexborHTMLParser(content).css_first("h1, p.title-video")
        rows = list(library.video_rows(root))
        return {"name": title.text(strip=True) if title else None,
                "video_count": len(rows) if not root.css_first(".pagination") else None,
                "thumbnail": rows[0].get("thumbnail") if rows else None}

    def videos(
        self, pages: int | str = 1, iterator_config: IteratorConfig | None = None, *, start_page: int = 1,
    ) -> ScrapeStream[Video]:
        return library.stream(self.core, self.url, library.PLAYLIST_ITEMS, _video, library.video_rows,
                              pages, iterator_config, start_page)


@dataclass(kw_only=True, slots=True, repr=False)
class Image(BaseMedia):
    """A JPEG with a persistent album link and a temporary original-file URL."""

    image_id: str
    title: str
    thumbnail: str | None
    author: str | None
    download_url: str = field(repr=False)
    width: int = media_field("dimensions")
    height: int = media_field("dimensions")
    loader_methods: ClassVar[dict[str, str]] = {"dimensions": "_load_dimensions"}

    async def _load_dimensions(self):
        response = await self.core.request(self.download_url, headers={"Range": "bytes=0-65535"})
        return library.jpeg_dimensions(response.content)

    @download_errors(DownloadFailed)
    async def download(self, configuration: DownloadConfigRAW) -> bool:
        """Download the original JPEG. PornTrex offers a single original per photo."""
        config = prepare_download_config(configuration, self.title)
        if not config.no_title:
            config.path = str(Path(config.path).with_suffix(".jpg"))
        return await self.core.legacy_download(url=self.download_url, configuration=config)


@dataclass(kw_only=True, slots=True)
class Album(BaseMedia):
    name: str | None = media_field("html")
    image_count: int | None = media_field("html")
    thumbnail: str | None = media_field("html")
    author: str | None = media_field("html")
    loader_methods: ClassVar[dict[str, str]] = {"html": "_load_html"}

    async def _load_html(self):
        content = LexborHTMLParser(await self.core.fetch_text(self.url))
        rows = library.image_rows(content, self.url)
        return {"name": library.album_name(content), "image_count": len(rows),
                "thumbnail": rows[0]["thumbnail"] if rows else None,
                "author": rows[0]["author"] if rows else None}

    def images(
        self, pages: int | str = 1, iterator_config: IteratorConfig | None = None, *, start_page: int = 1,
    ) -> ScrapeStream[Image]:
        def image(*, core, **fields):
            return Image(core=library.media_core(core), **fields)

        return paginated_stream(
            core=self.core, constructor=image, item_extractor=partial(library.image_rows, album_url=self.url),
            page_url=lambda _page: self.url, page_info=lambda *_: PageInfo(terminal=True),
            pages=pages, start_page=start_page, verify_first=True,
            iterator_config=iterator_config or make_iterator_config(load_specific_sources=()),
        )


class Account:
    """Read the signed-in member's library without mutating the public session."""

    def __init__(self, core: BaseCore, cookies: library.SessionCookies):
        self._reader = library.AccountReader(core, cookies)

    async def verify_session(self) -> None:
        await self._reader.fetch_text(library.ORIGIN + "/my/playlists/")

    def copy_session_cookies(self) -> CookieJar:
        return self._reader.copy_cookies()

    def clear_session(self) -> None:
        self._reader.cookies.clear()

    def _list(self, path, block, model, extractor, pages, iterator_config, start_page):
        return library.stream(self._reader, library.ORIGIN + "/my/" + path, block, model, extractor,
                              pages, iterator_config, start_page)

    def get_favorites(
        self, pages: int | str = 1, iterator_config: IteratorConfig | None = None, *, start_page: int = 1,
    ) -> ScrapeStream[Video]:
        return self._list("favourites/videos/", library.FAVORITES, _video, library.video_rows,
                          pages, iterator_config, start_page)

    get_favorite_videos = get_favorites

    def get_playlists(
        self, pages: int | str = 1, iterator_config: IteratorConfig | None = None, *, start_page: int = 1,
    ) -> ScrapeStream[Playlist]:
        return self._list("playlists/", library.PLAYLISTS, Playlist,
                          partial(library.directory_rows, kind="playlists"), pages, iterator_config, start_page)

    def get_favorite_albums(
        self, pages: int | str = 1, iterator_config: IteratorConfig | None = None, *, start_page: int = 1,
    ) -> ScrapeStream[Album]:
        return self._list("favourites/albums/", library.ALBUMS, Album,
                          partial(library.directory_rows, kind="albums"), pages, iterator_config, start_page)

    def get_subscriptions(
        self, pages: int | str = 1, iterator_config: IteratorConfig | None = None, *, start_page: int = 1,
    ) -> ScrapeStream[User]:
        def user(*, core, **fields):
            return User(core=library.media_core(core), **fields)

        return self._list("subscriptions/", library.SUBSCRIPTIONS, user,
                          partial(library.directory_rows, kind="members"), pages, iterator_config, start_page)

    def get_subscription_videos(
        self, pages: int | str = 1, iterator_config: IteratorConfig | None = None, *, start_page: int = 1,
    ) -> ScrapeStream[Video]:
        return self._list("subscriptions/", library.FEED, _video, library.video_rows,
                          pages, iterator_config, start_page)

    def get_subscription_albums(
        self, pages: int | str = 1, iterator_config: IteratorConfig | None = None, *, start_page: int = 1,
    ) -> ScrapeStream[Album]:
        return self._list("subscriptions/", library.FEED_ALBUMS, Album,
                          partial(library.directory_rows, kind="albums"), pages, iterator_config, start_page)


class Client:
    def __init__(self, core: BaseCore | None = None):
        if core is None:
            core = BaseCore()
        self.core = core or BaseCore()
        self.core.initialize_session()
        self.account: Account | None = None

    def get_account(self, cookies: library.SessionCookies) -> Account:
        self.account = Account(self.core, cookies)
        return self.account

    async def get_user(self, url: str, load_html: bool = True) -> User:
        user = User(url=library.site_link(url, "members"), core=self.core)
        if load_html:
            await user.load_sources("html")
        return user

    async def get_playlist(self, url: str, load_html: bool = True) -> Playlist:
        playlist = Playlist(url=library.site_link(url, "playlists"), core=self.core)
        if load_html:
            await playlist.load_sources("html")
        return playlist

    async def get_album(self, url: str, load_html: bool = True) -> Album:
        album = Album(url=library.site_link(url, "albums"), core=self.core)
        if load_html:
            await album.load_sources("html")
        return album

    async def get_image(self, url: str) -> Image:
        """Resolve an Album.images() link using the current public album page."""
        album = library.site_link(url, "albums")
        match = re.fullmatch(r"image-([0-9]+)", urlsplit(url).fragment)
        if not match:
            raise ValueError("Use a PornTrex image link from Album.images().")
        content = await self.core.fetch_text(album)
        for row in library.image_rows(content, album):
            if row["image_id"] == match[1]:
                return Image(core=self.core, **row)
        raise NotFound("Image missing from this PornTrex album.")

    async def get_video(self, url: str, load_html: bool = True) -> Video:
        video = Video(url=url, core=self.core)
        if load_html:
            await video.load_sources("html")
        return video

    async def get_model(self, url: str, load_html: bool = True) -> Model:
        model = Model(url=url, core=self.core)
        if load_html:
            await model.load_sources("html")
        return model

    async def get_channel(self, url: str, load_html: bool = True) -> Channel:
        channel = Channel(url=url, core=self.core)
        if load_html:
            await channel.load_sources("html")
        return channel

    def search(
        self,
        query: str,
        pages: int | str = 1,
        iterator_config: IteratorConfig | None = None,
        *,
        start_page: int = 1,
    ) -> AsyncGenerator[ScrapeResult[Video], None]:
        validate_pagination(pages, start_page)
        base_url = f"https://www.porntrex.com/search/{quote(query, safe='')}/"
        page_url = lambda page: update_url_query(
            base_url,
            mode="async",
            function="get_block",
            block_id="list_videos_videos",
            q=query,
            category_ids="",
            sort_by="relevance",
            **{"from": f"{page:02d}"},
        )
        return paginated_stream(
            core=self.core,
            constructor=Video,
            item_extractor=extractor_html,
            iterator_config=iterator_config,
            page_url=page_url,
            pages=pages,
            start_page=start_page,
            page_info=lambda content, page, rows: _pagination_info(
                content, page, rows, page_url=page_url
            ),
            verify_first=True,
            terminal_error=lambda error, page: page > 1 and http_status_is(error, 404),
        )


def _pagination_info(content, page, rows, *, page_url):
    parser = LexborHTMLParser(content)
    block = parse_qs(urlsplit(page_url(page)).query)["block_id"][0]
    root = parser.css_first("#" + block)
    if root is None:
        raise ValueError("Expected KVS listing block missing")
    for node in root.css("[data-parameters]"):
        params = node.attributes.get("data-parameters", "")
        match = re.search(r"(?:^|;)from:(\d+)(?:;|$)", params)
        if match and int(match[1]) == page + 1:
            return PageInfo(terminal=False, next_url=page_url(page + 1))
    return PageInfo(terminal=True)


def create_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="PornTrex API Command Line Interface")
    parser.add_argument("--download", metavar="URL", type=str, help="URL to download from")
    parser.add_argument("--quality", metavar="best|half|worst", type=str, default="best", help="The video quality (best, half, worst)")
    parser.add_argument("--file", metavar="FILE", type=str, help="(Optional) Specify a file with URLs (separated with new lines)")
    parser.add_argument("--output", metavar="DIR", type=str, required=True, help="The output path (with filename or directory)")
    parser.add_argument("--no-title", metavar="True,False", type=str, nargs="?", const="True", default="False",
                        help="Whether to apply video title automatically to output path or not")
    return parser


async def run_main(args_list: list[str] | None = None):
    parser = create_parser()
    args = parser.parse_args(args_list)
    no_title = str_to_bool(args.no_title) if isinstance(args.no_title, str) else bool(args.no_title)
    config = DownloadConfigRAW(quality=args.quality, path=args.output, no_title=no_title)

    urls: list[str] = []
    if args.download:
        urls.append(args.download)
    if args.file:
        with open(args.file, "r") as f:
            urls.extend([line.strip() for line in f if line.strip()])

    if not urls:
        parser.print_help()
        return

    async with BaseCore(RuntimeConfig()) as core:
        client = Client(core=core)
        for url in urls:
            print(f"Fetching video information for: {url}")
            try:
                video = await client.get_video(url, load_html=True)
                title = getattr(video, "title", None) or url
                print(f"Starting download for: {title}")
                result = await video.download(configuration=config)
                if result is False or getattr(result, "status", None) == "failed":
                    raise DownloadFailed("Download did not complete")
                print(f"Download complete: {title}")
            except Exception as e:
                logger.exception("CLI failed while processing %s", url)
                print(f"Error downloading {url}: {e}")


def main():
    configure_app_logging(level=logging.INFO)
    try:
        asyncio.run(run_main())
    except KeyboardInterrupt:
        print("\nOperation cancelled by user.")


if __name__ == "__main__":
    main()

