# Getting started

The public bootstrap targets Windows 11 x64 with Windows PowerShell 5.1 and the Windows copies of `curl.exe` and `tar.exe`. Use a writable local folder. A standard Windows account is sufficient for the intended setup. Keep different installations and profiles in separate locations. The first setup requires internet access.

## Start O.R.S.I.

Clone `https://github.com/Balogh-System-Works/orsi-desktop.git` or extract the source ZIP, then double-click `ORSI.exe`. It runs the same setup and verification as `ORSI.cmd` without showing a terminal. The first download or a repair can take several minutes before the splash appears. Use `ORSI.cmd` for visible progress and diagnostics.

The launcher prepares the portable CPython 3.12 runtime and dependencies and then opens the existing profile screen. The installed runtime includes MinGit for agent Git operations. A Git client is only needed in advance if you choose to clone the source. The launcher scopes PowerShell execution policy to its installer process. An enforced organizational policy can still block it.

Allow 5 GiB of free space for downloads, temporary staging and the cloud runtime with Office previews. The first setup or a repair needs HTTPS access to GitHub Releases, PyPI, the Playwright browser CDN, download.documentfoundation.org and their download hosts. Browser inspection uses the application-local Chromium shell. Verified runtimes work offline. Online provider, web search and Live voice features still require network access.

Source setup automatically prepares [Office previews](office-preview.md) for DOCX, PPTX and XLSX. The private engine occupies about 1.50 GiB. If Office setup fails, Desktop can still start. Run `ORSI.cmd --verify-bootstrap` to retry and verify all three formats. This command reports a failure if Office remains unavailable.

## Use Desktop in the background

On Windows, closing the Desktop window leaves O.R.S.I. in the notification
area. Click its icon or launch the same installation again to reopen the
current session. An active reply keeps running. A pending approval still
requires your decision and keeps its original expiry time. Closing the window
stops microphone capture and disconnects Live voice. Reconnect to talk again.

**Closing the window leaves the profile unlocked.** Use **Lock** in Personal
profile before leaving a shared computer, or configure the idle lock.
Locking or switching the profile stops its work. Sleep suspends availability.

Right-click the icon and choose **Quit O.R.S.I.** to cancel active work and
wait for shutdown before moving the installation or its data. If Windows
cannot register the tray icon at startup, closing the window exits instead.
To start this installation at sign-in, choose **Launch at Windows sign-in**
in the tray menu. This is off by default and uses the current Windows account.
Uncheck it before moving the folder. The normal launcher and profile unlock
rules still apply. Exported Portable nodes retain their original lifecycle.

## Update a Git clone

Use a regular Windows checkout of [Balogh-System-Works/orsi-desktop](https://github.com/Balogh-System-Works/orsi-desktop) with its own `.git` folder, a clean `main` branch and a single official `origin`. HTTPS, `git@github.com:` and `ssh://git@github.com/` origins are supported. Existing clones can keep `poetaservus/orsi-desktop` as their local origin. The updater leaves Git configuration unchanged and fetches directly from the organization. For versions before `41fca88`, see [one-time recovery](#recover-a-clone-that-missed-an-updater-change) first.

Source ZIPs, linked worktrees and exported portable nodes do not support in-app updates. The app uses bundled Git. You need no terminal or system Git for this workflow.

1. Open **Settings → About**. The version shows the installed revision when available. **Not checked** means no comparison has run.
2. Select **Check for updates**. Before each fetch, including the maintenance recheck, O.R.S.I. makes an anonymous HTTPS request to `api.github.com` for repository ID `1483823659`. The public, non-fork repository must match the organization's name, clone URL and default branch `main`. Git downloads repository objects and refreshes `origin/main`. The app compares revisions locally. Checking leaves the branch, application files, runtime and profile alone.
3. Review the current and available revisions, incoming count and up to eight recent commit summaries. Finish tasks and voice sessions and save other work. Choose **Update and restart** and confirm. Cancel leaves the app open.
4. Leave the maintenance window open. The app closes normally and releases the profile. Windows PowerShell rechecks GitHub, fast-forwards to the exact approved commit and runs the launcher's runtime verification. Changed dependencies may require the same downloads and disk space as setup. After verification, `ORSI.cmd` opens the desktop with normal profile selection and sign-in. A locked profile still requires unlocking.

O.R.S.I. never checks automatically, sends update telemetry or uses a model for updates. GitHub receives ordinary connection and Git protocol information. The updater does not send profile data or credentials. Application source is kept separate from the profile locator, vaults, settings, conversations, custom skills, models and workspace. The updater refuses overlapping changes and leaves profile contents encrypted where applicable.

### If an update stops

- **Repository verification failed.** Check access to `api.github.com` and `github.com`. Wait before retrying a rate-limited request. The updater refuses redirects and cannot fetch when GitHub's identity response is unavailable or unexpected. If the identity differs, stop and contact a maintainer.
- **Blocked before installation.** Verify the origin and branch. Finish other Git operations, setup or updates. Have local edits, untracked files, unusual Git settings, protected paths or diverging history reviewed. Preserve your work. The app never switches branches, stashes, discards edits or rolls back data.
- **Connection failed or revision changed.** Check GitHub access and check again to review the latest revision. For missing bundled Git, close the app and reopen `ORSI.cmd`.
- **Interrupted or locked files.** Wait for the maintenance window to finish and close programs using the folder. The local text file `.git/orsi-update` records the previous revision, approved revision and last completed stage. Nothing resumes automatically. For `approved` or `closed`, check that the checkout is clean and at either recorded revision before retrying. If Git reports partial changes or a stale lock, preserve the folder and get help reviewing the checkout before restarting. Avoid a hard reset or cleanup.
- **Setup or restart failed.** For `updated`, check disk space, network access and `runtime/.bootstrap/install.log`, then open `ORSI.cmd` to retry runtime verification. For `verified` or `launched`, reopen the same launcher if the app did not appear. Keep your existing profile and recovery material. Never create a replacement profile as a repair step.

### Recover a clone that missed an updater change

Check your installed revision against the history of `main` before updating.

- From `41fca88` onward, use **Settings → About**. These versions check GitHub's stable repository ID and can reach the organization even with the former origin.
- From `c601de9` through `76f23cb`, the updater only accepts the former origin and fetches from its fixed address. GitHub may still serve it, but these versions cannot verify the transfer. Use the verified procedure below for the first update, especially if you already changed your origin.
- From `4d1d745` through `09e6cf2`, the updater blocks the addition of `ORSI.exe`. Earlier builds have no in-app updater. These clones require a manual update.

Changing `origin` alone cannot upgrade an old updater. Use this procedure only for a standard, trusted clone. Run each step separately in PowerShell in the installation folder with Git available. Stop on any error or unexpected result.

1. Close O.R.S.I. and wait for maintenance and setup to finish. Check the interruption guidance above. Preserve your existing installation, profiles, credentials, recovery material, workspace, models and runtime. Check that you have a current secure backup of important data. Never share credentials or private diagnostics.
2. Run `git status --short --branch`, `git remote get-url --all origin` and `git rev-parse HEAD`. Record the current revision. Continue only on a clean `main` with one official origin and no local commits, unfinished operations, custom hooks or URL rewrites. For local work, unusual Git settings or uncertainty, leave everything in place and get help reviewing the checkout.
3. Open [GitHub's repository identity record](https://api.github.com/repositories/1483823659) directly. Check that the address did not redirect, `id` is `1483823659`, `private` and `fork` are false, `visibility` is `public` and `default_branch` is `main`. Require `full_name` to match `Balogh-System-Works/orsi-desktop` and `clone_url` to match the URL below. Stop if unavailable or inconsistent. Review the latest [main commit](https://github.com/Balogh-System-Works/orsi-desktop/commits/main/) and record its full 40-character hash.

4. Fetch without following redirects or changing your configured remote. Cancel any credential prompt. Continue only if the fetch succeeds.

   ```powershell
   $source = 'https://github.com/Balogh-System-Works/orsi-desktop.git'
   git -c http.followRedirects=false -c credential.helper= -c core.hooksPath=NUL -c fetch.fsckObjects=true fetch --no-tags --no-recurse-submodules $source refs/heads/main
   ```

5. Run `$target = git rev-parse --verify 'FETCH_HEAD^{commit}'` and display `$target`. Require an exact match with the hash you reviewed. Run `git rev-list --left-right --count "HEAD...$target"` and require zero on the left. Review `git diff --name-status HEAD $target`. Stop if any change overlaps local files, ignored data, profiles, credentials, workspace, models or runtime storage. Manual Git operations bypass the app's path checks.
6. Only after approving those changes, run `git -c core.hooksPath=NUL merge --ff-only --no-edit --no-autostash --no-overwrite-ignore $target`. If blocked, preserve the folder and seek help. Confirm `git rev-parse HEAD` equals `$target` and the checkout is clean. Run `.\ORSI.cmd --verify-bootstrap` and, on success, reopen `.\ORSI.cmd` with your existing profile. Check for updates again in **Settings → About**.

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

Each deployment downloads the [approved Portable source](portable-maintenance.md) and prepares its dependencies in a temporary folder. No GitHub account, token or system Git is required. Allow several minutes and internet access to GitHub, PyPI, NuGet, Node.js and the Playwright download hosts. Keep at least 5 GiB free for a cloud deployment on one drive, plus space for personal data. Local inference needs additional disk space and downloads. Restricted Local mode stops before connecting.

Desktop checks the source and application files, then verifies the staged node before publishing it. Missing downloads or verification failures stop deployment. The Desktop checkout and installed executables are never used as a fallback. The selected profile, workspace, speech packs and optional local model files remain personal inputs.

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
