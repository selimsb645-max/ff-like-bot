"""
Persistent presence session — the "[ONLINE] connected" layer the solo
engine never had (TEAM_PRESENCE_RESEARCH_2026-12-03.md §a step 1).

One PresenceSession per account: connect the functional gateway (the
GetLoginData online address), send our live-proven gateway auth (the
0x83 variant from matchmaking.Matchmaker._auth — do NOT "fix" it to
the seller captures' 0x71/0x72), then hold the connection open across
team formation, matchmaking AND the UDP match, with:

  * the genuine client's OWN keepalive pattern, as recorded by
    SB Capture from a real phone session (2026-12-03): ONE
    encrypted ping (matchmaking.build_ping_packet, region-correct
    opcode — 0e19 for BD, not the old hardcoded 0e14) shortly
    after connect, then a bare 2-byte [0x02][region] poke every
    ~8 s, the metronomic cadence the real client holds across
    minutes of lobby idle. This SUPERSEDES fix round 2, which
    removed the bare poke on the theory that it caused 0b00
    disconnects and flooded an encrypted ping every 1 s instead;
    the capture refutes that theory (the genuine client pokes
    continuously and stays online; the 0b00s are auth-admission
    refusals that precede any keepalive);
  * auth retried up to 3 times on FRESH TCP connections (~2 s apart)
    — gateway auth silence is intermittent (fix round 2);
  * timestamped logging of the first frames in and out, so the next
    live run shows precisely what precedes any disconnect;
  * frame diagnostics (fix round 3): the first ~10 post-auth frames
    are logged with a hex dump of their head and, when the body
    AES-decrypts under the session key/iv, the decrypted head — to
    settle whether repeated frames like live round 2's
    "op=0e00 len=12472" pushes are genuine server frames or
    FrameReader misalignment. A warning is logged when one
    (opcode, length) signature repeats > 5 times consecutively.
    Diagnostics only — dispatch behaviour is unchanged;
  * an incoming-frame dispatcher: 05xx frames go to the invite handler
    (team_proto.parse_invite_notification + the on_invite callback),
    0300 frames are parsed into a MatchAssignment and delivered to the
    on_assignment callback, 0600 social frames and everything else are
    logged.

Presence is a state of THIS held connection, not of the HTTP login —
that is the whole point of the layer. The caller owns the session and
closes it (`await session.close()`) when the match is done.

Login is NOT done here: the caller passes the recipe-login dict
(run_level's shape: jwt / key / iv / account_id / ts / uid).
"""

import asyncio
import inspect
import logging
import time
from typing import Optional

from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad

from . import team_proto
from .matchmaking import (ASSIGNMENT_OPCODE, DISCONNECT_OPCODES,
                          FrameReader, _aes_encrypt, _open_gateway,
                          build_ping_packet, build_poke_packet,
                          parse_0300, region_byte)

logger = logging.getLogger("levelbot.team_session")


def _ts() -> str:
    """Wall-clock timestamp with milliseconds, for frame logs."""
    t = time.time()
    return (time.strftime("%H:%M:%S", time.localtime(t))
            + f".{int((t % 1) * 1000):03d}")


class PresenceSession:
    """One account's persistent gateway presence connection."""

    def __init__(self, login: dict, online_addr: str, *,
                 region: str = "BD",
                 hb_interval_s: float = 8.0,
                 auth_timeout_s: float = 3.0,
                 auth_retries: int = 3,
                 auth_retry_gap_s: float = 2.0,
                 proxy_url: str = "",
                 on_invite=None, on_assignment=None,
                 log=print):
        host, _, port = online_addr.rpartition(":")
        self.host = host
        self.port = int(port)
        self.online_addr = online_addr
        self.jwt = login["jwt"]
        self.key = login["key"]
        self.iv = login["iv"]
        self.account_id = int(login["account_id"])
        self.uid = login.get("uid")
        self.kts = int(login.get("ts") or int(time.time()))
        self.region = region
        self.hb_interval_s = float(hb_interval_s)
        self.auth_timeout_s = float(auth_timeout_s)
        self.auth_retries = max(1, int(auth_retries))
        self.auth_retry_gap_s = float(auth_retry_gap_s)
        self.proxy_url = proxy_url
        # callbacks: on_invite(session, InviteInfo),
        # on_assignment(session, MatchAssignment),
        # on_roster(session, TeamFrame) — sync or async.
        # Plain attributes on purpose: the interleaved live runner
        # connects sessions before the coordinator exists and binds
        # the callbacks afterwards.
        self.on_invite = on_invite
        self.on_assignment = on_assignment
        self.on_roster = None
        self.log = log

        # ── registration oracle state (2026-12-03 ~20:35) ──
        # The ONLY trustworthy "joined" signal is a subtype-6 (full)
        # or subtype-8 (partial) 0500 roster broadcast listing the
        # member; subtype 1 is the post-create/connect state with
        # the recipient alone. team_roster mirrors the latest roster
        # view; own_record_raw keeps this account's profile record
        # (body f6 of its subtype-1 frame) for join reconstruction.
        self.team_roster = ()
        self.team_tokens = ()
        self.team_code = None
        self.own_record_raw = None
        self._roster_event = asyncio.Event()

        self.assignment = None
        self.connected = False
        self.closed = False
        self._assignment_event = asyncio.Event()
        self._reader = None
        self._writer = None
        self._frames: Optional[FrameReader] = None
        self._send_lock = asyncio.Lock()
        self._hb_stop = asyncio.Event()
        self._hb_task: Optional[asyncio.Task] = None
        self._dispatch_task: Optional[asyncio.Task] = None
        self._in_count = 0
        self._out_count = 0
        # frame diagnostics (fix round 3): post-auth frames routed so
        # far, and the consecutive-repeat streak of one (op, len)
        self._diag_count = 0
        self._last_frame_sig = None
        self._frame_streak = 0

    # ── frame logging (first frames, timestamped) ────────────────────
    def _log_out(self, kind: str, data: bytes):
        self._out_count += 1
        if self._out_count <= 6:
            self.log(f"  [{_ts()}] [presence {self.account_id}] "
                     f"-> {kind} ({len(data)} B, "
                     f"head={data[:4].hex()})")

    def _log_in(self, opcode: bytes, payload: bytes):
        self._in_count += 1
        if self._in_count <= 10:
            self.log(f"  [{_ts()}] [presence {self.account_id}] "
                     f"<- frame op={opcode.hex()} len={len(payload)}")

    # ── lifecycle ────────────────────────────────────────────────────
    async def connect(self) -> bool:
        """Connect + auth, retrying on fresh TCP connections (gateway
        auth silence is intermittent — fix round 2). Returns True when
        the gateway answered the auth with a non-disconnect frame; the
        answering frame is routed through the dispatcher like any
        other, never dropped. On success the heartbeat and dispatch
        tasks run until close()."""
        if self.connected:
            return True
        for attempt in range(1, self.auth_retries + 1):
            if await self._connect_once(attempt):
                return True
            if attempt < self.auth_retries:
                self.log(f"  [presence {self.account_id}] retrying "
                         f"auth in {self.auth_retry_gap_s:.0f}s "
                         f"(attempt {attempt + 1}/"
                         f"{self.auth_retries}, fresh connection)")
                await asyncio.sleep(self.auth_retry_gap_s)
        return False

    async def _connect_once(self, attempt: int) -> bool:
        try:
            self._reader, self._writer = await asyncio.wait_for(
                _open_gateway(self.host, self.port, self.proxy_url),
                timeout=25)
        except Exception as e:
            self.log(f"  [presence {self.account_id}] gateway connect "
                     f"failed (attempt {attempt}): {e}")
            return False
        self._frames = FrameReader(self._reader)
        # our proven auth packet — byte-identical to Matchmaker._auth
        auth_enc = _aes_encrypt(self.jwt.encode(), self.key, self.iv)
        auth_pkt = (
            bytes([0x83, region_byte(self.region)])
            + self.account_id.to_bytes(8, "big")
            + self.kts.to_bytes(4, "big")
            + b"\x00\x00\x00\x00"
            + len(auth_enc).to_bytes(4, "big")
            + auth_enc
        )
        try:
            self._writer.write(auth_pkt)
            await self._writer.drain()
            self._log_out("auth", auth_pkt)
            frame = await self._frames.next_frame(
                timeout=self.auth_timeout_s)
        except Exception as e:
            self.log(f"  [presence {self.account_id}] auth failed "
                     f"(attempt {attempt}): {e}")
            await self._close_transport()
            return False
        if frame is None:
            self.log(f"  [{_ts()}] [presence {self.account_id}] "
                     "gateway auth: no response "
                     f"(attempt {attempt})")
            await self._close_transport()
            return False
        if frame[0].hex() in DISCONNECT_OPCODES:
            # dead on arrival — the server's first answer is a
            # disconnect; treat like silence and retry fresh
            self.log(f"  [{_ts()}] [presence {self.account_id}] "
                     f"server disconnect frame ({frame[0].hex()}) "
                     f"as the auth reply (attempt {attempt})")
            await self._close_transport()
            return False
        self.connected = True
        self.closed = False
        self._hb_stop.clear()
        self._hb_task = asyncio.create_task(self._hb_loop())
        self._dispatch_task = asyncio.create_task(self._dispatch_loop())
        self.log(f"  [{_ts()}] [presence {self.account_id}] 🟢 ONLINE "
                 f"({self.online_addr})")
        # route the auth-ack frame too — it may already be an invite
        # or an assignment; never drop a frame
        self._log_in(*frame)
        await self._route_frame(*frame)
        return True

    async def close(self):
        """Idempotent: stop heartbeat + dispatcher, close the socket."""
        if self.closed:
            return
        self.closed = True
        self.connected = False
        self._hb_stop.set()
        for task in (self._hb_task, self._dispatch_task):
            if task is not None and task is not asyncio.current_task():
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass
        self._hb_task = None
        self._dispatch_task = None
        await self._close_transport()

    async def _close_transport(self):
        writer, self._writer = self._writer, None
        self._reader = None
        self._frames = None
        try:
            if writer is not None:
                writer.close()
                await writer.wait_closed()
        except Exception:
            pass

    # ── sending ──────────────────────────────────────────────────────
    async def _hb_loop(self):
        """The genuine client's keepalive pattern (SB Capture,
        2026-12-03): the encrypted ping (region-correct opcode)
        goes out once, immediately; after that the bare
        [0x02][region] poke repeats every hb_interval_s (~8 s)
        until stopped. Serialised against team-packet sends."""
        ping = build_ping_packet(self.key, self.iv, region=self.region)
        poke = build_poke_packet(self.region)
        first = True
        while not self._hb_stop.is_set():
            pkt = ping if first else poke
            kind = "heartbeat" if first else "keepalive"
            first = False
            try:
                async with self._send_lock:
                    if self._writer is None or self._writer.is_closing():
                        break
                    self._writer.write(pkt)
                    await self._writer.drain()
                self._log_out(kind, pkt)
            except asyncio.CancelledError:
                raise
            except Exception:
                break
            try:
                await asyncio.wait_for(self._hb_stop.wait(),
                                       timeout=self.hb_interval_s)
                break
            except asyncio.TimeoutError:
                pass

    async def send_packet(self, pkt: bytes):
        """Send one framed team packet (built by team_proto) on this
        connection. Serialised against the heartbeat and other
        senders."""
        async with self._send_lock:
            if self._writer is None or self._writer.is_closing():
                raise ConnectionError(
                    f"presence {self.account_id}: connection is closed")
            self._writer.write(pkt)
            await self._writer.drain()
        self._log_out("team", pkt)

    # ── receiving / dispatch ─────────────────────────────────────────
    async def _dispatch_loop(self):
        while not self.closed:
            try:
                frame = await self._frames.next_frame(timeout=2)
            except asyncio.CancelledError:
                raise
            except Exception:
                break
            if frame is None:
                if self._reader is None or self._reader.at_eof() or (
                        self._writer is not None
                        and self._writer.is_closing()):
                    break
                continue
            self._log_in(*frame)
            await self._route_frame(*frame)
        self.connected = False
        if not self.closed:
            self.log(f"  [{_ts()}] [presence {self.account_id}] "
                     "gateway connection lost")

    # ── frame diagnostics (fix round 3; observability only) ──────
    def _try_decrypt(self, payload: bytes):
        """The payload AES-CBC(session key/iv) PKCS7-decrypted, or
        None when it does not decrypt cleanly (most gateway frames
        are plaintext protobuf and won't)."""
        if not payload or len(payload) % AES.block_size:
            return None
        try:
            return unpad(
                AES.new(self.key, AES.MODE_CBC, self.iv)
                .decrypt(payload), AES.block_size)
        except Exception:
            return None

    def _diag_frame(self, opcode: bytes, payload: bytes):
        """Log diagnostics for one post-auth frame. Called for EVERY
        routed frame (the auth ack included); the detailed dump is
        limited to the first ~10, the repeat warning is not. Never
        raises and never affects dispatch."""
        try:
            self._diag_count += 1
            sig = (opcode.hex(), len(payload))
            if sig == self._last_frame_sig:
                self._frame_streak += 1
            else:
                self._last_frame_sig = sig
                self._frame_streak = 1
            if self._frame_streak == 6:
                self.log(
                    f"  [{_ts()}] [presence {self.account_id}] ⚠️ "
                    f"frame op={sig[0]} len={sig[1]} repeated "
                    f"{self._frame_streak}x consecutively — genuine "
                    "server pushes, or FrameReader misalignment?")
            if self._diag_count > 10:
                return
            line = (f"  [{_ts()}] [presence {self.account_id}] "
                    f"diag frame #{self._diag_count} op={sig[0]} "
                    f"len={sig[1]} head={payload[:16].hex()}")
            dec = self._try_decrypt(payload)
            if dec is not None:
                line += (f" | AES-dec ({len(dec)} B) "
                         f"head={dec[:16].hex()}")
            self.log(line)
        except Exception:
            pass

    async def _route_frame(self, opcode: bytes, payload: bytes):
        self._diag_frame(opcode, payload)
        hex_op = opcode.hex()
        if hex_op == ASSIGNMENT_OPCODE:
            await self._handle_assignment(payload)
        elif opcode[:1] == b"\x05":
            await self._handle_invite(payload)
        elif hex_op == "0600":
            self.log(f"  [presence {self.account_id}] social frame "
                     f"(0600, {len(payload)} B) — ignored")
        elif hex_op in DISCONNECT_OPCODES:
            self.log(f"  [{_ts()}] [presence {self.account_id}] "
                     f"server disconnect frame ({hex_op})")
            self.connected = False
        else:
            self.log(f"  [presence {self.account_id}] gateway frame "
                     f"op={hex_op} len={len(payload)}")

    async def _handle_assignment(self, payload: bytes):
        # the guild bot ignores stub 0300 frames (10 < len < 30) and
        # only treats >= 300-byte ones as assignments
        if len(payload) < 300:
            self.log(f"  [presence {self.account_id}] stub 0300 "
                     f"({len(payload)} B) — ignored")
            return
        m = parse_0300(payload, fallback_account_id=self.account_id)
        if not m:
            self.log(f"  [presence {self.account_id}] 0300 received "
                     "but parsing failed")
            return
        self.assignment = m
        self._assignment_event.set()
        self.log(f"  [presence {self.account_id}] 🎮 match assigned: "
                 f"server={m.server} match_id={m.match_id}")
        if self.on_assignment is not None:
            await self._invoke(self.on_assignment, self, m)

    async def _handle_invite(self, payload: bytes):
        # ORACLE first (2026-12-03 ~20:35): a recognisable 0500 team
        # frame is team STATE, never an invite — the guild heuristic
        # used to mis-parse the connect-time subtype-1 frame as an
        # invite (inviter = the record's timestamp field, group_id =
        # the account name's hex). Roster frames update the oracle
        # state and are logged with their full roster contents.
        tf = team_proto.parse_team_frame(payload)
        if tf is not None and (tf.is_roster or tf.subtype == 3):
            if tf.is_roster:
                self.team_roster = tf.roster
                if tf.own_record_raw is not None:
                    self.own_record_raw = tf.own_record_raw
                self._roster_event.set()
            if tf.tokens:
                self.team_tokens = tf.tokens
            if tf.team_code:
                self.team_code = tf.team_code
            self.log(f"  [presence {self.account_id}] team frame "
                     f"subtype={tf.subtype} roster={list(tf.roster)}"
                     f"{' tokens=' + str(len(tf.tokens)) if tf.tokens else ''}"
                     f"{' code=' + tf.team_code if tf.team_code else ''}")
            if self.on_roster is not None:
                await self._invoke(self.on_roster, self, tf)
            return
        info = team_proto.parse_invite_notification(
            payload, own_account_id=self.account_id, own_uid=self.uid)
        if info is None:
            self.log(f"  [presence {self.account_id}] 05xx frame "
                     f"({len(payload)} B) — no invite extracted")
            return
        self.log(f"  [presence {self.account_id}] 📨 invite: "
                 f"inviter={info.inviter} group={info.group_id[:16]}…")
        if self.on_invite is not None:
            await self._invoke(self.on_invite, self, info)

    async def wait_roster(self, timeout: float = None):
        """Wait until any roster-carrying 0500 frame has been seen;
        returns the latest roster tuple (possibly empty)."""
        try:
            await asyncio.wait_for(self._roster_event.wait(),
                                   timeout=timeout)
        except asyncio.TimeoutError:
            pass
        return self.team_roster

    async def _invoke(self, cb, *args):
        try:
            res = cb(*args)
            if inspect.isawaitable(res):
                await res
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.log(f"  [presence {self.account_id}] handler error: {e}")

    async def wait_assignment(self, timeout: float = None):
        """The MatchAssignment once the server pushes a 0300 to this
        connection, or None on timeout."""
        if self.assignment is not None:
            return self.assignment
        try:
            await asyncio.wait_for(self._assignment_event.wait(),
                                   timeout=timeout)
        except asyncio.TimeoutError:
            return None
        return self.assignment
