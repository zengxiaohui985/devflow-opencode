"""只整理禅道返回的当前内容；不推断变更是否已生效。"""

import re
from html.parser import HTMLParser

from client import FetchError


class RichText(HTMLParser):
    """保留原文顺序。表格使用 Markdown 支持的内嵌 HTML，保留合并单元格。"""

    def __init__(self, image):
        super().__init__()
        self.image = image
        self.parts = []
        self.links = []
        self.lists = []
        self.pre = False
        self.table = 0
        self.has_content = False

    def handle_data(self, text):
        if text.strip():
            self.has_content = True
        self.parts.append(text if self.pre else text.replace("\xa0", " "))

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag == "img":
            self.has_content = True
            src = (attr.get("src") or "").strip()
            label = attr.get("alt") or attr.get("title") or "图片"
            self.parts.append(f"![{label}](<{self.image(src)}>)")
        elif tag == "a":
            self.links.append(attr.get("href") or "")
            if self.links[-1]:
                self.has_content = True
                self.parts.append("[")
        elif tag == "pre":
            self.pre = True
            self.parts.append("\n~~~\n")
        elif tag in ("ol", "ul"):
            start = attr.get("start") or "1"
            self.lists.append(int(start) if tag == "ol" and start.isdecimal() else None)
        elif tag == "li":
            marker = "-"
            if self.lists and self.lists[-1] is not None:
                marker = f"{self.lists[-1]}."
                self.lists[-1] += 1
            self.parts.append("\n" + "  " * max(0, len(self.lists) - 1) + marker + " ")
        elif tag in ("table", "tr", "td", "th", "caption", "thead", "tbody", "tfoot"):
            if tag == "table":
                self.table += 1
                self.parts.append("\n")
            span = "".join(f' {k}="{v}"' for k, v in attrs
                           if k in ("rowspan", "colspan") and v and v.isdecimal())
            self.parts.append(f"<{tag}{span}>")
        elif tag in ("p", "div", "br", "blockquote"):
            if tag == "br" or (self.parts and not self.parts[-1].endswith(("\n", " "))):
                self.parts.append("<br>" if self.table else "\n")
        elif re.fullmatch("h[1-6]", tag):
            self.parts.append("\n" + "#" * int(tag[1]) + " ")
        elif tag in ("b", "strong", "s", "del", "strike"):
            self.parts.append("**" if tag in ("b", "strong") else "~~")
        elif tag not in ("span", "font", "i", "u", "em", "code", "html", "body", "section"):
            self.has_content = True
            self.parts.append(self.get_starttag_text())

    def handle_endtag(self, tag):
        if tag == "a":
            href = self.links.pop() if self.links else ""
            if href:
                self.parts.append(f"](<{href}>)")
        elif tag == "pre":
            self.pre = False
            self.parts.append("\n~~~\n")
        elif tag in ("ol", "ul"):
            if self.lists:
                self.lists.pop()
            self.parts.append("\n")
        elif tag in ("p", "div", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6"):
            self.parts.append("\n")
        elif tag in ("b", "strong", "s", "del", "strike"):
            self.handle_starttag(tag, [])
        elif tag not in ("span", "font", "i", "u", "em", "code", "html", "body", "section", "li", "br", "img"):
            self.parts.append(f"</{tag}>")
            if tag == "table":
                self.table -= 1
                self.parts.append("\n")


def render(value, image):
    if not value:
        return ""
    if not isinstance(value, str):
        raise FetchError("INVALID_RICH_TEXT")
    parser = RichText(image)
    parser.feed(value)
    parser.close()
    return "".join(parser.parts).strip() if parser.has_content else ""


def normalize(story, image):
    title = story.get("title")
    if not isinstance(title, str) or not title.strip():
        raise FetchError("MISSING_STORY_TITLE")
    result = {"id": int(story["id"]), "title": title.strip()}
    for source, key in (("version", "version"), ("lastEditedDate", "last_edited_at")):
        if story.get(source):
            result[key] = story[source]
    for source, key in (("spec", "description"), ("verify", "acceptance"), ("sourceNote", "source_note")):
        content = render(story.get(source), image)
        if content:
            result[key] = content

    actions = story.get("actions") or []
    if isinstance(actions, dict):
        actions = list(actions.values())
    comments = []
    for action in actions:
        if not isinstance(action, dict):
            raise FetchError("INVALID_ACTION")
        content = render(action.get("comment"), image)
        if not content:
            continue
        entry = {"content": content}
        actor = action.get("actor")
        if isinstance(actor, dict):
            actor = actor.get("realname") or actor.get("account")
        if actor:
            entry["author"] = actor
        if action.get("date"):
            entry["time"] = action["date"]
        comments.append(entry)
    if comments:
        if all(isinstance(c.get("time"), str) for c in comments):
            comments.sort(key=lambda c: c["time"])
        result["comments"] = comments
    return result
