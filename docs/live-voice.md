# Live voice

Live is an opt-in OpenAI audio connection. Choose a model and voice in Voice settings, then connect with a supported account. Microphone audio is sent while connected. Delegated work uses the selected chat model. Live can explain screened worker progress aloud and can receive an exact excerpt for spoken readback through the task menu. Review the general tool approval preference and disconnect when you finish. See [privacy and deletion](privacy.md) and [push-to-talk setup](offline-voice.md).

## Choosing a Live model

[GPT-Live-1.2](https://developers.openai.com/api/docs/models/gpt-live-1.2) is the default Live choice. New profiles still start with offline speech. Existing profiles keep their saved model. Choose **Settings → Voice → Speech model → GPT-Live-1.2** and open voice mode with OpenAI Cloud selected. If the project cannot start the session, check model access and reconnect. To roll back, disconnect, select **GPT-Live-1.1** in the same list and start a new session. The app never switches Live models on a connection error.

O.R.S.I. uses a [Live WebSocket](https://developers.openai.com/api/docs/guides/voice-websockets?api=live) with 24 kHz mono PCM16 audio and the default reply timing. Video is off. [Client delegation](https://developers.openai.com/api/docs/guides/live-delegation) keeps execution and approvals in the existing worker. Interrupting a spoken reply leaves delegated work running.

Choose **Mute microphone** in the voice options or task menu to send silence while keeping playback and work running. The microphone stays open locally. Mute survives a reconnect in the same window. Choose **Unmute microphone** to resume or **Disconnect Live** to stop the session.

Both versions [cost $0.05 per active audio minute](https://developers.openai.com/api/docs/pricing#live-session-duration), including muted time. The app records the final duration and estimated audio cost separately from chat token costs in session diagnostics. If the connection drops before final usage arrives, the last duration is provisional and no final cost is estimated.

## Checking a session

Use headphones and a disposable workspace. Put `1200 647` in a file named `counts.txt`. Ask Live to sum the two counts, interrupt a spoken update and confirm the worker continues. Approve any file access in the app. Request a spoken readback from the task menu and compare the result with **1,847** in chat. Check mute and unmute, disconnect, reconnect and verify the task does not run twice. Switch workspaces and verify that the previous task is unavailable for readback.

For a timing comparison, use the same voice, device, network and short question with each model. Time from the end of your question to the first audible reply. Session startup and the first audio packet can include silence and do not measure conversational latency.

## Hearing worker results

Live tracks each task separately. While the worker runs, Live can speak the latest screened progress update at a quiet moment. It skips stale updates and drops pending estimates when the worker finishes. A failed lookup can be followed by a successful attempt. The completed answer takes priority.

Live uses the selected chat model for delegated work. It receives model changes silently and names the model only when asked.

For a single verified file change, Live can describe the outcome in your language even in manual readback mode. The app supplies verified operation details without filenames, paths or file contents. Chat-only instructions suppress this confirmation. Multiple changes or uncertain outcomes still use the general task status.

When a worker returns an answer in chat, Live receives confirmation immediately, even during playback. On your next turn or after a reconnect, the app refreshes recent task states without repeating the answers. A completed search can have a response in chat even when the response is too long or private to read aloud. Check that response for what the search actually found.

To hear numerical answers without opening the task menu, select a GPT-Live model and choose **Settings → Voice → Numerical answers → Read aloud automatically**. This choice is saved for your profile. When the worker finishes, the app sends a screened excerpt containing numbers to OpenAI Live at the next quiet moment. This can include private details. Say “keep the results in chat only” to suppress automatic speech for a request.

The default **Manual readback** keeps answers in chat until you select an excerpt in the task menu. In automatic mode, sequence numbers in filenames such as `sample_01.txt` alone do not trigger a readback.

Both modes keep the visible text of Markdown web links and leave their destinations in chat. The app applies the 380-byte excerpt limit after removing those destinations. For a longer numerical answer, only a complete opening paragraph containing figures can be offered. If the excerpt cannot fit or privacy screening would change it, check the answer in chat.

Live may phrase an answer differently from the worker. Follow-up tasks use the worker's original answer in chat as evidence. Captions and spoken readbacks can contain errors.
