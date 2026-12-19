"""Client for local or LAN image scoring services."""
from http.client import HTTPConnection, HTTPSConnection, HTTPException
from ipaddress import ip_address, ip_network
import json
import os
import re
from urllib.parse import urlsplit

DEFAULT_URL = 'http://127.0.0.1:' + os.environ.get('WAIFU_SCORER_PORT', '9934')
NETWORKS = tuple(map(ip_network, ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', 'fc00::/7')))


class Unavailable(Exception):
    pass


def normalize(value):
    if not isinstance(value, str) or len(value) > 400:
        raise ValueError('请填写评分 API 地址。')
    value = value.strip().rstrip('/')
    try:
        parts = urlsplit(value)
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise ValueError('评分 API 地址格式错误。') from None
    if (parts.scheme not in ('http', 'https') or not host or parts.username is not None
            or parts.query or parts.fragment or port == 0 or parts.netloc.endswith(':')
            or not re.fullmatch(r'(/[a-zA-Z0-9._~-]+)*', parts.path)
            or any(ord(c) < 33 or ord(c) > 126 for c in value)):
        raise ValueError('请填写 HTTP 或 HTTPS 服务根地址，不含凭证、查询或锚点。')
    if host != 'localhost':
        try:
            address = ip_address(host)
            if '%' in host or not (address.is_loopback or any(address in net for net in NETWORKS)):
                raise ValueError
        except ValueError:
            raise ValueError('评分服务请使用 localhost、本机回环地址或局域网私有 IP。') from None
    path = re.sub(r'/(score|health)$', '', parts.path)
    return f'{parts.scheme}://{parts.netloc.lower()}{path}'


def valid(value):
    return type(value) in (float, int) and 0 <= value <= 1


def call(url, data=None, mime=None, *, unload=False):
    parts = urlsplit(normalize(url))
    connection = HTTPSConnection if parts.scheme == 'https' else HTTPConnection
    client = connection(parts.hostname, parts.port, timeout=5 if data is None else 180)
    try:
        if unload:
            client.request('POST', parts.path + '/unload', b'')
        elif data is None:
            client.request('GET', parts.path + '/health')
        else:
            client.request('POST', parts.path + '/score', data, {'Content-Type': mime})
        response = client.getresponse()
        if response.status != 200:
            raise Unavailable(f'评分服务返回 HTTP {response.status}，请检查地址及服务日志。')
        result = json.loads(response.read(16384))
        if not isinstance(result, dict):
            raise Unavailable('评分服务返回格式错误。')
        return result
    except (HTTPException, OSError, ValueError) as exc:
        raise Unavailable(f'无法读取评分服务 {parts.netloc} 的响应，请检查连接及配置。') from exc
    finally:
        client.close()


def unload(url):
    if call(url, unload=True).get('unloaded') is not True:
        raise Unavailable('评分服务未确认模型卸载。')


def health(url):
    info = call(url)
    # Lazy-loading services can be reachable with the model unloaded.
    ready = info.get('ready', info.get('state') in ('sleeping', 'ready', 'scoring'))
    if ready is not True or not isinstance(info.get('model'), str) or not info['model'].strip():
        raise Unavailable('评分服务未就绪，请检查模型文件或 /health 接口。')
    return {'model': info['model'][:120], 'ready': True}


def score(folder, filename, url=DEFAULT_URL):
    images = (folder / 'images').resolve()
    if not re.fullmatch(r'[a-f0-9]{32}\.(png|jpg)', filename) or images.parent != folder.resolve():
        raise Unavailable('候选图路径无效。')
    path = (images / filename).resolve()
    if path.parent != images:
        raise Unavailable('候选图路径无效。')
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise Unavailable('无法读取候选图。') from exc
    mime = 'image/png' if filename.endswith('.png') else 'image/jpeg'
    result = call(url, data, mime)
    value = result.get('score', result.get('hq'))
    if not valid(value):
        raise Unavailable('评分服务须返回 0 到 1 之间的 score 或 hq 数值。')
    return value
