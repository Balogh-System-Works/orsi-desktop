# Architecture

- app/main.py and app/startup.py initialize the Windows Qt application, choose the installation root, and compose the selected model backend and conversation runtime. The launcher and portable packaging scripts keep app dependencies under the installation directory.
- app/conversation/ owns conversation state, attachments, history, source selection, and context compaction. A cloud connection and project folder are part of the authority used to decide which sources can be reused. /sources scopes one request to its submitted text and selected attachments.
- app/orchestration/ and app/task_engine/ track work, tool results, recovery, and completion evidence. app/capabilities/ registers the available operations. app/execution/ and app/security/ enforce prepared-operation approvals and access policy on the host side of the model boundary.
- app/inference/ contains OpenAI Responses and optional local GGUF adapters. Model definitions and settings are versioned in config/. Connected models and provider requests depend on the account and selected mode.
- app/vault/ manages profile creation, encrypted storage, credentials, history, and backups. app/portable/ manages installation identity and development tooling. Runtime state and personal data are created locally.
- app/ui/ provides the Qt desktop, themes, model and personality controls, and approval prompts. app/voice/ handles press-to-talk, audio and opt-in Live sessions. app/runtime/skills/ handles explicit selection and import of compatible instruction packages.

## Desktop workstation lifetime

DesktopInstance admits one owner per installation before profile startup.
The user-only activation channel accepts no commands or profile data.
ProfileApplication owns the Windows tray and the active WorkstationRuntime
in the same Qt process. The runtime keeps the conversation service, engine,
turn worker, thread, progress and current review across window closes.
MainWindow stays cached to render changes and preserve drafts. Showing it
again requires no model request, service reconstruction or settings reload.

ConversationService and its AgentRuntime retain cancellation, permission and
approval authority. Session revocation stops, drains and clears old consumers
before the next profile can supply work. Quit and approved update restart
use asynchronous shutdown while Qt continues delivering worker completions.
The installation lock is released after profile shutdown. See
[background operation](docs/getting-started.md#use-desktop-in-the-background).

## Verification before an agent reply

The [completion check](app/orchestration/verification_gate.py) runs before the
agent runtime accepts a final reply. It derives requirements from the current
request, structured file operations and recognizable shell saves. It matches
project checks to changed paths and counts document assessments by file and
revision. Later changes can invalidate receipts. Shell output and assistant
claims cannot waive a check.

The model gets two corrections without progress, up to six in total. Completing
a missing check or increasing assessed page coverage renews the short allowance.
An unfinished reply lists recorded file operations and outstanding checks.
Structured writes to verification or test reports in TXT or Markdown preserve
code checks. General shell commands can invalidate earlier evidence, so the
runtime warns at that point. Explicit user skips apply to their requested scope.
A mandatory check that is blocked or records a failure produces an unfinished
handoff from local receipts. The proposed answer is withheld. A successful
gate allows a response with unknown fulfillment. It cannot certify semantic
correctness. The [Desktop completion investigation](docs/completion-integrity.md)
covers the decision rules, checkpoint state, diagnostics and reproduction.

Scope recognition uses English request patterns and observed operations. Opaque
scripts can hide output paths, and an unnamed format cannot distinguish multiple
files of that format. Ordinary chat does not use this agent completion check.

## Document support

The Windows source bootstrap provisions a pinned application-local LibreOffice
image independently of Python. The approved `project.inspect` document path
uses up to six short-lived, job-owned workers for DOCX, PPTX and XLSX. Each
worker exports a private copy and passes the PDF to the existing Qt renderer.
The [Office preview guide](docs/office-preview.md) describes setup, repair,
calculation evidence and trust limits.

The app can read supported Office file formats as attachments using general parsers. The retired Office MCP implementation and registrations are absent. Compatibility readers can still display historical Office receipts locally and omit retired arguments and results from provider history. [Security architecture](docs/security-architecture.md).
