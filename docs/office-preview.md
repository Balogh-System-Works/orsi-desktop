# Office preview setup and verification

The Windows source launcher provisions one application-local LibreOffice image for up to six simultaneous Office inspections. Each conversion uses a fresh process tree. There is no shared Office listener or interactive Office automation.

## Setup on Windows x64

Run this command in the installation folder to check or repair the complete source setup without opening Desktop.

```powershell
.\ORSI.cmd --verify-bootstrap
```

The [bootstrap](../packaging/build-portable-runtime.ps1) downloads the [pinned 359 MiB MSI](../packaging/public-office.lock.json) over HTTPS, checks the exact length, SHA-256 and The Document Foundation's signature, and extracts a private administrative image. It keeps about 1.50 GiB under `runtime/libreoffice-26.8.4.1`. It does not register Office applications or change file associations. Allow 3 GiB free when adding or repairing Office on an existing installation.

Normal startup reuses a verified image offline. It rechecks file names, executable and configuration hashes, and the sizes and timestamps of cached resources. The expected payload digest lives in [application source](../app/runtime/office_image.py). Explicit verification reads every payload file. The generated Windows Installer database is excluded from that digest. Keep the installation folder trusted.

On first setup, repair and explicit verification, synthetic DOCX, PPTX and XLSX files pass through the owned conversion and Qt PDF workers. The check looks for the expected page count and text and requires Calc to replace a deliberately stale value of −999 with 42. A failed check returns a nonzero exit code from `--verify-bootstrap`. The quiet skill launcher does not provision Office.

If a download fails, a working Python runtime stays available. A candidate must pass the pinned integrity check before publication. Failed rendering restores the prior image when possible. A replaced, damaged image is kept under `runtime/.bootstrap/office-recovery-*` for manual inspection. Check the setup log, available space, HTTPS access and local policy. Close applications using the engine and rerun verification. Avoid moving a profile or deleting recovery data as a repair step.

The engine is excluded from Git and prebuilt cloud pilot archives. The legacy [installer command](../tools/install_office_preview.ps1) delegates to normal verification. Updates require a reviewed pin change and repeat of the [feasibility checks](libreoffice-feasibility.md).

## Use

With project inspection enabled, request a visual check of a specific DOCX, PPTX or XLSX file. The existing `project.inspect` tool accepts `kind="document"`, the exact approved file path and up to five distinct one-based pages per call. For example, use the following arguments for the first printed page of a workbook.

```json
{
  "kind": "document",
  "project_path": "C:\\Projects\\Example\\forecast.xlsx",
  "pages": [1],
  "timeout_seconds": 60
}
```

- Writer exports pages and Impress exports static slides. Calc exports print pages, which may omit hidden or unprinted cells. A page number is not a sheet index.
- Calc forces recalculation on loading the disposable copy. The original workbook and its cached values stay unchanged. Compare expected values independently. A successful export cannot establish formula correctness or Microsoft Office parity.
- The usual approval, screenshot delivery and revision checks apply. In Cloud mode selected images and, for XLSX, numeric formula results may go to the approved model. Rendering alone does not count as visual assessment.
- When the local engine is absent or fails validation, DOCX and PPTX retain the installed LibreOffice fallback. XLSX requires the pinned engine. Without a suitable renderer, structural reopening alone leaves the layout unverified. PDF inspection still uses Qt PDF directly.

## Excel charts

The [chart renderer](../app/runtime/spreadsheet_charts.py) reads native chart definitions and draws static vector previews in the original cell anchors of the private print copy. This avoids activating the embedded objects that Calc otherwise displays as icons. Macros, active content and OpenCL stay disabled. The original workbook and the generated copy pass the package checks before conversion.

Supported charts include ordinary and stacked columns and bars, lines, areas, scatter points with shared X values, and single-series pies and doughnuts. Styling is approximate. Colours, units, axis scales, number formats, data labels and text wrapping can differ from Excel. Long text may be shortened and dense axis labels may be sampled. Verify the source separately for exact formatting.

Chart data comes from literal points or bounded local rows or columns. When a referenced cell contains a formula, a separate protected Calc export provides recalculated values for the chart. The print pass copies the profile setup of that export to start faster, but writes its own protection settings. The final print pass recalculates the workbook again. Volatile values can change between passes. Allow the full 60-second timeout for concurrent inspections.

## Problems that only Excel shows

Calc opens some workbooks that desktop Excel reports as damaged. The chart previews also draw axis labels that Excel may leave out. `excel_check` reads the workbook definition for these faults without starting Excel. It does not need the renderer. If the page preview is stopped, for example by the timeout, the receipt keeps the workbook checks that had already finished and the completion report still shows their faults. The pages stay unverified.

`excel_problems` counts four kinds and lists up to 12 locations. The completion report shows them as failed checks.

- `repair`: a table that Excel removes when it opens the file. Causes are a sheet filter on the same cells, merged cells, an overlapping table, a repeated name, a name such as `Q1` that looks like a cell address, repeated headers, and headers that are empty, numeric or different from the column names.
- `axis_labels`: a chart file without the setting that keeps an axis visible. openpyxl 3.1 leaves it out by default. Excel shows these axes only when the file identifies itself as Excel 2007 output, as XlsxWriter files do. Axes that the author hid on purpose are not reported.
- `title_overlap`: a chart or axis title without the setting that reserves space for it.
- `print_cut`: a chart that is partly outside the print area. A chart completely outside is not reported. Positions are estimated from column widths and row heights with a tolerance of 8 pixels.

The rules were compared with desktop Excel on synthetic files. They do not cover every reason for a repair or every chart difference, so `no_problems_found` does not prove that Excel accepts the file. The list contains sheet names, chart numbers and table ranges. It leaves out names of hidden sheets, tables, headers and titles.

## Formula errors

For a workbook with formulas, `formula_check` reports the result of a protected recalculation. `formula_errors` counts cells that show an error across all worksheets and lists up to 12 addresses. The completion report shows these as failed checks. `#N/A` and `#NAME?` are counted separately as notes, because they can be deliberate or come from a function that Calc does not have. `numbers_stored_as_text` counts text cells that look like numbers. SUM and AVERAGE skip those without an error, so a total can be zero. This check finds errors. It does not prove that a result is correct, and `formula_results_verified` stays false.

`formula_values` gives the model up to 60 recalculated results so that it can compare them with figures computed from the source data. Sheets with the fewest formulas come first, because totals are usually there. A column with more than 20 formulas is represented by its first and last three. Values are raw numbers without the cell format, so a date is a serial number. Text results, hidden sheets, hidden rows and hidden columns are left out. Results can come from any visible sheet, not only the selected pages. The approval text states that a Cloud model may receive them.

The `spreadsheet_charts` receipt reports static previews prepared and unsupported chart parts across the workbook. Inspect the selected print pages to establish which charts actually appeared. The renderer attempts up to 16 chart objects with at most 12 series and 512 points per series. Pie and doughnut previews support up to 12 slices. Missing or hidden data, named ranges, combination charts, pivot charts, logarithmic scales and unsupported chart types may leave placeholders. Report these as unverified. Never enable active content to make a chart appear.

See the [concurrent verification results](office-workflow-verification.md) for the tested cases and limitations.

## Limits

The six slots are shared across sessions in a single workstation process. Waiting counts against the request timeout. Use a 60-second timeout for a cold start or concurrent work. Each local inspection job has a 1 GiB memory limit. The worker limits OpenBLAS to one thread, because it otherwise reserves memory for every CPU thread. Each job has a separate temporary home, profile, source copy and output. OpenCL is disabled in the converter environment. A package part over 32 MiB is reported as too large, not as damaged. For long Windows temporary paths, Desktop can use a shorter disposable directory under local application state. Canceling a job releases its descendants and slot.

Use trusted files. Profiles and job limits do not provide a filesystem or network sandbox. External relationships, embedded objects (including some PowerPoint charts), marked downloads, active content and some spreadsheet formulas are refused. The spreadsheet filter conservatively excludes bracketed references, including some local table formulas. Complex layouts, unsupported functions and font substitutions can change results.

[Setup tests](../tests/test_office_setup.py) cover integrity, reuse and rollback. [Worker tests](../tests/test_office_preview.py) cover selection, isolation, overload, cancellation, recalculation and delivery. The live tests use synthetic files and skip when the pinned image is absent.
