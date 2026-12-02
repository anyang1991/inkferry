"""Write the unencrypted Mobipocket format used by Kindle for local books.

All offsets are byte offsets, including the links in the inline HTML contents.
The container layouts follow https://wiki.mobileread.com/wiki/MOBI.
"""

from html import escape
from struct import pack, pack_into
from time import time
from zlib import crc32


_BLOCK_SIZE = 4096
_HEADER_SIZE = 232
_UNSET = 0xFFFFFFFF
_EOF = b"\xe9\x8e\r\n"
_PAGE_BREAK = b"<mbp:pagebreak/>"
_TOC_SLOT = b"0000000000"
_INDEX_HEADER_SIZE = 192
_INDEX_RECORD_LIMIT = 0x10000  # INDX entry offsets and CNCX offsets use 16 bits.


def _text_body(title, author, chapters, style):
    title = escape(title)
    author = escape(author)
    body = bytearray(
        f'<html lang="zh-CN"><head><meta http-equiv="Content-Type" '
        f'content="text/html; charset=utf-8"/><title>{title}</title>'
        '<guide><reference type="toc" title="目录" filepos="'.encode("utf-8")
    )

    def offset_slot():
        position = len(body)
        body.extend(_TOC_SLOT)
        return position

    def link_at(slot, offset):
        body[slot:slot + len(_TOC_SLOT)] = f"{offset:010d}".encode("ascii")

    guide = offset_slot()
    body.extend(
        f'"/></guide></head><body>'
        f'<h1 align="center">{title}</h1><p align="center" width="0">{author}</p>'.encode("utf-8")
    )
    body.extend(_PAGE_BREAK)
    link_at(guide, len(body))
    body.extend('<h2 align="center">目录</h2>'.encode("utf-8"))

    slots = []
    for _, _, label in chapters:
        body.extend(b'<p width="0"><a filepos="')
        slots.append(offset_slot())
        body.extend(f'">{escape(label)}</a></p>'.encode("utf-8"))

    paragraph_tag = '<p width="0" height="0.6em">' if style == "classic" else '<p width="0" height="0.2em">'
    contents = []
    for slot, (heading, paragraphs, label) in zip(slots, chapters):
        body.extend(_PAGE_BREAK)
        link_at(slot, len(body))
        contents.append((len(body), label))
        body.extend(f'<h2 align="center">{escape(heading or "正文")}</h2>'.encode("utf-8"))
        for paragraph in paragraphs:
            text = paragraph.strip()
            if text:
                body.extend(f"{paragraph_tag}　　{escape(text)}</p>".encode("utf-8"))
    body_end = len(body)
    body.extend(b"</body></html>")
    return body, contents, body_end


def _index_integer(value):
    """Encode an unsigned MOBI index integer, with the final byte marked."""
    digits = [0x80 | (value & 0x7F)]
    while value >= 0x80:
        value >>= 7
        digits.append(value & 0x7F)
    return bytes(reversed(digits))


def _index_header():
    header = bytearray(_INDEX_HEADER_SIZE)
    pack_into(">4sI", header, 0, b"INDX", _INDEX_HEADER_SIZE)
    return header


def _pad_index(record):
    record.extend(b"\0" * (-len(record) % 4))


def _finish_index(record, offsets):
    _pad_index(record)
    pack_into(">I", record, 20, len(record))
    record.extend(b"IDXT")
    for offset in offsets:
        record.extend(pack(">H", offset))
    _pad_index(record)
    return record


def _contents_records(contents, body_end):
    """Write a flat logical TOC using INDX entries and UTF-8 CNCX labels."""
    index_records = []
    label_records = []
    groups = []
    index = _index_header()
    offsets = []
    labels = bytearray()
    key_width = max(3, len(f"{len(contents) - 1:X}"))
    last_key = b""

    def finish_group():
        pack_into(">I", index, 12, 1)
        pack_into(">III", index, 24, len(offsets), _UNSET, _UNSET)
        index_records.append(_finish_index(index, offsets))
        groups.append((last_key, len(offsets)))

    for number, (position, label) in enumerate(contents):
        label_bytes = label.encode("utf-8")
        name = _index_integer(len(label_bytes)) + label_bytes
        if len(labels) + len(name) > _INDEX_RECORD_LIMIT:
            _pad_index(labels)
            label_records.append(labels)
            labels = bytearray()
        label_offset = len(label_records) * _INDEX_RECORD_LIMIT + len(labels)
        labels.extend(name)

        key = f"{number:0{key_width}X}".encode("ascii")
        next_position = contents[number + 1][0] if number + 1 < len(contents) else body_end
        # Control bits select tags 1–4: text position, span, label offset, depth.
        values = (position, next_position - position, label_offset, 0)
        entry = bytes((len(key),)) + key + b"\x0f" + b"".join(map(_index_integer, values))
        # Reserve space for both alignments, the IDXT magic, and all IDXT offsets.
        if len(index) + len(entry) + 10 + 2 * (len(offsets) + 1) > _INDEX_RECORD_LIMIT:
            finish_group()
            index = _index_header()
            offsets = []
        offsets.append(len(index))
        index.extend(entry)
        last_key = key

    finish_group()
    _pad_index(labels)
    label_records.append(labels)

    primary = _index_header()
    pack_into(">I", primary, 16, 2)
    pack_into(">IIII", primary, 24, len(groups), 65001, _UNSET, len(contents))
    pack_into(">I", primary, 52, len(label_records))
    pack_into(">I", primary, 180, _INDEX_HEADER_SIZE)
    tags = bytes((1, 1, 1, 0, 2, 1, 2, 0, 3, 1, 4, 0, 4, 1, 8, 0, 0, 0, 0, 1))
    primary.extend(pack(">4sII", b"TAGX", 12 + len(tags), 1))
    primary.extend(tags)
    group_offsets = []
    for key, count in groups:
        group_offsets.append(len(primary))
        primary.extend(bytes((len(key),)) + key + pack(">H", count))
    return [_finish_index(primary, group_offsets), *index_records, *label_records]


def _text_records(body):
    for start in range(0, len(body), _BLOCK_SIZE):
        stop = min(start + _BLOCK_SIZE, len(body))
        overlap_end = stop
        while overlap_end < len(body) and body[overlap_end] & 0xC0 == 0x80:
            overlap_end += 1
        yield bytes(body[start:overlap_end]) + bytes((overlap_end - stop,))


def _extra_header(title, author):
    # Some Kindle firmware hides the Home/Library button when EXTH 501 is present.
    fields = ((100, author), (503, title), (524, "zh-CN"))
    records = bytearray()
    for type_id, value in fields:
        data = value.encode("utf-8")
        records.extend(pack(">II", type_id, 8 + len(data)))
        records.extend(data)
    return pack(">4sII", b"EXTH", 12 + len(records), len(fields)) + records + b"\0" * (-len(records) % 4)


def _book_record(body, record_count, title, author):
    data_header = pack(">HHIHHHH", 1, 0, len(body), record_count, _BLOCK_SIZE, 0, 0)
    mobi = bytearray(_HEADER_SIZE)
    extra = _extra_header(title, author)
    name = title.encode("utf-8")
    pack_into(">4sIIIII", mobi, 0, b"MOBI", _HEADER_SIZE, 2, 65001, crc32(body), 6)

    # MOBI header offsets are relative to the end of the PalmDOC header.
    for offset in range(24, 64, 4):
        pack_into(">I", mobi, offset, _UNSET)
    full_name_offset = len(data_header) + len(mobi) + len(extra)
    pack_into(">IIII", mobi, 64, record_count + 1, full_name_offset, len(name), 0x0804)
    pack_into(">II", mobi, 88, 6, _UNSET)
    pack_into(">I", mobi, 112, 0x40)  # EXTH present
    pack_into(">III", mobi, 148, _UNSET, _UNSET, _UNSET)  # no DRM
    pack_into(">HH", mobi, 176, 1, record_count)
    pack_into(">I", mobi, 180, 1)
    for offset in (184, 192, 208, 216, 220):
        pack_into(">I", mobi, offset, _UNSET)
    pack_into(">I", mobi, 224, 1)  # multibyte character overlaps
    pack_into(">I", mobi, 228, record_count + 1)  # logical chapter index after the text
    return data_header + mobi + extra + name


def build_mobi(title, author, chapters, style):
    """Return a MOBI with a title page and inline and logical contents."""
    body, contents, body_end = _text_body(title, author, chapters, style)
    index = _contents_records(contents, body_end)
    text_record_count = (len(body) + _BLOCK_SIZE - 1) // _BLOCK_SIZE
    record_count = 1 + text_record_count + len(index) + 1
    if record_count > 65535:
        raise ValueError("文档超出 MOBI 容量，请拆分为多册。")
    records = [_book_record(body, text_record_count, title, author), *_text_records(body), *index, _EOF]

    display_name = title.encode("ascii", errors="ignore")[:31].strip() or b"InkFerry"
    now = int(time()) + 2_082_844_800  # seconds since the Palm epoch
    header = bytearray(pack(
        ">32sHHIIIIII4s4sIIH", display_name, 0, 0, now, now, 0, 0, 0, 0,
        b"BOOK", b"MOBI", len(records) + 1, 0, len(records),
    ))
    offset = len(header) + 8 * len(records) + 2
    for unique_id, record in enumerate(records, 1):
        header.extend(pack(">II", offset, unique_id))
        offset += len(record)
    header.extend(b"\0\0")
    return bytes(header) + b"".join(records)
