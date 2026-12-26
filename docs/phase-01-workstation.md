# Phase 00 verification and Phase 01 workstation progress

## Baseline and scope

Started with one clean checkout on main at 978ebc0d73c09827964df748444fab075170c30b,
zero commits ahead or behind the local origin/main ref. No other local branches or
worktrees. Requested isolation is codex/phase-01-shared-runtime in that same checkout.
Keep for review. No merge, push, tag or release.

- Annotated portable-v1.0.0 resolves to afff027dff93a0eaec1c0efbe8beaaf65dcca838.
  Its annotation records ThinkPad functional and voice acceptance for Node 004.
  recovery/desktop-pre-phase-00 resolves to c757f60f612e90d488b2890c9080e7d1bab6a129.
  Recovery is an ancestor of the current main.
- Recomputed the sorted JSON inventory of 894 tagged Git blobs using SHA-256,
  with CRLF for .cmd only. It matches frozen_source.SOURCE_SHA256 (e81e16bc…).
  The project dependency lock matches PROJECT_LOCK_SHA256 after LF normalization.
  Tagged launcher, bootstrap, runtime verifier and updater match the Desktop baseline.
  Pinned export rejects changed application bytes and has no Desktop fallback.
  Node and package manifests block in-app updates before fetch.
- Reused CPython 3.12.16, Qt 6.12.1 and separate pytest 8.4.2 dependencies.
  The installed runtime passed the launcher's read-only inventory check. No repair,
  online provisioning, private archive access or second machine run. A new node
  requires at least 5 GiB free per setup guidance, beyond the task scratch limit.
- Test budget 200 executions. The first 56 attempts included 47 fixture errors
  because the parent of the pytest scratch path was missing. Created state/phase01
  solely for disposable synthetic tests (expected well under 1 GiB).
  Repeated all 56 on unchanged main. 54 passed, two failed at
  test_privacy_security.py line 596 for both backup choices, missing audit
  record before restoration. User explicitly accepted these two baseline failures
  for Phase 01. Keep tests and assertions unchanged. Reserve 56 for comparison
  and at most 32 additional cases including reruns and live checks.

## Implementation plan

1. Keep DesktopInstance as the sole process admission gate per canonical install
   root. It already holds a lock and a user-only local activation channel before
   profile composition. Keep configuration in startup.build_application and
   ProfileManager. ConversationService owns its cancellation source and durable
   settlement. AgentRuntime extends ToolHost, which owns exact operation review.
2. Extract turn ownership from MainWindow into an application-owned session
   object with the existing service and inference engine, worker, thread,
   identity, partial text, progress, approval routing and cancellation. Scope
   this state to one profile generation. Keep the Qt view cached for drafts,
   rendering and voice UI. No reconstructed requests or secondary settings.
3. Reuse WindowsNotifications for a single persistent Shell icon. Route Open,
   notification activation and repeat launches to the current view. Make
   sign-in opt-in per installation. Ordinary close hides the view, stopping
   microphone capture while preserving admitted work. Preserve a safe exit
   without a working tray. Keep explicit quit and approved maintenance on the
   asynchronous close path, waiting for backend and Qt workers before Qt exits.
4. Preserve session revocation, drain then clear on switch or lock. Keep idle
   locking active while hidden and prevent retired callbacks or notifications
   from restoring private content. Handle quit during unlock and reentrant close.
5. Exercise real Qt and native Windows paths with synthetic data, deterministic
   inference and local-only operations. Check pending and late approvals, run
   identity, cancellation, hidden idle lock, profile switch, shutdown, startup
   isolation, duplicate activation, capabilities and unchanged Portable pins.
   Compare the same baseline set, verify cleanup and record outstanding checks.

No daemon, independent threads, persistent memory, network API or browser client.

## Implementation checkpoint

ProfileApplication retains one WorkstationRuntime per active generation. The
worker runs on a runtime-owned QThread, while the cached view renders updates.
The native Shell icon survives profile replacement and supplies the notification
backend. Sign-in is opt-in. The first native Windows integration check passed
with actual Shell registration, a second Python process invoking app.main,
menu keyboard actions, streaming, shutdown and cancellation. The first Qt
test iterations exposed an incomplete streaming fixture, the optional follow-up
inference pass and approval focus after a hidden arrival.

The streaming fixture now advertises streaming. The single-request check
explicitly turns off the existing optional follow-up feature and still checks
exactly one request. Qt sometimes retained native focus without reactivating
widget shortcuts on the second reopen. Activation now restores the widget
only when its own native handle already has focus. Enter accepted the original
prepared operation on both Qt platforms. The Qt 6.12.1 fallback emits a
setActiveWindow deprecation warning. Recheck it when upgrading Qt.

## Final evidence

| Verification | Before | After |
| --- | --- | --- |
| Same focused Windows regression selection | 54 passed, 2 accepted failures | 54 passed, same two failures at the same line |
| Offscreen workstation cases plus existing two-worker semantic progress case | New selection | 9 passed |
| Windows Qt native tray and keyboard approval cases | New selection | 2 passed |

197 pytest executions including fixture errors, parameterizations, development
runs and reruns. This comprises 56 initial attempts, 56 baseline cases, 18
development executions, 56 comparison cases, 9 offscreen checks and 2 native
checks. No full suite. Separate read-only runtime inventory check passed.

The matched selection includes all desktop instance, application shutdown
and frozen-source cases. Targeted coverage includes launcher and relocation,
resource inventory, ZIP and manifest update rejection, simulated updates
from both supported origins, maintenance shutdown, the two legacy failures,
manual approval, expiry, cancellation and changed targets, unfinished unlock,
DOCX/PPTX/XLSX/PDF extraction, multiple attachments, workspace switching,
transcription revocation, voice skill selection and native notification cleanup.

To reproduce the new checks, follow CONTRIBUTING.md with a fresh temporary
directory per run. Use QT_QPA_PLATFORM=offscreen for test_workstation.py
excluding native_tray, plus test_semantic_progress.py's
test_two_workers_keep_raw_details_separate_and_deliver_phases_on_gui_thread.
Use QT_QPA_PLATFORM=windows on a desktop with Explorer for
test_native_tray_and_second_application and
test_pending_approval_retains_exact_operation.

The native test ran the real Qt event loop and Windows Shell icon against
a disposable profile. A second process called app.main for the same root.
The first process retained its worker and preview. Injected Windows context
menu messages and keyboard input exercised Open and Quit, including worker
drain, profile release and icon removal. The approval case used the Windows
Qt platform, an isolated tray substitute, real AgentRuntime, scripted model
and a real prepared file write inside the temporary directory. The file stayed
absent through two reattachments and the decision was consumed once.

## Files and handoff

- app/main.py and app/ui/instance.py enable persistence at Desktop startup
  and share the existing canonical installation identifier.
- app/ui/profile_application.py and app/ui/main_window.py separate view
  detachment from shutdown, protect locked transitions and preserve update
  restart. app/ui/workstation.py owns the profile-scoped execution state.
- app/ui/workstation_tray.py, app/ui/windows_notifications.py and
  app/ui/notifications.py share the existing native notification handle,
  add the menu and manage only the selected installation's sign-in entry.
- tests/test_workstation.py covers the new boundaries. ARCHITECTURE.md and
  docs/getting-started.md describe ownership and safe operation.
- No Portable, packaging, security, provider, vault or existing test changes.
  No new network listener, profile copy, settings replica or persisted prompt.

Phase 02 design can proceed from this baseline. The current runtime deliberately
admits one conversation worker, and the cached window still owns presentation,
drafts and auxiliary UI workers. Before concurrency, isolate per-thread context,
approval routing, cancellation and resource conflicts.

Manual release checks remain for an actual Windows sign-out and sign-in with
an opted-in launcher, Explorer restart, sleep and resume, microphone and Live
hardware, and a real provider session. Registry changes were tested in memory.
The test did not enable auto-start on this machine. Full online Portable
redeployment and hardware requalification remain outside this offline check.

On 26 December 2026 the product owner reported that the hands-on checks passed:
sleep and resume, Windows sign-in, microphone and Live voice while switching and
locking, and several threads with a real provider. No test output was recorded.

The disposable state/phase01 tree was checked for unexpected entries and
links, removed in full and verified absent. Keep the implementation branch
in the existing checkout for review. Main and the original tags are unchanged.

## Matched regression selection

Each entry uses the test module suffix after tests/test_ and before .py,
followed by its pytest selector where applicable. Bare modules ran in full.

- `desktop_instance`
- `application_shutdown`
- `portable_frozen_source`
- `portable_deployment::test_real_application_resource_inventory_is_complete`
- `public_bootstrap::test_relocated_runtime_tolerates_timestamp_only_changes`
- `public_bootstrap::test_gui_launcher_runs_bootstrap_without_a_visible_console`
- `desktop_update::test_zip_never_starts_git`
- `desktop_update::test_local_blockers_never_fetch[NODE_MANIFEST.json-unavailable]`
- `desktop_update::test_local_blockers_never_fetch[PACKAGE_MANIFEST.json-unavailable]`
- `desktop_update::test_maintenance_starts_only_after_clean_shutdown`
- `desktop_update::test_preview_apply_and_preserve_profile`
- `privacy_security::test_delete_archive_cascades_run_nodes_and_handles_managed_backup_choice`
- `inline_approvals::test_keyboard_review_is_inline_preserves_draft_and_resolves_once`
- `inline_approvals::test_cancellation_and_stale_approval_restore_the_composer`
- `inline_approvals::test_review_shows_time_remaining_and_closes_on_expiry`
- `tool_approval_preferences::test_disabling_review_does_not_accept_a_request_already_being_reviewed`
- `tool_approval_preferences::test_automatic_write_still_refuses_a_target_changed_after_preparation`
- `profile_login::test_close_cancels_unlock_before_profile_is_published`
- `attachment_processing::test_docx_paragraphs_runs_tabs_and_table_text`
- `attachment_processing::test_pptx_uses_presentation_order_and_includes_notes`
- `attachment_processing::test_xlsx_preserves_sheet_names_coordinates_values_and_formulas`
- `attachment_processing::test_pdf_text_is_extracted_with_explicit_visual_limitations`
- `attachment_composer::test_cloud_picker_accepts_multiple_in_order_without_small_cap`
- `workspace_switch_settings::test_workspace_switch_preserves_chat_on_reload`
- `workspace_switch_settings::test_workspace_switch_keeps_old_media_without_reusing_it`
- `ptt_ui::test_profile_lock_cancels_and_drains_cloud_transcription`
- `ptt_ui::test_spoken_skill_uses_the_installed_copy_on_first_send`
- `notifications::test_native_delivery_suppresses_system_chime_click_and_cleanup`
