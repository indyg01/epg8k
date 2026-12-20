#!/usr/bin/env python3
"""
AED-style dummy EPG generator.

Reads an M3U playlist, finds the "event" channels listed in config.toml
(one [[group]] section per provider/sport group), pulls the event title and
start time out of the channel NAME with a regex, and writes an XMLTV file
with a timed programme for each channel.

  - Each group has its own `timezone` (the zone the times in the names are in).
  - [output] timezone is the single zone the XMLTV file is written in.
  - Channel ids are built from something stable (tvg-id / tvg-chno / stream id),
    never from the name, so you only map each channel once in your editor.

Requires Python 3.11+ (standard library only).
Usage:  python aed.py [config.toml]
Env:    M3U_URL  overrides [source] m3u (keeps credentials out of the repo)
"""
import gzip
import os
import re
import sys
import tomllib
import urllib.error
import urllib.request
from datetime import date, datetime, time, timedelta
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

# Abbreviations that may appear in channel names (used if the regex captures `tz`).
TZ_ABBR = {
    "ET": "America/New_York", "EST": "America/New_York", "EDT": "America/New_York",
    "CT": "America/Chicago", "CST": "America/Chicago", "CDT": "America/Chicago",
    "MT": "America/Denver", "MST": "America/Denver", "MDT": "America/Denver",
    "PT": "America/Vancouver", "PST": "America/Vancouver", "PDT": "America/Vancouver",
    "UTC": "UTC", "GMT": "UTC", "UK": "Europe/London", "BST": "Europe/London",
}
MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}

ATTR = re.compile(r'([\w-]+)="([^"]*)"')


# ----------------------------------------------------------------- M3U ----
def read_source(src):
    if src.startswith(("http://", "https://")):
        ua = os.environ.get("M3U_UA") or "VLC/3.0.20 LibVLC/3.0.20"
        req = urllib.request.Request(src, headers={"User-Agent": ua})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            sys.exit(f"Provider refused the request (HTTP {e.code}). "
                     "If a browser can open the link but GitHub can't, the provider "
                     "is probably blocking GitHub's servers.")
        except urllib.error.URLError as e:
            sys.exit(f"Could not reach the provider: {e.reason}")
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        return raw.decode("utf-8", errors="replace")
    with open(src, encoding="utf-8", errors="replace") as f:
        return f.read()


def parse_m3u(text):
    """Yield dicts: name, group, tvg_id, chno, url."""
    channels, pending = [], None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF"):
            attrs = dict(ATTR.findall(line))
            last_q = line.rfind('"')
            tail = line[last_q + 1:] if last_q != -1 else line
            name = tail.split(",", 1)[1].strip() if "," in tail else attrs.get("tvg-name", "")
            pending = {
                "name": name or attrs.get("tvg-name", ""),
                "group": attrs.get("group-title", ""),
                "tvg_id": attrs.get("tvg-id", ""),
                "chno": attrs.get("tvg-chno", ""),
            }
        elif line and not line.startswith("#") and pending:
            pending["url"] = line
            channels.append(pending)
            pending = None
    return channels


# --------------------------------------------------------------- parsing --
def parse_clock(s):
    """'7:00 PM', '7pm', '19:00' -> datetime.time or None."""
    m = re.fullmatch(r"\s*(\d{1,2})(?::(\d{2}))?\s*([ap])?\.?m?\.?\s*", s, re.I)
    if not m:
        return None
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
    if ap == "p" and h < 12:
        h += 12
    elif ap == "a" and h == 12:
        h = 0
    if h > 23 or mi > 59:
        return None
    return time(h, mi)


def parse_date(s, today):
    """'12/20', '12-20-2026', 'Dec 20', '20 Dec' -> date or None."""
    s = s.strip()
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)  # 2026-12-20
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = re.fullmatch(r"(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?", s)
    if m:
        mo, d, y = int(m.group(1)), int(m.group(2)), m.group(3)
        y = (int(y) + 2000 if y and len(y) == 2 else int(y)) if y else today.year
        try:
            return date(y, mo, d)
        except ValueError:
            return None
    m = re.fullmatch(r"([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2})", s) or None
    if m:
        mo, d = MONTHS.get(m.group(1).lower()), int(m.group(2))
    else:
        m = re.fullmatch(r"(\d{1,2})\s+([A-Za-z]{3})[a-z]*\.?", s)
        if not m:
            return None
        d, mo = int(m.group(1)), MONTHS.get(m.group(2).lower())
    if not mo:
        return None
    try:
        return date(today.year, mo, d)
    except ValueError:
        return None


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def stream_key(ch, id_from):
    if id_from == "tvg-id" and ch["tvg_id"]:
        return slug(ch["tvg_id"])
    if id_from == "tvg-chno" and ch["chno"]:
        return slug(ch["chno"])
    # default / fallback: last path segment of the stream URL, minus extension
    seg = ch["url"].split("?")[0].rstrip("/").split("/")[-1]
    return slug(re.sub(r"\.\w{2,4}$", "", seg)) or slug(ch["name"])


# ------------------------------------------------------------------ main --
def main(cfg_path):
    with open(cfg_path, "rb") as f:
        cfg = tomllib.load(f)

    out_cfg = cfg.get("output", {})
    out_tz = ZoneInfo(out_cfg.get("timezone", "UTC"))
    out_file = out_cfg.get("file", "epg.xml")
    days = int(out_cfg.get("days", 2))
    prefix = out_cfg.get("id_prefix", "aed")
    filler = out_cfg.get("filler_title", "No Event")

    src = os.environ.get("M3U_URL") or cfg.get("source", {}).get("m3u", "")
    if not src:
        sys.exit("No playlist: set M3U_URL or [source] m3u in the config.")
    channels = parse_m3u(read_source(src))
    if not channels:
        sys.exit("Playlist had 0 channels; refusing to overwrite the EPG.")
    print(f"Playlist: {len(channels)} channels")

    now_out = datetime.now(out_tz)
    win_start = now_out.replace(hour=0, minute=0, second=0, microsecond=0)
    win_end = win_start + timedelta(days=days)

    xml_channels, programmes = [], []
    seen_ids = set()

    for g in cfg.get("group", []):
        gname = g["name"]
        gtz = ZoneInfo(g.get("timezone", out_cfg.get("timezone", "UTC")))
        dur = timedelta(minutes=int(g.get("duration_minutes", 180)))
        id_from = g.get("id_from", "url")
        m_group = re.compile(g["match_group"], re.I) if g.get("match_group") else None
        m_name = re.compile(g["match_name"], re.I) if g.get("match_name") else None
        if not (m_group or m_name):
            sys.exit(f"[{gname}] needs match_group and/or match_name")
        pat = re.compile(g["pattern"]) if g.get("pattern") else None
        id_pat = re.compile(g["id_pattern"]) if g.get("id_pattern") else None
        today_g = datetime.now(gtz).date()
        n_ok = n_fb = 0

        for ch in channels:
            if m_group and not m_group.search(ch["group"]):
                continue
            if m_name and not m_name.search(ch["name"]):
                continue

            # Stable id: prefer the slot label in the name (e.g. "ESPN+ PPV 1"),
            # else fall back to the stream id / tvg-id.
            im = id_pat.search(ch["name"]) if id_pat else None
            key = slug(im.group(1)) if im and im.groups() and im.group(1) else stream_key(ch, id_from)
            cid = f"{prefix}.{slug(gname)}.{key}"
            if cid in seen_ids:
                cid += f"-{len(seen_ids)}"
            seen_ids.add(cid)
            xml_channels.append((cid, ch["name"]))

            title, start = ch["name"], None
            m = pat.search(ch["name"]) if pat else None
            if m:
                gd = m.groupdict()
                title = (gd.get("title") or ch["name"]).strip(" -:|@([") or ch["name"]
                clock = parse_clock(gd["time"]) if gd.get("time") else None
                tz = gtz
                if gd.get("tz") and gd["tz"].upper() in TZ_ABBR:
                    tz = ZoneInfo(TZ_ABBR[gd["tz"].upper()])
                day = (parse_date(gd["date"], today_g) if gd.get("date") else None) or \
                    datetime.now(tz).date()
                if clock:
                    start = datetime.combine(day, clock, tzinfo=tz).astimezone(out_tz)

            if start:
                n_ok += 1
                end = start + dur
                if start > win_start:
                    programmes.append((cid, win_start, start, filler))
                programmes.append((cid, max(start, win_start), end, title))
                if end < win_end:
                    programmes.append((cid, end, win_end, filler))
            else:
                # No time found: one all-day block so the channel still has a guide.
                n_fb += 1
                if re.search(r"(?i)\bno\s+(?:live\s+)?(?:event|game|games|stream)", ch["name"]):
                    title = filler          # provider says nothing is on
                else:
                    print(f"  [{gname}] no time parsed: {ch['name']!r}")
                programmes.append((cid, win_start, win_end, title))

        print(f"[{gname}] tz={g.get('timezone', 'output')}  timed={n_ok}  all-day fallback={n_fb}")

    fmt = "%Y%m%d%H%M%S %z"
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<tv generator-info-name="aed-epg">']
    for cid, name in xml_channels:
        lines.append(f'  <channel id="{escape(cid)}"><display-name>{escape(name)}</display-name></channel>')
    for cid, s, e, t in programmes:
        lines.append(f'  <programme start="{s.strftime(fmt)}" stop="{e.strftime(fmt)}" '
                     f'channel="{escape(cid)}"><title>{escape(t)}</title></programme>')
    lines.append("</tv>")
    with open(out_file, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"Wrote {out_file}: {len(xml_channels)} channels, {len(programmes)} programmes "
          f"(output tz {out_tz.key})")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "config.toml")
