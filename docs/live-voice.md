# Live voice

Live is an opt-in OpenAI audio connection. Choose a model and voice in Voice settings, then connect with a supported account. Microphone audio is sent while connected. Delegated work uses the selected chat model. By default, Live receives screened progress and final answers for spoken readback. Review the worker answer and tool approval preferences before connecting. Disconnect when you finish. See [privacy and deletion](privacy.md) and [push-to-talk setup](offline-voice.md).

## Choosing a Live model

[GPT-Live-1.2](https://developers.openai.com/api/docs/models/gpt-live-1.2) is the default Live choice. New profiles still start with offline speech. Existing profiles keep their saved model. Choose **Settings → Voice → Speech model → GPT-Live-1.2** and open voice mode with OpenAI Cloud selected. If the project cannot start the session, check model access and reconnect. To roll back, disconnect, select **GPT-Live-1.1** in the same list and start a new session. The app never switches Live models on a connection error.

O.R.S.I. uses a [Live WebSocket](https://developers.openai.com/api/docs/guides/voice-websockets?api=live) with 24 kHz mono PCM16 audio and the default reply timing. Video is off. [Client delegation](https://developers.openai.com/api/docs/guides/live-delegation) keeps execution and approvals in the existing worker. Interrupting a spoken reply leaves delegated work running.

Choose **Mute microphone** in the voice options or task menu to send silence while keeping playback and work running. The microphone stays open locally. Mute survives a reconnect in the same window. Choose **Unmute microphone** to resume or **Disconnect Live** to stop the session.

Both versions [cost $0.05 per active audio minute](https://developers.openai.com/api/docs/pricing#live-session-duration), including muted time. The app records the final duration and estimated audio cost separately from chat token costs in session diagnostics. If the connection drops before final usage arrives, the last duration is provisional and no final cost is estimated.

## Live with a ChatGPT subscription

In Subscription mode, Live runs on your ChatGPT plan through Codex. Choose **Live · ChatGPT plan** under **Speech model**. Your plan decides which voice model answers. **Live voice** lists the voices available this way. The sound travels over WebRTC through a hidden page that can't open websites or the microphone. O.R.S.I. records and plays the sound as usual, and delegated work, approvals and screening stay the same. When a network holds up your voice, the pauses between your words are shortened until the call is back in time. Live counts toward your plan's limits. No price is shown.

Dictation works as well. With **Dictation · ChatGPT plan** selected, the recording is transcribed by a model of your plan that accepts audio. If your plan has none, dictation is unavailable in this mode.

Claude can't listen or speak, so Live and dictation need ChatGPT or Cloud. Offline speech packs work with every mode.

## Checking a session

Use headphones and a disposable workspace. Put `1200 647` in a file named `counts.txt`. Ask Live to sum the two counts, interrupt a spoken update and confirm the worker continues. Approve any file access in the app. Listen for **1,847** after progress ends. With manual readback enabled, request the excerpt from the task menu. Check mute and unmute, disconnect, reconnect and verify the task does not run twice. Switch workspaces and verify that the previous task is unavailable for readback.

For a timing comparison, use the same voice, device, network and short question with each model. Time from the end of your question to the first audible reply. Session startup and the first audio packet can include silence and do not measure conversational latency.

## Hearing worker results

Live tracks each task separately. While the worker runs, Live can speak the latest screened progress update at a quiet moment. It skips stale updates and drops pending estimates when the worker finishes. A failed lookup can be followed by a successful attempt. The completed answer takes priority.

Live uses the selected chat model for delegated work. It receives model changes silently and names the model only when asked.

Under **Settings → Voice → Worker answers**, **Read aloud automatically** is the default. When the worker finishes, Live receives the task status immediately. At the next quiet moment the app sends the screened answer to OpenAI Live so it can say what happened, including results and limitations. This can include private details. Reconnecting refreshes task status without replaying the answer.

Say “keep the results in chat only” to limit automatic updates to task status for a request. To turn off automatic answer readback for your profile, choose **Manual readback** before connecting. You can still request a screened excerpt through the task menu. The tool approval setting controls whether you review it first.

For a single verified file change, Live can describe the outcome in your language even in manual readback mode. The app supplies operation details without filenames, paths or file contents for this confirmation. Chat-only instructions suppress it.

Both modes keep the visible labels of ordinary Markdown web links and omit their destinations. Manual excerpts are limited to 380 UTF-8 bytes. Automatic readback can send up to eight parts of that size for a single spoken summary. Very long answers can omit middle sections or unusually long identifiers. If screening blocks an answer, Live receives only status or a verified operation update.

Live may phrase an answer differently from the worker. Follow-up tasks use the worker's original answer in chat as evidence. Captions and spoken readbacks can contain errors.
