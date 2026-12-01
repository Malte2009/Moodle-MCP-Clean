"""Bounded Moodle file downloads using the private browser session."""

import os
import re
from email.message import Message
from urllib.parse import unquote, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup


CHUNK_SIZE = 64 * 1024
MAX_REDIRECTS = 5


def _error(code: str, message: str):
    from session import MoodleError

    return MoodleError(code, message)


def _filename(response: httpx.Response, url: str) -> str:
    disposition = Message()
    disposition["content-disposition"] = response.headers.get("content-disposition", "")
    name = disposition.get_filename() or unquote(urlsplit(url).path.rsplit("/", 1)[-1])
    name = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", name).strip(" .")[:240]
    return name or "download"


def _content_type(response: httpx.Response) -> str:
    return response.headers.get("content-type", "application/octet-stream").split(";", 1)[0].strip()


def _is_login_redirect(session, target: str) -> bool:
    try:
        session._site_url(target)
    except Exception:
        issuer = os.environ.get("MOODLE_SSO_ISSUER", "").rstrip("/")
        if not issuer:
            return False
        expected = urlsplit(issuer)
        actual = urlsplit(target)
        return (
            actual.scheme == "https"
            and actual.hostname == expected.hostname
            and (actual.port or 443) == (expected.port or 443)
            and (actual.path == expected.path or actual.path.startswith(expected.path + "/"))
        )
    path = session._relative_path(target)
    return path in {"/login/index.php", "/auth/oidc/"}


def _resource_file(session, html: bytes) -> str | None:
    document = BeautifulSoup(html, "html.parser")
    main = document.select_one("#region-main, main, [role=main]")
    if main is None:
        return None
    selectors = (
        "object[data]",
        "embed[src]",
        "iframe[src]",
        "img.resourceimage[src]",
        "video[src]",
        "video source[src]",
        "audio[src]",
        "audio source[src]",
        ".resourceworkaround a[href]",
        "a[href*='/pluginfile.php/']",
    )
    for selector in selectors:
        for element in main.select(selector):
            reference = element.get("data") or element.get("src") or element.get("href")
            if not reference:
                continue
            try:
                return session._file_url(urljoin(session.base_url + "/", reference))
            except Exception:
                continue
    return None


async def _read_limited(response: httpx.Response, maximum: int) -> bytes:
    length = response.headers.get("content-length", "")
    if length.isdigit() and int(length) > maximum:
        raise _error("moodle_file_too_large", "The file exceeds MOODLE_MAX_FILE_BYTES.")
    result = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=CHUNK_SIZE):
        if len(result) + len(chunk) > maximum:
            raise _error("moodle_file_too_large", "The file exceeds MOODLE_MAX_FILE_BYTES.")
        result.extend(chunk)
    return bytes(result)


async def _cookie_header(session, url: str) -> str:
    cookies = await session._context.cookies(url)
    return "; ".join(f"{cookie['name']}={cookie['value']}" for cookie in cookies)


async def _request_file(session, client: httpx.AsyncClient, initial_url: str) -> tuple[str, str, bytes]:
    url = initial_url
    referer = None
    for _ in range(MAX_REDIRECTS + 1):
        headers = {"Cookie": await _cookie_header(session, url)}
        if referer is not None:
            headers["Referer"] = referer
        async with client.stream("GET", url, headers=headers) as response:
            if response.is_redirect:
                target = urljoin(url, response.headers.get("location", ""))
                if _is_login_redirect(session, target):
                    raise _error("moodle_login_required", "The Moodle session has expired.")
                try:
                    validated_target = session._file_url(target)
                except Exception:
                    raise _error("moodle_download_failed", "Moodle redirected the selected file to an unsupported page.") from None
                referer = url
                url = validated_target
                continue
            if response.status_code == 401:
                raise _error("moodle_login_required", "Moodle no longer permits access to the selected file.")
            if response.status_code == 403:
                raise _error("moodle_access_denied", "Your Moodle account cannot access the selected file.")
            if response.status_code != 200:
                raise _error("moodle_download_failed", "Moodle could not provide the selected file.")

            media_type = _content_type(response)
            data = await _read_limited(response, session._max_file_bytes)
            is_resource_page = session._relative_path(url).startswith("/mod/resource/view.php")
            has_download_header = "attachment" in response.headers.get("content-disposition", "").casefold()
            if is_resource_page and media_type == "text/html" and not has_download_header:
                file_url = _resource_file(session, data)
                if file_url is None:
                    raise _error("moodle_download_failed", "The resource page did not expose a supported file.")
                referer = url
                url = file_url
                continue
            return _filename(response, url), media_type, data
    raise _error("moodle_download_failed", "Moodle redirected the selected file too many times.")


async def download(session, path: str) -> tuple[str, str, bytes]:
    """Download a Moodle resource ID or pluginfile path using the browser cookies."""
    if isinstance(path, str) and path.isascii() and path.isdigit() and int(path) > 0:
        path = f"/mod/resource/view.php?id={int(path)}"

    try:
        candidate_url = session._read_url(path)
        if session._relative_path(candidate_url) != "/mod/resource/view.php":
            raise _error("invalid_moodle_reference", "Use a Moodle resource ID or file reference returned by a reading tool.")
        resource_url = candidate_url
    except Exception as error:
        from session import MoodleError

        if isinstance(error, MoodleError):
            resource_url = None
        else:
            raise

    if resource_url is None:
        url = session._file_url(path)
    else:
        url = resource_url

    async with httpx.AsyncClient(timeout=30, follow_redirects=False, trust_env=False) as client:
        return await _request_file(session, client, url)
