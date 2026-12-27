# O.R.S.I.

O.R.S.I. is a portable Windows desktop assistant for chat, document review, and project work. Its cloud-first setup uses OpenAI for inference while conversation storage, tool orchestration, and approval decisions run on your machine. An optional local backend supports compatible GGUF models.

## Quick Start

Clone the repository or extract the [source ZIP](https://github.com/Balogh-System-Works/orsi-desktop/archive/refs/heads/main.zip) to a writable folder, then double-click `ORSI.exe`. The first launch downloads portable Python and the pinned dependencies into `runtime/python` before the splash appears. Later launches verify and reuse that runtime. Open `ORSI.cmd` for the same setup with visible progress and diagnostics.

For a Git clone, open **Settings → About → Check for updates**. Review incoming commits and confirm **Update and restart** to update in place. Checks are manual. See [updates and recovery](docs/getting-started.md#update-a-git-clone).

The source bootstrap targets Windows 11 x64 with built-in Windows PowerShell 5.1. It installs Chromium for browser inspection, MinGit for agent Git operations and a private [LibreOffice preview engine](docs/office-preview.md). Allow 5 GiB of free space and an internet connection for initial cloud setup. Run `ORSI.cmd --verify-bootstrap` to check or repair the installation. Diagnostics are in `runtime/.bootstrap/install.log`. See the [setup guide](docs/getting-started.md) for troubleshooting and optional runtimes.

## Features

- Chat with documents or images, inspect projects, review proposed actions, and run approved file or shell operations.
- Organize conversations and projects, reopen encrypted history, and compact long conversations.
- Use /sources for a single request that draws only on the current text and selected attachments.
- Choose a model, personality, theme, or interface language. Install and explicitly select compatible skills.
- Use push-to-talk transcription or opt-in OpenAI Live voice where your account and device support them.

## Office and PDF files

With shell execution enabled, O.R.S.I. can read, create and modify files in the approved workspace using bundled Python. Microsoft Office and a system Python installation are unnecessary. After a dependency update, launch `ORSI.cmd` online once so setup can rebuild and verify the runtime.

The `shell.run` description directs the agent to use `& $env:ORSI_APP_PYTHON -I -B` in PowerShell, even when a separate project Python is installed. Review the command and destination before approving. The agent should save a new copy unless you explicitly request an overwrite, then reopen the output and check its contents before reporting success. These are instructions for the agent. The shell runs with your account's permissions.

- **Excel, Word and PowerPoint** use openpyxl for `.xlsx`, python-docx for `.docx` and python-pptx for `.pptx`. Legacy `.xls`, `.doc` and `.ppt` files are unsupported. Saving can discard features the library does not understand. openpyxl preserves formula expressions but cannot recalculate them. Cached results may be stale or missing.
- **PDF** generation uses ReportLab. Embed a font covering the required Unicode characters. pypdf extracts text, merges, splits and reorders pages, and works with compatible forms. Image-only scans require OCR, which is not included. Editing page structure does not provide general text replacement or layout reflow.

Reopening checks file structure and selected content. Visual checks for clipping, font appearance and pagination require separate inspection.

## Providers and models

The shipped OpenAI Responses configuration lists gpt-6-luna and gpt-6.1-sol. Settings can discover models available to the connected account subject to the application's model contracts. Voice settings offer compatible OpenAI Live and transcription models, and a separately installed local Vosk pack. Local CPU and CUDA builds require a supported GGUF model and an appropriate runtime. The [shipped profile definitions](config/cloud.json) and [local model configuration](config/model.json) list the packaged defaults.

**Subscription mode** uses your ChatGPT plan in place of an API key. It needs OpenAI's Codex program, version 0.178 or later, installed on the same PC. Choose **Subscription** under **Settings → Models → Mode** and sign in once. The composer then offers only your plan's models, and the inspector shows how much of its limits is used. API and local models return when you change the mode back. Memory doesn't work in this mode yet.

Your Claude plan works in the same place through Anthropic's Claude Code, which must be installed and signed in on the same PC. Choose **Subscription · Claude**, or pick Claude in the composer's model list while you use a subscription. Claude Code works with its own file, command and web tools, and your O.R.S.I. approval settings apply to each of them. Voice, image generation and memory don't work with Claude yet.

## Privacy and security

Cloud requests can include prompts, selected conversation context, attachments, tool results, or microphone audio depending on the operation. Cloud credentials and recipient scope are handled separately from public web research and Live voice. Tool execution follows local permissions and approval settings. An approved general command runs with the Windows account's authority. Restricted Local disables the application's external connectors and general execution. See [privacy and deletion](docs/privacy.md), [security architecture](docs/security-architecture.md), and the [vulnerability reporting policy](SECURITY.md).

## Status and limitations

O.R.S.I. is in active development. Provider access, billing, and model availability depend on your account. The Office MCP integration is retired. Document attachment parsing and local display of compatible historical receipts remain available. See [architecture](ARCHITECTURE.md) and [contributing](CONTRIBUTING.md).

The source includes the Original and 2077 wallpapers, the Windows application icon, the animated startup splash, and both built-in alert sounds. Model weights and optional private skills are installed separately. See the [portable node setup](docs/getting-started.md#deploy-a-portable-node) to export a ready-to-run copy from the app.

## Licensing

O.R.S.I. is licensed under the [Apache License 2.0](LICENSE). See the [project notice](NOTICE). Included third-party components keep their own terms. See [third-party notices](THIRD_PARTY_NOTICES.md).
