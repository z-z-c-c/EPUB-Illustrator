"""Turn plain-text novels into EPUBs for the existing analysis and export pipeline."""

from datetime import datetime, timezone
import re
import unicodedata
import uuid
import zipfile
from xml.sax.saxutils import escape

from epub import MIMETYPE, XHTML


CHINESE_CHAPTER = r'第\s*[0-9零〇一二三四五六七八九十百千万两壹贰叁肆伍陆柒捌玖拾佰仟]+\s*[章节回话]'
CHAPTER_HEADING = re.compile(
    rf'({CHINESE_CHAPTER}|'
    r'chapter\s+(?:[0-9]+|[ivxlcdm]+)|prologue|epilogue|楔子|序章|终章|尾声|番外)'
    r'(?:\s+.+|\s*[:.、—–-]\s*.*?)?',
    re.IGNORECASE,
)
TIGHT_CHAPTER_HEADING = re.compile(
    rf'({CHINESE_CHAPTER})'
    r'[\u3400-\u9fff].*',
)
MARKDOWN_HEADING = re.compile(r'^#{1,6}\s+')
SENTENCE_PUNCTUATION = re.compile(r'[。;]|[!?](?=\s*[^!?\s])|(?<=[A-Za-z0-9])\.$')
CONTENTS_HEADING = re.compile(r'(?:目录|目次|(?:table of )?contents)\s*[:：]?', re.IGNORECASE)
INVALID_XML_TEXT = re.compile(r'[\x00-\x08\x0b\x0e-\x1f\ufffe\uffff]')


def decode(data):
    encodings = ('utf-16',) if data.startswith((b'\xff\xfe', b'\xfe\xff')) else ('utf-8-sig', 'gb18030')
    for encoding in encodings:
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        if not INVALID_XML_TEXT.search(text):
            return text
    raise ValueError('无法读取 TXT。请使用 UTF-8、带 BOM 的 UTF-16 或 GB18030 文本文件。')


def chapter_key(line):
    if len(line) > 100:
        return None
    candidate = unicodedata.normalize('NFKC', line)
    candidate, marked_heading = MARKDOWN_HEADING.subn('', candidate)
    match = CHAPTER_HEADING.fullmatch(candidate) or TIGHT_CHAPTER_HEADING.fullmatch(candidate)
    if match is None:
        return None
    title = candidate[match.end(1):].strip()
    if not marked_heading and SENTENCE_PUNCTUATION.search(title):
        return None
    return re.sub(r'\s+', '', match[1]).casefold()


def split_chapters(text):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        raise ValueError('TXT 中没有找到可插图的正文。')

    headings = {index: key for index, line in enumerate(lines) if (key := chapter_key(line))}
    skipped = set()
    if headings:
        first = next(iter(headings))
        seen = set()
        index = first
        # A leading run of chapter titles followed by a repeated title is a
        # plain-text table of contents. Without that evidence, keep the lines.
        while index in headings:
            key = headings[index]
            if key in seen:
                if len(seen) >= 2 and index + 1 < len(lines) and index + 1 not in headings:
                    skipped.update(range(first, index))
                    if first and CONTENTS_HEADING.fullmatch(unicodedata.normalize('NFKC', lines[first - 1])):
                        skipped.add(first - 1)
                break
            seen.add(key)
            index += 1

    chapters = []
    title = None
    paragraphs = []
    for index, line in enumerate(lines):
        if index in skipped:
            continue
        if index in headings and index + 1 < len(lines) and index + 1 not in headings:
            if title is not None:
                chapters.append((title, paragraphs))
                paragraphs = []
            title = MARKDOWN_HEADING.sub('', line)
        else:
            paragraphs.append(line)
    chapters.append((title or '正文', paragraphs))
    return chapters, title is not None


def write_epub(path, chapters):
    title = '未命名小说'
    identifier = 'urn:uuid:' + str(uuid.uuid4())
    modified = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    nav_items = []
    manifest = []
    spine = []
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('mimetype', MIMETYPE, compress_type=zipfile.ZIP_STORED)
        archive.writestr('META-INF/container.xml',
                         '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                         '<rootfiles><rootfile full-path="EPUB/book.opf" media-type="application/oebps-package+xml"/>'
                         '</rootfiles></container>')
        for number, (heading, paragraphs) in enumerate(chapters, 1):
            chapter_id = f'c{number}'
            name = f'{chapter_id}.xhtml'
            safe_heading = escape(heading)
            blocks = ''.join(f'<p>{escape(paragraph)}</p>\n' for paragraph in paragraphs)
            archive.writestr(f'EPUB/{name}', f'<html xmlns="{XHTML}"><head><title>{safe_heading}</title></head>'
                             f'<body><h1>{safe_heading}</h1>\n{blocks}</body></html>')
            nav_items.append(f'<li><a href="{name}">{safe_heading}</a></li>')
            manifest.append(f'<item id="{chapter_id}" href="{name}" media-type="application/xhtml+xml"/>')
            spine.append(f'<itemref idref="{chapter_id}"/>')
        archive.writestr('EPUB/nav.xhtml',
                         f'<html xmlns="{XHTML}" xmlns:epub="http://www.idpf.org/2007/ops">'
                         '<head><title>目录</title></head><body><nav epub:type="toc"><h1>目录</h1>'
                         f'<ol>{"".join(nav_items)}</ol></nav></body></html>')
        archive.writestr('EPUB/book.opf',
                         '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="book-id">'
                         '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                         f'<dc:identifier id="book-id">{identifier}</dc:identifier><dc:title>{title}</dc:title>'
                         f'<dc:language>und</dc:language><meta property="dcterms:modified">{modified}</meta></metadata>'
                         '<manifest><item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
                         f'{"".join(manifest)}</manifest><spine>{"".join(spine)}</spine></package>')
