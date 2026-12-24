"""Turn Gmail API message resources into plain records (no network, no logging of bodies)."""

from __future__ import annotations

import base64
import json
from email.header import decode_header, make_header
from html.parser import HTMLParser

_SKIP_TAGS = {"script", "style", "head", "title"}
_BLOCK_TAGS = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6", "table"}


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


MAX_LINKS = 200
MAX_URL_CHARS = 4000


class _LinkExtractor(HTMLParser):
    """Collect http(s) links with their visible text (or the alt text of a linked image)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[dict[str, str]] = []
        self._url: str | None = None
        self._text: list[str] = []

    def _flush(self) -> None:
        if self._url:
            self.links.append({"text": " ".join("".join(self._text).split()), "url": self._url})
        self._url, self._text = None, []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._flush()  # an unclosed <a> ends where the next one starts
            url = (dict(attrs).get("href") or "").strip()
            if url.lower().startswith(("http://", "https://")) and len(url) <= MAX_URL_CHARS:
                self._url = url
        elif self._url and tag == "img":
            self._text.append(f" {dict(attrs).get('alt') or ''} ")
        elif self._url and tag in _BLOCK_TAGS:
            self._text.append(" ")

    def handle_endtag(self, tag):
        if tag == "a":
            self._flush()
        elif self._url and tag in _BLOCK_TAGS:
            self._text.append(" ")

    def handle_data(self, data):
        if self._url:
            self._text.append(data)

    def close(self) -> None:
        super().close()
        self._flush()


def extract_links(payload: dict) -> list[dict[str, str]]:
    """Links of the HTML parts in order, one per (url, text); `html_to_text` drops the URLs."""
    html: list[str] = []
    _collect(payload, [], html)
    out: dict[tuple[str, str], dict[str, str]] = {}
    for part in html:
        parser = _LinkExtractor()
        parser.feed(part)
        parser.close()
        for link in parser.links:
            out.setdefault((link["url"], link["text"]), link)
    return list(out.values())[:MAX_LINKS]


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
    out: list[str] = []
    for line in lines:
        if line or (out and out[-1]):
            out.append(line)
    return "\n".join(out).strip()


def decode_header_value(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except (ValueError, LookupError):
        return value


def _decode_data(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _part_text(part: dict) -> str:
    data = (part.get("body") or {}).get("data")
    if not data:
        return ""
    charset = "utf-8"
    for h in part.get("headers") or []:
        if h["name"].lower() == "content-type" and "charset=" in h["value"].lower():
            charset = h["value"].lower().split("charset=")[1].split(";")[0].strip(" \"'")
    try:
        return _decode_data(data).decode(charset, errors="replace")
    except LookupError:
        return _decode_data(data).decode("utf-8", errors="replace")


def _collect(part: dict, plain: list[str], html: list[str]) -> None:
    mime = (part.get("mimeType") or "").lower()
    if part.get("filename"):  # attachment
        return
    if mime == "text/plain":
        plain.append(_part_text(part))
    elif mime == "text/html":
        html.append(_part_text(part))
    for sub in part.get("parts") or []:
        _collect(sub, plain, html)


def _attachments(part: dict, out: list[str]) -> None:
    name = decode_header_value(part.get("filename"))
    if name:
        out.append(f"{name} ({(part.get('mimeType') or 'unknown').lower()})")
    for sub in part.get("parts") or []:
        _attachments(sub, out)


def extract_attachments(payload: dict) -> str:
    """Attachment filenames with mime type, e.g. `cv.pdf (application/pdf); a.png (image/png)`."""
    out: list[str] = []
    _attachments(payload, out)
    return "; ".join(out)


def extract_body(payload: dict) -> str:
    """Prefer text/plain parts; fall back to HTML stripped with the stdlib parser."""
    plain: list[str] = []
    html: list[str] = []
    _collect(payload, plain, html)
    text = "\n".join(p for p in plain if p.strip())
    if text.strip():
        return text.strip()
    return "\n".join(html_to_text(h) for h in html).strip()


def parse_message(msg: dict) -> dict:
    """Flatten a Gmail `format=full` message into the columns of the messages table."""
    payload = msg.get("payload") or {}
    headers = {h["name"].lower(): h["value"] for h in payload.get("headers") or []}
    links = extract_links(payload)
    return {
        "id": msg["id"],
        "thread_id": msg["threadId"],
        "from_addr": decode_header_value(headers.get("from")),
        "to_addrs": decode_header_value(headers.get("to")),
        "cc_addrs": decode_header_value(headers.get("cc")),
        "reply_to": decode_header_value(headers.get("reply-to")),
        "attachments": extract_attachments(payload),
        "date": headers.get("date", ""),
        "subject": decode_header_value(headers.get("subject")),
        "snippet": msg.get("snippet", ""),
        "body_text": extract_body(payload),
        "links": json.dumps(links, ensure_ascii=False) if links else None,
        "label_ids": ",".join(sorted(msg.get("labelIds") or [])),
        "internal_date": int(msg.get("internalDate") or 0),
        # reply evidence for cross-sender linking (stored as labels, not as columns)
        "rfc822_msgid": headers.get("message-id", ""),
        "in_reply_to": headers.get("in-reply-to", ""),
        "references": headers.get("references", ""),
    }
