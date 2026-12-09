"""Discover Infrared recordings directly on Kick and copy complete, unencrypted HLS."""
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse
from .core import ArchiveError, allowed_url, request, utcnow, valid_uuid

SITE = "https://infrared-transcripts.pages.dev"
MEDIA_HOSTS = ("kick.com", ".kick.com", ".cloudfront.net")
HEADERS = {"User-Agent": "InfraredArchive/1.0", "Referer": "https://kick.com/"}
DATE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
KICK_CHANNEL = "https://kick.com/api/v2/channels/infrared"
KICK_VIDEOS = KICK_CHANNEL + "/videos"
PUBLIC_VIDEOS = "https://web.kick.com/api/v1/channels/129849/videos"


def kick_json(url, *, playback_id=None):
    options = {"headers": {**HEADERS, "Accept": "application/json"}}
    if playback_id is None:
        if url not in (KICK_CHANNEL, KICK_VIDEOS, PUBLIC_VIDEOS):
            raise ArchiveError("Unexpected Kick metadata endpoint")
    else:
        if not valid_uuid(playback_id) or url != f"https://web.kick.com/api/v1/stream/{playback_id}/playback":
            raise ArchiveError("Unexpected Kick playback endpoint")
        options["headers"]["Content-Type"] = "application/json"
        options.update(method="POST", data=json.dumps({"video_player": {"player": {}},
            "video_session": {}, "user_session": {"non_personalised_ads": True}}).encode())
    status, _, body = request(url, **options)
    if status != 200:
        raise ArchiveError(f"Kick metadata unavailable: HTTP {status}")
    try:
        return json.loads(body)
    except (ValueError, UnicodeError):
        raise ArchiveError("Kick metadata was not JSON") from None


def parse_kick_videos(payload, channel_id):
    """Normalize the channel's public website VOD index, observed 2026-10-20.

    No live/private/deleted/pruned entry is eligible. The completed HLS checks
    remain mandatory later; is_live=false alone does not establish completeness.
    """
    if not isinstance(payload, list):
        raise ArchiveError("Kick video index layout changed")
    rows = {}
    for item in payload:
        if not isinstance(item, dict) or item.get("channel_id") != channel_id:
            raise ArchiveError("Kick video index contains an unexpected channel")
        video = item.get("video")
        if item.get("is_live") is not False or not isinstance(video, dict):
            continue
        if (video.get("status") != "public" or video.get("is_private") is not False
                or video.get("is_pruned") is not False or video.get("deleted_at") is not None):
            continue
        vod_id = video.get("uuid")
        if not valid_uuid(vod_id):
            raise ArchiveError("Kick recording has no valid UUID")
        title = item.get("session_title")
        if not isinstance(title, str) or not title.strip():
            raise ArchiveError("Kick recording has no title")
        started = item.get("start_time") or item.get("created_at")
        try:
            started = datetime.fromisoformat(started.replace("Z", "+00:00"))
            started = (started.replace(tzinfo=timezone.utc) if started.tzinfo is None
                       else started.astimezone(timezone.utc))
        except (AttributeError, TypeError, ValueError):
            raise ArchiveError("Kick recording has no valid start date") from None
        master = item.get("source")
        if not isinstance(master, str):
            raise ArchiveError("Kick recording has no playback source")
        if master:
            check_master(master)
        row = {"id": vod_id, "title": " ".join(title.split()), "date": started.date().isoformat(),
               "started_at": started.isoformat(), "source_provider": "kick", "source_channel_id": channel_id,
               "source_url": f"https://kick.com/infrared/videos/{vod_id}", "master_url": master}
        if vod_id in rows and rows[vod_id] != row:
            raise ArchiveError("Kick index contains conflicting recording IDs")
        rows[vod_id] = row
    return list(rows.values())

def check_master(master):
    if not isinstance(master, str) or not master:
        raise ArchiveError("Kick did not supply a recording playlist")
    allowed_url(master, MEDIA_HOSTS)
    if not urlparse(master).path.endswith(".m3u8"):
        raise ArchiveError("Unsupported Kick playback source")
    return master


def bind_public_recordings(rows, payload, config):
    """Keep the old archive key and bind the current public player by exact channel, time and title."""
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ArchiveError("Kick public recording index layout changed")
    matches = {}
    for item in payload["data"]:
        channel = item.get("channel") or {}
        if channel.get("id") != config["source_channel_id"] or channel.get("slug") != config["source_channel"]:
            raise ArchiveError("Kick public recording channel mismatch")
        if item.get("status") != "public" or item.get("is_live") is not False or not item.get("end_time"):
            continue
        public_id = item.get("id")
        if not valid_uuid(public_id):
            raise ArchiveError("Kick public recording ID is invalid")
        started = datetime.fromisoformat(item["start_time"].replace("Z", "+00:00"))
        if started.tzinfo is None:
            raise ArchiveError("Kick public recording has no time zone")
        key = (started.astimezone(timezone.utc).isoformat(), " ".join(item["title"].split()))
        if key in matches:
            raise ArchiveError("Ambiguous Kick public recording")
        matches[key] = public_id
    bound = []
    claimed = set()
    for row in rows:
        if not row["master_url"]:
            public_id = matches.get((row["started_at"], row["title"]))
            if not public_id:
                continue
            if public_id in claimed:
                raise ArchiveError("Conflicting Kick archive keys for one public recording")
            claimed.add(public_id)
            row["public_vod_id"] = public_id
            row["source_url"] = f"https://kick.com/infrared/videos/{public_id}"
        bound.append(row)
    if rows and not bound:
        raise ArchiveError("No eligible Kick records matched the public recording index")
    return bound


def discover_kick(config):
    channel = kick_json(KICK_CHANNEL)
    if (not isinstance(channel, dict) or channel.get("slug") != "infrared"
            or channel.get("id") != config["source_channel_id"]):
        raise ArchiveError("Kick source channel identity did not match Infrared")
    rows = parse_kick_videos(kick_json(KICK_VIDEOS), config["source_channel_id"])
    if any(not row["master_url"] for row in rows):
        return bind_public_recordings(rows, kick_json(PUBLIC_VIDEOS), config)
    return rows


def read_kick_source(vod, rows):
    # Use this run's public index, never a stale saved or transcript-derived URL.
    matches = [row for row in rows if row["id"] == vod["id"]]
    if len(matches) != 1:
        raise ArchiveError("Recording is absent from Kick's current public completed VOD index")
    row = matches[0]
    if row["master_url"]:
        return row["master_url"]
    public_id = row.get("public_vod_id")
    if not valid_uuid(public_id):
        raise ArchiveError("Missing verified Kick public recording ID")
    playback = kick_json(f"https://web.kick.com/api/v1/stream/{public_id}/playback", playback_id=public_id)
    session = playback.get("video_session") or {}
    if str(session.get("creator_id")) != str(row["source_channel_id"]):
        raise ArchiveError("Kick playback channel mismatch")
    return check_master((playback.get("playback_url") or {}).get("vod"))


def ensure_media_tools():
    if shutil.which("ffmpeg") and shutil.which("ffprobe"):
        return
    # Install only for an actual transfer, after its runtime reservation is saved.
    # Polling and verification runs remain dependency-free.
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise ArchiveError("Install FFmpeg and FFprobe before running media transfer")
    for command in (["sudo", "apt-get", "update", "-qq"],
                    ["sudo", "apt-get", "install", "-y", "--no-install-recommends", "ffmpeg"]):
        result = subprocess.run(command, capture_output=True, timeout=180)
        if result.returncode:
            raise ArchiveError("FFmpeg installation failed on the archive runner")


def page_url(vod_id):
    if not valid_uuid(vod_id):
        raise ArchiveError("Invalid source VOD ID")
    return f"{SITE}/en/kick/infrared/{vod_id}/"


def get_text(url, media=False):
    allowed_url(url, MEDIA_HOSTS if media else ("infrared-transcripts.pages.dev",))
    status, _, body = request(url, headers=HEADERS)
    if status != 200:
        raise ArchiveError(f"Source unavailable: HTTP {status}")
    return body.decode("utf-8")


class Inventory(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = {}
        self.current = None
        self.frames = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in ("li", "tr", "article"):
            self.frames.append({"tag": tag, "text": [], "ids": []})
        if tag == "a":
            href = urljoin(SITE, attrs.get("href", ""))
            match = re.fullmatch(re.escape(SITE) + r"/en/kick/infrared/([0-9a-f-]{36})/?", href)
            if match and valid_uuid(match[1]):
                self.current = match[1]
                self.links.setdefault(self.current, {"id": self.current, "title": "", "date": None,
                                                     "source_url": page_url(self.current)})
                for frame in self.frames:
                    frame["ids"].append(self.current)

    def handle_data(self, text):
        for frame in self.frames:
            frame["text"].append(text)
        if self.current:
            self.links[self.current]["title"] += text

    def handle_endtag(self, tag):
        if tag == "a":
            self.current = None
        if self.frames and self.frames[-1]["tag"] == tag:
            frame = self.frames.pop()
            dates = set(DATE.findall(" ".join(frame["text"])))
            if len(dates) == 1 and len(set(frame["ids"])) == 1:
                self.links[frame["ids"][0]]["date"] = dates.pop()


def parse_inventory(html):
    parser = Inventory()
    parser.feed(html)
    for vod in parser.links.values():
        vod["title"] = " ".join(vod["title"].split())
        dates = DATE.findall(vod["title"])
        if not vod["date"] and len(set(dates)) == 1:
            vod["date"] = dates[0]
    return list(parser.links.values())


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.video = False
        self.h1 = False
        self.title = ""
        self.dates = set()
        self.sources = set()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "video":
            self.video = True
        if tag == "h1":
            self.h1 = True
            self.title = ""
        if (tag == "video" or (tag == "source" and self.video)) and attrs.get("src"):
            self.sources.add(attrs["src"])
        if tag == "time" and attrs.get("datetime"):
            self.dates.update(DATE.findall(attrs["datetime"]))
        if tag == "meta" and (attrs.get("property") == "article:published_time"
                              or attrs.get("name") in ("date", "datePublished")):
            self.dates.update(DATE.findall(attrs.get("content", "")))

    def handle_endtag(self, tag):
        if tag == "video":
            self.video = False
        if tag == "h1":
            self.h1 = False

    def handle_data(self, text):
        if self.h1:
            self.title += text


def read_page(vod):
    parser = Page()
    parser.feed(get_text(page_url(vod["id"])))
    if parser.title.strip():
        vod["title"] = " ".join(parser.title.split())
    if not vod.get("date") and len(parser.dates) == 1:
        vod["date"] = next(iter(parser.dates))
    if len(parser.sources) != 1:
        raise ArchiveError("Source page has absent or ambiguous video")
    master = allowed_url(next(iter(parser.sources)), MEDIA_HOSTS)
    if not urlparse(master).path.endswith(".m3u8"):
        raise ArchiveError("Unsupported source format")
    return master


def eligible_date(value, max_age, today=None):
    if not value:
        return False
    try:
        age = ((today or utcnow().date()) - date.fromisoformat(value)).days
        # A null age limit permits still-accessible older recordings. The worker
        # still requires a fresh Kick listing and a complete, accessible playlist.
        return age >= 0 and (max_age is None or age <= max_age)
    except ValueError:
        return False


def resolve(master):
    text = get_text(master, media=True)
    if not text.startswith("#EXTM3U"):
        raise ArchiveError("Not an HLS playlist")
    if "#EXT-X-STREAM-INF" not in text:
        return master, text
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    variants = []
    for i, line in enumerate(lines[:-1]):
        if line.startswith("#EXT-X-STREAM-INF:"):
            # This implementation requires muxed audio/video, as used by Kick.
            if re.search(r'(?:^|,)AUDIO=', line.split(":", 1)[1]):
                continue
            bandwidth = re.search(r"(?:^|,)BANDWIDTH=(\d+)", line.split(":", 1)[1])
            resolution = re.search(r"RESOLUTION=(\d+)x(\d+)", line)
            if bandwidth and resolution and not lines[i + 1].startswith("#"):
                variants.append((int(resolution[1]) * int(resolution[2]), int(bandwidth[1]),
                                 allowed_url(urljoin(master, lines[i + 1]), MEDIA_HOSTS)))
    if not variants:
        raise ArchiveError("No supported muxed source-quality rendition")
    selected = max(variants)[2]
    return selected, get_text(selected, media=True)


def parse_playlist(text, base):
    if not text.startswith("#EXTM3U") or "#EXT-X-ENDLIST" not in text:
        raise ArchiveError("Live or incomplete source playlist")
    unsupported = {"#EXT-X-KEY", "#EXT-X-BYTERANGE", "#EXT-X-DISCONTINUITY", "#EXT-X-MAP", "#EXT-X-GAP"}
    rows, duration = [], None
    for line in text.splitlines():
        line = line.strip()
        tag = line.partition(":")[0]
        if tag in unsupported:
            if line == "#EXT-X-KEY:METHOD=NONE":
                continue
            if line == "#EXT-X-DISCONTINUITY" and not rows and duration is None:
                continue
            raise ArchiveError(f"Unsupported HLS {tag} before segment {len(rows) + 1}")
        if tag == "#EXT-X-DISCONTINUITY-SEQUENCE" and (rows or not re.fullmatch(r"#EXT-X-DISCONTINUITY-SEQUENCE:[0-9]+", line)):
            raise ArchiveError("Invalid HLS discontinuity sequence")
        if line.startswith("#EXTINF:"):
            duration = float(line.split(":", 1)[1].split(",")[0])
            if not math.isfinite(duration) or not 0 < duration <= 120:
                raise ArchiveError("Invalid segment duration")
        elif line and not line.startswith("#"):
            if duration is None:
                raise ArchiveError("Segment missing duration")
            rows.append({"duration": duration, "url": allowed_url(urljoin(base, line), MEDIA_HOSTS)})
            duration = None
    if not rows or duration is not None:
        raise ArchiveError("Empty or truncated source playlist")
    return rows


def probe_file(path, expected):
    completed = subprocess.run(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
                               capture_output=True, timeout=30)
    if completed.returncode:
        raise ArchiveError("Output media probe failed")
    info = json.loads(completed.stdout)
    streams = {item["codec_type"]: item for item in info["streams"]}
    if not all(kind in streams for kind in ("video", "audio")):
        raise ArchiveError("Output is missing audio or video")
    actual = float(info["format"]["duration"])
    if not math.isfinite(actual) or abs(actual - expected) > max(2, expected * .001):
        raise ArchiveError("Source and output durations differ")
    # Decode short beginning/middle/end samples without a full-stream re-encode.
    for start in (0, max(0, actual / 2 - 3), max(0, actual - 6)):
        sample = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-ss", str(start),
                                 "-i", str(path), "-t", "6", "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-"],
                                capture_output=True, timeout=45)
        if sample.returncode:
            raise ArchiveError("Media sample decode failed")
    return {"duration_seconds": actual, "width": streams["video"]["width"],
            "height": streams["video"]["height"], "audio_codec": streams["audio"]["codec_name"],
            "video_codec": streams["video"]["codec_name"], "sample_decode_passed": True}


def remux_error(process, err, segment, total, path):
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
    err.seek(0, 2)
    err.seek(max(0, err.tell() - 4000))
    detail = err.read().decode('utf-8', 'replace')
    detail = re.sub(r'https?://\S+', '[redacted URL]', detail)
    detail = re.sub(r'[\x00-\x08\x0b-\x1f\x7f]', '', detail)
    exc = ArchiveError(f'Lossless remux exited {process.returncode} at segment {segment}')
    exc.diagnostic = {'stage': 'remux', 'exit_code': process.returncode,
                      'segment_index': segment, 'source_bytes': total,
                      'free_disk_bytes': shutil.disk_usage(path.parent).free,
                      'stderr_tail': detail}
    return exc


def acquire(rows, path, config, gate):
    """Feed checked TS segments to ffmpeg over stdin, retaining one output file."""
    expected = sum(row["duration"] for row in rows)
    if expected > config["max_source_duration_seconds"]:
        raise ArchiveError("Source exceeds YouTube duration limit")
    free = shutil.disk_usage(path.parent).free
    cap = min(config["max_output_bytes"], free - config["disk_reserve_bytes"])
    if cap <= 0:
        raise ArchiveError("Insufficient temporary disk space")
    # Kick's transport packets pass through a pipe. Only the remuxed MP4 uses
    # this disk allowance. Enforce it even when FFmpeg flushes its trailer.
    def limit_output_file():
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
        limit = cap if soft == resource.RLIM_INFINITY else min(soft, cap)
        resource.setrlimit(resource.RLIMIT_FSIZE, (limit, hard))

    def check_output_limit():
        if path.exists() and path.stat().st_size >= cap:
            raise ArchiveError(f"Remuxed output reached the temporary file limit of {cap} bytes")

    digest = hashlib.sha256()
    with tempfile.TemporaryFile() as err:
        process = subprocess.Popen(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-y",
                                    "-protocol_whitelist", "pipe", "-f", "mpegts", "-i", "pipe:0",
                                    "-map", "0:v:0", "-map", "0:a:0", "-c", "copy", "-f", "mp4", str(path)],
                                   stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=err,
                                   preexec_fn=limit_output_file if os.name == "posix" else None)
        total, segment = 0, 0
        try:
            for segment, row in enumerate(rows, 1):
                gate()
                status, _, body = request(row["url"], headers=HEADERS, limit=100_000_000)
                if status != 200 or not body:
                    raise ArchiveError(f"Source segment unavailable: HTTP {status}")
                # Reject HTML/error bodies and unsupported media instead of silently skipping.
                if len(body) < 188 or body[0] != 0x47 or (len(body) > 188 and body[188] != 0x47):
                    raise ArchiveError("Source segment is not MPEG-TS")
                total += len(body)
                check_output_limit()
                if shutil.disk_usage(path.parent).free < config["disk_reserve_bytes"]:
                    raise ArchiveError("Temporary disk reserve reached")
                digest.update(body)
                process.stdin.write(body)
            process.stdin.close()
            returncode = process.wait(timeout=90)
            check_output_limit()
            if returncode:
                raise remux_error(process, err, segment, total, path)
        except BrokenPipeError:
            check_output_limit()
            raise remux_error(process, err, segment, total, path) from None
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
    return {**probe_file(path, expected), "source_sha256": digest.hexdigest(),
            "source_bytes": total, "output_bytes": path.stat().st_size, "segments": len(rows)}
