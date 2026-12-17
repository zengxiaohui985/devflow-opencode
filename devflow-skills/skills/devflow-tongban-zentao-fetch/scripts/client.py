"""禅道 API v1：单次直连，令牌只用于配置的站点。"""

import json
import os
import re
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class FetchError(Exception):
    """仅传递可安全输出的错误码。"""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def origin(url):
    try:
        p = urlsplit(url)
        if p.scheme in ("http", "https") and p.hostname and p.username is None:
            return p.scheme, p.hostname, p.port or (443 if p.scheme == "https" else 80)
    except ValueError:
        pass
    raise FetchError("INVALID_URL")


class Client:
    def __init__(self, timeout):
        base = os.getenv("ZENTAO_URL", "").strip().rstrip("/").removesuffix("/api.php/v1")
        if not base or "?" in base or "#" in base:
            raise FetchError("INVALID_BASE_URL")
        self.origin = origin(base)
        self.root = base + "/"
        self.timeout = timeout
        self.open = build_opener(ProxyHandler({}), NoRedirect()).open
        self.token = os.getenv("ZENTAO_TOKEN", "").strip()

    def authenticate(self):
        if self.token:
            return
        account = os.getenv("ZENTAO_ACCOUNT", "").strip()
        password = os.getenv("ZENTAO_PASSWORD")
        if not account or not password:
            raise FetchError("AUTH_CONFIGURATION_MISSING")
        result = self._json("tokens", {"account": account, "password": password})
        token = result.get("token")
        if not isinstance(token, str) or not token.strip():
            raise FetchError("LOGIN_FAILED")
        self.token = token.strip()

    def resolve(self, ref):
        try:
            url = urljoin(self.root, ref).split("#", 1)[0]
            if origin(url) != self.origin:
                raise FetchError("EXTERNAL_URL")
            return url
        except ValueError:
            raise FetchError("INVALID_URL") from None

    def _request(self, url, body=None):
        headers = {"Token": self.token} if body is None else {"Content-Type": "application/json"}
        req = Request(self.resolve(url), data=body, headers=headers)
        try:
            return self.open(req, timeout=self.timeout)
        except HTTPError as exc:
            exc.close()
            raise FetchError(f"HTTP_{exc.code}") from None

    def _json(self, endpoint, payload=None):
        body = json.dumps(payload).encode() if payload is not None else None
        with self._request("api.php/v1/" + endpoint, body) as response:
            data = json.load(response)
        if not isinstance(data, dict) or data.get("error") or data.get("status") in ("fail", "error"):
            raise FetchError("INVALID_API_RESPONSE")
        return data

    def story(self, story_id):
        self.authenticate()
        payload = self._json(f"stories/{story_id}")
        story = payload.get("data", payload)
        if not isinstance(story, dict) or str(story.get("id")) != str(story_id):
            raise FetchError("STORY_MISMATCH")
        return story

    def download(self, url, directory, name, file_id):
        with self._request(url) as response:
            mime = response.headers.get_content_type()
            first = response.read(65536)
            if (not first or mime in ("text/html", "application/json")
                    or re.match(br"\s*<(?:!doctype\s+html|html|head|body|form)\b", first, re.I)):
                raise FetchError("INVALID_FILE_RESPONSE")
            directory.mkdir(parents=True, exist_ok=True)
            stream = new_file(directory, name, file_id)
            try:
                with stream:
                    stream.write(first)
                    while chunk := response.read(65536):
                        stream.write(chunk)
                    size = response.headers.get("Content-Length")
                    if size is not None and stream.tell() != int(size):
                        raise FetchError("INCOMPLETE_FILE")
            except BaseException:
                Path(stream.name).unlink(missing_ok=True)
                raise
            return Path(stream.name)


def new_file(directory, name, file_id):
    name = re.sub(r'[/\\:*?"<>|\x00-\x1f]', "_", name).strip(" .") or "attachment"
    if len(name.encode()) > 210:
        raise FetchError("FILENAME_TOO_LONG")
    number = 0
    if name.casefold() in ("需求说明文档.md", "agents.md", "skill.md"):
        number = 1
    while True:
        prefix = "" if not number else (f"{file_id}-" if number == 1 else f"{file_id}-{number}-")
        try:
            return (directory / (prefix + name)).open("xb")
        except FileExistsError:
            number += 1


def error_code(exc):
    if isinstance(exc, FetchError):
        return str(exc)
    if isinstance(exc, (HTTPException, OSError)):
        return "IO_ERROR"
    return "INVALID_RESPONSE"
