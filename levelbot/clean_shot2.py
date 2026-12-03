"""Clean shot v2 — STAGGERED presence connects.

Same as clean_shot but the four presence connects are spaced
STAGGER_S apart (default 25s), one auth attempt each, held open.
Tests the per-IP auth-rate theory: bursts get dropped/refused,
a trickle should pass.

Usage: python -m levelbot.clean_shot2 <uid> <uid> <uid> <uid>
"""
import asyncio
import json
import os
import sys

sys.path.insert(0, ".")

from levelbot.run_level import _recipe_login, get_login_data
from levelbot.team_session import PresenceSession
from levelbot.squad import SquadCoordinator

STAGGER_S = float(os.environ.get("GLORY_STAGGER_S", "25"))


async def _setup(uid, pool):
    rec = [r for r in pool if str(r.get("uid")) == str(uid)][-1]
    login = _recipe_login(str(rec["uid"]), rec["pass"])
    if not login:
        print(f"[{uid}] recipe login failed", flush=True)
        return None, None
    wip, wport, oip, oport = get_login_data(login)
    login["online_addr"] = f"{oip}:{oport}"
    print(f"[{uid}] login OK — account_id={login['account_id']} "
          f"gateway={login['online_addr']}", flush=True)
    s = PresenceSession(login, login["online_addr"],
                        auth_retries=1, auth_timeout_s=8.0)
    ok = await s.connect()
    print(f"[{uid}] presence connect -> {ok}", flush=True)
    return login, (s if ok else None)


async def main(uids):
    pool = json.load(open("bd_pool.json"))
    members, presessions = [], {}
    for i, uid in enumerate(uids):
        if i:
            print(f"… waiting {STAGGER_S:.0f}s before next connect",
                  flush=True)
            await asyncio.sleep(STAGGER_S)
        login, s = await _setup(uid, pool)
        if login is None:
            continue
        members.append(login)
        if s is not None:
            presessions[login["account_id"]] = s
    print(f"online: {len(presessions)}/{len(uids)}", flush=True)
    if len(presessions) < 2:
        print("VERDICT: fewer than 2 online — aborting", flush=True)
        for s in presessions.values():
            await s.close()
        return 1
    coord = SquadCoordinator(members, presessions=presessions)
    result = await coord.run()
    print("\n════════ CLEAN SHOT 2 RESULT ════════", flush=True)
    for aid, asg in result.items():
        st = coord.member_state.get(aid, {})
        print(f"account {aid}: online={st.get('online')} "
              f"invited={st.get('invited')} accepted={st.get('accepted')} "
              f"0300={'yes ' + str(asg.match_id) if asg else 'no'}",
              flush=True)
    for aid, res in (coord.session_results or {}).items():
        print(f"session {aid}: {res}", flush=True)
    return 0


if __name__ == "__main__":
    uids = sys.argv[1:5]
    assert len(uids) == 4, "need exactly 4 uids"
    raise SystemExit(asyncio.run(main(uids)))
