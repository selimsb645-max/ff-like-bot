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

## Runner squad build (2026-12-03)

The 4-account team variant of this test: `runner_squad_test.py` runs
the FULL squad flow on the runner — staggered presence connects →
team formation → all-member start → a 0300 per member → each
member's jx UDP session concurrently, presence held open. It reuses
`levelbot/team_session.PresenceSession` + `levelbot.squad.SquadCoordinator`
as-is. Solo queuing starves (see the single-account notes above);
the team flow is the one that matched live from the VM (clean shot
2), and on the runner the UDP rx per member is finally observable.

### Files pushed

Commit **`94d2a12f848955dbdbef345f482986aaf385ed4d`** on main
(snapshot push, read-back verified byte-identical + py_compile):

- `runner_squad_test.py` — the runner entry point (new)
- `levelbot/build_squad_bundle.py` — the local bundle builder (new)
- `levelbot/team_proto.py`, `levelbot/team_session.py`,
  `levelbot/squad.py` — the team layer (new to this repo)
- `levelbot/clean_shot2.py` — the local staggered shot the runner
  flow mirrors (new to this repo)
- `glory-squad-test.yml.txt` — the workflow template (below)
- `.gitignore` — now ignores `squad_bundle.json`

(Deps already on main from the single-account build:
`levelbot/matchmaking.py`, `match_session.py`, `udp_proto.py`,
`matchstart_template_br.hex`. `guestgen2/`, `bd_pool.json` and
`squad_bundle.json` are NEVER pushed.)

### The squad bundle Muse must produce

One JSON object, stored as the repo secret **`GLORY_SQUAD_BUNDLE`**:

```json
{"members": [ <minimal bundle>, <minimal bundle>,
              <minimal bundle>, <minimal bundle> ]}
```

Each member bundle is the single-account minimal format — `jwt`,
`key_hex`, `iv_hex`, `account_id`, `region`, `remote_version`,
`kts`, `online_addr` — plus `uid` and `whisper_addr` when the
builder emits them. NO passwords, NO `enc_login` (so no EXP
readback on the runner — the result block is the deliverable).

Build it locally from 4 FRESH accounts (one recipe login each) with:

```bash
cd ~/workspace/ff-repo-work
python -m levelbot.build_squad_bundle <uid1> <uid2> <uid3> <uid4>
```

It prints the compact JSON and writes `squad_bundle.json` (repo
root, gitignored). Build → set the secret → dispatch IMMEDIATELY:
the JWTs and gateway sessions are freshest at build time and the
accounts' life window is hours.

### Create the workflow (browser — the connector returns 403 on
`.github/workflows/*`)

1. In the repo on github.com: **Add file → Create new file**, name
   it `.github/workflows/glory-squad-test.yml`.
2. Paste the contents of **`glory-squad-test.yml.txt`** (committed
   at the repo root in the commit above) verbatim and commit it.
   It mirrors `glory-session-test.yml`: `workflow_dispatch` only,
   ubuntu-latest, Python 3.12, `pip install pycryptodome`, runs
   `python3 runner_squad_test.py` with the `GLORY_SQUAD_BUNDLE`
   secret, and commits `glory-squad-result.txt` back on `always()`.

### Set the secret

Settings → Secrets and variables → Actions → New repository secret
(or update the existing one): name **`GLORY_SQUAD_BUNDLE`**, value =
the compact JSON from the builder. The secret is the ONLY place
besides the local gitignored `squad_bundle.json` the bundle may
live — never commit it, and the runner script never prints it.

### Dispatch steps

1. Locally: birth (if needed) + build the squad bundle from 4 fresh
   accounts (builder above).
2. Set/refresh the `GLORY_SQUAD_BUNDLE` secret with that JSON.
3. Confirm the workflow file exists (browser step above) — one-time.
4. Actions → “Glory Squad Test (team UDP leg)” → Run workflow.
5. Read the committed `glory-squad-result.txt` on main (the job
   commits it back even on failure) or the job log.

### Reading the result

- Per member: `online / invited / accepted / 0300` plus, when a
  session ran, `udp_tx / udp_rx / joined / end`.
- **`udp_rx` > 0 for the members — THE success marker** (the match
  servers talking back to the whole squad — impossible from the VM).
- Exit codes: 0 = at least 2 members got a 0300; 2 = bundle
  missing/malformed/incomplete (see `error:` line); 5 = fewer than
  2 members assigned (or fewer than 2 came online).
- Tunables: `GLORY_STAGGER_S` (presence-connect spacing, default
  25), `GLORY_MAX_MATCH_S` (per-match cap, default 600).
- The result file never contains a JWT, key, IV, or the bundle.

### Pre-flight integrity gate (2026-12-03)

`runner_squad_test.py` now runs an integrity gate BEFORE any presence
connect. In the first live squad run, one member's jwt arrived in the
secret truncated (~559 of 815 chars — transfer corruption), which
silently built a short auth packet and wasted the run; the gate makes
that failure mode impossible to miss. Per member it validates:
jwt length >= 800, key decodes to 16/24/32B, iv to 16B, account_id a
positive int, online_addr contains ":". It prints one line per member
— account_id, jwt length, first 10 hex chars of sha256(jwt) — so the
runner's view can be compared against the local bundle without
exposing the token. If ANY member fails, the result block is written
with `stage: bundle` + the failing member(s)/reason(s) and the script
exits 2 WITHOUT attempting a connection. Verified locally: a dummy
bundle with a 559-char jwt exits 2 at the gate with no connect
attempted; a valid dummy bundle passes the gate and proceeds as
before; offline suites (test_team 61, test_br_glory 48, test_udp_core,
test_hardening) all green.
- Stagger default raised 25s -> 100s (GLORY_STAGGER_S override kept):
  live evidence says the gateway accepts only ~one auth per 60-90s per
  source IP, so at 25s spacing only the first member got in.
