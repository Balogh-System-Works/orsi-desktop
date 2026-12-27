# Architecture

- app/main.py and app/startup.py initialize the Windows Qt application, choose the installation root, and compose the selected model backend and conversation runtime. The launcher and portable packaging scripts keep app dependencies under the installation directory.
- app/conversation/ owns conversation state, attachments, history, source selection, and context compaction. A cloud connection and project folder are part of the authority used to decide which sources can be reused. /sources scopes one request to its submitted text and selected attachments.
- app/memory/ recalls the user's own statements from other saved chats. One in-memory index per unlocked profile is shared by all threads. Meaning vectors come from the same provider and key as the source chat and are saved without text. Lasting facts are noted from them in the background, one record per chat, and what the user forgets is recognized again without its text. Saved memories belong to no chat, and a running summary is derived from the facts. app/capabilities/memory_recall.py lets one conversation search earlier chats, including replies, and save or forget on the user's request. The Portable release does not contain it.
- app/vault/private_files.py keeps files that the user asked for privately as records of the encrypted profile. app/capabilities/private_files.py gives every thread separate tools for them, so a private name is never a host path. The tools stay listed when private storage is unavailable, and refuse with a reason, so that a private request does not end in an ordinary file. private.copy exists only next to filesystem.copy and uses its policy. Nothing here deletes or changes an original. A file over 64 MB is a small record that owns its parts. Unlock checks only the presence and size of these parts, and every read authenticates them.
- app/vault/temporary.py implements the profile storage interface in RAM. A temporary chat uses it for its conversation, attachments and run records.
- app/subscription/ runs models on a subscription through the vendor's own program. Codex supplies only the model. O.R.S.I. keeps the loop, tools, approvals and audit. Each conversation holds one Codex thread, and all conversations of a profile share one process. It is its own processing recipient and never falls back to another mode. Claude Code runs unmodified with its own loop and tools (app/orchestration/claude_run.py). It asks before every tool call, and each call goes through the same scope checks, approvals, journal and records as O.R.S.I.'s tools, under the names `claude.*`. These follow the switches and permission rules of their O.R.S.I. counterparts. Its process stays open between messages as long as the transcript only grows.
- app/session/ offers the same thread operations to clients other than the window: snapshot, ordered events, start, guide, cancel, approve and the choice of the Cloud model. Everything runs through the existing WorkstationRuntime. Its optional web server is off by default, listens on the loopback address only and needs its own sign-in. app/session/page/ is the phone interface it serves, in plain HTML, CSS and JavaScript without a build step.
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

## Verification and the final reply

The model decides when a run is finished. Verification never withholds its
final reply. The [completion report](app/orchestration/completion_report.py)
compares the request with the settled tool receipts. It puts failed checks
above the reply and gaps below it. It cannot reject or replace a reply, and
execution status stays separate from verification.

If the user asked for a check in plain words and no current result exists, the
runtime sends one reminder per run. The checkpoint records it, so a restart or
a later tool call cannot repeat it. Checks that nobody requested, denials and
missing tools never cause another model request.

Structured file edits show which code and UI checks are out of date. Documents
are compared with the inspected file. A shell command alone proves neither.
Request recognition uses English phrases.

See [How a run ends](docs/completion-architecture.md) for the component map,
decision tables, measurements and maintenance rules. Ordinary chat does not use
this report.

## Document support

The Windows source bootstrap provisions a pinned application-local LibreOffice
image independently of Python. The approved `project.inspect` document path
uses up to six short-lived, job-owned workers for DOCX, PPTX and XLSX. Each
worker exports a private copy and passes the PDF to the existing Qt renderer.
The [Office preview guide](docs/office-preview.md) describes setup, repair,
calculation evidence and trust limits.

The app can read supported Office file formats as attachments using general parsers. The retired Office MCP implementation and registrations are absent. Compatibility readers can still display historical Office receipts locally and omit retired arguments and results from provider history. [Security architecture](docs/security-architecture.md).
