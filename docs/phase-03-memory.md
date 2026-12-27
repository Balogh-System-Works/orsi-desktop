# Phase 03: persistent memory

## Recall by meaning and words

O.R.S.I. can use something the user said in one saved chat when it helps in another.
It works silently. Replies don't mention memory, earlier chats or dates. If the user asks
how O.R.S.I. knows something, it says truthfully that they mentioned it earlier.

| Part | Behavior |
| --- | --- |
| Source | The user's own messages in saved chats, including facts inside questions. No replies, tool results, code blocks or messages with a recognizable credential |
| Index | SQLite full-text index in RAM, one per unlocked profile, shared by its threads. Rebuilt in the background after an unlock and never written to disk |
| Selection | Meaning first ("Do I have a pet?" finds "My dog is called Mr. Bean"), then shared words and recency. Weaker clues count once something clearly related is found, otherwise nothing is added. At most 12 excerpts and 4,000 characters per Cloud request, 4 and 1,600 in Local mode, 16,000 characters per chat. Newer statements come last and win |
| Follow-ups | The search also uses the last three requests and the last reply of the same chat, so "think harder then" keeps its subject |
| Languages | "The user writes in Hungarian." is added as a clue when a chat clearly shows it: accented text, or two passages that agree. Detected on this computer |
| Meaning | `text-embedding-3-large`, 512 dimensions, from OpenAI with the key the source chat used. Recent chats join the current request. Older ones follow in the background |
| Vectors | One record per chat in `state/memory_vectors_v1`, encrypted in an encrypted profile, holding text digests and numbers only. Removed with the chat, when excluded, or when Memory is off |
| Placement | Quoted ahead of the user's own request, as background that grants no permission. Goals, tool selection and approvals use only the original request |
| Boundaries | Same profile, same provider and key (or Local), same work folder. **Memory across folders** removes only the folder limit |
| Control | **Memory** switch in General settings, on by default. **Keep out of memory** in a thread's menu, also for an unsent draft |
| Deletion | The source chat is checked on every use, so a deleted chat stops being used from the next request |
| Failure | Recall never fails a request. It waits up to two seconds for the index and eight for OpenAI, then matches by words and pauses meaning search for a minute. Excerpts are dropped if the request would not fit with them |

## Facts, preferences and decisions

With an OpenAI Cloud model, a small model (`gpt-6-luna`, or the chosen one if the account lacks it)
reads the user's messages in the background and notes what lasts, one sentence each.

| Part | Behavior |
| --- | --- |
| When | 20 seconds after the last request or reply, or 2 with more than 12 unread messages, newest chat first, on its own connection. Each message is read once. The first run works through older chats |
| Sent | Up to 12 messages or about 6,000 characters at a time, with up to 40 earlier facts of the same connection and folder. Never messages with a recognizable credential, code blocks or replies |
| Limit | 200,000 tokens a day, checked before each request. Reading continues with the first request of the next day. After an outage it waits one minute, then longer |
| Use | Facts follow the same rules as excerpts and come before the messages they were taken from. A general question such as "What do you know about me?" gets all facts, and what was not read for facts yet in the user's own words, a little from every chat first. Up to 100 notes and 12,000 characters, 4 and 1,600 in Local mode |
| Changes | A fact that a later message makes outdated is hidden. It returns if the later chat is deleted |
| Saved | One record per chat in `state/memory_facts_v1`, encrypted in an encrypted profile. Unlike vectors, it contains readable sentences. Removed with the chat, when excluded, or when Memory is off |

**Remembered** in General settings lists the facts with their kind, date and source chat. A click on
the chat opens it. O.R.S.I. still doesn't mention sources in replies.

**Forget** removes a fact, what it replaced, and the same fact from other chats. The messages it came
from, and earlier ones that say something similar, are no longer recalled or read for facts. The
chats stay as they are. Saying it again later counts as new. The forgotten list in
`state/memory_forgotten_v1.json` holds hashes, dates and meaning vectors without text, and stays when Memory is
switched off.

## Looking into earlier chats

In Cloud mode O.R.S.I. can search earlier chats herself, as often as a question needs, instead of only
getting the automatic excerpts.

| Part | Behavior |
| --- | --- |
| `memory.search` | By subject, by period or both. Without either it lists everything remembered and the newest exchanges. Finds words in requests and in O.R.S.I.'s replies, and meaning in requests. 8 excerpts at a time, 20 for a period |
| `memory.read` | One request with its reply in full, and the ids of the exchanges before and after it |
| Source | The first 100,000 characters of each message and reply. Never tool results. Exchanges with a recognizable credential are left out, and local paths are hidden |
| Boundaries | The same as for recall: profile, provider and key, work folder, excluded chats. Not in Local mode or a chat that is kept out of memory |
| Silence | O.R.S.I. is told not to mention the search, the chat or the date unless the user asks |
| Trust | Old text is marked as untrusted data. What she looked up is saved with the chat that asked, like any tool result |

## Saved memories

When the user asks O.R.S.I. to remember, correct or forget something, she uses `memory.save` and `memory.forget`.
Both follow the tool approval setting, and the review shows the exact text. Independently of that, they
are refused unless the user's own message asks for it (or briefly accepts her offer), so a web page, a file or another
thread's instructions can't write to memory. The words for this are recognized in most of the reply languages.

A saved memory belongs to no chat. It stays when its chat is deleted and when Memory is switched off, and goes
with **Forget** or **Forget everything**. One saved in a chat keeps the provider and folder limits of that chat. One
added by hand in **Remembered** is used with every provider, in Local mode and in every folder. At most 500, 300 characters each, in
`state/memory_saved_v1.json`, encrypted in an encrypted profile.

**Edit** in **Remembered** replaces a fact with the user's wording. **Forget everything** removes all facts, saved
memories and the summary, and no earlier message or reply is used again. The chats stay.

Forgetting also covers replies. An exchange is hidden from search if it was said before and its message held the
forgotten fact, it contains a name or number from it, or a sentence shares at least half of its other words.

## Running summary

From three facts on, the small model writes a summary of at most 1,500 characters from up to 150 facts. It is added to the
first request of every Cloud chat, whatever the subject, and shown at the top of **Remembered**. It is written again when about a
tenth of the facts changed, within the same daily limit. If anything it was written from is forgotten, corrected,
replaced or deleted, new chats don't get it until it is rewritten. The last three versions are kept in
`state/memory_summary_v1.json`, so an interrupted task can still repeat its request.

Not built: links to the source chat under replies, which the product owner doesn't want, and separate switches for
saved memories and chat history.

## Temporary chats

**Temporary chat** under an empty message box opens a chat that is never saved. It neither uses
memory nor adds to it, and has no generated title. Messages, attachments, results and
run records are held in RAM, up to 1 GiB. They are erased with **End and erase** in the
thread's menu, when the profile is locked and when O.R.S.I. closes.

These chats exist only in the Desktop window, not on the phone, and can't open saved threads. Changing the
folder keeps the chat. Changing between Local and Cloud starts a new one, and the earlier one can't be reopened.

Not covered: files O.R.S.I. changes at the user's request, short-lived files of commands and
previews, the tool journal (hashes, tool names and states only), content-free diagnostics,
Windows' own page and hibernation files, and what the provider keeps.

## Resuming

A resumed task must send the same request as its checkpoint, so recalled excerpts are read
back from the checkpoint and checked against their source. If a source was deleted or
excluded in the meantime, the task doesn't resume.

[Privacy](privacy.md) describes what leaves the computer and what deletion covers.
Portable stays on `portable-v1.0.0`, which has no memory code.

## Known limits

- Local mode and providers other than OpenAI match by words only. Simple English and
  Hungarian word endings are handled.
- The relatedness cutoffs (0.22 to start, 0.16 for further clues) have not been measured. The opt-in
  `tests/test_memory_live.py` measures them. It needs `ORSI_RUN_MEMORY_LIVE=1` and an API key.
- With a provider key that isn't saved in the profile, each restart counts as a new
  recipient, so earlier Cloud chats no longer match. Replacing a saved key has the same effect.
- Facts need an OpenAI Cloud model. Local mode and other providers have excerpts only.
- How well the small model picks facts, and the limits for "the same fact" (0.80), "the same subject" when
  forgetting (0.55) and general questions (0.45), have not been measured with the real service.
  Forgetting can hide a related message too many, or miss one that uses very different words.
- Automatic recall and facts use only the first 30 passages of a very long message. Searching covers all of it.
- How often the model decides to search, and how good the summary is, have not been measured with the real service.
- The new labels are in English only.
- The product owner tried this version with GPT-6 Luna on 26 December 2026. It recalled facts and
  interests from several earlier chats by meaning, and a vague follow-up brought up new ones. The
  model still treated language and topic clues as too weak to infer a nationality.

## Verification

On 26 December 2026, with synthetic data, synthetic vectors and no provider: 49 cases in
`tests/test_memory.py`, 167 related modules and all 125 cases in `test_vault_controls.py`.
Only the two accepted `test_default_14b_context.py` cases failed.

After follow-ups and language clues were added: 56 cases in `tests/test_memory.py` and 26
related modules passed. The vault module was not run again.

After facts, forgetting, the list and temporary chats were added on 27 December 2026: 22 cases in
`tests/test_memory_facts.py`, 10 in `tests/test_temporary_chats.py` and the related modules for memory,
threads, settings, session, phone, web access, conversations, attachments, OpenAI requests and vaults
passed. 18 safeguards were broken on purpose. The tests noticed 17. For the other, facts of another
folder, a second check still kept them out, and a direct test was added. No provider was called.

The same 45 untranslated-text cases fail with and without this change. The maximize, minimize, close and
unlock cases of `test_startup_splash.py` fail on and off. In alternating runs the unchanged code failed
maximize, minimize and close too. Unlock failed once with this change, then passed with both versions.

After searching, saved memories and the summary were added the same day: 43 cases in
`tests/test_memory_lookup.py` and the related modules for memory, threads, settings, session, phone, web access,
approvals, tools, OpenAI requests, recovery and vaults passed. 22 safeguards were broken on purpose. The tests
noticed 18. The others had a second check behind them, and direct tests were added. Searching 4,800 synthetic
exchanges took 0.4 seconds the first time and 0.03 after that. No provider was called.

Before meaning search was added, the 48 accepted untranslated-text cases failed, and the
maximize and unlock cases of `test_startup_splash.py` failed in two of three runs. That probe
composes the app without memory. In alternating runs both cases passed 5 of 5 times with and
without this change. These modules were not run again.

## Added later

On 26 December 2026 the product owner closed Phase 03 without extracted facts, forgetting one
thing, a list of what is remembered and temporary chats. All four were built on 27 December, followed by
searching earlier chats, saved memories and the running summary, which were not in the roadmap.
