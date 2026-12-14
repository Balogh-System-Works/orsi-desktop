# Push-to-talk voice input

Choose Vosk in Voice settings for offline push-to-talk. For inline dictation, choose GPT Transcribe and click the composer microphone. Click Stop to append the transcript to your draft for editing, or Send to transcribe and submit it with your draft and attachments. Both actions upload the finished recording once to OpenAI. Transcription may incur charges even when the chat model is Local. [Live voice](live-voice.md).

The portable runtime build installs the Windows Vosk libraries. Download the pinned larger US English Vosk pack and extract its existing directory as models/stt/vosk-model-en-us-0.22-lgraph/ in the application folder. The app verifies the pack's file inventory and hashes before use. The pack requires disk space and memory and is separate from the text model. Review the upstream package and its license before distributing it. [Official Vosk model catalog](https://alphacephei.com/vosk/models).

If the app cannot open your microphone, check Windows microphone permissions and the input device selected for the session. Use text input when audio is unavailable. [Privacy and deletion](privacy.md).
