#!/usr/bin/env python3
"""Broadcast Atlas's local TVheadend kit. Python 3.9+, standard library only.

Commands:
  setup     Save owner-only settings (hidden password prompt) and print TVheadend lines.
  playlist  Wrap a playlist's HTTP(S) streams as local pipe:// ffmpeg copy commands.
  guide     XMLTV grabber (tv_grab_) for only the channels in the chosen playlist.
  check     Test the TVheadend sign-in and preview what would be sent (sends nothing).
  report    Count active live channel viewing once a minute and report finished hours.

The website never serves pipe:// commands. This file never updates itself and never
starts a subprocess; TVheadend runs it and ffmpeg on your own machine.
"""

import argparse
import contextlib
import datetime
import email.utils
import getpass
import io
import json
import os
import re
import signal
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import warnings
import xml.etree.ElementTree as ET
from dataclasses import dataclass

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

try:
    import pwd
except ImportError:  # pragma: no cover - non-POSIX fallback
    pwd = None

APP_NAME = "tvheadend-broadcastatlas"
VERSION = "1.0.1"
DEFAULT_PLAYLIST = "https://broadcastatlas.com/api/export.m3u?country=US&type=television"
GUIDE = "https://broadcastatlas.com/guide.xml"
REPORT_KEY_URL = "https://broadcastatlas.com/api/v1/report/key"
REPORT_URL = "https://broadcastatlas.com/api/v1/report"
DEFAULT_TVHEADEND = "http://127.0.0.1:9981"
DEFAULT_FFMPEG = "/usr/bin/ffmpeg"

PLAYLIST_LIMIT = 16 * 1024 * 1024
GUIDE_LIMIT = 256 * 1024 * 1024
API_LIMIT = 32 * 1024 * 1024
REPORT_BODY_BYTES = 32 * 1024
REPORT_MAX_ENTRIES = 100
DAY_CHANNEL_CAP_MINUTES = 1440
DAY_TOTAL_CAP_MINUTES = 4320
POLL_SECONDS = 60
MAX_POLL_GAP = 150.0
KEEP_SECONDS = 48 * 3600 - 300
MAX_MERGE_SECONDS = 24 * 3600
CHANNEL_MAP_TTL = 900.0
CHANNEL_MAP_MIN_REFRESH = 300.0

# No file, concat, subfile, data, crypto or other local-input protocols.
PROTOCOLS = "http,https,tcp,tls"
ATTRS = ("tvg-id", "tvg-name", "tvg-logo", "tvg-chno", "group-title")
ATTR = re.compile(r'([\w-]+)="([^"\r\n]*)"')
KEY_RE = re.compile(r"^bar_[A-Za-z0-9_-]{43}$")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
IPTV_ORG_ID_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9_.+-]{0,119})(?:@([A-Za-z0-9_.+-]{1,60}))?$")
SLUG_RE = re.compile(r"^[a-z0-9-]{1,160}$")
INTERNAL_TITLES = frozenset({
    "epggrab", "scan", "keep", "service_mapper", "testing", "test", "auto", "bouquet",
})


class KitError(Exception):
    """Safe fixed error text, never containing credentials or upstream input."""


class SafeArgumentParser(argparse.ArgumentParser):
    """Never echo unrecognized argument values (such as a mistyped password)."""

    def error(self, message):
        raise KitError(
            "Invalid command-line arguments. Passwords are only read at 'setup's hidden prompt; "
            "run with --help for options."
        )


def default_config_path():
    override = os.environ.get("BROADCAST_ATLAS_CONFIG")
    if override:
        return os.path.abspath(override)
    home = os.environ.get("HOME", "")
    if (not home or home == "/") and pwd is not None:
        with contextlib.suppress(KeyError, OSError):
            home = pwd.getpwuid(os.getuid()).pw_dir
    if not home:
        home = os.path.expanduser("~")
    return os.path.abspath(os.path.join(home, ".config", "broadcast-atlas", "settings.json"))


def safe_local_path(value, label="Path"):
    """TVheadend v4.3's spawn_parse_args splits on spaces and has no shell quoting."""
    if (not isinstance(value, str) or not value.startswith("/") or len(value) > 4096
            or any(ord(c) <= 32 or ord(c) == 127 or c in "\"'\\" for c in value)):
        raise KitError(
            f"{label} must be an absolute path without spaces, quotes or backslashes "
            "(TVheadend splits pipe:// commands on spaces)."
        )
    return value


def safe_url(value):
    """One literal spawn_parse_args argument, never an option or URL userinfo."""
    if not isinstance(value, str) or not value or len(value) > 8192:
        return False
    if any(ord(c) <= 32 or ord(c) >= 127 or c in "\"'\\<>`{}|^" for c in value):
        return False
    if re.search(r"%(?![0-9a-fA-F]{2})", value):
        return False
    try:
        parsed = urllib.parse.urlsplit(value)
        port = parsed.port
        return (parsed.scheme in ("http", "https") and bool(parsed.hostname)
                and parsed.username is None and parsed.password is None
                and "%" not in parsed.netloc and not parsed.fragment
                and (port is None or port > 0))
    except ValueError:
        return False


def origin(url):
    if not safe_url(url):
        raise KitError("The address must be a plain HTTP or HTTPS URL without sign-in details.")
    parsed = urllib.parse.urlsplit(url)
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)


class SameOriginRedirect(urllib.request.HTTPRedirectHandler):
    """Do not let an upstream redirect expand the user's chosen destinations."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if origin(newurl) != origin(req.full_url):
            raise KitError("A download redirected to a different origin; nothing was downloaded.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class DigestFirstAuthHandler(urllib.request.HTTPDigestAuthHandler):
    """Prefer HTTP Digest over HTTP Basic when TVheadend offers Digest."""

    handler_order = 490


def fetch(url, limit):
    origin(url)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), SameOriginRedirect())
    try:
        request = urllib.request.Request(url, headers={"User-Agent": f"{APP_NAME}/{VERSION}"})
        with opener.open(request, timeout=30) as response:
            data = response.read(limit + 1)
        if len(data) > limit:
            raise KitError("The download exceeded its size limit.")
        return data
    except (urllib.error.URLError, OSError, ValueError):
        raise KitError("Download failed. Check the address and connection.") from None


def ensure_private_dir(directory):
    if not os.path.isdir(directory):
        os.makedirs(directory, mode=0o700, exist_ok=True)
        os.chmod(directory, 0o700)


def write_owner_only_json(path, payload):
    target = os.path.abspath(path)
    try:
        if os.path.lexists(target) and stat.S_ISLNK(os.lstat(target).st_mode):
            raise KitError("Refusing to write through a symbolic link.")
        ensure_private_dir(os.path.dirname(target))
    except OSError:
        raise KitError("Could not create the private settings directory.") from None
    tmp = f"{target}.tmp.{os.getpid()}"
    try:
        if os.path.lexists(tmp):
            os.unlink(tmp)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            raw = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
            view = memoryview(raw)
            written = 0
            while written < len(raw):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise KitError("Could not write the owner-only file.") from None


def read_owner_only_json(path, required=True):
    target = os.path.abspath(path)
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        if not required:
            return None
        raise KitError("Settings file not found. Run 'setup' first.") from None
    except OSError:
        raise KitError("Could not inspect the settings file.") from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise KitError("Settings file must be a regular file, not a symbolic link.")
    if st.st_mode & 0o077:
        raise KitError("Settings file permissions are too open; run chmod 600 on it.")
    try:
        with open(target, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise KitError("Settings file could not be read.") from None
    if not isinstance(data, dict):
        raise KitError("Settings file is invalid.")
    return data


def remove_if_exists(path):
    target = os.path.abspath(path)
    with contextlib.suppress(FileNotFoundError):
        try:
            if os.path.lexists(target) and not os.path.isdir(target):
                os.unlink(target)
        except OSError:
            raise KitError("Could not clear local reporter state.") from None


def state_path_for(config_path):
    return os.path.abspath(config_path) + ".state"


def lock_path_for(config_path):
    return os.path.abspath(config_path) + ".lock"


def read_hidden_password(prompt="TVheadend password: "):
    """Prompt for a password without terminal echo; refuse if echo cannot be turned off."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            return getpass.getpass(prompt)
    except (getpass.GetPassWarning, EOFError, OSError):
        raise KitError("Could not read the password with terminal echo disabled.") from None


@dataclass(frozen=True)
class Channel:
    attributes: dict
    name: str
    url: str

    @property
    def channel_id(self):
        return self.attributes.get("tvg-id", "")


def parse_playlist(text):
    """Ignore all executable/header directives; keep only known EXTINF metadata.

    Validate a whole entry before emitting anything. A second non-comment line
    invalidates that entry (including a URL split by a hostile newline).
    """
    channels, skipped = [], 0
    metadata, urls = None, []

    def finish():
        nonlocal skipped
        if metadata is None:
            return
        if len(urls) != 1 or not safe_url(urls[0]) or metadata is False:
            skipped += 1
            return
        attrs, name = metadata
        channels.append(Channel(attrs, name, urls[0]))

    for line in text.replace("\r\n", "\n").lstrip("\ufeff").split("\n"):
        if line.startswith("#EXTINF:"):
            finish()
            urls = []
            quoted, delimiter = False, -1
            for i, char in enumerate(line):
                if char == '"':
                    quoted = not quoted
                elif char == "," and not quoted:
                    delimiter = i
                    break
            if delimiter < 0 or any(ord(c) < 32 or ord(c) == 127 for c in line):
                metadata = False
                continue
            attrs = {k: v for k, v in ATTR.findall(line[:delimiter]) if k in ATTRS}
            name = line[delimiter + 1:]
            if not name or any("\\" in v for v in attrs.values()):
                metadata = False
            else:
                metadata = (attrs, name)
        elif line and not line.startswith("#"):
            if metadata is not None:
                urls.append(line)
            else:
                skipped += 1
    finish()
    return channels, skipped


def render_playlist(channels, direct=False, ffmpeg=DEFAULT_FFMPEG):
    ffmpeg_bin = safe_local_path(ffmpeg, "FFmpeg path")
    lines = ["#EXTM3U"]
    for channel in channels:
        if not safe_url(channel.url):
            raise KitError("Cannot wrap an unsafe stream address.")
        attrs = " ".join(f'{key}="{channel.attributes[key]}"' for key in ATTRS if key in channel.attributes)
        number = channel.attributes.get("tvg-chno", "")
        if re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,3})?", number):
            attrs += f' tvh-chnum="{number}"'
        lines.append(f"#EXTINF:-1 {attrs},{channel.name}")
        if direct:
            lines.append(channel.url)
        else:
            lines.append(f"pipe://{ffmpeg_bin} -nostdin -hide_banner -loglevel fatal "
                         f"-protocol_whitelist {PROTOCOLS} -i {channel.url} "
                         "-sn -dn -c copy -mpegts_service_id 1 -f mpegts pipe:1")
    return "\n".join(lines) + "\n"


def filter_guide(data, ids):
    """Filter XMLTV without resolving external entities or retaining a huge tree."""
    if len(data) > GUIDE_LIMIT:
        raise KitError("The guide exceeded its size limit.")
    try:
        text = data.decode("utf-8-sig")
        if "\x00" in text or re.search(r"<!\s*ENTITY\b", text, re.I):
            raise KitError("Guide declarations are unsupported.")
        # Our XMLTV exporter names xmltv.dtd. Allow one external identifier,
        # but never an internal subset (even an empty one) or entity declaration.
        # ElementTree does not load external DTDs; leave the declaration in place
        # so its XML parser still checks the document's structure and prolog.
        declarations = list(re.finditer(r"<!\s*DOCTYPE\b", text, re.I))
        if declarations:
            literal = r'''(?:"[^"<>\[\]]*"|'[^'<>\[\]]*')'''
            plain_doctype = rf"<!DOCTYPE\s+tv\s+(?:SYSTEM\s+{literal}|PUBLIC\s+{literal}\s+{literal})\s*>"
            if len(declarations) != 1 or not re.match(plain_doctype, text[declarations[0].start():]):
                raise KitError("Guide declarations are unsupported.")
        output = io.StringIO()
        output.write('<?xml version="1.0" encoding="UTF-8"?>\n<tv>\n')
        depth, root = 0, None
        for event, element in ET.iterparse(io.StringIO(text), events=("start", "end")):
            if event == "start":
                depth += 1
                if depth == 1:
                    root = element
                    if element.tag != "tv":
                        raise KitError("The guide is not XMLTV.")
                if depth > 32:
                    raise KitError("The guide is nested too deeply.")
            else:
                if depth == 2:
                    key = "id" if element.tag == "channel" else "channel"
                    if element.tag in ("channel", "programme") and element.get(key) in ids:
                        output.write(ET.tostring(element, encoding="unicode"))
                        output.write("\n")
                    root.remove(element)
                depth -= 1
        output.write("</tv>\n")
        return output.getvalue()
    except (UnicodeError, ET.ParseError):
        raise KitError("The guide is not valid UTF-8 XMLTV.") from None


def normalize_channel_id(value):
    """Return a reportable playlist ID or Broadcast Atlas slug, or None if unmatched."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 200:
        return None
    if UUID_RE.fullmatch(cleaned):
        return cleaned
    if cleaned.lower().startswith("m3u_"):
        return None
    match = IPTV_ORG_ID_RE.fullmatch(cleaned)
    if match:
        base = match.group(1)
        if "." in base:
            suffix = base.rsplit(".", 1)[1]
            if len(suffix) == 2 and suffix.isascii() and suffix.isalpha():
                return cleaned
            return None
    if SLUG_RE.fullmatch(cleaned) and any("a" <= c <= "z" for c in cleaned):
        return cleaned
    return None


@dataclass(frozen=True)
class ChannelDirectory:
    matched: dict
    ambiguous: set
    unmatched: set


def build_channel_directory(muxes, services, channels):
    """Map unique enabled channel names to their mux's iptv_epgid."""
    mux_epgid = {}
    for mux in muxes:
        if isinstance(mux, dict) and isinstance(mux.get("uuid"), str):
            mux_epgid[mux["uuid"]] = normalize_channel_id(mux.get("iptv_epgid"))

    service_mux = {}
    for service in services:
        if not isinstance(service, dict) or not isinstance(service.get("uuid"), str):
            continue
        mux_uuid = service.get("multiplex_uuid") or service.get("mux_uuid")
        if isinstance(mux_uuid, str) and mux_uuid:
            service_mux[service["uuid"]] = mux_uuid

    by_name = {}
    for channel in channels:
        if not isinstance(channel, dict) or channel.get("enabled", True) is False:
            continue
        name = channel.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        svc_list = channel.get("services")
        resolved = set()
        if isinstance(svc_list, list) and svc_list:
            for svc_uuid in svc_list:
                mux_uuid = service_mux.get(svc_uuid) if isinstance(svc_uuid, str) else None
                resolved.add(mux_epgid.get(mux_uuid) if mux_uuid else None)
        else:
            resolved.add(None)
        by_name.setdefault(name, []).append(resolved)

    matched, ambiguous, unmatched = {}, set(), set()
    for name, per_channel_sets in by_name.items():
        combined = set().union(*per_channel_sets)
        valid_only = combined - {None}
        if len(per_channel_sets) == 1 and len(combined) == 1 and None not in combined:
            matched[name] = next(iter(valid_only))
        elif len(per_channel_sets) > 1 or len(valid_only) > 1:
            ambiguous.add(name)
        else:
            unmatched.add(name)
    return ChannelDirectory(matched=matched, ambiguous=ambiguous, unmatched=unmatched)


def is_viewer_subscription(entry):
    """True only for a connected viewer streaming a channel (never DVR, EPG, scan or test)."""
    if not isinstance(entry, dict):
        return False
    channel = entry.get("channel")
    hostname = entry.get("hostname")
    if not isinstance(channel, str) or not channel.strip():
        return False
    if not isinstance(hostname, str) or not hostname.strip():
        return False
    if entry.get("dvr"):
        return False
    title = entry.get("title")
    if isinstance(title, str):
        cleaned = title.strip()
        if cleaned.upper().startswith("DVR:") or cleaned.lower() in INTERNAL_TITLES:
            return False
    return True


class TvheadendClient:
    """Bounded same-origin TVheadend JSON client supporting Digest and Basic sign-in."""

    def __init__(self, base_url, username, password):
        self.base_url = base_url.rstrip("/")
        self.base_origin = origin(self.base_url)
        manager = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        if username:
            manager.add_password(None, self.base_url, username, password or "")
        self.digest = DigestFirstAuthHandler(manager)
        self.basic = urllib.request.HTTPBasicAuthHandler(manager)
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            SameOriginRedirect(),
            self.digest,
            self.basic,
        )

    def get_json(self, path, params=None):
        query = f"?{urllib.parse.urlencode(params)}" if params else ""
        url = f"{self.base_url}{path}{query}"
        if origin(url) != self.base_origin:
            raise KitError("Refusing to contact an address outside the configured TVheadend server.")
        self.digest.retried = 0
        self.basic.retried = 0
        request = urllib.request.Request(
            url,
            headers={"Accept": "application/json", "User-Agent": f"{APP_NAME}/{VERSION}"},
        )
        try:
            with self.opener.open(request, timeout=15) as response:
                raw = response.read(API_LIMIT + 1)
            if len(raw) > API_LIMIT:
                raise KitError("TVheadend reply exceeded its size limit.")
            payload = json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as error:
            if error.code in (401, 403):
                raise KitError(
                    "TVheadend rejected the sign-in (401/403). Check the account, password and administrator rights."
                ) from None
            raise KitError(f"TVheadend returned HTTP {error.code}.") from None
        except (urllib.error.URLError, OSError, ValueError, UnicodeError, json.JSONDecodeError):
            raise KitError("Could not reach TVheadend or read its JSON reply.") from None
        if not isinstance(payload, dict):
            raise KitError("TVheadend returned an unexpected JSON shape.")
        return payload

    def paginated_grid(self, path, page_size=500):
        results = []
        start = 0
        for _ in range(400):
            payload = self.get_json(path, {"start": start, "limit": page_size})
            entries = payload.get("entries")
            if not isinstance(entries, list):
                raise KitError("TVheadend grid reply did not include an entries list.")
            if not entries:
                break
            results.extend(item for item in entries if isinstance(item, dict))
            total = payload.get("total", payload.get("totalCount"))
            start += len(entries)
            if isinstance(total, int) and not isinstance(total, bool):
                if start >= total:
                    break
            elif len(entries) < page_size:
                break
        return results

    def load_directory(self):
        muxes = self.paginated_grid("/api/mpegts/mux/grid")
        services = self.paginated_grid("/api/mpegts/service/grid")
        channels = self.paginated_grid("/api/channel/grid")
        return build_channel_directory(muxes, services, channels)

    def subscriptions(self):
        payload = self.get_json("/api/status/subscriptions")
        entries = payload.get("entries")
        if not isinstance(entries, list):
            raise KitError("TVheadend subscriptions reply did not include an entries list.")
        return [item for item in entries if isinstance(item, dict)]


def iso_utc(epoch_seconds):
    dt = datetime.datetime.fromtimestamp(int(epoch_seconds), tz=datetime.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_utc(text):
    if not isinstance(text, str) or not text.endswith("Z"):
        return None
    try:
        dt = datetime.datetime.fromisoformat(text[:-1] + "+00:00")
        return int(dt.timestamp())
    except ValueError:
        return None


def parse_http_date(header_value):
    if not header_value or not isinstance(header_value, str):
        return None
    with contextlib.suppress(TypeError, ValueError, IndexError):
        dt = email.utils.parsedate_to_datetime(header_value)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt.timestamp()
    return None


def parse_retry_after(header_value, now_utc, default_seconds=3600):
    if isinstance(header_value, str):
        stripped = header_value.strip()
        if stripped.isdigit():
            return max(60, min(172800, int(stripped)))
        when = parse_http_date(stripped)
        if when is not None:
            return max(60, min(172800, int(when - now_utc)))
    return default_seconds


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


class ViewingAccumulator:
    """Count whole minutes of real data output per matched channel across UTC hours."""

    def __init__(self):
        self.last_mono = None
        self.previous_subs = {}
        self.hour_buckets = {}
        self.day_reported = {}
        self.unmatched_seconds = 0.0

    @property
    def unmatched_minutes(self):
        return int((self.unmatched_seconds + 1e-6) // 60)

    def has_unknown_viewer_channel(self, subscriptions, directory):
        known = set(directory.matched) | directory.ambiguous | directory.unmatched
        for entry in subscriptions:
            if is_viewer_subscription(entry) and entry["channel"] not in known:
                return True
        return False

    def observe(self, subscriptions, directory, mono_now, utc_now):
        gap_ok = self.last_mono is not None and 0 < (mono_now - self.last_mono) <= MAX_POLL_GAP
        current_subs = {}
        matched_deltas = {}
        unmatched_deltas = {}

        for entry in subscriptions:
            if not is_viewer_subscription(entry):
                continue
            sub_id = entry.get("id")
            sub_start = entry.get("start")
            total_out = entry.get("total_out")
            if not (is_int(sub_id) and is_int(sub_start) and is_int(total_out) and total_out >= 0):
                continue
            channel_name = entry["channel"]
            key = (sub_id, sub_start)
            if key in current_subs:
                prev_recorded = current_subs[key][1]
                if total_out <= prev_recorded:
                    continue
            if gap_ok and key in self.previous_subs:
                prev_mono, prev_out, prev_name = self.previous_subs[key]
                delta = mono_now - prev_mono
                if 0 < delta <= MAX_POLL_GAP and total_out > prev_out and prev_name == channel_name:
                    channel_id = directory.matched.get(channel_name)
                    if channel_id:
                        if delta > matched_deltas.get(channel_id, 0.0):
                            matched_deltas[channel_id] = delta
                    else:
                        if delta > unmatched_deltas.get(channel_name, 0.0):
                            unmatched_deltas[channel_name] = delta
            current_subs[key] = (mono_now, total_out, channel_name)

        self.previous_subs = current_subs
        self.last_mono = mono_now

        for channel_id, delta in matched_deltas.items():
            self._credit_interval(channel_id, utc_now - delta, utc_now)
        for delta in unmatched_deltas.values():
            self.unmatched_seconds += delta

    def _credit_interval(self, channel_id, start_utc, end_utc):
        cursor = start_utc
        while cursor < end_utc - 1e-9:
            hour_start = int(cursor // 3600) * 3600
            slice_end = min(end_utc, hour_start + 3600)
            seconds = max(0.0, slice_end - cursor)
            if seconds > 0:
                bucket = self.hour_buckets.setdefault(hour_start, {})
                bucket[channel_id] = min(3600.0, bucket.get(channel_id, 0.0) + seconds)
            cursor = slice_end

    def harvest_finished_hours(self, utc_now):
        cutoff = utc_now - KEEP_SECONDS
        for old in [h for h in self.hour_buckets if h < cutoff]:
            del self.hour_buckets[old]
        old_days = [d for d in self.day_reported if d < int(cutoff // 86400) * 86400]
        for old_day in old_days:
            del self.day_reported[old_day]

        ready = []
        for hour_start in sorted(h for h in list(self.hour_buckets) if h + 3600 <= utc_now + 1e-6):
            raw_bucket = self.hour_buckets.pop(hour_start)
            day_start = (hour_start // 86400) * 86400
            day_usage = self.day_reported.setdefault(day_start, {"_total": 0})
            candidates = []
            for channel_id, seconds in raw_bucket.items():
                minutes = min(60, int((seconds + 1e-6) // 60))
                if minutes >= 1:
                    candidates.append((channel_id, minutes))
            candidates.sort(key=lambda item: (-item[1], item[0]))

            entries = []
            for channel_id, minutes in candidates:
                if len(entries) >= REPORT_MAX_ENTRIES:
                    break
                remaining_day = DAY_TOTAL_CAP_MINUTES - day_usage["_total"]
                remaining_channel = DAY_CHANNEL_CAP_MINUTES - day_usage.get(channel_id, 0)
                allowed = min(minutes, remaining_day, remaining_channel)
                if allowed >= 1:
                    entries.append({"channel": channel_id, "minutes": allowed})
                    day_usage["_total"] += allowed
                    day_usage[channel_id] = day_usage.get(channel_id, 0) + allowed
            if entries:
                ready.append({
                    "start": iso_utc(hour_start),
                    "end": iso_utc(hour_start + 3600),
                    "entries": entries,
                })
        return ready


def build_report_payload(period_start, period_end, entries, key=None):
    payload = {
        "app": {"name": APP_NAME, "version": VERSION},
        "period": {"start": period_start, "end": period_end},
        "entries": entries,
    }
    if key:
        payload["key"] = key
    return payload


def merge_unsent_hours(unsent_hours):
    """Pop one or more contiguous unsent hours (up to 24h and 32 KiB) into one report."""
    if not unsent_hours:
        return None
    first = unsent_hours.pop(0)
    start_ts = parse_iso_utc(first["start"])
    end_ts = parse_iso_utc(first["end"])
    totals = {item["channel"]: int(item["minutes"]) for item in first["entries"]}

    while unsent_hours:
        candidate = unsent_hours[0]
        cand_start = parse_iso_utc(candidate["start"])
        cand_end = parse_iso_utc(candidate["end"])
        if cand_start is None or cand_end is None or cand_start != end_ts:
            break
        if cand_end - start_ts > MAX_MERGE_SECONDS:
            break
        merged_totals = dict(totals)
        for item in candidate["entries"]:
            merged_totals[item["channel"]] = merged_totals.get(item["channel"], 0) + int(item["minutes"])
        entries = [
            {"channel": ch, "minutes": mins}
            for ch, mins in sorted(merged_totals.items(), key=lambda kv: (-kv[1], kv[0]))[:REPORT_MAX_ENTRIES]
            if mins >= 1
        ]
        probe = build_report_payload(iso_utc(start_ts), iso_utc(cand_end), entries, "bar_" + ("x" * 43))
        if len(json.dumps(probe).encode("utf-8")) > REPORT_BODY_BYTES:
            break
        unsent_hours.pop(0)
        totals = merged_totals
        end_ts = cand_end

    final_entries = [
        {"channel": ch, "minutes": mins}
        for ch, mins in sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))[:REPORT_MAX_ENTRIES]
        if mins >= 1
    ]
    while final_entries:
        probe = build_report_payload(iso_utc(start_ts), iso_utc(end_ts), final_entries, "bar_" + ("x" * 43))
        if len(json.dumps(probe).encode("utf-8")) <= REPORT_BODY_BYTES:
            break
        final_entries.pop()
    if not final_entries:
        return None
    return {"start": iso_utc(start_ts), "end": iso_utc(end_ts), "entries": final_entries}


class BroadcastAtlasReporterClient:
    """POST keys and finished hourly reports directly to broadcastatlas.com."""

    def __init__(self, key_url=REPORT_KEY_URL, report_url=REPORT_URL):
        self.key_url = key_url
        self.report_url = report_url
        self.key_origin = origin(key_url)
        self.report_origin = origin(report_url)
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), SameOriginRedirect())

    def post_json(self, url, expected_origin, payload):
        if origin(url) != expected_origin:
            raise KitError("Refusing to send a report outside broadcastatlas.com.")
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        if len(body) > REPORT_BODY_BYTES:
            return 413, {"error": {"code": "report_too_large"}}, {}
        request = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": f"{APP_NAME}/{VERSION}",
            },
        )
        try:
            with self.opener.open(request, timeout=20) as response:
                raw = response.read(65536)
                headers = {k.lower(): v for k, v in response.headers.items()}
                data = json.loads(raw.decode("utf-8")) if raw else {}
                return response.status, data if isinstance(data, dict) else {}, headers
        except urllib.error.HTTPError as error:
            headers = {k.lower(): v for k, v in error.headers.items()} if error.headers else {}
            data = {}
            with contextlib.suppress(OSError, UnicodeError, json.JSONDecodeError):
                raw = error.read(65536)
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
                if isinstance(parsed, dict):
                    data = parsed
            return error.code, data, headers
        except (urllib.error.URLError, OSError, ValueError, UnicodeError, json.JSONDecodeError):
            return 0, {}, {}


class ReportStateManager:
    """Persist the report key, backoff timer and up to 48h of unsent finished hours."""

    def __init__(self, state_file, test_mode=False):
        self.state_file = os.path.abspath(state_file)
        self.test_mode = bool(test_mode)
        self.key = None
        self.blocked = False
        self.retry_not_before = 0
        self.last_send_slot = None
        self.unanswered = None
        self.unsent_hours = []
        self.server_offset = 0.0
        self._load()

    def _load(self):
        loaded = read_owner_only_json(self.state_file, required=False)
        if not loaded:
            return
        if bool(loaded.get("test_mode")) != self.test_mode:
            return
        key = loaded.get("key")
        if isinstance(key, str) and KEY_RE.fullmatch(key):
            self.key = key
        self.blocked = bool(loaded.get("blocked", False))
        retry = loaded.get("retry_not_before", 0)
        if is_int(retry) and retry >= 0:
            self.retry_not_before = retry
        slot = loaded.get("last_send_slot")
        if is_int(slot):
            self.last_send_slot = slot
        unanswered = loaded.get("unanswered")
        if self._valid_saved_period(unanswered):
            self.unanswered = unanswered
        unsent = loaded.get("unsent_hours")
        if isinstance(unsent, list):
            self.unsent_hours = [item for item in unsent if self._valid_saved_period(item)][:48]

    @staticmethod
    def _valid_saved_period(item):
        if not isinstance(item, dict):
            return False
        if parse_iso_utc(item.get("start")) is None or parse_iso_utc(item.get("end")) is None:
            return False
        entries = item.get("entries")
        if not isinstance(entries, list) or not entries or len(entries) > REPORT_MAX_ENTRIES:
            return False
        return all(
            isinstance(e, dict) and normalize_channel_id(e.get("channel")) == e.get("channel")
            and is_int(e.get("minutes")) and 1 <= e["minutes"] <= DAY_CHANNEL_CAP_MINUTES
            for e in entries
        )

    def save(self):
        write_owner_only_json(self.state_file, {
            "test_mode": self.test_mode,
            "key": self.key,
            "blocked": self.blocked,
            "retry_not_before": int(self.retry_not_before),
            "last_send_slot": self.last_send_slot,
            "unanswered": self.unanswered,
            "unsent_hours": self.unsent_hours[-48:],
        })

    def effective_utc(self, local_utc):
        return local_utc + self.server_offset

    def _update_clock(self, headers, local_utc):
        server_ts = parse_http_date(headers.get("date"))
        if server_ts is not None:
            self.server_offset = server_ts - local_utc

    def prune_expired(self, now_utc):
        cutoff = now_utc - KEEP_SECONDS
        if self.unanswered is not None:
            start_ts = parse_iso_utc(self.unanswered["start"])
            if start_ts is None or start_ts < cutoff:
                self.unanswered = None
        self.unsent_hours = [
            item for item in self.unsent_hours
            if (parse_iso_utc(item["start"]) or 0) >= cutoff
        ][-48:]

    def enqueue_hours(self, finished_hours, now_utc):
        if self.blocked:
            return
        self.unsent_hours.extend(finished_hours)
        self.prune_expired(now_utc)

    def send_if_due(self, client, local_utc):
        now_utc = self.effective_utc(local_utc)
        self.prune_expired(now_utc)
        if self.blocked:
            return "blocked"
        if self.unanswered is None and not self.unsent_hours:
            return "idle"
        slot = int(now_utc // 3600)
        if now_utc < self.retry_not_before or self.last_send_slot == slot:
            return "waiting"

        self.last_send_slot = slot

        if not self.key:
            key_url = f"{client.key_url}?test=1" if self.test_mode else client.key_url
            status, reply, headers = client.post_json(
                key_url, client.key_origin, {"app": {"name": APP_NAME, "version": VERSION}}
            )
            self._update_clock(headers, local_utc)
            now_utc = self.effective_utc(local_utc)
            if status == 200:
                candidate_key = reply.get("key")
                is_test = bool(reply.get("test"))
                if (isinstance(candidate_key, str) and KEY_RE.fullmatch(candidate_key)
                        and is_test == self.test_mode):
                    self.key = candidate_key
                else:
                    self.retry_not_before = int(now_utc) + 3600
                    self.save()
                    return "key_invalid_reply"
            elif status == 403:
                self._mark_blocked()
                return "blocked"
            elif status in (429, 503):
                self.retry_not_before = int(now_utc) + parse_retry_after(headers.get("retry-after"), now_utc)
                self.save()
                return "retry_later"
            else:
                self.retry_not_before = int(now_utc) + 3600
                self.save()
                return "key_deferred"

        self.prune_expired(now_utc)
        if self.unanswered is None:
            self.unanswered = merge_unsent_hours(self.unsent_hours)
        if self.unanswered is None:
            self.save()
            return "idle"

        end_ts = parse_iso_utc(self.unanswered["end"])
        if end_ts is not None and end_ts > now_utc:
            self.save()
            return "waiting"

        payload = build_report_payload(
            self.unanswered["start"],
            self.unanswered["end"],
            self.unanswered["entries"],
            self.key,
        )
        status, reply, headers = client.post_json(client.report_url, client.report_origin, payload)
        self._update_clock(headers, local_utc)
        now_utc = self.effective_utc(local_utc)

        if status == 200:
            returned_key = reply.get("key")
            if isinstance(returned_key, str) and KEY_RE.fullmatch(returned_key):
                self.key = returned_key
            self.unanswered = None
            self.retry_not_before = 0
            self.save()
            return "sent"
        if status == 401:
            self.key = None
            self.retry_not_before = int(now_utc) + 3600
            self.save()
            return "unauthorized"
        if status == 403:
            self._mark_blocked()
            return "blocked"
        error_code = ""
        if isinstance(reply.get("error"), dict) and isinstance(reply["error"].get("code"), str):
            error_code = reply["error"]["code"]
        if status in (400, 409, 413, 415) or (status == 429 and error_code.endswith("_minutes_limit")):
            self.unanswered = None
            self.save()
            return "dropped"
        if status in (429, 503):
            self.retry_not_before = int(now_utc) + parse_retry_after(headers.get("retry-after"), now_utc)
            self.save()
            return "retry_later"
        self.retry_not_before = int(now_utc) + 3600
        self.save()
        return "retry_later"

    def _mark_blocked(self):
        self.blocked = True
        self.unanswered = None
        self.unsent_hours = []
        self.save()


@contextlib.contextmanager
def single_instance_lock(lock_file):
    if fcntl is None:  # pragma: no cover
        yield
        return
    target = os.path.abspath(lock_file)
    try:
        if os.path.lexists(target) and stat.S_ISLNK(os.lstat(target).st_mode):
            raise KitError("Refusing to lock a symbolic link.")
        ensure_private_dir(os.path.dirname(target))
        fd = os.open(target, os.O_WRONLY | os.O_CREAT, 0o600)
    except OSError:
        raise KitError("Could not open the reporter lock file.") from None
    try:
        os.chmod(target, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise KitError("Another report process is already running for this settings file.") from None
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


def load_effective_settings(config_path, require_file=False):
    loaded = read_owner_only_json(config_path, required=require_file) or {}
    playlist = loaded.get("playlist") or DEFAULT_PLAYLIST
    origin(playlist)
    ffmpeg = loaded.get("ffmpeg") or DEFAULT_FFMPEG
    safe_local_path(ffmpeg, "FFmpeg path")
    tvh_url = loaded.get("tvheadend_url") or DEFAULT_TVHEADEND
    origin(tvh_url)
    username = loaded.get("tvheadend_username") if isinstance(loaded.get("tvheadend_username"), str) else ""
    password = loaded.get("tvheadend_password") if isinstance(loaded.get("tvheadend_password"), str) else ""
    return {
        "playlist": playlist,
        "ffmpeg": ffmpeg,
        "tvheadend_url": tvh_url,
        "tvheadend_username": username,
        "tvheadend_password": password,
        "reporting_enabled": bool(loaded.get("reporting_enabled", False)),
        "test_mode": bool(loaded.get("test_mode", False)),
    }


def run_setup(args, script_path=None, python_path=None):
    config_path = safe_local_path(os.path.abspath(args.config), "Settings path")
    resolved_script = safe_local_path(os.path.abspath(script_path or __file__), "Script path")
    resolved_python = safe_local_path(os.path.abspath(python_path or sys.executable or "/usr/bin/python3"), "Python path")
    existing = read_owner_only_json(config_path, required=False) or {}

    playlist = args.playlist or existing.get("playlist") or DEFAULT_PLAYLIST
    origin(playlist)
    ffmpeg = safe_local_path(args.ffmpeg or existing.get("ffmpeg") or DEFAULT_FFMPEG, "FFmpeg path")
    tvh_url = (args.tvheadend or existing.get("tvheadend_url") or DEFAULT_TVHEADEND).rstrip("/")
    origin(tvh_url)

    if args.reporting is not None:
        reporting_enabled = args.reporting == "on"
    else:
        reporting_enabled = bool(existing.get("reporting_enabled", False))

    if args.test_mode is not None:
        test_mode = args.test_mode == "on"
    else:
        test_mode = bool(existing.get("test_mode", False))

    username = args.username if args.username is not None else (existing.get("tvheadend_username") or "")
    if not isinstance(username, str):
        username = ""
    username = username.strip()

    if reporting_enabled and not username:
        raise KitError("Pass --username <account> for your local TVheadend account when turning reporting on.")

    if args.username is not None or (reporting_enabled and not existing.get("tvheadend_password")):
        password = read_hidden_password("TVheadend password: ")
    else:
        password = existing.get("tvheadend_password") if isinstance(existing.get("tvheadend_password"), str) else ""

    if not reporting_enabled or bool(existing.get("test_mode", False)) != test_mode:
        remove_if_exists(state_path_for(config_path))

    settings = {
        "playlist": playlist,
        "ffmpeg": ffmpeg,
        "tvheadend_url": tvh_url,
        "tvheadend_username": username,
        "tvheadend_password": password,
        "reporting_enabled": reporting_enabled,
        "test_mode": test_mode,
    }
    write_owner_only_json(config_path, settings)

    mode_label = (
        "on (test mode: stored as test, never counted)" if (reporting_enabled and test_mode)
        else ("on (live)" if reporting_enabled else "off (run setup with --reporting on to enable)")
    )
    print(f"Settings saved (owner-only 0600): {config_path}")
    print(f"Playlist: {playlist}")
    print(f"TVheadend: {tvh_url}")
    print(f"Ratings reporting: {mode_label}")
    print("")
    print("1. Channels — paste into TVheadend (Configuration > DVB Inputs > Networks > IPTV Automatic Network > URL):")
    print(f"   pipe://{resolved_python} {resolved_script} playlist --config {config_path}")
    print("   Set Maximum # input streams (for example 2) and Re-fetch period (mins) to 1440 (once a day).")
    print("")
    print("2. TV guide — link once into PATH so TVheadend discovers it as an XMLTV grabber:")
    print(f"   ln -sf {resolved_script} /usr/local/bin/tv_grab_broadcastatlas")
    if config_path != default_config_path():
        print(f"   Extra arguments in TVheadend's EPG Grabber Module: --config {config_path}")
    print("")
    print("3. Check TVheadend sign-in and preview (sends nothing):")
    print(f"   {resolved_python} {resolved_script} check --config {config_path}")
    print("")
    print("4. Run the background ratings reporter:")
    print(f"   {resolved_python} {resolved_script} report --config {config_path}")
    return 0


def run_check(args):
    config_path = os.path.abspath(args.config)
    settings = load_effective_settings(config_path, require_file=True)
    if not settings["tvheadend_username"]:
        raise KitError("No TVheadend username is configured. Run 'setup --username <account>' first.")

    tvh = TvheadendClient(
        settings["tvheadend_url"],
        settings["tvheadend_username"],
        settings["tvheadend_password"],
    )
    directory = tvh.load_directory()
    subs = tvh.subscriptions()

    matched_active = []
    unmatched_active = 0
    ignored_non_viewer = 0
    for sub in subs:
        if not is_viewer_subscription(sub):
            ignored_non_viewer += 1
            continue
        channel_id = directory.matched.get(sub["channel"])
        if channel_id:
            matched_active.append(channel_id)
        else:
            unmatched_active += 1

    now_hour = (int(time.time()) // 3600) * 3600
    preview_entries = [
        {"channel": channel_id, "minutes": 1}
        for channel_id in sorted(set(matched_active))[:REPORT_MAX_ENTRIES]
    ]
    key_placeholder = "<test key>" if settings["test_mode"] else "<device report key>"
    preview = build_report_payload(
        iso_utc(now_hour - 3600),
        iso_utc(now_hour),
        preview_entries,
        key_placeholder,
    )
    mode_text = (
        "on (test mode)" if (settings["reporting_enabled"] and settings["test_mode"])
        else ("on (live)" if settings["reporting_enabled"] else "off")
    )
    print(f"TVheadend sign-in: OK ({settings['tvheadend_url']})")
    print(
        f"Channels mapped to Broadcast Atlas IDs: {len(directory.matched)} "
        f"(skipped: {len(directory.ambiguous)} repeated names, {len(directory.unmatched)} without a reportable ID)"
    )
    print(
        f"Active subscriptions now: {len(matched_active)} matched viewer(s), "
        f"{unmatched_active} unmatched viewer(s), {ignored_non_viewer} non-viewer ignored"
    )
    print(f"Ratings reporting in settings: {mode_text}")
    print("Playlist UUIDs are sent as they are. UUIDs from other playlists may not belong to Broadcast Atlas; the server drops unknown or non-public channels.")
    print("Example finished-hour report body (nothing is sent by 'check'):")
    print(json.dumps(preview, indent=2))
    print("Nothing was sent.")
    return 0


def run_report(args, max_polls=None, sleep_fn=time.sleep, mono_fn=time.monotonic, time_fn=time.time):
    config_path = os.path.abspath(args.config)
    settings = load_effective_settings(config_path, require_file=True)
    if not settings["reporting_enabled"]:
        raise KitError("Ratings reporting is off in settings. Run 'setup --reporting on' to enable it.")
    if not settings["tvheadend_username"]:
        raise KitError("No TVheadend username is configured. Run 'setup --username <account>' first.")

    tvh = TvheadendClient(
        settings["tvheadend_url"],
        settings["tvheadend_username"],
        settings["tvheadend_password"],
    )
    reporter_client = BroadcastAtlasReporterClient()
    accumulator = ViewingAccumulator()

    stop_requested = False

    def request_stop(_signum, _frame):
        nonlocal stop_requested
        stop_requested = True

    previous_sigint = signal.getsignal(signal.SIGINT)
    previous_sigterm = signal.getsignal(signal.SIGTERM)
    with single_instance_lock(lock_path_for(config_path)):
        state = ReportStateManager(state_path_for(config_path), test_mode=settings["test_mode"])
        if state.blocked:
            return 0
        try:
            signal.signal(signal.SIGINT, request_stop)
            signal.signal(signal.SIGTERM, request_stop)
        except ValueError:  # pragma: no cover - non-main thread in tests
            pass
        try:
            directory = None
            directory_loaded_mono = -CHANNEL_MAP_TTL
            polls = 0
            while not stop_requested:
                mono_now = mono_fn()
                local_utc = time_fn()
                try:
                    subs = tvh.subscriptions()
                    needs_refresh = (
                        directory is None
                        or (mono_now - directory_loaded_mono) >= CHANNEL_MAP_TTL
                        or (
                            (mono_now - directory_loaded_mono) >= CHANNEL_MAP_MIN_REFRESH
                            and accumulator.has_unknown_viewer_channel(subs, directory)
                        )
                    )
                    if needs_refresh:
                        directory = tvh.load_directory()
                        directory_loaded_mono = mono_now
                    effective_now = state.effective_utc(local_utc)
                    accumulator.observe(subs, directory, mono_now, effective_now)
                except KitError:
                    # TVheadend may be restarting; never crash or retry in a tight loop.
                    effective_now = state.effective_utc(local_utc)

                finished = accumulator.harvest_finished_hours(effective_now)
                if finished:
                    state.enqueue_hours(finished, effective_now)
                    state.save()
                state.send_if_due(reporter_client, local_utc)
                if state.blocked:
                    break

                polls += 1
                if max_polls is not None and polls >= max_polls:
                    break
                for _ in range(POLL_SECONDS):
                    if stop_requested:
                        break
                    sleep_fn(1)
        finally:
            with contextlib.suppress(ValueError):
                signal.signal(signal.SIGINT, previous_sigint)
                signal.signal(signal.SIGTERM, previous_sigterm)
    return 0


def build_parser(default_command=None):
    parser = SafeArgumentParser(description=__doc__)
    commands = ("setup", "playlist", "guide", "report", "check")
    if default_command:
        parser.add_argument("command", nargs="?", default=default_command, choices=commands)
    else:
        parser.add_argument("command", choices=commands)
    parser.add_argument("--config", default=default_config_path(), help="Owner-only settings file path")
    parser.add_argument("--playlist", default=None, help="HTTP(S) playlist address")
    parser.add_argument("--direct", action="store_true", help="Leave stream URLs unwrapped")
    parser.add_argument("--ffmpeg", default=None, help="Local ffmpeg path (default /usr/bin/ffmpeg)")
    parser.add_argument("--tvheadend", default=None, help="Local TVheadend HTTP(S) address")
    parser.add_argument("--username", default=None, help="TVheadend account username (password is prompted)")
    parser.add_argument("--reporting", choices=("on", "off"), default=None, help="Turn ratings reporting on or off")
    parser.add_argument("--test-mode", choices=("on", "off"), default=None, help="Use a Broadcast Atlas test key")
    parser.add_argument("--description", action="store_true")
    parser.add_argument("--version", action="store_true")
    parser.add_argument("--capabilities", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--output", default=None, help="Write guide XMLTV to a file instead of stdout")
    parser.add_argument("--days", type=int, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--offset", type=int, default=None, help=argparse.SUPPRESS)
    return parser


def main(argv=None, prog=None):
    invoked_as = os.path.basename(prog if prog is not None else sys.argv[0])
    raw_args = list(sys.argv[1:] if argv is None else argv)
    is_grabber = invoked_as.startswith("tv_grab_")
    try:
        parser = build_parser(default_command="guide" if is_grabber else None)
        args = parser.parse_args(raw_args)

        if args.command == "guide" or is_grabber:
            if args.description:
                print("Broadcast Atlas (channels in your chosen playlist)")
                return 0
            if args.version:
                print(VERSION)
                return 0
            if args.capabilities:
                print("baseline")
                return 0

        if args.command == "setup":
            return run_setup(args)
        if args.command == "check":
            return run_check(args)
        if args.command == "report":
            return run_report(args)

        settings = load_effective_settings(args.config, require_file=False)
        playlist_url = args.playlist or settings["playlist"]
        ffmpeg_bin = args.ffmpeg or settings["ffmpeg"]
        playlist_text = fetch(playlist_url, PLAYLIST_LIMIT).decode("utf-8-sig")
        channels, skipped = parse_playlist(playlist_text)
        if skipped and not args.quiet:
            print(f"Skipped {skipped} invalid playlist entries.", file=sys.stderr)

        if args.command == "playlist":
            print(render_playlist(channels, args.direct, ffmpeg=ffmpeg_bin), end="")
            return 0

        ids = {channel.channel_id for channel in channels if channel.channel_id}
        xml_out = filter_guide(fetch(GUIDE, GUIDE_LIMIT), ids)
        if args.output:
            with open(args.output, "w", encoding="utf-8") as handle:
                handle.write(xml_out)
        else:
            print(xml_out, end="")
        return 0
    except (KitError, UnicodeError, OSError) as error:
        if isinstance(error, KitError):
            message = str(error)
        elif isinstance(error, UnicodeError):
            message = "The playlist is not UTF-8."
        else:
            message = "Could not write the requested output file."
        print(message, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
