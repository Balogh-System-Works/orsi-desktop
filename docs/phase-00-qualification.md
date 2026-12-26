# Phase 00 qualification

Recheck of 26 December 2026 on `fix/phase-00-qualification`, from `main` at
`5a95fd7`. It covers the accepted tag, a clean online deployment, update
isolation and the remaining legacy test failures.

Status: closed on 26 December 2026. The development-machine checks passed. The
fresh Portable node did not work on the ThinkPad, and the product owner accepted
that result because the Portable architecture will be reworked.

## Portable

| Check | Result |
| --- | --- |
| Annotated `portable-v1.0.0` resolves to `afff027dff93a0eaec1c0efbe8beaaf65dcca838` | Passed |
| Clean online deployment from the pinned public source, without profile or models | Passed. 22,438 files verified and then reverified against the accepted inventory |
| Deployed node uses its own Python, makes no connection attempt, refuses to deploy another node | Passed |
| 20 application files added to Desktop later are absent from the node | Passed |
| `test_portable_deployment`, `test_portable_frozen_source`, `test_desktop_update` | Passed |
| Portable node on the ThinkPad, checked by the product owner | Failed. Accepted, cause not investigated |

`tests/deployed_node_probe.py` did not run. It needs a node deployed with a
prepared synthetic profile. The tag annotation records an earlier ThinkPad
acceptance of Node 004. The current failure is not explained by these checks, and
Desktop still deploys the same pinned release.

## Application fixes

- `app/inference/llama_server_backend.py` rejected the tool catalog for local
  models, because shared JSON-schema definitions and array limits were unknown
  to its projection. Local references are now resolved in place. External,
  missing and cyclic references and unknown keywords are still refused. The
  app validates array limits itself. Verified against every shipped tool, not
  against a running llama-server. Portable v1.0.0 contains the same defect.
- `app/orchestration/runtime.py` sent a second request when a cut-off reply also
  proposed an unsupported call, and lost the first reply's usage record. A
  cut-off reply now ends as incomplete.

## Legacy tests

Most failures described behavior that had already changed before the public
repository started. Expectations were updated only after checking the current
code or its history. No test was skipped or marked as an expected failure.

These tests were removed because the interface they exercised no longer exists:

- `test_agent_runtime`: two `required_calls` cases and the `run_conversation`
  provider-detail case.
- `test_agent_mode_limits`: the seeded-call budget case.
- `test_phase9_target_resolver`: confirmation after an extensionless lookup.

These now assert different behavior and deserve attention in review:

- A repeated identical call no longer ends the turn. The
  `repeated_call` and semantic-correction stops do not occur.
- Reads are proven by retained tool results. The crash journal holds changes only.
- After a failed filename lookup, the model's answer stands without a guess.
- A failed attachment count is not retried.
- An implicit image edit needs the current image task.
- With compaction off, the runtime forwards a large result unchanged.
- Live voice announces that input is needed, without speaking the reason.

## Remaining failures

| Tests | Cause |
| --- | --- |
| 3 cases in `test_voice_orb` | The website images they compare with were never in this repository |
| 48 cases in `test_gui_language` and `test_hungarian_ui` | 175 interface strings have no entry in the language catalogs, and 18 entries are stale |
| 2 cases in `test_default_14b_context` | With at least 14 GB of free GPU memory the default local model reserves 4,096 output tokens. By the fallback estimate a simple tool question then needs 16,989 of 16,384 tokens. Needs a real local model to settle |

Nine modules import `psutil`, which `packaging/public-test.lock` does not
provide. They pass once it is available.

### Tests removed with their missing tools

Some tests checked scripts, or a `python-coder` skill package, that were never in
this repository. The application does not refer to them. On 26 December 2026 the
product owner asked for these leftovers to be removed:

- Nine whole modules: `test_python_coder_skill`, `test_python_coder_host`,
  `test_complaint_replay_contract`, `test_context_acceptance_gate`,
  `test_image_generation_live_gate`, `test_live_qualification`,
  `test_simple_skill_compatibility`, `test_skill_reference_qualification_v1` and
  `test_windows_frame`.
- The dead cases in `test_coding_guidance`, `test_tasteskill_compatibility` and
  `test_openai_qualification`. Their working cases remain, except the release-gate
  cases that covered the modules below.
- `app/infrastructure/qualification.py` and `openai_qualification.py`, which
  nothing in the application used.

## Findings not changed here

- `max_identical_calls` was configurable but unused, and the shipped step limits
  are empty. A model that repeated a failing call stopped only at the
  conversation-size limit. Changed after this qualification: see
  [Repeated failures](completion-architecture.md#repeated-failures).
- `project_verification.py` can replace an accurate inspection result with a
  general failure when Windows still holds a file in its temporary folder.
  Seen only under heavy load.

## Accepted

On 26 December 2026 the product owner accepted the 48 translation cases
and the three voice orb cases. Translating the 175 strings is later work. The
ThinkPad failure is accepted until the Portable rework, which needs its own
qualification.

## Deferred with local models

On 26 December 2026 the product owner put local-model development on hold until
the cloud architecture is satisfactory. Local models will then mainly be a
Portable feature. These items wait for that work and do not block Phase 00:

- A Portable maintenance release with the local tool-catalog fix. Until then,
  local models in Portable v1.0.0 cannot use tools.
- A check of that fix against a running llama-server.
- The two failing default-model cases in `test_default_14b_context`.

## Verification scope

The review ran 308 test modules once, some in parallel, then repeated load-related
failures separately and reran every changed module. This was a one-time exception
to the focused-test policy, needed to account for all legacy failures. Six modules
that need live services, online provisioning or Office runtimes were excluded.
All data was synthetic, and no provider received a request.
