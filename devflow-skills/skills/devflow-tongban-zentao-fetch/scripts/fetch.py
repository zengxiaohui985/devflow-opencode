"""获取一条禅道需求。stdout 只输出需求 JSON，失败说明写到 stderr。"""

import argparse
import json
import re
import sys
from http.client import HTTPException
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from client import Client, FetchError, error_code, origin
from normalizer import normalize


def story_number(number, url):
    ids = [number]
    if url is not None:
        origin(url)
        parts = urlsplit(url)
        query = parse_qs(parts.query, keep_blank_values=True)
        match = re.search(r"/(?:story(?:-view)?-|story/|stories/)([0-9]+)(?:\.html)?/?$", parts.path)
        module = query.get("m", [""])[0].lower()
        if (module and module != "story") or re.search(r"/(?:bugs?|tasks?)[/-]", parts.path, re.I):
            raise FetchError("NOT_STORY_URL")
        ids = [match[1]] if match else []
        explicit = query.get("storyID", []) + query.get("storyId", [])
        if match or explicit or module == "story" or parts.path.rstrip("/").endswith("/story"):
            ids.extend(explicit + query.get("id", []))
    if len(set(ids)) != 1 or not re.fullmatch(r"[1-9][0-9]*", ids[0]):
        raise FetchError("INVALID_STORY_ID")
    return int(ids[0])


def attachments(story):
    files = {}
    for key in ("files", "attachments", "file"):
        raw = story.get(key) or []
        if isinstance(raw, dict):
            raw = [raw] if {"id", "title", "name", "url", "webPath", "pathname"} & raw.keys() else raw.values()
        for item in raw:
            if not isinstance(item, dict):
                raise FetchError("INVALID_ATTACHMENT")
            if str(item.get("deleted")) == "1":
                continue
            url = item.get("url") or item.get("webPath") or item.get("pathname")
            file_id = str(item.get("id") or "")
            key = ("id", file_id) if file_id else ("url", url or len(files))
            name = item.get("title") or item.get("name") or item.get("filename")
            ext = item.get("extension")
            if name and ext and not name.lower().endswith("." + ext.lower()):
                name += "." + ext
            if key not in files or not files[key][2]:
                files[key] = (file_id, name, url)
    return files.values()


def fetch(client, story_id, directory):
    story = client.story(story_id)
    images = {}

    def image(src):
        if src not in images:
            images[src] = len(images) + 1
        return src

    result = normalize(story, image)
    files = attachments(story)
    if not files and not any(k in result for k in ("description", "acceptance", "comments", "source_note")):
        raise FetchError("EMPTY_STORY")
    records = {}

    def save(group, number, name, ref):
        info = {"name": name}
        if group == "attachments" and number:
            info["id"] = number
        result.setdefault(group, []).append(info)
        try:
            if not ref:
                raise FetchError("MISSING_URL")
            url = client.resolve(ref)
            if url not in records:
                try:
                    path = client.download(url, directory, name, number if number.isdecimal() else "file")
                    records[url] = {"status": "downloaded", "path": str(path)}
                except (FetchError, OSError, HTTPException, ValueError) as exc:
                    records[url] = {"status": "failed", "error": error_code(exc)}
            info.update(records[url])
        except FetchError as exc:
            info.update(status="failed", error=error_code(exc))
        if info["status"] == "failed":
            result["partial"] = True
        return info.get("path")

    for index, (number, name, ref) in enumerate(files, 1):
        save("attachments", number, name or f"attachment-{index}", ref)
    paths = {}
    for src, index in images.items():
        extension = re.search(r"\.(png|jpe?g|gif|webp|bmp|svg|avif)$", src.split("?", 1)[0], re.I)
        name = f"image-{index}" + (extension[0] if extension else "")
        path = save("images", str(index), name, src)
        if path:
            paths[src] = Path(path).name
        else:
            result["images"][-1]["source"] = src
    if paths:
        result.update(normalize(story, lambda src: paths.get(src, src)))
    return {"ok": True, **result}


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise FetchError("INVALID_ARGUMENTS")


def main():
    parser = Parser(description="读取单条禅道需求及其评论、附件和图片。")
    selector = parser.add_mutually_exclusive_group(required=True)
    selector.add_argument("--story-id")
    selector.add_argument("--story-url")
    parser.add_argument("--attachment-dir", required=True)
    parser.add_argument("--timeout", type=int, default=20)
    try:
        args = parser.parse_args()
        if not args.attachment_dir.strip() or args.timeout < 1:
            raise FetchError("INVALID_ARGUMENTS")
        number = story_number(args.story_id, args.story_url)
        directory = Path(args.attachment_dir).expanduser().resolve()
        result = fetch(Client(args.timeout), number, directory)
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        return 0
    except (FetchError, HTTPException, OSError, ValueError, TypeError, AttributeError, OverflowError) as exc:
        print(json.dumps({"ok": False, "error": error_code(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
