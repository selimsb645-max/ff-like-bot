"""
TCP matchmaking for the UDP level engine — our own implementation of the
flow in UDP_UPGRADE_DESIGN.md:

  connect the online gateway (from GetLoginData) -> gateway auth ->
  send MatchStart (captured template, account_id patched in) ->
  heartbeat 1s -> wait for the server "0300" assignment ->
  parse it into a MatchAssignment for match_session.py.

No 0300 within the wait window means the match did not form; the caller
aborts the cycle (this replaces the old engine's blind wait). "0300 never
arrives" is also the template-rot signal: the template in
matchstart_template.hex is a captured OB55-era packet and must be
re-captured per OB update (design doc, risk #2).

Login is NOT done here: the caller passes the session produced by our
existing proven login stack (run_level.py's login dict: jwt / key / iv /
account_id / ts) — the same MajorLogin wire our ff_majorlogin implements.
No third-party hosts, config fetches or beacons anywhere in this module.
"""

import asyncio
import base64
import json
import logging
import os
import re
import socket
import struct
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

logger = logging.getLogger("levelbot.matchmaking")

TEMPLATE_PATH = Path(__file__).parent / "matchstart_template.hex"

# One MatchStart template per farm mode (level_config "mode"). The
# cs_ranked template is the captured OB55-era packet we hold. The
# lone_wolf slot is EMPTY on purpose: no Lone Wolf MatchStart capture
# exists in our materials, and packet bytes are never fabricated — see
# matchstart_template_lone_wolf.MISSING.md for what capture is needed.
# When the capture lands, it is dropped in as the .hex file and the mode
# works with no code change.
#
# The "br" template (added 2026-12-02) is the Battle Royale capture from
# OUR cleaned guild bot (~/workspace/guild-glory-bot/app.py, BR_HEX —
# that package's production StartMatch path). Capture choice, from the
# byte-level comparison in the 2026-12-02 build report: the second BR
# capture we hold (the JXE panel's) is BD-native (region_list all "BD")
# but TRUNCATED in its source — 699 bytes present against a declared
# main-field length of 1708 — so it fails the well-formedness gate and
# cannot be sent. The guild capture is complete (1285 bytes, parses
# exactly end-to-end) and agrees with the JXE capture on every
# structural point: outer field 1 = 1, main at field 2, region_list at
# main field 7 with {field 1 "IDCn", field 3 region}, client_version at
# main field 12 with remote_version at field 8. Where they differ is
# capture data, all of it handled: the guild capture's regions read
# "EUROPE" and its remote_version "1.130.22" — both rewritten per-run by
# patch_startmatch_fields — and its region entries carry an extra
# field-2 varint (170 / 49, plausibly capture-time latencies) that the
# JXE entries lack; those are left untouched rather than fabricated.
TEMPLATE_FILES = {
    "cs_ranked": "matchstart_template.hex",
    "lone_wolf": "matchstart_template_lone_wolf.hex",
    "br": "matchstart_template_br.hex",
}


def template_path_for_mode(mode: str) -> Path:
    name = TEMPLATE_FILES.get(str(mode).lower())
    if name is None:
        raise ValueError(f"unknown farm mode {mode!r} — no MatchStart "
                         f"template slot for it")
    return Path(__file__).parent / name

# TCP opcodes as captured. The second opcode byte is the REGION byte:
# the MatchStart opcode is 0x03 || region_byte(region) — BD 0319, IND
# 0314, other 0315 (corroborated 2026-12-02 by a second, independent
# implementation's BR flow, which frames its StartMatch exactly this
# way; the gateway auth packet carries the same region byte). The
# pre-2026-12-02 code sent 0314 unconditionally — the IND opcode — even
# for BD accounts.
#
# FRAMING NOTE (reviewed 2026-11-29): the RECEIVE framing is
# [opcode:2][length:3 BE][payload] — corroborated by our own guild bot,
# which treats a gateway chunk starting "0300" as the assignment and
# decodes its protobuf from byte offset 5. The SEND framing below writes
# the length as 4 bytes; the Lone Wolf reference corroborates this —
# it frames MatchStart as "0314" + "00" + a 3-byte length, which is a
# 4-byte BE length whose top byte is zero. If the first live test shows
# the gateway ignoring our MatchStart anyway, flip level_config
# "udp_send_len_bytes" to 3 — no code change needed.
OP_MATCH_START = bytes.fromhex("0314")   # the IND instance; see matchstart_opcode()
OP_PING = bytes.fromhex("0e14")   # the IND instance; build_ping_packet() is region-aware
DISCONNECT_OPCODES = ("0b00", "0c00", "1e00")
ASSIGNMENT_OPCODE = "0300"

DEFAULT_WAIT_0300_S = 90.0


def region_byte(region: str) -> int:
    r = str(region).upper()
    if r == "BD":
        return 0x19
    if r == "IND":
        return 0x14
    return 0x15


def matchstart_opcode(region: str) -> bytes:
    """The MatchStart TCP opcode for a region: 0x03 || region byte
    (BD 0319 / IND 0314 / other 0315)."""
    return bytes([0x03, region_byte(region)])


def _aes_encrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
    return AES.new(key, AES.MODE_CBC, iv).encrypt(pad(data, AES.block_size))


def build_ping_packet(key: bytes, iv: bytes,
                      send_len_bytes: int = 4,
                      region: str = "BD") -> bytes:
    """The gateway encrypted ping frame: [0x0e][region][len]
    [AES(b"\\x08\\x20")] with the session key/iv.

    CAPTURE FIX (2026-12-03, SB Capture session of the genuine
    client): the opcode's second byte is the REGION byte — the
    genuine BD client sends 0e19. This builder previously emitted
    the hardcoded OP_PING 0e14 (the IND region byte) on every
    session, so a BD presence connection announced itself with an
    India-flavoured ping. The genuine client also sends this frame
    only rarely (see build_poke_packet for its real idle cadence)."""
    body = _aes_encrypt(b"\x08\x20", key, iv)
    return (bytes([0x0E, region_byte(region)])
            + len(body).to_bytes(int(send_len_bytes), "big") + body)


def build_poke_packet(region: str = "BD") -> bytes:
    """The genuine client's idle keepalive: a bare 2-byte
    [0x02][region] poke every ~8 s (SB Capture, 2026-12-03: a
    metronomic 8.0 s cadence across minutes of lobby idle, each
    answered by a tiny server frame). Fix round 2 removed this
    frame on the theory that it caused the server's 0b00
    disconnects; the capture refutes that — the genuine client
    sends it continuously and stays online, and the 0b00s are
    auth-admission refusals that arrive before any keepalive."""
    return bytes([0x02, region_byte(region)])


# ── minimal protobuf reader (0300 payloads) ──────────────────────────
def _read_varint(buf, off):
    r, s = 0, 0
    while True:
        if off >= len(buf):
            raise ValueError("eof")
        b = buf[off]
        off += 1
        r |= (b & 0x7F) << s
        if not (b & 0x80):
            return r, off
        s += 7
        if s > 63:
            raise ValueError("long")


def _decode_len(raw, depth):
    if raw and all(32 <= b < 127 or b in (9, 10, 13) for b in raw):
        try:
            return raw.decode("utf-8")
        except Exception:
            pass
    if depth < 4 and len(raw) >= 2:
        try:
            sub, used = _parse(raw, depth + 1)
            if used == len(raw) and sub:
                return sub
        except Exception:
            pass
    try:
        return raw.decode("utf-8")
    except Exception:
        return raw


def _parse(buf, depth=0):
    out, off = {}, 0
    while off < len(buf):
        try:
            tag, off = _read_varint(buf, off)
        except Exception:
            break
        f, w = tag >> 3, tag & 7
        if f == 0:
            break
        try:
            if w == 0:
                v, off = _read_varint(buf, off)
            elif w == 1:
                v = buf[off:off + 8]; off += 8
            elif w == 2:
                ln, off = _read_varint(buf, off)
                chunk = buf[off:off + ln]; off += ln
                v = _decode_len(chunk, depth)
            elif w == 5:
                v = buf[off:off + 4]; off += 4
            else:
                break
        except Exception:
            break
        if f in out:
            out[f] = out[f] + [v] if isinstance(out[f], list) else [out[f], v]
        else:
            out[f] = v
    return out, off


def parse_proto(data: bytes) -> dict:
    try:
        return _parse(data, 0)[0]
    except Exception:
        return {}


def first(d, k, default=None):
    v = d.get(k, default)
    if isinstance(v, list):
        v = v[0] if v else default
    return v


def to_int(v, default=0):
    v = first({0: v}, 0)
    if v is None:
        return default
    if isinstance(v, int):
        return v
    if isinstance(v, bytes):
        try:
            return int(v.decode("ascii", "ignore"))
        except Exception:
            return default
    try:
        return int(v)
    except Exception:
        return default


def to_str(v, default=""):
    v = first({0: v}, 0)
    if v is None:
        return default
    if isinstance(v, bytes):
        try:
            return v.decode("utf-8", "ignore")
        except Exception:
            return default
    return str(v)


# ── 0300 assignment parsing ──────────────────────────────────────────
_HEX32 = set("0123456789abcdefABCDEF")
_IP_RE = re.compile(rb"((?:\d{1,3}\.){3}\d{1,3}:\d{1,5})")
_HEX32_RE = re.compile(rb"([0-9a-fA-F]{32})")
_JWT_RE = re.compile(rb"eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+")


def _is_hex32(s):
    return (isinstance(s, str) and len(s) == 32
            and all(c in _HEX32 for c in s))


def _is_mask(s):
    return (isinstance(s, str) and len(s) == 5 and s.isdigit()
            and sorted(s) == sorted("01234"))


def _walk_find(obj, pred):
    if isinstance(obj, dict):
        for v in obj.values():
            r = _walk_find(v, pred)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for x in obj:
            r = _walk_find(x, pred)
            if r is not None:
                return r
    elif pred(obj):
        return obj
    return None


def _scan_ips(payload):
    out = []
    for m in _IP_RE.finditer(payload):
        s = m.group(1).decode("ascii", "ignore")
        try:
            h, p = s.rsplit(":", 1)
            if all(0 <= int(x) <= 255 for x in h.split(".")) and 0 < int(p) < 65536:
                if s not in out:
                    out.append(s)
        except Exception:
            pass
    return out


def extract_448_fields(payload: bytes) -> dict:
    """Fields of the 0300 response that the client copies into cmd 448
    (a0 / mode_id / slot_byte / hot_update_url / room_x), found by locating
    the sub-message whose field 3 is the 32-hex UDP key. Independent of how
    parse_0300 found the server/key/token."""
    out = {}

    def walk(d, parent):
        if not isinstance(d, dict):
            return None
        if _is_hex32(to_str(first(d, 3))):
            return d, parent
        for v in d.values():
            for item in (v if isinstance(v, list) else [v]):
                r = walk(item, d)
                if r:
                    return r
        return None

    for off in range(0, min(65, len(payload))):
        try:
            outer = parse_proto(payload[off:])
        except Exception:
            continue
        if not outer:
            continue
        found = walk(outer, None)
        if not found:
            continue
        sub, parent = found
        for key_, f_ in (("a0", 6), ("mode_id", 7), ("slot_byte", 8)):
            v_ = to_int(first(sub, f_), -1)
            if v_ >= 0:
                out[key_] = v_
        u_ = to_str(first(sub, 39))
        if u_.startswith("http"):
            out["hot_update_url"] = u_
        x_ = to_int(first(parent or outer, 2), -1)
        if x_ >= 0:
            out["room_x"] = x_
        if len(out) >= 4:
            return out

    # raw-pattern fallbacks (captured-packet byte shapes)
    m = re.search(rb"\x30([\x01-\x7f])\x38([\x01-\x7f])\x40([\x01-\x7f])\x68", payload)
    if m:
        out.setdefault("a0", m.group(1)[0])
        out.setdefault("mode_id", m.group(2)[0])
        out.setdefault("slot_byte", m.group(3)[0])
    m = re.search(rb"\x10([\x01-\x7f])\x20([\x01-\x7f])\x2a", payload[:80])
    if m:
        out.setdefault("room_x", m.group(1)[0])
    m = re.search(rb"https://dl[\x21-\x7e]+", payload)
    if m:
        out.setdefault("hot_update_url", m.group(0).decode())
    return out


@dataclass
class MatchAssignment:
    """Parsed 0300: everything match_session.py needs to join the match."""
    account_id: int = 0
    match_id: int = 0
    token: str = ""
    server: str = ""          # "host:port" of the UDP match server
    udp_key: str = ""         # 32 hex chars = 16 bytes
    mask: str = ""            # header layout permutation of "01234"
    extra448: dict = field(default_factory=dict)
    # Live gateway connection (GatewayHandle), attached by
    # Matchmaker.matchmake() on success — the gateway connection stays
    # open for the whole UDP session (see GatewayHandle). The caller
    # owns it and must close it when the session ends. None for
    # assignments built any other way (parsers, tests).
    gateway: object = field(default=None, repr=False, compare=False)

    @property
    def host(self) -> str:
        return self.server.rsplit(":", 1)[0] if ":" in self.server else self.server

    @property
    def port(self) -> int:
        try:
            return int(self.server.rsplit(":", 1)[1])
        except Exception:
            return 0

    @property
    def key_bytes(self) -> bytes:
        return bytes.fromhex(self.udp_key)


def parse_0300(payload: bytes, fallback_account_id: int = 0) -> Optional[MatchAssignment]:
    """Parse a 0300 payload. Strategy, in order: structured protobuf walk
    of the outer message and its field-5 sub-message; whole-tree searches
    for the key/mask/server/token shapes; finally raw regex scans of the
    payload. Returns None when server+key+token cannot all be found."""
    account_id = 0
    match_id = 0
    server = udp_key = token = mask = ""
    extra448 = {}

    def _take(d):
        nonlocal match_id, server, udp_key, token, mask
        if not match_id:
            match_id = to_int(first(d, 1))
        s = to_str(first(d, 2))
        if s and ":" in s and not server:
            server = s
        k = to_str(first(d, 3))
        if _is_hex32(k) and not udp_key:
            udp_key = k
        t = to_str(first(d, 4))
        if isinstance(t, str) and t.count(".") == 2 and len(t) > 50 and not token:
            token = t
        m = to_str(first(d, 42))
        if _is_mask(m) and not mask:
            mask = m

    for off in range(0, min(65, len(payload))):
        outer = parse_proto(payload[off:])
        if not outer:
            continue
        oid = to_int(first(outer, 1))
        if oid and not account_id:
            account_id = oid
        sub = first(outer, 5)
        if isinstance(sub, dict):
            _take(sub)
            if not extra448:
                for key_, f_ in (("a0", 6), ("mode_id", 7), ("slot_byte", 8)):
                    v_ = to_int(first(sub, f_), -1)
                    if v_ >= 0:
                        extra448[key_] = v_
                # the same sub-message fields under their schema
                # names (tcp.MatchmakingSussNtf: 5 sleep_ms,
                # 6 map_id, 7 game_mode, 8 match_mode) — the 448
                # build + the round log use these; a0/mode_id/
                # slot_byte above are the legacy aliases the 448
                # override rule consumes (2026-12-04 logging fix:
                # the phone run's log could not even state the
                # assignment's mode because these were never kept)
                for key_, f_ in (("sleep_ms", 5), ("map_id", 6),
                                 ("game_mode", 7), ("match_mode", 8)):
                    v_ = to_int(first(sub, f_), -1)
                    if v_ >= 0:
                        extra448[key_] = v_
                u_ = to_str(first(sub, 39))
                if u_.startswith("http"):
                    extra448["hot_update_url"] = u_
                x_ = to_int(first(outer, 2), -1)
                if x_ >= 0:
                    extra448["room_x"] = x_
        if not (server and udp_key and token):
            if not udp_key:
                cand = _walk_find(outer, lambda v: _is_hex32(v) if isinstance(v, str) else False)
                if cand:
                    udp_key = cand
            if not mask:
                cand = _walk_find(outer, lambda v: _is_mask(v) if isinstance(v, str) else False)
                if cand:
                    mask = cand
            if not server:
                cand = _walk_find(outer, lambda v: isinstance(v, str) and ":" in v
                                  and "." in v.split(":")[0] and v.split(":")[-1].isdigit())
                if cand:
                    server = cand
            if not token:
                cand = _walk_find(outer, lambda v: isinstance(v, str) and v.count(".") == 2
                                  and len(v) > 50 and v.startswith("eyJ"))
                if cand:
                    token = cand
        if server and udp_key and token:
            break

    if not (server and udp_key and token):
        cands = _scan_ips(payload)
        mk = _HEX32_RE.search(payload)
        mj = _JWT_RE.search(payload)
        if cands and mk and mj:
            server = server or cands[0]
            udp_key = udp_key or mk.group(1).decode()
            token = token or mj.group(0).decode()

    if not (server and udp_key and token):
        logger.warning("0300 parse failed: server/key/token not all found")
        return None
    if not _is_mask(mask):
        mask = ""
    if not account_id:
        try:
            p = token.split(".")[1]
            p += "=" * (-len(p) % 4)
            claims = json.loads(base64.urlsafe_b64decode(p))
            for k in ("account_id", "uid", "sub"):
                if claims.get(k):
                    account_id = int(claims[k])
                    break
        except Exception:
            pass
    if not account_id:
        account_id = fallback_account_id
    if not match_id:
        match_id = account_id
    return MatchAssignment(
        account_id=account_id, match_id=match_id, token=token, server=server,
        udp_key=udp_key, mask=mask,
        extra448=extra448 or extract_448_fields(payload))


# ── MatchStart template ──────────────────────────────────────────────
def load_matchstart_template(path: Optional[Path] = None,
                             mode: str = "cs_ranked") -> bytes:
    p = Path(path) if path else template_path_for_mode(mode)
    return bytes.fromhex(p.read_text().strip())


def _encode_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            b |= 0x80
        out.append(b)
        if not n:
            return bytes(out)


def _field_spans(buf: bytes):
    """Yield (field_no, wire, tag_start, len_start, val_start, val_end)
    for each top-level field of a protobuf buffer."""
    off = 0
    while off < len(buf):
        try:
            tag, p = _read_varint(buf, off)
        except Exception:
            return
        f, w = tag >> 3, tag & 7
        if f == 0:
            return
        try:
            if w == 0:
                _, p2 = _read_varint(buf, p)
                yield (f, w, off, p, p, p2)
                off = p2
            elif w == 2:
                ln, p2 = _read_varint(buf, p)
                yield (f, w, off, p, p2, p2 + ln)
                off = p2 + ln
            elif w == 1:
                yield (f, w, off, p, p, p + 8)
                off = p + 8
            elif w == 5:
                yield (f, w, off, p, p, p + 4)
                off = p + 4
            else:
                return
        except Exception:
            return


def _patch_bytes(buf: bytes, marker_off: int, marker: bytes,
                 new_digits: bytes) -> Optional[bytes]:
    """Structural patch: descend the length-delimited field chain that
    contains the marker, replace the leaf string (exactly
    '<MARKER><digits>'), and re-encode the length prefix of EVERY
    enclosing field so the message stays well-formed when the digit
    count changes. All other bytes are copied verbatim."""
    for (_f, w, _ts, ls, vs, ve) in _field_spans(buf):
        if w != 2 or not (vs <= marker_off < ve):
            continue
        value = buf[vs:ve]
        rel = marker_off - vs
        if value.startswith(marker) and len(value) > len(marker) \
                and value[len(marker):].isdigit():
            new_value = marker + new_digits
        else:
            new_value = _patch_bytes(value, rel, marker, new_digits)
            if new_value is None:
                return None
        return buf[:ls] + _encode_varint(len(new_value)) + new_value + buf[ve:]
    return None


def patch_account_id(template: bytes, new_uid) -> bytes:
    """Patch the account id embedded in the captured MatchStart template:
    it sits as ASCII digits right after a '<REGION>_NOTINIT?' marker
    (in the capture: field path 2/12/1). Same digit count -> plain
    splice. Different count -> structural patch that fixes the length
    prefix of every enclosing field (falling back to the immediate
    field's length byte if the structure cannot be walked)."""
    raw = bytes(template)
    for marker in (b"INDIA_NOTINIT?", b"BD_NOTINIT?", b"US_NOTINIT?"):
        idx = raw.find(marker)
        if idx < 0:
            continue
        start = idx + len(marker)
        end = start
        while end < len(raw) and 0x30 <= raw[end] <= 0x39:
            end += 1
        if end == start:
            return raw
        new = str(new_uid).encode("ascii")
        if end - start == len(new):
            return raw[:start] + new + raw[end:]
        patched = _patch_bytes(raw, idx, marker, new)
        if patched is not None:
            return patched
        # fallback: adjust only the immediate field's 1-byte length
        out = bytearray(raw[:start] + new + raw[end:])
        delta = len(new) - (end - start)
        if idx >= 2 and out[idx - 2] == 0x0A and out[idx - 1] < 0x80:
            n = out[idx - 1] + delta
            if 0 <= n < 0x80:
                out[idx - 1] = n
        return bytes(out)
    return raw


def build_matchstart(account_id, template: Optional[bytes] = None,
                     mode: str = "cs_ranked") -> bytes:
    if template is None:
        template = load_matchstart_template(mode=mode)
    return patch_account_id(template, account_id)


def build_br_matchstart(account_id, template: Optional[bytes] = None, *,
                        region: str = "BD",
                        remote_version: Optional[str] = None) -> bytes:
    """Build the plain (pre-AES) Battle Royale StartMatch packet from
    the BR capture: schema-patch every region_list entry to the
    account's region and client_version.remote_version to the version
    the account's own login presented (never the capture's stale one).

    The BR capture carries NO account identity (no <REGION>_NOTINIT?
    marker — in this flow identity rides in the gateway auth packet),
    so patch_account_id is a deliberate no-op on it; it is still applied
    so a future BR capture that does embed the marker patches exactly
    like the CS one. AES encryption + regional-opcode framing happen in
    Matchmaker._send_matchstart, shared with the CS path."""
    if template is None:
        template = load_matchstart_template(mode="br")
    plain = patch_account_id(template, account_id)
    return patch_startmatch_fields(plain, region=region,
                                    remote_version=remote_version)


# ── StartMatch schema patching (region / remote_version) ─────────────
# The StartMatch protobuf schema (protocol facts from the game's own
# message definitions, cross-checked 2026-12-02):
#   StartUDPMatch.main            = field 2  (message)
#   main.region_list              = field 7  (repeated message)
#   main.region_list[].region     = field 3  (string)
#   main.client_version           = field 12 (message)
#   main.client_version.remote_version = field 8 (string)
# A second implementation patches exactly these two values in its
# captured packet before sending; our capture is IND-flavoured, so a BD
# run must rewrite them or the packet contradicts the account's region.
def _patch_path(buf: bytes, path, new_value: bytes) -> Optional[bytes]:
    """Replace the value of EVERY length-delimited field at the end of
    `path` (a list of field numbers) inside `buf`, re-encoding the
    length prefix of every enclosing field. Returns the patched buffer,
    or None when no field on the path exists in `buf`."""
    target = path[0]
    out = bytearray()
    pos = 0
    hit = False
    for (f, w, _ts, ls, vs, ve) in _field_spans(buf):
        if w != 2 or f != target:
            continue
        out += buf[pos:ls]
        if len(path) == 1:
            new_val = new_value
        else:
            new_val = _patch_path(buf[vs:ve], path[1:], new_value)
            if new_val is None:
                return None
        out += _encode_varint(len(new_val)) + new_val
        pos = ve
        hit = True
    if not hit:
        return None
    out += buf[pos:]
    return bytes(out)


def patch_startmatch_fields(packet: bytes, *, region: Optional[str] = None,
                            remote_version: Optional[str] = None) -> bytes:
    """Rewrite the region entries and/or the remote_version inside a
    StartMatch packet per the schema above. Defensive by design: a
    packet whose shape does not carry the schema path (e.g. a capture
    from another mode) is returned byte-identical, never corrupted."""
    out = bytes(packet)
    if region:
        patched = _patch_path(out, [2, 7, 3], str(region).upper().encode())
        if patched is not None:
            out = patched
    if remote_version:
        patched = _patch_path(out, [2, 12, 8], str(remote_version).encode())
        if patched is not None:
            out = patched
    return out


# ── TCP framing ──────────────────────────────────────────────────────
class FrameReader:
    """Gateway framing: [opcode:2][length:3 BE][payload]."""

    def __init__(self, reader: asyncio.StreamReader):
        self.reader = reader
        self.buf = b""

    async def _fill(self, n, timeout):
        if len(self.buf) >= n:
            return True
        dl = time.time() + timeout
        while len(self.buf) < n:
            rem = dl - time.time()
            if rem <= 0:
                return False
            try:
                chunk = await asyncio.wait_for(self.reader.read(65536), timeout=rem)
            except asyncio.TimeoutError:
                return False
            if not chunk:
                return False
            self.buf += chunk
        return True

    async def next_frame(self, timeout=1.5):
        if not await self._fill(5, timeout):
            return None
        op = self.buf[:2]
        ln = int.from_bytes(self.buf[2:5], "big")
        if ln <= 0 or ln > 65535:
            self.buf = self.buf[1:]
            return None
        if not await self._fill(5 + ln, timeout):
            return None
        payload = self.buf[5:5 + ln]
        self.buf = self.buf[5 + ln:]
        return op, payload


async def _open_gateway(host: str, port: int, proxy_url: str = ""):
    """Open the gateway TCP connection — through the BD SOCKS proxy when
    BD_PROXY_URL is set, so the matchmaking TCP leg leaves from the same
    route as the login (connection.py does the same for its sockets)."""
    px = (proxy_url or os.environ.get("BD_PROXY_URL") or "").strip()
    if px:
        try:
            from python_socks.async_.asyncio import Proxy
            proxy = Proxy.from_url(px)
            sock = await proxy.connect(dest_host=host, dest_port=port, timeout=20)
            return await asyncio.open_connection(sock=sock)
        except Exception as e:
            logger.warning(f"socks connect failed ({e}) — falling back to direct")
    return await asyncio.open_connection(host, port)


class GatewayHandle:
    """A live gateway TCP connection, kept open for the duration of one
    UDP match session (UDP_RX_RESEARCH_2026-12-03 finding #1).

    Matchmaker.matchmake() attaches one of these to the returned
    MatchAssignment (`assignment.gateway`) instead of closing the
    connection the moment the 0300 arrives: the reference flow keeps
    the gateway connection open — and keeps reading it — for the whole
    match, and the leading hypothesis for our rx=0 is that the gateway
    tears the assignment down when the TCP session drops.

    The handle owns the connection: the heartbeat task keeps running
    while it is open, and a background drain task keeps reading gateway
    frames (logging their opcodes) so the receive buffer never stalls.
    The CALLER owns closing: `await handle.close()` once the UDP
    session ends. close() is idempotent."""

    def __init__(self, reader: asyncio.StreamReader,
                 writer: asyncio.StreamWriter, frames: FrameReader,
                 stop_hb: asyncio.Event, heartbeat_task: "asyncio.Task"):
        self.reader = reader
        self.writer = writer
        self.frames = frames
        self._stop_hb = stop_hb
        self._heartbeat_task = heartbeat_task
        self._drain_task: Optional[asyncio.Task] = None
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed or self.writer.is_closing()

    def start_drain(self):
        """Begin draining gateway frames in the background (matchmake()
        calls this right after the 0300 has been consumed)."""
        if self._drain_task is None and not self._closed:
            self._drain_task = asyncio.create_task(self._drain_loop())

    async def _drain_loop(self):
        while not self._closed:
            try:
                frame = await self.frames.next_frame(timeout=2)
            except asyncio.CancelledError:
                raise
            except Exception:
                break
            if frame is None:
                if self.writer.is_closing() or self.reader.at_eof():
                    break
                continue
            opcode, payload = frame
            logger.info(f"gateway frame during session: "
                        f"op={opcode.hex()} len={len(payload)}")

    async def close(self):
        if self._closed:
            return
        self._closed = True
        self._stop_hb.set()
        if self._drain_task is not None:
            self._drain_task.cancel()
            try:
                await self._drain_task
            except BaseException:
                pass
            self._drain_task = None
        try:
            await asyncio.wait_for(self._heartbeat_task, timeout=2.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            self._heartbeat_task.cancel()
        except Exception:
            pass
        try:
            self.writer.close()
            await self.writer.wait_closed()
        except Exception:
            pass


class Matchmaker:
    """One matchmaking attempt: connect -> auth -> MatchStart -> 0300.

    session_key/session_iv are the MajorLogin session AES key/IV (fields
    22/23 of the login reply); jwt/account_id/kts come from the same login.

    On success the returned assignment carries the LIVE gateway
    connection as `assignment.gateway` (a GatewayHandle): the
    connection is NOT closed here — the caller owns it and must
    `await assignment.gateway.close()` when its UDP session ends. On
    failure (None) everything is closed before returning, as before.
    """

    def __init__(self, online_addr: str, *, session_key: bytes, session_iv: bytes,
                 jwt: str, account_id: int, kts: int, region: str = "BD",
                 template: Optional[bytes] = None, mode: str = "cs_ranked",
                 send_len_bytes: int = 4,
                 wait_0300_s: float = DEFAULT_WAIT_0300_S,
                 proxy_url: str = "",
                 client_version: Optional[str] = None,
                 require_mask: bool = True):
        host, _, port = online_addr.rpartition(":")
        self.host = host
        self.port = int(port)
        self.key = session_key
        self.iv = session_iv
        self.jwt = jwt
        self.account_id = int(account_id)
        self.kts = int(kts)
        self.region = region
        self.template = template
        self.mode = str(mode).lower()
        # the StartMatch packet's remote_version is patched to this when
        # given (the version the account's own login presented)
        self.client_version = client_version
        self.send_len_bytes = int(send_len_bytes)
        self.wait_0300_s = wait_0300_s
        # The header mask only exists in the mask framing's model of the
        # 0300; the JXE framing has no mask concept (diff doc §16), so a
        # jxe-framing caller passes require_mask=False and a maskless
        # assignment is accepted instead of discarded.
        self.require_mask = bool(require_mask)
        self.proxy_url = proxy_url
        self._writer: Optional[asyncio.StreamWriter] = None
        self._stop_hb: Optional[asyncio.Event] = None

    async def matchmake(self) -> Optional[MatchAssignment]:
        # Resolve the MatchStart template BEFORE touching the network:
        # a mode whose capture is missing (lone_wolf today) must fail
        # here with a clear reason, not after a gateway login.
        if self.template is None:
            try:
                self.template = load_matchstart_template(mode=self.mode)
            except FileNotFoundError:
                logger.error(
                    f"no MatchStart template for mode {self.mode!r} "
                    f"({template_path_for_mode(self.mode).name} missing) — "
                    "this mode cannot run until its packet is captured; "
                    "see matchstart_template_lone_wolf.MISSING.md")
                return None
            except ValueError as e:
                logger.error(f"template resolution failed: {e}")
                return None
        try:
            reader, writer = await asyncio.wait_for(
                _open_gateway(self.host, self.port, self.proxy_url), timeout=25)
        except Exception as e:
            logger.warning(f"gateway connect failed: {e}")
            return None
        self._writer = writer
        fr = FrameReader(reader)
        handle: Optional[GatewayHandle] = None
        try:
            sock = writer.get_extra_info("socket")
            if sock:
                try:
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                except Exception:
                    pass
            if not await self._auth(fr):
                logger.warning("gateway auth: no response")
                return None
            await self._send_matchstart()
            self._stop_hb = asyncio.Event()
            hb = asyncio.create_task(self._heartbeat_loop())
            assignment = None
            try:
                assignment = await self._wait_for_0300(fr)
            finally:
                if assignment is None:
                    # failure: stop the heartbeat here; the outer
                    # finally below closes the connection.
                    self._stop_hb.set()
                    try:
                        await asyncio.wait_for(hb, timeout=2.0)
                    except (asyncio.TimeoutError, asyncio.CancelledError):
                        hb.cancel()
            if assignment is None:
                return None
            # SUCCESS: the gateway connection stays OPEN for the whole
            # UDP session (UDP_RX_RESEARCH_2026-12-03 finding #1 — the
            # reference flow keeps it open and keeps reading it; closing
            # it at the 0300 may tear the assignment down server-side).
            # The heartbeat keeps running and a drain task keeps reading
            # gateway frames; the caller owns the handle and closes it
            # after its session ends.
            handle = GatewayHandle(reader, writer, fr, self._stop_hb, hb)
            handle.start_drain()
            assignment.gateway = handle
            return assignment
        finally:
            if handle is None:
                try:
                    writer.close()
                    await writer.wait_closed()
                except Exception:
                    pass
                self._writer = None

    async def _auth(self, fr: FrameReader) -> bool:
        auth_enc = _aes_encrypt(self.jwt.encode(), self.key, self.iv)
        auth_pkt = (
            bytes([0x83, region_byte(self.region)])
            + self.account_id.to_bytes(8, "big")
            + self.kts.to_bytes(4, "big")
            + b"\x00\x00\x00\x00"
            + len(auth_enc).to_bytes(4, "big")
            + auth_enc
        )
        self._writer.write(auth_pkt)
        await self._writer.drain()
        ack = await fr.next_frame(timeout=3)
        return ack is not None

    async def _send_matchstart(self):
        if self.mode == "br":
            # BR capture: region + remote_version schema patch (the
            # capture's own values are stale EUROPE / 1.130.22); no
            # account-id splice exists in this flow.
            plain = build_br_matchstart(
                self.account_id, self.template, region=self.region,
                remote_version=self.client_version)
        else:
            plain = build_matchstart(self.account_id, self.template)
            # region + remote_version per the StartMatch schema: our
            # capture is IND-flavoured, so without this a BD account's
            # packet would claim the wrong region/version (see
            # patch_startmatch_fields).
            plain = patch_startmatch_fields(
                plain, region=self.region, remote_version=self.client_version)
        enc = _aes_encrypt(plain, self.key, self.iv)
        self._writer.write(matchstart_opcode(self.region)
                           + len(enc).to_bytes(self.send_len_bytes, "big") + enc)
        await self._writer.drain()

    def _ping_packet(self) -> bytes:
        return build_ping_packet(self.key, self.iv, self.send_len_bytes,
                                 region=self.region)

    async def _heartbeat_loop(self, interval: float = 1.0):
        pkt = self._ping_packet()
        while not self._stop_hb.is_set():
            try:
                if self._writer.is_closing():
                    break
                self._writer.write(pkt)
                await self._writer.drain()
            except Exception:
                break
            try:
                await asyncio.wait_for(self._stop_hb.wait(), timeout=interval)
                break
            except asyncio.TimeoutError:
                pass

    async def _wait_for_0300(self, fr: FrameReader) -> Optional[MatchAssignment]:
        t0 = time.time()
        while time.time() - t0 < self.wait_0300_s:
            frame = await fr.next_frame(timeout=2)
            if not frame:
                continue
            opcode, payload = frame
            hex_op = opcode.hex()
            if hex_op == ASSIGNMENT_OPCODE:
                if len(payload) < 300:
                    continue
                m = parse_0300(payload, fallback_account_id=self.account_id)
                if not m:
                    logger.warning("0300 received but parsing failed")
                    return None
                if not m.mask and self.require_mask:
                    logger.warning("0300 parsed but carries no header mask")
                    return None
                logger.info(f"match assigned: server={m.server} match_id={m.match_id}")
                return m
            if hex_op in DISCONNECT_OPCODES:
                logger.warning(f"server disconnected during matchmaking ({hex_op})")
                return None
        logger.warning("0300 wait timed out — match did not form "
                       "(or the MatchStart template has rotted)")
        return None
