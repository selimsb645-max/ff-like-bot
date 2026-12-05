"""
Team packet builders + invite-notification parser for the presence /
squad layer (TEAM_PRESENCE_RESEARCH_2026-12-03.md).

The layouts are adopted WHOLESALE from our cleaned guild bot
(~/workspace/guild-glory-bot/app.py — create_team / team_fresh /
invite_player_in_team / accept_team_invite / ready_for_game /
start_match_team, and the TEAM-IN heuristic parser): it is the only
implementation we hold with a consistent create/invite/accept set AND
a wire parser for invites. Nothing is mixed in from the JXE panel's
conflicting variants (different invite layout, cmd-3 accept with a
panel-local group_id, cmd-5 ready).

Wire shape (guild bot): a hand-rolled protobuf envelope
{1: cmd, 2: {...}}, AES-CBC(session key/iv) encrypted, framed
[2B opcode][4B length BE][ciphertext]. The guild capture's opcode
prefix is 0515 (its "ID" lineage); the BD-correct prefix is 0519 —
the second byte is the region byte, cf. StartMatch 0319 = BD — so
every packet here is framed 0519 and the capture's region strings
("ID") become "BD". All other capture constants stay verbatim
(guestgen2 genuineness discipline), EXCEPT the client-version fields
(create f14.8, accept f9.8 — "1.132.9" in the capture), which follow
the account's login pin: guestgen2/guestgen2_config.json's
remote_version, the same source run_level's version guard reads
(default "1.134.14" when the config cannot be read).

Server->client frames on the gateway are PLAINTEXT protobuf (the same
is true of the 0300), so the invite parser works on the raw payload.
"""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

# BD team opcode prefix: 0x05 || region byte 0x19 (see module docstring)
TEAM_OPCODE = bytes.fromhex("0519")
TEAM_OPCODE_HEX = "0519"

DEFAULT_VERSION_PIN = "1.134.14"


def login_version_pin(default: str = DEFAULT_VERSION_PIN) -> str:
    """The remote_version pin from guestgen2's config — the version our
    login presents, and therefore the version every patched packet
    field must carry. Mirrors run_level.py's read of the same file."""
    try:
        cfg = json.loads((Path(__file__).parent.parent / "guestgen2"
                          / "guestgen2_config.json").read_text())
        return str(cfg["remote_version"])
    except Exception:
        return default


# ── protobuf encode (guild bot's create_proto, ported) ───────────────
def _encode_varint(n: int) -> bytes:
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


def _pb_varint(fn, val):
    return _encode_varint((fn << 3) | 0) + _encode_varint(val)


def _pb_length(fn, val):
    enc = val.encode("utf-8") if isinstance(val, str) else val
    return _encode_varint((fn << 3) | 2) + _encode_varint(len(enc)) + enc


def build_proto(fields: dict) -> bytes:
    """Encode {field: value} — value may be int / str / bytes / dict
    (nested message) / list (repeated). Field order is the dict's
    insertion order, as in the guild bot's create_proto."""
    packet = bytearray()
    for field, value in fields.items():
        if isinstance(field, str):
            field = int(field)
        if isinstance(value, dict):
            packet.extend(_pb_length(field, build_proto(value)))
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    packet.extend(_pb_length(field, build_proto(item)))
                elif isinstance(item, str):
                    packet.extend(_pb_length(field, item))
                elif isinstance(item, (bytes, bytearray)):
                    packet.extend(_pb_length(field, bytes(item)))
                elif isinstance(item, bool):
                    packet.extend(_pb_varint(field, 1 if item else 0))
                elif isinstance(item, int):
                    packet.extend(_pb_varint(field, item))
        elif isinstance(value, bool):
            packet.extend(_pb_varint(field, 1 if value else 0))
        elif isinstance(value, int):
            packet.extend(_pb_varint(field, value))
        elif isinstance(value, str):
            packet.extend(_pb_length(field, value))
        elif isinstance(value, (bytes, bytearray)):
            packet.extend(_pb_length(field, bytes(value)))
    return bytes(packet)


def create_packet(plain: bytes, key: bytes, iv: bytes,
                  opcode_hex: str = TEAM_OPCODE_HEX) -> bytes:
    """Frame a team packet exactly as the guild bot's create_packet:
    AES-CBC(session key/iv) with PKCS7 padding, prefixed by the opcode
    and the ciphertext length as a 4-byte BE field (the guild bot
    builds the same 6-byte header by hex-string padding)."""
    enc = AES.new(key, AES.MODE_CBC, iv).encrypt(pad(plain, AES.block_size))
    return bytes.fromhex(opcode_hex) + len(enc).to_bytes(4, "big") + enc


# ── team packet builders (guild-bot layouts, BD prefix/region) ───────
def build_create_team(key: bytes, iv: bytes, version: str,
                      region: str = "BD") -> bytes:
    """cmd 1 — create team (leader). Guild create_team layout; f8.3
    region string and f14.8 client version patched (capture: "ID" /
    "1.132.9"), everything else verbatim."""
    fields = {
        1: 1, 2: {2: bytes.fromhex("01"), 3: 1, 4: 3, 5: "en",
                  8: {1: "IDC3", 2: 123, 3: region}, 9: 1,
                  10: bytes.fromhex("01090a0b1219202729"), 11: 2, 13: 1,
                  14: {1: "08FBA33B4BABE2790205390333330000009700050092005F72697EB2134DCBB2467625142201040e38e848dc0e748c3f6aa04d81000000ff1113090dcacfa16d",
                       2: 478, 3: "7e585d55", 4: "y[Z]", 6: 12,
                       7: "15686677735a7506101c",
                       8: str(version), 9: 3, 10: 1,
                       11: "03626253513637754174"},
                  19: 329, 21: bytes.fromhex("374f521955"), 24: {1: 21},
                  27: "a_6534489873065906362"}}
    return create_packet(build_proto(fields), key, iv)


def build_team_fresh(account_id: int, key: bytes, iv: bytes) -> bytes:
    """cmd 72 — get-team / refresh (leader's invite-phase heartbeat,
    guild team_fresh)."""
    fields = {1: 72, 2: {1: int(account_id)}}
    return create_packet(build_proto(fields), key, iv)


def build_invite(target_account_id: int, key: bytes, iv: bytes,
                 region: str = "BD") -> bytes:
    """cmd 2 — invite a member by account_id (guild
    invite_player_in_team layout)."""
    fields = {1: 2, 2: {1: int(target_account_id), 2: region, 4: 1}}
    return create_packet(build_proto(fields), key, iv)


def build_accept(inviter_id: int, group_id: str, key: bytes, iv: bytes,
                 version: str, region: str = "BD") -> bytes:
    """cmd 4 — accept / join (guild accept_team_invite layout): the
    inviter is echoed at f2.1 and f2.3, the server-issued group_id
    from the invite notification at f2.10. f9.8 client version and
    f11.3 region patched (capture: "1.132.9" / "ID")."""
    return create_packet(build_proto(_accept_fields(
        inviter_id, group_id, version, region)), key, iv)


def build_leave(account_id: int, key: bytes, iv: bytes) -> bytes:
    """cmd 7 — leave / dissolve the team (packet_builder.leave_squad
    layout, cross-confirmed in the ref bot's leave_squad: field 1 = 7,
    field 2.1 = the leaver's own account_id, same 0519 framing). A
    member's leave removes that member; the LEADER's leave dissolves
    the team. Sent at a failed round's end (round hygiene, 2026-12-04):
    without it the server keeps the dead team + matchmaking state
    alive and the next round's create silently returns the SAME team
    token — the zombie-team failure of the 2026-12-04 phone run,
    where every even round inherited the previous round's token and
    one member stayed locked out of the roster for the whole run."""
    fields = {1: 7, 2: {1: int(account_id)}}
    return create_packet(build_proto(fields), key, iv)


def build_ready(account_id: int, key: bytes, iv: bytes) -> bytes:
    """cmd 15 — ready (the guild bot's ready_for_game; its one packet
    already framed 0519 in the capture)."""
    fields = {1: 15, 2: {1: int(account_id), 2: 1}}
    return create_packet(build_proto(fields), key, iv)


def build_start(account_id: int, key: bytes, iv: bytes,
                region: str = "BD") -> bytes:
    """cmd 9 — start match (guild start_match_team layout): no
    group_id, no member list — the group context is server-side state
    on this connection (research §b)."""
    fields = {1: 9, 2: {1: int(account_id),
                         7: {1: "IDC3", 2: 410, 3: region}}}
    return create_packet(build_proto(fields), key, iv)


# ── 0500 team-frame parser (the registration ORACLE) ────────────────
# Server->client op-0500 frames are plaintext protobuf with the
# envelope {1: recipient account_id, 2: 5, 4: subtype, 5: body}
# (third SB Capture, 2026-12-03 ~20:35 — genuine->genuine control).
# Subtype 6 is the full-roster broadcast the server sends to ALL
# members ~300 ms after a genuine join registers; subtype 8 is a
# partial roster view (records at body f3.6); subtype 1 is the
# post-create / connect-time state (roster = the recipient alone,
# record at body f6). Team tokens are `<19-digit>_<10-char>` strings
# at body f14/f31/f33 (subtype 3 carries the token at body f8) —
# NOT the 32-hex shape the guild heuristic hunted for. A member is
# JOINED only when a subtype-6/8 roster lists them; our own accept
# send is not evidence (every bot accept so far was ignored by the
# server while our logs claimed "full team").

_TEAM_TOKEN_LEN = 30  # 19 digits + '_' + 10 chars


def _split_fields(buf: bytes):
    """Strict protobuf field splitter: yields (field_no, wiretype,
    value) with value an int for varint and bytes for the rest.
    Raises ValueError on malformed input."""
    i = 0
    n = len(buf)
    while i < n:
        tag, i = _read_varint_strict(buf, i)
        fn, wt = tag >> 3, tag & 7
        if fn == 0:
            raise ValueError("field 0")
        if wt == 0:
            v, i = _read_varint_strict(buf, i)
            yield fn, wt, v
        elif wt == 2:
            ln, i = _read_varint_strict(buf, i)
            if ln > n - i:
                raise ValueError("length overrun")
            yield fn, wt, buf[i:i + ln]
            i += ln
        elif wt == 5:
            if i + 4 > n:
                raise ValueError("fixed32 overrun")
            yield fn, wt, buf[i:i + 4]
            i += 4
        elif wt == 1:
            if i + 8 > n:
                raise ValueError("fixed64 overrun")
            yield fn, wt, buf[i:i + 8]
            i += 8
        else:
            raise ValueError(f"wiretype {wt}")


def _read_varint_strict(buf: bytes, i: int):
    v = 0
    shift = 0
    while i < len(buf):
        b = buf[i]
        i += 1
        v |= (b & 0x7F) << shift
        if not (b & 0x80):
            return v, i
        shift += 7
        if shift > 70:
            raise ValueError("varint too long")
    raise ValueError("truncated varint")


def _fields_dict(buf: bytes) -> dict:
    """{field: [values in wire order]} via the strict splitter."""
    out = {}
    for fn, _wt, v in _split_fields(buf):
        out.setdefault(fn, []).append(v)
    return out


def _looks_like_team_token(v) -> bool:
    if not isinstance(v, bytes) or len(v) != _TEAM_TOKEN_LEN:
        return False
    try:
        s = v.decode("ascii")
    except UnicodeDecodeError:
        return False
    head, sep, tail = s.partition("_")
    return bool(sep) and head.isdigit() and len(head) == 19 \
        and len(tail) == 10


@dataclass
class TeamFrame:
    """One parsed op-0500 team frame (see the section comment)."""
    recipient: int = 0
    subtype: Optional[int] = None
    roster: tuple = ()          # account_ids listed as team members
    tokens: tuple = ()          # team tokens seen (body f14/f31/f33/f8)
    team_code: Optional[str] = None
    own_record_raw: Optional[bytes] = None  # body f6 record (subtype 1)
    body_raw: bytes = b""
    raw: bytes = b""                        # the full 0500 payload

    @property
    def is_roster(self) -> bool:
        """True when this frame carries a roster view (subtype
        1/6/8) — the only frames that prove team membership."""
        return self.subtype in (1, 6, 8)


def parse_team_frame(payload: bytes) -> Optional[TeamFrame]:
    """Parse an op-0500 payload into a TeamFrame, or None when the
    payload is not a recognisable team envelope ({1: id, 2: 5, ...}).
    Roster extraction: subtype 6 -> repeated body f6 records;
    subtype 8 -> body f3's f6 records; subtype 1 -> the single body
    f6 record. Each record's f1 is the member's account_id."""
    try:
        env = _fields_dict(payload)
    except ValueError:
        return None
    if env.get(2, [None])[0] != 5 or not isinstance(
            env.get(1, [None])[0], int):
        return None
    frame = TeamFrame(recipient=int(env[1][0]), raw=bytes(payload),
                      subtype=env.get(4, [None])[0]
                      if isinstance(env.get(4, [None])[0], int) else None)
    body_list = env.get(5)
    if not body_list or not isinstance(body_list[0], bytes):
        return frame
    body = body_list[0]
    frame.body_raw = body
    try:
        bf = _fields_dict(body)
    except ValueError:
        return frame

    def _record_id(rec_raw: bytes):
        try:
            rf = _fields_dict(rec_raw)
        except ValueError:
            return None
        v = rf.get(1, [None])[0]
        return int(v) if isinstance(v, int) else None

    records = []
    if frame.subtype == 6:
        records = [v for v in bf.get(6, []) if isinstance(v, bytes)]
    elif frame.subtype == 8:
        inner = bf.get(3, [None])[0]
        if isinstance(inner, bytes):
            try:
                inf = _fields_dict(inner)
                records = [v for v in inf.get(6, [])
                           if isinstance(v, bytes)]
            except ValueError:
                records = []
    elif frame.subtype == 1:
        rec = bf.get(6, [None])[0]
        if isinstance(rec, bytes):
            records = [rec]
            frame.own_record_raw = rec
    ids = []
    for rec in records:
        rid = _record_id(rec)
        if rid is not None:
            ids.append(rid)
    frame.roster = tuple(ids)

    toks = []
    for fn in (14, 31, 33, 8):
        for v in bf.get(fn, []):
            if _looks_like_team_token(v):
                toks.append(v.decode("ascii"))
    frame.tokens = tuple(toks)
    code = bf.get(11, [None])[0]
    if isinstance(code, bytes):
        try:
            s = code.decode("ascii")
            if s.isdigit() and len(s) == 7:
                frame.team_code = s
        except UnicodeDecodeError:
            pass
    return frame


# ── candidate join builders (A/B reconstruction, 2026-12-03) ────────
# The genuine join send is ~1.5 KB where build_accept is ~0.37 KB;
# the gap is a large profile/context block. The member's own profile
# record — exactly the record the server itself broadcasts at body
# f6 of the subtype-1/6 frames — is the prime candidate for that
# block. These variants keep build_accept's skeleton and vary ONE
# thing at a time; ab_join_test.py A/Bs them against the subtype-6
# roster oracle.

def _accept_fields(inviter_id, group_id, version, region):
    """build_accept's field dict, factored out for the variants."""
    return {1: 4, 2: {1: int(inviter_id), 3: int(inviter_id),
                      4: bytes.fromhex("0107090a0b120f19202729"), 8: 1,
                      9: {1: "08FBA33B0522052002041B0222220007000C00010004000547E265AE1080779546762514110104076fa2e8770e748c3f6a68ed75000000ff08080500cacfa16d",
                          2: 235, 3: {14: 80, 11: 86}, 4: "{Y\\R}",
                          6: 13, 7: {2: 4},
                          8: str(version), 9: 2, 10: 1,
                          11: "0362625351"},
                      10: str(group_id),
                      11: {1: "IDC3", 2: 107, 3: region}, 13: "en",
                      16: "374f5219",
                      20: {1: 21}, 23: "a_6534489873065906362",
                      24: "https://dl-sg-production.freefiremobile.com/",
                      27: {1: 2, 2: 4}}}


def build_accept_v2(inviter_id: int, group_id: str, key: bytes,
                    iv: bytes, version: str, region: str = "BD",
                    *, record_raw: bytes = None,
                    record_field: int = None,
                    top_record: bool = False) -> bytes:
    """build_accept + the member's own profile record (raw body-f6
    bytes from its subtype-1 frame). Placement is the variable:
    record_field=N puts it at f2.N (default 6 — the body's own
    record slot); top_record=True puts it at top-level f3."""
    fields = _accept_fields(inviter_id, group_id, version, region)
    if record_raw:
        if top_record:
            fields[3] = bytes(record_raw)
        else:
            fields[2][record_field or 6] = bytes(record_raw)
    return create_packet(build_proto(fields), key, iv)


# ── invite-notification parser (guild bot TEAM-IN heuristics) ────────
@dataclass
class InviteInfo:
    group_id: str = ""
    inviter: int = 0
    team_code: Optional[str] = None


def _decode_fields(buf: bytes) -> dict:
    """Manual protobuf decode (port of the guild bot's
    _decode_proto_manual): {field: value} where a length-delimited
    value becomes a str when it is printable UTF-8, else a nested dict
    when it parses as protobuf, else its hex string. Repeated fields
    keep the last value, as in the guild decoder."""
    result = {}
    offset = 0
    data_len = len(buf)
    while offset < data_len:
        header = 0
        shift = 0
        while offset < data_len:
            b = buf[offset]
            offset += 1
            header |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
            if shift > 28:
                break
        if header == 0:
            break
        fn = header >> 3
        wt = header & 0x7
        if fn == 0:
            break
        if wt == 0:
            v = 0
            shift = 0
            while offset < data_len:
                b = buf[offset]
                offset += 1
                v |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
                if shift > 63:
                    break
            result[fn] = v
        elif wt == 2:
            length = 0
            shift = 0
            while offset < data_len:
                b = buf[offset]
                offset += 1
                length |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
                if shift > 28:
                    break
            if length > data_len - offset:
                break
            value = buf[offset:offset + length]
            offset += length
            try:
                s = value.decode("utf-8")
                if s and all(31 < ord(c) < 127 or ord(c) in (9, 10, 13)
                             for c in s):
                    result[fn] = s
                    continue
            except UnicodeDecodeError:
                pass
            nested = _decode_fields(value)
            result[fn] = nested if nested else value.hex()
        elif wt == 5:
            offset += 4
        elif wt == 1:
            offset += 8
        else:
            break
    return result


def _leaves(d: dict):
    """Leaf values (ints / strings) of a decoded message, in field
    order, descending into nested messages — the candidate pool the
    guild bot's TEAM-IN heuristics scan."""
    for k in d.keys():
        v = d[k]
        if isinstance(v, dict):
            yield from _leaves(v)
        else:
            yield v


def _digits(v) -> Optional[str]:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return str(v)
    if isinstance(v, str) and v.isdigit():
        return v
    return None


TEAM_TOKEN_RE = re.compile(r"^\d{19}_[a-z0-9]{10}$")


def parse_invite_notification(payload: bytes, own_account_id: int,
                              own_uid=None) -> Optional[InviteInfo]:
    """Extract (group_id, inviter, team_code) from an invite
    notification payload — a port of the guild bot's TEAM-IN handler
    heuristics (its only wire parser):

      * decode the protobuf at several candidate offsets; keep the
        decode with the most top-level fields;
      * the notification body is the first of fields 5/4/6/2/1 that
        decodes to a dict of >= 3 fields, else the root;
      * group_id = a genuine TEAM TOKEN when one is present among
        the leaves (shape ^\\d{19}_[a-z0-9]{10}$ — the f14 token of
        the team's state frames; A/B-proven 2026-12-03: an accept
        referencing it registers, subtype-6 roster broadcast
        follows). ONLY when no token-shaped string exists fall
        back to the guild heuristic (first string of 20-40 chars).
        The fallback is a trap on real frames: a member record's
        name bytes decode to a 20-char hex string that precedes
        the token in leaf order — the pre-fix parser returned the
        NAME HEX as group_id, and the server silently ignored
        every such join (the whole 2026-12-03 formation failure);
      * inviter  = the first numeric field of 6-15 digits that is
        neither our own account_id nor our own uid;
      * team_code = a numeric field of exactly 7 digits, if present
        (the join-by-code code — a different identifier).

    Returns None unless BOTH group_id and inviter are found (the guild
    bot only accepts then)."""
    candidates = []
    for off in (0, 1, 2, 3, 4, 5, 6):
        if off >= len(payload):
            continue
        dec = _decode_fields(payload[off:])
        if dec:
            candidates.append(dec)
    if not candidates:
        return None
    candidates.sort(key=lambda d: len(d), reverse=True)
    root = candidates[0]

    target = root
    for k in (5, 4, 6, 2, 1):
        v = root.get(k)
        if isinstance(v, dict) and len(v) >= 3:
            target = v
            break

    own = {str(own_account_id)}
    if own_uid is not None:
        own.add(str(own_uid))

    group_id = None
    for pool in (_leaves(target), _leaves(root)):
        for v in pool:
            if isinstance(v, str) and TEAM_TOKEN_RE.match(v):
                group_id = v
                break
        if group_id:
            break
    if not group_id:
        for pool in (_leaves(target), _leaves(root)):
            for v in pool:
                if isinstance(v, str) and 20 <= len(v) <= 40:
                    group_id = v
                    break
            if group_id:
                break
    if not group_id:
        return None

    inviter = None
    team_code = None
    for pool in (_leaves(target), _leaves(root)):
        for v in pool:
            s = _digits(v)
            if s is None:
                continue
            if inviter is None and 6 <= len(s) <= 15 and s not in own:
                inviter = int(s)
            if team_code is None and len(s) == 7:
                team_code = s
        if inviter is not None and team_code is not None:
            break
    if inviter is None:
        return None
    return InviteInfo(group_id=group_id, inviter=inviter,
                      team_code=team_code)
