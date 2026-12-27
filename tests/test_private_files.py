"""The user's private area in the encrypted profile. Synthetic data, no provider, no real profile."""
import os
from pathlib import Path
from threading import Timer
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")  # On the desktop, a click of the user could close a tested window.

import pytest

from app.capabilities.private_files import PRIVATE_CAPABILITIES
from app.conversation.orchestrator import ConversationService
from app.conversation.store import ConversationStore
from app.inference.protocol import ModelResponse
from app.vault.attachments import VaultAttachmentStore
from app.vault import private_files as area_module
from app.vault.private_files import CopyStopped, PrivateFileError, PrivateFiles, checked_name
from app.vault.types import InvalidCredentials, VaultError, VaultLocked
from tests.test_auto_compaction import Script, call, setup  # noqa: F401
from tests.test_memory import profile

MARKER = "Quokka-Lighthouse"
TEXT = f"# Architecture\n\nThe {MARKER} service talks to the queue.\n"
PASSWORD = b"synthetic test password 2027!"
NAMES = [capability.name for capability in PRIVATE_CAPABILITIES]


@pytest.fixture
def area(tmp_path):
    (tmp_path / "installation").mkdir()
    with profile(tmp_path) as manager:
        yield SimpleNamespace(manager=manager, files=PrivateFiles(manager.session), root=tmp_path)


def readable(folder):
    """Files on the disk that contain the marker, in their name or their text."""
    return [path for path in folder.rglob("*") if path.is_file() and path.name != ".lease"
            and (MARKER in path.name or MARKER.encode() in path.read_bytes())]


def test_a_private_file_is_only_ciphertext_on_disk_and_closes_with_the_profile(area):
    area.files.write(f"{MARKER}/readme.md", TEXT.encode(), expected=None)
    assert area.files.read(f"{MARKER}/readme.md")[2].decode() == TEXT
    assert readable(area.root) == []
    area.manager.lock()
    for action in (area.files.entries, lambda: area.files.read(f"{MARKER}/readme.md"),
                   lambda: area.files.write("b.md", b"b", expected=None)):
        with pytest.raises(VaultLocked):
            action()
    area.manager.unlock(PASSWORD)
    again = PrivateFiles(area.manager.session)
    assert [file.name for file in again.entries()] == [f"{MARKER}/readme.md"]
    assert again.read(f"{MARKER}/readme.md")[2].decode() == TEXT


@pytest.mark.parametrize("name", ["", "/a", "a/", "a//b", "../a", "a/../b", "C:/a", "C:\\a", "a:b", "con", "x/NUL.txt", "a.", "a ",
                                  "a\nb", "a\u202eb", "x" * 1001, "/".join("a" * 65)])
def test_unsafe_names_are_refused(name):
    with pytest.raises(PrivateFileError):
        checked_name(name)


def test_names_ignore_case_and_changes_need_the_version_that_was_seen(area):
    files = area.files
    assert checked_name("docs\\a.md") == "docs/a.md"
    files.write("Docs/A.md", b"one", expected=None)
    name, version = files.find("docs/a.md")
    assert name == "Docs/A.md"
    with pytest.raises(PrivateFileError):
        files.write("docs/a.md", b"two", expected=None)
    files.write("docs/a.md", b"two", expected=version)
    with pytest.raises(PrivateFileError):
        files.delete("docs/a.md", expected=version)
    for clash in ("docs", "Docs/A.md/more"):
        with pytest.raises(PrivateFileError):
            files.write(clash, b"x", expected=None)
    assert [file.name for file in files.entries()] == ["Docs/A.md"] and files.read("docs/a.md")[2] == b"two"
    files.delete("docs/a.md", expected=files.find("docs/a.md")[1])
    assert files.entries() == []


@pytest.fixture
def small_parts(monkeypatch):
    """Parts of 1 KB, so that a few KB behave like a file of many GB."""
    monkeypatch.setattr(area_module, "PART_BYTES", 1024)


def records(area):
    return [path for path in area.manager.vault().list_paths() if path.startswith(("private_files/", "private_parts/"))]


def allowed(path):
    """Every original may be copied."""


def state(folder):
    """Every file and folder below it with its content and its date. Copying must never change any of it."""
    return {str(path.relative_to(folder)): (path.read_bytes() if path.is_file() else None, path.stat().st_mtime_ns)
            for path in sorted(Path(folder).rglob("*"))}


def test_a_file_in_parts_is_whole_encrypted_replaced_and_deleted_without_leftovers(area, small_parts):
    data = (MARKER.encode() + bytes(range(256))) * 40
    area.files.write("big.bin", data, expected=None)
    assert len(records(area)) == 1 + -(-len(data) // 1024) and readable(area.root) == []
    assert [tuple(file) for file in area.files.entries()] == [("big.bin", len(data))]
    area.manager.lock()
    area.manager.unlock(PASSWORD)
    files = PrivateFiles(area.manager.session)
    assert files.read("big.bin")[2] == data
    with pytest.raises(PrivateFileError):
        files.write("BIG.bin", b"x" * 5000, expected=None)
    files.write("big.bin", data[::-1], expected=files.find("big.bin")[1])
    assert files.read("big.bin")[2] == data[::-1] and len(records(area)) == 1 + -(-len(data) // 1024)
    files.write("big.bin", b"small", expected=files.find("big.bin")[1])
    assert files.read("big.bin")[2] == b"small" and len(records(area)) == 1
    files.write("big.bin", data, expected=files.find("big.bin")[1])
    files.delete("big.bin", expected=files.find("big.bin")[1])
    assert records(area) == []


@pytest.mark.parametrize("size", [0, 1, 1023, 1024, 1025, 2048, 2049])
def test_sizes_around_the_part_size_are_kept_exactly(area, small_parts, size):
    data = bytes(index % 251 for index in range(size))
    area.files.write("a", data, expected=None)
    assert area.files.read("a")[2] == data and area.files.size("a") == size


def test_parts_grow_so_that_large_files_need_few_records():
    gigabyte = 1024 ** 3
    for size in (gigabyte, 10 * gigabyte, 100 * gigabyte, 500 * gigabyte):
        part, count = area_module._split(size)
        assert part <= 512 * 1024 ** 2 and part * count >= size and count <= 1000
    assert area_module._split(100 * gigabyte)[1] <= 200
    with pytest.raises(PrivateFileError):
        area_module._split(501 * gigabyte)


def test_the_quota_grows_for_private_files_and_the_disk_still_limits_them(area, monkeypatch):
    vault = area.manager.vault()
    vault.set_quota(vault.usage_bytes() + 200_000)
    area.files.write("a", b"x" * 1_000_000, expected=None)
    assert vault.quota_bytes > vault.usage_bytes() and area.files.size("a") == 1_000_000
    monkeypatch.setattr(area_module.shutil, "disk_usage", lambda root: SimpleNamespace(free=1000))
    with pytest.raises(VaultError):
        area.files.write("b", b"x", expected=None)
    assert [file.name for file in area.files.entries()] == ["a"]


def test_an_interrupted_large_file_leaves_nothing(area, small_parts, monkeypatch):
    from app.runtime.cancellation import CancellationSource, TaskCancelled
    source = area.root / "big.bin"
    source.write_bytes(b"z" * 9000)
    stop = CancellationSource()
    counted = []

    def report(count):
        counted.append(count)
        if len(counted) == 4:
            stop.cancel()
    assert area.files.copy_in(area.files.plan_copy([source], allowed=allowed), token=stop.token, report=report) == []
    assert source.read_bytes() == b"z" * 9000
    assert records(area) == []
    with pytest.raises(TaskCancelled):
        area.files._save("x", source.open("rb"), 9000, expected=None, token=stop.token)


def damage(area, key):
    """Change one byte of one record on the disk."""
    vault = area.manager.vault()
    path = vault.root / "objects" / (vault.record_version(key) + ".bin")
    data = bytearray(path.read_bytes())
    data[len(data) // 2] ^= 1
    return path, bytes(data)


def test_damage_in_a_large_private_file_is_found_on_reading_and_keeps_the_rest_open(area, small_parts):
    from app.vault.types import RecoveryRequired
    area.files.write("big.bin", b"z" * 5000, expected=None)
    area.files.write("note.md", b"fine", expected=None)
    path, data = damage(area, [key for key in records(area) if key.startswith("private_parts/")][2])
    area.manager.lock()
    path.write_bytes(data)
    area.manager.unlock(PASSWORD)
    files = PrivateFiles(area.manager.session)
    assert files.read("note.md")[2] == b"fine"
    with pytest.raises(RecoveryRequired):
        files.read("big.bin")


@pytest.mark.parametrize("shorter", [True, False])
def test_unlock_still_notices_missing_parts_and_damaged_small_files(area, small_parts, shorter):
    from app.vault.types import RecoveryRequired
    area.files.write("big.bin", b"z" * 5000, expected=None)
    area.files.write("note.md", b"n" * 500, expected=None)
    key = next(key for key in records(area) if key.startswith("private_parts/")) if shorter else "private_files/note.md"
    path, data = damage(area, key)
    vault = area.manager.vault()
    area.manager.lock()
    path.write_bytes(data[:-10] if shorter else data)
    with pytest.raises(RecoveryRequired):
        vault.unlock(PASSWORD)


def test_a_backup_and_new_keys_keep_large_files(area, small_parts):
    from app.vault.engine import Vault
    from app.vault.session import ProfileSession
    data = bytes(range(256)) * 20
    area.files.write("big.bin", data, expected=None)
    copy = area.root / "copy"
    area.manager.vault().backup(copy)
    restored = Vault.restore(copy, area.root / "restored", password=PASSWORD, new_password=b"another synthetic password 9!")
    try:
        assert PrivateFiles(ProfileSession(restored)).read("big.bin")[2] == data
    finally:
        restored.lock()


def test_copying_a_folder_encrypts_the_copy_and_leaves_the_folder_untouched(area, small_parts):
    folder = area.root / "Project"
    (folder / "src/empty").mkdir(parents=True)
    (folder / "readme.md").write_bytes(TEXT.encode())
    (folder / "src/data.bin").write_bytes(MARKER.encode() + bytes(5000))
    before = state(folder)
    plan = area.files.plan_copy([folder], allowed=allowed)
    assert area.files.entries() == []  # Planning changes nothing.
    counted = []
    assert sorted(area.files.copy_in(plan, report=counted.append)) == ["Project/readme.md", "Project/src/data.bin"]
    assert area.files.read("Project/src/data.bin")[2] == MARKER.encode() + bytes(5000)
    assert state(folder) == before and sum(counted) == sum(size for _, _, size in plan)
    assert {path.name for path in readable(area.root)} == {"readme.md", "data.bin"}  # Only the originals.


def test_a_copy_refuses_everything_when_one_file_can_not_go(area):
    folder = area.root / "mine"
    folder.mkdir()
    for name in "ab":
        (folder / f"{name}.md").write_text(name)
    before = state(folder)
    area.files.write("B.md", b"private", expected=None)
    with pytest.raises(PrivateFileError) as error:
        area.files.plan_copy([folder / "a.md", folder / "b.md"], allowed=allowed)
    assert error.value.file == "b.md"

    def forbidden(path):
        raise PrivateFileError("Not from here.", path.name)
    with pytest.raises(PrivateFileError):
        area.files.plan_copy([folder / "a.md"], allowed=forbidden)
    assert [file.name for file in area.files.entries()] == ["B.md"] and state(folder) == before


def test_a_copy_of_more_files_than_the_profile_holds_starts_nothing(area, monkeypatch):
    source = area.root / "a.md"
    source.write_text("a")
    monkeypatch.setattr(type(area.manager.vault()), "available_personal_record_slots", lambda self: 1001)
    with pytest.raises(PrivateFileError, match="this many"):
        area.files.plan_copy([source], allowed=allowed)
    assert source.exists()


def test_an_original_that_grew_stops_the_copy_and_keeps_what_was_saved(area):
    folder = area.root / "mine"
    folder.mkdir()
    for name in "ab":
        (folder / f"{name}.md").write_text(name)
    plan = area.files.plan_copy([folder / "a.md", folder / "b.md"], allowed=allowed)
    (folder / "b.md").write_text("b and more")
    before = state(folder)
    with pytest.raises(CopyStopped) as stopped:
        area.files.copy_in(plan)
    assert stopped.value.saved == ["a.md"] and state(folder) == before


def test_nothing_in_the_private_area_can_delete_an_original():
    """The user's rule. The only file that may be removed is an incomplete export, made a moment before."""
    import re
    root = Path(area_module.__file__).parents[1]
    found = [line.strip() for name in ("vault", "capabilities", "ui") for line in (root / name / "private_files.py").read_text("utf-8").splitlines()
             if re.search(r"unlink|rmdir|rmtree|remove_verified|os\.remove|\.rename\(|os\.replace|trash", line)]
    assert found == ["target.unlink(missing_ok=True)  # Created here just now, and incomplete."]


def test_export_copies_a_project_and_never_replaces_or_enters_the_profile(area):
    area.files.write("tool/src/main.py", b"print(1)\n", expected=None)
    area.files.write("tool/readme.md", TEXT.encode(), expected=None)
    names = [file.name for file in area.files.entries()]
    target = area.root / "outside"
    target.mkdir()
    assert area.files.export(names, target) == 2
    assert (target / "tool/readme.md").read_bytes() == TEXT.encode()
    (target / "tool/src/main.py").unlink()
    with pytest.raises(PrivateFileError):
        area.files.export(names, target)
    assert not (target / "tool/src/main.py").exists()
    with pytest.raises(PrivateFileError, match="outside your profile"):
        area.files.export(names, area.manager.locator.root)


def test_the_choice_to_hide_is_kept_and_an_unreadable_one_stays_hidden(area):
    from app.vault.private_files import SETTINGS
    assert not area.files.hidden
    area.files.hide(True)
    assert PrivateFiles(area.manager.session).hidden
    area.files.hide(False)
    assert not PrivateFiles(area.manager.session).hidden
    area.manager.session.path(SETTINGS).write_bytes(b"broken")
    assert PrivateFiles(area.manager.session).hidden


def test_the_password_check_accepts_only_the_open_profiles_password(area):
    area.manager.vault().verify_password(current_password=PASSWORD)
    for wrong in (b"", b"another synthetic password"):
        with pytest.raises(InvalidCredentials):
            area.manager.vault().verify_password(current_password=wrong)
    assert area.files.entries() == []  # The profile stays open.


@pytest.fixture
def chat(tmp_path, setup):  # noqa: F811
    """One conversation whose records, like in the app, are in the same profile as the private area."""
    make, application, project, policy = setup
    (tmp_path / "installation").mkdir()
    services = []
    with profile(tmp_path) as manager:
        files = PrivateFiles(manager.session)
        state = manager.session.storage_path("state")

        def run(prompt, *responses, answer=None, **options):
            model = Script([*responses, ModelResponse.text("Done.")])
            model.context_length = 40000
            runtime, _, _ = make(model=model, private_state=state)
            store = ConversationStore(state / "conversation_v1" / f"chat-{len(services)}.json",
                                      attachment_store=VaultAttachmentStore(state / "conversation_v1/attachments"))
            service = ConversationService(model, store, agent_runtime=runtime, portable_root=application,
                allowed_read_roots=(project,), host_access_policy=policy, private_files=files)
            services.append(service)
            reviews = []
            if answer is not None:
                runtime.set_tool_approval_required(True)

                def review(record):
                    reviews.append((record.capability, record.approval_preview))
                    Timer(.05, lambda: service.resolve_approval(record.approval_id, answer(record))).start()
                service.set_approval_requester(review)
            service.run(prompt, **options)
            calls = store.turns()[-1].settled_calls
            return SimpleNamespace(calls=calls, results=[item.result for item in calls], reviews=reviews, model=model,
                                   service=service)
        try:
            yield SimpleNamespace(run=run, files=files, root=tmp_path, project=project, session=manager.session)
        finally:
            for service in services:
                service.shutdown()


def test_she_builds_reads_edits_and_deletes_privately_without_a_plain_copy(chat):
    done = chat.run("Design the app architecture and keep it private.",
        call("private.write", {"file": "app/architecture.md", "text": TEXT}, "1"),
        call("private.list", {}, "2"),
        call("private.read", {"file": "app/architecture.md"}, "3"),
        call("private.edit", {"file": "app/architecture.md", "old_text": "the queue", "new_text": "the database"}, "4"),
        call("private.write", {"file": "app/draft.md", "text": MARKER}, "5"),
        call("private.delete", {"file": "app/draft.md"}, "6"),
        answer=lambda record: True)
    assert [(item.call.capability, item.result.success) for item in done.calls] == [(name, True) for name in (
        "private.write", "private.list", "private.read", "private.edit", "private.write", "private.delete")]
    assert done.results[1].output["files"] == [{"file": "app/architecture.md", "bytes": len(TEXT.encode())}]
    assert done.results[2].output["text"] == TEXT
    assert [file.name for file in chat.files.entries()] == ["app/architecture.md"]
    assert chat.files.read("app/architecture.md")[2].decode() == TEXT.replace("the queue", "the database")
    assert [name for name, _ in done.reviews] == ["private.write", "private.read", "private.edit", "private.write", "private.delete"]
    assert done.reviews[0][1] == f"Create app/architecture.md\n\n{TEXT}"
    assert f"+The {MARKER} service talks to the database." in done.reviews[2][1]
    assert readable(chat.root) == [] and list(chat.project.iterdir()) == []
    prompt = "\n".join(message["content"] for message in done.model.requests[0] if message["role"] == "system")
    assert "private.write for every file" in prompt and "Otherwise work in ordinary folders" in prompt


def test_ordinary_work_still_goes_to_ordinary_files(chat):
    target = chat.project / "debug.ps1"
    done = chat.run("Write a debug script for another laptop.",
                    call("filesystem.write_text", {"path": str(target), "text": "Get-Date\n"}, "1"))
    assert done.results[0].success and target.read_text() == "Get-Date\n" and chat.files.entries() == []


def test_a_refused_review_saves_nothing(chat):
    done = chat.run("Keep this private.", call("private.write", {"file": "a.md", "text": MARKER}, "1"), answer=lambda record: False)
    assert not done.results[0].success and chat.files.entries() == [] and readable(chat.root) == []


def test_a_file_that_changes_during_the_review_is_not_overwritten(chat):
    chat.files.write("a.md", b"first", expected=None)

    def meanwhile(record):
        chat.files.write("a.md", b"second", expected=chat.files.find("a.md")[1])
        return True
    done = chat.run("Replace my private file.", call("private.write", {"file": "a.md", "text": "mine", "replace": True}, "1"),
                    answer=meanwhile)
    assert not done.results[0].success and chat.files.read("a.md")[2] == b"second"


def test_an_existing_file_is_only_replaced_when_that_was_asked(chat):
    chat.files.write("a.md", b"first", expected=None)
    done = chat.run("Save this privately.", call("private.write", {"file": "A.md", "text": "mine"}, "1"),
                    call("private.edit", {"file": "a.md", "old_text": "missing", "new_text": "x"}, "2"))
    assert [result.success for result in done.results] == [False, False] and chat.files.read("a.md")[2] == b"first"


def test_a_hidden_area_takes_new_files_and_tells_nothing_about_others(chat):
    chat.files.write("secret-name.md", MARKER.encode(), expected=None)
    chat.files.hide(True)
    done = chat.run("What is in my private area? Add a note there.", call("private.list", {}, "1"),
                    call("private.read", {"file": "secret-name.md"}, "2"),
                    call("private.write", {"file": "secret-name.md", "text": "x", "replace": True}, "3"),
                    call("private.delete", {"file": "secret-name.md"}, "4"),
                    call("private.write", {"file": "note.md", "text": "new"}, "5"))
    assert [result.success for result in done.results] == [False, False, False, False, True]
    assert not any(MARKER in str(result) for result in done.results)
    assert {file.name for file in chat.files.entries()} == {"secret-name.md", "note.md"}
    assert chat.files.read("secret-name.md")[2] == MARKER.encode()


def test_a_full_profile_reports_that_nothing_was_saved(chat, monkeypatch):
    from app.vault.types import QuotaExceeded

    def full(*args, **kwargs):
        raise QuotaExceeded("The encrypted profile has reached its quota.")
    monkeypatch.setattr(chat.files, "write", full)
    done = chat.run("Keep this private.", call("private.write", {"file": "a.md", "text": "x"}, "1"))
    assert "Nothing was saved" in done.results[0].error.message and "unencrypted" in done.results[0].error.message


def test_files_that_are_no_text_or_too_large_for_a_chat_are_refused_with_a_reason(chat, monkeypatch):
    from app.capabilities import private_files
    chat.files.write("photo.png", b"\x89PNG\0\0", expected=None)
    chat.files.write("latin.txt", b"caf\xe9", expected=None)
    chat.files.write("large.txt", b"x" * 2000, expected=None)
    monkeypatch.setattr(private_files, "_READABLE_BYTES", 1000)
    done = chat.run("Read my private files.", call("private.read", {"file": "photo.png"}, "1"), call("private.read", {"file": "large.txt"}, "2"),
                    call("private.edit", {"file": "latin.txt", "old_text": "caf", "new_text": "x"}, "3"))
    assert [item.error.message.split(". ")[0] for item in done.results] == [
        "This private file is not text", "This private file is too large to work with in a chat",
        "This private file is not UTF-8 text, so it can't be edited here"]
    assert chat.files.read("latin.txt")[2] == b"caf\xe9"


def test_a_long_list_of_names_comes_in_pages(chat):
    for index in range(30):
        chat.files.write(f"{index:02}-" + "n" * 900, b"", expected=None)
    done = chat.run("List my private files.", call("private.list", {}, "1"), call("private.list", {"skip": 22}, "2"))
    first, second = (item.output for item in done.results)
    assert first["total"] == 30 and first["next_skip"] == len(first["files"]) == 22 and len(second["files"]) == 8


@pytest.fixture
def copier(chat, monkeypatch):
    """The same conversation with file copies enabled, as in the shipped settings."""
    from app.security import write_policy
    from tests import test_auto_compaction
    flags = test_auto_compaction.AgentFeatureConfig
    monkeypatch.setattr(test_auto_compaction, "AgentFeatureConfig", lambda **kwargs: flags(**kwargs, filesystem_copy_enabled=True))
    check = write_policy.HostWritePolicy.resolve_copy_source
    # The usual test folder is below AppData, which is protected.
    monkeypatch.setattr(write_policy.HostWritePolicy, "resolve_copy_source",
                        lambda self, raw: Path(raw) if Path(raw).is_relative_to(chat.project) else check(self, raw))
    folder = chat.project / "Taxes"
    (folder / "2026").mkdir(parents=True)
    (folder / "a.md").write_bytes(TEXT.encode())
    (folder / "2026/b.bin").write_bytes(MARKER.encode() + bytes(5000))
    chat.folder, chat.before = folder, state(chat.project)
    return chat


def copy(path, identity="1"):
    return call("private.copy", {"source_path": str(path)}, identity)


@pytest.mark.parametrize("request_text", ["Copy my Taxes folder into my private area.", "Move my Taxes folder into my private area."])
def test_she_copies_a_folder_without_a_review_while_that_is_off(copier, request_text):
    done = copier.run(request_text, copy(copier.folder))
    output = done.results[0].output
    assert output["complete"] and output["copied"] == output["total"] == 2 and output["reason"] is None and done.reviews == []
    assert "unchanged" in output["originals"] and state(copier.project) == copier.before
    assert copier.files.read("Taxes/a.md")[2].decode() == TEXT and copier.files.read("Taxes/2026/b.bin")[2] == MARKER.encode() + bytes(5000)
    prompt = "\n".join(message["content"] for message in done.model.requests[0] if message["role"] == "system")
    assert "use private.copy with its exact path" in prompt and "never delete, move or empty it" in prompt
    # Nothing of the content went to the model.
    assert MARKER not in str(done.model.requests)


@pytest.mark.parametrize("answer", [True, False])
def test_with_reviews_on_she_copies_only_after_a_yes(copier, answer):
    done = copier.run("Copy my Taxes folder into my private area.", copy(copier.folder), answer=lambda record: answer)
    (name, preview), = done.reviews
    assert name == "private.copy" and str(copier.folder) in preview and "Taxes/2026/b.bin" in preview and "originals stay" in preview
    assert done.results[0].success is answer and len(copier.files.entries()) == 2 * answer and state(copier.project) == copier.before


def test_a_folder_that_changes_during_the_review_is_not_copied(copier):
    def meanwhile(record):
        (copier.folder / "new.md").write_text("new")
        return True
    done = copier.run("Copy my Taxes folder into my private area.", copy(copier.folder), answer=meanwhile)
    assert not done.results[0].success and "changed after the review" in done.results[0].error.message
    assert copier.files.entries() == []


def test_a_copy_that_can_not_start_says_why(copier):
    import os
    own = copier.root / "application" / "own.md"
    own.write_text("app")
    copier.files.write("Taxes/a.md", b"private", expected=None)
    copier.files.hide(True)
    done = copier.run("Copy these into my private area.", copy(own, "1"), copy(Path(os.environ["SystemRoot"]) / "win.ini", "2"),
                      copy(copier.folder, "3"), copy(copier.project / "missing.md", "4"))
    assert [item.success for item in done.results] == [False] * 4 and own.exists() and state(copier.project) == copier.before
    assert "Taxes/a.md" in done.results[2].error.message and "no file or folder" in done.results[3].error.message
    assert copier.files.read("Taxes/a.md")[2] == b"private" and len(copier.files.entries()) == 1


def test_a_hidden_area_takes_a_copied_file(copier):
    copier.files.hide(True)
    assert copier.run("Copy a.md into my private area.", copy(copier.folder / "a.md")).results[0].success
    assert copier.files.read("a.md")[2].decode() == TEXT and state(copier.project) == copier.before


def test_a_partly_failed_copy_reports_what_was_saved(copier, monkeypatch):
    original = copier.files._save

    def full(name, *args, **kwargs):
        if name.endswith("a.md"):
            raise PrivateFileError("The private area can't hold this many files.")
        return original(name, *args, **kwargs)
    monkeypatch.setattr(copier.files, "_save", full)
    plan = copier.files.plan_copy([copier.folder], allowed=allowed)
    monkeypatch.setattr(copier.files, "plan_copy", lambda *a, **k: sorted(plan))  # 2026/b.bin first.
    output = copier.run("Copy my Taxes folder into my private area.", copy(copier.folder)).results[0].output
    assert (output["complete"], output["copied"], output["private_files"]) == (False, 1, ["Taxes/2026/b.bin"])
    assert "can't hold" in output["reason"] and state(copier.project) == copier.before


@pytest.mark.parametrize("end", ["stop", "lock"])
def test_stopping_or_locking_during_her_copy_leaves_no_half_file_and_a_usable_runtime(copier, small_parts, monkeypatch, end):
    from threading import Event, Thread, enumerate as enumerate_threads
    from time import monotonic, sleep
    from app.runtime.cancellation import CancellationSource
    started, original = Event(), copier.files._save

    def slow(*args, report, **kwargs):
        def reported(count):
            started.set()
            sleep(.4)  # Longer than the runtime waits for a stopped tool.
            report(count)
        return original(*args, report=reported, **kwargs)
    monkeypatch.setattr(copier.files, "_save", slow)
    big = copier.project / "big.bin"
    big.write_bytes(b"z" * 20_000)
    before = state(copier.project)
    services, build, stop = [], ConversationService.__init__, CancellationSource()

    def built(self, *args, **kwargs):
        build(self, *args, **kwargs)
        services.append(self)
    monkeypatch.setattr(ConversationService, "__init__", built)
    turn = Thread(target=lambda: _quiet(lambda: copier.run("Copy big.bin into my private area.", copy(big),
                                                          cancellation_source=stop)), daemon=True)
    turn.start()
    assert started.wait(20)
    if end == "stop":
        stop.cancel()
    else:
        copier.session.lock()
    turn.join(20)
    assert not turn.is_alive() and state(copier.project) == before
    if end == "stop":
        assert not services[0].agent_runtime.executor.executor.snapshot.poisoned
        until = monotonic() + 10
        while any(thread.name == "orsi-private-copy" for thread in enumerate_threads()) and monotonic() < until:
            sleep(.05)
        assert copier.files.entries() == [] and not [key for key in copier.session._vault.list_paths() if key.startswith("private_parts/")]


def _quiet(action):
    """A stop or a closed profile ends the turn with an error. A mistake in the test itself must not look like one."""
    try:
        action()
    except (RuntimeError, VaultError):
        pass


def test_the_copy_tool_has_the_reach_of_ordinary_copies_or_does_not_exist(chat):
    done = chat.run("What can you do with private files?")
    assert "private.copy" not in done.service.agent_capabilities and "private.write" in done.service.agent_capabilities
    prompt = "\n".join(message["content"] for message in done.model.requests[0] if message["role"] == "system")
    assert "Only they can copy existing files in" in prompt and "never delete, move or empty it" in prompt


def test_a_profile_without_encryption_refuses_instead_of_losing_the_tools(tmp_path, setup):  # noqa: F811
    make, application, project, policy = setup
    (tmp_path / "installation").mkdir()
    with profile(tmp_path, encrypted=False) as manager:
        files = PrivateFiles(manager.session)
        model = Script([call("private.write", {"file": "a.md", "text": MARKER}, "1"), ModelResponse.text("Not possible.")])
        model.context_length = 40000
        runtime, _, _ = make(model=model)
        service = ConversationService(model, ConversationStore(tmp_path / "chat.json"), agent_runtime=runtime,
            portable_root=application, allowed_read_roots=(project,), host_access_policy=policy, private_files=files)
        try:
            assert set(NAMES) <= set(service.agent_capabilities)
            service.run("Build this privately.")
            error = service.store.turns()[-1].settled_calls[0].result.error
            assert "not encrypted" in error.message and "Nothing was saved" in error.message
            assert not (tmp_path / "first" / "private_files").exists() and list(project.iterdir()) == []
        finally:
            service.shutdown()


def test_a_recognized_credential_is_not_sent_to_a_cloud_model(area):
    from app.capabilities.contracts import CapabilityContext, CapabilityErrorCode, CapabilityExecutionError
    from app.capabilities.private_files import PrivateReadCapability
    from app.runtime.cancellation import CancellationSource
    area.files.write("keys.txt", b"x" * 20_000 + b" sk-synthetic", expected=None)

    def check(value):
        if "sk-synthetic" in value:
            raise CapabilityExecutionError(CapabilityErrorCode.PERMISSION_DENIED, "Credential found.")
    context = CapabilityContext(call_id="c", session_id="s", turn_id="t", portable_root=area.root, allowed_read_roots=(),
                                cancellation=CancellationSource().token, check_cloud_source=check)
    result = PrivateReadCapability(area.files).invoke({"file": "keys.txt"}, context)
    assert not result.success and result.output is None


def test_every_tool_that_needs_a_review_has_one():
    """A tool without a card is refused without a question, as happened to memory.save and memory.forget."""
    from importlib import import_module
    from pkgutil import walk_packages
    import app.capabilities
    from app.capabilities.contracts import Capability
    from app.ui.approvals import _SPECS
    for module in walk_packages(app.capabilities.__path__, "app.capabilities."):
        import_module(module.name)
    kinds, reviewed = [Capability], set()
    while kinds:
        kind = kinds.pop()
        kinds.extend(kind.__subclasses__())
        if kind.__module__.startswith("app.") and isinstance(getattr(kind, "name", None), str) and getattr(kind, "requires_exact_approval", False) is not False:
            reviewed.add(kind.name)
    assert {"memory.save", "memory.forget", "private.write"} <= reviewed <= set(_SPECS)


@pytest.mark.parametrize("capability", ["memory.save", "memory.forget", "private.copy", *(name for name in NAMES if name != "private.list")])
def test_each_review_can_be_shown_in_the_composer(capability):
    from time import monotonic
    from PySide6.QtWidgets import QApplication, QLabel, QPlainTextEdit, QWidget
    from app.ui.approvals import create_inline_approval
    QApplication.instance() or QApplication([])
    answers = []
    service = SimpleNamespace(resolve_approval=lambda identity, approved: answers.append(approved),
                              approval_status=lambda identity: "pending")
    record = SimpleNamespace(capability=capability, approval_id="a", approval_preview="app/readme.md", resource=None,
                             expires_at=monotonic() + 60)
    parent = QWidget()
    panel = create_inline_approval(parent, service, record, lambda: None)
    title = panel.findChild(QLabel, "approvalTitle").text()
    assert ("rivate" if capability.startswith("private") else {"memory.save": "Remember", "memory.forget": "Forget"}[capability]) in title
    assert panel.findChild(QPlainTextEdit, "approvalDetails").toPlainText() == "app/readme.md"
    panel.finish(True)
    assert answers == [True]
    parent.deleteLater()


def settle(dialog):
    """Wait for the window's background work and what it shows afterwards."""
    from PySide6.QtTest import QTest
    for _ in range(1000):
        if dialog._work is None:
            return
        QTest.qWait(10)
    raise AssertionError("The work did not finish.")


@pytest.fixture
def window(area):
    from PySide6.QtWidgets import QApplication
    from app.ui import private_files
    QApplication.instance() or QApplication([])
    (area.root / "mine").mkdir()
    dialog = private_files.PrivateFilesDialog(None, area.files)
    dialog.show()
    yield SimpleNamespace(dialog=dialog, mine=area.root / "mine")
    if area.manager.session is not None:
        area.manager.lock()


def test_the_window_copies_a_folder_and_leaves_it_untouched(area, window, monkeypatch):
    from PySide6.QtWidgets import QFileDialog
    folder = window.mine / "Project"
    folder.mkdir()
    (folder / "a.md").write_bytes(TEXT.encode())
    before = state(window.mine)
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: str(folder))
    window.dialog.copy_folder()
    settle(window.dialog)
    text = window.dialog.notice.text()
    assert "Copied in: 1 of 1." in text and "still in their folder" in text and window.dialog.list.count() == 1
    assert state(window.mine) == before and area.files.read("Project/a.md")[2].decode() == TEXT
    assert window.dialog.progress.isHidden() and window.dialog.copy_button.isEnabled()
    window.dialog.copy_folder()  # The same names again.
    settle(window.dialog)
    assert "with this name exists" in window.dialog.notice.text() and state(window.mine) == before


def test_the_window_does_not_copy_the_profile_into_itself(area, window):
    window.dialog._plan_copy([str(area.manager.vault().root / "header.json")])
    settle(window.dialog)
    assert "can't be copied into it" in window.dialog.notice.text() and area.files.entries() == []


@pytest.mark.parametrize("end", ["lock", "close"])
def test_locking_or_closing_during_a_copy_waits_and_changes_nothing(area, window, small_parts, monkeypatch, end):
    from threading import Event
    source = window.mine / "big.bin"
    source.write_bytes(b"z" * 20_000)
    started, original = Event(), area.files._save

    def slow(*args, report, **kwargs):
        def reported(count):
            started.set()
            __import__("time").sleep(.05)
            report(count)
        return original(*args, report=reported, **kwargs)
    monkeypatch.setattr(area.files, "_save", slow)
    window.dialog._copy(area.files.plan_copy([source], allowed=allowed))
    assert started.wait(10)
    if end == "lock":
        area.manager.lock()
        area.manager.unlock(PASSWORD)
    else:
        window.dialog.reject()
        assert window.dialog.isVisible()
        settle(window.dialog)
    assert source.read_bytes() == b"z" * 20_000 and PrivateFiles(area.manager.session).entries() == []


def test_the_preview_explains_files_it_can_not_show(area, window, monkeypatch):
    from app.ui import private_files
    area.files.write("a.bin", b"\1\0\2" * 50, expected=None)
    area.files.write("b.txt", b"x" * 3000, expected=None)
    area.files.write("c.png", b"\x89PNG\0", expected=None)
    monkeypatch.setattr(private_files, "_PREVIEW_BYTES", 2000)
    window.dialog.reload()
    for row, text in ((0, "not text"), (1, "too large"), (2, "image can't be shown")):
        select(window.dialog, row)
        assert window.dialog.body.toPlainText() == "" and text in window.dialog.body.placeholderText()
        assert window.dialog.contents.currentWidget() is window.dialog.body


def select(dialog, row):
    from PySide6.QtTest import QTest
    dialog.list.clearSelection()
    dialog.list.item(row).setSelected(True)
    for _ in range(2000):
        if dialog._looking is None:
            return
        QTest.qWait(10)
    raise AssertionError("The picture did not open.")


def drawn(kind, size=(60, 40), **options):
    from io import BytesIO
    from PIL import Image
    data = BytesIO()
    image = Image.new("RGB", size, "#3a6ea5")
    image.paste("#ff0000", (0, 0, size[0] // 2, size[1] // 2))
    image.save(data, kind, **options)
    return data.getvalue()


@pytest.mark.parametrize("name, kind", [("a.png", "PNG"), ("a.jpg", "JPEG"), ("a.webp", "WEBP"), ("a.gif", "GIF"), ("a.bmp", "BMP"),
    ("a.tif", "TIFF"), ("a.tga", "TGA"), ("a.avif", "AVIF"), ("a.jp2", "JPEG2000"), ("a.pcx", "PCX"), ("a.dds", "DDS"),
    ("wrong.png", "JPEG"), ("no ending", "PNG")])
def test_pictures_of_many_kinds_are_decoded_in_memory(name, kind, monkeypatch):
    from app.ui import image_decoding
    data = drawn(kind)
    monkeypatch.setattr("tempfile.mkstemp", lambda *a, **k: pytest.fail("A private picture must not reach the disk."))
    image = image_decoding.decode(data, name).image
    corner, rest = image.pixelColor(3, 3), image.pixelColor(56, 36)
    assert (image.width(), image.height()) == (60, 40) and corner.red() > 200 and rest.blue() > 120 and rest.red() < 100


def test_pictures_are_turned_bounded_and_drawings_are_sharp():
    from PIL import Image
    from app.ui import image_decoding
    turned = Image.Exif()
    turned[274] = 6
    for kind in ("JPEG", "AVIF"):
        image = image_decoding.decode(drawn(kind, exif=turned), f"a.{kind.lower()}").image
        assert (image.width(), image.height()) == (40, 60) and image.pixelColor(36, 3).red() > 200
    large = image_decoding.decode(drawn("PNG", (6000, 1500)), "a.png").image
    assert (large.width(), large.height()) == (4096, 1024)
    drawing = b'<svg xmlns="http://www.w3.org/2000/svg" width="24" height="12"><rect width="24" height="12" fill="#f00"/></svg>'
    assert image_decoding.decode(drawing, "a.svg").image.width() == 2048
    assert image_decoding.decode(drawn("ICO", (256, 256), sizes=[(16, 16), (256, 256)]), "a.ico").image.width() == 256


@pytest.mark.parametrize("name", ["a.png", "a.heic", "a.dng", "a.psd", "a.svg", "a", "a.pdf"])
def test_bytes_that_are_no_picture_are_refused(name):
    from app.ui import image_decoding
    for data in (b"", b"\0", b"%PDF-1.4\n\0", bytes(range(256)) * 40, drawn("PNG")[:40]):
        assert image_decoding.decode(data, name) is None


@pytest.mark.skipif(__import__("os").name != "nt", reason="Windows codecs")
def test_windows_codecs_give_the_same_picture():
    from app.ui import image_decoding
    image = image_decoding._windows(drawn("PNG", (6000, 1500)), "png").image
    assert (image.width(), image.height()) == (4096, 1024)
    assert image.pixelColor(3, 3).name() == "#ff0000" and image.pixelColor(4000, 1000).name() == "#3a6ea5"


def test_the_window_shows_a_picture_and_clears_it(area, window):
    from PySide6.QtTest import QTest
    from PIL import Image
    from io import BytesIO
    frames, moving = [Image.new("RGB", (30, 20), color) for color in ("red", "blue")], BytesIO()
    frames[0].save(moving, "GIF", save_all=True, append_images=frames[1:], duration=20, loop=0)
    for name, data in (("a.png", drawn("PNG")), ("b.gif", moving.getvalue()), ("c.jpg", b"Only words"), ("d.txt", TEXT.encode())):
        area.files.write(name, data, expected=None)
    dialog = window.dialog
    dialog.reload()
    select(dialog, 0)
    assert dialog.contents.currentWidget() is dialog.picture and dialog.picture.shown().width() == 60
    assert dialog.picture.place(dialog.picture.shown()).size() == dialog.picture.shown().size() / dialog.devicePixelRatioF()
    select(dialog, 1)
    seen = set()
    for _ in range(200):
        seen.add(dialog.picture.shown().pixelColor(5, 5).name())
        if len(seen) == 2:
            break
        QTest.qWait(10)
    assert len(seen) == 2
    for row, text in ((2, "Only words"), (3, TEXT)):
        select(dialog, row)
        assert dialog.contents.currentWidget() is dialog.body and dialog.body.toPlainText() == text and dialog.picture.shown() is None
    select(dialog, 1)
    picture = dialog.picture
    area.manager.lock()
    assert picture.shown() is None and picture._source is None and not dialog.isVisible()


@pytest.mark.parametrize("end", ["select", "lock", "close"])
def test_a_picture_that_is_still_opening_is_never_shown_late(area, window, monkeypatch, end):
    from threading import Event
    from PySide6.QtTest import QTest
    from app.ui import private_files
    started, original, opened = Event(), private_files.decode, []

    def slow(data, name):
        opened.append(name)
        started.set()
        __import__("time").sleep(.2)
        return original(data, name)
    monkeypatch.setattr(private_files, "decode", slow)
    for name, size in (("a.png", (60, 40)), ("b.png", (50, 40)), ("c.png", (70, 40))):
        area.files.write(name, drawn("PNG", size), expected=None)
    dialog = window.dialog
    dialog.reload()
    dialog.list.item(0).setSelected(True)
    assert started.wait(10)
    picture = dialog.picture
    if end == "select":
        dialog.list.clearSelection()
        dialog.list.item(1).setSelected(True)
        select(dialog, 2)
        assert picture.shown().width() == 70 and opened == ["a.png", "c.png"]
        return
    area.manager.lock() if end == "lock" else dialog.reject()
    assert picture.shown() is None and dialog._looking is None and not dialog.isVisible()
    QTest.qWait(50)
    assert opened == ["a.png"]


def test_long_lines_stay_inside_the_window(area, window):
    area.files.write("a.txt", (b"some words " * 60) + b"x" * 400, expected=None)
    window.dialog.reload()
    select(window.dialog, 0)
    body = window.dialog.body
    assert body.horizontalScrollBar().maximum() == 0 and body.document().firstBlock().layout().lineCount() > 5


def test_the_window_shows_exports_deletes_hides_and_clears_on_lock(area, monkeypatch):
    from PySide6.QtWidgets import QApplication, QFileDialog
    from app.ui import private_files
    app = QApplication.instance() or QApplication([])
    for name in ("a.md", "b.md"):
        area.files.write(name, f"{MARKER} {name}".encode(), expected=None)
    dialog = private_files.PrivateFilesDialog(None, area.files)
    dialog.show()
    assert dialog.list.count() == 2 and not dialog.export_button.isEnabled()
    dialog.list.item(0).setSelected(True)
    assert dialog.body.toPlainText() == f"{MARKER} a.md"
    target = area.root / "outside"
    target.mkdir()
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: str(target))
    dialog.export()
    settle(dialog)
    assert [path.name for path in target.iterdir()] == ["a.md"]
    dialog.list.item(0).setSelected(True)
    monkeypatch.setattr(private_files, "confirm", lambda *a: False)
    dialog.delete()
    assert dialog.list.count() == 2
    monkeypatch.setattr(private_files, "confirm", lambda *a: True)
    dialog.delete()
    assert [file.name for file in area.files.entries()] == ["b.md"] and dialog.list.count() == 1
    dialog.toggle_hidden()
    assert area.files.hidden and "password" in dialog.notice.text()
    dialog.toggle_hidden()
    assert not area.files.hidden
    dialog.list.item(0).setSelected(True)
    body, shown = dialog.body, dialog.list
    assert MARKER in body.toPlainText()
    area.manager.lock()
    assert body.toPlainText() == "" and shown.count() == 0 and not dialog.isVisible()
    app.processEvents()


def test_settings_hide_the_row_and_the_password_opens_the_area_again(tmp_path, monkeypatch):
    from app.conversation import orchestrator
    from tests.test_threads import desktop
    original = orchestrator.ConversationService.__init__
    shared = {}

    def composed(self, *args, **kwargs):
        """The synthetic desktop with the private area that startup adds."""
        original(self, *args, **{**kwargs, "private_files": shared.get("files")})
    monkeypatch.setattr(orchestrator.ConversationService, "__init__", composed)
    select = __import__("app.vault.profiles", fromlist=["ProfileManager"]).ProfileManager
    create = select.create

    def created(manager, *args, **kwargs):
        result = create(manager, *args, **kwargs)
        shared["files"] = PrivateFiles(manager.session)
        return result
    monkeypatch.setattr(select, "create", created)
    with desktop(tmp_path, encrypted=True) as owner:
        window, files = owner.window, shared["files"]
        panel, page = window.settings_panel, window.personal_profile_page
        assert not panel.private_area_row.isHidden()
        files.hide(True)
        panel.sync_private_area()
        assert panel.private_area_row.isHidden()
        monkeypatch.setattr(page, "_prompt_for_current_password", lambda *a: b"wrong synthetic password")
        page._open_private_area()
        assert not hasattr(page, "private_files_dialog") and "incorrect" in page.status.text()
        monkeypatch.setattr(page, "_prompt_for_current_password", lambda *a: PASSWORD)
        page._open_private_area()
        page.private_files_dialog.toggle_hidden()
        page.private_files_dialog.reject()
        assert not files.hidden and not panel.private_area_row.isHidden()


def test_real_composition_shares_one_private_area_with_every_thread(tmp_path, monkeypatch):
    from app import startup
    from app.settings.agent import AgentFeatureConfig
    from app.settings.paths import RuntimePaths
    from app.vault.profiles import ProfileManager
    from tests.test_openai_phase1 import config
    import app.vault.logging
    root = tmp_path / "installation"
    paths = RuntimePaths(root, root / "config", root / "models", root / "state")
    paths.ensure_directories()
    manager = ProfileManager(root)
    manager.create(tmp_path / "profile", password=PASSWORD)
    monkeypatch.setattr(startup, "PATHS", paths)
    monkeypatch.setattr(startup, "load_cloud_config", config)
    monkeypatch.setattr(startup, "load_model_config", lambda: None)
    monkeypatch.setattr(app.vault.logging, "configure_profile_logging", lambda session: None)
    try:
        main, _, error, _ = startup.build_application(profile_session=manager.session,
            agent_config_override=AgentFeatureConfig(filesystem_stat_enabled=True))
        assert main and not error and main.private_files.available
        for temporary in (False, True):
            thread, _, error, _ = main.open_thread(temporary=temporary)
            assert not error and thread.private_files is main.private_files
            assert set(NAMES) <= set(thread.agent_capabilities)
    finally:
        manager.lock()
