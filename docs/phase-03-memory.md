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
- A chat kept out of memory is still a saved chat. There is no chat type that is never saved.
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

Before meaning search was added, the 48 accepted untranslated-text cases failed, and the
maximize and unlock cases of `test_startup_splash.py` failed in two of three runs. That probe
composes the app without memory. In alternating runs both cases passed 5 of 5 times with and
without this change. These modules were not run again.

## Deferred

On 26 December 2026 the product owner closed Phase 03 with these roadmap items left for later:

- Temporary chats that are never saved.
- Forgetting one thing without deleting its chat.
- A list of what is remembered, with the source chat.
- Extracted facts, preferences and decisions.
