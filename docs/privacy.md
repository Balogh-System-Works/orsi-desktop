# Privacy, network access, and deletion

## What leaves the computer

Cloud mode sends the current input and selected conversation context to the selected
provider. Requests can also include file and image attachments, tool results, and
inspection screenshots. A native attachment may be sent for token counting before it
is sent for generation. With GPT Transcribe selected, Stop and Send upload the
finished recording. Opening the Models page can look up your account's model inventory.

The OpenAI HTTP connector uses the selected credential and the official API origin.
It ignores environment proxies and custom certificate paths, sends an app-controlled
header set, and refuses redirects. The optional SDK Responses WebSocket currently uses
the HTTP fallback. The API receives a cache correlation key for generation requests. Turns in one
conversation share a random key, which changes when the app restarts.
O.R.S.I. sends the Responses request with storage disabled. Provider retention depends
on the provider and account configuration.

**Subscription mode** sends the same kinds of content to OpenAI under your ChatGPT plan, through
OpenAI's Codex program on this computer. You sign in on OpenAI's page. Codex keeps that sign-in in
Windows' credential store or, where that isn't possible, in a file in `state/subscription`. That folder is outside
of the profile, so it is **not encrypted by the profile** and is not part of its backups. O.R.S.I. doesn't read the sign-in
and doesn't use the one you may have in Codex itself. Each profile signs in on its own. **Sign out** ends it, and
deleting the profile signs out and removes the folder. Codex's own tools, history and instructions are off, so O.R.S.I.'s
approvals still decide what happens. Codex saves a picture it generates to its folder without encryption. O.R.S.I.
imports the picture and deletes that copy. A recording for dictation is a temporary file there while it is transcribed.
Leftovers of a crash are removed at the next start. Codex can also log conversation text, so O.R.S.I. blocks its log file. Memory isn't used in this mode. The mode never falls back to Cloud or Local.
Your plan's own data settings at OpenAI apply.

**Subscription mode with Claude** sends the same kinds of content to Anthropic through Claude Code on this
computer. It uses the account that Claude Code is signed in with, so all O.R.S.I. profiles of this Windows user share
it. O.R.S.I. never reads that sign-in and offers no sign-out, because it also serves your own Claude Code. Keys and
provider settings in the environment are not passed on. Your Claude Code settings, instructions, hooks, plugins and saved sessions aren't used.

- Claude Code tells Anthropic the path of the working folder and some details about this computer.
- O.R.S.I. checks messages, files that Claude reads as a whole, and web requests for credentials before they are sent.
  Search results and command output go straight from Claude Code to Anthropic and **can't be checked first**.
- O.R.S.I.'s own folders, the private area and the usual places for keys are blocked for Claude's file tools. A command
  that you approve has your account's full access, as in the other modes.
- Conversations aren't saved by Claude Code. It does write long tool output to its own folder without encryption while a
  task is open. O.R.S.I. deletes it when Claude Code closes, at most ten minutes after the last answer, and after a
  crash the next time Claude is used.

Your plan's own data settings at Anthropic apply.

Switching to Cloud opens a separate conversation. Switching to Local can keep an
unsent draft in an empty conversation. Changing between Local, Cloud, ChatGPT and Claude in a
populated conversation separates its context.

**Memory** in General settings is on by default. Before each request, O.R.S.I.
searches your own messages from other saved chats and adds short, relevant excerpts: at
most 12 in Cloud mode and 4 in Local mode. A general question such as "What do you know about me?" adds up to
100 in Cloud mode, from as many chats as possible. It can also add which languages you write in,
which is detected on this computer. In Cloud mode those excerpts go to the selected provider
with the request. Replies, tool results, code blocks and messages with a recognizable
credential are never used for these excerpts. Memory only uses chats that had the same provider and API key,
or were also Local, and the same work folder. **Memory across folders** removes only the
folder limit. With an API key that isn't saved in the profile, chats from before a
restart no longer match. `/sources` requests and image generation use no memory.

To keep one thread out of memory in both directions, right-click it and choose
**Keep out of memory**. For a new chat, do this while its first message is still a draft.
The thread itself stays saved until you delete it. For a chat that is never saved, use a temporary chat. The search index stays in RAM. It is
built from the saved chats after an unlock and discarded at the next lock.

To find related things that use other words, Cloud mode with OpenAI sends each new request
(up to 2,000 characters) with the last few requests and reply of that chat, and your saved
messages to OpenAI's embeddings service, which
returns numbers that describe their meaning. This covers all your messages from chats that
used the same key, in every work folder, and each passage is normally sent once. It is billed
to your OpenAI account. Messages from Local chats or another key are never sent. The numbers
are saved in the profile without the text, encrypted if the profile is, and removed when you
delete a chat, keep it out of memory or turn Memory off. Local mode and other providers match
by words only.

With an OpenAI Cloud model, your messages are also sent to OpenAI in the background to note lasting
facts, preferences and decisions. This follows the same key rule, reads each message once and stops at
200,000 tokens a day, which are billed to your account. The facts are saved as readable sentences in the profile,
encrypted if the profile is, and removed when you delete a chat, keep it out of memory or turn Memory off.
**Remembered** in General settings shows them. **Forget** removes one there without changing the chat, and
keeps hashes and meaning numbers of it, without text, so it isn't noted again.

From those facts it also writes a short summary of you, saved the same way and sent with the first request of each
Cloud chat. It is removed when something it was written from is forgotten or deleted.

In Cloud mode O.R.S.I. can also search your earlier chats when a question needs it. What she finds, including
her own earlier replies, goes to the same provider that had those chats, and is saved with the chat that asked. Messages and
replies with a recognizable credential are left out.

Things you ask her to remember, or add yourself in **Remembered**, are saved as readable sentences, encrypted if the profile is. They stay
when you delete the chat or turn Memory off, until you use **Forget**. Those you add yourself are used with every
provider you choose. **Forget everything** removes all of it and stops the use of everything said until then.

A **Temporary chat** is held in RAM only and is erased when you end it, lock the profile or close
O.R.S.I. It doesn't use or add to memory. The provider still receives it. Files O.R.S.I. changes for
you stay, and Windows may write RAM to its page or hibernation file.

**Phone access** in General settings is off by default. When on, a browser that signs in with
the web password can read your threads, send messages, add to running work, stop runs and
answer reviews while the profile is unlocked. It can also open the pictures in your threads, see the settings that
apply, and choose the Cloud model and effort. You can send it files, dictate and talk to Live. The page keeps what it loads only in memory and clears it on
sign-out or lock. A picture you save stays on that device. O.R.S.I. listens only on this computer. If you connect it through Tailscale
Serve, traffic to your other devices goes through your Tailscale network. Details are in
[Phase 04 session API](phase-04-session-api.md) and [Phase 05 phone interface](phase-05-phone-interface.md).

Changing the working folder opens a separate chat by default. Turn on
**Keep chat when changing folders** in General settings to keep the transcript
visible and start fresh model context for the new folder.

To recall earlier workspace text, ask directly and name the topic. For example,
“What did we decide about caching in the previous workspace?” O.R.S.I. searches
earlier messages locally. A unique match can supply one earlier exchange for the
requested reply. In Cloud mode, that text goes to the selected provider under
the conversation’s existing recipient settings. The visible reply becomes part
of the current workspace’s conversation history.

To reuse an earlier file or image, explicitly attach a reviewed copy. To send
historical material to a new recipient, start a new chat and attach the sources
you want that recipient to process.

Replacing the Cloud credential requires that fresh submission even when the provider
and endpoint stay the same. To use only the text and files you are about to send,
attach the selected files and start the request with `/sources`. This applies to
one operation. Ordinary follow-ups can continue to use eligible chat history.

With Tool execution approval enabled, O.R.S.I. shows the exact search query and
recipient or the page's HTTPS URL before sending. With that setting off,
O.R.S.I. automatically authorizes requests allowed by policy. Each authorization
covers one exact request. A redirect to a new recipient requires a separate
request. Clicking a link opens the default browser with its own privacy rules.
Skill imports, online package installation, and website deployment make separate
requests when invoked.

Live voice receives speech while connected, delegated task status, and screened worker
progress commentary. Live receives the selected chat model name as background information.
For a single verified file change, the app can also send the operation and verified
status fields without filenames, paths or file contents. Requests such
as “keep the findings in chat” limit automatic Live
updates for that task to app-provided status. A direction such as “for this conversation,
keep all findings in chat” applies to work in that chat, including after a Live reconnect.
By default, connected Live sessions send screened final worker answers to OpenAI Live
without asking each time. Answers can include private information, even for local workers.
This default also applies to older profiles with no saved readback preference. Choose
**Settings → Voice → Worker answers → Manual readback** before connecting to keep worker
answers out of automatic readback. You can still send an excerpt from the task menu.
GPT Transcribe is a separate audio destination. Stop and Send upload
the finished dictation to OpenAI even while the chat model is Local.
The same applies to voice from a phone. Its sound goes to this computer, which sends it to OpenAI. The
computer never saves it.

[Customer confidentiality architecture](security-architecture.md) describes Restricted
Local launch, workspace controls and execution boundaries.

File tools exclude common credential stores and protected profiles. Cloud text and
tool results are checked for recognizable credentials. Decoded text attachments are
also checked against the selected key before encoding. The cloud reader checks
complete text files, skill references, and history snapshots before returning pages
or search snippets. Cloud file reads screen up to 8 MiB per file. Larger files
can be read in Local mode. Earlier cloud recall pages are refreshed from the
underlying history when needed.
Credential checks recognize common formats and structured assignments. Unrecognized
secrets and secrets in images or binary documents may still be sent.

Cloud tool results replace newly disclosed filesystem paths with local references
and mask recognizable paths in free-form output. Paths already supplied in tool
arguments can appear in the corresponding result. File text, search snippets,
and skill reference text retain their literal contents, including paths written
into that content. Initial Cloud prompts use home-relative folder names for
automatic filesystem guidance. A folder explicitly selected for project work
still supplies that working directory. The projection cannot reliably identify
paths embedded in arbitrary encodings, images, or other opaque data.
Local history keeps the original receipts.

Use Local mode or a redacted copy for private material. An approved project or shell
command runs with your account's filesystem and network permissions. Its environment
is minimized and package tools get a temporary home, but it is still executable code.

## Ordinary files and your private area

You decide where O.R.S.I. builds something. By default she works in ordinary folders, such as the workspace or your
Desktop. Those files are **not** encrypted by O.R.S.I. Any program or person with access to the folder can read them,
also while the profile is locked.

Ask her to build or keep something **privately** and she saves it in the private area of your encrypted profile. These
files are encrypted like your chats, open with the profile and close when it locks. O.R.S.I. writes no ordinary copy.
Without an encrypted profile she refuses instead of saving a plain file.

- **Settings → General → Private area** shows the files, copies your own files in, exports copies and deletes files. An
  exported copy is an ordinary file and is not protected.
- Text and pictures open right there, without an export. Pictures are decoded in memory and never written as a file. Common
  formats, SVG, AVIF, JPEG 2000 and Photoshop files work everywhere. HEIC photos and raw camera files need the image extensions of Windows.
- **Copy in** encrypts a copy of files or a whole folder. **The originals always stay where they are**, unencrypted. O.R.S.I.
  never deletes them. If you want a file to exist only in the private area, delete the original yourself.
- You can also ask O.R.S.I. to copy a file or folder there. She has the same reach as for ordinary copies. While **Tool execution
  approval** is on, a card shows the files first. The app does the work, so a Cloud model gets the names and locations, but not
  the content.
- **Hide this area** removes that entry. While it is hidden, O.R.S.I. can add new private files but can't list, read or
  change existing ones. Your password opens it under **Settings → Personal profile → Security**. Chats that mention
  private files are not hidden.
- Private files can be of any kind. Your disk limits their size, up to 500 GB for one file, and the profile quota grows
  when they need it. The profile holds up to 10,000 records in total, so pack a folder with thousands of files into one
  file first. In a chat, O.R.S.I. can work with text files of up to 8 MB.
- Unlocking checks that files over 64 MB are complete, but not every byte of them. Opening, exporting or backing them up does.
- Commands and other apps can't open private files, so code there is not run or tested. Export a copy to run it.
- A Cloud model receives what it writes and reads there, as in any chat.
- The text also stays in the chat that wrote or read it, encrypted with the profile. Deleting a private file doesn't
  remove it from that chat or from backups, and deleting the chat doesn't delete the file.
- If you lose both the password and the recovery key, private files can't be recovered.

## What deletion covers

Select an archived conversation in Personal Profile to remove the archive, its saved
agent runs, and unshared attachments from the active encrypted profile. Open another
conversation first if the one you want to remove is active. A separate confirmation
can remove all current managed backups, including those of unrelated records. If you
keep those backups, they can restore earlier versions of deleted conversations.
New Chat archives the current conversation with its run links. An explicit
non-archiving reset removes unarchived runs from the active encrypted profile
with the conversation. Unlinked records left by earlier resets cannot be identified
from an archive alone.

Deleting a conversation, keeping it out of memory or turning Memory off applies from the
next request, including in chats that already used it. Text that another chat's
replies repeated stays in that chat. The saved checkpoint of a long task keeps the request
as it was sent, including any excerpts, until you delete that task's own chat. An
interrupted task whose excerpts are no longer available will not resume.

Deleting records leaves shared assets, independent backups, exports, original files,
and copies already sent to other services. Whole-profile deletion also covers the
profile copies registered with O.R.S.I. Filesystem deletion does not guarantee physical
erasure. If some files are still held open, the app reports that cleanup is pending.

New inspection screenshots travel in memory for the live turn. Recovery checkpoints
omit the pixels. Saved tool receipts can include checks, image digests, and opaque
references. Older app versions wrote PNGs under application
state in the verification folder. Those older files and any pre-existing plaintext
logs are outside conversation deletion.
