"""
Squad coordinator — 4 accounts, one team, one match
(TEAM_PRESENCE_RESEARCH_2026-12-03.md §a step 2 / §c.4).

In-process shared state exactly like both reference bots: a peer
registry of PresenceSessions, a leader (lowest uid — the JXE rule),
and the guild bot's formation flow:

  create (cmd 1) -> join cycle (re-join every not-yet-joined member
  every ~4 s, abort after ~120 s): members JOIN BY REFERENCE —
  cmd 4 with inviter = leader and the group reference = the team's
  f14 token from the leader's subtype-1 state (A/B-proven
  2026-12-03; the pre-fix "wire-echoed group_id" was the leader's
  name hex and never registered). The leader's invites (cmd 2)
  cycle alongside, and "joined" is counted ONLY from subtype-6/8
  roster broadcasts (the oracle) -> ready (cmd 15) -> start phase (fix
  round 4): EVERY online member sends cmd 9 on the same ~5 s loop
  until its own 0300 arrives — the guild bot has all members send
  the start packet, and live round (clean shot 2, 2026-12-03
  ~08:02) showed the leader's start alone earns only the LEADER a
  0300 — -> the server pushes a 0300 to EACH member's own gateway
  connection -> each member plays its UDP match (in the
  coordinator's entry dialect — JxeMatchSession by default, the
  genuine-dialect GenuineMatchSession when entry_dialect says so)
  while its presence session (and therefore the gateway TCP) stays
  open.

There is no team StartMatch packet: the start is the tiny cmd-9
envelope and the group context is server-side state on the leader's
connection (research §b). The UDP startup packets are the solo ones —
team context never leaves the gateway TCP connection.

Inputs are recipe-login dicts (run_level's shape) that additionally
carry "online_addr" (the GetLoginData functional gateway "ip:port").
Version fields in the team packets follow the login pin
(team_proto.login_version_pin — guestgen2's remote_version).

PARTIAL TEAMS (fix round 3, 2026-12-03): a cycle no longer requires
all 4 members online. If at least 2 come online, the cycle proceeds
with the ONLINE subset — the leader is re-elected as the lowest uid
among the online members, formation / invite / ready / start run
over the subset, and offline members are marked `skipped` in
member_state and simply get no assignment. The cycle aborts only
when fewer than 2 members come online. (Live round 2: one member
held ONLINE fine while another was refused at auth; aborting the
whole cycle threw the working member away.)
"""

import asyncio
import time
from typing import Optional

from . import team_proto, udp_proto as up
from .match_session import (MODE_PRESETS, GenuineMatchSession,
                            JxeMatchSession, SessionResult,
                            device_identity)
from .team_session import PresenceSession

_GENUINE_KW = ("ping_interval_s", "idle_timeout_s", "hello_window_s",
               "joined_wait_s", "refused_window_s", "auth_resend_s",
               "max_duration_s",
               "pre_pair_delay_s", "pair_gap_s", "ping_pair_gap_s",
               "pair_resend_offsets_s", "move_interval_s",
               "endpoint_factory", "auth448_style", "jxe_params",
               "genuine_params")

# session_kwargs a JXE-dialect leg accepts (JxeMatchSession's own
# timing knobs; the dialect has no challenge/pair machinery, so the
# genuine-only names never reach it)
_JXE_KW = ("ping_interval_s", "fire_interval_s", "idle_timeout_s",
           "max_duration_s", "hello_gap_s", "auth_gap_s",
           "endpoint_factory", "stop_event")


def _pick(kwargs: dict, names) -> dict:
    return {k: v for k, v in kwargs.items() if k in names}


class SquadCoordinator:
    """Coordinates one 4-account squad through one match cycle.

    The cycle runs over the members that actually come online
    (partial team, fix round 3): with >= 2 online the online subset
    plays; offline members are flagged `skipped` in member_state.

    Match legs run in one of two entry dialects (entry_dialect):
    "genuine" — the capture-audited mask-framing entry — or "jxe"
    — the sv_frame/TEA dialect entry (JxeMatchSession). This
    coordinator's historical default is "jxe" (every live cycle so
    far ran it, run_squad_live included); a caller driving repeated
    cycles alternates dialects across cycles with
    all_legs_failed_to_join(), exactly as the phone tool's
    GloryRunner does (genuine first there, flip on an all-failed
    round).
    """

    def __init__(self, members, *, region: str = "BD", log=print,
                 version: Optional[str] = None,
                 create_wait_s: float = 0.5,
                 invite_cycle_wait_s: float = 2.0,
                 invite_max_time_s: float = 20.0,
                 team_fresh_interval_s: float = 3.0,
                 ready_wait_s: float = 0.3,
                 start_interval_s: float = 2.0,
                 start_timeout_s: float = 10.0,
                 start_hold_s: float = 50.0,
                 session_kwargs: Optional[dict] = None,
                 entry_dialect: str = "jxe",
                 device_profiles: Optional[dict] = None,
                 previous_team_token: Optional[str] = None,
                 presessions: Optional[dict] = None):
        if len(members) != 4:
            raise ValueError(
                f"a squad is exactly 4 accounts, got {len(members)}")
        self.members = list(members)
        self.region = region
        self.log = log
        self.version = version or team_proto.login_version_pin()
        self.create_wait_s = float(create_wait_s)
        self.invite_cycle_wait_s = float(invite_cycle_wait_s)
        self.invite_max_time_s = float(invite_max_time_s)
        self.team_fresh_interval_s = float(team_fresh_interval_s)
        self.ready_wait_s = float(ready_wait_s)
        self.start_interval_s = float(start_interval_s)
        self.start_timeout_s = float(start_timeout_s)
        # total start-phase budget across windows in the SAME team
        # (queue hold, 2026-12-05 — see _ready_and_start)
        self.start_hold_s = float(start_hold_s)
        self.session_kwargs = dict(session_kwargs or {})
        # the UDP entry dialect for this cycle's match legs (see
        # the class docstring): "jxe" keeps this coordinator's
        # historical behaviour; "genuine" runs the capture-audited
        # mask-framing entry instead
        self.entry_dialect = str(entry_dialect or "jxe").lower()
        if self.entry_dialect not in ("genuine", "jxe"):
            raise ValueError(
                f"unknown entry_dialect {entry_dialect!r}")
        # account_id -> {"device_id", "model"} for the genuine
        # dialect's cmd-448 device identity derivation (the
        # account's own stable login profile); empty = the shared
        # default profile, as in the phone coordinator
        self.device_profiles = dict(device_profiles or {})
        # the team token the PREVIOUS round played in (carried
        # across coordinators by the caller): a create returning it
        # again means the zombie team survived — see _form_team
        self.previous_team_token = previous_team_token
        self.team_token = None
        self._zombie_retried = False
        # account_id -> PresenceSession already connected by the
        # caller (the interleaved live runner: login -> connect per
        # account, the reference bots' per-bot interleave). Callbacks
        # are (re)bound to this coordinator in _open_sessions.
        self.presessions = dict(presessions or {})

        # leader = lowest uid (the JXE election rule)
        self.leader = min(self.members,
                          key=lambda m: int(str(m["uid"])))
        self.leader_account_id = int(self.leader["account_id"])
        # The leader is in its own team once its create packet has
        # actually been sent on a live connection — tracked apart from
        # `accepted`, which means one thing only (fix round 2): this
        # member received an invite and sent an accept while online.
        # (Round 1 initialised the leader's `accepted` to True, so the
        # result block claimed an accept for a member that in the
        # first live run never even came online.)
        self._leader_in_team = False

        self.sessions = {}          # account_id -> PresenceSession
        self.session_results = {}   # account_id -> SessionResult
        # Members sent join-by-reference in the FINAL formation
        # attempt who never appeared on a roster (set at the
        # formation abort; empty on success or when no join was
        # sent). Mirrors the phone coordinator — the caller's
        # lockout escalation reads this (2026-12-05).
        self.formation_unlisted = set()
        self.member_state = {}      # account_id -> progress flags
        for m in self.members:
            aid = int(m["account_id"])
            self.member_state[aid] = {
                "uid": str(m["uid"]),
                "online": False,
                "skipped": False,
                "invited": False,
                "invite_received": False,
                "accepted": False,
                # ORACLE (2026-12-03 ~20:35): `joined` is set ONLY by
                # a subtype-6/8 roster broadcast listing this member
                # (see _member_on_roster). `accepted` merely records
                # that our accept packet was sent — every bot accept
                # before this oracle existed was silently ignored by
                # the server while the old _joined_count claimed a
                # full team.
                "joined": False,
                "assignment": None,
                "session_result": None,
            }
        # The active subset (fix round 3): the members that actually
        # came online, decided in _open_sessions. Until then it is
        # the full squad; formation/invite/ready/start and the
        # assignment target all run over the subset only.
        self.active_members = list(self.members)
        self._active_ids = {int(m["account_id"]) for m in self.members}
        self._target_count = 4
        self._all_assigned = asyncio.Event()
        self._fresh_stop = asyncio.Event()

    # ── shared-state notes (called from session callbacks) ───────────
    def _note_assignment(self, session, assignment):
        aid = session.account_id
        self.member_state[aid]["assignment"] = assignment
        got = sum(1 for s in self.member_state.values()
                  if s["assignment"] is not None)
        ex = assignment.extra448 or {}
        self.log(f"  [squad] 🎮 0300 for {aid} "
                 f"({got}/{self._target_count}): "
                 f"match_id={assignment.match_id} "
                 f"server={assignment.server} "
                 f"game_mode={ex.get('game_mode', ex.get('mode_id'))} "
                 f"map_id={ex.get('map_id', ex.get('a0'))} "
                 f"match_mode={ex.get('match_mode', ex.get('slot_byte'))} "
                 f"sleep_ms={ex.get('sleep_ms')} "
                 f"token_len={len(assignment.token or '')}")
        if got >= self._target_count:
            self._all_assigned.set()

    def _member_on_roster(self, session, tf):
        """The registration oracle (2026-12-03 ~20:35): a subtype-6
        (full) or subtype-8 (partial) roster broadcast listing a
        member is the ONLY trustworthy proof that member is in the
        team server-side. Any session's broadcast counts — the
        server sends subtype 6 to ALL members. Also handles
        subtype 3 (team-info about the leader's team): for a member
        it doubles as the invite vehicle in the genuine flow, so it
        is routed into the accept path with the REAL team token
        (body f8) preferred over the heuristic's group string."""
        if tf.subtype in (6, 8):
            for aid in tf.roster:
                st = self.member_state.get(int(aid))
                if st is not None and not st["joined"]:
                    st["joined"] = True
                    self.log(f"  [squad] ✅ {aid} JOINED "
                             f"(subtype-{tf.subtype} roster on "
                             f"{session.account_id}'s connection)")
            return
        if tf.subtype == 1 and session.account_id == self.leader_account_id \
                and self.leader_account_id in tf.roster:
            # the leader's post-create state listing itself — the
            # oracle-grade form of _leader_in_team
            self._leader_in_team = True
            return
        if tf.subtype == 3 and session.account_id != self.leader_account_id:
            st = self.member_state.get(session.account_id)
            if st is None or st["joined"] or st["accepted"]:
                return
            info = team_proto.parse_invite_notification(
                tf.raw, own_account_id=session.account_id,
                own_uid=session.uid)
            group = tf.tokens[0] if tf.tokens else None
            inviter = None
            if info is not None:
                inviter = info.inviter
                group = group or info.group_id
            if inviter is None:
                inviter = self.leader_account_id
            if group:
                asyncio.ensure_future(self._accept_invite(
                    session, inviter, group))

    async def _accept_invite(self, session, inviter, group_id):
        """Send the accept (cmd 4) for one invite — shared by the
        heuristic-invite path and the subtype-3 path."""
        aid = session.account_id
        st = self.member_state[aid]
        st["invite_received"] = True
        if not session.connected:
            self.log(f"  [squad] {aid} invite seen but the session "
                     "is not online — not accepting")
            return
        login = self._login_of(aid)
        pkt = team_proto.build_accept(inviter, group_id,
                                      login["key"], login["iv"],
                                      self.version, region=self.region)
        for attempt in range(3):
            if not session.connected:
                self.log(f"  [squad] {aid} went offline before the "
                         "accept could be sent")
                return
            try:
                await session.send_packet(pkt)
            except Exception as e:
                self.log(f"  [squad] accept err #{attempt + 1} "
                         f"for {aid}: {e}")
                await asyncio.sleep(0.8)
                continue
            if not session.connected:
                self.log(f"  [squad] {aid} dropped during the accept "
                         "send — not counting it")
                return
            st["accepted"] = True
            self.log(f"  [squad] 📤 {aid} accept sent "
                     f"(inviter {inviter}, attempt {attempt + 1}) "
                     "— joined only when a roster broadcast "
                     "confirms it")
            return

    async def _member_on_invite(self, session, info):
        """A member's heuristic-invite handler: the notification was
        received and parsed by the session; send the accept. Whether
        the member actually JOINED is decided by the roster oracle
        (_member_on_roster), never by this send."""
        aid = session.account_id
        if aid == self.leader_account_id:
            self.log(f"  [squad] leader {aid} got an invite frame — "
                     "ignoring (leaders don't accept)")
            return
        if self.member_state[aid]["joined"]:
            return
        await self._accept_invite(session, info.inviter, info.group_id)

    def _login_of(self, account_id: int) -> dict:
        for m in self.members:
            if int(m["account_id"]) == account_id:
                return m
        raise KeyError(account_id)

    def _joined_count(self) -> int:
        """Members actually in the team, per the ORACLE: the leader
        counts via _leader_in_team (its create produced a subtype-1
        state listing it); every other member counts ONLY via
        `joined` — a subtype-6/8 roster broadcast listing them.
        `accepted` (our accept was sent) does NOT count: the server
        ignored every such accept in the pre-oracle runs."""
        n = 0
        for aid, s in self.member_state.items():
            if aid == self.leader_account_id:
                n += 1 if self._leader_in_team else 0
            elif s["joined"]:
                n += 1
        return n

    # ── the cycle ────────────────────────────────────────────────────
    async def run(self) -> dict:
        """One full cycle. Returns {account_id: MatchAssignment|None}
        for all 4 members; per-member UDP results land in
        self.session_results / member_state. The cycle runs over the
        online subset (fix round 3): offline members map to None and
        are flagged `skipped`; the cycle aborts outright only when
        fewer than 2 members come online."""
        try:
            if not await self._open_sessions():
                return self._assignments()
            if not await self._form_team():
                # dissolve a partial team so the next round cannot
                # inherit it (round hygiene, 2026-12-04)
                if self._leader_in_team:
                    await self._cleanup_team()
                return self._assignments()
            await self._ready_and_start()
            await self._play_matches()
            # ROUND HYGIENE (2026-12-04): a round in which no
            # member joined a match leaves dead team + matchmaking
            # state server-side (zombie team — the next create
            # returns the SAME token and a member can stay locked
            # out). Leave before the sessions close.
            if not self._any_match_joined():
                await self._cleanup_team()
            return self._assignments()
        finally:
            await self._close_sessions()

    def _any_match_joined(self) -> bool:
        return any(res is not None and res.joined
                   for res in self.session_results.values())

    def all_legs_failed_to_join(self) -> bool:
        """The entry-dialect verdict for this cycle: at least one
        match leg actually ran AND not one of them joined — the
        signal a multi-cycle caller alternates the entry dialect
        on (mirrors the phone coordinator). A cycle with no legs
        at all (formation/start failure) is NOT an entry verdict
        and never flips the dialect."""
        if not self.session_results:
            return False
        return not self._any_match_joined()

    async def _cleanup_team(self):
        """Leave the team on every active member's session
        (cmd 7, build_leave), the leader LAST (the leader's leave
        dissolves what is left), and clear the sessions' cached
        team tokens — the next create must earn a NEW token.
        Best-effort: failures are logged, never raised."""
        self.log("  [squad] 🧹 round failed — leaving the team "
                 "(cmd 7) so the next round starts clean")
        order = [aid for aid in self.sessions
                 if aid in self._active_ids]
        order.sort(key=lambda aid: aid == self.leader_account_id)
        for aid in order:
            sess = self.sessions.get(aid)
            if sess is None:
                continue
            sess.team_tokens = ()
            if not sess.connected:
                continue
            login = self._login_of(aid)
            try:
                await sess.send_packet(team_proto.build_leave(
                    aid, login["key"], login["iv"]))
                self.log(f"  [squad] 🚪 {aid} left the team (cmd 7)")
            except Exception as e:
                self.log(f"  [squad] leave err for {aid}: {e}")
        await asyncio.sleep(0.3)

    def _assignments(self) -> dict:
        return {aid: st["assignment"]
                for aid, st in self.member_state.items()}

    async def _open_sessions(self) -> bool:
        to_connect = []
        for m in self.members:
            aid = int(m["account_id"])
            sess = self.presessions.get(aid)
            if sess is None:
                sess = PresenceSession(
                    m, m["online_addr"], region=self.region, log=self.log)
                to_connect.append(sess)
            # (re)bind the coordinator callbacks — presessions were
            # connected before this coordinator existed
            sess.on_invite = self._member_on_invite
            sess.on_assignment = self._note_assignment
            sess.on_roster = self._member_on_roster
            self.sessions[aid] = sess
        connect_ok = {}
        if to_connect:
            results = await asyncio.gather(
                *(s.connect() for s in to_connect),
                return_exceptions=True)
            for sess, res in zip(to_connect, results):
                connect_ok[sess.account_id] = res is True
        for aid, sess in self.sessions.items():
            # presessions: the caller's connect() result stands;
            # sessions opened here: connect() must have succeeded AND
            # the connection must still be up
            good = connect_ok.get(aid, True) and bool(sess.connected)
            self.member_state[aid]["online"] = good
            if not good:
                self.log(f"  [squad] ❌ {aid} did not come online")
        # Partial team (fix round 3): proceed with whoever IS online
        # — abort only when fewer than 2 members made it. Offline
        # members are skipped: flagged in member_state, excluded from
        # formation/invite/ready/start, and get no assignment.
        online = [m for m in self.members
                  if self.member_state[int(m["account_id"])]["online"]]
        if len(online) < 2:
            self.log(f"  [squad] only {len(online)}/4 online — "
                     "aborting cycle (need at least 2)")
            return False
        self.active_members = online
        self._active_ids = {int(m["account_id"]) for m in online}
        self._target_count = len(online)
        for aid, st in self.member_state.items():
            if aid not in self._active_ids:
                st["skipped"] = True
                self.log(f"  [squad] ⏭️ {aid} offline — skipped "
                         "this cycle")
        # the leader is the lowest uid among the ONLINE subset; if
        # the construction-time leader is offline, re-elect
        new_leader = min(online, key=lambda m: int(str(m["uid"])))
        if int(new_leader["account_id"]) != self.leader_account_id:
            self.log(f"  [squad] leader {self.leader_account_id} is "
                     "offline — re-electing among the online subset")
            self.leader = new_leader
            self.leader_account_id = int(new_leader["account_id"])
            self._leader_in_team = False
        self.log(f"  [squad] 👑 leader is {self.leader_account_id} "
                 f"(uid {self.leader['uid']}); "
                 f"{len(online)}/4 online")
        return True

    async def _form_team(self) -> bool:
        """Formation, with the zombie-team guard (2026-12-04): if
        formation FAILS inside the PREVIOUS round's team (same
        token — the round-end leave never dissolved it and a
        member stayed locked out, the phone run's even rounds),
        leave once more and re-form ONCE from a fresh create. A
        repeated token with a COMPLETING roster is a healthy
        persistent team, not a zombie, and is left alone."""
        ok = await self._form_team_once()
        if ok or self._zombie_retried:
            return ok
        if not (self.team_token and self.previous_team_token
                and self.team_token == self.previous_team_token):
            return ok
        self._zombie_retried = True
        self.log("  [squad] ⚠️ formation failed inside the "
                 "PREVIOUS round's team (zombie) — leaving and "
                 "re-forming once")
        await self._cleanup_team()
        self._leader_in_team = False
        for aid, st in self.member_state.items():
            if aid != self.leader_account_id and st["joined"]:
                st["joined"] = False
                st["accepted"] = False
        return await self._form_team_once()

    async def _form_team_once(self) -> bool:
        leader_sess = self.sessions[self.leader_account_id]
        login = self.leader
        self.formation_unlisted = set()
        self.log("  [squad] 👑 leader creating team (cmd 1)…")
        try:
            await leader_sess.send_packet(team_proto.build_create_team(
                login["key"], login["iv"], self.version,
                region=self.region))
        except Exception as e:
            self.log(f"  [squad] ❌ leader create failed: {e}")
            return False
        # the leader is in its own team from the create going out on
        # its live connection (guild parity) — a wire fact, tracked
        # apart from `accepted`
        self._leader_in_team = True
        await asyncio.sleep(self.create_wait_s)

        # JOIN-BY-REFERENCE (A/B-proven 2026-12-03, two PASSes): a
        # member joins by sending cmd 4 referencing the leader as
        # inviter and the team's f14 TOKEN (read off the leader's
        # own subtype-1 state) as the group reference. No invite
        # notification is needed — stranger members never receive
        # one — and the pre-fix flow's echoed "group_id" (the
        # leader's NAME HEX, mis-extracted by the guild heuristic)
        # was silently ignored by the server every time. The
        # leader's gateway invites keep cycling (they surface the
        # team in genuine clients), and a delivered notification
        # still triggers _member_on_invite as a secondary path.
        token = await self._wait_team_token(leader_sess)
        self.team_token = token
        if token:
            self.log(f"  [squad] 🔑 team token from the leader's "
                     f"state: {token[:24]}…")
        else:
            self.log("  [squad] ⚠️ no team token on the leader's "
                     "state — falling back to notification-only "
                     "joins")

        fresh_task = asyncio.create_task(self._team_fresh_loop())
        try:
            t0 = time.time()
            cycle = 0
            while time.time() - t0 < self.invite_max_time_s:
                if self._joined_count() >= self._target_count:
                    break
                cycle += 1
                for m in self.members:
                    aid = int(m["account_id"])
                    if aid == self.leader_account_id:
                        continue
                    if aid not in self._active_ids:
                        continue    # offline — skipped this cycle
                    if self.member_state[aid]["joined"]:
                        continue    # roster-confirmed — done
                    if token:
                        await self._join_by_reference(aid, token)
                    try:
                        await leader_sess.send_packet(
                            team_proto.build_invite(
                                aid, login["key"], login["iv"],
                                region=self.region))
                    except Exception as e:
                        # not sent -> `invited` stays False (wire
                        # facts only); the cycle retries next round
                        self.log(f"  [squad] invite send err for "
                                 f"{aid}: {e}")
                        continue
                    self.member_state[aid]["invited"] = True
                    self.log(f"  [squad] 📨 invite {aid} "
                             f"(cycle #{cycle})")
                    await asyncio.sleep(0.5)
                await self._wait_formation_cycle()
        finally:
            self._fresh_stop.set()
            fresh_task.cancel()
            try:
                await fresh_task
            except BaseException:
                pass
        joined = self._joined_count()
        if joined < self._target_count:
            sent = sum(1 for s in self.member_state.values()
                       if s["accepted"])
            self.formation_unlisted = {
                aid for aid, st in self.member_state.items()
                if aid in self._active_ids
                and aid != self.leader_account_id
                and st["accepted"] and not st["joined"]}
            self.log(f"  [squad] ❌ only {joined}/"
                     f"{self._target_count} roster-confirmed after "
                     f"{self.invite_max_time_s:.0f}s "
                     f"({sent} accept(s) sent, never roster-listed) "
                     "— abort, retry next cycle")
            return False
        self.log(f"  [squad] 🎉 full team ({joined}/"
                 f"{self._target_count}"
                 f"{'' if self._target_count == 4 else ' online'})")
        return True

    async def _wait_formation_cycle(self):
        """The inter-cycle formation wait, sliced at 0.25 s: the
        roster oracle completes ~300 ms after a join-by-reference
        lands, and the moment the team is full formation proceeds
        — it does not sit out the rest of the cycle the way the
        pre-fix fixed sleep did (up to 4 s of dead time on every
        successful formation). Timing defaults were cut 2026-12-04
        to measured latencies (cycle-speed fix): token ~0.4 s after
        the create, roster ~300 ms after a join, 4/4 assignments
        within ~3 s; the 20 s / 10 s caps only fail a stuck round
        fast so it can re-form."""
        end = time.time() + self.invite_cycle_wait_s
        while time.time() < end:
            if self._joined_count() >= self._target_count:
                return
            await asyncio.sleep(0.25)

    async def _wait_team_token(self, leader_sess, timeout_s=6.0):
        """The team's f14 token from the leader's subtype-1 state
        (team_session stores it as team_tokens). Polls briefly —
        the state frame lands ~0.4 s after the create."""
        t0 = time.time()
        while time.time() - t0 < timeout_s:
            if leader_sess.team_tokens:
                return leader_sess.team_tokens[0]
            await asyncio.sleep(0.25)
        return leader_sess.team_tokens[0] if leader_sess.team_tokens \
            else None

    async def _join_by_reference(self, aid, token):
        """One join-by-reference send (cmd 4) from the member's own
        session: inviter = the leader, group reference = the team
        token. Marks `accepted` (the send happened); `joined` is
        the roster oracle's call, made in _member_on_roster."""
        st = self.member_state[aid]
        sess = self.sessions.get(aid)
        if sess is None or not sess.connected:
            return
        login = self._login_of(aid)
        pkt = team_proto.build_accept(
            self.leader_account_id, token, login["key"], login["iv"],
            self.version, region=self.region)
        try:
            await sess.send_packet(pkt)
        except Exception as e:
            self.log(f"  [squad] join-by-reference err for {aid}: {e}")
            return
        st["accepted"] = True
        self.log(f"  [squad] 📤 {aid} join-by-reference sent "
                 "(cmd 4, team token) — roster will confirm")

    async def _team_fresh_loop(self):
        """Leader's cmd-72 get-team heartbeat during the invite phase
        (guild TEAM_HEARTBEAT_INTERVAL = 3 s)."""
        leader_sess = self.sessions[self.leader_account_id]
        pkt = team_proto.build_team_fresh(
            self.leader_account_id, self.leader["key"],
            self.leader["iv"])
        while not self._fresh_stop.is_set():
            try:
                await leader_sess.send_packet(pkt)
            except Exception:
                return
            try:
                await asyncio.wait_for(self._fresh_stop.wait(),
                                       timeout=self.team_fresh_interval_s)
            except asyncio.TimeoutError:
                pass

    async def _ready_and_start(self):
        # ready (cmd 15) from every ONLINE member, leader included
        # (offline members are skipped — fix round 3)
        for aid, sess in self.sessions.items():
            if aid not in self._active_ids:
                continue
            login = self._login_of(aid)
            try:
                await sess.send_packet(team_proto.build_ready(
                    aid, login["key"], login["iv"]))
            except Exception as e:
                self.log(f"  [squad] ready err for {aid}: {e}")
        await asyncio.sleep(self.ready_wait_s)
        # start phase (cmd 9, ~5 s loop) — fix round 4: EVERY online
        # member sends build_start, not just the leader. The guild
        # bot has all members send the start packet; live round
        # (clean shot 2, 2026-12-03 ~08:02) proved the gap matters:
        # a 2-member team formed, the leader's start earned the
        # leader a real 0300, and the member — which never sent a
        # start — received NO 0300 in the whole start window. Each
        # member loops until its OWN 0300 lands or the window
        # closes; the leader keeps its existing behaviour (it loops
        # until every member is assigned or the window closes).
        self.log("  [squad] 🚀 start phase (cmd 9) — every online "
                 "member starting…")
        tasks = [asyncio.create_task(self._member_start_loop(aid))
                 for aid in self.sessions
                 if aid in self._active_ids]
        t0 = time.monotonic()
        try:
            while True:
                try:
                    await asyncio.wait_for(
                        self._all_assigned.wait(),
                        timeout=self.start_timeout_s)
                    break
                except asyncio.TimeoutError:
                    got = sum(1 for s in self.member_state.values()
                              if s["assignment"] is not None)
                    held = time.monotonic() - t0
                    if got > 0 or held >= self.start_hold_s:
                        self.log(
                            f"  [squad] start window closed with "
                            f"{got}/{self._target_count} assignments "
                            f"after {held:.0f}s in the start phase")
                        break
                    # QUEUE HOLD (2026-12-05, mirrored from the
                    # phone tool): a zero-assignment window used to
                    # end the round — team left, server-side queue
                    # died with it, next round re-queued from zero
                    # (2026-12-05 phone run: 51/51 rounds, 0
                    # assignments). The start loops keep running in
                    # the SAME team until an assignment lands or the
                    # hold budget (start_hold_s) is spent.
                    self.log(
                        f"  [squad] ⏳ no assignment after "
                        f"{held:.0f}s — holding the matchmaking "
                        f"queue in the same team (budget "
                        f"{self.start_hold_s:.0f}s, no teardown)")
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _member_start_loop(self, aid):
        """One member's cmd-9 start loop (fix round 4): send
        build_start on the shared ~5 s cadence until this member's
        own 0300 arrives (members stop there; the leader keeps
        sending until all are assigned), the whole team is assigned,
        or the coordinator cancels the loop at the window's end."""
        sess = self.sessions[aid]
        login = self._login_of(aid)
        pkt = team_proto.build_start(aid, login["key"], login["iv"],
                                     region=self.region)
        st = self.member_state[aid]
        who = "leader" if aid == self.leader_account_id else "member"
        self.log(f"  [squad] 🚀 {who} {aid} start loop (cmd 9)…")
        while not self._all_assigned.is_set():
            if (aid != self.leader_account_id
                    and st["assignment"] is not None):
                return
            try:
                await sess.send_packet(pkt)
            except Exception as e:
                self.log(f"  [squad] start err for {aid}: {e}")
                return
            try:
                await asyncio.wait_for(self._all_assigned.wait(),
                                       timeout=self.start_interval_s)
            except asyncio.TimeoutError:
                pass

    # ── match play ───────────────────────────────────────────────────
    def _genuine_params(self, aid: int, login: dict, assignment):
        """cmd-448 params for the genuine (mask-framing) session:
        mode fields from the BR preset with 0300-carried overrides
        (the _merged_mode_fields rule), device identity derived
        from the account's OWN stable login profile. Mirrors the
        phone coordinator's construction."""
        merged = dict(MODE_PRESETS["br"])
        for k in ("a0", "mode_id", "slot_byte", "room_x"):
            if k in assignment.extra448:
                merged[k] = assignment.extra448[k]
        overridden = [k for k in ("a0", "mode_id", "slot_byte",
                                  "room_x")
                      if k in assignment.extra448]
        self.log(f"  [squad] 448 fields for {aid}: "
                 f"mode_id={merged.get('mode_id')} "
                 f"a0={merged.get('a0')} "
                 f"slot={merged.get('slot_byte')} "
                 "(source: BR preset"
                 + (f" + 0300 override {overridden}"
                    if overridden else "")
                 + ")")
        profile = self.device_profiles.get(aid) or {
            "device_id": "2019121229", "model": ""}
        device_hash, fingerprint = device_identity(
            login.get("uid") or aid, profile)
        return up.Auth448Params(
            mode_id=int(merged.get("mode_id", 1)),
            a0=int(merged.get("a0", 0x1A)),
            a_p=int(merged.get("a_p", 2)),
            room_x=int(merged.get("room_x", 3)),
            a_last=merged.get("a_last"),
            pre=int(merged.get("pre", 0x09)),
            head_last=int(merged.get("head_last", 0)),
            slot_byte=int(merged.get("slot_byte", 0x05)),
            client_version=self.version,
            device_id="2019121229",
            device_hash=device_hash,
            device_fingerprint=fingerprint,
            client_ip=str(login.get("ip") or "127.0.0.1"),
            hot_update_url="",
            login_ticks=(up.login_ticks_at(int(login["ts"]))
                         if login.get("ts") else None))

    def _genuine448_params(self, aid: int, login: dict, assignment):
        """cmd-448 params for the GENUINE layout (captures 4–7):
        mode byte = the 0300's game_mode, block's first byte its
        map_id, the csoversea ending byte its match_mode, server
        IP = the assignment's host, device hash = the account's
        OWN stable identity, ticks = the LOGIN moment's .NET ticks
        when the login carries its time seal. Mirrors the phone
        coordinator's construction."""
        ex = assignment.extra448 or {}
        mode = ex.get("game_mode", ex.get(
            "mode_id", MODE_PRESETS["br"].get("mode_id", 1)))
        profile = self.device_profiles.get(aid) or {
            "device_id": "2019121229", "model": ""}
        device_hash, _fp = device_identity(
            login.get("uid") or aid, profile)
        return up.GenuineAuth448Params(
            mode_id=int(mode),
            map_id=int(ex.get("map_id", 1)),
            match_mode=int(ex.get("match_mode",
                                  ex.get("slot_byte", 1))),
            region=self.region,
            block_x=int(ex.get("block_x", 1)),
            # csoversea slots (ENTRY_DIFF_REPORT §6): capture-12
            # guesses by default; extra448 may override for A/B
            cs_counter=int(ex.get("cs_counter", 4)),
            cs_session_byte=int(ex.get("cs_session_byte", 0x09)),
            cs_legacy_frozen=bool(ex.get("cs_legacy_frozen", False)),
            server_ip=assignment.host,
            device_hash=device_hash,
            ticks=(up.login_ticks_at(int(login["ts"]))
                   if login.get("ts") else None))

    def _jxe_params(self, login: dict, assignment):
        """cmd-448 startup params for the JXE dialect, per the
        JXE GLORY V3 inspection (2026-12-05): block_val is the
        0300's f5.1 (the assignment's match_id), the mode varint
        is the 0300's game_mode (BR = 1), the version string is
        the dialect's own "1.132.21"
        (udp_proto.GENUINE_CLIENT_VERSION, NOT the login pin),
        and NO access token rides — the reference's uid/password
        path passes none. Mirrors the phone coordinator."""
        ex = assignment.extra448 or {}
        return up.JxAuth448Params(
            block_val=int(ex.get("block") or assignment.match_id),
            mode_id=int(ex.get("game_mode") or ex.get("mode_id")
                        or MODE_PRESETS["br"].get("mode_id", 1)),
            map_id=int(ex.get("map_id") or 1),
            region=self.region,
            client_version=up.GENUINE_CLIENT_VERSION,
            device_id="2019121229",
            server_ip=assignment.host,
            access_token="")

    async def _play_matches(self):
        async def _one(aid):
            st = self.member_state[aid]
            assignment = st["assignment"]
            if assignment is None:
                return
            login = self._login_of(aid)
            self.log(f"  [squad] 🎮 {aid} joining match "
                     f"{assignment.match_id} on {assignment.server} "
                     f"[{self.entry_dialect} dialect] "
                     "(presence held open)")
            res = None
            try:
                if self.entry_dialect == "jxe":
                    sess = JxeMatchSession(
                        assignment, account_id=aid,
                        startup=self._jxe_params(login, assignment),
                        log=self.log,
                        **_pick(self.session_kwargs, _JXE_KW))
                else:
                    kw = _pick(self.session_kwargs, _GENUINE_KW)
                    kw.setdefault("genuine_params",
                                  self._genuine448_params(
                                      aid, login, assignment))
                    kw.setdefault("jxe_params",
                                  self._jxe_params(login, assignment))
                    sess = GenuineMatchSession(
                        assignment, account_id=aid,
                        auth_params=self._genuine_params(
                            aid, login, assignment),
                        log=self.log, **kw)
                res = await sess.run()
            except Exception as e:
                self.log(f"  [squad] match session error for "
                         f"{aid}: {e}")
                if res is None:
                    res = SessionResult(end_reason=f"error:{e}"[:80])
            st["session_result"] = res
            self.session_results[aid] = res
            self.log(f"  [squad] 🏁 {aid} match ended: "
                     f"joined={res.joined} "
                     f"played={getattr(res, 'played', False)} "
                     f"reason={res.end_reason} "
                     f"path={res.framing or '?'} "
                     f"tx={res.packets_sent} rx={res.packets_received}")

        await asyncio.gather(
            *(asyncio.create_task(_one(aid)) for aid in self.sessions),
            return_exceptions=True)

    async def _close_sessions(self):
        for sess in self.sessions.values():
            try:
                await sess.close()
            except Exception:
                pass
