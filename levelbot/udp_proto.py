"""
UDP match-server wire codec — our own implementation of the protocol facts
established in UDP_UPGRADE_DESIGN.md (header layout, TEA body crypto, packet
builders for HELLO / ACK / AUTH 447 / AUTH 448 / PING).

Protocol facts (from the design doc's reference study — wire format, not
seller code):
  * Every packet is [msg_key:1][crc7:1][header fields][extra?][body].
  * The header field ORDER is given by a per-match "mask" string: a
    permutation of "01234" (reliable packets) or the mask with "2" removed
    (non-reliable). Field ids: 0=sendOption(1B), 1=cmd(2B), 2=orderId(2B),
    3=flags(1B), 4=length(2B). Values are XOR-obfuscated with the first byte
    of the 16-byte UDP key (2-byte fields with the doubled byte).
  * crc7 is a table-driven CRC-7 over everything after the crc byte.
  * Bodies with flags&1 are encrypted: custom padding, then a TEA block
    cipher (16 rounds) in a chained mode where each block is XORed with the
    previous ciphertext AND the previous plaintext before/after the cipher.
  * cmd 447 carries the head of the match token, cmd 448 the tail
    (tail ~= 2/13 of the token), plus player/match ids and device fields.

SAFETY (Selim's requirement, 2026-11-29): cmd 448's device identity fields
(device_hash / device_fingerprint) are PER-ACCOUNT values. The builders
refuse to run without them — there is deliberately no shared/default device
identity in this module, so two accounts can never accidentally present the
same fingerprint.
"""

import random
import struct
import time
from dataclasses import dataclass
from typing import Optional

# ── wire constants ───────────────────────────────────────────────────
FIELD_SIZES = {0: 1, 1: 2, 2: 2, 3: 1, 4: 2}
FIELD_NAMES = {0: "sendOption", 1: "cmd", 2: "orderId", 3: "flags", 4: "length"}
DEFAULT_MASK = "03421"

MSG_KEY_HELLO = 0x63
MSG_KEY_ACK_HELLO = 0x5B
MSG_KEY_ACK = 0x68
MSG_KEY_AUTH_447 = 0x5E
MSG_KEY_AUTH_448 = 0x5D
MSG_KEY_PING_POOL = (0x66, 0x6D, 0x69, 0x6C, 0x6B, 0x6E, 0x6F, 0x70)

CMD_NAMES = {
    1: "HELLO", 2: "ACK", 3: "PING",
    100: "MATCH_INIT", 103: "MATCH_END", 104: "START_FIRE", 107: "DEAD",
    117: "PLAYER_STATE",
    121: "ZONE_TICK", 134: "cmd_134", 144: "cmd_144",
    176: "DATA", 447: "AUTH#1", 448: "AUTH#2",
    551: "ZONE_DMG", 849: "DATA",
    1900: "SYNC_1900", 1901: "SYNC_1901",
    2000: "ECHO_TICK", 2001: "MOVE",
    2003: "OBJ_2003", 2011: "SELF_TICK", 2012: "PLAYER_LIST",
}

CMD_HELLO = 1
CMD_ACK = 2
CMD_PING = 3
CMD_AUTH1 = 447
CMD_AUTH2 = 448
CMD_SPAWN = 2001
JOIN_CONFIRM_CMDS = (99, 176, 849)


def cmd_name(cmd: int) -> str:
    return CMD_NAMES.get(cmd, f"cmd_{cmd}")


# ── CRC-7 ────────────────────────────────────────────────────────────
_CRC7_TABLE = bytes([
    0, 9, 18, 27, 36, 45, 54, 63, 72, 65, 90, 83, 108, 101, 126, 119, 25, 16, 11, 2, 61, 52, 47, 38,
    81, 88, 67, 74, 117, 124, 103, 110, 50, 59, 32, 41, 22, 31, 4, 13, 122, 115, 104, 97, 94, 87,
    76, 69, 43, 34, 57, 48, 15, 6, 29, 20, 99, 106, 113, 120, 71, 78, 85, 92, 100, 109, 118, 127,
    64, 73, 82, 91, 44, 37, 62, 55, 8, 1, 26, 19, 125, 116, 111, 102, 89, 80, 75, 66, 53, 60, 39,
    46, 17, 24, 3, 10, 86, 95, 68, 77, 114, 123, 96, 105, 30, 23, 12, 5, 58, 51, 40, 33, 79, 70,
    93, 84, 107, 98, 121, 112, 7, 14, 21, 28, 35, 42, 49, 56, 65, 72, 83, 90, 101, 108, 119, 126,
    9, 0, 27, 18, 45, 36, 63, 54, 88, 81, 74, 67, 124, 117, 110, 103, 16, 25, 2, 11, 52, 61, 38,
    47, 115, 122, 97, 104, 87, 94, 69, 76, 59, 50, 41, 32, 31, 22, 13, 4, 106, 99, 120, 113, 78,
    71, 92, 85, 34, 43, 48, 57, 6, 15, 20, 29, 37, 44, 55, 62, 1, 8, 19, 26, 109, 100, 127, 118,
    73, 64, 91, 82, 60, 53, 46, 39, 24, 17, 10, 3, 116, 125, 102, 111, 80, 89, 66, 75, 23, 30, 5,
    12, 51, 58, 33, 40, 95, 86, 77, 68, 123, 114, 105, 96, 14, 7, 28, 21, 42, 35, 56, 49, 70, 79,
    84, 93, 98, 107, 112, 121,
])


def crc7(buf: bytes, c: int = 0) -> int:
    c &= 0x7F
    for b in buf:
        c = _CRC7_TABLE[((2 * c) ^ b) & 0xFF] & 0x7F
    return c


# ── TEA body crypto + padding ────────────────────────────────────────
_M32 = 0xFFFFFFFF
_DELTA = 0x9E3779B9
_ROUNDS = 16


def _tea_enc(v0, v1, k):
    s = 0
    for _ in range(_ROUNDS):
        s = (s + _DELTA) & _M32
        v0 = (v0 + ((((v1 << 4) + k[0]) & _M32)
                    ^ ((v1 + s) & _M32)
                    ^ ((v1 >> 5) + k[1]))) & _M32
        v1 = (v1 + ((((v0 << 4) + k[2]) & _M32)
                    ^ ((v0 + s) & _M32)
                    ^ ((v0 >> 5) + k[3]))) & _M32
    return v0, v1


def _tea_dec(v0, v1, k):
    s = (_DELTA * _ROUNDS) & _M32
    for _ in range(_ROUNDS):
        v1 = (v1 - ((((v0 << 4) + k[2]) & _M32)
                    ^ ((v0 + s) & _M32)
                    ^ ((v0 >> 5) + k[3]))) & _M32
        v0 = (v0 - ((((v1 << 4) + k[0]) & _M32)
                    ^ ((v1 + s) & _M32)
                    ^ ((v1 >> 5) + k[1]))) & _M32
        s = (s - _DELTA) & _M32
    return v0, v1


def udp_pad(content: bytes) -> bytes:
    pad_len = (8 - (len(content) + 10) % 8) % 8
    return bytes([pad_len]) + bytes(pad_len + 2) + content + bytes(7)


def udp_unpad(padded: bytes) -> Optional[bytes]:
    if len(padded) < 8 or any(padded[-1 - i] for i in range(7)):
        return None
    n = padded[0] & 7
    s, e = 3 + n, len(padded) - 7
    return padded[s:e] if s < e else b""


def udp_encrypt_body(content: bytes, key: bytes) -> bytes:
    """Pad, then TEA-encrypt in the protocol's chained mode."""
    padded = udp_pad(content)
    k = struct.unpack("<4I", key)
    out = bytearray(len(padded))
    pc, pi = bytes(8), bytes(8)  # previous ciphertext / previous plaintext
    for i in range(0, len(padded), 8):
        d = bytes(a ^ b for a, b in zip(padded[i:i + 8], pc))
        x = struct.pack("<2I", *_tea_enc(*struct.unpack("<2I", d), k))
        c = bytes(a ^ b for a, b in zip(x, pi))
        out[i:i + 8] = c
        pc, pi = c, d
    return bytes(out)


def udp_decrypt_body(body: bytes, key: bytes) -> bytes:
    k = struct.unpack("<4I", key)
    out = bytearray(len(body))
    pc, pi = bytes(8), bytes(8)
    for i in range(0, len(body), 8):
        x = bytes(a ^ b for a, b in zip(body[i:i + 8], pi))
        d = struct.pack("<2I", *_tea_dec(*struct.unpack("<2I", x), k))
        out[i:i + 8] = bytes(a ^ b for a, b in zip(d, pc))
        pc, pi = body[i:i + 8], d
    return bytes(out)


def decrypt_body(body: bytes, key: bytes) -> Optional[bytes]:
    """Decrypt + unpad a received body; None if the padding check fails."""
    if not body or len(body) % 8:
        return None
    return udp_unpad(udp_decrypt_body(body, key))


# ── varint / zigzag helpers ──────────────────────────────────────────
def varint(n: int) -> bytes:
    if n < 0:
        n &= (1 << 64) - 1
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            b |= 0x80
        out.append(b)
        if not n:
            break
    return bytes(out)


def read_varint(buf: bytes, i: int):
    n = shift = 0
    while True:
        c = buf[i]
        i += 1
        n |= (c & 0x7F) << shift
        shift += 7
        if not (c & 0x80):
            return n, i


def zigzag_str(s) -> bytes:
    """Length-prefixed string as the match protocol writes it:
    zigzag-varint of (len << 1) followed by the raw bytes."""
    if isinstance(s, str):
        s = s.encode()
    n = len(s) << 1
    out = bytearray()
    while n > 0x7F:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out) + s


def zz_int(n: int) -> bytes:
    return varint(((n << 1) ^ (n >> 63)) & ((1 << 64) - 1))


def zz_decode(v: int) -> int:
    return (v >> 1) ^ -(v & 1)


# ── packet build / header decode ─────────────────────────────────────
def non_reliable(mask: str) -> str:
    return "".join(c for c in mask if c != "2")


def build_pkt(cmd, content, key, mask, *, reliable=True, order_id=0,
              send_option=1, flags=1, msg_key=None, extra=b""):
    """Assemble one UDP packet. `key` is the 16-byte match key from the
    0300 assignment; `mask` its header-layout string."""
    k0 = key[0]
    if extra:
        flags |= 4
    layout = [int(c) for c in (mask if reliable else non_reliable(mask))]
    body = udp_encrypt_body(content, key) if flags & 1 else content
    values = {0: send_option, 1: cmd, 2: order_id, 3: flags, 4: len(body)}
    head = b""
    for c in layout:
        v, n = values[c], FIELD_SIZES[c]
        head += (bytes([(v ^ k0) & 0xFF]) if n == 1
                 else struct.pack("<H", (v ^ ((k0 << 8) | k0)) & 0xFFFF))
    rest = head + bytes(b ^ k0 for b in extra) + body
    mk = msg_key if msg_key is not None else 90 + random.randrange(20)
    return bytes([mk, crc7(rest)]) + rest


def decode_header(pkt: bytes, key: bytes, mask: str):
    """Parse a received packet's header. Returns a dict with the field
    values plus mask/header_len/extra/crc_ok, or None if neither the
    reliable nor the non-reliable layout fits."""
    if len(pkt) < 8:
        return None
    k0 = key[0]
    v80 = ((k0 << 8) | k0) & 0xFFFF
    crc_ok = (pkt[1] & 0x7F) == crc7(pkt[2:])
    for m in (mask, non_reliable(mask)):
        off, f, valid = 2, {}, True
        for ch in m:
            c = int(ch)
            n = FIELD_SIZES[c]
            if off + n > len(pkt):
                valid = False
                break
            if n == 1:
                f[FIELD_NAMES[c]] = pkt[off] ^ k0
            else:
                f[FIELD_NAMES[c]] = (
                    (pkt[off] | (pkt[off + 1] << 8)) ^ v80) & 0xFFFF
            off += n
        if not valid:
            continue
        if f["flags"] > 7 or f["sendOption"] > 7:
            continue
        extra = 3 if f["flags"] & 4 else 0
        if f["length"] != len(pkt) - off - extra:
            continue
        return {"mask": m, "header_len": off, "extra": extra,
                "crc_ok": crc_ok, **f}
    return None


def packet_body(pkt: bytes, header: dict, key: bytes) -> Optional[bytes]:
    """Extract (and decrypt when flags&1) the body of a received packet."""
    off = header["header_len"] + header.get("extra", 0)
    body = pkt[off:off + header["length"]]
    if header["flags"] & 1:
        return decrypt_body(body, key)
    return body


# ── packet builders ──────────────────────────────────────────────────
def pkt_hello(player_id, suffix, key, mask):
    """cmd 1 HELLO: <len:u32 LE> + "<player_id>_<suffix>" in a
    fixed 16-byte field + 9x00.

    The length prefix is the identity string's ACTUAL length —
    the capture-12 re-mine (2026-12-05) verified 8/8 genuine
    samples (prefix 0f/0e/10 for 15/14/16-char identities) while
    the identity itself stays zero-padded to the 16-byte field.
    The old build hardcoded the prefix to 16, so a shorter
    identity went out claiming length 16. (The wire size does
    NOT change: capture 12's genuine HELLOs measure 50 B at
    14/15-char identities too — the divergence was the prefix
    byte, never the packet size.)"""
    ident = f"{player_id}_{suffix}".encode()
    data = ident[:16] if len(ident) >= 16 else \
        ident + b"\x00" * (16 - len(ident))
    body = struct.pack("<I", len(ident)) + data + b"\x00" * 9
    # msg_key: the genuine client draws it fresh per packet from
    # 0x5a..0x6d (capture 12) — build_pkt's default does exactly
    # that; the old fixed 0x63 came from a single sample.
    return build_pkt(CMD_HELLO, body, key, mask, reliable=True, order_id=0,
                     send_option=1, flags=1)


def pkt_ack(acked, key, mask, style="regular"):
    """cmd 2 ACK of a contiguous order id. style="short" is the HELLO ack.
    The msg_key is drawn fresh per packet like the genuine client's
    (capture 12: its challenge returns differ from the server's ACK
    only in that byte — the packet is rebuilt, not echoed)."""
    body = struct.pack("<H", acked & 0xFFFF)
    return build_pkt(CMD_ACK, body, key, mask, reliable=False, order_id=0,
                     send_option=0, flags=1)


def token_tail_len_for(token: str) -> int:
    """The client splits the 0300 token between cmd 447 (head) and cmd 448
    (tail): tail ~= 2/13 of the token (780-char token -> 660 + 120)."""
    return (2 * len(token)) // 13


def pkt_auth447(token, key, mask, order_id=0, head_len=None, offset=0):
    """cmd 447 AUTH#1: zigzag string of a token segment; carries the JWT.
    head_len=None keeps the legacy ratio split (tail = 2/13 of the
    token); an explicit head_len pins the segment length — the JXE
    layout's fixed 660 (see pkt_auth448_jxe), or one chunk of the
    genuine multi-447 split (see auth447_split), where offset is
    the segment's start inside the token."""
    head = token[offset:offset + head_len] if head_len is not None else \
        token[offset:len(token) - token_tail_len_for(token)]
    return build_pkt(CMD_AUTH1, zigzag_str(head), key, mask,
                     reliable=True, order_id=order_id,
                     send_option=2, flags=1)


# 23-byte constant block inside cmd 448. a0 = field 6 of the 0300
# sub-message (26 in the capture), x = outer field 2 of the 0300 (3 in the
# capture); last byte = 1 << x.
def _m448_a(a0=0x1A, x=3, p=2, last=None):
    if last is None:
        last = (1 << x) & 0xFF
    return (bytes([a0 & 0xFF]) + bytes(6)
            + bytes([0x01, p & 0xFF, x, 0x01, 0x01, 0x04, 0x49, 0x4E, 0x00,
                     x, 0x03, 0x00, 0x01, 0x00, 0x00, last & 0xFF]))


M448_BLOCK16 = bytes.fromhex("0000010000000000010000000000")
M448_TAIL = b"\x02\x00"


def _login_ticks_now() -> int:
    # .NET-ticks-style login timestamp the client embeds in cmd 448.
    return (time.time_ns() // 100) + 621355968000000000 - 400_000_000


def login_ticks_at(unix_ts) -> int:
    """.NET-style ticks for a unix timestamp. Capture 12
    (2026-12-04) proved the genuine 448's ticks field is the
    LOGIN moment's .NET ticks: the identical value in all four
    of the session's 448s, decoding to that session's login
    time — NOT the ping tick and NOT a per-match value."""
    return int((float(unix_ts) + 62135596800) * 10_000_000) \
        - 400_000_000


@dataclass
class Auth448Params:
    """Everything cmd 448 needs beyond the token/ids.

    mode_id/a0/room_x/slot_byte normally come from the 0300 assignment
    (extra448); the rest is session/device data. device_hash and
    device_fingerprint have NO defaults on purpose: they are the account's
    own stable identity and the engine must supply them per account.
    client_version follows the GLOBAL OB55 line (1.132.x) — the version the
    account's own login used; never a stale or other-region build string.
    """
    mode_id: int = 62
    a0: int = 0x1A
    a_p: int = 2
    room_x: int = 3
    a_last: Optional[int] = None
    pre: int = 0x09
    head_last: int = 0
    slot_byte: int = 0x05
    client_version: str = "1.132.1"
    device_id: str = "2019121229"        # global OB55 version code (APK manifest)
    device_hash: Optional[str] = None    # per-account, 64 hex chars
    device_fingerprint: Optional[str] = None  # per-account, 40 hex chars
    client_ip: str = "127.0.0.1"
    hot_update_url: str = ""
    login_ticks: Optional[int] = None
    token_tail_len: Optional[int] = None


_VERSION_PIN = None


def _version_ok(v) -> bool:
    """Version discipline: accept the guestgen2 remote_version pin (the
    version our login actually presents) or the previous genuine global
    line (1.132.x). The pin is read once from guestgen2_config.json.
    Anything else — stale captures (e.g. 1.134.21), other regions, junk —
    is refused. (The 1.132-only check went stale on 2026-12-02 when the
    global line moved to 1.134.x and the live 448 build was refused.)"""
    global _VERSION_PIN
    if _VERSION_PIN is None:
        try:
            import json as _json
            from pathlib import Path as _Path
            _VERSION_PIN = str(_json.loads(
                (_Path(__file__).parent.parent / "guestgen2"
                 / "guestgen2_config.json").read_text())["remote_version"])
        except Exception:
            _VERSION_PIN = ""
    v = str(v)
    return bool(v) and (v == _VERSION_PIN or v.startswith("1.132."))


def pkt_auth448(token, key, mask, player_id, match_id, params: Auth448Params,
                order_id=1):
    """cmd 448 AUTH#2: player/match ids, mode, device identity, token tail."""
    if not params.device_hash or not params.device_fingerprint:
        raise ValueError(
            "cmd 448 requires the account's own device_hash and "
            "device_fingerprint — shared/default device identities are "
            "forbidden (per-account stable identity rule)")
    _dh = str(params.device_hash)
    _fp = str(params.device_fingerprint)
    if len(_dh) != 64 or any(c not in "0123456789abcdefABCDEF" for c in _dh):
        raise ValueError(
            "device_hash must be the account's own 64-hex-char hash "
            f"(got {len(_dh)} chars) — malformed device identity refused")
    if len(_fp) != 40 or any(c not in "0123456789abcdefABCDEF" for c in _fp):
        raise ValueError(
            "device_fingerprint must be the account's own 40-hex-char "
            f"fingerprint (got {len(_fp)} chars) — malformed identity refused")
    if not _version_ok(params.client_version):
        raise ValueError(
            f"client_version {params.client_version!r} is not a known "
            "global line or the login's version pin — version discipline rule")
    tail_len = params.token_tail_len or token_tail_len_for(token)
    tail = token[-tail_len:] if tail_len else ""
    ticks = params.login_ticks if params.login_ticks is not None else _login_ticks_now()
    body = (
        varint(int(player_id))
        + varint(int(match_id))
        + bytes([0x01, params.mode_id & 0xFF])
        + varint(int(match_id))
        + _m448_a(params.a0, params.room_x, params.a_p, params.a_last)
        + zigzag_str(params.client_version)
        + zigzag_str(params.device_id)
        + bytes([0, 0, 0, params.pre & 0xFF, 0, 0, 0, params.head_last & 0xFF])
        + zigzag_str(params.device_fingerprint)
        + b"\x00" * 8
        + zigzag_str(params.hot_update_url)
        + M448_BLOCK16 + bytes([params.slot_byte & 0xFF, 0x00])
        + zz_int(int(ticks)) + M448_TAIL
        + zigzag_str(params.client_ip)
        + zigzag_str(params.device_hash.lower().zfill(64))
        + zigzag_str(tail)
    )
    return build_pkt(CMD_AUTH2, body, key, mask, reliable=True,
                     order_id=order_id, send_option=2, flags=1,
                     msg_key=MSG_KEY_AUTH_448)


# ═════════════════════════════════════════════════════════════════════
# GENUINE entry layout — measured from four SUCCESSFUL genuine match
# entries (Selim's SB Captures 4–7, 2026-12-04; see
# CAPTURE_ANALYSIS_2026-12-03.md, addendum "captures 4–7"). This is
# the layout the real client uses and the match server answers:
#   * 447/448 split: the 447 head per auth447_head_len (A/B rule
#     since 2026-12-05: 1060 above token_len 1160, else 660), the
#     remaining tail in the 448.
#   * 448 body: player/match varints, 01, mode byte = the 0300's
#     game_mode, match varint again, the 23-byte BD/map block
#     (map_id first byte), version "1.132.21", device_id, the 148 B
#     csoversea stronghold block (JX_CSOVERSEA_BLOCK — the same
#     captured constant), small fields, login ticks, 02 00, the
#     match-server IP, the device hash, the token tail. NO login
#     access-token string anywhere.
# ═════════════════════════════════════════════════════════════════════

GENUINE_CLIENT_VERSION = "1.132.21"  # the genuine 448's version (diff #6)
GENUINE_TAIL_KEEP = 131              # legacy constant (the old rule's tail)
GENUINE_HEAD_MAX = 1060
GENUINE_HEAD_SMALL = 660
# A/B (2026-12-05, Lw_Head_Rishu inspection §4.3): the Rishu
# production split threshold — the 447 head is 1060 only ABOVE it.
AB447_HEAD_THRESHOLD = 1160


def auth447_head_len(token_len: int) -> int:
    """The 447/448 token split — A/B build (2026-12-05): head =
    1060 when token_len > 1160, else 660 (the Rishu production
    rule, token_split in Lw_Head_Rishu). The previous rule, head =
    min(1060, token_len − 131), and this one agree at EVERY
    genuine sample (791-char token -> 660; 1233/1425/1671-char
    tokens -> 1060); they diverge only across the unmeasured
    792–1232 band — exactly where the failing phone entries sit
    (token_len 956: old head 825, new head 660, i.e. a 682 B 447
    like the genuine 791-token entry). One live A/B run settles
    which rule the BD server answers."""
    if token_len <= 0:
        return 0
    if token_len > AB447_HEAD_THRESHOLD:
        return GENUINE_HEAD_MAX
    return min(GENUINE_HEAD_SMALL, token_len)


GENUINE_TAIL_MAX = 660   # the 448 tail never exceeds 660 chars


def auth447_split(token_len: int):
    """(447 chunk lengths, 448 tail length) — the FULL split,
    extended by capture 12 (2026-12-04) for long tokens: the first
    447 carries auth447_head_len(len) (the A/B rule — see there);
    while the remaining tail
    would exceed 660, another 447 carries the next 660 chars; the
    448 carries the rest (<= 660). Byte-verified on nine genuine
    entries (captures 4–9 + capture 12): len 1996 -> chunks
    [1060, 660] + tail 276; len 2103 -> [1060, 660] + tail 383;
    len 1671 -> [1060] + tail 611; len 791 -> [660] + tail 131.
    A/B band (unmeasured): len 956 -> [660] + tail 296 under the
    new rule (the old rule gave [825] + tail 131).
    (The pre-capture-12 builder sent ONE 447 and put len − 1060
    in the 448 — a 936-char tail for a 1996 token, a shape the
    genuine client never sends.)"""
    if token_len <= 0:
        return [], 0
    chunks = [auth447_head_len(token_len)]
    off = chunks[0]
    while token_len - off > GENUINE_TAIL_MAX:
        chunks.append(GENUINE_TAIL_MAX)
        off += GENUINE_TAIL_MAX
    return chunks, token_len - off


def _m448_block_genuine(map_id=1, region="BD", x=1):
    """The genuine 448's 23-byte map/region block — byte-verified
    across NINE captured entries (E1–E5 + capture 12, 2026-12-04):
    map_id, 6x00, then 01 02 03 01 01 04 <region:2B> 00 01 <x>
    00 03 01 00 08. Every byte is constant except map_id and <x>;
    <x> was stable per account across that account's matches
    (1 in seven samples, 3 in two) — its semantics are NOT
    attributed. Capture 12 REFUTED the old derivation from the
    0300's outer field 2 ("room_x"): that account's room_x was 3
    while its <x> was 1 in all four entries. Callers pass it via
    GenuineAuth448Params.block_x; the default is the majority
    value 1."""
    seg = (bytes([0x01, 0x02, 0x03, 0x01, 0x01, 0x04])
           + str(region).encode()[:2].ljust(2, b"\x00")
           + bytes([0x00, 0x01, x & 0xFF, 0x00, 0x03, 0x01, 0x00,
                    0x08]))
    return bytes([map_id & 0xFF]) + bytes(6) + seg


@dataclass
class GenuineAuth448Params:
    """cmd 448 inputs for the GENUINE layout (captures 4–7).

    mode_id is the 0300 assignment's game_mode (its field 7) and
    map_id its map_id (field 6) — the genuine client copies both
    from the assignment, they are not mode presets. match_mode is
    likewise the assignment's match_mode — it surfaces ONLY as the
    csoversea segment's ending byte (03 <match_mode> 00; capture-12
    re-mine, 7/7 genuine CS samples). server_ip is the
    assignment's match-server host. device_hash is the account's OWN
    stable 64-hex device identity (same per-account rule as
    pkt_auth448: required, no default). ticks is the LOGIN moment's
    .NET ticks (capture 12: identical in every 448 of a session,
    decoding to the login time); the session supplies it — the
    builder falls back to login_ticks_at(now).
    small_pre/small_head_last are legacy: the modelled small-fields
    word they filled was removed by the capture-12 audit (the
    genuine packet has no such word — see pkt_auth448_genuine);
    the fields stay so existing callers keep working."""
    mode_id: int = 1
    map_id: int = 1
    match_mode: int = 1
    region: str = "BD"
    block_x: int = 1
    client_version: str = GENUINE_CLIENT_VERSION
    device_id: str = "2019121229"        # global version code (APK manifest)
    server_ip: str = ""
    device_hash: Optional[str] = None    # per-account, 64 hex chars
    small_pre: int = 0x09
    small_head_last: int = 0
    ticks: Optional[int] = None
    token_tail_len: Optional[int] = None
    # csoversea segment parameters (ENTRY_DIFF_REPORT §6, 2026-12-07):
    # the segment is client-generated AnoSDK state — NOT derivable
    # from the assignment, token, match_id or login material — so
    # these are copied-shape GUESSES from the freshest genuine
    # session on record (capture 12, 2026-12-04 evening: counter
    # 04 in all four entries, session byte 09). cs_legacy_frozen
    # restores the pre-fix frozen JX segment for A/B tests.
    cs_counter: int = 4
    cs_session_byte: int = 0x09
    cs_legacy_frozen: bool = False


# ── csoversea segment, genuine shape (ENTRY_DIFF_REPORT §3/§6) ─────
# The segment at 448-body offset 68: `ca 01` + the constant AnoSDK
# stronghold server-list string (103 B, identical in all 10 genuine
# samples and in the JX struct), then a per-SESSION counter byte
# (offset 105), zero-runs with 01 flag bytes, a ONE-byte session
# value (offset 125 in the no-fragment form), and the ending
# 03 <match_mode> 00. Genuine no-fragment segments measure 136 B.
#
# The pre-fix builder emitted the frozen JX struct (137 B): the same
# constant regions, but a foreign session's counter (00), NO session
# byte — instead a 2-byte varint `ae 06` (814) at offset 125 that
# appears in NO genuine sample, making every body 1 byte too long.
#
# This template is the JX struct's byte layout with exactly that
# structural error removed (ae 06 -> one byte) and the three slots
# parameterised. The zero-run pattern is still the JX sample's —
# genuine flag positions vary slightly per match (capture-12 A1 vs
# A2) and A1's full hex was never published, so the template is a
# genuine SHAPE, not a byte-copy of a genuine segment. The optional
# per-match fragment (present in 6/10 genuine samples) is NOT
# synthesised: the genuine client omits it in 4/10, so absence is a
# genuine shape (report §6, "what NOT to do").
GENUINE_CSOVERSEA_TEMPLATE = bytes.fromhex(
    "ca0163736f7665727365612e7374726f6e67686f6c642e66726565666972656d6f62696c652e"
    "636f6d3b302e302e302e303b33342e3132362e37362e34353b33342e38372e3137372e31343b"
    "33342e38372e3137302e3233303b33352e3138352e3138332e35370000040000000100000000"
    "00000000000000000100000900000100000000030000")
CS_COUNTER_OFFSET = 105     # per-session counter byte
CS_SESSION_OFFSET = 125     # one-byte session value (no-fragment form)
assert len(GENUINE_CSOVERSEA_TEMPLATE) == 136


def build_csoversea_segment(counter: int, session_byte: int,
                            match_mode: int) -> bytes:
    """The 136-byte genuine-shaped csoversea segment: the template
    with its three slots filled — counter (offset 105), the
    one-byte session value (offset 125) and the ending
    03 <match_mode> 00. The values are copied-shape guesses from
    capture 12, NOT derivations (no source in the assignment,
    token, match_id, timestamps or login material produces them —
    ENTRY_DIFF_REPORT §3)."""
    seg = bytearray(GENUINE_CSOVERSEA_TEMPLATE)
    seg[CS_COUNTER_OFFSET] = int(counter) & 0xFF
    seg[CS_SESSION_OFFSET] = int(session_byte) & 0xFF
    seg[-2] = int(match_mode) & 0xFF
    return bytes(seg)


def csoversea_segment_for(params: GenuineAuth448Params) -> bytes:
    """The exact csoversea segment pkt_auth448_genuine will embed
    for these params — the single source of truth, so per-leg logs
    (match_session._build_pair) show precisely what was sent.
    cs_legacy_frozen=True selects the pre-fix frozen JX struct
    (137 B, only its ending patched) for A/B tests."""
    if params.cs_legacy_frozen:
        return (JX_CSOVERSEA_STRUCT[:-2]
                + bytes([params.match_mode & 0xFF, 0x00]))
    return build_csoversea_segment(params.cs_counter,
                                   params.cs_session_byte,
                                   params.match_mode)


def pkt_auth448_genuine(token, key, mask, player_id, match_id,
                        params: GenuineAuth448Params, order_id=1):
    """cmd 448 AUTH#2 in the GENUINE layout (captures 4–7, audited
    against capture 12 on 2026-12-04): the guild-lineage layout
    PLUS the csoversea block and the server-IP field, version
    "1.132.21", token tail per the measured split — and NO login
    access-token string.

    Post-csoversea region, as capture 12 byte-proved it: the
    block's 34-byte struct (WITHOUT the ticks sample frozen into
    JX_CSOVERSEA_BLOCK — that value dates from the JXE capture),
    then ONE zigzag ticks value = the LOGIN moment's .NET ticks,
    then the single 02 00. The pre-audit builder emitted the
    frozen ticks AND a second (ping-clock) ticks AND a second
    02 00 AND a modelled [0,0,0,small_pre] word — four divergences
    in one region, all removed. The csoversea segment itself is
    built from the genuine-shaped template (build_csoversea_segment
    — ENTRY_DIFF_REPORT §6, 2026-12-07); the pre-fix frozen JX
    struct remains available via params.cs_legacy_frozen for A/B."""
    if not params.device_hash:
        raise ValueError(
            "cmd 448 (genuine) requires the account's own device_hash "
            "— shared/default device identities are forbidden "
            "(per-account stable identity rule)")
    _dh = str(params.device_hash)
    if len(_dh) != 64 or any(c not in "0123456789abcdefABCDEF" for c in _dh):
        raise ValueError(
            "device_hash must be the account's own 64-hex-char hash "
            f"(got {len(_dh)} chars) — malformed device identity refused")
    if not _version_ok(params.client_version):
        raise ValueError(
            f"client_version {params.client_version!r} is not a known "
            "global line or the login's version pin — version discipline rule")
    if params.token_tail_len is not None:
        tail_len = int(params.token_tail_len)
    else:
        tail_len = auth447_split(len(token))[1]
    tail = token[len(token) - tail_len:] if tail_len else ""
    ticks = params.ticks if params.ticks is not None else \
        _login_ticks_now()
    # csoversea segment: genuine-shaped template + the params'
    # counter / session-byte slots, ending 03 <match_mode> 00
    # (capture-12 re-mine: 7/7 CS samples end 03 06 00, the byte
    # being the assignment's match_mode 6). The counter and
    # session byte are genuine-client-generated AnoSDK state —
    # NOT derivable from anything we receive (ENTRY_DIFF_REPORT
    # §3) — so they ride as copied-shape guesses from capture 12.
    # cs_legacy_frozen=True restores the frozen JX struct (only
    # its ending patched) for A/B tests.
    csoversea = csoversea_segment_for(params)
    body = (
        varint(int(player_id))
        + varint(int(match_id))
        + bytes([0x01, params.mode_id & 0xFF])
        + varint(int(match_id))
        + _m448_block_genuine(params.map_id, params.region,
                              params.block_x)
        + zigzag_str(params.client_version)
        + zigzag_str(params.device_id)
        + csoversea
        + zz_int(int(ticks)) + M448_TAIL
        + zigzag_str(str(params.server_ip).split(":")[0])
        + zigzag_str(_dh.lower().zfill(64))
        + zigzag_str(tail)
    )
    return build_pkt(CMD_AUTH2, body, key, mask, reliable=True,
                     order_id=order_id, send_option=2, flags=1)


# ── post-join client traffic (captures 4–7 §7) ──────────────────────
# The genuine client, once the server takes it in, streams cmd 2001
# MOVE (~51–61 B) at ~5 Hz, cmd 105 (34 B) in bursts, cmd 2000 (10 B)
# and ~1 s cmd-3 PINGs. The MOVE/105 body layouts below are MODELLED
# on the captured sizes (their plaintext was not part of the entry
# ground truth); cmd 2000 is an empty reliable packet (10 B exactly).

def pkt_move(team, slot, x, y, z, key, mask, order_id, seq=0):
    """cmd 2001 MOVE: modelled on the server-spawn body shape
    ([0, team, slot] + zigzag coords) plus a facing zero, a sequence
    varint and zero fill to the captured size class (~56 B packet)."""
    body = (bytes([0, team & 0xFF, slot & 0xFF])
            + zz_int(int(x)) + zz_int(int(y)) + zz_int(int(z))
            + zz_int(0) + varint(int(seq)))
    if len(body) < 36:
        body += bytes(36 - len(body))
    return build_pkt(CMD_SPAWN, body, key, mask, reliable=True,
                     order_id=order_id, send_option=1, flags=1)


def pkt_cmd105(tick, key, mask, order_id):
    """cmd 105: a tick varint + zero fill (~34 B packet, modelled)."""
    body = varint(int(tick) & 0xFFFFFFFF) + bytes(6)
    return build_pkt(105, body, key, mask, reliable=True,
                     order_id=order_id, send_option=1, flags=1)


def pkt_cmd2000(key, mask, order_id):
    """cmd 2000 ECHO_TICK: an empty reliable packet — 10 B on the
    wire, exactly the captured size."""
    return build_pkt(2000, b"", key, mask, reliable=True,
                     order_id=order_id, send_option=1, flags=0)


def pkt_ping(tick, key, mask, msg_key=None, extra=b""):
    """cmd 3 PING: varint tick (counts down from 0xFFFFFFFF) + 3 zero bytes.
    Sent unencrypted (flags=0), non-reliable layout."""
    if msg_key is None:
        msg_key = MSG_KEY_PING_POOL[random.randrange(len(MSG_KEY_PING_POOL))]
    body = varint(tick & 0xFFFFFFFF) + b"\x00\x00\x00"
    return build_pkt(CMD_PING, body, key, mask,
                     reliable=False, order_id=0,
                     send_option=0, flags=0,
                     msg_key=msg_key, extra=extra)


# ═════════════════════════════════════════════════════════════════════
# JXE framing — a SECOND, independent wire format for the same match
# servers, implemented clean-room from the protocol facts in
# JXE_METHOD_DIFF_2026-12-02.md (a currently-operating BR
# implementation's readable code, studied 2026-12-02). It coexists with
# the mask/XOR framing above; match_session picks one per session via
# level_config "udp_framing". Nothing here is copied code: the wire
# layout, crypto parameters and packet shapes are protocol facts,
# re-implemented in this module's style.
#
# Wire shape:
#   [0x5A][crc7][body_len:2 LE][TEA-CBC ciphertext]
#   plaintext inside the ciphertext:
#   [msg_key:1][0x00][cmd:2 LE][order_id:1][flags:1][content_len:2 LE]
#   [content][pad: pad_len bytes each of value pad_len, 0..7]
# Crypto: standard TEA, 32 rounds, big-endian words/key, CBC with a
# zero IV and the previous ciphertext as the next block's XOR.
# CRC: bitwise CRC-7 (reflected poly 0x8C), masked to 7 bits, over
# everything after the crc byte — a DIFFERENT function from the
# table-driven crc7() above (verified in test_udp_core).
# ═════════════════════════════════════════════════════════════════════

JX_OUTER_KEY = 0x5A
JX_MSG_KEY_HELLO = 0x5B
JX_MSG_KEY_AUTH447 = 0x5E
JX_MSG_KEY_AUTH448 = 0x5A
JX_MSG_KEY_PING = 0x6D
JX_MSG_KEY_FIRE = 0x68

JX_HELLO_SUFFIX = "2585"        # hello content is "<account_id>_2585"
JX_TOKEN_HEAD_LEN = 660         # cmd 447 carries token[:660], 448 the rest
CMD_MATCH_END = 103             # RUDP_MATCH_END
CMD_DEAD = 107                  # RUDP_DEAD
CMD_START_FIRE = 104            # RUDP_START_FIRE (anti-AFK presence)


def jx_crc7(buf: bytes, crc: int = 0) -> int:
    """Bitwise CRC-7 of the JXE framing: reflected polynomial 0x8C,
    result masked to 7 bits. Not interchangeable with crc7() above."""
    crc &= 0xFF
    for b in buf:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8C if crc & 1 else crc >> 1
    return crc & 0x7F


_JX_ROUNDS = 32


def _jx_tea_enc(v0, v1, k):
    s = 0
    for _ in range(_JX_ROUNDS):
        s = (s + _DELTA) & _M32
        v0 = (v0 + ((((v1 << 4) + k[0]) & _M32)
                    ^ ((v1 + s) & _M32)
                    ^ ((v1 >> 5) + k[1]))) & _M32
        v1 = (v1 + ((((v0 << 4) + k[2]) & _M32)
                    ^ ((v0 + s) & _M32)
                    ^ ((v0 >> 5) + k[3]))) & _M32
    return v0, v1


def _jx_tea_dec(v0, v1, k):
    s = (_DELTA * _JX_ROUNDS) & _M32
    for _ in range(_JX_ROUNDS):
        v1 = (v1 - ((((v0 << 4) + k[2]) & _M32)
                    ^ ((v0 + s) & _M32)
                    ^ ((v0 >> 5) + k[3]))) & _M32
        v0 = (v0 - ((((v1 << 4) + k[0]) & _M32)
                    ^ ((v1 + s) & _M32)
                    ^ ((v1 >> 5) + k[1]))) & _M32
        s = (s - _DELTA) & _M32
    return v0, v1


def jx_tea_cbc_encrypt(data: bytes, key: bytes) -> bytes:
    """Standard TEA-CBC (32 rounds, big-endian, zero IV). `data` must
    already be a multiple of 8 bytes — padding is the frame layer's job."""
    if len(data) % 8:
        raise ValueError("jx TEA-CBC input must be a multiple of 8 bytes")
    k = struct.unpack(">4I", key[:16])
    out = bytearray(len(data))
    prev = bytes(8)
    for i in range(0, len(data), 8):
        blk = bytes(a ^ b for a, b in zip(data[i:i + 8], prev))
        enc = struct.pack(">2I", *_jx_tea_enc(*struct.unpack(">2I", blk), k))
        out[i:i + 8] = enc
        prev = enc
    return bytes(out)


def jx_tea_cbc_decrypt(data: bytes, key: bytes) -> bytes:
    if len(data) % 8:
        raise ValueError("jx TEA-CBC input must be a multiple of 8 bytes")
    k = struct.unpack(">4I", key[:16])
    out = bytearray(len(data))
    prev = bytes(8)
    for i in range(0, len(data), 8):
        blk = data[i:i + 8]
        dec = struct.pack(">2I", *_jx_tea_dec(*struct.unpack(">2I", blk), k))
        out[i:i + 8] = bytes(a ^ b for a, b in zip(dec, prev))
        prev = blk
    return bytes(out)


def jx_build_frame(msg_key: int, cmd: int, content: bytes, key: bytes, *,
                   order_id: Optional[int] = 0, flags: int = 0,
                   encrypted: bool = True) -> bytes:
    """Assemble one JXE-framed packet. order_id=None omits the order-id
    byte from the inner header (every observed builder includes it)."""
    hdr = bytearray([msg_key & 0xFF, 0, cmd & 0xFF, (cmd >> 8) & 0xFF])
    if order_id is not None:
        hdr.append(order_id & 0xFF)
    hdr.append(flags & 0xFF)
    hdr += struct.pack("<H", len(content) & 0xFFFF)
    raw = bytes(hdr) + content
    pad_len = (8 - (len(raw) % 8)) % 8
    if pad_len:
        raw += bytes([pad_len]) * pad_len
    body = jx_tea_cbc_encrypt(raw, key) if encrypted else raw
    pkt = bytearray([JX_OUTER_KEY, 0]) + bytearray(struct.pack("<H", len(body))) + bytearray(body)
    pkt[1] = jx_crc7(bytes(pkt[2:]))
    return bytes(pkt)


def _jx_split_plain(plain: bytes):
    """Split a decrypted JXE plaintext into (header dict, content) or
    None. Tries the with-order-id header (8B) then the bare one (7B);
    an interpretation only counts if the trailing padding is consistent
    (0..7 bytes, each equal to the pad length)."""
    for hdr_len in (8, 7):
        if len(plain) < hdr_len or plain[1] != 0:
            continue
        cmd = plain[2] | (plain[3] << 8)
        if hdr_len == 8:
            oid, flags, clen = plain[4], plain[5], plain[6] | (plain[7] << 8)
        else:
            oid, flags, clen = None, plain[4], plain[5] | (plain[6] << 8)
        end = hdr_len + clen
        if end > len(plain):
            continue
        pad = plain[end:]
        if len(pad) > 7 or (pad and pad != bytes([len(pad)]) * len(pad)):
            continue
        return ({"msg_key": plain[0], "cmd": cmd, "orderId": oid,
                 "flags": flags, "length": clen}, plain[hdr_len:end])
    return None


def jx_parse_frame(pkt: bytes, key: bytes):
    """Parse a JXE-framed packet: verify the outer shape + crc, decrypt,
    and split the inner header/content. Returns a dict like
    decode_header's plus "content", or None when the packet is not a
    well-formed JXE frame. crc_ok is reported, not enforced — the same
    policy as decode_header."""
    if len(pkt) < 4 + 8 or pkt[0] != JX_OUTER_KEY:
        return None
    blen = pkt[2] | (pkt[3] << 8)
    if blen != len(pkt) - 4 or blen % 8:
        return None
    crc_ok = (pkt[1] & 0x7F) == jx_crc7(pkt[2:])
    try:
        plain = jx_tea_cbc_decrypt(pkt[4:], key)
    except Exception:
        return None
    split = _jx_split_plain(plain)
    if split is None:
        return None
    header, content = split
    return {**header, "content": content, "crc_ok": crc_ok}


# ── JXE packet builders ──────────────────────────────────────────────
def jx_pkt_hello(account_id, key: bytes) -> bytes:
    """cmd 1 HELLO: the plain text "<account_id>_2585", nothing else."""
    content = f"{account_id}_{JX_HELLO_SUFFIX}".encode()
    return jx_build_frame(JX_MSG_KEY_HELLO, CMD_HELLO, content, key,
                          order_id=0, flags=0)


def jx_pkt_auth447(token: str, key: bytes) -> bytes:
    """cmd 447 (RUDP_JOIN_MATCH_PREPARE): varint-length-prefixed head of
    the match token — the first 660 chars; cmd 448 carries the rest."""
    head = token[:JX_TOKEN_HEAD_LEN].encode()
    return jx_build_frame(JX_MSG_KEY_AUTH447, CMD_AUTH1,
                          varint(len(head)) + head, key,
                          order_id=0, flags=1)


# Captured protocol constant inside cmd 448's mid block: a
# length-prefixed "csoversea.stronghold.freefiremobile.com" host string
# followed by the stronghold server list and fixed trailer words — the
# block the genuine client embeds verbatim. Data, not code; the host is
# Garena's own (the same host our libanort.so study found).
JX_CSOVERSEA_BLOCK = bytes.fromhex(
    "ca0163736f7665727365612e7374726f6e67686f6c642e66726565666972656d6f62696c652e636f6d"
    "3b302e302e302e303b33342e3132362e37362e34353b33342e38372e3137372e31343b33342e38372e"
    "3137302e3233303b33352e3138352e3138332e35370000000000000100000000000000000000000001"
    "0000ae0600000100000000030200e4fbd3e4b0bea5df110200")

# The csoversea block WITHOUT its last 11 bytes: the ticks sample
# frozen in JX_CSOVERSEA_BLOCK (a .NET-ticks value from the JXE
# capture session) and its trailing 02 00. The genuine 448 carries
# the struct only; the ticks that follow it are the CURRENT
# session's login ticks, then the single 02 00 (capture 12).
JX_CSOVERSEA_STRUCT = JX_CSOVERSEA_BLOCK[:137]


@dataclass
class JxAuth448Params:
    """cmd 448 (RUDP_JOIN_MATCH_POST) inputs for the JXE framing.

    mode_id/map_id default to the reference BR flow's 1/1; the engine
    overrides mode_id from the mode preset / 0300 assignment exactly as
    it does for Auth448Params. block_val is the assignment-carried value
    the packet repeats around the mode/map pair — its 0300 source field
    is not yet identified (see the diff doc), so the engine supplies it
    explicitly. client_version has NO default on purpose and must be
    the version the account's own login used (version discipline, same
    1.132.x guard as Auth448Params). This packet carries NO device
    hash/fingerprint — the BR flow's identity rides in the token and
    the mid block below."""
    block_val: int = 0
    mode_id: int = 1
    map_id: int = 1
    region: str = "BD"
    client_version: str = ""
    device_id: str = "2019121229"        # global OB55 version code (APK manifest)
    server_ip: str = ""                  # match-server host (port stripped)
    access_token: str = ""               # optional; omitted when empty


def _jx_len_prefixed(data) -> bytes:
    if isinstance(data, str):
        data = data.encode()
    return varint(len(data)) + data


def _jx_auth448_body(token: str, account_id, params: JxAuth448Params) -> bytes:
    """The JXE-layout cmd-448 BODY (framing-agnostic): uleb id block
    (account, block, 1, mode, block, map), then the mid block: fixed
    words, region, client version, device id (version code), the
    ~150 B csoversea stronghold block, the match-server IP, the
    optional access token, and the token tail (chars 660+, the JXE
    fixed split)."""
    if not _version_ok(params.client_version):
        raise ValueError(
            f"client_version {params.client_version!r} is not a known "
            "global line or the login's version pin — version discipline rule")
    tail = token[JX_TOKEN_HEAD_LEN:].encode()
    ip = str(params.server_ip).split(":")[0] or "0.0.0.0"
    mid = bytes.fromhex("0000000001000102030101")
    mid += _jx_len_prefixed(str(params.region).upper())
    mid += bytes.fromhex("0001030001000004")
    mid += _jx_len_prefixed(params.client_version)
    mid += _jx_len_prefixed(params.device_id)
    mid += JX_CSOVERSEA_BLOCK
    mid += _jx_len_prefixed(ip)
    if params.access_token:
        mid += _jx_len_prefixed(str(params.access_token).strip())
    mid += _jx_len_prefixed(tail)
    return (
        varint(int(account_id))
        + varint(int(params.block_val))
        + varint(1)
        + varint(int(params.mode_id))
        + varint(int(params.block_val))
        + varint(int(params.map_id))
        + mid
    )


def jx_pkt_auth448(token: str, key: bytes, account_id, params: JxAuth448Params) -> bytes:
    """cmd 448 (JXE 0x5A framing): the JXE-layout body from
    _jx_auth448_body in the seller framing."""
    return jx_build_frame(JX_MSG_KEY_AUTH448, CMD_AUTH2,
                          _jx_auth448_body(token, account_id, params),
                          key, order_id=1, flags=1)


def pkt_auth448_jxe(token, key, mask, account_id, params: JxAuth448Params,
                    order_id=1):
    """cmd 448, JXE-LAYOUT body in the GENUINE mask framing (the
    2026-12-04 candidate): the genuine session's handshake answers
    on the phone, but its guild-lineage 448 (pkt_auth448) drew total
    server silence in 40/40 phone sessions, while every reference
    448 we hold — JXE's — carries the csoversea stronghold block +
    the match-server IP and splits the token at a fixed 660. This
    builder keeps the genuine framing/HELLO/challenge exactly as
    they are and swaps ONLY the 448 body for the JXE layout. The
    pair's 447 must use the same fixed split
    (pkt_auth447(head_len=JX_TOKEN_HEAD_LEN))."""
    return build_pkt(CMD_AUTH2, _jx_auth448_body(token, account_id, params),
                     key, mask, reliable=True, order_id=order_id,
                     send_option=2, flags=1, msg_key=MSG_KEY_AUTH_448)


def jx_pkt_ping(key: bytes) -> bytes:
    """Keepalive: cmd 1 with a single 0x01 content byte, every ~3s.
    (In this framing the ping reuses cmd 1 — it is the inner msg_key
    0x6D and the content that distinguish it from the HELLO.)"""
    return jx_build_frame(JX_MSG_KEY_PING, CMD_HELLO, b"\x01", key,
                          order_id=0, flags=0)


def jx_pkt_fire(key: bytes) -> bytes:
    """Anti-AFK presence: cmd 104 (RUDP_START_FIRE), content 01 00,
    sent every 2–4s in the reference flow."""
    return jx_build_frame(JX_MSG_KEY_FIRE, CMD_START_FIRE, b"\x01\x00", key,
                          order_id=0, flags=0)
