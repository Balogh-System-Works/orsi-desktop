# Phase 1 · Application-local LibreOffice on Windows

23 December 2026 · O.R.S.I. Desktop baseline `3ede72a` with pre-existing artifact verification changes

**Verdict.** A single private engine can serve six simultaneous, independent conversions on this workstation. An optional, separately versioned download is worth prototyping. Keep preview and calculation as distinct claims. The study changed no application code, installer, runtime configuration or Office associations.

## What was measured

The signed Windows x64 release ran directly from a private folder. The test used the complete upstream package, synthetic inputs and the existing job launcher in a standalone harness. Windows Installer reported the same product state of unknown before and after the experiment. Moving the engine to a new path containing spaces and a non-ASCII character also worked.

| Item | Observed size or identity |
| --- | --- |
| [Official MSI and checksums](https://download.documentfoundation.org/libreoffice/stable/26.8.4/win/x86_64/LibreOffice_26.8.4_Win_x86-64.msi.mirrorlist) | LibreOffice 26.8.4.1, 376,360,960 bytes (359 MiB) |
| Verified publisher | The Document Foundation, valid Windows Authenticode signature |
| SHA-256 | `ee44cbdb322e78eb730ccc4f6a3363443f71918b8ac7970dd3297a44da4588db` |
| Extracted administrative image | 19,424 files, 1,605,316,856 bytes (1.50 GiB) |
| MSI plus image | 1.85 GiB before logs, scratch and filesystem overhead |
| Six final workers | About 4.5 MB combined on disk after exit, including profiles and PDFs |
| Upgrade planning | About 3.34 GiB for two full images plus one MSI before overhead |

These are logical file sizes. The `program` and `share` directories each account for about 720 MiB. Six workers shared a single copy. No trimming was tested. The [Windows Installer administrative extraction](https://learn.microsoft.com/en-us/windows/win32/msi/administrative-installation) stages a source image. Direct execution here does not establish a supported portable deployment. Verify setup and updates on a clean standard-user machine without Microsoft Office, preinstalled fonts or developer runtimes.

## Six simultaneous conversions

The test host had 20 logical processors and about 32 GiB of RAM. Every batch used two DOCX files, two PPTX files and two XLSX files, all with the same Unicode basename in separate folders. Each worker had its own Windows Job Object with a 1 GiB limit, private home, temp directory, output directory and [LibreOffice user profile](https://help.libreoffice.org/latest/en-US/text/shared/guide/start_parameters.html). The command used `soffice.com` with `-env:UserInstallation=<unique file URI>`, `--headless`, `--norestore`, `--convert-to pdf` and `--outdir`. The CLI conversions required no shared listener.

| Configuration | Batch wall time in seconds | Peak aggregate private memory | All six engines observed together |
| --- | --- | --- | --- |
| Defaults, empty profiles | 21.68 / 22.05 | 4.40 / 4.46 GiB | 19.66 / 19.95 s |
| OpenCL disabled, empty profiles | 18.83 / 18.55 | 1.66 / 1.66 GiB | 18.43 / 18.16 s |
| OpenCL disabled, separate copies of an initialized blank profile | 18.23 / 18.49 | 1.66 / 1.66 GiB | 17.28 / 16.74 s |
| Relocated engine, OpenCL disabled, fresh profiles with forced XLSX recalculation | 17.36 / 17.14 / 25.10 | 1.67 / 1.66 / 1.66 GiB | 16.97 / 16.59 / 24.40 s |

The six serial default conversions took 89.95 seconds combined, including 25.49 seconds for first launch. Timings cover process launch through exit, excluding later PDF review. Each sample enumerated the job members, checked for a live `soffice.bin` in each job and summed private bytes. Sampling used a 25 ms pause between scans and can miss brief peaks. Summed working sets reached 2.12 GiB across the last three trials and may count shared pages multiple times. The slowest of the three relocated runs followed a full engine hash scan. Test order and caching can affect timings. These figures do not include six full Desktop sessions or establish a safe limit for large inputs.

Setting `SAL_DISABLE_OPENCL=1` in the worker environment reduced observed peak private memory by about 63%. The same inputs produced identical rendered pixels with the setting alone. Copying a blank profile created with `--terminate_after_init` offered little benefit. Prefer fresh profiles. A separate cancellation trial stopped one job while all six were live. The other five finished with matching outputs, and the canceled job produced no PDF.

All nine complete mixed batches delivered six PDFs each. Across 73 worker launches, 69 produced PDFs, one initialized a blank profile, one was intentionally canceled and two sandboxed named-pipe probes failed. No sampled worker PID remained after job cleanup. No application test suite ran.

A 126-byte lock file for `program/opencl/cl-test.ods` remained in the shared image after the mixed trials. The exact creating worker was not established. After removing the lock, the last OpenCL-disabled batch left all 19,424 engine paths, SHA-256 digests and file modification times unchanged. This check cannot exclude transient writes. Read-only permissions still need testing.

## Preview fidelity and calculation evidence

Each PDF was reopened, checked for its unique marker and rasterized with Qt PDF at a 1,440-pixel long edge. Serial and parallel output were compared by page pixel hashes. Visual review covered all 32 baseline pages using contact sheets, a larger document sample and both corrected workbook previews. No obvious clipping, chart loss or cross-job mix-up appeared at the reviewed sizes.

| Format | Evidence | Limit |
| --- | --- | --- |
| DOCX | Both manuals rendered to 12 Letter pages each. All 12 end markers appeared in each manual. Repeated headers, footers, wrapped tables, images and accented text survived. | The missing-font probe produced Times New Roman in the PDF. Calibri and Cambria were available on this host. Other fonts can change line wrapping and page counts. |
| PPTX | Each deck rendered three 960 × 540 point slides. Shapes, logo, chart bars, axes and slide labels were visible. | Static output cannot verify playback, animations or transitions. Both decks included embedded chart workbooks, which the current Desktop filter rejects. |
| XLSX | Both dashboards fit their designated print areas on one Letter page each. The charts and tables were visible. | A printed view cannot establish coverage of unprinted cells, hidden sheets or every formula. |

There was no reference export from Microsoft Word, PowerPoint or Excel. These results establish repeatability and expected layout on the tested files. Label any future evidence as a LibreOffice rendering.

### Why ordinary workbook conversion is insufficient

Each workbook contained four multiplications, a sum and an IF formula. Deliberately stale caches held `-999` and `WRONG`. Default PDF conversion succeeded and reproduced those wrong answers. LibreOffice documents [deferred recalculation on file load](https://help.libreoffice.org/latest/en-US/text/shared/optionen/01060900.html).

Two methods using Calc produced 360 / Low and 504 / High, with matching PDF pixels.

1. For the listener-free path, set `OOXMLRecalcMode` to `0` under `/org.openoffice.Office.Calc/Formula/Load` in each disposable Calc profile's `user/registrymodifications.xcu`. The shipped default was `1`. Recheck this version-specific setting on every engine update.
2. For cell-level evidence, use [Calc's calculateAll()](https://api.libreoffice.org/docs/idl/ref/interfacecom_1_1sun_1_1star_1_1sheet_1_1XCalculatable.html) and read the results and cell errors. Two sandboxed UNO named-pipe connections failed. Both succeeded on a native retry with private pipes, macros and document updates disabled, and read-only input. Increasing one input by one raised each sum by 12. Restoring it restored the total. Both source hashes stayed unchanged.

Prefer the first route for previews. Require independent checks of expected values for a calculation claim. Excel-specific functions, external data, dynamic arrays, pivots, macros and large workbooks remain unverified. Avoid a general-purpose UNO listener in the preview path.

## Licensing and release decision

[LibreOffice licensing](https://www.libreoffice.org/licenses/) and the extracted `license.txt` identify MPL 2.0 plus third-party terms. The [Mozilla FAQ](https://www.mozilla.org/en-US/MPL/2.0/FAQ/) distinguishes internal use from external distribution. Launching the separate executable does not by itself require publishing independently written O.R.S.I. source. There is no MPL fee per worker.

If O.R.S.I. distributes the binaries, follow [MPL sections 3.1–3.4](https://www.mozilla.org/en-US/MPL/2.0/). Inform recipients how to obtain the matching covered source, keep it available, preserve their rights and include any covered file modifications. The [publisher's source directory](https://download.documentfoundation.org/libreoffice/src/26.8.4/) listed the 26.8.4.1 core, dictionaries, help and translations. Verify source completeness and availability for the lifetime of distribution. Preserve `license.txt`, `LICENSE.html`, `NOTICE`, credits and component notices. Review fonts, dictionaries, third-party components and trademark use before repackaging. Redistribution still needs a package-specific compliance review.

## Conditions for a later prototype

- Keep the engine optional, version-pinned and shared. Verify the publisher and digest before staging. Test rollback and a read-only engine directory. Budget for overlap during upgrades.
- Keep existing trust checks. The current [engine lookup](../app/capabilities/project_verification.py) covers installed DOCX and PPTX converters. The [document inspector](../app/runtime/document_inspection.py) rejects embedded objects and external relationships. Assess embedded charts separately and keep the restrictions in place until tested. XLSX needs its own path.
- Treat separate profiles and job limits as process management. Test filesystem and network restrictions, macro and external-link refusal, timeouts, hostile inputs and cleanup independently before handling untrusted files. Measure six simultaneous end-to-end sessions on lower-memory machines and compare a representative corpus against native Office exports.
