"""Оценка битрейта HLS-потока по его сегментам.

ffmpeg не сообщает битрейт для HLS-входа (Stream #0:0 … bitrate: N/A), а
icy-br у HLS нет — поэтому график «Network Throughput» для m3u8 оставался
пустым. Оценщик раз в цикл читает вариантный плейлист и скачивает свежий
завершённый сегмент: битрейт = байты_сегмента * 8 / EXTINF-длительность.
Это фактический медиабитрейт потока (аналог payload bitrate для MP3),
объём скачивания — примерно как у обычного слушателя HLS.
"""

import asyncio
from typing import Callable, Optional
from urllib.parse import urljoin

import aiohttp


def _first_variant_url(playlist_text, base_url):
    """URL первого варианта мастер-плейлиста (или None для медиа-плейлиста)."""
    lines = playlist_text.splitlines()
    for i, line in enumerate(lines):
        if line.strip().startswith("#EXT-X-STREAM-INF"):
            for nxt in lines[i + 1:]:
                nxt = nxt.strip()
                if nxt and not nxt.startswith("#"):
                    return urljoin(base_url, nxt)
    return None


def _parse_segments(playlist_text, base_url):
    """[(абсолютный URL сегмента, длительность EXTINF)] медиа-плейлиста."""
    segments = []
    duration = None
    for line in playlist_text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            try:
                duration = float(line[len("#EXTINF:"):].split(",")[0])
            except ValueError:
                duration = None
        elif line and not line.startswith("#"):
            if duration is not None:
                segments.append((urljoin(base_url, line), duration))
                duration = None
    return segments


class HlsBitrateEstimator:
    """Периодическая оценка битрейта (kbps) HLS-потока."""

    def __init__(self, poll_interval_sec: float = 3.0):
        self._poll_interval = poll_interval_sec
        self._callback: Optional[Callable[[float], None]] = None
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self._last_segment_url: Optional[str] = None

    def on_data(self, callback: Callable[[float], None]) -> None:
        self._callback = callback

    async def start(self, url: str) -> None:
        if self._running:
            return
        self._running = True
        self._last_segment_url = None
        self._task = asyncio.create_task(self._loop(url))

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self, url: str) -> None:
        timeout = aiohttp.ClientTimeout(total=30)
        playlist_url = url
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                while self._running:
                    try:
                        kbps, playlist_url = await self._measure_once(
                            session, playlist_url)
                        if kbps and self._callback:
                            self._callback(kbps)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        print(f"[HLS bitrate] {exc}")
                    await asyncio.sleep(self._poll_interval)
        except asyncio.CancelledError:
            pass

    async def _measure_once(self, session, playlist_url):
        """Возвращает (kbps или None, актуальный URL плейлиста)."""
        async with session.get(playlist_url) as resp:
            text = await resp.text()
        if "#EXT-X-STREAM-INF" in text:
            variant = _first_variant_url(text, playlist_url)
            if not variant:
                return None, playlist_url
            playlist_url = variant
            async with session.get(playlist_url) as resp:
                text = await resp.text()

        segments = _parse_segments(text, playlist_url)
        if not segments:
            return None, playlist_url
        seg_url, duration = segments[-1]  # свежий завершённый сегмент
        if seg_url == self._last_segment_url:
            return None, playlist_url  # плейлист ещё не обновился — ждём

        total = 0
        async with session.get(seg_url) as resp:
            async for chunk in resp.content.iter_chunked(65536):
                total += len(chunk)
        self._last_segment_url = seg_url
        if duration <= 0 or total == 0:
            return None, playlist_url
        return (total * 8) / duration / 1000.0, playlist_url
