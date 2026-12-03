"""
Squad coordinator — 4 accounts, one team, one match
(TEAM_PRESENCE_RESEARCH_2026-12-03.md §a step 2 / §c.4).

In-process shared state exactly like both reference bots: a peer
registry of PresenceSessions, a leader (lowest uid — the JXE rule),
and the guild bot's formation flow:

  create (cmd 1) -> invite cycle (re-invite every not-yet-joined
  member every ~4 s, abort after ~120 s) -> members accept (cmd 4,
  wire-echoed group_id) -> ready (cmd 15) -> start phase (fix
  round 4): EVERY online member sends cmd 9 on the same ~5 s loop
  until its own 0300 arrives — the guild bot has all members send
  the start packet, and live round (clean shot 2, 2026-12-03
  ~08:02) showed the leader's start alone earns only the LEADER a
  0300 — -> the server pushes a 0300 to EACH member's own gateway
  connection -> each member plays its UDP match via the existing
  JxeMatchSession while its presence session (and therefore the
  gateway TCP) stays open.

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
from .match_session import MODE_PRESETS, JxeMatchSession
from .team_session import PresenceSession


class SquadCoordinator:
    """Coordinates one 4-account squad through one match cycle.

    The cycle runs over the members that actually come online
    (partial team, fix round 3): with >= 2 online the online subset
    plays; offline members are flagged `skipped` in member_state.
    """

    def __init__(self, members, *, region: str = "BD", log=print,
                 version: Optional[str] = None,
                 create_wait_s: float = 4.0,
                 invite_cycle_wait_s: float = 4.0,
                 invite_max_time_s: float = 120.0,
                 team_fresh_interval_s: float = 3.0,
                 ready_wait_s: float = 1.0,
                 start_interval_s: float = 5.0,
                 start_timeout_s: float = 180.0,
                 session_kwargs: Optional[dict] = None,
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
        self.session_kwargs = dict(session_kwargs or {})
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
        self.log(f"  [squad] 0300 collected "
                 f"({got}/{self._target_count}) — {aid}")
        if got >= self._target_count:
            self._all_assigned.set()

    async def _member_on_invite(self, session, info):
        """A member's invite handler: accept (cmd 4) with the group_id
        echoed from the notification — up to 3 attempts, 0.8 s apart
        (the guild bot's member path).

        `accepted` is a wire fact (fix round 2): it is set ONLY here,
        only after an invite was actually received on this session AND
        the accept packet was sent while the session was still online.
        Nothing else in the coordinator may set it."""
        aid = session.account_id
        st = self.member_state[aid]
        st["invite_received"] = True
        if aid == self.leader_account_id:
            self.log(f"  [squad] leader {aid} got an invite frame — "
                     "ignoring (leaders don't accept)")
            return
        if st["accepted"]:
            return
        if not session.connected:
            self.log(f"  [squad] {aid} invite seen but the session "
                     "is not online — not accepting")
            return
        login = self._login_of(aid)
        pkt = team_proto.build_accept(info.inviter, info.group_id,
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
            self.log(f"  [squad] ✅ {aid} accepted invite "
                     f"(inviter {info.inviter}, attempt "
                     f"{attempt + 1})")
            return

    def _login_of(self, account_id: int) -> dict:
        for m in self.members:
            if int(m["account_id"]) == account_id:
                return m
        raise KeyError(account_id)

    def _joined_count(self) -> int:
        """Members actually in the team: the leader counts via
        _leader_in_team (set when its create packet went out on a
        live connection); every other member counts via `accepted`
        (invite received + accept sent while online)."""
        n = 0
        for aid, s in self.member_state.items():
            if aid == self.leader_account_id:
                n += 1 if self._leader_in_team else 0
            elif s["accepted"]:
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
                return self._assignments()
            await self._ready_and_start()
            await self._play_matches()
            return self._assignments()
        finally:
            await self._close_sessions()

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
        leader_sess = self.sessions[self.leader_account_id]
        login = self.leader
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
                    if self.member_state[aid]["accepted"]:
                        continue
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
                await asyncio.sleep(self.invite_cycle_wait_s)
        finally:
            self._fresh_stop.set()
            fresh_task.cancel()
            try:
                await fresh_task
            except BaseException:
                pass
        joined = self._joined_count()
        if joined < self._target_count:
            self.log(f"  [squad] ❌ only {joined}/"
                     f"{self._target_count} joined after "
                     f"{self.invite_max_time_s:.0f}s — abort, retry "
                     "next cycle")
            return False
        self.log(f"  [squad] 🎉 full team ({joined}/"
                 f"{self._target_count}"
                 f"{'' if self._target_count == 4 else ' online'})")
        return True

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
        try:
            await asyncio.wait_for(self._all_assigned.wait(),
                                   timeout=self.start_timeout_s)
        except asyncio.TimeoutError:
            got = sum(1 for s in self.member_state.values()
                      if s["assignment"] is not None)
            self.log(f"  [squad] start window closed with "
                     f"{got}/{self._target_count} assignments")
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

    async def _play_matches(self):
        async def _one(aid):
            st = self.member_state[aid]
            assignment = st["assignment"]
            if assignment is None:
                return
            login = self._login_of(aid)
            # cmd-448 startup params — mirrors
            # UdpMatchEngine._jx_startup_params for mode "br"
            # (runner_session_test.py builds them the same way)
            mode_id = int(MODE_PRESETS["br"].get("mode_id", 1))
            if "mode_id" in assignment.extra448:
                mode_id = int(assignment.extra448["mode_id"])
            startup = up.JxAuth448Params(
                block_val=int(assignment.extra448.get(
                    "block", assignment.match_id)),
                mode_id=mode_id,
                map_id=1,
                region=self.region,
                client_version=self.version,
                device_id="2019121229",
                server_ip=assignment.host,
                access_token=str(login.get("access_token") or ""))
            sess = JxeMatchSession(
                assignment, account_id=aid, startup=startup,
                log=self.log, **self.session_kwargs)
            self.log(f"  [squad] 🎮 {aid} joining match "
                     f"{assignment.match_id} on {assignment.server} "
                     "(presence held open)")
            res = await sess.run()
            st["session_result"] = res
            self.session_results[aid] = res
            self.log(f"  [squad] 🏁 {aid} match ended: "
                     f"joined={res.joined} reason={res.end_reason} "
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
