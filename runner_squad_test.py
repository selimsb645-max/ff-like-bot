#!/usr/bin/env python3
"""Glory engine — 4-account SQUAD test on a GitHub Actions runner.

WHY THIS EXISTS
---------------
The single-account runner test (runner_session_test.py) proved the
UDP leg works from a runner, but solo queuing starves: matchmaking
success is time/gateway-varying and a lone StartMatch mostly earns
no 0300. The reference bots matchmake AS A FORMED TEAM over a
persistent presence connection (proven live from the VM on
2026-12-03, clean shot 2: team formed, leader assigned). This script
runs that whole team flow on the runner, where UDP replies actually
arrive — rx per member is the real signal.

FLOW (mirrors levelbot/clean_shot2.py, the staggered local shot)
  1. read the squad bundle from the GLORY_SQUAD_BUNDLE secret:
     {"members": [ <minimal bundle> x4 ]} — same minimal fields as
     the single-account bundle (jwt, key_hex, iv_hex, account_id,
     region, remote_version, kts, online_addr; uid optional). NO
     passwords, NO guestgen2 import: logins stay local, only the
     post-login leg runs here.
  2. staggered presence connects — 100 s apart (env GLORY_STAGGER_S),
     ONE auth attempt each (auth_retries=1), 8 s ack timeout, held
     open. Exactly one auth per account: no retries, no test burns.
  3. SquadCoordinator over the 4 login dicts (the connected sessions
     are handed in as presessions, so the coordinator never
     re-auths): leader creates, invites cycle, members accept, all
     ready, EVERY member sends the start packet, the server pushes
     a 0300 to each member's own connection.
  4. each assigned member plays its GenuineMatchSession
     CONCURRENTLY with its presence connection held open (the
     coordinator does this itself); per-member UDP tx/rx land in
     the result block. The entry dialect is pinned to "genuine"
     EXPLICITLY: run #7 (2026-12-07) silently inherited the
     coordinator's "jxe" default — the dialect A/B-proven dead on
     2026-12-05 (42 legs, rx=0) — so its UDP leg never tested the
     genuine pair at all (ENTRY_AUDIT_2026-12-07.md, Finding 1).

EXP readback is impossible from a minimal bundle (no enc_login to
replay GetLoginData with) — the result block is the deliverable.

EXIT CODES
  0  at least 2 members received a 0300 assignment
  2  bundle missing / malformed / incomplete, or a member fails the
     pre-flight integrity gate (e.g. a jwt truncated in transfer) —
     in that case NO connection is attempted at all
  5  fewer than 2 members received a 0300
"""

import asyncio
import hashlib
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Direct by design — the runner's own network is the point of the
# test. Never let a stray env value reroute the gateway legs through
# the phone proxy (matchmaking's opener honours BD_PROXY_URL).
os.environ.pop("BD_PROXY_URL", None)

from levelbot import udp_proto as up
from levelbot.squad import SquadCoordinator
from levelbot.team_session import PresenceSession

RESULT_PATH = ROOT / "glory-squad-result.txt"

STAGGER_S = float(os.environ.get("GLORY_STAGGER_S", "100"))
MAX_MATCH_S = float(os.environ.get("GLORY_MAX_MATCH_S", "600"))


def log(msg):
    print(msg, flush=True)


# ── bundle ───────────────────────────────────────────────────────────
def _member_login(b, idx):
    """One minimal member bundle -> (login dict, None) | (None, err).

    The login dict is PresenceSession/SquadCoordinator-shaped
    (run_level's shape): jwt / key / iv as BYTES / account_id / ts /
    uid / region / online_addr / access_token."""
    def _req_str(k):
        v = b.get(k)
        return v if isinstance(v, str) and v else None

    if not isinstance(b, dict):
        return None, f"member #{idx} is not a JSON object"
    if not _req_str("jwt"):
        return None, f"member #{idx} missing 'jwt'"
    if not _req_str("online_addr"):
        return None, (f"member #{idx} missing 'online_addr' — the squad "
                      "flow has no GetLoginData step; the builder "
                      "resolves the gateway at bundle-build time")
    try:
        key = bytes.fromhex(str(b["key_hex"]))
        iv = bytes.fromhex(str(b["iv_hex"]))
    except Exception:
        return None, f"member #{idx} 'key_hex'/'iv_hex' are not valid hex"
    if len(key) not in (16, 24, 32) or len(iv) != 16:
        return None, (f"member #{idx} key/iv sizes wrong "
                      f"(key {len(key)}B, iv {len(iv)}B)")
    try:
        account_id = int(b["account_id"])
    except Exception:
        return None, f"member #{idx} missing/invalid 'account_id'"
    if not _req_str("remote_version"):
        return None, f"member #{idx} missing 'remote_version'"
    try:
        kts = int(b.get("kts") or int(time.time()))
    except Exception:
        kts = int(time.time())
    login = {
        "jwt": b["jwt"],
        "key": key,
        "iv": iv,
        "account_id": account_id,
        "ts": kts,
        # leader election is by lowest uid; bundles built by
        # build_squad_bundle.py carry the real uid. Fall back to the
        # account_id (monotonic with creation order) when absent.
        "uid": str(b.get("uid") or account_id),
        "region": str(b.get("region") or "BD"),
        "online_addr": str(b["online_addr"]),
        "access_token": str(b.get("access_token") or ""),
        "remote_version": str(b["remote_version"]),
    }
    return login, None


def load_squad():
    """-> (list of 4 login dicts, None) or (None, error string)."""
    raw = (os.environ.get("GLORY_SQUAD_BUNDLE") or "").strip()
    if not raw:
        return None, "GLORY_SQUAD_BUNDLE env var is missing or empty"
    try:
        data = json.loads(raw)
    except Exception as e:
        return None, f"squad bundle is not valid JSON: {e}"
    members = data.get("members") if isinstance(data, dict) else None
    if not isinstance(members, list) or len(members) != 4:
        return None, ("squad bundle must be "
                      '{"members": [ <bundle> x4 ]} — got '
                      f"{len(members) if isinstance(members, list) else 'no'} "
                      "members")
    logins = []
    for i, b in enumerate(members):
        login, err = _member_login(b, i + 1)
        if err:
            return None, err
        logins.append(login)
    aids = [m["account_id"] for m in logins]
    if len(set(aids)) != 4:
        return None, f"member account_ids are not distinct: {aids}"
    return logins, None


# ── pre-flight integrity gate ────────────────────────────────────────
# A member bundle can arrive silently corrupted in transfer (the
# 2026-12-03 live run: one jwt reached the secret truncated to ~559
# of 815 chars, which built a short auth packet and wasted the run).
# load_squad() only checks presence/shape; this gate re-checks the
# DECODED login dicts for the values the wire actually depends on,
# prints a comparable fingerprint per member (account_id + jwt length
# + sha256(jwt) prefix — never the token itself), and refuses to
# spend a single connection on a bundle that cannot be whole.
MIN_JWT_LEN = 800


def integrity_gate(logins):
    """-> list of (account_id, [reason, ...]) for failing members.

    Prints one integrity line per member as a side effect."""
    failures = []
    for m in logins:
        aid = m["account_id"]
        jwt = m["jwt"]
        digest = (hashlib.sha256(jwt.encode()).hexdigest()[:10]
                  if isinstance(jwt, str) else "n/a")
        problems = []
        if not isinstance(jwt, str) or len(jwt) < MIN_JWT_LEN:
            problems.append(
                f"jwt length {len(jwt) if isinstance(jwt, str) else 'n/a'} "
                f"< {MIN_JWT_LEN} (truncated in transfer?)")
        if len(m["key"]) not in (16, 24, 32):
            problems.append(f"key is {len(m['key'])}B, want 16/24/32B")
        if len(m["iv"]) != 16:
            problems.append(f"iv is {len(m['iv'])}B, want 16B")
        if not isinstance(aid, int) or aid <= 0:
            problems.append(f"account_id {aid!r} is not a positive int")
        if ":" not in str(m["online_addr"]):
            problems.append(
                f"online_addr {m['online_addr']!r} has no ':' port")
        log(f"  [integrity] account_id={aid} jwt_len="
            f"{len(jwt) if isinstance(jwt, str) else 'n/a'} "
            f"sha256(jwt)[:10]={digest} "
            + ("OK" if not problems else "FAIL: " + "; ".join(problems)))
        if problems:
            failures.append((aid, problems))
    return failures


# ── the run: staggered connects, then ONE coordinator cycle ─────────
async def run_squad(members):
    presessions = {}
    for i, login in enumerate(members):
        if i:
            log(f"… waiting {STAGGER_S:.0f}s before next connect")
            await asyncio.sleep(STAGGER_S)
        sess = PresenceSession(
            login, login["online_addr"], region=login["region"],
            auth_retries=1, auth_timeout_s=8.0, log=log)
        ok = await sess.connect()
        log(f"  [squad-runner] {login['account_id']} presence "
            f"connect -> {ok}")
        # hand EVERY session in as a presession — connected or not —
        # so the coordinator never re-auths a failed member (one
        # auth attempt per account, by design). A failed session has
        # connected=False and the coordinator marks it offline.
        presessions[login["account_id"]] = sess

    online = sum(1 for s in presessions.values() if s.connected)
    log(f"  [squad-runner] online: {online}/4")
    if online < 2:
        for s in presessions.values():
            await s.close()
        return None

    pin = members[0]["remote_version"]
    log("  [squad-runner] entry dialect: genuine (explicit — "
        "run #7's silent jxe default is not repeated)")
    coord = SquadCoordinator(
        members, presessions=presessions, version=pin,
        entry_dialect="genuine",
        session_kwargs={
            # the single-account runner test's session parameters
            "ping_interval_s": 3.0,
            "idle_timeout_s": 30.0,
            "max_duration_s": MAX_MATCH_S,
            # genuine entry timing (ENTRY_AUDIT Findings 3/4):
            # pair ~1.6 s after session start, >= 0.35 s after
            # the pre-pair PING with its reply in hand; the pair
            # retransmits on the genuine cadence while unjoined
            "pre_pair_delay_s": 1.6,
            "ping_pair_gap_s": 0.35,
            "pair_resend_offsets_s": (0.3, 0.6, 1.2, 2.4),
        })
    assignments = await coord.run()
    return coord, assignments


# ── result block (printed + committed back; NO secrets, NO jwt) ─────
def write_result(lines):
    block = "\n".join(lines) + "\n"
    log("\n" + block)
    try:
        RESULT_PATH.write_text(block)
    except Exception as e:
        log(f"  (could not write result file: {e})")


def main():
    members, err = load_squad()
    if err:
        write_result(["GLORY SQUAD TEST RESULT",
                      "stage: bundle",
                      f"error: {err}"])
        return 2

    # Pre-flight integrity gate — BEFORE any presence connect. A
    # bundle that fails here never spends an auth attempt.
    failures = integrity_gate(members)
    if failures:
        lines = ["GLORY SQUAD TEST RESULT",
                 "stage: bundle",
                 "error: bundle integrity gate failed — "
                 "no connection attempted"]
        for aid, problems in failures:
            lines.append(f"member {aid}: " + "; ".join(problems))
        write_result(lines)
        return 2

    # Version discipline (udp_proto._version_ok): the cmd-448 version
    # must equal the version the accounts' own logins presented. The
    # local pin lives in guestgen2's config — which must never enter
    # this repo — so on the runner the bundle IS the pin source.
    pin = members[0]["remote_version"]
    up._VERSION_PIN = str(pin)
    log("  [squad-runner] members: " + ", ".join(
        f"{m['account_id']} (uid {m['uid']}, gw {m['online_addr']})"
        for m in members))
    log(f"  [squad-runner] version pin: {pin}")

    out = asyncio.run(run_squad(members))
    if out is None:
        write_result(["GLORY SQUAD TEST RESULT",
                      "stage: presence",
                      "error: fewer than 2 members came online"])
        return 5
    coord, assignments = out

    lines = ["GLORY SQUAD TEST RESULT"]
    got = 0
    for m in members:
        aid = m["account_id"]
        st = coord.member_state.get(aid, {})
        asg = assignments.get(aid)
        res = coord.session_results.get(aid)
        lines.append(f"member {aid} (uid {m['uid']}):")
        lines.append(f"  online:   {bool(st.get('online'))}")
        lines.append(f"  invited:  {bool(st.get('invited'))}")
        lines.append(f"  accepted: {bool(st.get('accepted'))}")
        if asg is not None:
            got += 1
            lines.append(f"  0300:     yes (match {asg.match_id} "
                         f"on {asg.server})")
        else:
            lines.append("  0300:     no")
        if res is not None:
            lines.append(f"  udp_tx:   {res.packets_sent}")
            lines.append(f"  udp_rx:   {res.packets_received}")
            lines.append(f"  joined:   {bool(res.joined)}")
            lines.append(f"  end:      {res.end_reason} "
                         f"({res.duration_s:.0f}s)")
    lines.append(f"members_with_0300: {got}/4")
    rx_total = sum(r.packets_received
                   for r in coord.session_results.values())
    if got >= 2:
        lines.append("verdict: " + (
            f"TEAM FLOW WORKS — {got} members assigned, "
            f"total UDP rx={rx_total} "
            + ("✅ the match servers talk back to the whole squad"
               if rx_total > 0 else
               "— assignments landed but the match servers stayed "
               "silent")))
    else:
        lines.append("verdict: fewer than 2 members assigned — "
                     "see the per-member block above")
    write_result(lines)
    return 0 if got >= 2 else 5


if __name__ == "__main__":
    sys.exit(main())
