"""
UDP match session + the UDP engine adapter for run_level.py.

MatchSession implements the design doc's state machine:
  HELLO -> AUTH 447 (token head) -> AUTH 448 (ids/device/token tail)
  -> server confirmations (cmd 99/176/849 = joined; cmd 2001 = spawn)
  -> presence: cmd 3 PING every ~3s with a counting-down tick, ACKing
     server packets per the protocol's ordering rules, until the server
     goes idle (match over), a stop is requested, or a max duration hits.

UdpMatchEngine exposes the same interface as match_engine.MatchEngine
(start / stop / on_progress / stats), so run_level.py's per-cycle EXP
probe, stall-abort and run-cap guards work unchanged on top of it.

FARM SAFETY (Selim's requirement, 2026-11-29 — first-class, not optional):
  1. Per-account stable device identity: cmd 448's device_hash and
     device_fingerprint are DERIVED from the account's own stable device
     profile (run_level._stable_profile) — deterministic per account,
     different for every account, never rotated, never shared. The mode
     preset below deliberately carries NO device hash (the reference's
     shared one is exactly what we must not reuse).
  2. Human-like pacing: cycle delays are jittered (level_config "jitter")
     and after every block of matches the engine takes an enforced,
     jittered rest gap ("rest_block_matches" / "rest_gap_min_s" /
     "rest_gap_max_s").
  3+4. Daily EXP cap and first-touch warm-up live in run_level.py's farm
     safety state (farm_safety.json) + the pure policy helpers below.
  5. Version discipline: Auth448Params refuses non-1.132.x client
     versions (see udp_proto.py); the defaults here are the global OB55
     build's (client 1.132.1, version code 2019121229).
"""

import asyncio
import hashlib
import logging
import random
import secrets
import time
from dataclasses import dataclass, field
from typing import Optional

from . import udp_proto as up
from .match_engine import MatchStats
from .matchmaking import MatchAssignment, Matchmaker

logger = logging.getLogger("levelbot.match_session")

# Mode-73 (Clash Squad Ranked) capture preset for cmd 448 — protocol/mode
# facts only. extra448 values from the 0300 override these per match.
# NOTE: no device_hash / device_fingerprint here on purpose (safety rule 1).
MODE_PRESET_73 = dict(mode_id=73, a0=0x22, a_p=1, a_last=4, head_last=1,
                      pre=0, slot_byte=1)

# Config-driven mode switch (level_config "mode"). cs_ranked is the
# captured mode-73 preset above. lone_wolf is PLUMBING ONLY for now: we
# hold no captured Lone Wolf MatchStart template and no captured LW
# cmd-448 preset, so its preset is deliberately empty — every field must
# come from the 0300 assignment's extra448 at runtime, and _auth_params
# refuses to build cmd 448 when the 0300 did not carry a mode_id. See
# matchstart_template_lone_wolf.MISSING.md for exactly what capture is
# needed before this mode can run.
MODE_PRESETS = {
    "cs_ranked": MODE_PRESET_73,
    "lone_wolf": {},
    # Battle Royale (added 2026-12-02): mode_id 1, map_id 1 — the BR
    # flow of the second implementation studied in
    # JXE_METHOD_DIFF_2026-12-02.md. Its StartMatch template is the BR
    # capture (matchmaking.TEMPLATE_FILES["br"]) and its live framing
    # is "jxe" (the mask framing's cmd 448 has no BR capture behind it;
    # _auth_params would fill its remaining fields from the documented
    # defaults, and 0300-carried fields still override the preset).
    "br": dict(mode_id=1),
}

DEFAULT_PING_INTERVAL_S = 3.0
DEFAULT_IDLE_TIMEOUT_S = 300.0
DEFAULT_HANDSHAKE_TIMEOUT_S = 10.0
DEFAULT_JOINED_WAIT_S = 15.0
DEFAULT_MAX_MATCH_S = 1800.0
PING_TICK_BASE = 0xFFFFFFFF
# The genuine ping clock: ticks count UP from a session-random
# start (~33–37 M in E1–E5; capture 12's device ran ~96 M — an
# uptime-style clock, so the absolute start is the device's own
# business). Capture 12's regression over four matches put the
# rate at exactly 2000.0/s (the E-era ~2048 estimate was the
# decoder's rounding). cmd 448 does NOT carry this tick — it
# carries the login moment's .NET ticks (capture 12).
TICK_START_RANGE = (33_000_000, 37_000_000)
TICK_RATE_PER_S = 2000


# ── farm safety policy (pure helpers; run_level.py enforces them) ────
def warmup_cap(stages, sessions_done: int, cycles: int) -> int:
    """First-touch warm-up: how many match cycles this session may run.

    `stages` is the level_config "warmup_sessions" list, e.g. [0, 5, 15]:
    the account's 1st engine session gets stage[0] (= 0: login + probe
    only, NO match), the 2nd gets at most stage[1], the 3rd stage[2], and
    every later session runs the full configured cycles. An empty stage
    list disables warm-up."""
    if not stages:
        return cycles
    if sessions_done < len(stages):
        return min(cycles, int(stages[sessions_done]))
    return cycles


def daily_cap_for_level(level, cfg: dict) -> int:
    """Researched server caps: 50,000 EXP/day below level 30, 100,000/day
    at levels 30-59. Unknown level -> the stricter cap."""
    if level is not None and level >= 30:
        return int(cfg.get("daily_exp_cap_30plus", 100000))
    return int(cfg.get("daily_exp_cap", 50000))


def device_identity(uid, profile: dict):
    """Derive the account's cmd-448 device identity from its stable device
    profile: (device_hash 64-hex, fingerprint 40-hex-upper). Deterministic
    — the same account presents the same identity in every session."""
    if uid is None or str(uid).strip() in ("", "0", "None"):
        # Without a real uid the seed would collapse to a constant and
        # every such account would present the SAME identity — exactly
        # the shared-fingerprint failure the safety rules forbid.
        raise ValueError(
            "device_identity requires the account's uid — refusing to "
            "derive a device identity without one")
    seed = f"{uid}|{profile.get('device_id', '')}|{profile.get('model', '')}"
    device_hash = hashlib.sha256(seed.encode()).hexdigest()
    fingerprint = hashlib.sha256(("fp|" + seed).encode()).hexdigest()[:40].upper()
    return device_hash, fingerprint


# ── ACK tracking (protocol ordering rules) ───────────────────────────
class AckTracker:
    """Server packets carry order ids; we ACK the highest CONTIGUOUS id
    received (ack_next), re-ACK on duplicates, and never ACK cmd 2."""

    def __init__(self):
        self.recv_orders = set()
        self.ack_next = 0
        self.ack_sent = 0

    def note_order(self, header: dict):
        oid = header.get("orderId")
        if oid is None or header.get("cmd") == up.CMD_ACK:
            return False
        dup = oid in self.recv_orders
        self.recv_orders.add(oid)
        while self.ack_next in self.recv_orders:
            self.ack_next += 1
        return dup

    def ack_for(self, header: dict, dup: bool, all_streams: bool = False):
        """Return the order id to ACK for this packet, or None.

        Default rule (the legacy sessions'): only reliable-marked
        packets (sendOption 2 or flags&1) earn an ACK. all_streams
        (the genuine client's rule, captures 4–7 §7/§8): EVERY
        packet that carries an order id earns coverage — including
        sendOption-0/flags-0 stream packets like 2001/2012."""
        oid = header.get("orderId")
        if oid is None or header.get("cmd") == up.CMD_ACK:
            return None
        if all_streams or header.get("sendOption") == 2 \
                or (header.get("flags", 0) & 1):
            if self.ack_next > self.ack_sent or dup:
                self.ack_sent = self.ack_next
                return self.ack_next
        return None


def parse_server_pos(header: dict, pkt: bytes, key: bytes):
    """cmd 2001 spawn: body[0]=0, body[1]=team (1..8), body[2]=slot
    (1..32), then three zigzag-varint coordinates."""
    if header.get("cmd") != up.CMD_SPAWN:
        return None
    body = up.packet_body(pkt, header, key)
    if body is None or len(body) < 9:
        return None
    if body[0] != 0 or not 1 <= body[1] <= 8 or not 1 <= body[2] <= 32:
        return None
    try:
        x, i = up.read_varint(body, 3)
        y, i = up.read_varint(body, i)
        z, i = up.read_varint(body, i)
    except IndexError:
        return None
    return {"x": up.zz_decode(x), "y": up.zz_decode(y), "z": up.zz_decode(z),
            "slot": body[2], "team": body[1]}


@dataclass
class SessionResult:
    joined: bool = False
    played: bool = False        # joined AND the server ended the match
    spawn: Optional[dict] = None
    packets_received: int = 0
    packets_sent: int = 0
    duration_s: float = 0.0
    end_reason: str = ""
    cmd100_repeats: int = 0
    framing: str = ""           # "genuine" | "jxe" — the path that ran
    end_cmd: Optional[int] = None   # JXE dialect: the server cmd that
    # ended the match (103 MATCH_END / 107 DEAD), when one arrived


class _UdpProtocol(asyncio.DatagramProtocol):
    def __init__(self, queue: asyncio.Queue, include_addr: bool = False):
        self.queue = queue
        # include_addr: queue (data, addr) pairs instead of bare data —
        # used by JxeMatchSession, whose socket is unconnected, so the
        # source of each datagram is information, not noise.
        self.include_addr = include_addr
        self.transport = None
        self.closed = False

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        try:
            self.queue.put_nowait((data, addr) if self.include_addr else data)
        except asyncio.QueueFull:
            pass

    def error_received(self, exc):
        pass

    def connection_lost(self, exc):
        self.closed = True


class MatchSession:
    """One UDP match: handshake, then presence until the match ends."""

    def __init__(self, assignment: MatchAssignment, *, account_id: int,
                 auth_params: up.Auth448Params,
                 ping_interval_s: float = DEFAULT_PING_INTERVAL_S,
                 idle_timeout_s: float = DEFAULT_IDLE_TIMEOUT_S,
                 handshake_timeout_s: float = DEFAULT_HANDSHAKE_TIMEOUT_S,
                 joined_wait_s: float = DEFAULT_JOINED_WAIT_S,
                 max_duration_s: float = DEFAULT_MAX_MATCH_S,
                 stop_event: Optional[asyncio.Event] = None,
                 endpoint_factory=None,
                 auth448_style: str = "genuine",
                 jxe_params=None,
                 log=print):
        self.a = assignment
        self.account_id = int(account_id)
        self.params = auth_params
        # cmd-448 body style (2026-12-04): "genuine" (default here —
        # this legacy session's historical behavior) or "jxe", the
        # JXE-layout body in the mask framing (the candidate the
        # phone GenuineMatchSession now defaults to; same builder)
        self.auth448_style = str(auth448_style or "genuine").lower()
        self.jxe_params = jxe_params
        self.ping_interval_s = ping_interval_s
        self.idle_timeout_s = idle_timeout_s
        self.handshake_timeout_s = handshake_timeout_s
        self.joined_wait_s = joined_wait_s
        self.max_duration_s = max_duration_s
        self.stop_event = stop_event or asyncio.Event()
        # test hook: async callable (protocol_factory, (host, port)) ->
        # (transport, protocol); None = real UDP via create_datagram_endpoint
        self.endpoint_factory = endpoint_factory
        self.log = log
        self.key = assignment.key_bytes
        self.mask = assignment.mask or up.DEFAULT_MASK
        self._mask_from_assignment = bool(assignment.mask)
        self.tracker = AckTracker()
        self.result = SessionResult()
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=4000)
        self._proto: Optional[_UdpProtocol] = None
        self._transport = None
        self._last_recv = 0.0
        self._t0 = 0.0
        self._joined = asyncio.Event()
        self._n100 = 0

    # ── packet handling ──────────────────────────────────────────────
    def _send(self, pkt: bytes, label: str = ""):
        if self._transport and not self._proto.closed:
            self._transport.sendto(pkt)
            self.result.packets_sent += 1
            if label:
                self.log(f"    -> {label} ({len(pkt)} B)")

    def _handle(self, pkt: bytes):
        """Process one received packet: header, ACK rules, join/spawn
        detection. Returns the cmd or None for undecodable packets."""
        h = up.decode_header(pkt, self.key, self.mask)
        if not h:
            return None
        cmd = h["cmd"]
        self._last_recv = time.time()
        self.result.packets_received += 1
        dup = self.tracker.note_order(h)
        if cmd == up.CMD_HELLO:
            self._send(up.pkt_ack(1, self.key, self.mask, "short"), "ACK HELLO")
        else:
            ack = self.tracker.ack_for(h, dup)
            if ack is not None:
                self._send(up.pkt_ack(ack, self.key, self.mask, "regular"))
        if cmd == 100:
            self._n100 += 1
            self.result.cmd100_repeats = self._n100
            if self._n100 == 3:
                self.log("    [!] server repeated cmd 100 x3 — it is not "
                         "accepting cmd 448 (check mode/slot/version/device)")
        elif cmd in up.JOIN_CONFIRM_CMDS:
            self._joined.set()
        elif cmd == up.CMD_SPAWN:
            sp = parse_server_pos(h, pkt, self.key)
            if sp and self.result.spawn is None:
                self.result.spawn = sp
                self.log(f"    [spawn] team={sp['team']} slot={sp['slot']} "
                         f"x={sp['x']} y={sp['y']} z={sp['z']}")
        return cmd

    async def _next_packet(self, timeout: float):
        try:
            return await asyncio.wait_for(self._queue.get(), timeout=timeout)
        except asyncio.TimeoutError:
            return None

    async def _handshake_step(self, pkt, label, expect, name) -> bool:
        self._send(pkt, label)
        start = time.time()
        while time.time() - start < self.handshake_timeout_s:
            if self.stop_event.is_set():
                return False
            got = await self._next_packet(timeout=0.3)
            if got is None:
                continue
            cmd = self._handle(got)
            if cmd in expect:
                return True
        self.log(f"    [!] {name}: no reply within {self.handshake_timeout_s}s")
        return False

    # ── main entry ───────────────────────────────────────────────────
    async def run(self) -> SessionResult:
        self._t0 = time.time()
        self._last_recv = self._t0
        loop = asyncio.get_running_loop()
        try:
            if self.endpoint_factory is not None:
                self._transport, self._proto = await self.endpoint_factory(
                    lambda: _UdpProtocol(self._queue),
                    (self.a.host, self.a.port))
            else:
                self._transport, self._proto = await loop.create_datagram_endpoint(
                    lambda: _UdpProtocol(self._queue),
                    remote_addr=(self.a.host, self.a.port))
        except Exception as e:
            self.result.end_reason = f"udp_connect_failed:{e}"[:80]
            return self.result

        try:
            suffix = str(10000 + secrets.randbelow(90000))
            hello = up.pkt_hello(str(self.account_id), suffix, self.key, self.mask)
            if not await self._handshake_step(hello, f"HELLO suffix={suffix}",
                                              {1, 2, 11}, "HELLO"):
                self.result.end_reason = "handshake_failed:hello"
                return self.result
            ex = self.a.extra448 or {}
            # the mask this leg's HELLO/448 are encoded with, and
            # where it came from (ENTRY_AUDIT Finding 6): a DEFAULT
            # fallback means parse_0300 found no mask in the 0300 —
            # the server then cannot decode our HELLO at all
            mask_note = (f"mask={self.mask}"
                         if self._mask_from_assignment else
                         f"mask={self.mask} (DEFAULT FALLBACK — "
                         "parse_0300 found no mask in this 0300)")
            self.log(f"    [0300] match_id={self.a.match_id} "
                     f"server={self.a.server} "
                     f"game_mode={ex.get('game_mode', ex.get('mode_id'))} "
                     f"map_id={ex.get('map_id', ex.get('a0'))} "
                     f"match_mode={ex.get('match_mode', ex.get('slot_byte'))} "
                     f"sleep_ms={ex.get('sleep_ms')} "
                     f"token_len={len(self.a.token)} "
                     f"{mask_note} key_len={len(self.key)}")
            style = self.auth448_style
            if style == "jxe" and self.jxe_params is None:
                self.log("    [448] style=jxe requested but no "
                         "JxAuth448Params supplied — falling back "
                         "to the genuine-layout 448")
                style = "genuine"
            if style == "jxe":
                a447 = up.pkt_auth447(self.a.token, self.key, self.mask,
                                      order_id=0,
                                      head_len=up.JX_TOKEN_HEAD_LEN)
                a448 = up.pkt_auth448_jxe(self.a.token, self.key,
                                          self.mask, self.account_id,
                                          self.jxe_params, order_id=1)
                self.log(f"    [448] style=jxe-layout split=fixed"
                         f"{up.JX_TOKEN_HEAD_LEN} "
                         f"tail={max(0, len(self.a.token) - up.JX_TOKEN_HEAD_LEN)} "
                         f"447={len(a447)}B 448={len(a448)}B "
                         f"mode_id={self.jxe_params.mode_id} "
                         f"server_ip={self.jxe_params.server_ip} "
                         "csoversea_block=yes")
            else:
                a447 = up.pkt_auth447(self.a.token, self.key, self.mask, order_id=0)
                a448 = up.pkt_auth448(self.a.token, self.key, self.mask,
                                      self.account_id, self.a.match_id, self.params,
                                      order_id=1)
                self.log(f"    [448] style=genuine-layout "
                         f"split=ratio2/13 "
                         f"tail={up.token_tail_len_for(self.a.token)} "
                         f"447={len(a447)}B 448={len(a448)}B "
                         f"mode_id={self.params.mode_id}")
            if not await self._handshake_step(a447, "AUTH#1 (447)", {2}, "447"):
                self.result.end_reason = "handshake_failed:447"
                return self.result
            if not await self._handshake_step(a448, "AUTH#2 (448)",
                                              {2, 99, 100, 176, 849, 2001}, "448"):
                # the reference tolerates a silent 448 reply and keeps the
                # connection — join confirmation may still arrive.
                self.log("    [!] AUTH#2 no reply — continuing anyway")

            # join confirmation window (packets keep being handled)
            join_deadline = time.time() + self.joined_wait_s
            while not self._joined.is_set() and time.time() < join_deadline:
                if self.stop_event.is_set():
                    break
                got = await self._next_packet(timeout=0.3)
                if got is not None:
                    self._handle(got)
            self.result.joined = self._joined.is_set()
            if self.result.joined:
                self.log("    [joined] server is sending match data ✅")
            else:
                self.log("    [!] no cmd 99/176/849 after 448 — keeping "
                         "the connection anyway")

            await self._presence_loop()
        finally:
            self.result.duration_s = time.time() - self._t0
            try:
                if self._transport:
                    self._transport.close()
            except Exception:
                pass
        return self.result

    async def _presence_loop(self):
        """PING every ping_interval_s (tick counts down from 0xFFFFFFFF)
        while consuming server packets, until stop / idle / max duration."""
        ping_t0 = time.time()
        next_ping = ping_t0
        while True:
            now = time.time()
            if self.stop_event.is_set():
                self.result.end_reason = "stop"
                return
            if now - self._last_recv > self.idle_timeout_s:
                self.result.end_reason = "idle_timeout"
                return
            if now - self._t0 > self.max_duration_s:
                self.result.end_reason = "max_duration"
                return
            if self._proto and self._proto.closed:
                self.result.end_reason = "transport_closed"
                return
            if now >= next_ping:
                el_ms = int((now - ping_t0) * 1000)
                tick = (PING_TICK_BASE - 2 * el_ms) & 0xFFFFFFFF
                self._send(up.pkt_ping(tick, self.key, self.mask))
                next_ping = now + self.ping_interval_s
            got = await self._next_packet(timeout=0.25)
            if got is not None:
                self._handle(got)


class GenuineMatchSession:
    """One UDP match over the GENUINE entry, implemented exactly as
    measured in the four successful genuine entries of captures 4–7
    (2026-12-04; CAPTURE_ANALYSIS_2026-12-03.md, addendum):

      HELLO ("<account_id>_<random 4-digit>", fresh per match)
      -> the server's cmd-2 ACK returned VERBATIM (the challenge);
         the server's HELLO echo gets NO reply
      -> cmd-3 PING at ~+1 s — its tick counts down ~2048/s from a
         random ~33–35 M start, the same clock cmd 448 carries
      -> the AUTH pair: 447 (token head per the measured split)
         then 448 (genuine layout) a few ms later, sent
         ping_pair_gap_s after the pre-pair PING with its reply
         in hand (ENTRY_AUDIT Finding 4); while unjoined, the
         genuine reliable layer RETRANSMITS the identical pair
         at +0.3/+0.6/+1.2/+2.4 s (captures 10/11 — the E1–E5
         "sent exactly once" reading was an artefact of ACKs
         landing in 12–168 ms, before any retransmit timer fired;
         ENTRY_AUDIT Finding 3)
      -> the server's join burst (176 + 100 MATCH_INIT + 101 +
         19x 849 + 99 x2) marks us JOINED, as does the spawn
         stream (2012 / 2001)
      -> live play until the server ends the match: cmd 2001 MOVE
         at ~10 Hz (0.1 s median gap, E1–E5), cmd 105 in bursts,
         cmd 2000 ~1/s, cmd-3 PINGs ~1/s, ACKs covering ALL
         inbound streams (sendOption-0/flags-0 included)
      -> server cmd 103: the match was played — played=True,
         end_reason="match_end", with the match duration.
         (cmd 107 is a mid-match death event — E5 fired it 17x
         during one match — and never ends the session.)
      -> POST-PAIR WINDOW: after the pair the session keeps
         PINGing and listens for the join burst until
         refused_window_s (10 s) after the pair; a burst inside
         the window marks us JOINED and the match plays out
         normally (server cmd 103 ends it). No MOVE is sent
         before the burst. When the window passes with no burst
         the entry is refused — end_reason="refused", logged as
         the late-silence verdict ("no join burst within 10s of
         the AUTH pair"). (The genuine burst lands +12–168 ms
         after the 448 in every successful entry E1–E5. A 40 s
         persistence window with a MOVE force-start at +11 s
         was A/B-tested on 2026-12-05 — Lw_Head_Rishu
         inspection §4.2/§5B — and REVERTED the same day: the
         16:19 phone run's 11 refused legs produced zero late
         joins, and the window only doubled the cost of every
         dead round, ~44–48 s cycles.) The idle timeout is
         only the backstop for a joined-but-frozen match; it
         does not end an unjoined leg.

    end_reason == "no_reply" (nothing at all came back inside the
    HELLO window) is the squad's ONLY signal to fall back to the
    JXE framing for this member.
    """

    # inbound cmds that prove the server took us into the match:
    # the join burst (176/100/101/849/99) and the spawn stream
    # (2012; 2001 is handled via the spawn branch)
    BURST_JOIN_CMDS = (100, 101, 2012)

    def __init__(self, assignment: MatchAssignment, *, account_id: int,
                 auth_params: up.Auth448Params,
                 ping_interval_s: float = 1.0,
                 idle_timeout_s: float = 30.0,
                 hello_window_s: float = 10.0,
                 joined_wait_s: float = 15.0,
                 refused_window_s: float = 10.0,
                 auth_resend_s: float = 2.5,
                 max_duration_s: float = 1500.0,
                 pre_pair_delay_s: float = 1.6,
                 pair_gap_s: float = 0.02,
                 ping_pair_gap_s: float = 0.35,
                 pair_resend_offsets_s=(0.3, 0.6, 1.2, 2.4),
                 move_interval_s: float = 0.1,
                 fire105_interval_s=(2.0, 4.0),
                 auth448_style: str = "genuine",
                 genuine_params: Optional[up.GenuineAuth448Params] = None,
                 jxe_params: Optional[up.JxAuth448Params] = None,
                 stop_event: Optional[asyncio.Event] = None,
                 endpoint_factory=None,
                 log=print):
        self.a = assignment
        self.account_id = int(account_id)
        self.params = auth_params
        self.ping_interval_s = ping_interval_s
        self.idle_timeout_s = idle_timeout_s
        self.hello_window_s = hello_window_s
        self.joined_wait_s = joined_wait_s
        # seconds after the AUTH pair the session keeps listening
        # for a join burst/spawn before the entry is declared
        # refused (see class docstring — post-pair window; the
        # 40 s persistence A/B of 2026-12-05 was reverted the
        # same day: it caught nothing in 11 refused legs and
        # doubled the cost of every dead round)
        self.refused_window_s = refused_window_s
        # DEPRECATED compat: the old fixed-interval pair re-send.
        # Accepted so stored session_kwargs keep working; ignored
        # (the genuine reliable-layer cadence below replaces it).
        self.auth_resend_s = auth_resend_s
        self.max_duration_s = max_duration_s
        self.pre_pair_delay_s = pre_pair_delay_s
        self.pair_gap_s = pair_gap_s
        # genuine pre-pair timing (ENTRY_AUDIT Finding 4): the pair
        # leaves 0.25–2.9 s after the pre-pair PING, with the ping's
        # round-trip complete — the session waits for the ping's
        # reply, holding at least this gap after the ping and at
        # most ~0.9 s so a silent server cannot stall the entry
        self.ping_pair_gap_s = ping_pair_gap_s
        # genuine reliable-layer retransmission (ENTRY_AUDIT
        # Finding 3, captures 10/11): while the entry is unjoined,
        # the identical AUTH pair is re-sent at these offsets after
        # the first send (capture 11: 447 x4 / 448 x2..3 inside
        # ~0.5 s; capture 10: re-sends out to +6.9 s)
        self.pair_resend_offsets_s = tuple(pair_resend_offsets_s)
        self.move_interval_s = move_interval_s
        self.fire105_interval_s = fire105_interval_s
        self.stop_event = stop_event or asyncio.Event()
        # test hook: async callable (protocol_factory, (host, port))
        # -> (transport, protocol); None = real UDP
        self.endpoint_factory = endpoint_factory
        self.log = log
        # cmd-448 body style: "genuine" (DEFAULT — the layout
        # measured in captures 4–7, built by pkt_auth448_genuine),
        # "legacy" (the pre-2026-12-04 guild-lineage pkt_auth448)
        # or "jxe" (the JXE-layout body in this framing) — the old
        # styles stay selectable for A/B.
        self.auth448_style = str(auth448_style or "genuine").lower()
        self.genuine_params = genuine_params
        self.jxe_params = jxe_params
        self.key = assignment.key_bytes
        self.mask = assignment.mask or up.DEFAULT_MASK
        # ENTRY_AUDIT Finding 6: a 0300 whose mask parse found
        # nothing leaves mask="" and the DEFAULT silently rode the
        # HELLO — with a wrong mask the server cannot decode the
        # HELLO at all (the gate-A no-reply signature), and no log
        # anywhere recorded which mask a leg used. Track the source
        # so run() logs it per leg; no silent defaults anymore.
        self._mask_from_assignment = bool(assignment.mask)
        self.tracker = AckTracker()
        self.result = SessionResult(framing="genuine")
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=4000)
        self._proto: Optional[_UdpProtocol] = None
        self._transport = None
        self._last_recv = 0.0
        self._t0 = 0.0
        self._joined = asyncio.Event()
        self._n100 = 0
        self._challenge_answered = False
        self._end_cmd: Optional[int] = None
        self._pair_t: Optional[float] = None  # when the pair was sent
        # the ping tick clock: random start ~33–37 M, counting
        # UP 2000/s (capture 12 regression)
        self._tick_start = random.randint(*TICK_START_RANGE)
        # the 448's ticks: the LOGIN moment's .NET ticks (capture
        # 12) — from the login's own params when wired, else
        # stamped at session construction
        self._login_ticks = (
            self.params.login_ticks if self.params is not None
            and getattr(self.params, "login_ticks", None)
            else up._login_ticks_now())
        # capture 12 saw a 3-digit suffix ("_710"): the suffix is
        # a plain unpadded number, not always 4 digits
        self.hello_suffix = str(random.randint(0, 9999))
        self._next_oid = 2          # 447 took oid 0, 448 oid 1
        self._move_seq = 0
        self._pos = {"x": 0, "y": 0, "z": 0, "team": 1, "slot": 1}

    # ── helpers ──────────────────────────────────────────────────────
    def _tick(self) -> int:
        """The session tick NOW: starts at _tick_start and counts
        UP 2000 per second (capture 12's regression: 2000.0/s)."""
        up_ = int(TICK_RATE_PER_S * (time.time() - self._t0))
        return (self._tick_start + up_) & 0xFFFFFFFF

    def _alloc_oid(self) -> int:
        oid = self._next_oid
        self._next_oid = (self._next_oid + 1) & 0xFFFF
        return oid

    def _send(self, pkt: bytes, label: str = ""):
        if self._transport and not self._proto.closed:
            # unconnected socket: every datagram names its destination
            self._transport.sendto(pkt, (self.a.host, self.a.port))
            self.result.packets_sent += 1
            if label:
                self.log(f"    -> {label} ({len(pkt)} B)")

    def _send_ping(self):
        self._send(up.pkt_ping(self._tick(), self.key, self.mask))

    def _set_joined(self, source: str):
        if not self.result.joined:
            self.result.joined = True
            if self._pair_t is not None:
                dt = time.time() - self._pair_t
                if dt > 7.0:
                    # seconds after the pair, when every genuine
                    # burst lands within ~0.2 s — a join this late
                    # is still inside the window, but worth
                    # flagging distinctly in the log
                    self.log(f"    [late join] server took us into "
                             f"the match at +{dt:.1f}s after the "
                             f"AUTH pair ({source}) ✅")
                else:
                    self.log(f"    [joined] server took us into "
                             f"the match (+{dt:.1f}s after the "
                             f"pair, {source}) ✅")
            else:
                self.log(f"    [joined] server took us into the "
                         f"match ({source}) ✅")
        self._joined.set()

    # ── packet handling ──────────────────────────────────────────────
    def _handle(self, pkt: bytes):
        """Process one received packet: the challenge rule, the
        HELLO-echo rule, ACK coverage for all streams, join/spawn/
        end detection. Returns the cmd or None for undecodable
        packets."""
        h = up.decode_header(pkt, self.key, self.mask)
        if not h:
            return None
        cmd = h["cmd"]
        self._last_recv = time.time()
        self.result.packets_received += 1
        if cmd == up.CMD_ACK and not self._challenge_answered:
            # THE genuine challenge response: the client REBUILDS
            # the cmd-2 packet — capture 12 byte-proved it differs
            # from the server's ACK only in byte 0 (a fresh
            # msg_key); the earlier "returned verbatim" reading
            # (E1–E5) was a coincidence of colliding msg_keys.
            # Rebuild from the ACK's own body; fall back to the
            # verbatim echo only if the body won't decode.
            self._challenge_answered = True
            body = up.packet_body(pkt, h, self.key)
            if body is not None and len(body) >= 2:
                acked = int.from_bytes(body[:2], "little")
                self._send(up.pkt_ack(acked, self.key, self.mask,
                                      "short"),
                           "challenge: ACK rebuilt (fresh msg_key)")
            else:
                self._send(pkt, "challenge: server ACK returned "
                                "verbatim (body undecodable)")
            return cmd
        if cmd == up.CMD_HELLO:
            # The server's echo of our own HELLO: the genuine client
            # sends NOTHING in response, and the echo is not part of
            # the server's reliable stream (its orderId is ours) —
            # never tracked, never ACKed.
            return cmd
        dup = self.tracker.note_order(h)
        ack = self.tracker.ack_for(h, dup, all_streams=True)
        if ack is not None:
            self._send(up.pkt_ack(ack, self.key, self.mask, "regular"))
        if cmd == 100:
            self._n100 += 1
            self.result.cmd100_repeats = self._n100
        if cmd in up.JOIN_CONFIRM_CMDS or cmd in self.BURST_JOIN_CMDS:
            self._set_joined(f"cmd {cmd}")
        elif cmd == up.CMD_SPAWN:
            sp = parse_server_pos(h, pkt, self.key)
            if sp:
                if self.result.spawn is None:
                    self.result.spawn = sp
                    self.log(f"    [spawn] team={sp['team']} "
                             f"slot={sp['slot']} x={sp['x']} "
                             f"y={sp['y']} z={sp['z']}")
                self._pos.update(sp)
            self._set_joined("spawn 2001")
        if cmd == up.CMD_MATCH_END:
            self._end_cmd = cmd
        elif cmd == up.CMD_DEAD:
            # cmd 107 = a death in the match (E5: 17 of them across
            # one 265 s CS match) — the genuine client plays on;
            # only cmd 103 ends the match.
            self.log("    [death] cmd 107 — death event, match "
                     "continues")
        return cmd

    async def _next_packet(self, timeout: float):
        try:
            return await asyncio.wait_for(self._queue.get(), timeout=timeout)
        except asyncio.TimeoutError:
            return None

    # ── pair construction ────────────────────────────────────────────
    def _derive_genuine_params(self) -> up.GenuineAuth448Params:
        """Genuine-448 inputs from the assignment itself: the mode
        byte is the 0300's game_mode, the block's first byte its
        map_id (both fall back to the legacy params / 1), the
        csoversea segment's ending byte its match_mode, the
        server IP is the assignment's host, the device hash is the
        account's own (via auth_params), the ticks are the LOGIN
        moment's .NET ticks (filled in at pair time). block_x is
        NOT the 0300's room_x — capture 12 refuted that derivation
        (room_x 3, genuine x 1); it defaults to the majority
        genuine value 1."""
        ex = self.a.extra448 or {}
        mode = ex.get("game_mode", ex.get("mode_id", self.params.mode_id))
        return up.GenuineAuth448Params(
            mode_id=int(mode),
            map_id=int(ex.get("map_id", 1)),
            match_mode=int(ex.get("match_mode",
                                  ex.get("slot_byte", 1))),
            region="BD",
            block_x=int(ex.get("block_x", 1)),
            # csoversea slots: capture-12 copied-shape guesses by
            # default (ENTRY_DIFF_REPORT §6); ex may override them
            # (and cs_legacy_frozen) for A/B tests
            cs_counter=int(ex.get("cs_counter", 4)),
            cs_session_byte=int(ex.get("cs_session_byte", 0x09)),
            cs_legacy_frozen=bool(ex.get("cs_legacy_frozen", False)),
            server_ip=self.a.host,
            device_hash=self.params.device_hash,
            ticks=None)   # filled with the login ticks at pair time

    def _build_pair(self):
        """Build ([447, ...], 448) in the selected style and log
        the split + sizes (the genuine style sends one 447 per
        token chunk — see udp_proto.auth447_split). Raises
        ValueError on a refused build (identity / version guards)
        — run() turns that into an end_reason."""
        style = self.auth448_style
        if style == "jxe" and self.jxe_params is None:
            self.log("    [448] style=jxe requested but no "
                     "JxAuth448Params supplied — falling back "
                     "to the genuine layout")
            style = "genuine"
        if style not in ("genuine", "legacy", "jxe"):
            self.log(f"    [448] unknown style {style!r} — "
                     "using the genuine layout")
            style = "genuine"
        token = self.a.token
        if style == "jxe":
            head_len = up.JX_TOKEN_HEAD_LEN
            a447 = up.pkt_auth447(token, self.key, self.mask,
                                  order_id=0, head_len=head_len)
            a448 = up.pkt_auth448_jxe(token, self.key, self.mask,
                                      self.account_id,
                                      self.jxe_params, order_id=1)
            self.log(f"    [448] style=jxe-layout split=fixed"
                     f"{head_len} tail={len(token) - head_len} "
                     f"447={len(a447)}B 448={len(a448)}B "
                     f"mode_id={self.jxe_params.mode_id} "
                     f"server_ip={self.jxe_params.server_ip} "
                     "csoversea_block=yes")
            self._next_oid = 2
            return [a447], a448
        if style == "legacy":
            a447 = up.pkt_auth447(token, self.key, self.mask, order_id=0)
            a448 = up.pkt_auth448(token, self.key, self.mask,
                                  self.account_id, self.a.match_id,
                                  self.params, order_id=1)
            tail_len = up.token_tail_len_for(token)
            self.log(f"    [448] style=legacy-layout split=ratio2/13 "
                     f"head={len(token) - tail_len} tail={tail_len} "
                     f"447={len(a447)}B 448={len(a448)}B "
                     f"mode_id={self.params.mode_id}")
            self._next_oid = 2
            return [a447], a448
        gp = self.genuine_params or self._derive_genuine_params()
        if gp.ticks is None:
            gp.ticks = self._login_ticks
        # the genuine split (capture 12): one 447 per chunk, the
        # 448 last; order ids run 0..n-1 for the 447s, n for the
        # 448, and the live stream continues at n+1
        chunks, tail_len = up.auth447_split(len(token))
        if gp.token_tail_len is None:
            gp.token_tail_len = tail_len
        a447s = []
        off = 0
        for i, clen in enumerate(chunks):
            a447s.append(up.pkt_auth447(
                token, self.key, self.mask, order_id=i,
                head_len=clen, offset=off))
            off += clen
        a448 = up.pkt_auth448_genuine(token, self.key, self.mask,
                                      self.account_id,
                                      self.a.match_id, gp,
                                      order_id=len(chunks))
        self._next_oid = len(chunks) + 1
        self.log(f"    [448] style=genuine-layout "
                 f"token_len={len(token)} "
                 f"split=chunks{chunks} head={sum(chunks)} "
                 f"tail={tail_len} "
                 f"447={[len(p) for p in a447s]}B 448={len(a448)}B "
                 f"mode_id={gp.mode_id} map_id={gp.map_id} "
                 f"server_ip={gp.server_ip} "
                 f"version={gp.client_version} csoversea_block=yes")
        # the exact csoversea segment bytes this leg sends
        # (ENTRY_DIFF_REPORT §6.4) — so any future refusal or
        # success can be diffed against precisely what went out
        seg = up.csoversea_segment_for(gp)
        self.log(f"    [448] csoversea segment ({len(seg)}B) "
                 f"counter={gp.cs_counter} "
                 f"session=0x{gp.cs_session_byte:02x} "
                 f"legacy_frozen={gp.cs_legacy_frozen}: {seg.hex()}")
        return a447s, a448

    # ── main entry ───────────────────────────────────────────────────
    async def run(self) -> SessionResult:
        self._t0 = time.time()
        self._last_recv = self._t0
        loop = asyncio.get_running_loop()
        try:
            if self.endpoint_factory is not None:
                self._transport, self._proto = await self.endpoint_factory(
                    lambda: _UdpProtocol(self._queue, include_addr=True),
                    (self.a.host, self.a.port))
            else:
                # UNCONNECTED endpoint (as the JXE session): replies
                # from any source are received — the match server may
                # answer from a proxy address.
                self._transport, self._proto = await loop.create_datagram_endpoint(
                    lambda: _UdpProtocol(self._queue, include_addr=True),
                    local_addr=("0.0.0.0", 0))
        except Exception as e:
            self.result.end_reason = f"udp_connect_failed:{e}"[:80]
            return self.result

        try:
            if not await self._hello_phase():
                if self.stop_event.is_set():
                    self.result.end_reason = "stop"
                elif self.result.packets_received == 0:
                    # total silence — the squad's JXE-fallback signal
                    self.result.end_reason = "no_reply"
                else:
                    self.result.end_reason = "handshake_failed:hello"
                return self.result
            # the full parsed 0300, logged every session (the
            # 2026-12-04 phone log could not even state the
            # assignment's mode — that gap closes here)
            ex = self.a.extra448 or {}
            # the mask this leg's HELLO/448 are encoded with, and
            # where it came from (ENTRY_AUDIT Finding 6): a DEFAULT
            # fallback means parse_0300 found no mask in the 0300 —
            # the server then cannot decode our HELLO at all
            mask_note = (f"mask={self.mask}"
                         if self._mask_from_assignment else
                         f"mask={self.mask} (DEFAULT FALLBACK — "
                         "parse_0300 found no mask in this 0300)")
            self.log(f"    [0300] match_id={self.a.match_id} "
                     f"server={self.a.server} "
                     f"game_mode={ex.get('game_mode', ex.get('mode_id'))} "
                     f"map_id={ex.get('map_id', ex.get('a0'))} "
                     f"match_mode={ex.get('match_mode', ex.get('slot_byte'))} "
                     f"sleep_ms={ex.get('sleep_ms')} "
                     f"token_len={len(self.a.token)} "
                     f"{mask_note} key_len={len(self.key)}")
            try:
                a447s, a448 = self._build_pair()
            except ValueError as e:
                self.result.end_reason = f"auth448_build_failed:{e}"[:80]
                return self.result
            await self._entry_and_live(a447s, a448)
        finally:
            self.result.duration_s = time.time() - self._t0
            try:
                if self._transport:
                    self._transport.close()
            except Exception:
                pass
        return self.result

    async def _hello_phase(self) -> bool:
        """Send HELLO (fresh random 4-digit suffix) and wait out the
        handshake. The genuine client retries the HELLO with
        doubling gaps when the server stays silent (capture 1,
        attempt 2: 0.5s -> ~10s gaps); any decodable reply — the
        cmd-2 challenge above all — completes the phase. Returns
        True when the server answered at all."""
        hello = up.pkt_hello(str(self.account_id), self.hello_suffix,
                             self.key, self.mask)
        deadline = self._t0 + self.hello_window_s
        gap = 0.5
        self._send(hello, f"HELLO suffix={self.hello_suffix}")
        next_send = time.time() + gap
        while time.time() < deadline:
            if self.stop_event.is_set():
                return False
            got = await self._next_packet(timeout=0.1)
            if got is not None:
                cmd = self._handle(got[0])
                if cmd is not None:
                    return True
                continue    # undecodable noise — keep waiting
            if time.time() >= next_send:
                self._send(hello, "HELLO (retry)")
                gap = min(gap * 2.0, 4.0)
                next_send = time.time() + gap
        return self.result.packets_received > 0

    async def _drain_for(self, seconds: float):
        """Consume server packets during a startup gap (they count
        as activity / join evidence, exactly as in the main loop)."""
        end = time.time() + seconds
        while time.time() < end:
            if self.stop_event.is_set():
                return
            got = await self._next_packet(
                timeout=min(0.05, max(0.0, end - time.time())))
            if got is not None:
                self._handle(got[0])

    def _finish_match_end(self):
        """Server cmd 103 landed: if the server had taken us
        in, the match was PLAYED (result.played, with the duration
        run() records); either way the session ends here. (The
        genuine client may linger a few seconds on the results
        screen still pinging/acking — E5: ~16 s of tail — but the
        match is settled at the 103, so we end.)"""
        self.result.joined = self.result.joined or self._joined.is_set()
        if self.result.joined:
            self.result.played = True
        self.result.end_reason = "match_end"
        self.log(f"    [match end] server cmd {self._end_cmd} — "
                 f"played={self.result.played}")

    async def _entry_and_live(self, a447s: list, a448: bytes):
        """The measured entry, then live play (captures 4–7 §4–§7
        + E5 corrections): wait out the pre-pair delay (inbound
        keeps being handled), PING, wait for the ping's reply
        (floor ping_pair_gap_s), the pair (447, a few ms, 448),
        pair retransmissions on the genuine cadence while
        unjoined, then the live loop: PINGs ~1/s on the count-UP
        tick;
        once joined, MOVE ~10 Hz, cmd 105 in bursts, cmd 2000
        ~1/s — until the server ends the match (cmd 103), stop,
        idle (joined legs only), max duration, or the refused
        verdict (no join burst within refused_window_s of the
        pair — the late-silence verdict)."""
        pair_at = self._t0 + self.pre_pair_delay_s
        while time.time() < pair_at:
            if self.stop_event.is_set():
                self.result.end_reason = "stop"
                return
            if self._end_cmd is not None:
                self._finish_match_end()
                return
            got = await self._next_packet(
                timeout=min(0.05, max(0.0, pair_at - time.time())))
            if got is not None:
                self._handle(got[0])
        self._send_ping()
        ping_t = time.time()
        # genuine pre-pair timing (ENTRY_AUDIT Finding 4): the pair
        # leaves 0.25–2.9 s after the pre-pair PING, with the ping's
        # round-trip complete (~30 ms in the captures) — never in
        # the same millisecond as the ping, as the old code did.
        # Wait for a reply handled after the ping, holding at least
        # ping_pair_gap_s; cap the wait at 0.9 s so a silent server
        # cannot stall the entry past its window.
        reply_deadline = ping_t + 0.9
        while time.time() < reply_deadline:
            if self.stop_event.is_set():
                self.result.end_reason = "stop"
                return
            if self._end_cmd is not None:
                self._finish_match_end()
                return
            if self._last_recv >= ping_t \
                    and time.time() - ping_t >= self.ping_pair_gap_s:
                break
            got = await self._next_packet(
                timeout=min(0.05, max(0.0,
                                      reply_deadline - time.time())))
            if got is not None:
                self._handle(got[0])
        # the 447 chunks go back-to-back (capture 12: chunk 2 in
        # the same millisecond as chunk 1); the 448 follows after
        # the pair gap (genuine: +2–31 ms after the last 447)
        for i, a447 in enumerate(a447s):
            self._send(a447, f"AUTH#1 (447) {i + 1}/{len(a447s)}")
        await self._drain_for(self.pair_gap_s)
        self._send(a448, "AUTH#2 (448)")
        pair_t = time.time()
        self._pair_t = pair_t
        resend_idx = 0

        next_ping = pair_t + self.ping_interval_s
        next_move = pair_t
        next_105 = pair_t + random.uniform(*self.fire105_interval_s)
        next_2000 = pair_t + self.ping_interval_s
        warned = False
        while True:
            now = time.time()
            if self.stop_event.is_set():
                self.result.end_reason = "stop"
                return
            if self._end_cmd is not None:
                self._finish_match_end()
                return
            if not self._joined.is_set() \
                    and now - pair_t > self.refused_window_s:
                # REFUSED verdict (late-silence): the full window
                # passed with no join burst — the session PINGed
                # throughout, so a merely-late burst had its
                # chance to land. Only now is the entry refused.
                self.result.end_reason = "refused"
                self.log(f"    [refused] no join burst within "
                         f"{self.refused_window_s:.0f}s of the AUTH "
                         "pair — late-silence verdict, entry refused")
                return
            if self._joined.is_set() \
                    and now - self._last_recv > self.idle_timeout_s:
                # the idle backstop guards a JOINED-but-frozen
                # match only; an unjoined leg is governed by the
                # refused window above, not by recv silence
                self.result.end_reason = "idle_timeout"
                return
            if now - self._t0 > self.max_duration_s:
                self.result.end_reason = "max_duration"
                return
            if self._proto and self._proto.closed:
                self.result.end_reason = "transport_closed"
                return
            if now >= next_ping:
                self._send_ping()
                next_ping = now + self.ping_interval_s
            joined = self._joined.is_set()
            if not joined \
                    and resend_idx < len(self.pair_resend_offsets_s) \
                    and now - pair_t >= \
                    self.pair_resend_offsets_s[resend_idx]:
                # genuine reliable-layer retransmission (captures
                # 10/11, ENTRY_AUDIT Finding 3): while the entry is
                # unjoined the identical pair goes out again — the
                # first copy is not the only copy the server sees
                resend_idx += 1
                for i, a447 in enumerate(a447s):
                    self._send(a447, f"AUTH#1 (447) {i + 1}/"
                                     f"{len(a447s)} "
                                     f"re-send #{resend_idx}")
                self._send(a448, f"AUTH#2 (448) re-send "
                                 f"#{resend_idx}")
                self.log(f"    [resend] AUTH pair re-sent "
                         f"#{resend_idx} at +{now - pair_t:.2f}s "
                         "(no join burst yet — genuine cadence)")
            if joined:
                if now >= next_move:
                    self._pos["x"] += random.randint(-2, 2)
                    self._pos["y"] += random.randint(-2, 2)
                    self._send(up.pkt_move(
                        self._pos["team"], self._pos["slot"],
                        self._pos["x"], self._pos["y"], self._pos["z"],
                        self.key, self.mask,
                        order_id=self._alloc_oid(), seq=self._move_seq),
                        "MOVE (2001)")
                    self._move_seq += 1
                    next_move = now + self.move_interval_s
            if joined:
                if now >= next_105:
                    self._send(up.pkt_cmd105(
                        self._tick(), self.key, self.mask,
                        order_id=self._alloc_oid()), "cmd 105")
                    next_105 = now + random.uniform(
                        *self.fire105_interval_s)
                if now >= next_2000:
                    self._send(up.pkt_cmd2000(
                        self.key, self.mask,
                        order_id=self._alloc_oid()), "cmd 2000")
                    next_2000 = now + self.ping_interval_s
            if not joined and not warned \
                    and now - pair_t > self.joined_wait_s:
                # only reachable when a caller sets joined_wait_s
                # below refused_window_s — the verdict itself is
                # the refused check above
                self.log("    [!] no join burst after the 448 — the "
                         "server has not taken us into the match")
                warned = True
            got = await self._next_packet(timeout=0.05)
            if got is not None:
                self._handle(got[0])



class JxeMatchSession:
    """One UDP match in the JXE framing (udp_proto's jx_* codec) — the
    second wire format, from JXE_METHOD_DIFF_2026-12-02.md.

    Flow (the reference's, which runs daily): HELLO -> 0.3s -> cmd 447
    -> 0.2s -> cmd 448, with NO reply gating between steps (the server
    does not ACK the startup packets in this framing — waiting for ACKs
    is the mask-framing session's model, and applying it here would
    stall the handshake). Then presence: keepalive cmd-1 ping every
    ~3s and anti-AFK cmd-104 fire every 2–4s, until the server ends the
    match (cmd 103 MATCH_END / 107 DEAD), the server goes idle, a stop
    is requested, or the max duration hits.

    End-of-match cmd detection: if the datagram parses as a JXE frame
    (outer key + crc valid), its INNER cmd decides; otherwise the raw
    little-endian cmd at bytes 2:4 decides — the reference reads it raw,
    and the parse-first rule keeps a framed packet whose body length
    happens to be 103/107 from faking a match end.

    Dialect A/B role (2026-12-05): this session is one of the squad's
    two entry dialects — the GloryRunner/SquadCoordinator alternation
    runs the genuine dialect first and hands the next round to this
    dialect when a full round's genuine legs all failed to join (see
    squad.SquadCoordinator's entry_dialect). The leg's outcome is
    logged with a distinct [jxe-dialect] line (server cmd / silence /
    cap, with rx/tx counts) so a run log makes the dialect's result
    unmistakable."""

    def __init__(self, assignment: MatchAssignment, *, account_id: int,
                 startup: up.JxAuth448Params,
                 ping_interval_s: float = 3.0,
                 fire_interval_s=(2.0, 4.0),
                 idle_timeout_s: float = 30.0,
                 max_duration_s: float = 1500.0,
                 hello_gap_s: float = 0.3,
                 auth_gap_s: float = 0.2,
                 stop_event: Optional[asyncio.Event] = None,
                 endpoint_factory=None,
                 log=print):
        self.a = assignment
        self.account_id = int(account_id)
        self.startup = startup
        self.ping_interval_s = ping_interval_s
        self.fire_interval_s = fire_interval_s
        self.idle_timeout_s = idle_timeout_s
        self.max_duration_s = max_duration_s
        self.hello_gap_s = hello_gap_s
        self.auth_gap_s = auth_gap_s
        self.stop_event = stop_event or asyncio.Event()
        self.endpoint_factory = endpoint_factory
        self.log = log
        self.key = assignment.key_bytes
        self.result = SessionResult(framing="jxe")
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=4000)
        self._proto: Optional[_UdpProtocol] = None
        self._transport = None
        self._last_recv = 0.0
        self._t0 = 0.0
        self._seen_sources = set()

    def _send(self, pkt: bytes, label: str = ""):
        if self._transport and not self._proto.closed:
            # the socket is unconnected (research finding #2): every
            # datagram names its destination explicitly
            self._transport.sendto(pkt, (self.a.host, self.a.port))
            self.result.packets_sent += 1
            if label:
                self.log(f"    -> {label} ({len(pkt)} B)")

    @staticmethod
    def _end_cmd(pkt: bytes, key: bytes) -> Optional[int]:
        """The cmd that ends the match in this datagram, or None."""
        parsed = up.jx_parse_frame(pkt, key)
        if parsed is not None and parsed["crc_ok"]:
            cmd = parsed["cmd"]
        elif len(pkt) >= 4:
            cmd = pkt[2] | (pkt[3] << 8)
        else:
            return None
        return cmd if cmd in (up.CMD_MATCH_END, up.CMD_DEAD) else None

    def _handle(self, pkt: bytes, addr=None) -> bool:
        """Process one received datagram. Returns True on match end."""
        self._last_recv = time.time()
        self.result.packets_received += 1
        if addr is not None and addr not in self._seen_sources:
            # the socket is unconnected, so datagrams from ANY source
            # count as activity — log where they actually came from
            # (research finding #2: replies may originate from a proxy
            # address rather than the 0300's server_addr, which a
            # connected socket would silently drop)
            self._seen_sources.add(addr)
            note = "" if (addr[0], addr[1]) == (self.a.host, self.a.port) \
                else f" — NOT the assigned endpoint {self.a.server}"
            self.log(f"    [rx] datagram source {addr[0]}:{addr[1]}{note}")
        if not self.result.joined:
            self.result.joined = True
            self.log("    [joined] server is talking to us ✅")
        cmd = self._end_cmd(pkt, self.key)
        if cmd is not None:
            self.result.end_cmd = cmd
            return True
        return False

    async def _next_packet(self, timeout: float):
        try:
            return await asyncio.wait_for(self._queue.get(), timeout=timeout)
        except asyncio.TimeoutError:
            return None

    async def run(self) -> SessionResult:
        self._t0 = time.time()
        self._last_recv = self._t0
        loop = asyncio.get_running_loop()
        try:
            if self.endpoint_factory is not None:
                self._transport, self._proto = await self.endpoint_factory(
                    lambda: _UdpProtocol(self._queue, include_addr=True),
                    (self.a.host, self.a.port))
            else:
                # UNCONNECTED endpoint (research finding #2): bound
                # locally only; sends name the destination per datagram
                # (see _send) and replies from ANY source are received
                # — the reference flow's plain sendto/recvfrom socket.
                self._transport, self._proto = await loop.create_datagram_endpoint(
                    lambda: _UdpProtocol(self._queue, include_addr=True),
                    local_addr=("0.0.0.0", 0))
        except Exception as e:
            self.result.end_reason = f"udp_connect_failed:{e}"[:80]
            return self.result

        try:
            # startup sequence — sent back-to-back, no reply gating
            self._send(up.jx_pkt_hello(self.account_id, self.key), "HELLO (jx)")
            await self._drain_for(self.hello_gap_s)
            self._send(up.jx_pkt_auth447(self.a.token, self.key), "AUTH#1 447 (jx)")
            await self._drain_for(self.auth_gap_s)
            self._send(up.jx_pkt_auth448(self.a.token, self.key,
                                         self.account_id, self.startup),
                       "AUTH#2 448 (jx)")
            await self._presence_loop()
        finally:
            self.result.duration_s = time.time() - self._t0
            try:
                if self._transport:
                    self._transport.close()
            except Exception:
                pass
        self._finish()
        return self.result

    def _finish(self):
        """Settle `played` and log the leg's outcome in the
        distinct [jxe-dialect] form. Played mirrors the reference's
        completion semantics: the server talked to us AND the match
        ran its course — a server end frame (103/107), or traffic
        followed by silence. A leg the server never answered at all
        (rx 0) is neither joined nor played."""
        r = self.result
        r.played = bool(r.joined and (
            r.end_cmd is not None
            or (r.end_reason == "idle_timeout" and r.packets_received > 0)))
        counts = f"rx {r.packets_received}, tx {r.packets_sent}"
        if r.end_cmd is not None:
            line = f"ended by server {r.end_cmd}"
        elif r.end_reason == "idle_timeout":
            line = f"ended by {self.idle_timeout_s:g}s silence"
        elif r.end_reason == "max_duration":
            line = "ended by duration cap"
        elif r.end_reason == "stop":
            line = "ended by stop"
        elif r.end_reason:
            line = f"ended: {r.end_reason}"
        else:
            line = "ended"
        self.log(f"    [jxe-dialect] {line} ({counts})")

    async def _drain_for(self, seconds: float):
        """Consume server packets during a startup gap (they count as
        activity / join evidence, exactly as in the main loop)."""
        end = time.time() + seconds
        while time.time() < end:
            if self.stop_event.is_set():
                return
            got = await self._next_packet(timeout=min(0.05, end - time.time()))
            if got is not None:
                self._handle(got[0], got[1])

    async def _presence_loop(self):
        next_ping = time.time()
        next_fire = time.time() + random.uniform(*self.fire_interval_s)
        while True:
            now = time.time()
            if self.result.end_cmd is not None:
                # an end frame landed during a startup drain — the
                # match is already over, don't wait out the silence
                self.result.end_reason = "match_end"
                return
            if self.stop_event.is_set():
                self.result.end_reason = "stop"
                return
            if now - self._last_recv > self.idle_timeout_s:
                self.result.end_reason = "idle_timeout"
                return
            if now - self._t0 > self.max_duration_s:
                self.result.end_reason = "max_duration"
                return
            if self._proto and self._proto.closed:
                self.result.end_reason = "transport_closed"
                return
            if now >= next_ping:
                self._send(up.jx_pkt_ping(self.key))
                next_ping = now + self.ping_interval_s
            if now >= next_fire:
                self._send(up.jx_pkt_fire(self.key))
                next_fire = now + random.uniform(*self.fire_interval_s)
            got = await self._next_packet(timeout=0.1)
            if got is not None and self._handle(got[0], got[1]):
                self.result.end_reason = "match_end"
                return


def _is_placeholder_host(h) -> bool:
    if not h or h in ("localhost", "0.0.0.0", "::1", ""):
        return True
    for pref in ("127.", "10.", "192.168.", "169.254."):
        if h.startswith(pref):
            return True
    if h.startswith("172."):
        try:
            if 16 <= int(h.split(".")[1]) <= 31:
                return True
        except Exception:
            pass
    return False


class UdpMatchEngine:
    """MatchEngine-shaped adapter: per cycle, matchmake (TCP) -> 0300 ->
    UDP session -> progress callback (run_level's EXP probe)."""

    def __init__(self, login: dict, online_addr: str, cfg: dict,
                 profile: dict, region: str = "BD", log=print):
        self.login = login
        self.online_addr = online_addr
        self.cfg = cfg or {}
        self.profile = profile or {}
        self.region = region
        self.log = log
        self.stats = MatchStats()
        self._stop_requested = False
        self._stop_event: Optional[asyncio.Event] = None
        self._on_progress = None
        self._start_time = 0.0
        self.jitter = bool(self.cfg.get("jitter", True))
        # match mode (level_config "mode"): cs_ranked | lone_wolf | br
        mode = str(self.cfg.get("mode", "cs_ranked")).lower()
        if mode not in MODE_PRESETS:
            self.log(f"  ⚠️ unknown mode {mode!r} in config — "
                     "falling back to cs_ranked")
            logger.warning(f"unknown farm mode {mode!r} — using cs_ranked")
            mode = "cs_ranked"
        self.mode = mode
        # UDP wire framing (level_config "udp_framing"): "rishu" = the
        # mask/XOR framing of udp_proto.build_pkt (Phase A default);
        # "jxe" = the 0x5A/TEA-CBC framing of udp_proto's jx_* codec
        # (JXE_METHOD_DIFF_2026-12-02.md). Unknown values fall back to
        # "rishu" with a warning — never a silent behaviour change.
        framing = str(self.cfg.get("udp_framing", "rishu")).lower()
        if framing not in ("rishu", "jxe"):
            self.log(f"  ⚠️ unknown udp_framing {framing!r} in config — "
                     "falling back to rishu")
            logger.warning(f"unknown udp_framing {framing!r} — using rishu")
            framing = "rishu"
        self.framing = framing
        self.last_session_result: Optional[SessionResult] = None
        # per-account stable device identity (safety rule 1)
        self._device_hash, self._fingerprint = device_identity(
            login.get("uid") or login.get("account_id"), self.profile)

    # ── MatchEngine interface ────────────────────────────────────────
    def on_progress(self, callback):
        self._on_progress = callback

    def stop(self):
        self._stop_requested = True
        if self._stop_event is not None:
            self._stop_event.set()

    async def start(self, team_code: str = "0", max_cycles: int = 1000) -> MatchStats:
        self._stop_requested = False
        self._stop_event = asyncio.Event()
        self._start_time = time.time()
        self.stats.current_state = "starting"
        self.log(f"  🚀 UDP level engine started — gateway {self.online_addr}, "
                 f"max_cycles={max_cycles}")
        rest_block = int(self.cfg.get("rest_block_matches", 4))
        since_rest = 0
        while not self._stop_requested and self.stats.cycles_completed < max_cycles:
            try:
                played = await self._run_cycle()
            except Exception as e:
                logger.error(f"UDP cycle error: {e}")
                self.stats.last_error = str(e)[:120]
                self.log(f"  ❌ UDP cycle error: {e}")
                played = False
                self.stats.cycles_completed += 1
                self._emit_progress()
                await asyncio.sleep(3)
                continue
            self.stats.cycles_completed += 1
            self.stats.uptime_seconds = time.time() - self._start_time
            self._emit_progress()
            if self._stop_requested or self.stats.cycles_completed >= max_cycles:
                break
            if played:
                since_rest += 1
                if rest_block and since_rest >= rest_block:
                    since_rest = 0
                    await self._rest_gap()
                    continue
            await self._cycle_delay()
        self.stats.current_state = "stopped"
        self.stats.uptime_seconds = time.time() - self._start_time
        return self.stats

    # ── one cycle ────────────────────────────────────────────────────
    async def _run_cycle(self) -> bool:
        cycle_num = self.stats.cycles_completed + 1
        self.stats.current_state = "matchmaking"
        self.log(f"\n  🔄 UDP cycle #{cycle_num}: matchmaking…")
        mm = Matchmaker(
            self.online_addr,
            session_key=self.login["key"], session_iv=self.login["iv"],
            jwt=self.login["jwt"], account_id=self.login["account_id"],
            kts=self.login["ts"], region=self.region, mode=self.mode,
            send_len_bytes=int(self.cfg.get("udp_send_len_bytes", 4)),
            wait_0300_s=float(self.cfg.get("udp_wait_0300_s", 90.0)),
            client_version=str(self.cfg.get("udp_client_version", "1.132.1")),
            # the header mask is a mask-framing concept; a jxe-framing
            # assignment without one is still a real assignment
            require_mask=(self.framing != "jxe"))
        assignment = await mm.matchmake()
        if assignment is None:
            self.stats.last_error = "no_0300"
            self.log("  ⏭️  no 0300 assignment — cycle aborted")
            return False
        # On success the assignment carries the LIVE gateway connection
        # (assignment.gateway — research finding #1): it stays open for
        # the whole UDP session, and this cycle owns closing it, on
        # every exit path below.
        try:
            if _is_placeholder_host(assignment.host) or not assignment.port:
                self.stats.last_error = "bad_match_server"
                self.log(f"  ⏭️  0300 gave unusable server {assignment.server!r}")
                return False
            self.stats.matches_started += 1
            self.stats.current_state = "in_match"
            self.log(f"  🎮 match {assignment.match_id} on {assignment.server} — joining via UDP")
            if self.framing == "jxe":
                try:
                    startup = self._jx_startup_params(assignment)
                except ValueError as e:
                    self.stats.last_error = "mode_params"
                    self.log(f"  ⏭️  cannot build cmd 448 for mode {self.mode}: {e}")
                    return False
                session = JxeMatchSession(
                    assignment,
                    account_id=self.login["account_id"],
                    startup=startup,
                    ping_interval_s=float(self.cfg.get("udp_ping_interval_s", DEFAULT_PING_INTERVAL_S)),
                    idle_timeout_s=float(self.cfg.get("udp_jxe_idle_timeout_s", 30.0)),
                    max_duration_s=float(self.cfg.get("udp_jxe_max_match_s", 1500.0)),
                    stop_event=self._stop_event,
                    log=self.log)
            else:
                try:
                    auth_params = self._auth_params(assignment)
                except ValueError as e:
                    self.stats.last_error = "mode_params"
                    self.log(f"  ⏭️  cannot build cmd 448 for mode {self.mode}: {e}")
                    return False
                session = MatchSession(
                    assignment,
                    account_id=self.login["account_id"],
                    auth_params=auth_params,
                    ping_interval_s=float(self.cfg.get("udp_ping_interval_s", DEFAULT_PING_INTERVAL_S)),
                    idle_timeout_s=float(self.cfg.get("udp_idle_timeout_s", DEFAULT_IDLE_TIMEOUT_S)),
                    handshake_timeout_s=float(self.cfg.get("udp_handshake_timeout_s", DEFAULT_HANDSHAKE_TIMEOUT_S)),
                    max_duration_s=float(self.cfg.get("udp_max_match_s", DEFAULT_MAX_MATCH_S)),
                    stop_event=self._stop_event,
                    log=self.log)
            res = await session.run()
            self.last_session_result = res
            self.log(f"  🏁 match ended: joined={res.joined} reason={res.end_reason} "
                     f"dur={res.duration_s:.0f}s rx={res.packets_received}")
            # A cycle only counts as a played match (rest-gap pacing, fleet
            # match counts) when the session result itself says played
            # (joined AND the server ended the match). There is NO
            # packet-count heuristic: the 2026-12-05 evening phone run
            # showed legs with rx 12–30 of pure handshake chatter (HELLO
            # ACK/echo + ping replies, no join burst) being counted as
            # played matches that never joined. A session that never
            # got in is a failed attempt, not a match.
            return bool(res.played)
        finally:
            gw = getattr(assignment, "gateway", None)
            if gw is not None:
                await gw.close()

    def _merged_mode_fields(self, assignment: MatchAssignment) -> dict:
        """Mode preset fields with 0300-carried overrides applied —
        shared by both framings' cmd-448 builders."""
        merged = dict(MODE_PRESETS[self.mode])
        # 0300-carried fields override the preset — except hot_update_url,
        # which the reference client also does not take from the 0300.
        for k in ("a0", "mode_id", "slot_byte", "room_x"):
            if k in assignment.extra448:
                merged[k] = assignment.extra448[k]
        if self.cfg.get("udp_mode_id") is not None:
            merged["mode_id"] = int(self.cfg["udp_mode_id"])
        return merged

    def _resolve_mode_id(self, assignment: MatchAssignment) -> int:
        merged = self._merged_mode_fields(assignment)
        if merged.get("mode_id") is None:
            raise ValueError(
                f"mode {self.mode!r} has no captured cmd-448 preset and "
                "the 0300 assignment carried no mode_id (extra448 field "
                "7) — refusing to guess one")
        return int(merged["mode_id"])

    def _jx_startup_params(self, assignment: MatchAssignment) -> up.JxAuth448Params:
        """cmd-448 inputs for the JXE framing. mode_id resolves exactly
        as the mask framing's (preset -> 0300 -> config). block_val's
        0300 source field is unidentified (diff doc), so it comes from
        extra448["block"] when a future parser supplies it, else the
        match id — the value the mask framing repeats in the same slot
        region. access_token is optional in this packet and is taken
        from the login dict when the login stack provides one."""
        return up.JxAuth448Params(
            block_val=int(assignment.extra448.get("block", assignment.match_id)),
            mode_id=self._resolve_mode_id(assignment),
            map_id=int(self.cfg.get("udp_map_id", 1)),
            region=self.region,
            client_version=str(self.cfg.get("udp_client_version", "1.132.1")),
            device_id=str(self.cfg.get("udp_device_id", "2019121229")),
            server_ip=assignment.host,
            access_token=str(self.login.get("access_token") or ""))

    def _auth_params(self, assignment: MatchAssignment) -> up.Auth448Params:
        merged = self._merged_mode_fields(assignment)
        if merged.get("mode_id") is None:
            raise ValueError(
                f"mode {self.mode!r} has no captured cmd-448 preset and "
                "the 0300 assignment carried no mode_id (extra448 field "
                "7) — refusing to guess one")
        return up.Auth448Params(
            mode_id=int(merged["mode_id"]), a0=int(merged.get("a0", 0x1A)),
            a_p=int(merged.get("a_p", 2)), room_x=int(merged.get("room_x", 3)),
            a_last=merged.get("a_last"), pre=int(merged.get("pre", 0x09)),
            head_last=int(merged.get("head_last", 0)),
            slot_byte=int(merged.get("slot_byte", 0x05)),
            client_version=str(self.cfg.get("udp_client_version", "1.132.1")),
            device_id=str(self.cfg.get("udp_device_id", "2019121229")),
            device_hash=self._device_hash,
            device_fingerprint=self._fingerprint,
            client_ip=str(self.profile.get("ip") or "127.0.0.1"),
            hot_update_url=str(self.cfg.get("udp_hot_update_url", "")))

    # ── pacing (safety rule 2: jitter + enforced rest gaps) ──────────
    def _emit_progress(self):
        if self._on_progress:
            self._on_progress(self.stats)

    async def _sleep_interruptible(self, seconds: float):
        waited = 0.0
        while waited < seconds and not self._stop_requested:
            step = min(1.0, seconds - waited)
            await asyncio.sleep(step)
            waited += step

    async def _cycle_delay(self):
        base = float(self.cfg.get("cycle_delay", 2.0))
        delay = random.uniform(base, base * 3) if self.jitter else base
        await self._sleep_interruptible(delay)

    async def _rest_gap(self):
        lo = float(self.cfg.get("rest_gap_min_s", 45))
        hi = float(self.cfg.get("rest_gap_max_s", 150))
        gap = random.uniform(lo, hi) if self.jitter else lo
        self.stats.current_state = "resting"
        self.log(f"  😴 rest gap {gap:.0f}s (human pacing)")
        await self._sleep_interruptible(gap)
