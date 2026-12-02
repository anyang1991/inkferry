"""Read the reflowable text of an EPUB in spine order and write a MOBI."""

from html.parser import HTMLParser
from io import BytesIO
from zipfile import ZipFile

from book import chapter_marker, chapter_toc_label
from ebook_upload import epub_package
from mobi import build_mobi


_TEXT_LIMIT = 12 * 1024 * 1024
_CHAPTER_LIMIT = 4000
_HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
_BLOCKS = _HEADINGS | {
    "p", "div", "section", "article", "li", "dt", "dd",
    "blockquote", "pre", "br", "hr", "tr", "td", "th", "figcaption",
}
_SKIP = {"script", "style", "nav", "svg", "math", "noscript", "template", "iframe"}


class _TextBlocks(HTMLParser):
    def __init__(self, anchors):
        super().__init__(convert_charrefs=True)
        self.anchors = {key: label for key, label in anchors.items() if key}
        self.blocks = []
        self.parts = []
        self.heading = False
        self.in_body = False
        self.skipped = []

    def flush(self):
        text = " ".join("".join(self.parts).split())
        if text:
            self.blocks.append(("heading" if self.heading else "text", text))
        self.parts.clear()

    def handle_starttag(self, tag, attrs):
        if tag == "body":
            self.in_body = True
        if not self.in_body:
            return
        if self.skipped:
            if tag == self.skipped[-1]:
                self.skipped.append(tag)
            return
        if tag in _SKIP or any(key == "epub:type" and "cover" in (value or "").split() for key, value in attrs):
            self.skipped.append(tag)
            return
        if self.anchors:
            for key, value in attrs:
                if key in {"id", "xml:id"} or (tag == "a" and key == "name"):
                    label = self.anchors.pop(value, None)
                    if label:
                        self.flush()
                        self.blocks.append(("toc", label))
                        break
        if tag in _BLOCKS:
            self.flush()
            self.heading = tag in _HEADINGS

    def handle_endtag(self, tag):
        if self.skipped:
            if tag == self.skipped[-1]:
                self.skipped.pop()
            return
        if self.in_body and (tag in _BLOCKS or tag == "body"):
            self.flush()
            self.heading = False
        if tag == "body":
            self.in_body = False

    def handle_data(self, data):
        if self.in_body and not self.skipped:
            self.parts.append(data)


def _read_section(archive, path, anchors=None):
    raw = archive.read(path)
    codec = "utf-8-sig"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        codec = "utf-16"
    elif raw.startswith(b"<\0"):
        codec = "utf-16-le"
    elif raw.startswith(b"\0<"):
        codec = "utf-16-be"
    blocks = _TextBlocks(anchors or {})
    try:
        blocks.feed(raw.decode(codec))
        blocks.close()
    except (UnicodeError, AssertionError):
        raise ValueError("EPUB 正文无法读取，请检查章节编码和格式。") from None
    blocks.flush()
    return blocks.blocks


def _chapters_from_headings(archive, sections):
    chapters = []
    for path, _ in sections:
        heading = ""
        paragraphs = []
        for kind, text in _read_section(archive, path):
            if kind == "heading":
                if paragraphs or (heading and chapter_marker(text)):
                    chapters.append((heading, paragraphs, ""))
                    paragraphs = []
                    heading = ""
                heading = (f"{heading} · {text}" if heading else text)[:180]
            else:
                paragraphs.append(text)
        if paragraphs or heading:
            chapters.append((heading, paragraphs, ""))
    return chapters


def _chapters_from_navigation(archive, sections, navigation):
    chapters = []
    heading = ""
    paragraphs = []
    label = ""
    found = False

    def start_chapter(next_label):
        nonlocal heading, paragraphs, label, found
        if label or paragraphs or chapter_marker(heading):
            chapters.append((heading or label, paragraphs, label))
        heading = ""
        paragraphs = []
        label = next_label
        found = found or bool(next_label)

    for path, _ in sections:
        anchors = navigation.get(path, {})
        blocks = _read_section(archive, path, anchors)
        if blocks and "" in anchors:
            start_chapter(anchors[""])
        for kind, text in blocks:
            if kind == "toc":
                start_chapter(text)
            elif kind == "heading":
                if not heading and not paragraphs:
                    heading = text
                elif chapter_marker(text):
                    start_chapter("")
                    heading = text
                else:
                    paragraphs.append(text)
            else:
                paragraphs.append(text)
    if label or paragraphs or chapter_marker(heading):
        chapters.append((heading or label, paragraphs, label))
    return chapters if found else []


def epub_to_mobi(data: bytes, title: str) -> bytes:
    with ZipFile(BytesIO(data)) as archive:
        package = epub_package(archive, read_navigation=True)
        if package.fixed_layout or any(kind not in {"application/xhtml+xml", "text/html"} for _, kind in package.sections):
            raise ValueError("这个 EPUB 使用固定版式或图片章节，请保留原 EPUB。")
        if sum(archive.getinfo(path).file_size for path, _ in package.sections) > _TEXT_LIMIT:
            raise ValueError("EPUB 正文过大，请拆成几册后再转为 MOBI。")
        chapters = (_chapters_from_navigation(archive, package.sections, package.navigation)
                    if package.navigation else [])
        if not chapters:
            chapters = _chapters_from_headings(archive, package.sections)
        if len(chapters) > _CHAPTER_LIMIT:
            raise ValueError("EPUB 章节过多，请拆成几册后再转为 MOBI。")
        if not any(paragraphs for _, paragraphs, _ in chapters):
            raise ValueError("EPUB 没有可转换的正文，可能是纯图片书。")
        return build_mobi(
            title, package.author or "佚名",
            [(heading or f"章节 {number}", paragraphs,
              chapter_marker(label) or chapter_toc_label(heading or label, number))
             for number, (heading, paragraphs, label) in enumerate(chapters, 1)],
            "classic",
        )
