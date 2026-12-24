# Desktop completion policy

> Historical. This policy was replaced by
> [How a Desktop run ends](completion-architecture.md). The gate and the test
> module described below no longer exist.

## Why the AtlasDB-style task stopped

At 3c8608c, a file extension or a phrase such as "create a web app" could
carry the same weight as a direct instruction to verify the result. The
runtime discarded the proposed answer when those inferred checks remained
open after its correction budget. That cost additional model calls even
when every tool operation had succeeded.

Two independent rules can produce the reported pattern.

- `app/agent/goals.py` conservatively marks existing receipts stale after
  general shell execution. Shell text cannot establish what files changed.
  Even a directory listing can trigger this rule.
- A structured write anywhere under the inspected project can invalidate
  browser evidence. The special handling for TEST_REPORT.md preserves test
  and build receipts. It does not prove that a running web app stayed the
  same. A report write alone cannot explain a stale sibling PDF.

The supplied handoff showed stale receipts and passing commands. It did
not identify the exact invalidating call. The original task was not replayed.
A fresh, synthetic scenario in
the former `tests/test_balanced_completion.py` reproduced the
outcome with real Chromium, PDF rendering, a file listing, two approved
commands and a final report. The broader receipt fixture also includes an
XLSX inspection. No AtlasDB code was executed or modified.

## Decision contract

`verification_gate.py` produced one
VerificationPlan from the current user request and ordered run receipts.
Only required gaps enter the correction budget. A blocked check takes
precedence over another pending check. The runtime keeps the evidence and
stops without requesting another model reply for an unresolvable blocker.

| Situation | Outcome |
| --- | --- |
| Create a PDF and an app, run the tests and build | Test and build remain required. An inferred UI or layout gap gets a disclosure above the first answer. |
| Create a workbook, assess one of two pages | Report the partial page count. No forced second review unless the user requested review. |
| Verify the workbook, check the website visually, or require all checks to pass | Missing current evidence still triggers the existing bounded correction path. A missing mandatory backend blocks immediately. |
| Denied operation, failed command or actual visual defect in scope | Preserve the failure and the work recorded so far. No qualified pass. |
| User skips a check | Retain the existing skip scope. No evidence is invented. |
| Pending or uncertain tool, cancellation, interrupted provider or unsafe resume | The existing runtime and RunStore guards still apply before a terminal reply can be published. |

`qualified` means the execution settled and the user gets the answer with
limits. The execution status is completed and fulfillment stays unknown.
VerificationSummary.has_limitations remains true even without an inspection
receipt. The host puts the limits first and keeps the model's narrative
separate. Native final text is not staged a second time for replay. Tool
receipts and provider accounting remain intact. Historical outcomes are
unchanged. No modification to Portable, approvals, thread scheduling,
storage location, tool authorization or paid service configuration is needed.

This is scoped English instruction recognition. Complex pronouns, phrasing in
other languages, hidden shell outputs and multiple unnamed artifacts can be
ambiguous. The harness does not fact-check arbitrary prose. The host disclosure
is authoritative for check coverage. A successful command only establishes
what that command tested. Stale evidence stays stale. The policy does not infer
that a shell command was read-only or that a document still matches from a
filename alone. It does not cap independent work before the proposed finish.

## Harness comparison

The local Codex source at 392ced7 was inspected read-only. In
`codex-rs/core/src/session/turn.rs` around lines 663–871, follow-up depends
on model activity and pending input, with explicit stop hooks at the
terminal boundary. `core/tests/suite/hooks.rs` covers repeated blocking hooks.
`core/tests/suite/pending_input.rs` separates queued mail from an injected
response that should reopen work. O.R.S.I. keeps its own approval and evidence
contracts and separates the reason to continue from reporting a limitation.

Public examples reviewed alongside the local checkout include the following.

- [Codex turn processing](https://github.com/openai/codex/blob/main/codex-rs/core/src/session/turn.rs) illustrates the separation of pending input from stop handling.
- [OpenCode prompt fixtures](https://github.com/anomalyco/opencode/blob/dev/packages/opencode/test/session/prompt.test.ts) exercise immediate stop, interrupted tools and tool-bearing responses.
- [Pi agent loop tests](https://github.com/earendil-works/pi/blob/main/packages/agent/test/agent-loop.test.ts) exercise ordered receipts and interruption during a batch.
- [Aider's edit loop](https://github.com/Aider-AI/aider/blob/main/aider/coders/base_coder.py) separates configured automatic testing from deciding to attempt a repair.
- [OpenAI Agents runner tests](https://github.com/openai/openai-agents-python/blob/main/tests/test_agent_runner.py) cover bounded turns and tool guardrails across continuation.
- [LangGraph return-direct tests](https://github.com/langchain-ai/langgraph/blob/main/libs/prebuilt/tests/test_react_agent.py) exercise tool-specific termination.
- [OpenHands finish action](https://github.com/OpenHands/software-agent-sdk/blob/main/openhands-sdk/openhands/sdk/tool/builtins/finish.py) carries an explicit user-facing finish message.
- [mini-SWE-agent limit tests](https://github.com/SWE-agent/mini-swe-agent/blob/main/tests/agents/test_default.py) account for failed attempts in cost and step budgets.

These are comparative examples. No third-party implementation was copied.

## Validation and reproduction

With the provisioned Desktop runtime and dependencies described in
CONTRIBUTING.md, run the focused module on Windows. Use a fresh directory
because pytest clears its base directory. The browser case requires permission
to inspect loopback listener ownership.

```powershell
$env:QT_QPA_PLATFORM = 'offscreen'
$base = Join-Path 'state' ('pytest-balanced-' + [guid]::NewGuid().ToString('N'))
& ./runtime/python/python.exe -I -B -c "import sys; sys.path.extend(['.','state/pytest-deps']); import pytest; sys.exit(pytest.main(sys.argv[1:]))" -p no:cacheprovider --basetemp $base tests/test_balanced_completion.py
```

The mixed delivery case uses a scripted model. Each run settled nine successful
tools. At 3c8608c the runtime asked for 12 replies and returned incomplete.
With the new policy it took 10 replies including the first final answer, saved
that answer with PDF and UI limits and made zero correction requests. A
duplicate command returned the same outcome. No paid model calls were used.
The comparison measures follow-up count in this scenario, not the price
or duration of the original task.

The assignment used 200 pytest cases including the expected baseline
failure, 35 passing focused cases, 147 passing regression cases and 17
passing final cases after adding disclosure for stale failures. The broader
run covered scoped completion, T3 orchestration, real renderers, approvals,
thread isolation, history, compaction and Portable source checks. It emitted
one existing Qt deprecation warning. The full repository suite was not run.
