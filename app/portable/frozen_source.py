"""Materialize only the Portable revision explicitly approved by Desktop."""
from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.request import urlopen
from zipfile import BadZipFile, ZipFile

from app.portable.developer_tools import DeveloperToolsError
from app.portable.provision import prepare_developer_tools
from app.runtime.owned_process import start_owned_process
from app.runtime.process_environment import EXECUTION, isolated_home, process_environment
from app.security.confidentiality import restricted_local


# Promote together after Portable acceptance. Never resolve a moving ref.
TAG = "portable-v1.0.0"
REVISION = "afff027dff93a0eaec1c0efbe8beaaf65dcca838"
SOURCE_SHA256 = "e81e16bc8eb91168a87f7c79c3661cd0a99c6401d59e34f788fbfb4827cc775a"
# SHA-256 of the accepted manifest's sorted non-runtime source inventory (Node 004).
APPLICATION_SHA256 = "04a06cf48a0acbf947cea5732938cedee3ae9154e29d4bc5f71aee64e9664cd6"
RUNTIME_SHA256 = "10d2b051d6435df3dfad19b8c329b22c7f2313475f50f13443f284dec7bf1182"
PROJECT_LOCK_SHA256 = "604cd8bbd884400ac03c49ada9d422211cb8c4a76b8d661f09f0acef183eb9cc"
NODE = "node-v24.21.0-win-x64"
NODE_SHA256 = "158f7685b44de51f6c0df1d153526cbcd3e1bc739a8dfc607721cef75de9e541"


class PreparationError(ValueError):
    pass


def _download(url, limit, token):
    token.raise_if_cancelled()
    data = BytesIO()
    with urlopen(url, timeout=60) as response:
        while chunk := response.read(512 * 1024):
            token.raise_if_cancelled()
            if data.tell() + len(chunk) > limit:
                raise PreparationError("Portable download exceeds its expected size.")
            data.write(chunk)
    return data.getvalue()


def _source(root, token):
    raw = _download("https://codeload.github.com/Balogh-System-Works/orsi-desktop/zip/" + REVISION,
                    32 * 1024**2, token)
    # Pin paths and uncompressed bytes, independent of GitHub ZIP timestamps and compression.
    contents = {}
    prefix = "orsi-desktop-" + REVISION + "/"
    with ZipFile(BytesIO(raw)) as archive:
        if sum(item.file_size for item in archive.infolist()) > 64 * 1024**2:
            raise PreparationError("Portable source is too large.")
        for item in archive.infolist():
            token.raise_if_cancelled()
            if item.is_dir():
                continue
            name = item.filename.removeprefix(prefix)
            if (name == item.filename or name in contents or "\\" in name or ":" in name
                    or any(part in {"", ".", ".."} for part in name.split("/"))):
                raise PreparationError("Invalid Portable source path.")
            contents[name] = archive.read(item)
    hashes = {name: sha256(data).hexdigest() for name, data in contents.items()}
    if sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest() != SOURCE_SHA256:
        raise PreparationError("Portable source verification failed.")
    for name, data in contents.items():
        token.raise_if_cancelled()
        # Match the accepted Windows checkout's text attributes, including LF-only Python and OFL files.
        path = root / name
        if (path.suffix in {".cmd", ".ts", ".svg", ".txt", ".md", ".json", ".lock", ".toml", ".ps1"}
                and not name.startswith("app/ui/assets/fonts/OFL-")):
            data = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(data)


def _node(root, token):
    data = _download(f"https://nodejs.org/dist/v24.21.0/{NODE}.zip", 64 * 1024**2, token)
    if sha256(data).hexdigest() != NODE_SHA256:
        raise PreparationError("Portable Node.js verification failed.")
    tools = root / "runtime/development-tools"
    tools.mkdir(parents=True, exist_ok=True)
    with ZipFile(BytesIO(data)) as archive:
        for item in archive.infolist():
            token.raise_if_cancelled()
            if item.filename.removeprefix(NODE + "/") not in {
                    "install_tools.bat", "nodevars.bat", "README.md", "CHANGELOG.md", "LICENSE"}:
                archive.extract(item, tools)
    (tools / NODE).rename(tools / "node")
    # Match the Windows npm prefix from Node 004 without using a host npmrc.
    (tools / "node/node_modules/npm/npmrc").write_bytes(b"prefix=${APPDATA}\\npm\r\n")


def _bootstrap(root, backend, token, progress):
    # The original project interpreter also carried these packages outside the GUI lock.
    lock = Path(__file__).resolve().parents[2] / "packaging/portable-project.lock"
    data = lock.read_bytes().replace(b"\r\n", b"\n")
    if sha256(data).hexdigest() != PROJECT_LOCK_SHA256:
        raise PreparationError("Portable project dependency lock does not match the approved release.")
    requirements = root / "packaging/portable-project.lock"
    requirements.write_bytes(data)
    env = process_environment(EXECUTION | {"processor_architecture", "processor_architew6432"})
    system = Path(env["SYSTEMROOT"]) / "System32"
    powershell = system / "WindowsPowerShell/v1.0/powershell.exe"
    home = root / ".setup"
    home.mkdir()
    isolated_home(env, home)
    env.update(TEMP=str(home), TMP=str(home), PATH=os.pathsep.join(map(str, (system, powershell.parent))))
    command = [str(powershell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
               "-File", str(root / "packaging/build-portable-runtime.ps1"), "-Backend", backend, "-Quiet"]
    _run(command, root, env, token)
    prepare_developer_tools(root, token, progress)
    progress(0, "Installing pinned Portable project packages…")
    python = root / "runtime/development-tools/python/python.exe"
    env["PIP_CONFIG_FILE"] = os.devnull
    _run([str(python), "-I", "-B", "-m", "pip", "--isolated", "install", "--no-compile",
          "--disable-pip-version-check", "--no-cache-dir", "--no-input", "--keyring-provider", "disabled",
          "--no-deps", "--only-binary=:all:", "--require-hashes", "--index-url", "https://pypi.org/simple",
          "-r", str(requirements)], root, env, token)


def _run(command, root, env, token):
    token.raise_if_cancelled()
    process = start_owned_process(command, cwd=root, env=env, job_memory_bytes=3 * 1024**3)
    try:
        deadline = monotonic() + 1800
        while process.poll() is None:
            token.raise_if_cancelled()
            if monotonic() >= deadline:
                raise PreparationError("Portable setup timed out. Check the connection and retry.")
            token.wait(0.1)
        token.raise_if_cancelled()
        if process.returncode:
            raise PreparationError("Portable runtime setup failed. Check free space and network access.")
    finally:
        process.close()


@contextmanager
def prepared_source(backend, token, progress):
    if restricted_local():
        raise PreparationError("Preparing Portable from upstream requires network access outside Restricted Local.")
    with TemporaryDirectory(prefix="orsi-") as directory:
        root = Path(directory)
        try:
            progress(0, f"Verifying {TAG} source…")
            _source(root, token)
            progress(0, "Preparing Portable Node.js…")
            _node(root, token)
            progress(0, f"Preparing {TAG} runtime and developer tools…")
            _bootstrap(root, backend, token, progress)
        except DeveloperToolsError as error:
            raise PreparationError(str(error)) from None
        except (OSError, BadZipFile, EOFError):
            raise PreparationError("Unable to prepare verified Portable files. Check the connection and retry.") from None
        yield root
