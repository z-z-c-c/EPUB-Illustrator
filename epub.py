import html.entities
import posixpath
import re
import zipfile
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit
from xml.dom import Node, minidom
from xml.parsers.expat import ExpatError


XHTML = 'http://www.w3.org/1999/xhtml'
MIMETYPE = b'application/epub+zip'
XML_BUILTINS = {'amp', 'lt', 'gt', 'apos', 'quot'}
TEXT_BLOCKS = {'p', 'li', 'blockquote', 'div', 'section'}
IGNORED_BLOCKS = {'nav', 'script', 'style', 'figure'}
BLOCK_FORMAT = 3


def parse_xml(data):
    if re.search(br'<!ENTITY\s', data, re.IGNORECASE):
        raise ValueError('EPUB 内含自定义 XML 实体。')
    try:
        return minidom.parseString(data)
    except ExpatError as error:
        if 'undefined entity' not in str(error):
            raise
        def replace(match):
            name = match[1].decode('ascii')
            code = html.entities.name2codepoint.get(name)
            return f'&#{code};'.encode('ascii') if code and name not in XML_BUILTINS else match[0]
        return minidom.parseString(re.sub(br'&([a-zA-Z][a-zA-Z0-9]+);', replace, data))


def elements(root, name):
    return list(root.getElementsByTagNameNS('*', name))


def plain(node, *, legacy=False):
    if node.nodeType in (Node.TEXT_NODE, Node.CDATA_SECTION_NODE):
        return node.data
    if node.nodeType == Node.ELEMENT_NODE:
        if node.localName in {'script', 'style', 'rt', 'rp'}:
            return ''
        if node.localName == 'br' and not legacy:
            return ' '
    return ''.join(plain(child, legacy=legacy) for child in node.childNodes)


def resolve(name, href):
    parsed = urlsplit(href)
    path = unquote(parsed.path)
    if parsed.scheme or parsed.netloc or path.startswith('/') or '\\' in path:
        raise ValueError('EPUB 内部引用路径无效。')
    target = posixpath.normpath(posixpath.join(posixpath.dirname(name), path)) if path else name
    if target == '..' or target.startswith('../'):
        raise ValueError('EPUB 内部引用超出书包。')
    return target


def package(archive):
    if archive.getinfo('mimetype').file_size != len(MIMETYPE) or archive.read('mimetype') != MIMETYPE:
        raise ValueError('文件不是 EPUB。')
    entries = archive.infolist()
    if sum(item.file_size for item in entries) > 450 * 1024 * 1024:
        raise ValueError('EPUB 解包后的大小超过 450 MB。')
    if len({item.filename for item in entries}) != len(entries):
        raise ValueError('EPUB 有重复的资源路径。')
    if any(item.flag_bits & 1 for item in entries):
        raise ValueError('EPUB 包含加密资源。')
    container = parse_xml(archive.read('META-INF/container.xml'))
    roots = elements(container, 'rootfile')
    if len(roots) != 1:
        raise ValueError('当前版本支持单一书包的 EPUB。')
    opf = roots[0].getAttribute('full-path')
    doc = parse_xml(archive.read(opf))
    manifest = elements(doc, 'manifest')[0]
    spine = elements(doc, 'spine')[0]
    if any(plain(n).strip() == 'pre-paginated' for n in elements(doc, 'meta')
           if n.getAttribute('property') == 'rendition:layout'):
        raise ValueError('当前版本支持可重排文字版 EPUB。')
    items = {n.getAttribute('id'): n for n in elements(manifest, 'item')}
    if 'META-INF/encryption.xml' in archive.namelist():
        encryption = parse_xml(archive.read('META-INF/encryption.xml'))
        for item in elements(encryption, 'EncryptionMethod'):
            if item.getAttribute('Algorithm') not in {'http://www.idpf.org/2008/embedding',
                                                       'http://ns.adobe.com/pdf/enc#RC'}:
                raise ValueError('当前版本支持无 DRM 的 EPUB。')
    return opf, doc, manifest, spine, items


def toc(archive, opf, spine, items):
    titles = {}
    for item in items.values():
        if 'nav' not in item.getAttribute('properties').split():
            continue
        path = resolve(opf, item.getAttribute('href'))
        for nav in elements(parse_xml(archive.read(path)), 'nav'):
            if 'toc' not in nav.getAttributeNS('http://www.idpf.org/2007/ops', 'type').split():
                continue
            for link in elements(nav, 'a'):
                href = link.getAttribute('href')
                if href and not urlsplit(href).scheme:
                    titles[resolve(path, href), unquote(urlsplit(href).fragment)] = plain(link).strip()
    if not titles and spine.getAttribute('toc') in items:
        path = resolve(opf, items[spine.getAttribute('toc')].getAttribute('href'))
        for point in elements(parse_xml(archive.read(path)), 'navPoint'):
            children = {child.localName: child for child in point.childNodes if child.nodeType == Node.ELEMENT_NODE}
            if 'content' in children and 'navLabel' in children:
                href = children['content'].getAttribute('src')
                if href and not urlsplit(href).scheme:
                    titles[resolve(path, href), unquote(urlsplit(href).fragment)] = plain(children['navLabel']).strip()
    return titles


def blocks(doc, *, block_format=BLOCK_FORMAT):
    body = elements(doc, 'body')[0]
    result = []
    legacy = block_format == 1
    containers = TEXT_BLOCKS | {'article'} if block_format >= 3 else TEXT_BLOCKS
    boundaries = containers | {'h1', 'h2', 'h3'}

    def append(anchor, raw):
        text = ' '.join(raw.split())
        if text:
            result.append((anchor, text))

    def walk(node):
        if node.nodeType != Node.ELEMENT_NODE or node.localName in IGNORED_BLOCKS:
            return
        if node.localName in containers or (node is body and not legacy):
            nested = node is body or any(elements(node, tag) for tag in boundaries)
            if not nested:
                append(node, plain(node, legacy=legacy))
                return
            if not legacy:
                run = []
                for child in node.childNodes:
                    boundary = child.nodeType == Node.ELEMENT_NODE and (
                        child.localName in IGNORED_BLOCKS or child.localName in boundaries
                        or any(elements(child, tag) for tag in boundaries))
                    if boundary:
                        if run:
                            append(run[-1], ''.join(map(plain, run)))
                            run.clear()
                        walk(child)
                    elif child.nodeType != Node.COMMENT_NODE:
                        run.append(child)
                if run:
                    append(run[-1], ''.join(map(plain, run)))
                return
        for child in node.childNodes:
            walk(child)
    walk(body)
    return result


def descendants(node):
    for child in node.childNodes:
        yield child
        yield from descendants(child)


def inspect(path):
    with zipfile.ZipFile(path) as archive:
        opf, doc, _, spine, items = package(archive)
        title_tags = elements(doc, 'title')
        title = plain(title_tags[0]).strip() if title_tags else '未命名小说'
        titles = toc(archive, opf, spine, items)
        chapters = []
        seen = set()
        for link in elements(spine, 'itemref'):
            item = items[link.getAttribute('idref')]
            if (link.getAttribute('linear') == 'no' or 'nav' in item.getAttribute('properties').split()
                    or item.getAttribute('media-type') not in {'application/xhtml+xml', 'text/html'}
                    or 'rendition:layout-pre-paginated' in link.getAttribute('properties').split()):
                continue
            file = resolve(opf, item.getAttribute('href'))
            if file in seen:
                continue
            seen.add(file)
            document = parse_xml(archive.read(file))
            if not elements(document, 'body'):
                continue
            body = elements(document, 'body')[0]
            epub_type = set(body.getAttributeNS('http://www.idpf.org/2007/ops', 'type').split())
            if epub_type.intersection({'cover', 'titlepage', 'copyright-page', 'toc', 'frontmatter', 'backmatter'}):
                continue
            order = {id(node): i for i, node in enumerate(descendants(body), 1)}
            headings = elements(document, 'h1') or elements(document, 'h2')
            chapter_title = titles.get((file, '')) or (plain(headings[0]).strip() if headings else '')
            boundaries = [(0, chapter_title)]
            for node in elements(body, '*'):
                anchor = node.getAttribute('id')
                if anchor and (file, anchor) in titles:
                    boundaries.append((order[id(node)], titles[file, anchor]))
            current = 0
            start = len(chapters)
            for block_index, (node, text) in enumerate(blocks(document)):
                while current + 1 < len(boundaries) and boundaries[current + 1][0] <= order[id(node)]:
                    current += 1
                chapter_key = (file, current)
                if len(chapters) == start or chapters[-1]['key'] != chapter_key:
                    chapters.append({'key': chapter_key, 'title': boundaries[current][1] or f'第 {len(chapters)+1} 章',
                                     'paragraphs': []})
                paragraphs = chapters[-1]['paragraphs']
                paragraphs.append({'id': f'c{len(chapters)}p{len(paragraphs)+1}', 'file': file,
                                   'block': block_index, 'text': text})
        if not chapters:
            raise ValueError('EPUB 中没有找到可插图的正文。')
        for chapter in chapters:
            del chapter['key']
        return {'title': title, 'chapters': chapters, 'block_format': BLOCK_FORMAT}


def export(source, destination, book, selections, asset_id, check_cancel=lambda: None):
    anchors = {p['id']: p for chapter in book['chapters'] for p in chapter['paragraphs']}
    edits = {}
    for scene, image, media in selections:
        anchor = anchors[scene['anchor']]
        edits.setdefault(anchor['file'], []).append((anchor, scene, image, media))
    temp = Path(destination).with_suffix('.tmp')
    try:
        with zipfile.ZipFile(source) as archive, zipfile.ZipFile(temp, 'w', zipfile.ZIP_DEFLATED) as new:
            opf, doc, manifest, _, items = package(archive)
            manifest_ids = set(items)
            new.writestr('mimetype', MIMETYPE, compress_type=zipfile.ZIP_STORED)
            if edits:
                for file, changes in edits.items():
                    content = parse_xml(archive.read(file))
                    targets = blocks(content, block_format=book.get('block_format', 1))
                    for anchor, scene, image, media in changes:
                        check_cancel()
                        node, text = targets[anchor['block']]
                        if text != anchor['text']:
                            raise ValueError('插图定位与原文不一致。')
                        extension = '.png' if media == 'image/png' else '.jpg'
                        resource = f'epub-illustrations-{asset_id}/{scene["id"]}{extension}'
                        internal = resolve(opf, resource)
                        if internal in archive.namelist():
                            raise ValueError('原书已有同名插图资源。')
                        image_id = f'illustrator-{asset_id}-{scene["id"]}'
                        while image_id in manifest_ids:
                            image_id += '-new'
                        manifest_ids.add(image_id)
                        qname = f'{manifest.prefix}:item' if manifest.prefix else 'item'
                        item = doc.createElementNS(manifest.namespaceURI, qname)
                        for key, value in {'id': image_id, 'href': resource, 'media-type': media}.items():
                            item.setAttribute(key, value)
                        manifest.appendChild(item)
                        new.write(image, internal)
                        parent = node if node.localName == 'li' else node.parentNode
                        prefix = f'{parent.prefix}:' if parent.prefix else ''
                        tag = 'div' if doc.documentElement.getAttribute('version').startswith('2') else 'figure'
                        container = content.createElementNS(XHTML, prefix + tag)
                        if parent.namespaceURI != XHTML and not prefix:
                            container.setAttribute('xmlns', XHTML)
                        container.setAttribute('style', 'margin: 1em 0; text-align: center;')
                        picture = content.createElementNS(XHTML, prefix + 'img')
                        picture.setAttribute('src', quote(posixpath.relpath(internal, posixpath.dirname(file) or '.')))
                        picture.setAttribute('alt', scene['title'])
                        picture.setAttribute('style', 'max-width: 100%; height: auto;')
                        container.appendChild(picture)
                        # Lists contain list items only. Keep a figure anchored to a list item inside it.
                        if node.localName == 'li':
                            node.appendChild(container)
                        else:
                            parent.insertBefore(container, node.nextSibling)
                    new.writestr(file, content.toxml(encoding='utf-8'))
                new.writestr(opf, doc.toxml(encoding='utf-8'))
            for item in archive.infolist():
                check_cancel()
                if item.filename != 'mimetype' and (not edits or item.filename not in {*edits, opf}):
                    new.writestr(item.filename, archive.read(item))
        check_cancel()
        with zipfile.ZipFile(temp) as check:
            if check.testzip():
                raise ValueError('导出的 EPUB 完整性检查失败。')
        check_cancel()
        temp.replace(destination)
    finally:
        if temp.exists():
            temp.unlink()
