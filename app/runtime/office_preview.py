"""Pinned LibreOffice preview engine. Never launch an engine from a project or PATH."""
from functools import lru_cache
from hashlib import file_digest
import os
from pathlib import Path
import re
from tempfile import gettempdir
from urllib.parse import unquote

from app.runtime.office_image import DIRECTORY, VERSION
from app.runtime.process_environment import isolated_home, process_environment

# The installer authenticates the complete MSI. Also check the launcher and
# principal runtime binaries before selecting the application-local image.
_PROGRAM_HASHES = {
    "soffice.com": "26c933b3de461aa494d66fa5ff17ce226df7ce44b47168f6bdb2219c04bbeaa3",
    "soffice.bin": "655d3283e86cf6fc9ffdee5edbc592722fb4381085aa447db4ae669eb03b7b3d",
    "mergedlo.dll": "e9654841862186e8cfb8d6ebee11462242103e00667987c0e0ff71144bf13032",
    "sclo.dll": "bf799b6e3c13dfbfa2b785398c29f965216e9b31ce84fb7a286700001d3afb65",
}


@lru_cache(maxsize=16)
def _program_digest(path, revision):
    # The stat key invalidates the cache on replacement or ordinary edits.
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def engine_path(root: Path) -> Path:
    return root / "runtime" / DIRECTORY / "program" / "soffice.com"


def short_scratch_parent(root: Path) -> Path | None:
    # LibreOffice creates deeply nested profile files. On long Windows TEMP
    # paths it can exit zero without creating the requested PDF.
    temp = gettempdir()
    if len(temp) > 90:
        state = root / "state"
        if (len(str(state)) < len(temp) and not state.drive.startswith("\\\\")
                and state.is_dir() and state.resolve() == state):
            return state
    return None


def local_engine(root: Path) -> Path | None:
    engine = engine_path(root)
    try:
        for name, expected in _PROGRAM_HASHES.items():
            path = engine.with_name(name)
            if path.resolve(strict=True) != path or not path.is_file():
                return None
            st = path.stat()
            key = st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns
            if st.st_nlink != 1 or _program_digest(path, key) != expected:
                return None
    except (OSError, RuntimeError):
        return None
    return engine


def prepare_worker(directory: Path, engine: Path, *, spreadsheet: bool) -> dict[str, str]:
    user = directory / "profile" / "user"
    user.mkdir(parents=True)
    # These are private per-call overrides. Never reuse or edit the user's profile.
    settings = (
        '<oor:items xmlns:oor="http://openoffice.org/2001/registry">'
        '<item oor:path="/org.openoffice.Office.Common/Security/Scripting">'
        '<prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop>'
        '<prop oor:name="DisableActiveContent" oor:op="fuse"><value>true</value></prop>'
        '<prop oor:name="BlockUntrustedRefererLinks" oor:op="fuse"><value>true</value></prop>'
        '</item>'
    )
    if spreadsheet:
        # A plain --convert-to pdf can reproduce stale cached results.
        settings += (
            '<item oor:path="/org.openoffice.Office.Calc/Formula/Load">'
            '<prop oor:name="OOXMLRecalcMode" oor:op="fuse"><value>0</value></prop>'
            '</item>'
        )
    (user / "registrymodifications.xcu").write_text(settings + "</oor:items>", encoding="utf-8")
    home = directory / "home"
    home.mkdir()
    env = process_environment()
    isolated_home(env, home)
    env.update(SAL_DISABLE_OPENCL="1", PYTHONDONTWRITEBYTECODE="1", TEMP=str(home), TMP=str(home),
               PATH=os.pathsep.join((str(engine.parent), str(Path(env["SYSTEMROOT"]) / "System32"), env["SYSTEMROOT"])))
    return env


class UnsupportedContent(ValueError):
    """A package cannot safely be submitted for automatic conversion."""


_MAIN_PARTS = {
    ".docx": ("/word/document.xml", "wordprocessingml.document"),
    ".pptx": ("/ppt/presentation.xml", "presentationml.presentation"),
    ".xlsx": ("/xl/workbook.xml", "spreadsheetml.sheet"),
}
_LINK_FIELD = re.compile(r"\b(?:DDEAUTO|DDE|INCLUDETEXT|INCLUDEPICTURE|LINK|DATABASE|RD)\b", re.I)


def check_package(package, suffix):
    """Reject active or externally linked OOXML before starting a converter."""
    main, kind = _MAIN_PARTS[suffix]
    types = package.xml("[Content_Types].xml")
    expected = "application/vnd.openxmlformats-officedocument." + kind + ".main+xml"
    if [node.get("ContentType") for node in types if node.get("PartName") == main] != [expected]:
        raise UnsupportedContent
    for node in types:
        content = node.get("ContentType", "").lower()
        if any(value in content for value in ("macroenabled", "vbaproject", "activex", "oleobject", "macrosheet")):
            raise UnsupportedContent
    names = set()
    for name in package.names:
        key = unquote(name).casefold()
        if (key in names or key.startswith("/") or "\\" in key or ":" in key
                or ".." in key.split("/") or "/embeddings/" in key or "/activex/" in key):
            raise UnsupportedContent
        names.add(key)
        if (key.endswith((".bin", ".vba")) and not
                re.fullmatch(r"(?:word|ppt|xl)/printersettings/printersettings[0-9]+\.bin", key)):
            raise UnsupportedContent
        if key.endswith(".rels"):
            for node in package.xml(name):
                target = unquote(node.get("Target", "")).strip()
                if (node.get("TargetMode", "Internal").lower() != "internal" or ":" in target
                        or "\\" in target or target.startswith("//")):
                    raise UnsupportedContent
        if suffix == ".xlsx":
            check_spreadsheet_part(package, name)
        elif suffix == ".docx" and key.startswith("word/") and key.endswith(".xml"):
            # Field instructions can span multiple runs without a relationship.
            fields = []
            for node in package.xml(name).iter():
                if node.tag.endswith("}instrText"):
                    fields.append(node.text or "")
                elif node.tag.endswith("}fldSimple"):
                    fields.extend(v for k, v in node.items() if k.endswith("}instr"))
            if _LINK_FIELD.search("".join(fields)):
                raise UnsupportedContent


# Recalculation adds an execution surface even in macro-free workbooks.
# Refuse external data, legacy macro sheets and formula-triggered I/O.
_UNSAFE_FORMULA = re.compile(
    r"[\[\]\\|]|(?:WEBSERVICE|HYPERLINK|DDE|RTD|CALL|REGISTER\.ID|EXEC|IMPORTDATA|IMAGE|SQL\.REQUEST)\s*\(",
    re.IGNORECASE,
)


def check_spreadsheet_part(package, name: str) -> None:
    key = unquote(name).casefold()
    if key.startswith(("xl/externallinks/", "xl/connections", "xl/querytables/", "xl/macrosheets/",
                       "xl/dialogsheets/", "xl/activex/", "xl/vba")):
        raise UnsupportedContent
    if not key.endswith(".xml"):
        return
    for node in package.xml(name).iter():
        tag = node.tag.rsplit("}", 1)[-1]
        if tag in {"externalReference", "ddeLink", "oleLink", "oleObject", "webPr"}:
            raise UnsupportedContent
        if tag in {"f", "formula", "formula1", "formula2", "definedName"} and _UNSAFE_FORMULA.search(node.text or ""):
            raise UnsupportedContent
