"""Build the GLORY_SQUAD_BUNDLE for the runner squad test — LOCAL ONLY.

Usage: python -m levelbot.build_squad_bundle <uid> <uid> <uid> <uid>

For each uid: recipe-login via run_level's proven helpers (the
guestgen2 recipe — this module runs locally only, never on the
runner) and resolve the gateway with get_login_data, exactly like
clean_shot2's _setup. The output is the minimal session bundle the
runner needs:

    {"members": [{"jwt", "key_hex", "iv_hex", "account_id", "uid",
                  "region", "remote_version", "kts", "online_addr",
                  "whisper_addr"} x4]}

— NO passwords anywhere in it. The bundle DOES carry live session
keys (jwt/key/iv), so it is a credential: it is written to
squad_bundle.json at the repo root (gitignored — never commit it)
and printed to stdout so the caller can paste it into the
GLORY_SQUAD_BUNDLE repo secret, the ONLY other place it may live.
Build it from FRESH logins and dispatch the workflow immediately —
the JWT and gateway session are at their freshest and the accounts'
life window is hours.

Exit codes: 0 ok; 1 a login/gateway step failed (nothing written).
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, ".")

from levelbot.run_level import _recipe_login, get_login_data
from levelbot.team_proto import login_version_pin

ROOT = Path(__file__).resolve().parent.parent
POOL_PATH = ROOT / "bd_pool.json"
OUT_PATH = ROOT / "squad_bundle.json"


def build_member(uid, pool):
    """One uid -> minimal bundle dict, or None (error printed)."""
    rec = [r for r in pool if str(r.get("uid")) == str(uid)]
    if not rec:
        print(f"[{uid}] not found in bd_pool.json", flush=True)
        return None
    rec = rec[-1]
    login = _recipe_login(str(rec["uid"]), rec["pass"])
    if not login:
        print(f"[{uid}] recipe login failed", flush=True)
        return None
    got = get_login_data(login)
    if not got:
        print(f"[{uid}] GetLoginData failed — no gateway address",
              flush=True)
        return None
    wip, wport, oip, oport = got
    # the version pin the login presented: the login dict's own
    # guestgen2 config first, the shared pin reader as fallback
    cfg = login.get("_cfg") or {}
    remote_version = str(cfg.get("remote_version")
                         or login_version_pin())
    member = {
        "jwt": login["jwt"],
        "key_hex": bytes(login["key"]).hex(),
        "iv_hex": bytes(login["iv"]).hex(),
        "account_id": int(login["account_id"]),
        "uid": str(login["uid"]),
        "region": str(login.get("region") or "BD"),
        "remote_version": remote_version,
        "kts": int(login["ts"]),
        "online_addr": f"{oip}:{oport}",
        "whisper_addr": f"{wip}:{wport}",
    }
    print(f"[{uid}] bundle member OK — account_id="
          f"{member['account_id']} gateway={member['online_addr']}",
          flush=True)
    return member


def main(uids):
    pool = json.loads(POOL_PATH.read_text())
    members = []
    for uid in uids:
        m = build_member(uid, pool)
        if m is None:
            print("ABORT: a member failed — no bundle written. "
                  "Re-run once the accounts are fresh.", flush=True)
            return 1
        members.append(m)
    bundle = {"members": members}
    text = json.dumps(bundle, separators=(",", ":"))
    OUT_PATH.write_text(text)
    print(f"wrote {OUT_PATH} ({len(text)} chars, gitignored — "
          "never commit it)", flush=True)
    print("GLORY_SQUAD_BUNDLE JSON (paste into the repo secret):",
          flush=True)
    print(text, flush=True)
    return 0


if __name__ == "__main__":
    uids = sys.argv[1:5]
    if len(uids) != 4:
        print("usage: python -m levelbot.build_squad_bundle "
              "<uid> <uid> <uid> <uid>")
        raise SystemExit(2)
    raise SystemExit(main(uids))
