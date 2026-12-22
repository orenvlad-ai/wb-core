"""WB review attachments. No credentials, redirects, file persistence or model-supplied URLs."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
from http.client import HTTPException
import json
import re
import subprocess
from time import monotonic
from urllib import parse, request


class MediaUnavailable(RuntimeError):
    """The complete set of attachments could not be checked."""


@dataclass(frozen=True)
class ReviewMedia:
    photos: tuple[str, ...] = field(repr=False)
    video: str = field(repr=False)

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps([self.photos, self.video]).encode()).hexdigest()

    @classmethod
    def from_wb(cls, item):
        links = item.get("photoLinks") or []
        video = item.get("video") or {}
        return cls(tuple(str(link.get("fullSize") or "") if isinstance(link, dict) else ""
                         for link in links) if isinstance(links, list) else (),
                   str(video.get("link") or "") if isinstance(video, dict) else "")


def media_fingerprints(sources):
    # Exact WB preview/full-size URLs only. Exclude product thumbnails, avatars
    # and query strings. Never persist a buyer's media URL in a scout report.
    return sorted({hashlib.sha256(src.encode()).hexdigest() for src in sources
                   if isinstance(src, str) and re.fullmatch(
                       r"https://(?:mow-feedback-uuid-\d{2}-cdn-\d{2}\.geobasket|videofeedback\d{2}\.wbbasket)"
                       r"\.ru/[^?#\s]+\.(?:webp|jpg|jpeg|png)", src)})


def wb_media_fingerprints(item):
    sources = [pic.get(key) for pic in (item.get("photoLinks") or []) if isinstance(pic, dict)
               for key in ("fullSize", "miniSize")]
    if isinstance(item.get("video"), dict):
        sources.append(item["video"].get("previewImage"))
    return media_fingerprints(sources)


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _read(url, kind, limit, deadline):
    parsed = parse.urlsplit(url)
    host = (r"mow-feedback-uuid-\d{2}-cdn-\d{2}\.geobasket\.ru" if kind == "photo"
            else r"videofeedback\d{2}\.wbbasket\.ru")
    extension = {"photo": ".webp", "video": ".m3u8", "part": ".ts"}[kind]
    if (parsed.scheme != "https" or not re.fullmatch(host, parsed.netloc)
            or not parsed.path.endswith(extension) or parsed.query or parsed.fragment):
        raise MediaUnavailable("wb_media_unsupported")
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise MediaUnavailable("wb_media_timeout")
    with request.build_opener(_NoRedirect).open(url, timeout=min(8, remaining)) as response:
        data = response.read(limit + 1)
    if not data or len(data) > limit:
        raise MediaUnavailable("wb_media_size")
    return data


def _frames(url, deadline):
    playlist = _read(url, "video", 65536, deadline).decode("utf-8")
    parts = [parse.urljoin(url, line.strip()) for line in playlist.splitlines()
             if line.strip() and not line.startswith("#")]
    if (not playlist.startswith("#EXTM3U") or "#EXT-X-KEY" in playlist or
            "#EXT-X-ENDLIST" not in playlist or not 1 <= len(parts) <= 16):
        raise MediaUnavailable("wb_video_playlist")
    # Feed only validated segments to the decoder. It never opens a URL or a file.
    source = bytearray()
    for part in parts:
        source.extend(_read(part, "part", min(9_000_000, 32_000_000 - len(source)), deadline))
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-threads", "1",
         "-protocol_whitelist", "pipe", "-f", "mpegts", "-i", "pipe:0",
         "-vf", "fps=1/3:round=up,scale=512:512:force_original_aspect_ratio=decrease",
         "-frames:v", "10", "-an", "-threads", "1", "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1"],
        input=source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15, check=True,
    )
    end = b"\xff\xd9"
    frames = [frame + end for frame in result.stdout.split(end) if frame]
    if not frames or any(not frame.startswith(b"\xff\xd8") for frame in frames):
        raise MediaUnavailable("wb_video_decode")
    return frames


def load_images(refs: ReviewMedia, *, photo_count: int, video_count: int) -> list[dict]:
    """All or nothing. An unreadable attachment must not become a text-only vote."""
    if (not isinstance(refs, ReviewMedia) or len(refs.photos) != photo_count
            or int(bool(refs.video)) != video_count or photo_count > 10):
        raise MediaUnavailable("wb_media_missing")
    deadline = monotonic() + 40
    images = []
    def append(data, fmt):
        if sum(len(x["image_url"]) for x in images) + 4 * ((len(data) + 2) // 3) > 16_000_000:
            raise MediaUnavailable("wb_media_size")
        images.append({"type": "input_image", "detail": "auto",
                       "image_url": f"data:image/{fmt};base64," + base64.b64encode(data).decode("ascii")})

    try:
        for link in refs.photos:
            image = _read(link, "photo", 9_000_000, deadline)
            if (len(image) < 26 or image[:4] != b"RIFF" or image[8:12] != b"WEBP"
                    or int.from_bytes(image[4:8], "little") != len(image) - 8
                    or image[12:16] not in (b"VP8 ", b"VP8L", b"VP8X")
                    or not 5 <= int.from_bytes(image[16:20], "little") <= len(image) - 20):
                raise MediaUnavailable("wb_media_format")
            append(image, "webp")
        if refs.video:
            for frame in _frames(refs.video, deadline):
                append(frame, "jpeg")
    except MediaUnavailable:
        raise
    except (OSError, ValueError, subprocess.SubprocessError, HTTPException):
        raise MediaUnavailable("wb_media_unavailable") from None
    return images
