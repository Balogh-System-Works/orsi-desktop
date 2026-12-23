# Office preview verification with six concurrent sessions

## Phase 5 chart fix

The two missing Excel charts from Phase 4 now appear at their original positions. O.R.S.I. creates [static chart previews](office-preview.md#excel-charts) inside the disposable workbook. The production LibreOffice profile still blocks active content and macros. The original workbook remains unchanged.

| Concurrent workload | Delivered images | Chart evidence |
| --- | ---: | --- |
| Two Word reports, two PowerPoint decks and two Excel workbooks | 24 | Both dispatch sheets showed all eight columns, the East and West legend and four week labels. |
| Six distinct Excel workbooks using formulas for the East series | 12 | All 48 column heights matched the expected proportions despite stale worksheet and chart caches. All six capacity decisions matched the independently computed totals. |

Both runs used six O.R.S.I. agent sessions sharing the workstation executor, a local scripted model interface, file-specific approvals and the real pinned engine. The Windows job probe confirmed six overlapping LibreOffice processes. The tests checked revision hashes, image ownership, stored verification summaries, process release and scratch cleanup. The eight delivered chart pages were also reviewed visually. No live provider or Microsoft Office application was involved.

In the six-workbook run the East series ranged from 75 to 125 in steps of ten across sessions. Each workbook had the same four West values of 40, 50, 60 and 70. Cached formula results and East chart points started at −999. The six recalculated totals ranged from 520 to 720 in steps of 40.

Use `timeout_seconds=60` for concurrent inspections. On this workstation the six formula-backed workers took 35.49–35.56 seconds in a native Windows rerun, exceeding the ordinary 30-second default. Two runs inside the development sandbox took 45.97–47.56 and 53.31–57.64 seconds per worker. The original security controls and timeout limits remain in place.

A separate seven-sheet check rendered and visually reviewed a pie, doughnut, stacked column, horizontal bar, scatter, area and line chart. The checks covered synthetic XlsxWriter files and a separate openpyxl line chart. Styling and advanced chart features can differ from Excel.

All 60 focused cases passed without skips, including the two concurrent workflows, 21 chart cases, 16 Office preview cases, five blocked-package cases, eight artifact verification cases and eight assessment cases. Both workflows also passed the separate native Windows rerun.

## Phase 4 baseline before the fix

On 23 December 2026, six O.R.S.I. agent sessions completed on one Windows workstation using the [application-local LibreOffice engine](office-preview.md) version 26.8.4.1. All 24 requested images reached the correct sessions. **Two workbook previews omitted native charts.** The review found no visible clipping, overlap or missing content on the other 22 pages.

| Synthetic input | Inspection requests | Images reviewed | Observed result |
| --- | ---: | ---: | --- |
| Two Word operations reports | 4 | 12 | Both reports printed six pages. Headings, banded tables, bullets, captions and footers remained visible. Each final summary combined pages 1–5 with page 6. |
| Two PowerPoint briefings | 2 | 8 | All eight static slides had the expected headings, horizontal bars, numeric labels and footers. Bars used slide shapes. Embedded workbooks and animations were outside this check. |
| Two Excel dispatch workbooks | 2 | 4 | Weekly totals, cross-sheet sums and decisions recalculated correctly. Each dispatch sheet showed an OLE icon in the chart area. Both capacity sheets were legible. |

### Original chart finding

The first automated run used scripted assessments and passed the delivery checks. Reviewing the actual images exposed the missing charts. The initial expectation of six clean reviews then failed. Both affected sessions recorded a defect on page 1 and a clean assessment on page 2. Both final summaries kept the unresolved finding.

A separate single-worker comparison used the same generated workbook in two disposable profiles. With the production `DisableActiveContent` setting, Calc exported the icon and omitted the chart legend. Omitting only that override in the comparison profile produced eight coloured columns and both legend labels. The difference was already present in the PDF before Qt rendered it. The application setting remains enabled.

Treat an icon in place of a chart as a preview defect. It does not show that the original file lacks a chart. Do not rely on the conversion success flag to establish chart fidelity.

### Phase 4 coverage and limits

- Six separate agent runs shared one workstation executor. Each had its own read root and synthetic approval callback restricted to its own file. Pairs used identical Unicode filenames in different folders. The test synchronized the first wave at worker launch and observed six live, distinct pinned `soffice.bin` processes inside the owned Windows jobs.
- The model interface used a local replay. O.R.S.I. handled approvals, file revisions, Office conversion, Qt PDF rendering, image delivery, `project.assess` and saved verification summaries. No remote provider, interactive desktop UI or Microsoft Office application was exercised.
- All 24 PNGs were reviewed from the model input. A repeat run compared every image byte for byte before reusing the individual observations. The first six workers took 19.88–20.75 seconds in that run. Each follow-up Word request took 14.62 seconds. These timings describe one machine and exclude model time.
- Each original workbook had six deliberately stale formula caches of −999. The printed weekly totals were 130, 140, 150 and 160 for one workbook, and 160, 170, 180 and 190 for the other. The totals of **580** and **700** yielded **Hold** and **Expand** against a limit of 620. Independent arithmetic matched all twelve displayed results. This check covers the selected formulas and print areas only.
- Original file hashes stayed unchanged. The test checked unique run and image identities, image hashes, page order, saved delivery records, absence of base64 pixels from the run records, worker release and removal of all eight conversion directories.

### Phase 4 regression checks

The final focused run passed 33 cases with no skips. It covered the six-session workflow, 16 Office preview cases, eight artifact verification cases and eight assessment cases. These included cancellation, slot limits, blocked content, changed files, PDF delivery and rejection of foreign image IDs. The full application suite was outside this verification.

## Repeat the automated check

Use the verified Windows runtime and [test dependencies](../CONTRIBUTING.md). Run from the checkout root with a fresh temporary directory.

```powershell
$testTemp = Join-Path 'state' ('pytest-office-workflow-' + [guid]::NewGuid().ToString('N'))
& .\runtime\python\python.exe -I -B -c "import runpy, sys; sys.path.append('state/pytest-deps'); runpy.run_module('pytest', run_name='__main__')" -p no:cacheprovider --basetemp $testTemp -s -rs tests/test_office_workflow.py
```

The [workflow test](../tests/test_office_workflow.py) skips if the pinned image is unavailable. Both workloads now require visible bars with the expected relative heights in the delivered PNGs and matching legend and category labels in the PDF. Missing charts fail the test. Other visual observations are scripted for repeatability. A fresh visual review is required to evaluate a different layout or engine version.

[Chart tests](../tests/test_spreadsheet_charts.py) cover data selection, passive output, profile protections, unsafe package rejection and unsupported inputs.
