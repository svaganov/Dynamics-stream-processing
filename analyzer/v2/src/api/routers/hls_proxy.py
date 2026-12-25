"""Same-origin HLS-прокси для браузерной подслушки m3u8.

hls.js тянет плейлисты и сегменты fetch/XHR: если CDN не отдаёт
Access-Control-Allow-Origin, подслушка в браузере невозможна (анализ при
этом работает — ffmpeg на бэкенде CORS не подчиняется). Прокси отдаёт те же
данные от origin анализатора; URI внутри плейлистов (варианты, сегменты,
ключи EXT-X-KEY/EXT-X-MAP) переписываются на проксированные абсолютные
адреса, чтобы hls.js ходил только через прокси.

Использование: /api/hls-proxy?url=<url-encoded исходный http(s) URL>.
"""

from urllib.parse import quote, urljoin

import aiohttp
from fastapi import APIRouter, Query
from fastapi.responses import Response

router = APIRouter()

_M3U8_TYPES = ("application/vnd.apple.mpegurl", "application/x-mpegurl",
               "audio/mpegurl", "application/mpegurl")


def _proxy_url(absolute_url):
    return "/api/hls-proxy?url=" + quote(absolute_url, safe="")


def _rewrite_playlist(text, base_url):
    """URI всех вложений плейлиста -> проксированные абсолютные URL."""
    out = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            out.append(line)
        elif stripped.startswith("#"):
            if 'URI="' in stripped:
                prefix, rest = stripped.split('URI="', 1)
                uri, suffix = rest.split('"', 1)
                line = (prefix + 'URI="'
                        + _proxy_url(urljoin(base_url, uri)) + '"' + suffix)
            out.append(line)
        else:
            out.append(_proxy_url(urljoin(base_url, stripped)))
    return "\n".join(out)


@router.get("/api/hls-proxy")
async def hls_proxy(url: str = Query(...)):
    if not url.lower().startswith(("http://", "https://")):
        return Response(status_code=400, content="only http(s) URLs")
    timeout = aiohttp.ClientTimeout(total=30)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    return Response(status_code=resp.status,
                                    content="upstream responded {}".format(resp.status))
                content_type = resp.headers.get("Content-Type", "")
                is_playlist = (url.split("?")[0].lower().endswith(".m3u8")
                               or any(t in content_type for t in _M3U8_TYPES))
                data = await resp.read()
                if is_playlist:
                    text = data.decode("utf-8", errors="replace")
                    return Response(
                        content=_rewrite_playlist(text, str(resp.url)),
                        media_type="application/vnd.apple.mpegurl")
                return Response(
                    content=data,
                    media_type=content_type.split(";")[0] or "application/octet-stream")
    except Exception as exc:
        return Response(status_code=502, content=str(exc))
