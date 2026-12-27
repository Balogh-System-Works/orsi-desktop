# Phase 04: session API

Status: all three steps are done: the session host, the web server with its sign-in, and guidance.

## Step 1: one host for every client

`app/session/host.py` offers the thread operations of the Desktop window to other clients.
One `SessionHost` exists per unlocked profile. It is created and closed together with its threads.
Every change runs on the application thread through the existing `WorkstationRuntime`, so runs,
approvals, settings and memory keep a single owner.

| Operation | Behavior |
| --- | --- |
| `snapshot` | All threads with state, run, pending review and partial reply, plus the cursor they belong to |
| `events.read` | Ordered changes after a cursor. After a gap, a restart or a new unlock the client takes a new snapshot |
| `history` | Saved messages of one thread, a page at a time |
| `start` | Sends one message to a thread, or opens a new one with the folder of the thread shown on the Desktop and the saved model. The visible thread and unsent drafts stay as they are |
| `guide` | Adds a message to exactly the named run. See step 3 |
| `cancel` | Stops exactly the named run |
| `choose` | Chooses the Cloud model and effort, as in the window. Came with [Phase 05](phase-05-phone-interface.md#choosing-the-model) |
| `decide` | Answers exactly the named review through the Desktop's own approval panel. The first valid decision wins |

- **No duplicates:** each `start` and `guide` carries a request ID. Repeating it returns the first result. The IDs
  live as long as the unlock, and a `start` from before a restart is refused.
- **Bounds:** 4,000 events and 4 million characters in RAM, never on disk. A slow reader only holds a
  cursor, so it can't delay the app or another reader. A lock or quit wakes readers and clears everything.
- **Files and voice:** `upload`, `drop`, `transcribe` and `open_voice` came with
  [Phase 05](phase-05-phone-interface.md#files-and-photos).
- **Stays on the Desktop:** unsent drafts are never listed. Entering a key, resuming a checkpoint and
  skill selection need the window. A client that would need them gets a refusal.

## Step 2: web server and sign-in

**Phone access** in General settings is off by default and needs a web password first.
While it is on and the profile is unlocked, `app/session/server.py` listens on `127.0.0.1:47615` only.
Tailscale Serve can carry it to your other devices over HTTPS. O.R.S.I. reads Tailscale's status to
learn this computer's name and never changes its settings.

Set it up once:

1. Set a web password in General settings and turn on **Phone access**.
2. Run `tailscale serve --bg 47615`. `tailscale serve reset` removes all Serve settings again.
3. Open the address shown in the settings on the phone and sign in.

`app/session/page` is what a browser opens. It is described in [Phase 05](phase-05-phone-interface.md).

| Request | Purpose |
| --- | --- |
| `POST /api/sign-in`, `POST /api/sign-out` | Start and end one browser's session |
| `GET /api/snapshot` | Threads, the settings that apply, and the cursor |
| `GET /api/events` | Server-sent events after a cursor. Rejoins with `Last-Event-ID` |
| `GET /api/threads/{id}/messages` | Saved messages, a page at a time |
| `GET /api/threads/{id}/pictures/{id}` | One picture of a message that was read, reduced or with `?full=1` |
| `POST /api/messages` | `start`, with the IDs of uploaded files |
| `POST /api/files`, `POST /api/files/{id}/drop` | Send one file ahead of its message, or take it back |
| `POST /api/transcriptions` | The words of one recording |
| `/api/voice` (WebSocket) | A Live conversation: sound as binary messages, everything else as JSON |
| `POST /api/model` | `choose` |
| `POST /api/threads/{id}/guidance` | `guide` |
| `POST /api/threads/{id}/cancel`, `POST /api/threads/{id}/decision` | `cancel` and `decide` |

- **Sign-in:** being on the private network is not enough. The web password is separate from the profile
  password and has at least 12 characters. Only a salted Argon2id value is saved, inside the profile.
- **Guessing:** five free attempts per device, then a wait that doubles from 15 seconds to 15 minutes, and
  50 attempts in 15 minutes for all devices together.
- **Signed-in browsers:** at most 20, in RAM only. They end after 24 hours without use or after 7 days. An open
  event stream doesn't count as use. A new password, turning access off, **Sign out everywhere**, a lock,
  a profile switch or a quit ends them all and closes their streams.
- **Cookie:** random, `Secure`, `HttpOnly`, `SameSite=Strict` and tied to the exact address.
- **Other websites:** only the loopback names and this computer's own Tailscale name are answered. Changes need the
  exact `Origin`, and so does the voice connection. Requests without a Tailscale user, such as those from the public internet
  through Funnel, are refused.
- **Permissions:** a signed-in browser can do what the Desktop window allows, including approving operations. If
  **Tool execution approval** is off, its requests run without a review too.
- **Only on the Desktop:** the web password, the switch, provider keys, and unlocking the profile.

Temporary chats are not part of the session API. They stay in the Desktop window.

Known limits:

- Use from a phone doesn't postpone the idle lock, so a lock can interrupt it.
- Someone on the private network can use up the 50 shared attempts and delay new sign-ins. Browsers that are
  already signed in keep working.
- While O.R.S.I. is closed, another program on this computer could use the same port and imitate the page. If the
  port is taken when access starts, the settings say so.
- Restricted Local launch has no phone access.

## Step 3: guidance while a run is working

The message box stays usable while O.R.S.I. works, on the Desktop and on the phone page. What you send then is
added to the current run and doesn't start another one.

- **When it is read:** right before the next model request. A step that is already running finishes first.
- **What stays:** the original request, finished steps, checkpoints and the review setting. Guidance follows the request
  and never replaces it. It also decides whether tests were asked for: the newest word counts.
- **States:** `waiting`, `delivered` or `undelivered`. Text that wasn't read when the run finished, failed or was
  stopped returns to the message box that sent it, and is never carried over to another run. Other clients see that
  it wasn't delivered until the next run of that thread.
- **Saved with the request:** later messages, summaries, memory and a run resumed after a restart include what was read.
- **Reviews:** guidance never answers a review. A review that opens while you type doesn't take the keyboard, so an
  Enter meant for the message box can't approve it.
- **Limits:** up to 4,000 characters and ten waiting messages. No commands, files or skills. Text that looks like a
  password or key is refused in Cloud mode. Replies without steps, such as small talk and images, don't take guidance,
  and tasks started by voice take changes by voice.

New texts are in English only until the translations are updated.

## Verification

### Step 3

On 26 December 2026, with synthetic data and no provider: 30 cases in `tests/test_run_guidance.py`. They use the real task
runtime, stores, window, session host and web server, and cover late, repeated, refused and undelivered guidance, a stopped
and a failed run, compaction, a restart, a review that opens while typing, and an older checkpoint that can't continue.

As a check of the tests, 21 safeguards were changed one at a time, and all changes were noticed. The page was tried in a
browser at phone size: sending, a lost connection right after sending, Stop, and unread text returning in order.

Of 121 related modules, `test_gui_language` and `test_hungarian_ui` fail in the same 48 cases as on `main`. Two cases of
`test_skill_settings_ui` ran into a time limit with six modules running at once and passed alone.

### Step 2

On 26 December 2026, with a synthetic password and data and no provider: 22 cases in `tests/test_web_access.py`.
They use real loopback connections and cover missing, wrong and expired sign-ins, guessing, foreign addresses and
origins, Funnel requests, malformed requests, rejoining after a cursor, repeated messages, stale reviews, sign-out,
a new password, a real profile lock and a taken port. The page was tried in a browser at phone size: sign-in, a live
reply, Stop and an approval.

As a check of the tests, 19 safeguards were removed one at a time. 18 removals were noticed. The other is the exclusive
port flag, where Windows already refused a second program without it.

33 of 35 related modules passed. `test_gui_language` and `test_hungarian_ui` fail in the same 48 cases on
`main`. The requests through Tailscale used the headers that Serve is documented to send.
It was then tried by hand from a phone through Tailscale Serve and worked.

### Step 1

On 26 December 2026, with synthetic data and no provider: 13 cases in `tests/test_session_host.py`,
passed in each of three runs. They call from another thread and cover replay, gaps, repeated requests,
stale and competing decisions, expiry, cancellation, a real profile lock and a busy application.

153 of 158 related modules passed. The other five:

- `test_default_14b_context`: the two accepted Phase 00 cases.
- `test_completion_scenarios`, `test_office_preview` and `test_progress_layout`: one case each failed with
  eight modules running at once and passed alone.
- `test_skill_settings_ui`: its 15-second worker limit ran out in three of four single runs, and in three
  of three on an unchanged copy of `main`.

`test_vault_controls`, the interface translation modules and `test_startup_splash` were not run.
