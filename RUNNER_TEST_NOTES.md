# Glory session test on a GitHub runner — notes

**Why:** the dev VM cannot receive UDP (proven 2026-12-02 — sends leave,
replies never arrive). GitHub ubuntu runners can (run 46920866398). So
the login stays local (guestgen2 recipe — never in this repo) and only
the post-login leg runs on a runner: GetLoginData → BR matchmaking
(0300) → one jx UDP match session. Built 2026-12-02; see
`levelbot/GLORY_BUILD_RESULTS_2026-12-02.md` for the VM-side results
this test extends.

## The bundle Muse must produce

One JSON object, stored as the repo secret **`GLORY_SESSION_BUNDLE`**.
Every value comes from ONE fresh recipe login (the dict
`levelbot/run_level.py`'s `_recipe_login` returns) — birth + login
locally, build the bundle immediately, dispatch right away (the JWT
and gateway session are at their freshest; the account's own life
window is hours).

| field | required | source in the login dict | notes |
|---|---|---|---|
| `jwt` | yes | `jwt` | Bearer for GetLoginData + gateway auth |
| `key_hex` | yes | `key` (bytes → `.hex()`) | MajorLogin session AES key, 32 bytes |
| `iv_hex` | yes | `iv` (bytes → `.hex()`) | session AES IV, 16 bytes |
| `account_id` | yes | `account_id` | in-game account id (NOT the MSDK uid) |
| `server_url` | yes | `url` | the login's own client base — never hardcoded anywhere in the runner files |
| `region` | yes | `region` (`"BD"`) | |
| `remote_version` | yes | the guestgen2 config pin the login presented (currently `1.134.14`) | doubles as the cmd-448 version pin on the runner |
| `access_token` | no | the MSDK access token of that login | optional in cmd 448; `""` is fine |
| `enc_login_b64` | **yes** | `_enc_login` (bytes → base64) | GetLoginData replays these exact payload bytes (the proven call) — without them the gateway step cannot run |
| `ua` | **yes** | `_ua` | the account profile's MSDK user-agent, carried in GetLoginData's proven headers |
| `kts` | no | `ts` | gateway-auth timestamp; `_recipe_login` sets it to the login's `int(time.time())`. If omitted, the runner uses its own current time |
| `release_version` | no | guestgen2 config `release_version` (currently `"OB55"`) | GetLoginData header; defaults to `"OB55"` |

## Dispatch steps

1. Locally: birth (if needed) + recipe-login one account; build the
   bundle JSON from that login dict per the table above.
2. Set/refresh the repo secret `GLORY_SESSION_BUNDLE` with the JSON
   (Settings → Secrets → Actions, or the usual secret route). The
   secret is the ONLY place the bundle may live — never commit it.
3. Ensure the runner path is committed: `runner_session_test.py`,
   this file, `.github/workflows/glory-session-test.yml`, and the
   levelbot modules it imports — `levelbot/matchmaking.py`,
   `levelbot/match_session.py`, `levelbot/udp_proto.py`,
   `levelbot/matchstart_template_br.hex` (the first three + the BR
   template were still untracked in the working tree when this was
   built; `levelbot/__init__.py`, `match_engine.py`, `connection.py`,
   `packet_builder.py` are already tracked).
4. Actions → “Glory Session Test (UDP leg)” → Run workflow.
5. Read the committed `glory-session-result.txt` on main (the job
   commits it back even on failure) or the job log.

## Reading the result

- `0300: yes` — BR matchmaking works from the runner (it already did
  from the VM; expected).
- **`rx_packets` > 0 — THE success marker.** The match server answered
  our UDP packets on the runner — the one thing the VM could never
  show. `joined: True` plus `end_reason: match_end` means a full match
  session completed.
- `rx_packets: 0` with a 0300 — the assignment path is fine but the
  match server stayed silent on the runner too; the problem would then
  be in our UDP packets, not the network seat.
- Exit codes: 0 = a session ran to completion (joined or not);
  2 = bundle missing/malformed/incomplete (see `error:` line);
  3 = GetLoginData failed (stale login? bundle too old — re-login
  locally and re-dispatch); 4 = no 0300 after 3 attempts.
- The result file never contains the JWT, key, IV, or the bundle.
