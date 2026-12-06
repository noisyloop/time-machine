#!/usr/bin/env python3
# time-machine — a clock-drift auditor.
# MIT License. Single file, stdlib only.
"""
time-machine: audit how far your system clock sits from the rest of the world,
and render one instant across every major time scale.

An honest note on framing: there is no single live master clock. UTC is a
post-hoc committee construction — the BIPM averages a few hundred atomic
clocks and publishes the result (Circular T) weeks after the fact. What you
can actually reach over a network are local *realizations* of UTC, such as
UTC(NIST) or UTC(USNO), each steered toward that paper average. This tool
measures your clock against several such realizations, reports how much they
agree with each other, and flags sources that disagree with the consensus.
"True time" is a negotiation, not an oracle. This tool audits the negotiation.
"""

import argparse
import datetime as dt
import json
import math
import re
import socket
import statistics
import struct
import sys
import time
from concurrent.futures import ThreadPoolExecutor

__version__ = "1.1.0"

# --------------------------------------------------------------------------
# Leap-second constants.
#
# These two offsets change ONLY when the IERS publishes a Bulletin C
# announcing a leap second (checked twice a year, June/December), and they
# always bump together: TAI-GPS is frozen at 19 s forever (GPS time matched
# TAI-19 at the GPS epoch in 1980 and never leaps), so
#     GPS_MINUS_UTC == TAI_MINUS_UTC - 19   at all times.
# Last change: 2017-01-01 (Bulletin C 52). If a new leap second is announced,
# append it to LEAP_SECONDS; TAI_MINUS_UTC and GPS_MINUS_UTC follow.
#
# The full history matters for time travel: on 2015-10-21 TAI-UTC was 36 s,
# not today's 37 s. Each entry is (Unix second at which the new offset takes
# effect, TAI-UTC from then on). Before 1972 UTC used "rubber" seconds with
# fractional offsets, so integer TAI-UTC is undefined there.
# --------------------------------------------------------------------------
LEAP_SECONDS = [
    (63_072_000, 10),     # 1972-01-01
    (78_796_800, 11),     # 1972-07-01
    (94_694_400, 12),     # 1973-01-01
    (126_230_400, 13),    # 1974-01-01
    (157_766_400, 14),    # 1975-01-01
    (189_302_400, 15),    # 1976-01-01
    (220_924_800, 16),    # 1977-01-01
    (252_460_800, 17),    # 1978-01-01
    (283_996_800, 18),    # 1979-01-01
    (315_532_800, 19),    # 1980-01-01
    (362_793_600, 20),    # 1981-07-01
    (394_329_600, 21),    # 1982-07-01
    (425_865_600, 22),    # 1983-07-01
    (489_024_000, 23),    # 1985-07-01
    (567_993_600, 24),    # 1988-01-01
    (631_152_000, 25),    # 1990-01-01
    (662_688_000, 26),    # 1991-01-01
    (709_948_800, 27),    # 1992-07-01
    (741_484_800, 28),    # 1993-07-01
    (773_020_800, 29),    # 1994-07-01
    (820_454_400, 30),    # 1996-01-01
    (867_715_200, 31),    # 1997-07-01
    (915_148_800, 32),    # 1999-01-01
    (1_136_073_600, 33),  # 2006-01-01
    (1_230_768_000, 34),  # 2009-01-01
    (1_341_100_800, 35),  # 2012-07-01
    (1_435_708_800, 36),  # 2015-07-01
    (1_483_228_800, 37),  # 2017-01-01
]
# The table above is authoritative only up to the expiry of the latest IERS
# leap-second list. Bulletin C 72 (July 2026) announced no leap second for
# 2026-12-31, which carries the table to 2027-06-28. Past that, TAI-UTC is a
# prediction ("no further leap second"), and the output says so. Bump this
# date whenever a new Bulletin C is published.
LEAP_TABLE_EXPIRES = 1_814_140_800      # 2027-06-28T00:00:00Z
TAI_MINUS_UTC = LEAP_SECONDS[-1][1]     # seconds, TAI - UTC (current)
GPS_MINUS_UTC = TAI_MINUS_UTC - 19      # seconds, GPS - UTC (current, = 18)


def tai_minus_utc_at(unix_s):
    """TAI-UTC in effect at a given instant, or None before 1972."""
    value = None
    for start, offset in LEAP_SECONDS:
        if unix_s < start:
            break
        value = offset
    return value


def gps_minus_utc_at(unix_s):
    """GPS-UTC in effect at a given instant, or None before the GPS epoch."""
    tai = tai_minus_utc_at(unix_s)
    if tai is None or unix_s < GPS_EPOCH_UNIX:
        return None
    return tai - 19

# Fixed epoch arithmetic (these never change).
NTP_UNIX_DELTA = 2_208_988_800          # seconds between 1900-01-01 and 1970-01-01
GPS_EPOCH_UNIX = 315_964_800            # 1980-01-06T00:00:00Z as Unix seconds
JD_UNIX_EPOCH = 2_440_587.5             # Julian Date of the Unix epoch
MJD_OFFSET = 2_400_000.5                # JD - MJD
SECS_PER_WEEK = 604_800

DEFAULT_SERVERS = [
    "time.nist.gov",
    "time.cloudflare.com",
    "time.google.com",
    "pool.ntp.org",
]

HONESTY = (
    "UTC is a post-hoc committee construction (BIPM Circular T, published weeks "
    "late). There is no single live master clock — only local realizations like "
    "UTC(NIST), steered toward a paper average. This report audits your clock "
    "against several such realizations and their mutual (dis)agreement."
)

# Named instants you can --at yourself to. Time travel, terminal edition.
NAMED_INSTANTS = {
    "now": None,  # resolved at call time
    "unix-epoch": 0.0,
    "ntp-epoch": float(-NTP_UNIX_DELTA),
    "gps-epoch": float(GPS_EPOCH_UNIX),
    "mjd-epoch": -3_506_716_800.0,           # 1858-11-17T00:00:00Z
    "moon-landing": -14_182_940.0,           # 1969-07-20T20:17:40Z, Eagle has landed
    "y2k": 946_684_800.0,                    # 2000-01-01T00:00:00Z
    "bttf": 1_445_444_940.0,                 # 2015-10-21T16:29:00Z, Doc's destination
    "2038": 2_147_483_647.0,                 # int32 time_t doom
    "ntp-rollover": float((1 << 32) - NTP_UNIX_DELTA),  # 2036-02-07, NTP era 0 ends
}

# --------------------------------------------------------------------------
# Terminal color helpers
# --------------------------------------------------------------------------
USE_COLOR = sys.stdout.isatty()


def c(text, code):
    return f"\033[{code}m{text}\033[0m" if USE_COLOR else str(text)


def green(t):  return c(t, "32")
def yellow(t): return c(t, "33")
def red(t):    return c(t, "31")
def dim(t):    return c(t, "2")
def bold(t):   return c(t, "1")
def cyan(t):   return c(t, "36")


# --------------------------------------------------------------------------
# Timestamp conversions
# --------------------------------------------------------------------------
def unix_to_ntp64(unix_s):
    """Unix seconds (float) -> 64-bit NTP timestamp (32.32 fixed point)."""
    ntp = unix_s + NTP_UNIX_DELTA
    sec = math.floor(ntp)
    frac = int(round((ntp - sec) * (1 << 32)))
    if frac == (1 << 32):
        sec, frac = sec + 1, 0
    return ((sec & 0xFFFFFFFF) << 32) | frac


def ntp64_to_unix(value, pivot=None):
    """64-bit NTP timestamp -> Unix seconds (float).

    The 32-bit seconds field wraps every 2**32 s (era 0 ends 2036-02-07).
    The era is disambiguated by picking the one that lands closest to
    `pivot` (Unix seconds; default: the local clock), so replies keep
    decoding correctly across the 2036 rollover.
    """
    if pivot is None:
        pivot = time.time()
    sec = value >> 32
    frac = value & 0xFFFFFFFF
    era_len = 1 << 32
    pivot_ntp = pivot + NTP_UNIX_DELTA
    era = round((pivot_ntp - sec) / era_len)
    return era * era_len + sec + frac / era_len - NTP_UNIX_DELTA


def offset_delay(t1, t2, t3, t4):
    """Classic NTP clock offset and round-trip delay from the four timestamps.

    t1: client transmit, t2: server receive, t3: server transmit,
    t4: client receive (t1/t4 on the local clock, t2/t3 on the server clock).
    """
    offset = ((t2 - t1) + (t3 - t4)) / 2.0
    delay = (t4 - t1) - (t3 - t2)
    return offset, delay


def gps_week_tow(unix_s, leap=None):
    """Unix seconds -> (GPS week number, time-of-week seconds).

    GPS time runs ahead of UTC by the leap-second count accrued since 1980
    at that instant. Pass leap=0 to treat the input as already being on the
    GPS time scale (used by the self-tests).
    """
    if leap is None:
        leap = gps_minus_utc_at(unix_s) or 0
    gps_seconds = (unix_s - GPS_EPOCH_UNIX) + leap
    week = math.floor(gps_seconds / SECS_PER_WEEK)
    tow = gps_seconds - week * SECS_PER_WEEK
    return int(week), tow


def julian_date(unix_s):
    return unix_s / 86400.0 + JD_UNIX_EPOCH


def gmst_hours(jd):
    """Greenwich Mean Sidereal Time in hours (IAU 1982-ish, plenty for display)."""
    t = (jd - 2451545.0) / 36525.0
    deg = (280.46061837
           + 360.98564736629 * (jd - 2451545.0)
           + 0.000387933 * t * t
           - t * t * t / 38710000.0)
    return (deg % 360.0) / 15.0


def swatch_beats(utc):
    """Swatch Internet Time: the day sliced into 1000 .beats on UTC+1 (BMT)."""
    bmt = utc + dt.timedelta(hours=1)
    day_seconds = bmt.hour * 3600 + bmt.minute * 60 + bmt.second + bmt.microsecond / 1e6
    return day_seconds / 86.4


# --------------------------------------------------------------------------
# SNTP client (RFC 4330), hand-rolled over UDP/123
# --------------------------------------------------------------------------
def split_host_port(server, default_port=123):
    """'host', 'host:port', or '[v6]:port' -> (host, port).

    Bare IPv6 literals (more than one colon, no brackets) stay intact.
    """
    if server.startswith("["):
        host, _, rest = server[1:].partition("]")
        port = rest.lstrip(":")
        return host, int(port) if port.isdigit() else default_port
    if server.count(":") == 1:
        host, port = server.split(":")
        if port.isdigit():
            return host, int(port)
    return server, default_port


def _sntp_exchange(family, socktype, proto, addr, timeout):
    """One request/reply on one resolved address. Returns raw reply + t1/t4."""
    packet = bytearray(48)
    packet[0] = (0 << 6) | (4 << 3) | 3   # LI=0, VN=4, Mode=3 (client)

    with socket.socket(family, socktype, proto) as sock:
        sock.settimeout(timeout)
        t1 = time.time()
        t1_ntp = unix_to_ntp64(t1)
        struct.pack_into("!Q", packet, 40, t1_ntp)  # transmit timestamp
        sock.sendto(bytes(packet), addr)

        # Keep listening until the deadline: a stray datagram (wrong size,
        # stale reply, spoofed origin) is ignored rather than ending the
        # exchange, so it can't be used to knock a source out.
        deadline = time.monotonic() + timeout
        rejected = None
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if rejected:
                    raise ValueError(rejected)
                raise socket.timeout("timed out")
            sock.settimeout(remaining)
            data, _peer = sock.recvfrom(512)
            t4 = time.time()
            if len(data) < 48:
                rejected = "short reply"
                continue
            if struct.unpack_from("!Q", data, 24)[0] != t1_ntp:
                rejected = "origin timestamp mismatch (bogus/spoofed reply)"
                continue
            return data, t1, t4


def sntp_query(server, timeout):
    """One SNTP exchange. Returns a result dict; raises on failure.

    Every address the name resolves to is tried in turn, so a host with an
    unroutable IPv6 record still works over IPv4.
    """
    host, port = split_host_port(server)
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_DGRAM)
    last_err = None
    for family, socktype, proto, _, addr in infos:
        try:
            data, t1, t4 = _sntp_exchange(family, socktype, proto, addr, timeout)
            break
        except (OSError, ValueError) as exc:
            last_err = exc
    else:
        raise last_err or OSError(f"no addresses for {host}")

    mode = data[0] & 0x07
    leap = (data[0] >> 6) & 0x03
    stratum = data[1]
    if mode not in (4, 5):
        raise ValueError(f"unexpected mode {mode} in reply")
    if stratum == 0:
        kod = data[12:16].decode("ascii", "replace").strip("\x00")
        raise ValueError(f"kiss-of-death from server ({kod!r})")
    if stratum >= 16:
        raise ValueError(f"server is unsynchronized (stratum {stratum})")
    if leap == 3:
        raise ValueError("server reports an unsynchronized clock (LI=3)")
    t3_raw = struct.unpack_from("!Q", data, 40)[0]
    if t3_raw == 0:
        raise ValueError("server sent a zero transmit timestamp")

    t2 = ntp64_to_unix(struct.unpack_from("!Q", data, 32)[0], pivot=t1)
    t3 = ntp64_to_unix(t3_raw, pivot=t1)
    offset, delay = offset_delay(t1, t2, t3, t4)

    refid = data[12:16]
    ref = refid.decode("ascii") if stratum == 1 and all(
        32 <= b < 127 or b == 0 for b in refid) else ".".join(str(b) for b in refid)

    return {
        "server": server,
        "address": addr[0],
        "stratum": stratum,
        "leap_indicator": leap,
        "refid": ref.strip("\x00"),
        "offset": offset,     # seconds; positive = local clock is behind
        "delay": delay,       # seconds, round trip
        "t1": t1, "t2": t2, "t3": t3, "t4": t4,
    }


def query_server(server, timeout, samples):
    """Query one server `samples` times; keep the lowest-delay exchange."""
    best = None
    last_err = None
    for _ in range(samples):
        try:
            r = sntp_query(server, timeout)
            if best is None or r["delay"] < best["delay"]:
                best = r
        except (OSError, ValueError) as exc:
            last_err = exc
    if best is not None:
        return best
    return {"server": server, "error": f"{type(last_err).__name__}: {last_err}"}


def poll_servers(servers, timeout, samples):
    with ThreadPoolExecutor(max_workers=max(len(servers), 1)) as pool:
        return list(pool.map(lambda s: query_server(s, timeout, samples), servers))


def build_consensus(results, outlier_ms):
    """Pick the best source and characterize cross-source disagreement."""
    ok = [r for r in results if "error" not in r]
    if not ok:
        return None
    offsets = [r["offset"] for r in ok]
    median = statistics.median(offsets)
    spread = (max(offsets) - min(offsets)) if len(ok) > 1 else 0.0
    threshold = outlier_ms / 1000.0
    for r in ok:
        r["outlier"] = abs(r["offset"] - median) > threshold
    trusted = [r for r in ok if not r["outlier"]] or ok
    best = min(trusted, key=lambda r: r["delay"])
    return {
        "best": best,
        "offset": best["offset"],
        "delay": best["delay"],
        "median_offset": median,
        "spread": spread,
        "sources_ok": len(ok),
        "sources_total": len(results),
        "outliers": [r["server"] for r in ok if r["outlier"]],
    }


# --------------------------------------------------------------------------
# gpsd cross-check (optional; pure stdlib socket + json)
# --------------------------------------------------------------------------
def parse_gpsd_time(text):
    """gpsd's ISO-8601 TPV time -> Unix seconds, or None if unparseable.

    gpsd emits anywhere from 0 to 9 fractional digits, which older Pythons'
    fromisoformat() rejects, so the fraction is split off and added back.
    """
    m = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?Z?", str(text).strip())
    if not m:
        return None
    try:
        base = dt.datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    frac = float(m.group(2)) if m.group(2) else 0.0
    return base.replace(tzinfo=dt.timezone.utc).timestamp() + frac


def gpsd_query(host="127.0.0.1", port=2947, timeout=3.0):
    """Ask a local gpsd for satellite-derived time via its JSON protocol.

    Returns (status, data): status is "ok", "nofix", or "unavailable".
    Note: TPV time over NMEA is typically only good to ~0.1-0.5 s unless
    gpsd is fed PPS; treat the delta as a coarse cross-check, not a ruler.
    """
    try:
        sock = socket.create_connection((host, port), timeout=min(timeout, 2.0))
    except OSError:
        return "unavailable", None

    with sock:
        try:
            sock.settimeout(0.5)
            sock.sendall(b'?WATCH={"enable":true,"json":true};\n')
            buf = b""
            deadline = time.monotonic() + timeout
            saw_tpv = False
            while time.monotonic() < deadline:
                try:
                    chunk = sock.recv(4096)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    local = time.time()
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    if msg.get("class") != "TPV":
                        continue
                    saw_tpv = True
                    if msg.get("mode", 0) >= 2 and "time" in msg:
                        gps_unix = parse_gpsd_time(msg["time"])
                        if gps_unix is None:
                            continue
                        return "ok", {
                            "time_unix": gps_unix,
                            "local_unix": local,
                            "offset": gps_unix - local,  # same sign convention as NTP
                            "fix_mode": msg.get("mode"),
                            "device": msg.get("device", ""),
                        }
        except OSError:
            return "unavailable", None
    return "nofix", None


# --------------------------------------------------------------------------
# Time scales
# --------------------------------------------------------------------------
def scales_for(unix_s):
    """Render one instant (Unix seconds, UTC-based) across the major scales."""
    utc = dt.datetime.fromtimestamp(unix_s, dt.timezone.utc)
    tai_utc = tai_minus_utc_at(unix_s)
    gps_utc = gps_minus_utc_at(unix_s)
    week, tow = gps_week_tow(unix_s)
    jd = julian_date(unix_s)
    mjd = jd - MJD_OFFSET
    ntp64 = unix_to_ntp64(unix_s)
    beats = swatch_beats(utc)
    iso_year, iso_week, iso_day = utc.isocalendar()
    scales = {
        "utc": utc.strftime("%Y-%m-%d %H:%M:%S.%f") + " UTC",
        "tai": None,
        "tai_minus_utc_s": tai_utc,
        "gps_week": None,
        "gps_tow": None,
        "gps_week_mod1024": None,
        "gps_minus_utc_s": gps_utc,
        "leap_table_predicted": unix_s >= LEAP_TABLE_EXPIRES,
        "unix_s": unix_s,
        "unix_ns": int(round(unix_s * 1e9)),
        "ntp_s": unix_s + NTP_UNIX_DELTA,
        "ntp_hex": f"0x{ntp64 >> 32:08X}.{ntp64 & 0xFFFFFFFF:08X}",
        "jd": jd,
        "mjd": mjd,
        "gmst_hours": gmst_hours(jd),
        "beats": beats,
        "day_of_year": int(utc.strftime("%j")),
        "iso_week": f"{iso_year}-W{iso_week:02d}-{iso_day}",
    }
    if tai_utc is not None:
        tai = utc + dt.timedelta(seconds=tai_utc)
        scales["tai"] = (tai.strftime("%Y-%m-%d %H:%M:%S.%f")
                         + f" TAI (UTC+{tai_utc}s)")
    if gps_utc is not None:
        scales["gps_week"] = week
        scales["gps_tow"] = tow
        scales["gps_week_mod1024"] = week % 1024
    try:
        local = dt.datetime.fromtimestamp(unix_s).astimezone()
        scales["local"] = local.strftime("%Y-%m-%d %H:%M:%S.%f %Z (UTC%z)")
    except (OverflowError, OSError, ValueError):
        scales["local"] = None
    return scales


def hours_to_hms(hours):
    total = round(hours * 3600.0, 1) % 86400.0   # avoid "59.96" -> "60.0"
    h = int(total // 3600)
    m = int((total % 3600) // 60)
    s = total % 60
    return f"{h:02d}:{m:02d}:{s:04.1f}"


def render_scales(scales, indent="  "):
    lines = []

    def row(label, value):
        lines.append(f"{indent}{cyan(f'{label:<9}')} {value}")

    row("UTC", bold(scales["utc"]))
    if scales.get("local"):
        row("Local", scales["local"])
    if scales["tai"] is not None:
        tai = scales["tai"]
        if scales.get("leap_table_predicted"):
            tai += dim("  (predicted: past the leap-second table's expiry)")
        row("TAI", tai)
    else:
        row("TAI", dim("n/a — before 1972 UTC had no integer offset from TAI"))
    if scales["gps_week"] is not None:
        row("GPS", f"week {scales['gps_week']}, tow {scales['gps_tow']:.6f} s "
                   f"(UTC+{scales['gps_minus_utc_s']}s; "
                   f"mod-1024 week {scales['gps_week_mod1024']})")
    else:
        row("GPS", dim("n/a — before the GPS epoch (1980-01-06)"))
    row("Unix", f"{scales['unix_s']:.6f} s  |  {scales['unix_ns']} ns")
    row("NTP", f"{scales['ntp_s']:.6f} s since 1900  |  {scales['ntp_hex']}")
    row("Julian", f"JD {scales['jd']:.6f}  ·  MJD {scales['mjd']:.6f}")
    row("Sidereal", f"GMST {hours_to_hms(scales['gmst_hours'])}")
    row("Swatch", f"@{math.floor(scales['beats'] * 100) / 100:06.2f} .beats (BMT, UTC+1)")
    row("Calendar", f"day {scales['day_of_year']} of year · ISO {scales['iso_week']}")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------
def fmt_ms(seconds, signed=True):
    ms = seconds * 1000.0
    return f"{ms:+.3f} ms" if signed else f"{ms:.3f} ms"


def colored_offset(seconds):
    text = fmt_ms(seconds)
    ms = abs(seconds * 1000.0)
    if ms < 25:
        return green(text)
    if ms < 250:
        return yellow(text)
    return red(text)


def render_report(results, consensus, gps_status, gps_data, scales, args):
    out = []
    out.append(bold("── time-machine ─ local clock drift audit " + "─" * 20))
    out.append("")
    out.append(bold("Sources") + dim("  (offset >0 means your clock is behind)"))
    width = max(len(r["server"]) for r in results)
    for r in results:
        name = f"{r['server']:<{width}}"
        if "error" in r:
            out.append(f"  {name}  {red('unreachable')}  {dim(r['error'])}")
            continue
        flag = red("  ⚠ OUTLIER") if r.get("outlier") else ""
        address = f"{r['address']:<17}"   # pad before colouring, or ANSI codes eat the width
        out.append(
            f"  {name}  {dim(address)}  s{r['stratum']:<2}  "
            f"offset {colored_offset(r['offset'])}  "
            f"delay {fmt_ms(r['delay'], signed=False)}{flag}"
        )
    out.append("")

    if consensus is None:
        out.append(red("No time source reachable — cannot audit the clock."))
        return "\n".join(out)

    out.append(bold("Consensus"))
    out.append(f"  best source     {consensus['best']['server']} "
               f"{dim('(lowest round-trip delay among agreeing sources)')}")
    out.append(f"  clock offset    {colored_offset(consensus['offset'])}   "
               f"{dim('median across sources:')} {fmt_ms(consensus['median_offset'])}")
    spread_txt = fmt_ms(consensus["spread"], signed=False)
    spread_col = green(spread_txt) if consensus["spread"] * 1000 < args.outlier_ms \
        else yellow(spread_txt)
    out.append(f"  source spread   {spread_col} "
               f"{dim('(max pairwise offset disagreement)')}")
    if consensus["outliers"]:
        out.append(red(f"  ⚠ outliers      {', '.join(consensus['outliers'])} "
                       f"deviate > {args.outlier_ms:g} ms from the median — "
                       f"possibly lying or misconfigured"))
    out.append("")

    out.append(bold("Satellite cross-check"))
    if gps_status == "ok":
        delta = gps_data["offset"] - consensus["offset"]
        out.append(f"  gpsd fix (mode {gps_data['fix_mode']}): GPS-derived offset "
                   f"{fmt_ms(gps_data['offset'])}; GPS vs NTP consensus: "
                   f"{colored_offset(delta)} {dim('(coarse without PPS)')}")
    elif gps_status == "nofix":
        out.append(dim("  gpsd is running but has no usable fix yet — "
                       "satellite cross-check skipped."))
    else:
        out.append(dim("  satellite cross-check unavailable (no gpsd on "
                       f"{args.gpsd_host}:{args.gpsd_port}) — continuing on NTP alone."))
    out.append("")

    if time.time() >= LEAP_TABLE_EXPIRES:
        out.append(yellow("  ⚠ the built-in leap-second table expired on "
                          + dt.datetime.fromtimestamp(LEAP_TABLE_EXPIRES, dt.timezone.utc)
                          .strftime("%Y-%m-%d")
                          + "; check IERS Bulletin C and update LEAP_SECONDS / "
                            "LEAP_TABLE_EXPIRES"))
        out.append("")
    out.append(bold("The consensus instant, across the scales"))
    out.append(render_scales(scales))
    out.append("")
    out.append(dim("  " + HONESTY))
    return "\n".join(out)


def json_report(results, consensus, gps_status, gps_data, scales, watch_stats=None):
    doc = {
        "kind": "time-machine.report",
        "version": __version__,
        "servers": [
            {k: v for k, v in r.items() if k not in ("t1", "t2", "t3", "t4")}
            for r in results
        ],
        "consensus": None,
        "gps": {"status": gps_status, "data": gps_data},
        "scales": scales,
        "honesty": HONESTY,
    }
    if consensus is not None:
        doc["consensus"] = {
            "best_server": consensus["best"]["server"],
            "offset_s": consensus["offset"],
            "delay_s": consensus["delay"],
            "median_offset_s": consensus["median_offset"],
            "spread_s": consensus["spread"],
            "sources_ok": consensus["sources_ok"],
            "sources_total": consensus["sources_total"],
            "outliers": consensus["outliers"],
        }
    if watch_stats is not None:
        doc["watch"] = watch_stats
    return json.dumps(doc, default=str)


# --------------------------------------------------------------------------
# Watch mode: drift tracking with linear regression on the monotonic axis
# --------------------------------------------------------------------------
def linreg_slope(points):
    """Least-squares slope for [(x, y), ...]; returns 0.0 if degenerate."""
    n = len(points)
    if n < 2:
        return 0.0
    mx = sum(p[0] for p in points) / n
    my = sum(p[1] for p in points) / n
    denom = sum((p[0] - mx) ** 2 for p in points)
    if denom == 0:
        return 0.0
    return sum((p[0] - mx) * (p[1] - my) for p in points) / denom


def watch_stats(samples):
    """samples: [(monotonic_s, offset_s), ...] — offsets vs time.monotonic().

    The x-axis is deliberately time.monotonic(): if something (or someone)
    steps the system clock mid-session, a wall-clock x-axis would poison the
    regression; the monotonic clock can't be stepped.
    """
    offsets = [o for _, o in samples]
    stats = {
        "n": len(samples),
        "min_offset_s": min(offsets),
        "max_offset_s": max(offsets),
        "mean_offset_s": sum(offsets) / len(offsets),
        "span_s": samples[-1][0] - samples[0][0] if len(samples) > 1 else 0.0,
        "drift_ppm": None,
    }
    if len(samples) >= 3 and stats["span_s"] > 0:
        stats["drift_ppm"] = linreg_slope(samples) * 1e6
    if len(offsets) >= 2:
        stats["stdev_offset_s"] = statistics.stdev(offsets)
    return stats


def run_watch(args):
    print(dim(f"time-machine watch: polling {len(args.server)} server(s) every "
              f"{args.watch:g} s — Ctrl-C for the session verdict."), file=sys.stderr)
    samples = []
    worst_exit = 0
    try:
        while True:
            started = time.monotonic()
            results = poll_servers(args.server, args.timeout, args.samples)
            consensus = build_consensus(results, args.outlier_ms)
            now_mono = time.monotonic()
            if consensus is not None:
                samples.append((now_mono, consensus["offset"]))
                stats = watch_stats(samples)
                if consensus["outliers"]:
                    worst_exit = 2
                if args.json:
                    scales = scales_for(time.time() + consensus["offset"])
                    print(json_report(results, consensus, "skipped", None,
                                      scales, stats), flush=True)
                else:
                    stamp = dt.datetime.now().strftime("%H:%M:%S")
                    drift = (f"drift {stats['drift_ppm']:+.2f} ppm"
                             if stats["drift_ppm"] is not None else "drift n/a")
                    outl = (red(f" ⚠ {','.join(consensus['outliers'])}")
                            if consensus["outliers"] else "")
                    print(f"{dim(stamp)}  offset {colored_offset(consensus['offset'])}  "
                          f"delay {fmt_ms(consensus['delay'], signed=False)}  "
                          f"spread {fmt_ms(consensus['spread'], signed=False)}  "
                          f"src {consensus['best']['server']}  "
                          f"[{consensus['sources_ok']}/{consensus['sources_total']}]  "
                          f"{dim(drift)}{outl}", flush=True)
            else:
                worst_exit = max(worst_exit, 1)
                msg = "all sources unreachable this round"
                if args.json:
                    print(json.dumps({"kind": "time-machine.watch-error",
                                      "error": msg}), flush=True)
                else:
                    print(red(msg), flush=True)
            time.sleep(max(0.0, args.watch - (time.monotonic() - started)))
    except KeyboardInterrupt:
        pass

    if samples and not args.json:
        stats = watch_stats(samples)
        print()
        print(bold("Session verdict"))
        print(f"  polls        {stats['n']} over {stats['span_s']:.1f} s")
        print(f"  offset       min {fmt_ms(stats['min_offset_s'])}   "
              f"max {fmt_ms(stats['max_offset_s'])}   "
              f"mean {fmt_ms(stats['mean_offset_s'])}")
        if "stdev_offset_s" in stats:
            print(f"  jitter       stdev {fmt_ms(stats['stdev_offset_s'], signed=False)}")
        if stats["drift_ppm"] is not None:
            note = dim("(linear fit of offset vs time.monotonic(); "
                       "+ means your clock runs slow)")
            print(f"  drift rate   {stats['drift_ppm']:+.3f} ppm {note}")
        print(dim("  " + HONESTY))
    return worst_exit


# --------------------------------------------------------------------------
# Epoch gallery
# --------------------------------------------------------------------------
EPOCH_GALLERY = [
    ("MJD epoch", "mjd-epoch", "Modified Julian Date day 0"),
    ("NTP epoch", "ntp-epoch", "NTP era 0 begins"),
    ("Moon landing", "moon-landing", "Eagle has landed"),
    ("Unix epoch", "unix-epoch", "time_t zero"),
    ("GPS epoch", "gps-epoch", "GPS week 0 begins"),
    ("Y2K", "y2k", "the bug that mostly wasn't"),
    ("BTTF day", "bttf", "Doc Brown's destination"),
    ("NTP rollover", "ntp-rollover", "NTP era 0 ends"),
    ("2038 cliff", "2038", "int32 time_t overflows"),
]


def run_epochs(as_json=False):
    if as_json:
        print(json.dumps({
            "kind": "time-machine.epochs",
            "epochs": [{"name": key, "label": label, "note": note,
                        "scales": scales_for(NAMED_INSTANTS[key])}
                       for label, key, note in EPOCH_GALLERY],
        }, default=str))
        return
    print(bold("── epoch gallery ─ famous zero-points and cliff edges " + "─" * 10))
    rows = [(label, NAMED_INSTANTS[key], note) for label, key, note in EPOCH_GALLERY]
    print(f"  {'name':<13} {'UTC':<21} {'unix s':>13} {'JD':>14}  {'GPS week':>8}")
    for name, unix_s, note in rows:
        utc = dt.datetime.fromtimestamp(unix_s, dt.timezone.utc)
        week, _ = gps_week_tow(unix_s)
        gweek = str(week) if unix_s >= GPS_EPOCH_UNIX else "—"
        print(f"  {cyan(f'{name:<13}')} {utc.strftime('%Y-%m-%d %H:%M:%S'):<21} "
              f"{unix_s:>13.0f} {julian_date(unix_s):>14.2f}  {gweek:>8}  {dim(note)}")
    print(dim(f"\n  Use --at <name> to render any of these across all scales "
              f"(names: {', '.join(k for k in NAMED_INSTANTS if k != 'now')})."))


# --------------------------------------------------------------------------
# --at parsing: absolute, relative, named — pick your destination
# --------------------------------------------------------------------------
# datetime can only represent years 1..9999; keep --at inside that window.
MIN_INSTANT = dt.datetime(1, 1, 2, tzinfo=dt.timezone.utc).timestamp()
MAX_INSTANT = dt.datetime(9999, 12, 30, tzinfo=dt.timezone.utc).timestamp()


def parse_instant(text):
    """ISO-8601, Unix seconds, relative (+90m/-2d/+1y), or a named instant."""
    value = _parse_instant(text)
    if not math.isfinite(value) or not MIN_INSTANT <= value <= MAX_INSTANT:
        raise argparse.ArgumentTypeError(
            f"instant {text.strip()!r} is outside the supported range "
            f"(0001-01-02 to 9999-12-30)")
    return value


def _parse_instant(text):
    text = text.strip()
    if text in NAMED_INSTANTS:
        value = NAMED_INSTANTS[text]
        return time.time() if value is None else value
    m = re.fullmatch(r"([+-])(\d+(?:\.\d+)?)([smhdwy]?)", text)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        mult = {"": 1, "s": 1, "m": 60, "h": 3600,
                "d": 86400, "w": 604800, "y": 31_557_600}[m.group(3)]
        return time.time() + sign * float(m.group(2)) * mult
    try:
        return float(text)
    except ValueError:
        pass
    try:
        d = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"can't parse instant {text!r}: use ISO-8601, Unix seconds, "
            f"±N[smhdwy], or one of {', '.join(NAMED_INSTANTS)}")
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.timestamp()


# --------------------------------------------------------------------------
# Self-tests
# --------------------------------------------------------------------------
def run_selftest():
    failures = 0

    def check(name, condition, detail=""):
        nonlocal failures
        if condition:
            print(f"  {green('PASS')}  {name}")
        else:
            failures += 1
            print(f"  {red('FAIL')}  {name}  {detail}")

    print(bold("time-machine self-test (offline)"))
    check("Julian Date of the Unix epoch is 2440587.5",
          julian_date(0) == 2440587.5, f"got {julian_date(0)!r}")

    week, tow = gps_week_tow(GPS_EPOCH_UNIX)
    check("GPS epoch maps to week 0, tow 0",
          week == 0 and abs(tow) < 1e-9, f"got week={week} tow={tow}")

    t = 1_234_567_890.123456
    rt = ntp64_to_unix(unix_to_ntp64(t))
    check("NTP <-> Unix round-trip within 1 µs",
          abs(rt - t) < 1e-6, f"error {abs(rt - t):.3e} s")

    off, dly = offset_delay(100.0, 110.0, 110.5, 101.0)
    check("offset/delay math on synthetic timestamps",
          abs(off - 9.75) < 1e-12 and abs(dly - 0.5) < 1e-12,
          f"got offset={off} delay={dly}")

    check("TAI-GPS pinned at 19 s (leap constants bump together)",
          TAI_MINUS_UTC - GPS_MINUS_UTC == 19)

    mjd0 = scales_for(NAMED_INSTANTS["mjd-epoch"])["mjd"]
    check("MJD epoch (1858-11-17) is MJD 0.0", mjd0 == 0.0, f"got {mjd0!r}")

    beats_mid = swatch_beats(dt.datetime(2020, 1, 1, 23, 0, tzinfo=dt.timezone.utc))
    beats_noon = swatch_beats(dt.datetime(2020, 1, 1, 11, 0, tzinfo=dt.timezone.utc))
    check("Swatch .beats: BMT midnight is @000, BMT noon is @500",
          abs(beats_mid) < 1e-9 and abs(beats_noon - 500.0) < 1e-9,
          f"got {beats_mid}, {beats_noon}")

    gmst_j2000 = gmst_hours(2451545.0)
    check("GMST at J2000 is ~18.697h",
          abs(gmst_j2000 - 18.697374558) < 1e-3, f"got {gmst_j2000}")

    slope = linreg_slope([(0, 0.0), (10, 1e-5), (20, 2e-5)])
    check("drift regression recovers 1 ppm exactly",
          abs(slope * 1e6 - 1.0) < 1e-9, f"got {slope * 1e6} ppm")

    check("historical leap seconds: TAI-UTC was 36 s on BTTF day, 37 s now",
          tai_minus_utc_at(NAMED_INSTANTS["bttf"]) == 36
          and tai_minus_utc_at(1_700_000_000) == 37
          and tai_minus_utc_at(0) is None)

    check("GPS-UTC is 0 at the GPS epoch and 17 on BTTF day",
          gps_minus_utc_at(GPS_EPOCH_UNIX) == 0
          and gps_minus_utc_at(NAMED_INSTANTS["bttf"]) == 17)

    week, tow = gps_week_tow(NAMED_INSTANTS["bttf"])
    check("BTTF day is GPS week 1867, tow 318557",
          week == 1867 and abs(tow - 318557.0) < 1e-6, f"got {week}, {tow}")

    after = NAMED_INSTANTS["ntp-rollover"] + 100.25
    rt = ntp64_to_unix(unix_to_ntp64(after), pivot=after)
    check("NTP timestamps decode correctly across the 2036 era rollover",
          abs(rt - after) < 1e-6, f"got {rt!r}")

    check("--at accepts negative relative jumps like -2d",
          abs(build_parser().parse_args(normalize_argv(["--at", "-2d"])).at
              - (time.time() - 2 * 86400)) < 5)

    check("gpsd time parses with 0, 2 and 9 fractional digits",
          parse_gpsd_time("2015-10-21T16:29:00Z") == NAMED_INSTANTS["bttf"]
          and abs(parse_gpsd_time("2015-10-21T16:29:00.25Z")
                  - NAMED_INSTANTS["bttf"] - 0.25) < 1e-6
          and abs(parse_gpsd_time("2015-10-21T16:29:00.123456789Z")
                  - NAMED_INSTANTS["bttf"] - 0.123456789) < 1e-6
          and parse_gpsd_time("garbage") is None)

    rejected = 0
    for bad in ("inf", "nan", "1e20", "-1e20"):
        try:
            parse_instant(bad)
        except argparse.ArgumentTypeError:
            rejected += 1
    check("--at rejects non-finite and out-of-range instants cleanly",
          rejected == 4, f"rejected {rejected}/4")

    check("leap table is marked predicted past its expiry, not before",
          scales_for(LEAP_TABLE_EXPIRES)["leap_table_predicted"]
          and not scales_for(LEAP_TABLE_EXPIRES - 1)["leap_table_predicted"])

    check("sidereal display never shows 60.0 seconds",
          hours_to_hms(23.99999) == "00:00:00.0"
          and hours_to_hms(1 + 59.99 / 3600) == "01:01:00.0",
          f"got {hours_to_hms(23.99999)}, {hours_to_hms(1 + 59.99 / 3600)}")

    print()
    if failures:
        print(red(f"{failures} check(s) failed"))
        return 1
    print(green("all checks passed — the machinery is sound"))
    return 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def positive_float(text):
    value = float(text)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive number, got {text!r}")
    return value


def positive_int(text):
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, got {text!r}")
    return value


def build_parser():
    p = argparse.ArgumentParser(
        prog="time-machine",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "A clock-drift auditor. Measures how far the local system clock sits\n"
            "from multiple independent time authorities (SNTP over UDP/123, plus a\n"
            "gpsd satellite cross-check when available) and renders the consensus\n"
            "instant across every major time scale: UTC, TAI, GPS week/tow, Unix,\n"
            "NTP, Julian/Modified Julian Date, sidereal, Swatch .beats."
        ),
        epilog=(
            "honesty:\n"
            f"  {HONESTY}\n\n"
            "exit codes:\n"
            "  0  audit completed, sources agree\n"
            "  1  no usable source / self-test failure\n"
            "  2  at least one source flagged as an outlier (scriptable: alert on it)\n\n"
            "time travel:\n"
            "  --at works offline: ISO-8601 ('2015-10-21T16:29Z'), Unix seconds,\n"
            "  relative jumps ('+90m', '-2d', '+1y'), or named instants\n"
            f"  ({', '.join(k for k in NAMED_INSTANTS if k != 'now')}).\n"
        ),
    )
    p.add_argument("--server", action="append", metavar="HOST",
                   help="NTP server to query; repeatable "
                        f"(default: {', '.join(DEFAULT_SERVERS)})")
    p.add_argument("--timeout", type=positive_float, default=2.0, metavar="SEC",
                   help="per-query UDP timeout in seconds (default: 2)")
    p.add_argument("--samples", type=positive_int, default=1, metavar="N",
                   help="SNTP exchanges per server, best (lowest-delay) kept "
                        "(default: 1)")
    p.add_argument("--outlier-ms", type=positive_float, default=100.0, metavar="MS",
                   help="flag sources deviating more than this from the median "
                        "offset (default: 100)")
    p.add_argument("--watch", type=positive_float, metavar="N",
                   help="re-poll every N seconds; tracks min/max/mean offset and "
                        "drift rate in ppm (offset regressed against "
                        "time.monotonic())")
    p.add_argument("--json", action="store_true",
                   help="machine-readable output (NDJSON in --watch mode)")
    p.add_argument("--at", type=parse_instant, metavar="INSTANT",
                   help="skip the network and render this instant across all "
                        "scales (see 'time travel' below)")
    p.add_argument("--epochs", action="store_true",
                   help="print a gallery of famous epochs and rollover cliffs")
    p.add_argument("--gpsd-host", default="127.0.0.1", metavar="HOST",
                   help="gpsd host for the satellite cross-check (default: 127.0.0.1)")
    p.add_argument("--gpsd-port", type=int, default=2947, metavar="PORT",
                   help="gpsd port (default: 2947)")
    p.add_argument("--no-gps", action="store_true",
                   help="skip the gpsd satellite cross-check")
    p.add_argument("--no-color", action="store_true", help="disable ANSI colors")
    p.add_argument("--selftest", action="store_true",
                   help="run offline sanity checks (epoch math, round-trips) and exit")
    p.add_argument("--version", action="version",
                   version=f"%(prog)s {__version__}")
    return p


def normalize_argv(argv):
    """Let `--at -2d` (and the documented `--at -- -2d`) work.

    argparse treats any token starting with '-' as an option, so a negative
    relative jump after --at would otherwise be rejected. Glue the value on
    as `--at=VALUE`, skipping an optional `--` separator.
    """
    out = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--at" and i + 1 < len(argv):
            j = i + 1
            if argv[j] == "--" and j + 1 < len(argv):
                j += 1
            out.append(f"--at={argv[j]}")
            i = j + 1
            continue
        out.append(tok)
        i += 1
    return out


def main(argv=None):
    global USE_COLOR
    if argv is None:
        argv = sys.argv[1:]
    args = build_parser().parse_args(normalize_argv(list(argv)))
    if args.no_color or args.json:
        USE_COLOR = False
    if args.server is None:
        args.server = list(DEFAULT_SERVERS)

    if args.selftest:
        return run_selftest()
    if args.epochs:
        run_epochs(as_json=args.json)
        return 0

    if args.at is not None:
        if args.watch is not None:
            print("--at is an offline destination; it can't be combined with "
                  "--watch", file=sys.stderr)
            return 1
        scales = scales_for(args.at)
        if args.json:
            print(json.dumps({"kind": "time-machine.instant", "scales": scales},
                             default=str))
        else:
            print(bold("── time-machine ─ destination reached " + "─" * 24))
            print(render_scales(scales))
        return 0

    if args.watch is not None:
        return run_watch(args)

    # One-shot report.
    results = poll_servers(args.server, args.timeout, args.samples)
    consensus = build_consensus(results, args.outlier_ms)

    if args.no_gps:
        gps_status, gps_data = "skipped", None
    else:
        gps_status, gps_data = gpsd_query(args.gpsd_host, args.gpsd_port,
                                          timeout=args.timeout + 1.0)
    if gps_data is not None and consensus is not None:
        gps_data["delta_vs_ntp_s"] = gps_data["offset"] - consensus["offset"]

    instant = time.time() + (consensus["offset"] if consensus else 0.0)
    scales = scales_for(instant)

    if args.json:
        print(json_report(results, consensus, gps_status, gps_data, scales))
    else:
        print(render_report(results, consensus, gps_status, gps_data, scales, args))

    if consensus is None:
        return 1
    if consensus["outliers"]:
        return 2
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except BrokenPipeError:
        # Downstream closed the pipe (e.g. `... | head`); exit quietly.
        import os
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(0)
