# Phase 04: session API

Status: the first of three steps is done. There is no network listener yet.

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
| `start` | Sends one message to a thread, or opens a new one with the folder and model of the thread shown on the Desktop. The visible thread and unsent drafts stay as they are |
| `cancel` | Stops exactly the named run |
| `decide` | Answers exactly the named review through the Desktop's own approval panel. The first valid decision wins |

- **No duplicates:** each `start` carries a request ID. Repeating it returns the first result. The IDs
  live as long as the unlock, and a `start` from before a restart is refused.
- **Bounds:** 4,000 events and 4 million characters in RAM, never on disk. A slow reader only holds a
  cursor, so it can't delay the app or another reader. A lock or quit wakes readers and clears everything.
- **Stays on the Desktop:** unsent drafts are never listed. Entering a key, resuming a checkpoint, voice and
  skill selection need the window. A client that would need them gets a refusal.

## Next steps

2. Guidance while a run is working, delivered between tool batches and model requests, and reported
   as undelivered when it arrives too late.
3. HTTP commands and server-sent events on the loopback address, with a separate web credential,
   sign-in limits, origin and CSRF checks, session cookies, expiry and revocation. This also adds
   the settings a client may see.

## Verification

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
