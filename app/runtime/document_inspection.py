"""Bounded page rendering in the disposable project inspection job."""
import base64
from contextlib import ExitStack
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import shutil
import subprocess
from zipfile import BadZipFile, ZipFile

from app.runtime.office_preview import UnsupportedContent, check_package, engine_path, local_engine, prepare_worker
from app.runtime.office_image import VERSION, InvalidImage, inventory_path, verify_image

MAX_DOCUMENT_BYTES = 64 * 1024**2
# Only page images are used. Accessibility tags for every cell made a 5,000-row
# export 17 MB instead of 0.4 MB, so larger workbooks passed the size limit.
_SHEET_PDF = 'pdf:calc_pdf_Export:{"UseTaggedPDF":{"type":"boolean","value":"false"}}'


def _failure(kind, message, *, unavailable=False):
    return {"passed": False, "inspection_complete": False, "failure_kind": kind,
            "verification_status": "unavailable" if unavailable else "failed",
            "visual_verification_status": "incomplete", "error": message}


def file_revision(stat):
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_nlink]


def executable_identity(path):
    st = path.stat()
    return (str(path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _read(path, expected=None):
    with path.open("rb") as stream:
        if expected is not None and file_revision(os.fstat(stream.fileno())) != expected:
            raise ValueError("The approved file changed.")
        data = stream.read(MAX_DOCUMENT_BYTES + 1)
    if len(data) > MAX_DOCUMENT_BYTES:
        raise ValueError("Document exceeds inspection limit.")
    return data


def _render_pdf(data, spec, slides=None):
    from PySide6.QtCore import QBuffer, QCoreApplication, QIODevice, QSize, Qt
    from PySide6.QtGui import QImage, QPainter
    from PySide6.QtPdf import QPdfDocument

    _app = QCoreApplication.instance() or QCoreApplication([])
    source = QBuffer()
    source.setData(data)
    source.open(QIODevice.OpenModeFlag.ReadOnly)
    doc = QPdfDocument()
    doc.load(source)
    if doc.status() != doc.Status.Ready or not doc.pageCount():
        return _failure("pdf_unreadable", "Cannot read the PDF. Check for corruption or password protection.")
    count = doc.pageCount()
    pages = spec["pages"] or [1]
    if slides is not None and count != slides:
        return _failure("slide_count_mismatch", "Exported pages do not match the slide count.")
    if max(pages) > count:
        return dict(_failure("page_out_of_range", "Select pages within the reported page count."), page_count=count)
    images, shots, total = {}, [], 0
    for index, number in enumerate(pages):
        size = doc.pagePointSize(number - 1).toSize().scaled(
            QSize(spec["width"], spec["height"]), Qt.AspectRatioMode.KeepAspectRatio)
        page = doc.render(number - 1, size)
        if page.isNull() or page.size() != size:
            return _failure("page_render_failed", f"Could not render page {number}.")
        # PDFium can return transparent paper. Composite on white before delivery.
        paper = QImage(size, QImage.Format.Format_RGB32)
        paper.fill(Qt.GlobalColor.white)
        with QPainter(paper) as painter:
            painter.drawImage(0, 0, page)
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        if not paper.save(buffer, "PNG"):
            return _failure("page_render_failed", f"Could not encode page {number}.")
        pixels = bytes(buffer.data())
        total += len(pixels)
        if total > 8 * 1024**2:
            return _failure("image_limit", "Rendered pages exceed 8 MiB. Request fewer pages or smaller dimensions.")
        final = index == len(pages) - 1
        name = "screenshot.png" if final else f"checkpoint-{index}.png"
        images[name] = base64.b64encode(pixels).decode("ascii")
        shots.append({"page_number": number, "label": f"page-{number}", "target": "page", "screenshot_path": name})
    return {"passed": True, "inspection_complete": True, "verification_status": "passed",
            "page_count": count, "renderer": "Qt PDF", "checkpoints": shots[:-1], **shots[-1],
            "scope": "Selected pages rendered only. Assess delivered images individually. Reinspect after edits.",
            "inspection_pixels": images}


def _convert(data, suffix, directory, engine, *, metadata=None, progress=lambda metadata: None):
    from app.conversation.attachment_processing import _OfficePackage
    from app.runtime.cancellation import CancellationToken

    # Never use the user's profile, a shared office listener or an existing
    # export. Refuse linked/active packages instead of fetching dependencies.
    with ExitStack() as stack:
        def checked(content):
            if len(content) > MAX_DOCUMENT_BYTES:
                raise ValueError("Oversized print copy.")
            package = _OfficePackage(BytesIO(content), CancellationToken())
            stack.enter_context(package.zip)
            check_package(package, suffix)
            return package

        original = checked(data)
        if suffix == ".xlsx":
            from app.runtime.spreadsheet_charts import print_copy

            def recalculate():
                # For formula errors and charts that reference a formula. Never read a saved series cache.
                folder = directory / "calc"
                folder.mkdir()
                results.append(checked(_export(source, suffix, folder, engine, "xlsx")))
                return results[0]

            source, results = data, []
            preview, charts = print_copy(original, recalculate)
            if preview is not None:
                checked(preview)
                data = preview
            if charts and metadata is not None:
                metadata["spreadsheet_charts"] = charts
            if metadata is not None:
                metadata.update(_formula_check(original, lambda: results[0] if results else recalculate()))
                progress(metadata)
    return _export(data, suffix, directory, engine, "pdf")


def _excel_check(data):
    """Report faults that Calc hides. A failed check never blocks the page preview."""
    from app.conversation.attachment_processing import _OfficePackage
    from app.runtime.cancellation import CancellationToken
    from app.runtime.spreadsheet_compatibility import excel_problems

    try:
        package = _OfficePackage(BytesIO(data), CancellationToken())
        with package.zip:
            problems = excel_problems(package)
    except Exception:
        return {"excel_check": "unavailable"}
    if not problems["items"]:
        return {"excel_check": "no_problems_found"}
    return {"excel_check": "problems_found", "excel_problems": problems}


def _formula_check(original, recalculated):
    """Report errors and results after recalculation. A failed check never blocks the page preview."""
    from app.runtime.spreadsheet_formulas import formula_results, has_formulas, numbers_stored_as_text

    try:
        if not has_formulas(original):
            return {"formula_check": "no_formulas"}
        (errors, values), text = formula_results(recalculated()), numbers_stored_as_text(original)
    except Exception:
        return {"formula_check": "unavailable"}
    found = {"formula_check": "errors_found" if errors["count"] else "no_errors_found",
             "formula_errors": errors, "formula_values": values}
    if text:
        found["numbers_stored_as_text"] = text
    return found


def _too_large(data):
    from app.conversation.attachment_processing import MAX_PACKAGE_BYTES, MAX_XML_BYTES
    try:
        with ZipFile(BytesIO(data)) as package:
            sizes = [item.file_size for item in package.infolist()]
    except (BadZipFile, ValueError, NotImplementedError):
        return False  # The structure check reports the damage.
    return max(sizes, default=0) > MAX_XML_BYTES or sum(sizes) > MAX_PACKAGE_BYTES


def _export(data, suffix, directory, engine, target):
    source = directory / ("source" + suffix)
    if target == "xlsx":
        source = directory / "input" / source.name
        source.parent.mkdir()
    output = directory / ("source." + target)
    if os.path.lexists(output):
        raise ValueError("The export directory is not empty.")
    # TEMP can be an 8.3 alias (RUNNER~1). Pin its real location before launch,
    # so another spelling is accepted but a later redirect is not.
    expected = directory.resolve(strict=True) / output.name
    env = prepare_worker(directory, engine, spreadsheet=suffix == ".xlsx")
    first = directory / "calc" / "profile"
    if first.is_dir():
        # The recalculation of this same file already set up a profile. Reusing that
        # state halves the start time. The protections written above are never replaced.
        shutil.copytree(first, directory / "profile", dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("registrymodifications*", "basic", "crash"))
    with source.open("xb") as stream:
        stream.write(data)
    subprocess.run([str(engine), "-env:UserInstallation=" + (directory / "profile").as_uri(),
                    "-env:CrashDumpEnable=false", "-env:CrashDirectory=" + (directory / "home").as_uri(),
                    "--headless", "--norestore", "--convert-to",
                    _SHEET_PDF if suffix == ".xlsx" and target == "pdf" else target, "--outdir", str(directory), str(source)],
                   cwd=directory, env=env, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    if output.resolve(strict=True) != expected or output.stat().st_nlink != 1:
        raise ValueError("Unexpected Office export.")
    return _read(output)


def inspect_document(spec, directory, progress=lambda metadata: None):
    """Inspect one document. `progress` gets findings that a later timeout must not discard."""
    path = Path(spec["project_path"])
    try:
        data = _read(path, spec["document_revision"])
    except (ValueError, OSError):
        return _failure("document_read_failed", "Check file availability, locks and the 64 MiB limit.")
    revision = sha256(data).hexdigest()
    metadata = {"artifact_sha256": revision}
    slides = None
    suffix = path.suffix.lower()
    if suffix != ".pdf":
        if _too_large(data):
            return {**metadata, **_failure("document_size_limit",
                "The file exceeds this check's size limit. That does not indicate damage. Layout is unverified.",
                unavailable=True)}
        try:
            from app.conversation.attachment_processing import MAX_PACKAGE_BYTES, _office
            from app.runtime.cancellation import CancellationToken
            _, units, _ = _office(BytesIO(data), suffix, CancellationToken(), sheet_text_limit=MAX_PACKAGE_BYTES)
            metadata["structure_reopened"] = True
            if suffix == ".pptx":
                slides = units
        except Exception:
            return {**metadata, **_failure("office_open_failed", "Could not reopen the Office package. Layout is unverified.")}
        if suffix == ".xlsx":
            metadata.update(_excel_check(data))
            progress(metadata)
        if not spec.get("office_engine"):
            return {**metadata, **_failure("office_renderer_unavailable",
                "No supported isolated Office renderer is available. Structure only. Layout is unverified.", unavailable=True)}
        try:
            # Do not strip a download's zone marker by copying it to scratch.
            try:
                Path(str(path) + ":Zone.Identifier").stat()
            except FileNotFoundError:
                pass
            else:
                raise UnsupportedContent
            engine = Path(spec["office_engine"])
            if spec.get("engine_identity") and tuple(spec["engine_identity"]) != executable_identity(engine):
                raise ValueError
            root = Path(__file__).resolve().parents[2]
            if suffix == ".xlsx" or engine == engine_path(root):
                if engine != local_engine(root):
                    raise InvalidImage
                verify_image(engine.parent.parent, cache=inventory_path(root / "runtime"))
                metadata["conversion_version"] = VERSION
            data = _convert(data, suffix, directory, engine, metadata=metadata, progress=progress)
            metadata["conversion_engine"] = "LibreOffice"
            if suffix == ".xlsx":
                metadata["spreadsheet_recalculation"] = "forced_on_load"
                metadata["formula_results_verified"] = False
        except UnsupportedContent:
            return {**metadata, **_failure("office_content_blocked",
                "The document is marked as downloaded or contains unsupported active or linked content. Layout is unverified.")}
        except InvalidImage:
            return {**metadata, **_failure("office_runtime_invalid",
                "Office integrity verification failed. Run ORSI.cmd --verify-bootstrap to repair.", unavailable=True)}
        except Exception:
            return {**metadata, **_failure("office_conversion_failed",
                "Office export failed or the package is unsuitable for conversion. Layout is unverified.")}
    try:
        result = _render_pdf(data, spec, slides)
    except ImportError:
        return {**metadata, **_failure("pdf_renderer_unavailable", "Bundled Qt PDF is unavailable.", unavailable=True)}
    except Exception:
        return {**metadata, **_failure("page_render_failed", "Page rendering failed. Try a single page.")}
    try:
        if sha256(_read(path, spec["document_revision"])).hexdigest() != revision:
            raise ValueError
    except (ValueError, OSError):
        return _failure("artifact_changed", "Source changed during inspection. Inspect the final revision again.")
    if suffix == ".xlsx" and result.get("passed"):
        result["scope"] = ("Selected Calc print pages only. Forced recalculation was requested. "
                           "Check expected values independently. Hidden or unprinted cells may be absent.")
        if metadata.get("formula_values", {}).get("shown"):
            result["scope"] += (" formula_values lists recalculated numbers from visible cells, unformatted. "
                                "Compare them with figures computed from the source data and report which match. "
                                "formula_results_verified stays false because this check does not know the expected values.")
        if metadata.get("formula_check") == "errors_found":
            result["scope"] += " Formulas show errors after recalculation. Correct the workbook, then inspect it again."
        if metadata.get("excel_check") == "problems_found":
            result["scope"] += (" excel_problems lists faults in desktop Excel that these page images may not show. "
                                "Correct or report them.")
        if metadata.get("numbers_stored_as_text"):
            result["scope"] += (" Some numbers are stored as text. SUM and AVERAGE ignore them without an error. "
                                "Store numbers as numeric values unless they are codes.")
        if charts := metadata.get("spreadsheet_charts"):
            result["scope"] += (" Supported native charts use static previews with approximate styling. "
                                "Chart values and layout require review.")
            if charts["unsupported"]:
                result["scope"] += " Some charts could not be rendered. Their appearance is unverified."
    return {**metadata, **result}
