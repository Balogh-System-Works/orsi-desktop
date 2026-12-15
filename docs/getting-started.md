# Getting started

The public bootstrap targets Windows 11 x64 with Windows PowerShell 5.1 and the Windows copies of `curl.exe` and `tar.exe`. Use a writable local folder. A standard Windows account is sufficient for the intended setup. Keep different installations and profiles in separate locations. The first setup requires internet access.

## Start O.R.S.I.

Clone `https://github.com/poetaservus/orsi-desktop.git` or extract the source ZIP, then double-click `ORSI.exe`. It runs the same setup and verification as `ORSI.cmd` without showing a terminal. The first download or a repair can take several minutes before the splash appears. Use `ORSI.cmd` for visible progress and diagnostics.

The launcher prepares the portable CPython 3.12 runtime and dependencies and then opens the existing profile screen. The installed runtime includes MinGit for agent Git operations. A Git client is only needed in advance if you choose to clone the source. The launcher scopes PowerShell execution policy to its installer process. An enforced organizational policy can still block it.

Allow 2 GiB of free space for downloads, temporary staging, and the cloud runtime. The first setup or a repair needs HTTPS access to GitHub Releases, PyPI, and the Playwright browser CDN, including their download hosts. Browser preview inspection uses the application-local Chromium shell installed by the launcher. A valid runtime can be reused offline. Online provider, web search, and Live voice features still require network access.

## Update a Git clone

Versions released before `ORSI.exe` may block this new file during an in-app update. For a clean clone on `main` with the original upstream, close O.R.S.I. and run `git pull --ff-only` once to pick up launcher support.

Use a regular Windows checkout of [poetaservus/orsi-desktop](https://github.com/poetaservus/orsi-desktop) with its own `.git` folder, a clean `main` branch and the original `origin`. Source ZIPs, linked worktrees and exported portable nodes do not support in-app updates. The app uses bundled Git. You need no terminal or system Git for this workflow.

1. Open **Settings → About**. The version shows the installed revision when available. **Not checked** means no comparison has run.
2. Select **Check for updates**. Git contacts GitHub directly over public HTTPS, downloads repository objects and refreshes `origin/main`. The app compares revisions locally. Checking leaves the branch, application files, runtime and profile alone.
3. Review the current and available revisions, incoming count and up to eight recent commit summaries. Finish tasks and voice sessions and save other work. Choose **Update and restart** and confirm. Cancel leaves the app open.
4. Leave the maintenance window open. The app closes normally and releases the profile. Windows PowerShell rechecks GitHub, fast-forwards to the exact approved commit and runs the launcher's runtime verification. Changed dependencies may require the same downloads and disk space as setup. After verification, `ORSI.cmd` opens the desktop with normal profile selection and sign-in. A locked profile still requires unlocking.

O.R.S.I. never checks automatically, sends update telemetry or uses a model for updates. GitHub receives ordinary connection and Git protocol information. The updater does not send profile data or credentials. Application source is kept separate from the profile locator, vaults, settings, conversations, custom skills, models and workspace. The updater refuses overlapping changes and leaves profile contents encrypted where applicable.

### If an update stops

- **Blocked before installation.** Verify the origin and branch. Finish other Git operations, setup or updates. Have local edits, untracked files, unusual Git settings, protected paths or diverging history reviewed. Preserve your work. The app never switches branches, stashes, discards edits or rolls back data.
- **Connection failed or revision changed.** Check GitHub access and check again to review the latest revision. For missing bundled Git, close the app and reopen `ORSI.cmd`.
- **Interrupted or locked files.** Wait for the maintenance window to finish and close programs using the folder. The local text file `.git/orsi-update` records the previous revision, approved revision and last completed stage. Nothing resumes automatically. For `approved` or `closed`, check that the checkout is clean and at either recorded revision before retrying. If Git reports partial changes or a stale lock, preserve the folder and get help reviewing the checkout before restarting. Avoid a hard reset or cleanup.
- **Setup or restart failed.** For `updated`, check disk space, network access and `runtime/.bootstrap/install.log`, then open `ORSI.cmd` to retry runtime verification. For `verified` or `launched`, reopen the same launcher if the app did not appear. Keep your existing profile and recovery material. Never create a replacement profile as a repair step.

## Troubleshoot setup

- **Download failed.** Check the connection to GitHub and PyPI. Reopen `ORSI.cmd` to retry.
- **Extraction or install failed.** Check drive space and write access. Use a shorter local folder if Windows reports an overly long path.
- **Repair could not publish the runtime.** Close the O.R.S.I. window from this folder, then retry.
- **PowerShell is blocked by organizational policy.** Ask your administrator about running the reviewed local installer.

Review `runtime/.bootstrap/install.log` for the failed operation and native exit code. Review local paths and other diagnostic details before sharing an excerpt. For a terminal-only check, `ORSI.cmd --verify-bootstrap` runs the same installer without opening the desktop.

## Configure a profile and provider

Create a fresh profile from the profile screen and choose encryption for saved personal data. For cloud use, select Cloud in the chat interface and configure OpenAI in the API settings with a key from your own provider account. Keep the key session-only or explicitly save it in an encrypted profile. The named environment variable OPENAI_API_KEY is supported by the cloud backend where environment credential lookup is enabled. Avoid putting a credential in versioned configuration, shell commands shared in reports, or issue text.

The shipped config declares local as the initial mode and does not fall back automatically to a local model for cloud errors. Choose Cloud before sending with a cloud-only runtime. For local inference, choose an installed model in Settings. A missing key or model requires setup before inference can run.

## Optional runtimes

For CPU or CUDA inference, close the app and run the reviewed builder from the source checkout. Replace `cpu` with `cuda` for a compatible NVIDIA GPU and driver. Allow 8 GiB of free space for CUDA setup and obtain compatible GGUF weights separately. Offline speech model weights also ship separately. [Push-to-talk and Vosk setup](offline-voice.md).

    powershell -NoProfile -ExecutionPolicy Bypass -File .\packaging\build-portable-runtime.ps1 -Backend cpu

## Deploy a portable node

Deployment prepares portable project Python and virtualenv on demand and reuses the app’s bundled Git. If bundled Git is missing, deployment downloads the pinned MinGit release. The first export may need internet access to NuGet, PyPI, or GitHub.

In **Settings → Personal profile**, select **Deploy portable node…** and choose a new destination folder. Choose a fresh node for an empty profile, or explicitly select the current profile to bring its data with you. Launch `ORSI.cmd` from the exported folder. A prepared node includes its application runtime and can start offline. Cloud inference still needs network access and provider credentials.

## Store and move data

The portable launcher resolves application configuration, models, state and runtime relative to its own checkout. A portable profile uses profiles/ within the installation. Windows-local profiles are stored under the Windows local application data directory. Keep a separate profile for separate work. Close the app before moving the folder. Store a copy of recovery material independently and keep your own backups. [Privacy and deletion](privacy.md).

Vault key rotation retains the previous encrypted profile. Recovery was tested by terminating the O.R.S.I. process before and after the active profile switched. Durability during sudden physical power loss remains unverified.

New encrypted profiles use Argon2id with 256 MiB of memory and three passes. Older profiles use the parameters recorded in their headers. In **Settings → Personal profile → Security**, **Upgrade password derivation** uses your current password to rewrap the existing data keys. Previously copied headers can still unlock those data keys with their matching credentials. **Rotate vault keys** creates fresh data keys.

The new Argon2id default was benchmarked on one Windows host. Performance on low-memory hardware remains unverified. Upgrade recovery was tested by terminating the O.R.S.I. process before and after header replacement. Durability during sudden physical power loss remains unverified.

To restore an encrypted backup, use the password or recovery key that belonged to that backup and choose a different password for the restored profile. O.R.S.I. creates fresh encryption keys, applies the current Argon2id defaults, and verifies the copy before selecting it. The original backup keeps its original credentials and protection. Set up a new recovery key from the restored profile's Security settings if you want recovery enabled there.

Stopping the O.R.S.I. process abruptly during restore can leave an inactive encrypted staging directory at the chosen destination. Process termination was tested before and after the profile switch. Restore durability during sudden physical power loss remains unverified.

To start without the app's cloud connectors or general execution, set ORSI_RESTRICTED_LOCAL=1 in the launch environment for that session. Local inference needs the optional model runtime. Exact permissions and operating-system boundaries are described in [security architecture](security-architecture.md).

## Develop

To rebuild the unsigned GUI launcher from the repository root, use a Visual Studio Developer Command Prompt with the .NET Framework C# compiler (Roslyn 5.13 for the included build).

```bat
csc /nologo /target:winexe /platform:x64 /deterministic+ /optimize+ /win32icon:app\ui\assets\orsi-app.ico /out:ORSI.exe packaging\Launcher.cs
```

The [contributing guide](../CONTRIBUTING.md) describes the focused offline test selection. Review commands before enabling shell tools or running project code supplied by others.

Both archive-audit cases of `test_delete_archive_cascades_run_nodes_and_handles_managed_backup_choice` reproduced on baseline `8514f65`, with the managed backup kept and with it discarded. Both fail before restoration because the expected run audit record is unavailable. The restore changes leave these failures open. [Archive-audit test](../tests/test_privacy_security.py#L572)
