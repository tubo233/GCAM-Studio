"""Byte-preserving edits for individual parameter values."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, field
from itertools import zip_longest
from pathlib import Path
import codecs
import mmap
import os
import re
from tempfile import NamedTemporaryFile

_XML_NS = "http://www.w3.org/XML/1998/namespace"
_ASCII_SPACE = b" \t\r\n"
_DECL_RE = re.compile(
    rb"<\?xml\b[^>]*\bencoding\s*=\s*(['\"])([^'\"]+)\1", re.IGNORECASE
)
_ENTITY_RE = re.compile(r"&(amp|lt|gt|quot|apos|#[0-9]+|#x[0-9A-Fa-f]+);")
_MISSING = object()
_COPY_CHUNK = 1 << 20


class XmlEditError(ValueError):
    """The file cannot be edited without risking a wrong or corrupt result."""


@dataclass
class _ScanRow:
    tag: str
    value: str
    span: tuple[int, int] | None


@dataclass
class _Open:
    raw_name: str
    tag: str
    nsmap: dict[str, str]
    text_start: int | None = None
    text_end: int | None = None
    parts: list[str] = field(default_factory=list)
    ordinary_segments: int = 0
    text_done: bool = False
    has_element_child: bool = False
    unsafe: bool = False


def _codec(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise XmlEditError("暂不支持 UTF-16 编码 XML 的字节级编辑，请改用 XML 源码编辑。")
    if data.startswith((b"\x00\x00\xfe\xff", b"\xff\xfe\x00\x00")):
        raise XmlEditError("暂不支持 UTF-32 编码 XML 的字节级编辑，请改用 XML 源码编辑。")
    match = _DECL_RE.search(data[:1024])
    name = match.group(2).decode("ascii", "strict") if match else "utf-8"
    lowered = name.lower().replace("_", "-")
    if lowered.startswith(("utf-16", "utf-32", "ucs-2", "ucs-4")):
        raise XmlEditError(f"暂不支持 {name} 编码 XML 的字节级编辑，请改用 XML 源码编辑。")
    try:
        codecs.lookup(name)
    except LookupError:
        raise XmlEditError(f"无法识别 XML 声明的编码 {name}，未写入任何修改。") from None
    return name


def _decode(raw: bytes, codec: str, *, what: str) -> str:
    try:
        return raw.decode(codec)
    except (UnicodeDecodeError, LookupError) as exc:
        raise XmlEditError(f"XML {what}无法按 {codec} 解码，未写入任何修改。") from exc


def _normalise(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _unescape(text: str) -> str:
    def replace(match):
        entity = match.group(1)
        if entity == "amp":
            return "&"
        if entity == "lt":
            return "<"
        if entity == "gt":
            return ">"
        if entity == "quot":
            return '"'
        if entity == "apos":
            return "'"
        if entity.startswith("#x"):
            return chr(int(entity[2:], 16))
        return chr(int(entity[1:]))

    return _ENTITY_RE.sub(replace, text)


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _lxml_name(raw: str, nsmap: dict[str, str], *, attribute: bool = False) -> str:
    if ":" in raw:
        prefix, local = raw.split(":", 1)
        uri = _XML_NS if prefix == "xml" else nsmap.get(prefix)
        return f"{{{uri}}}{local}" if uri else raw
    if not attribute and nsmap.get(""):
        return f"{{{nsmap['']}}}{raw}"
    return raw


def _tag_end(data: bytes | mmap.mmap, start: int) -> int:
    index = start + 1
    quote = 0
    while index < len(data):
        byte = data[index]
        if quote:
            if byte == quote:
                quote = 0
        elif byte in (34, 39):
            quote = byte
        elif byte == 62:
            return index + 1
        index += 1
    raise XmlEditError("XML 起始标签未闭合，未写入任何修改。")


def _declaration_end(data: bytes | mmap.mmap, start: int) -> int:
    """Skip <!DOCTYPE ...>, including an internal subset."""
    index = start + 2
    quote = 0
    depth = 0
    while index < len(data):
        byte = data[index]
        if quote:
            if byte == quote:
                quote = 0
        elif byte in (34, 39):
            quote = byte
        elif byte == 91:
            depth += 1
        elif byte == 93 and depth:
            depth -= 1
        elif byte == 62 and not depth:
            return index + 1
        index += 1
    raise XmlEditError("XML 声明未闭合，未写入任何修改。")


def _parse_start(inner: bytes, codec: str) -> tuple[str, dict[str, str], bool]:
    stripped = inner.rstrip()
    self_closing = stripped.endswith(b"/")
    if self_closing:
        stripped = stripped[:-1]
    index = 0
    length = len(stripped)
    while index < length and stripped[index] not in _ASCII_SPACE:
        index += 1
    raw_name = _decode(stripped[:index], codec, what="标签名")
    if not raw_name:
        raise XmlEditError("XML 标签名为空，未写入任何修改。")
    attrs: list[tuple[str, str]] = []
    while index < length:
        while index < length and stripped[index] in _ASCII_SPACE:
            index += 1
        if index >= length:
            break
        name_start = index
        while index < length and stripped[index] not in b" \t\r\n=":
            index += 1
        name = _decode(stripped[name_start:index], codec, what="属性名")
        while index < length and stripped[index] in _ASCII_SPACE:
            index += 1
        if index >= length or stripped[index] != 61:
            raise XmlEditError("XML 属性格式无法识别，未写入任何修改。")
        index += 1
        while index < length and stripped[index] in _ASCII_SPACE:
            index += 1
        if index >= length or stripped[index] not in (34, 39):
            raise XmlEditError("XML 属性值缺少引号，未写入任何修改。")
        quote = stripped[index]
        index += 1
        value_start = index
        while index < length and stripped[index] != quote:
            index += 1
        if index >= length:
            raise XmlEditError("XML 属性值未闭合，未写入任何修改。")
        value = _unescape(_decode(stripped[value_start:index], codec, what="属性值"))
        index += 1
        attrs.append((name, value))
    return raw_name, dict(attrs), self_closing


def _start_element(
    data: bytes | mmap.mmap, start: int, codec: str, parent: _Open | None
) -> tuple[_Open, bool]:
    end = _tag_end(data, start)
    raw_name, attrs, self_closing = _parse_start(data[start + 1 : end - 1], codec)
    nsmap = dict(parent.nsmap) if parent else {}
    for name, value in attrs.items():
        if name == "xmlns":
            nsmap[""] = value
        elif name.startswith("xmlns:"):
            nsmap[name[6:]] = value
    return (
        _Open(
            raw_name=raw_name,
            tag=_lxml_name(raw_name, nsmap),
            nsmap=nsmap,
        ),
        self_closing,
    )


def _add_text(open_element: _Open, start: int, end: int, data: bytes | mmap.mmap, codec: str):
    if open_element.text_done or start >= end:
        return
    if open_element.ordinary_segments:
        open_element.unsafe = True
        open_element.text_end = end
    else:
        open_element.text_start = start
        open_element.text_end = end
    open_element.ordinary_segments += 1
    text = _decode(data[start:end], codec, what="文本")
    open_element.parts.append(_normalise(text))


def _add_cdata(open_element: _Open, start: int, end: int, data: bytes | mmap.mmap, codec: str):
    if open_element.text_done:
        return
    open_element.unsafe = True
    text = _decode(data[start:end], codec, what="CDATA")
    open_element.parts.append(_normalise(text))


def _finish(open_element: _Open) -> _ScanRow | None:
    if open_element.has_element_child:
        return None
    value = _unescape("".join(open_element.parts)).strip()
    if not value:
        return None
    span = None
    if (
        not open_element.unsafe
        and open_element.ordinary_segments == 1
        and open_element.text_start is not None
        and open_element.text_end is not None
    ):
        span = (open_element.text_start, open_element.text_end)
    return _ScanRow(open_element.tag, value, span)


def scan_rows(data: bytes | mmap.mmap, codec: str):
    """Yield text-leaf rows in document order, mirroring ``iterwalk`` order."""
    index = 0
    length = len(data)
    stack: list[_Open] = []
    while index < length:
        start = data.find(b"<", index)
        if start < 0:
            if stack:
                _add_text(stack[-1], index, length, data, codec)
            break
        if start > index and stack:
            _add_text(stack[-1], index, start, data, codec)
        if data[start : start + 4] == b"<!--":
            end = data.find(b"-->", start + 4)
            if end < 0:
                raise XmlEditError("XML 注释未闭合，未写入任何修改。")
            if stack:
                stack[-1].unsafe = True
                stack[-1].text_done = True
            index = end + 3
        elif data[start : start + 9] == b"<![CDATA[":
            end = data.find(b"]]>", start + 9)
            if end < 0:
                raise XmlEditError("XML CDATA 未闭合，未写入任何修改。")
            if stack:
                _add_cdata(stack[-1], start + 9, end, data, codec)
            index = end + 3
        elif data[start : start + 2] == b"<?":
            end = data.find(b"?>", start + 2)
            if end < 0:
                raise XmlEditError("XML 处理指令未闭合，未写入任何修改。")
            if stack:
                stack[-1].unsafe = True
                stack[-1].text_done = True
            index = end + 2
        elif data[start : start + 2] == b"<!":
            index = _declaration_end(data, start)
        elif data[start : start + 2] == b"</":
            end = _tag_end(data, start)
            if not stack:
                raise XmlEditError("XML 结束标签多余，未写入任何修改。")
            raw_name = _decode(
                data[start + 2 : end - 1].rstrip(), codec, what="结束标签"
            )
            open_element = stack.pop()
            if raw_name != open_element.raw_name:
                raise XmlEditError("XML 标签不匹配，未写入任何修改。")
            row = _finish(open_element)
            if row is not None:
                yield row
            index = end
        else:
            open_element, self_closing = _start_element(
                data, start, codec, stack[-1] if stack else None
            )
            if stack:
                stack[-1].has_element_child = True
                stack[-1].text_done = True
            if not self_closing:
                stack.append(open_element)
            index = _tag_end(data, start)
    if stack:
        raise XmlEditError("XML 结构不完整，未写入任何修改。")


def _replacement_span(
    data: bytes | mmap.mmap, span: tuple[int, int], codec: str, expected: str
) -> tuple[int, int] | None:
    start, end = span
    raw = data[start:end]
    leading = len(raw) - len(raw.lstrip(_ASCII_SPACE))
    trailing = len(raw) - len(raw.rstrip(_ASCII_SPACE))
    value_start = start + leading
    value_end = end - trailing
    if value_start >= value_end:
        return None
    decoded = _unescape(_normalise(_decode(data[value_start:value_end], codec, what="文本")))
    if decoded != expected:
        return None
    return value_start, value_end


def _find_replacements(data, source, changes, rows):
    codec = _codec(data[:1024])
    remaining = dict(changes)
    replacements = []
    with ExitStack() as stack:
        parsed_rows = rows(source)
        scanned_rows = scan_rows(data, codec)
        for iterator in (parsed_rows, scanned_rows):
            close = getattr(iterator, "close", None)
            if close is not None:
                stack.callback(close)
        for parsed, scanned in zip_longest(parsed_rows, scanned_rows, fillvalue=_MISSING):
            if parsed is _MISSING or scanned is _MISSING:
                raise XmlEditError(
                    "无法精确定位该 XML 中的参数位置，未写入任何修改。请改用 XML 源码编辑。"
                )
            row = parsed[2]
            if scanned.tag != row["field"] or scanned.value != row["value"]:
                raise XmlEditError(
                    "无法精确定位该 XML 中的参数位置，未写入任何修改。请改用 XML 源码编辑。"
                )
            key = parsed[0]
            if key not in remaining or scanned.span is None:
                continue
            span = _replacement_span(data, scanned.span, codec, row["value"])
            if span is None:
                continue
            try:
                replacement = _escape(str(remaining[key])).encode(codec)
            except UnicodeEncodeError as exc:
                raise XmlEditError(
                    f"新值包含无法按 {codec} 编码的字符，未写入任何修改。"
                ) from exc
            replacements.append((span[0], span[1], replacement))
            remaining.pop(key)
            if not remaining:
                break
    replacements.sort()
    return replacements, len(remaining)


def _copy_range(source, output, length):
    while length:
        chunk = source.read(min(length, _COPY_CHUNK))
        if not chunk:
            raise XmlEditError("源文件在编辑过程中发生变化，未写入任何修改。")
        output.write(chunk)
        length -= len(chunk)


def _version(stat):
    return stat.st_size, stat.st_mtime_ns, stat.st_ino


def _check_source(source, stream, before):
    if _version(os.fstat(stream.fileno())) != before or _version(source.stat()) != before:
        raise XmlEditError("源文件在编辑过程中发生变化，未写入任何修改。")


def apply_edits(source: Path, changes: dict[str, str], dest: Path, *, rows) -> int:
    """Write ``dest`` with only the requested value bytes changed; return unmatched count."""
    if not changes:
        return 0
    source, dest = Path(source), Path(dest)
    temp = None
    try:
        with source.open("rb") as original:
            before = _version(os.fstat(original.fileno()))
            size = before[0]
            # The two scanners stop after the last match. The untouched bytes
            # are copied in chunks, including the tail that was never parsed.
            if size:
                with mmap.mmap(original.fileno(), 0, access=mmap.ACCESS_READ) as data:
                    replacements, missing = _find_replacements(data, source, changes, rows)
            else:
                replacements, missing = _find_replacements(b"", source, changes, rows)
            _check_source(source, original, before)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(mode="wb", dir=dest.parent, delete=False) as output:
                temp = Path(output.name)
                position = 0
                for start, end, replacement in replacements:
                    if start < position:
                        raise XmlEditError("参数位置重叠，未写入任何修改。")
                    _copy_range(original, output, start - position)
                    output.write(replacement)
                    original.seek(end)
                    position = end
                _copy_range(original, output, size - position)
            _check_source(source, original, before)
        temp.replace(dest)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
    return missing
