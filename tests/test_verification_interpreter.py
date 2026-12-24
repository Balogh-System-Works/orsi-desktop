"""Checks run in the interpreter that has their libraries and leave the project folder clean."""
from dataclasses import replace
import os
from pathlib import Path
import sys

import pytest

from app.capabilities import project_verification as verification
from app.capabilities.contracts import CapabilityErrorCode, CapabilityExecutionError
from app.capabilities.shell_run import ShellRunCapability
from tests.support.receipts import assessment, command, page, review
from tests.test_filesystem_read_text import context


def approved(tool, arguments, ctx):
    parsed = tool.validate_arguments(arguments)
    return replace(ctx, authorized_resource=str(tool.permission_resource(parsed, ctx)),
                   authorized_resource_identity=tool.permission_resource_identity(parsed, ctx))


def verify(tool, project, executable, code):
    arguments = {"project_path": str(project), "kind": "test", "executable": executable, "arguments": ["-c", code]}
    result = tool.invoke(arguments, approved(tool, arguments, context(project)))
    assert result.success, result.error
    return result.output


@pytest.fixture
def two_interpreters(monkeypatch):
    """Plain python lacks the document libraries, as on portable installations."""
    application = verification._bundled_python(desktop=True)
    if application is None:
        pytest.skip("Requires the portable runtime")
    project = Path(sys.executable).resolve()
    if project == application:
        project = application.parents[1] / "development-tools/python/python.exe"
    if not project.is_file():
        pytest.skip("Requires a second interpreter")
    monkeypatch.setattr(verification, "_bundled_python", lambda *, desktop=False: application if desktop else project)
    return project, application


def test_application_alias_is_bound_to_the_exact_interpreter(tmp_path, monkeypatch):
    monkeypatch.setattr(verification, "_APPLICATION_ROOT", tmp_path)
    with pytest.raises(CapabilityExecutionError) as missing:
        verification.project_command("app_python", [])
    assert missing.value.code == CapabilityErrorCode.NOT_FOUND
    for folder in ("runtime/python", "runtime/development-tools/python"):
        (tmp_path / folder).mkdir(parents=True)
        (tmp_path / folder / "python.exe").write_bytes(b"fixture")
    application = tmp_path / "runtime/python/python.exe"
    project = tmp_path / "runtime/development-tools/python/python.exe"
    assert verification.project_command("app_python", ["check.py"]) == ([str(application), "check.py"], (application,))
    assert verification.project_command("python", [])[1] == (project,)


def test_missing_library_names_the_other_interpreter_and_stays_failed(tmp_path, two_interpreters):
    project, application = two_interpreters
    tool = verification.ProjectVerifyCapability(tmp_path / "state")
    failed = verify(tool, tmp_path, "python", "import openpyxl")
    assert not failed["passed"] and failed["command"][0] == str(project) and "app_python" in failed["hint"]
    passed = verify(tool, tmp_path, "app_python", "import openpyxl")
    assert passed["passed"] and passed["command"][0] == str(application) and "hint" not in passed
    # Other failures say nothing about the interpreter.
    for code in ("import not_a_real_library", "assert False, \"No module named 'openpyxl'\""):
        other = verify(tool, tmp_path, "python", code)
        assert not other["passed"] and "hint" not in other


def test_repeated_check_replaces_the_failure_only_when_it_passes():
    assert review("Fix it.", command(code=1)).failures
    assert not review("Fix it.", command(code=1), command(key="again")).failures
    assert review("Fix it.", command(code=1), command(code=1, key="again")).failures


def test_page_count_explains_reviews_of_earlier_versions():
    old = page(1, "b"), assessment(1)
    new = page(2, "a"), assessment(2)
    assert review("Create forecast.xlsx", *old, *new).notes == [
        "forecast.xlsx: 1 of 2 pages were visually reviewed in the final version. Other reviews cover earlier versions."]


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell")
def test_powershell_leaves_no_module_cache_in_the_project(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    tool = ShellRunCapability()
    try:
        # PowerShell saves its module cache about ten seconds after a module scan.
        arguments = {"workdir": str(project), "command": "Get-Module -ListAvailable | Out-Null; Start-Sleep -Seconds 12"}
        result = tool.invoke(arguments, approved(tool, arguments, context(project)))
        assert result.success and result.output["command_succeeded"], result
    finally:
        tool.shutdown()
    assert list(project.iterdir()) == []
