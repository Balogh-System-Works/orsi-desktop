"""A synthetic AtlasDB-style delivery through the real local tools.

The model is scripted and free. Files, shell, git, Chromium, LibreOffice, PDF
rendering, tests and the build are real. The order follows the production
incident: check everything, update the documentation, commit, rerun the tests,
then answer. When the runtime asks for more verification, this agent does the
work again and commits it, as the production model did.
"""
from collections import Counter
from copy import deepcopy

from app.agent.bootstrap import build_agent_runtime
from app.security.host_access import HostAccessPolicy
from app.settings.agent import AgentFeatureConfig
from tests.test_artifact_verification import preview
from tests.test_t3_inspection_followthrough import image_messages
from tests.test_t3_orchestration import Replay, call, run_arguments
from app.inference.protocol import ModelResponse

EXPLICIT = ("Create AtlasDB Studio, a local web app with a PDF user manual and an Excel performance benchmark. "
            "Run the tests and run the build. Verify the PDF manual. Check the web app in the browser.")
INFERRED = ("Create AtlasDB Studio, a local web app with a PDF user manual and an Excel performance benchmark. "
            "Run the tests and run the build.")
ANSWER = "AtlasDB Studio is ready. Open index.html to start. The tests and the build passed."

SOURCES = {
    "app.py": "def total(rows):\n    return sum(row['amount'] for row in rows)\n",
    "index.html": ('<!doctype html><link rel="icon" href="data:,"><link rel="stylesheet" href="styles.css">'
                   '<h1 id="title">AtlasDB Studio</h1><button id="run">Run query</button><p id="out">Idle</p>'
                   '<script src="app.js"></script>'),
    "styles.css": "body{font:20px Arial;margin:24px}button{padding:8px}",
    "app.js": "document.querySelector('#run').onclick=()=>{document.querySelector('#out').textContent='3 rows'}",
    "test_atlasdb.py": ("import unittest\nfrom app import total\n\nclass Totals(unittest.TestCase):\n"
                        "    def test_total(self):\n        self.assertEqual(total([{'amount': 2}, {'amount': 3}]), 5)\n\n"
                        "if __name__ == '__main__':\n    unittest.main()\n"),
    "build_deliverables.py": (
        "from openpyxl import Workbook\nfrom reportlab.pdfgen.canvas import Canvas\n"
        "pdf = Canvas('manual.pdf', invariant=True, pagesize=(300, 400))\n"
        "for page in (1, 2):\n    pdf.drawString(40, 260, f'AtlasDB manual page {page}')\n    pdf.showPage()\n"
        "pdf.save()\nbook = Workbook()\nbook.active.append(['Query', 'ms'])\nbook.active.append(['Join', 12])\n"
        "book.save('benchmark.xlsx')\n"),
}


class AtlasAgent(Replay):
    supports_native_attachment_tools = True

    def __init__(self, project, *, answer=ANSWER, tail=(), diligent=True):
        super().__init__(())
        self.project, self.answer, self.diligent = project, answer, diligent
        self.finals, self.answered = 0, False
        self.serial = 0
        self.url = preview(project)
        self.plan = [self.write(name, text) for name, text in SOURCES.items()]
        self.plan += [self.shell("& $env:ORSI_APP_PYTHON -I -B build_deliverables.py"),
                      self.verify("test"), self.verify("build"),
                      *self.browser(), *self.pages("manual.pdf", [1, 2]), *self.pages("benchmark.xlsx", [1]),
                      self.write("README.md", "Open index.html."),
                      self.write("TEST_REPORT.md", "All checks passed."), self.commit("Deliver AtlasDB Studio"),
                      self.verify("test"), self.verify("build"), *tail]

    def act(self, name, arguments):
        self.serial += 1
        return call(name, arguments, f"atlas-{self.serial}")

    def write(self, name, text):
        return self.act("filesystem.write_text", {"path": str(self.project / name), "text": text})

    def shell(self, command):
        return self.act("shell.run", {"workdir": str(self.project), "command": command})

    def commit(self, message):
        return self.shell("git init -q 2>$null; git add -A 2>$null; git -c user.name=Atlas "
                          f"-c user.email=atlas@localhost.invalid commit -q --allow-empty -m '{message}'; git status --short")

    def verify(self, kind):
        arguments = ["-B", "test_atlasdb.py"] if kind == "test" else [
            "-B", "-c", "compile(open('app.py').read(), 'app.py', 'exec')"]
        return self.act("project.verify", dict(kind=kind, project_path=str(self.project), executable="python",
                                               arguments=arguments))

    def browser(self):
        return [self.act("project.inspect", dict(self.url, steps=[
                    dict(action="text", target="#title", value="AtlasDB Studio"), dict(action="click", target="#run"),
                    dict(action="text", target="#out", value="3 rows")])), self.assess(-1)]

    def pages(self, name, pages):
        return [self.act("project.inspect", dict(kind="document", project_path=str(self.project / name), pages=pages,
                                                 timeout_seconds=60)),
                *[self.assess(index) for index in range(len(pages))]]

    def assess(self, index):
        self.serial += 1
        identity = f"atlas-{self.serial}"
        def respond(messages):
            caption = image_messages(messages)[-1]["content"][0]["text"]
            keys = caption.split("Image IDs in order: ")[1].split(", ")
            return call("project.assess", dict(image_id=keys[index], status="no_defect_seen", detail="Readable."), identity)
        return respond

    def verify_again(self):
        return [*self.pages("manual.pdf", [1, 2]), *self.browser(),
                self.shell("Add-Content TEST_REPORT.md 'Reviewed again.'"), self.commit("Record complete manual page review"),
                self.verify("test"), self.verify("build")]

    def respond_with_capabilities(self, messages, capabilities):
        self.requests.append((deepcopy(messages), capabilities))
        if self.answered and self.diligent:
            self.plan, self.answered = self.verify_again(), False
        if self.plan:
            item = self.plan.pop(0)
            return item(messages) if callable(item) else item
        self.finals, self.answered = self.finals + 1, True
        return ModelResponse.text(self.answer)


def workspace(tmp_path):
    app, project = tmp_path / "application", tmp_path / "BENCHMARK_ATLAS"
    app.mkdir()
    project.mkdir()
    return app, project, HostAccessPolicy.full_local(application_root=app, user_home=tmp_path, acknowledged=True)


def deliver(tmp_path, request, *, agent=None, capability_names=None, **options):
    app, project, policy = workspace(tmp_path)
    model = agent(project) if agent else AtlasAgent(project, **options)
    runtime = build_agent_runtime(model, config=AgentFeatureConfig(filesystem_stat_enabled=True,
        filesystem_read_text_enabled=True, filesystem_write_text_enabled=True, full_local_read_enabled=True,
        project_verify_enabled=True, project_inspect_enabled=True, shell_run_enabled=True),
        portable_root=app, state_directory=app / "state", host_access_policy=policy)
    runtime.set_approval_requester(lambda record: runtime.resolve_approval(record.approval_id, True))
    try:
        extra = {} if capability_names is None else {"capability_names": capability_names}
        result = runtime.run([{"role": "user", "content": request}], **run_arguments(app, project, policy), **extra)
    finally:
        runtime.shutdown()
    return result, model, project


def measure(result, model):
    tools = Counter(item.call.capability for item in result.settled_calls)
    return dict(status=result.status.value, fulfillment=result.fulfillment, answer_published=bool(
        result.assistant_text and model.answer in result.assistant_text), model_requests=len(model.requests),
        proposed_answers=model.finals, tool_calls=len(result.settled_calls), **{k: tools[k] for k in sorted(tools)})
