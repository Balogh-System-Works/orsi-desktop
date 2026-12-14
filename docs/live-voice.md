# Live voice

Live is an opt-in OpenAI audio connection. Choose a model and voice in Voice settings, then connect with a supported account. Microphone audio is sent while connected. Delegated work uses the selected chat model. Live can explain screened worker progress aloud and can receive an exact excerpt for spoken readback through the task menu. Review the general tool approval preference and disconnect when you finish. See [privacy and deletion](privacy.md) and [push-to-talk setup](offline-voice.md).

## Hearing figures from a worker

Live can speak figures from screened progress updates while the worker is still running. The completed answer supersedes estimates in those updates.

To hear numerical answers without opening the task menu, select a GPT-Live model and choose **Settings → Voice → Numerical answers → Read aloud automatically**. This choice is saved for your profile. When the worker finishes, the app sends a screened excerpt containing numbers to OpenAI Live at the next quiet moment. This can include private details. Say “keep the results in chat only” to suppress automatic speech for a request.

The default **Manual readback** keeps answers in chat until you select an excerpt in the task menu. Both modes use the same size limit. For a long numerical answer, only a complete opening paragraph containing figures can be offered. If the excerpt cannot fit or privacy screening would change it, check the answer in chat.

During an acknowledged readback, the app compares the order of digits in the incoming captions with the approved figures. A mismatch shows a warning. Audio streams separately, so you may hear an error before a warning appears. This check can miss changes to signs, decimal placement, units, labels, omitted digits or numbers spoken in words. Use the worker's answer in chat to verify important values.
