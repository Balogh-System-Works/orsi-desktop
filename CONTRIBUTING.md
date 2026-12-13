# Contributing to O.R.S.I.

Open an issue for reproducible bugs or feature requests using synthetic examples. Discuss larger changes first. Submit one bounded change per pull request. Read [architecture](ARCHITECTURE.md), [setup](docs/getting-started.md), and [security](SECURITY.md) before touching related behavior.

Use the existing checkout for focused development checks when they can run safely there. Use an isolated checkout with a disposable profile and workspace when checking a clean install or repair, or when a check could alter existing runtimes, profiles, or workspaces. Keep credentials, user data, private audit material, bundled runtimes, model weights, and recordings out of commits. Preserve permission and recipient boundaries, existing copyright notices, and third-party attribution.

Reuse a compatible, verified runtime for focused tests. Run `ORSI.cmd --verify-bootstrap` when you need to provision or repair a runtime, or when the check exercises the bootstrap itself. Use a fresh bootstrap for checks that depend on a clean installation.

If the pinned test dependencies are missing or out of date, install them outside the managed runtime directory so the installer can continue to verify its contents. Run these commands from the checkout root in PowerShell.

```powershell
$env:PIP_CONFIG_FILE = 'NUL'
& .\runtime\python\python.exe -I -m pip --isolated install --only-binary=:all: --no-deps --require-hashes --upgrade --target state/pytest-deps -r packaging/public-test.lock
```

Select cases covering the affected boundary and use a fresh repository-local temporary directory for each run. This example checks retired Office history.

```powershell
$testTemp = Join-Path 'state' ('pytest-office-retirement-' + [guid]::NewGuid().ToString('N'))
& .\runtime\python\python.exe -I -B -c "import runpy, sys; sys.path.append('state/pytest-deps'); runpy.run_module('pytest', run_name='__main__')" tests/test_retired_office_history.py --basetemp $testTemp
```

Report which cases ran and which live or platform checks remain open. For documentation changes, verify links and commands. Follow the [security reporting process](SECURITY.md) for suspected vulnerabilities or disclosures.
