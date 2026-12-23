# Desktop artifact verification review

## Outcome

Desktop can render PDF pages directly, keep an inspection tied to the source revision, and test visible changes after wheel input. A managed preview now refuses an occupied port before navigating. The existing scoped completion flow still allows an honest finish with failed checks, unavailable capabilities or incomplete review.

Real DOCX and PPTX layout quality remains unverified on this machine. Microsoft Word failed the isolated open probe. No supported headless Office converter was installed. The Office tests establish structural reopening, failure reporting and the handoff from a simulated exporter to the real page renderer.

## Investigation and reproduction

The previous read-only concurrent execution investigation and this checkout both referenced Desktop `3ede72aee2fd8bfbbc9a12adb2ba02619d4cc094`. The available evidence does not establish that concurrency caused the original benchmark failures.

| Finding | Evidence and limits |
| --- | --- |
| Missing PDF viewer | The installed Chromium headless shell reported `navigator.pdfViewerEnabled == false` and zero plugins. The previous inspector only offered browser and desktop targets. The documented PDF tools covered generation and text extraction. The Research script instead imported a project-local `pypdfium2` and made a gallery. Its rendered images alone cannot establish review. |
| Wrong preview attribution | With a synthetic HTTP listener already on the requested port, the previous worker launched a competing server, navigated to the unrelated listener and returned a passing result with its title. Navigation success bypassed the server-exit check. |
| Missing document | A deliberately wrong path to an existing PDF returned HTTP 404. The previous worker treated the error page as a completed inspection with failed checks. Python's static server uses the approved working directory by default. A wrong root, stale URL, premature cleanup, port reuse or path encoding could explain a historical miss. The original request and listener identity were insufficient to select one cause. |
| Word | The active product has no Office MCP renderer. General execution permits agent-written conversions. A fresh, hidden, job-owned Word process opened its own blank window. Opening a synthetic DOCX returned null with positional and named read-only arguments. The document count stayed at one, even after a readiness delay. Another probe timed out. The active document did not match the requested file in a direct-launch probe, and synthetic export failed. No evidence isolates a lock, an Office configuration problem or simultaneous conversion as the cause. |
| Zoom | The existing scroll assertion measures scroll offset. A camera can change while scroll offset stays fixed. The previous Solar record lacked a wheel test. A synthetic overlay intercepted input. The original Solar application was not requalified. |
| Cleanup | Cancelling an owned browser terminated the listener but left Playwright profile and artifact directories in the inherited temporary location. Routing the worker's temporary paths into the per-inspection directory eliminated that residue in the cancellation test. |

## How to use the checks

- For a PDF, call `project.inspect` with `kind="document"`, the exact file as `project_path` and, for example, `pages=[1,2]`. Page numbers start at one. Omission selects page one. The tool allows five distinct pages, 64 MiB input and 8 MiB combined PNG data per call. The existing width and height bounds control the rendered area. Reduce the batch size or dimensions if necessary.
- Read the actual page count, check the selected page images and use `project.assess` for each delivered image. Continue in separate batches. A render pass covers the requested pages only. The next batch retires earlier document pixels while retaining receipts and assessments. The evidence counts distinct assessed pages for the same path and SHA-256. A defect counts as an assessment and remains a finding. Reinspect the final file after editing.
- For DOCX and PPTX the same call reopens the package. When standard installed LibreOffice is available, a disposable headless profile exports a private copy to PDF. The renderer checks slide count against exported pages. Linked, marked or unsupported active packages can be refused. A missing engine, missing export or failed open leaves layout unverified. Never substitute an active Word document or a neighboring PDF. This change does not install software or automate interactive Office sessions.
- For XLSX keep structural reopening, formula presence, correctness against expected values, actual spreadsheet-engine recalculation and visual formatting separate. Reading expressions or cached values with openpyxl establishes no fresh calculation. This change adds guidance only for XLSX.
- For static HTML, select the directory containing the entry point, encode the relative URL path and use a free matching loopback port with the managed server arguments. For a 404 check the root, path and file lifetime. A separately managed URL has unconfirmed ownership. Verify source identity separately.
- For zoom, take a named canvas checkpoint, dispatch `wheel` with an exact selector and nonzero amount, then assert `pixels_changed` against the original checkpoint. Check a meaningful readout or inspect scale. Reverse the wheel and exercise reset with `pixels_same` when the scene is deterministic. A moving scene can change pixels independently of zoom. No-screenshot checks can use a visible readout. Page loading, JS errors, input dispatch, assertions and appearance are separate evidence.

## Implementation and file inventory

| File | Change |
| --- | --- |
| `app/capabilities/project_verification.py` | Document target and revision binding, page bounds and capture validation, call-specific image storage, temporary environment, wheel and checkpoint schema and guidance. |
| `app/runtime/document_inspection.py` | In-memory Qt page rendering, structural Office checks, optional isolated conversion and failure categories. |
| `app/runtime/preview_listener.py` | Windows listener PID lookup for both address families and membership checks for server children in the inspection job. |
| `app/runtime/inspection_worker.py` | Startup, navigation, HTTP and viewer errors, entry digest, ownership checks, targeted wheel input and cropped viewport comparisons. |
| `app/agent/goals.py` | Revision and scenario attribution, stale observations after a changed revision is observed. |
| `app/agent/inspection_images.py` | Page labels, revision-aware evidence, bounded page delivery and prior pixel removal. |
| `app/agent/verification_summary.py` | Page coverage, exclusion and preview ownership metadata. Failed and unavailable checks stay distinct. |
| `app/agent/repair_loop.py` | Document checks cannot initiate browser repair prerequisites. |
| `app/capabilities/shell_run.py` | Scoped document and workbook guidance. |
| `app/inference/openai_tools.py` | Accept missing page selection in historical inspection calls while preserving original replay bytes and strict live decoding. |
| `app/orchestration/runtime.py` | Pass the current transcript to the existing image attachment helper for bounded page retention. No dispatch, retry, continuation or scheduling changes. |
| `tests/test_artifact_verification.py` | Synthetic artifact, ownership, cancellation, recovery, replay and evidence cases. |
| `docs/artifact-verification.md` | This review record. |

## Dependency and privacy assessment

The pinned Desktop runtime already includes PySide6_Pdf 6.12.1.140. [Qt PDF](https://doc.qt.io/qt-6/qtpdf-index.html) uses PDFium and offers LGPLv3 licensing. The installed binding metadata lists LGPL-3.0-only or GPL alternatives. Existing distribution notices and license obligations remain in place. No new package, bundled binary, license selection or distribution change was made. Neither PyMuPDF nor a project-specific PDFium installation is needed. The test harness reused the local pytest dependencies and an installed psutil 7.2.2 for older test imports.

The same execute permission, exact-call approval, workspace and protected-path policy, cancellation token and Windows process job apply. The opened file identity is checked against the approved target. Rendering checks the source digest again before successful return. PDF inspection needs no local HTTP service. Office conversion uses temporary files. Rendered PNGs use the existing bounded pipe and in-memory image channel. Saved metadata can contain opaque image IDs, hashes and assessments. A selected Cloud model can receive approved page images under the same recipient rules as screenshots. No live provider request was made.

Windows listener checks require permission to query the TCP owner table. An unavailable lookup fails closed for managed previews. The checks are point-in-time observations. They do not authenticate an external service. The browser entry hash covers the initial response, not every dynamic asset. The existing frozen-source check remains separate. Revision invalidation follows observed changes and subsequent inspections. There is no background file watcher. Scripted assessments verify evidence handling only. Real model judgment, live Three.js behavior, Office layout fidelity, physical Portable deployment and online services remain outside the verified results.

## Verification record

Used Windows, the application Python runtime, synthetic local files, managed Chromium, scripted responses and offscreen Qt. No full suite, live provider, paid benchmark or installation. All **134 distinct pytest cases** passed on their latest execution across focused runs. **175 pytest executions** included 167 passes and eight failed attempts. The assignment stayed under 200 including baseline probes and retries.

| Selection | Executions | Result |
| --- | ---: | --- |
| Initial description, replay and browser checks | 7 | Three passes. Two failures exposed the tool description limit. Two more exposed sandbox denial of Windows listener queries. Corrected the description and ran with native Windows access. |
| Existing regression selection | 93 | All passed. Two existing Qt focus deprecation warnings. |
| Initial document checks | 12 | Eleven passed. The converter filter blocked a standard PPTX printer settings component. Allowed the specific printer settings naming pattern and reran. |
| Browser cases and conversion rerun | 8 | All passed. |
| Six shared-executor browser runs | 1 | Passed. |
| Combined document, browser, evidence and recovery selection | 38 | Thirty-five passed. Three delivery failures exposed a local variable collision while retiring previous images. |
| Corrected delivery tests | 3 | All passed. |
| History, batch bounds, missing export, external reference and screenshot exclusion | 5 | All passed. |
| Final page, ownership and concurrent run checks | 8 | All passed. |

The 93 existing cases covered parallel web operations (8), frozen source (14), scoped completion (21), shell cleanup (2), inspection follow-through (15), thread switching, approvals, cancellation, independent writes, queueing and the pin (5), shared-directory reservations and native command overlap (14), and visual hardening (14). Ten additional distinct existing cases covered resource limits, checkpoint history, screenshot transport and compaction. The new module contributed 31 cases. Separate preliminary probes included the isolated Word attempts. One proposed probe using a fixed profile filename was rejected before execution and was replaced by a disposable fixture.

Six browser sessions used one shared executor and separate runtimes, run records, calls, preview processes and screenshot hashes. One raised both JavaScript and console errors. Only its evidence failed. Seven document workers reached a rendezvous in independent jobs and scratch directories. One was cancelled and six returned distinct source and image digests. Cleanup and image ownership were checked. Separate browser fixtures exercised wrong roots, missing paths, stale URLs, startup failure, unrelated listeners, child listeners, encoded filenames, cancellation, working and broken zoom, obstruction, reversal and reset.

The Office tests used real synthetic OOXML packages and simulated external conversion. They exercised isolated simultaneous exports, failure and unavailable cases, source revision attribution, slide count and real Qt rasterization. No successful native Word, PowerPoint or LibreOffice export is claimed.

## Git and Portable disposition

Started clean on local `main`, aligned with local `origin/main` at `3ede72aee2fd8bfbbc9a12adb2ba02619d4cc094`. The original checkout is the sole registered worktree. The listed Desktop changes remain unstaged for product-owner review. No branch, worktree, detached checkout, commit, tag, merge, push, publication or deployment was created.

The annotated `portable-v1.0.0` tag object `266e7e543e0ed2218964393cdcb929764ea7854c` still resolves to `afff027dff93a0eaec1c0efbe8beaaf65dcca838`. Reconstructed all 894 tagged blobs with the shipped CMD line endings at baseline and close. The source digest matched `e81e16bc8eb91168a87f7c79c3661cd0a99c6401d59e34f788fbfb4827cc775a`. The project dependency lock matched after the pin's LF normalization. No Portable source or lock changed.
