"""Read the signed-in PornTrex library and its independent listing blocks."""

from __future__ import annotations

import re
from collections.abc import Mapping
from copy import copy
from dataclasses import replace
from http.cookiejar import CookieJar
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from base_api import (
    BaseCore,
    LoginFailed,
    PageInfo,
    make_iterator_config,
    paginated_stream,
)
from base_api.modules.errors import HTTPStatusError
from base_api.modules.urls import FetchedText
from curl_cffi.requests import Cookies
from selectolax.lexbor import LexborHTMLParser

ORIGIN = "https://www.porntrex.com"
SessionCookies = CookieJar | Mapping[str, str]
SESSION_KEYS = {"PHPSESSID", "kt_member", "confirmed"}

PLAYLISTS = "list_playlists_my_created_playlists"
FAVORITES = "list_videos_my_favourite_videos"
ALBUMS = "list_albums_my_favourite_albums"
SUBSCRIPTIONS = "list_members_subscriptions_my_subscriptions"
FEED = "list_videos_videos_from_my_subscriptions"
FEED_ALBUMS = "list_albums_albums_from_my_subscriptions"
UPLOADS = "list_videos_uploaded_videos"
PLAYLIST_ITEMS = "playlist_view_playlist_view_dev"

_PATHS = {
    "members": r"/members/[0-9]+/(?:videos/)?",
    "playlists": r"/playlists/[0-9]+/[^/]+/",
    "albums": r"/albums/[0-9]+/[^/]+/",
    "video": r"/video/[0-9]+/[^/]+/",
}


def site_link(value: str, kind: str) -> str:
    parts = urlsplit(urljoin(ORIGIN + "/", value))
    path = parts.path.rstrip("/") + "/"
    if (parts.scheme not in ("https", "http") or parts.netloc.lower() not in {"www.porntrex.com", "porntrex.com"}
            or not re.fullmatch(_PATHS[kind], path)):
        raise ValueError(f"Expected a PornTrex {kind} link.")
    if kind == "members":
        path = path.removesuffix("videos/")
    return ORIGIN + (path.rstrip("/") if kind == "video" else path)


class AccountReader:
    """Attach the session to account requests only. Media uses the original core."""

    def __init__(self, core: BaseCore, cookies: SessionCookies):
        self.core = core
        self.configuration = core.configuration
        self.cookies = Cookies()
        if isinstance(cookies, CookieJar):
            for cookie in cookies:
                if (cookie.name in SESSION_KEYS and cookie.domain.lstrip(".").lower() in
                        {"porntrex.com", "www.porntrex.com"} and not cookie.is_expired()):
                    scoped = copy(cookie)
                    scoped.secure = True
                    self.cookies.jar.set_cookie(scoped)
        elif isinstance(cookies, Mapping):
            for name in SESSION_KEYS:
                if value := cookies.get(name):
                    self.cookies.set(name, value, domain="www.porntrex.com", secure=True)
        if not self.cookies:
            raise LoginFailed("Supply cookies from a signed-in PornTrex session.")

    def copy_cookies(self) -> CookieJar:
        jar = CookieJar()
        for cookie in self.cookies.jar:
            jar.set_cookie(copy(cookie))
        return jar

    async def fetch_text(self, url: str, *, method: str = "GET") -> str:
        parts = urlsplit(url)
        if (method != "GET" or not url.startswith(ORIGIN + "/")
                or not re.fullmatch(r"/my/(?:playlists|subscriptions|favourites/(?:videos|albums))/"
                                    r"|/(?:albums|playlists)/[0-9]+/[^/]+/", parts.path)):
            raise ValueError("Unexpected PornTrex account URL.")
        if not self.cookies:
            raise LoginFailed("The PornTrex session was cleared.")
        self.core.initialize_session()
        await self.core.enforce_delay()
        session = self.core.session
        assert session is not None
        response = await session.request("GET", url, cookies=self.cookies, discard_cookies=True, allow_redirects=False)
        if response.status_code in {401, 403} or 300 <= response.status_code < 400:
            raise LoginFailed("PornTrex rejected the session. Sign in again.")
        if response.status_code >= 400:
            raise HTTPStatusError("PornTrex could not load the account list.", response.status_code, url)
        if not parts.query:
            parser = LexborHTMLParser(response.content)
            if not parser.css_first('a[href="/logout/"], a[href="https://www.porntrex.com/logout/"]'):
                raise LoginFailed("PornTrex did not recognize the signed-in session.")
        return FetchedText(response.text, url=response.url)


def media_core(core):
    return core.core if isinstance(core, AccountReader) else core


def listing(content, block):
    root = LexborHTMLParser(content).css_first("#" + block)
    if root is None:
        raise ValueError(f"Missing PornTrex listing block {block}.")
    return root


def video_rows(root):
    for node in root.css(".video-item"):
        link = node.css_first("a.thumb[href]")
        if not link:
            continue
        url = site_link(link.attributes["href"], "video")
        image = link.css_first("img.cover")
        fields = {"url": url, "video_id": urlsplit(url).path.split("/")[2]}
        if image:
            if title := image.attributes.get("alt") or link.attributes.get("title"):
                fields["title"] = title.strip()
            if thumbnail := image.attributes.get("data-src") or image.attributes.get("src"):
                fields["thumbnail"] = urljoin(ORIGIN, thumbnail)
        for name, selector in (("duration", ".durations"), ("views", ".viewsthumb"),
                               ("publish_date", "ul.list-unstyled li")):
            if item := node.css_first(selector):
                fields[name] = item.text(strip=True)
        yield fields


def directory_rows(root, kind):
    for card in root.css(".item"):
        link = card.css_first("a[href]")
        title = card.css_first("p.title")
        if link is None or title is None:
            continue
        url = site_link(link.attributes["href"], kind)
        row = {"url": url, "name": title.text(strip=True)}
        if kind != "members":
            selector, key = ((".totalalbums", "image_count") if kind == "albums"
                             else (".totalplaylist", "video_count"))
            count = card.css_first(selector)
            total = re.sub(r"[^0-9]", "", count.text()) if count else ""
            row[key] = int(total) if total else None
            img = link.css_first("img")
            row["thumbnail"] = img.attributes.get("data-original") if img else None
        yield row


class _Pages:
    """Each dashboard block advertises its own page parameter and filters."""

    def __init__(self, core, url, block):
        self.core, self.url, self.block = core, url, block
        self.configuration = core.configuration
        self.params = {}

    def page_url(self, page):
        return self.url if page == 1 else f"{self.url}?page={page}"

    async def fetch_text(self, url, *, method):
        if url == self.url:
            return await self.core.fetch_text(url, method=method)
        page = int(parse_qs(urlsplit(url).query)["page"][0])
        if self.block == UPLOADS:
            return await self.core.fetch_text(f"{self.url}{page}/", method=method)
        if not self.params:
            raise ValueError("Missing PornTrex pagination parameters.")
        params = {key: f"{page:02d}" if key.startswith("from") else value for key, value in self.params.items()}
        query = urlencode(dict(params, mode="async", function="get_block", block_id=self.block))
        return await self.core.fetch_text(self.url + "?" + query, method=method)

    def page_info(self, content, page, rows):
        root = listing(content, self.block)
        pager = root.css_first(".pagination")
        if pager is None:
            return PageInfo(terminal=True)
        jump = pager.css_first("[data-go][data-max]")
        current = pager.css_first(".page-current")
        if not jump or not current:
            raise ValueError("Incomplete PornTrex pagination.")
        params = dict(part.split(":", 1) for part in jump.attributes["data-go"].split(";") if ":" in part)
        if not any(key.startswith("from") for key in params) or any(
            not re.fullmatch(r"from\w*|sort_by|is_private|fav_type|playlist_id|folder_id|type|category_id", key)
            for key in params
        ):
            raise ValueError("Invalid PornTrex page parameters.")
        self.params = params
        return PageInfo(current_page=int(current.text(strip=True)), total_pages=int(jump.attributes["data-max"]))


def stream(core, url, block, model, extractor, pages, iterator_config, start_page):
    reader = _Pages(core, url, block)

    def constructor(*, core, **fields):
        return model(core=core.core, **fields)

    config = iterator_config or make_iterator_config(load_specific_sources=())
    return paginated_stream(
        core=reader, constructor=constructor, pages=pages, start_page=start_page, verify_first=True,
        item_extractor=lambda content: extractor(listing(content, block)),
        iterator_config=replace(config, _page_request_method="GET", _item_url_key="url"),
        page_url=reader.page_url, page_info=reader.page_info,
    )


def album_name(parser):
    title = parser.css_first(".album-info .title-video")
    if not title:
        raise ValueError("Missing PornTrex album title.")
    return title.text(strip=True)


def image_rows(content: str | LexborHTMLParser, album_url: str) -> list[dict]:
    parser = LexborHTMLParser(content) if isinstance(content, str) else content
    holder = parser.css_first(".album-holder .images")
    if holder is None:
        raise ValueError("PornTrex did not return an accessible album.")
    title = album_name(parser)
    author = parser.css_first(".album-info .username a")
    album_id = urlsplit(album_url).path.split("/")[2]
    result = []
    seen = set()
    for link in holder.css('a.item[rel="images"][href]'):
        source = urljoin(ORIGIN, link.attributes["href"])
        parts = urlsplit(source)
        match = re.fullmatch(r"/get_image/\d+/[\w-]+/sources/\d+/(\d+)/(\d+)\.jpg/?", parts.path)
        if not source.startswith(ORIGIN + "/") or not match or match[1] != album_id:
            raise ValueError("Unexpected PornTrex image link.")
        image_id = match[2]
        if image_id in seen:
            continue
        seen.add(image_id)
        img = link.css_first("img")
        thumb = img.attributes.get("data-src") if img else None
        result.append({
            "url": f"{album_url}#image-{image_id}", "image_id": image_id,
            "title": f"{title} - {len(result) + 1:03d}", "download_url": source,
            "thumbnail": urljoin(ORIGIN, thumb) if thumb else None,
            "author": author.text(strip=True) if author else None,
        })
    return result


def jpeg_dimensions(data: bytes) -> dict[str, int]:
    """Skip EXIF thumbnails and read the main JPEG frame header."""
    if data.startswith(b"\xff\xd8"):
        offset = 2
        while offset + 9 <= len(data) and data[offset] == 0xff:
            marker = data[offset + 1]
            if marker == 0xff:
                offset += 1
                continue
            size = int.from_bytes(data[offset + 2:offset + 4], "big")
            if size < 2 or marker == 0xda:
                break
            if marker in (0xc0, 0xc1, 0xc2):
                height = int.from_bytes(data[offset + 5:offset + 7], "big")
                width = int.from_bytes(data[offset + 7:offset + 9], "big")
                if height and width:
                    return {"width": width, "height": height}
                break
            offset += size + 2
    raise ValueError("PornTrex did not return a readable JPEG header.")
