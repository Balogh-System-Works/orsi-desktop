"""Manage the Office image while the Windows bootstrap holds install.lock."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from app.runtime.office_image import (DIRECTORY, VERSION, InvalidImage, inventory_path,
                                      read_inventory, verify_image, write_inventory)

ROOT = Path(__file__).resolve().parents[1]


def extract(stage):
    system = Path(os.environ["SystemRoot"]) / "System32"
    pin = json.loads((ROOT / "packaging/public-office.lock.json").read_bytes())
    if pin["version"] != VERSION:
        raise ValueError("Office version pin mismatch.")
    powershell = system / "WindowsPowerShell/v1.0"
    # Do not inherit a developer shell's PSModulePath or load user modules.
    from app.runtime.process_environment import EXECUTION, PROFILE, process_environment
    env = process_environment(EXECUTION | PROFILE | {"allusersprofile", "programdata", "processor_architecture",
                              "https_proxy", "all_proxy", "no_proxy", "http_proxy"})
    env.update(PATH=os.pathsep.join((str(system), str(system.parent))), PSMODULEPATH=str(powershell / "Modules"))
    process = subprocess.run(
        [str(powershell / "powershell.exe"), "-NoLogo", "-NoProfile", "-NonInteractive",
         "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "packaging/extract-office.ps1"),
         "-Work", str(stage)],
        cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW, env=env)
    if process.returncode:
        step = {10: "HTTPS download", 11: "MSI checksum", 12: "publisher signature",
                13: "MSI extraction"}.get(process.returncode, "PowerShell setup")
        print(f"Office setup failed during {step}.", file=sys.stderr)
        raise RuntimeError("Office extraction failed.")
    return stage / "image"


def check_format(suffix):
    """Run the actual isolated renderer, then examine its private PDF before cleanup."""
    from app.capabilities.project_verification import (_document_target, document_result, run_worker,
                                                       MAX_INSPECTION_WIRE_BYTES)
    from app.runtime.cancellation import CancellationToken
    from app.runtime.office_preview import engine_path, short_scratch_parent
    from pypdf import PdfReader

    with TemporaryDirectory(prefix="lo-", dir=short_scratch_parent(ROOT)) as folder:
        work = Path(folder)
        path = work / ("fixture" + suffix)
        marker = "ORSI" + suffix[1:].upper()
        if suffix == ".docx":
            from docx import Document
            document = Document()
            document.add_paragraph(marker)
            document.save(path)
        elif suffix == ".pptx":
            from pptx import Presentation
            from pptx.util import Inches
            deck = Presentation()
            slide = deck.slides.add_slide(deck.slide_layouts[6])
            slide.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(1)).text = marker
            deck.save(path)
        else:
            import xlsxwriter
            with xlsxwriter.Workbook(path, {"in_memory": True}) as book:
                sheet = book.add_worksheet()
                sheet.set_column("A:B", 22)
                sheet.write("A1", marker)
                sheet.write_number("A2", 7)
                sheet.write_formula("B2", "=A2*6", None, -999)
        target = _document_target(path)
        if target["office_engine"] != str(engine_path(ROOT)):
            raise InvalidImage("Local Office engine was not selected.")
        spec = work / "inspection.json"
        spec.write_text(json.dumps({**target, "kind": "document", "project_path": str(path),
                                    "width": 640, "height": 480, "pages": [1]}), encoding="utf-8")
        worker = ROOT / "app/runtime/inspection_worker.py"
        run = run_worker([sys.executable, "-I", "-B", str(worker), str(spec)], cwd=ROOT,
                         cancellation=CancellationToken(), timeout=60, limit=MAX_INSPECTION_WIRE_BYTES,
                         environment={"TEMP": folder, "TMP": folder})
        if run["exit_code"] != 0 or run["stop_reason"] or run.get("worker_home_cleanup_failed"):
            raise RuntimeError("Office worker did not finish cleanly.")
        result = document_result(run["output"])
        if (result.get("passed") is not True or result.get("page_count") != 1
                or result.get("conversion_version") != VERSION or not result.get("inspection_pixels")):
            raise RuntimeError("Office page verification failed.")
        text = PdfReader(str(work / "source.pdf")).pages[0].extract_text()
        if marker not in text or (suffix == ".xlsx" and ("42" not in text or "-999" in text)):
            raise RuntimeError("Office content or recalculation failed.")


def smoke():
    with ThreadPoolExecutor(max_workers=3) as pool:
        probes = {suffix: pool.submit(check_format, suffix) for suffix in (".docx", ".pptx", ".xlsx")}
        for suffix, probe in probes.items():
            try:
                probe.result()
            except Exception:
                print(f"Office preview verification failed for {suffix}.", file=sys.stderr)
                raise
    print("Verified Writer, Impress, Calc recalculation and Qt PDF previews.")


def provision(runtime, *, audit):
    image = runtime / DIRECTORY
    cache = inventory_path(runtime)
    if (runtime.resolve() != runtime or cache.parent.resolve() != cache.parent
            or (os.path.lexists(cache) and (not cache.is_file() or cache.resolve() != cache))
            or (os.path.lexists(image) and (not image.is_dir() or image.resolve() != image))):
        raise InvalidImage("Unsafe Office image location.")
    if image.is_dir():
        try:
            if audit:
                records = verify_image(image)
            else:
                try:
                    records = verify_image(image, cache=cache)
                except InvalidImage:
                    # A damaged local index alone must never trigger a download.
                    records = verify_image(image)
        except InvalidImage:
            print("Office integrity check failed. Preparing a verified replacement.")
        else:
            if audit or records != read_inventory(cache):
                write_inventory(cache, records)
                smoke()
            print("Using verified application-local LibreOffice.")
            return

    if shutil.disk_usage(runtime).free < 3 * 1024**3:
        print("Free at least 3 GiB for Office setup.", file=sys.stderr)
        raise OSError("Office setup needs 3 GiB of free space.")
    print("Acquiring application-local LibreOffice...", flush=True)
    with TemporaryDirectory(prefix="lo-", dir=runtime) as work:
        candidate = extract(Path(work))
        print("Verifying extracted Office files...", flush=True)
        records = verify_image(candidate)
        # Keep recovery outside disposable staging, even if rollback itself fails.
        backup = cache.parent / ("office-recovery-" + uuid4().hex)
        placed = False
        prior_index = Path(work) / "old-index.json"
        if image.exists():
            image.rename(backup)
        try:
            if cache.exists():
                cache.rename(prior_index)
            candidate.rename(image)
            placed = True
            write_inventory(cache, records)
            smoke()
        except BaseException:
            if placed:
                image.rename(candidate)
                cache.unlink(missing_ok=True)
            if backup.exists():
                backup.rename(image)
            if prior_index.exists():
                prior_index.rename(cache)
            raise
        if backup.exists():
            print(f"Previous damaged Office image retained in runtime/.bootstrap/{backup.name}.")
        print("Published verified application-local LibreOffice.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("startup", "verify"))
    args = parser.parse_args()
    try:
        provision(ROOT / "runtime", audit=args.action == "verify")
    except Exception as error:
        # Never log worker output, document text, user paths or environment values.
        print(f"Office setup or verification failed ({type(error).__name__}).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
