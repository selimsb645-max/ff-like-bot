#!/usr/bin/env python3
"""Glory engine — UDP-leg live test on a GitHub Actions runner.

WHY THIS EXISTS
---------------
The dev VM cannot RECEIVE UDP (proven 2026-12-02: connected-socket UDP
sends leave, replies never arrive; unconnected sendto is EPERM-blocked).
GitHub ubuntu runners CAN receive UDP (proven the same day, run
46920866398). So the engine is split:

  * login stays LOCAL (the guestgen2 recipe — that code must never enter
    this public repo), and
  * this script runs ONLY the post-login leg on the runner: GetLoginData
    -> TCP gateway matchmaking (BR) -> the jx UDP match session.

The local side hands over a session bundle via the repo secret
GLORY_SESSION_BUNDLE (JSON, built from the recipe login dict — see
RUNNER_TEST_NOTES.md for the exact field list). This script imports
nothing from guestgen2; the GetLoginData call below replicates the
proven call shape of levelbot/run_level.py's get_login_data() (the
_enc_login replay) with stdlib HTTP only.

EXIT CODES
  0  a UDP session ran to completion (joined or not — both are data)
  2  bundle missing / malformed / incomplete
  3  gateway step failed (GetLoginData)
  4  no 0300 assignment after all matchmaking attempts
"""

import asyncio
import base64
import gzip
import json
import os
import sys
import time
import urllib.error
import urllib.request
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# The runner leg is DIRECT by design (the runner's own network is the
# whole point of the test). The gateway opener in matchmaking honours
# BD_PROXY_URL if set — never let a stray env value reroute this leg
# through the phone proxy.
os.environ.pop("BD_PROXY_URL", None)

from levelbot import udp_proto as up
from levelbot.matchmaking import Matchmaker
from levelbot.match_session import JxeMatchSession, MODE_PRESETS

RESULT_PATH = ROOT / "glory-session-result.txt"

MM_ATTEMPTS = int(os.environ.get("GLORY_MM_ATTEMPTS", "12"))
WAIT_0300_S = float(os.environ.get("GLORY_WAIT_0300_S", "60"))
MAX_MATCH_S = float(os.environ.get("GLORY_MAX_MATCH_S", "600"))


def log(msg):
    print(msg, flush=True)


# ── protobuf walk (mirrors ff_bd_api._walk_pb, which run_level's
#    get_login_data uses to find fields 14/32 in the reply) ──────────
def _walk_pb(buf: bytes):
    res = []
    p, n = 0, len(buf)

    def rv(p):
        v = s = 0
        while p < n:
            b = buf[p]
            p += 1
            v |= (b & 0x7F) << s
            if not b & 0x80:
                return v, p
            s += 7
        return 0, p

    while p < n:
        tag, p = rv(p)
        f, wt = tag >> 3, tag & 7
        if wt == 0:
            v, p = rv(p)
            res.append((f, "int", v))
        elif wt == 2:
            ln, p = rv(p)
            res.append((f, "bytes", buf[p:p + ln]))
            p += ln
        elif wt == 5:
            res.append((f, "f32", buf[p:p + 4]))
            p += 4
        elif wt == 1:
            res.append((f, "f64", buf[p:p + 8]))
            p += 8
        else:
            break
    return res


# ── bundle ───────────────────────────────────────────────────────────
def load_bundle():
    """-> (bundle dict, None) or (None, error string)."""
    raw = (os.environ.get("GLORY_SESSION_BUNDLE") or "").strip()
    if not raw:
        return None, "GLORY_SESSION_BUNDLE env var is missing or empty"
    try:
        b = json.loads(raw)
    except Exception as e:
        return None, f"bundle is not valid JSON: {e}"
    if not isinstance(b, dict):
        return None, "bundle JSON is not an object"

    def _req_str(k):
        v = b.get(k)
        return v if isinstance(v, str) and v else None

    if not _req_str("jwt"):
        return None, "bundle missing 'jwt'"
    # server_url / enc_login_b64 / ua are only needed by the GetLoginData
    # fallback (no online_addr in the bundle). With online_addr present
    # they are optional — keeping them out of the secret also keeps the
    # pasted value short (a 3 KB paste through the web UI corrupted the
    # base64 once, run #3 on 2026-12-03).
    if not _req_str("online_addr") and not _req_str("server_url"):
        return None, "bundle missing 'server_url' (no online_addr either)"
    try:
        key = bytes.fromhex(str(b["key_hex"]))
        iv = bytes.fromhex(str(b["iv_hex"]))
    except Exception:
        return None, "bundle 'key_hex'/'iv_hex' are not valid hex"
    # The proven local flow passes the MajorLogin key/iv straight into
    # AES-CBC (match_session.py: session_key=login["key"]) — for our
    # recipe logins both are 16 bytes (AES-128). Accept any valid AES
    # key size; the IV is one block.
    if len(key) not in (16, 24, 32) or len(iv) != 16:
        return None, f"bundle key/iv sizes wrong (key {len(key)}B, iv {len(iv)}B)"
    try:
        b["_key"], b["_iv"] = key, iv
        b["account_id"] = int(b["account_id"])
    except Exception:
        return None, "bundle missing/invalid 'account_id'"
    if not _req_str("online_addr"):
        if not _req_str("enc_login_b64"):
            return None, ("bundle missing 'enc_login_b64' — the GetLoginData "
                          "gateway step replays the exact MajorLogin payload "
                          "bytes; the local side must include them (base64 of "
                          "the login dict's _enc_login)")
        if not _req_str("ua"):
            return None, ("bundle missing 'ua' — GetLoginData's proven headers "
                          "carry the account profile's own MSDK user-agent; "
                          "the local side must include it (login dict's _ua)")
        try:
            b["_enc_login"] = base64.b64decode(str(b["enc_login_b64"]))
        except Exception:
            return None, "bundle 'enc_login_b64' is not valid base64"
    b.setdefault("region", "BD")
    b.setdefault("remote_version", "")
    b.setdefault("access_token", "")
    b.setdefault("release_version", "OB55")
    try:
        b["kts"] = int(b.get("kts") or int(time.time()))
    except Exception:
        b["kts"] = int(time.time())
    if not b["remote_version"]:
        return None, "bundle missing 'remote_version'"
    return b, None


# ── GetLoginData: the proven replay (run_level.get_login_data's
#    _enc_login branch), stdlib HTTP only ────────────────────────────
def get_login_data(bundle):
    """-> (online 'ip:port', whisper 'ip:port') or None."""
    headers = {
        # the exact header set of guestgen2.payloads.major_headers,
        # replicated here so this script never imports guestgen2
        "User-Agent": bundle["ua"],
        "Accept-Encoding": "deflate, gzip",
        "X-GA-SV": str(int(time.time())),
        "Authorization": f"Bearer {bundle['jwt']}",
        "X-GA": "v1 1",
        "ReleaseVersion": str(bundle["release_version"]),
        "Content-Type": "application/octet-stream",
        "X-Unity-Version": "2018.4.12f1",
    }
    url = bundle["server_url"].rstrip("/") + "/GetLoginData"
    req = urllib.request.Request(url, data=bundle["_enc_login"],
                                 headers=headers, method="POST")
    # direct connection — no proxy env may reroute this leg
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=25) as r:
            body = r.read()
            enc = (r.headers.get("Content-Encoding") or "").lower()
    except Exception as e:
        log(f"  GetLoginData HTTP failed: {type(e).__name__}: {str(e)[:90]}")
        return None
    # requests (the local proven path) decompresses transparently;
    # urllib does not — do it by hand.
    try:
        if enc == "gzip":
            body = gzip.decompress(body)
        elif enc == "deflate":
            body = zlib.decompress(body)
    except Exception:
        pass
    fields = {}
    for off in (0, 64, 48, 32, 80, 16):
        if off >= len(body):
            continue
        f = {}
        try:
            for num, kind, v in _walk_pb(body[off:]):
                if kind == "bytes":
                    f.setdefault(num, []).append(v)
        except Exception:
            continue
        if 14 in f and 32 in f:
            fields = f
            break
        if not fields:
            fields = f
    _on = fields.get(14, [None])[0]
    _wh = fields.get(32, [None])[0]
    if not _on or not _wh:
        log("  GetLoginData reply carried no online/whisper fields")
        return None
    return _on.decode(errors="replace"), _wh.decode(errors="replace")


# ── matchmaking + one UDP session ────────────────────────────────────
async def run_session(bundle, online_addr, gateways=None):
    """-> (result dict, exit code)."""
    # Matchmaking success proved TIME/GATEWAY-VARYING on 2026-12-03
    # (same account+gateway flipping between auth-fail, no-0300 and a
    # first-try 0300 within minutes) — so cycle every gateway the
    # bundle carries and keep requeuing like the real bots do.
    gws = [g for g in (gateways or []) if g] or [online_addr]
    res = {"gateway": gws[0], "attempts": 0, "got_0300": False}
    assignment = None
    for i in range(1, MM_ATTEMPTS + 1):
        res["attempts"] = i
        gw_addr = gws[(i - 1) % len(gws)]
        res["gateway"] = gw_addr
        log(f"  🔄 matchmaking attempt #{i} (BR) via {gw_addr}…")
        mm = Matchmaker(
            gw_addr,
            session_key=bundle["_key"], session_iv=bundle["_iv"],
            jwt=bundle["jwt"], account_id=bundle["account_id"],
            kts=bundle["kts"], region=bundle["region"], mode="br",
            client_version=bundle["remote_version"],
            wait_0300_s=WAIT_0300_S,
            # the header mask is a mask-framing concept; the jxe
            # framing's assignment is accepted without one (as the
            # engine does when udp_framing == "jxe")
            require_mask=False)
        assignment = await mm.matchmake()
        if assignment is not None and (not assignment.port
                                       or not assignment.host):
            log(f"  ⏭️  0300 gave unusable server {assignment.server!r}")
            # a successful matchmake leaves the gateway connection open
            # (assignment.gateway) — close it before discarding
            gw = getattr(assignment, "gateway", None)
            if gw is not None:
                await gw.close()
            assignment = None
        if assignment is not None:
            break
        log("  ⏭️  no 0300 assignment this attempt")
    if assignment is None:
        res["error"] = "no_0300"
        return res, 4

    res["got_0300"] = True
    res["match_id"] = assignment.match_id
    res["endpoint"] = assignment.server
    log(f"  🎮 match {assignment.match_id} on {assignment.server} — "
        "joining via UDP")

    # cmd-448 startup params — mirrors UdpMatchEngine._jx_startup_params
    # for mode "br": preset mode_id, 0300-carried overrides win.
    mode_id = int(MODE_PRESETS["br"].get("mode_id", 1))
    if "mode_id" in assignment.extra448:
        mode_id = int(assignment.extra448["mode_id"])
    startup = up.JxAuth448Params(
        block_val=int(assignment.extra448.get("block", assignment.match_id)),
        mode_id=mode_id,
        map_id=1,
        region=bundle["region"],
        client_version=bundle["remote_version"],
        device_id="2019121229",
        server_ip=assignment.host,
        access_token=str(bundle.get("access_token") or ""))

    session = JxeMatchSession(
        assignment,
        account_id=bundle["account_id"],
        startup=startup,
        ping_interval_s=3.0,
        idle_timeout_s=30.0,
        max_duration_s=MAX_MATCH_S,
        log=log)
    try:
        sr = await session.run()
    finally:
        # the gateway connection stayed open for the whole session
        # (assignment.gateway, research finding #1) — close it now
        gw = getattr(assignment, "gateway", None)
        if gw is not None:
            await gw.close()
    res.update({
        "rx": sr.packets_received,
        "tx": sr.packets_sent,
        "joined": bool(sr.joined),
        "end_reason": sr.end_reason,
        "duration_s": round(sr.duration_s, 1),
    })
    log(f"  🏁 match ended: joined={sr.joined} reason={sr.end_reason} "
        f"dur={sr.duration_s:.0f}s rx={sr.packets_received}")
    return res, 0


# ── result block (printed + committed back; NO secrets, NO jwt) ─────
def write_result(lines):
    block = "\n".join(lines) + "\n"
    log("\n" + block)
    try:
        RESULT_PATH.write_text(block)
    except Exception as e:
        log(f"  (could not write result file: {e})")


def main():
    bundle, err = load_bundle()
    if err:
        write_result(["GLORY SESSION TEST RESULT",
                      "stage: bundle",
                      f"error: {err}"])
        return 2

    # Version discipline (udp_proto._version_ok): the cmd-448 version
    # must equal the version the account's own login presented. Locally
    # that pin is read from guestgen2's config — which must never enter
    # this repo — so on the runner the bundle IS the pin source: it was
    # built from that very login. Set it before any 448 is built.
    up._VERSION_PIN = str(bundle["remote_version"])

    log(f"  account_id={bundle['account_id']} region={bundle['region']} "
        f"version={bundle['remote_version']}")
    # Preferred: the gateway address resolved at bundle-build time by
    # run_level.get_login_data — the proven call, on the very login
    # session the bundle was built from. (The in-script GetLoginData
    # replica returned a different gateway class whose auth went
    # unanswered — 2026-12-03 local test, gateway 148.222.66.153.)
    if bundle.get("online_addr"):
        online_addr = str(bundle["online_addr"])
        whisper_addr = str(bundle.get("whisper_addr") or "")
        log(f"  online={online_addr} whisper={whisper_addr} "
            "(from bundle, proven GetLoginData)")
    else:
        servers = get_login_data(bundle)
        if not servers:
            write_result(["GLORY SESSION TEST RESULT",
                          f"account_id: {bundle['account_id']}",
                          "stage: gateway",
                          "error: GetLoginData failed (no gateway address)"])
            return 3
        online_addr, whisper_addr = servers
        log(f"  online={online_addr} whisper={whisper_addr}")

    gateways = [str(g) for g in (bundle.get("gateways") or []) if g]
    if online_addr not in gateways:
        gateways.insert(0, online_addr)
    res, code = asyncio.run(run_session(bundle, online_addr, gateways))
    lines = ["GLORY SESSION TEST RESULT",
             f"account_id: {bundle['account_id']}",
             f"gateway: {res.get('gateway', online_addr)}",
             f"matchmaking_attempts: {res.get('attempts', 0)}",
             f"0300: {'yes' if res.get('got_0300') else 'no'}"]
    if res.get("got_0300"):
        lines += [
            f"match_id: {res.get('match_id')}",
            f"endpoint: {res.get('endpoint')}",
            f"rx_packets: {res.get('rx')}",
            f"tx_packets: {res.get('tx')}",
            f"joined: {res.get('joined')}",
            f"end_reason: {res.get('end_reason')}",
            f"duration_s: {res.get('duration_s')}",
            "verdict: " + (
                "RX>0 — the match server talks back on the runner ✅"
                if (res.get("rx") or 0) > 0 else
                "RX=0 — assignment received but the match server stayed "
                "silent on the runner too"),
        ]
    else:
        lines.append(f"error: {res.get('error', 'no_0300')}")
    write_result(lines)
    return code


if __name__ == "__main__":
    sys.exit(main())
