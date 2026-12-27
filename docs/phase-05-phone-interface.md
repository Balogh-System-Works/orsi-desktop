# Phase 05: phone interface

The page that O.R.S.I. serves to a phone. It uses the default theme of the window: its artwork, colors, font and icons.
Setting up the connection is described in [Phase 04](phase-04-session-api.md).

The computer does all the work and keeps everything. The page shows it and sends what you type or tap, also while the
window is closed to the tray.

## What it does

- **Home:** the greeting of the window and the message box.
- **Model and effort** are below the message box. Tapping them opens the effort bar, and the name above it opens the list of
  models. See [Choosing the model](#choosing-the-model).
- **Drawer:** Home, Settings, Sign out and all threads with their state. **Search** looks at titles. A dot on the menu
  button means that another thread is waiting for an approval. Swipe right anywhere to open it. Swipe it to the left or tap
  beside it to close it.
- **Sending:** a message shows at once, before the computer has taken it. If the computer can't, the message returns to
  its box with its files. Sending it again never sends it twice.
- **Thread:** formatted answers with tables, lists and colored code, the live answer, finished steps and the elapsed time.
  Earlier messages load a page at a time.
- **While she works:** the message box adds to the task, and the square button stops it. Text that wasn't read in time returns
  to the message box.
- **Reviews:** the same question and content as in the window, with the time that is left. The buttons work after 0.7 seconds,
  because a review can appear under a finger that was about to do something else.
- **Settings:** approval mode, memory, image generation, model, effort and folder. Except for the model and effort, they can only
  be changed on the computer.
- **Connection:** a page that comes back from the background continues after the last event it saw. Reloading returns to
  the same thread. A lock, quit or sign-out removes everything from the page.

## Opening it like an app

On an iPhone, open the page in Safari and choose **Share → Add to Home Screen**. In Chrome on Android it is **⋮ → Add to Home
screen**. O.R.S.I. then has its own icon and opens without the bars of the browser. It is still the same page: the computer has to
be on and reachable, and it may ask for the web password again. An iPhone keeps its small bar with the arrows and the check mark
above the keyboard. A page can't remove it.

While the keyboard is open, the app takes the space above it. Pulling the text of a thread down closes the keyboard.

## Choosing the model

The list has the Cloud models of the window. A choice is saved right away, as in the window:

- In a thread that is loaded on the computer it applies to the next message, and the window shows it too.
- It also becomes the choice for new threads and for threads that are loaded later. Other loaded threads keep theirs.
- While a task runs, the model of its thread can't be changed.
- A message that is sent right after a choice waits for it. If the choice is refused, the message returns to its box.

Changing between Cloud and Local needs the computer, because it decides who receives the conversation.

## Images

An image request shows the same moving clouds as the window, in the shape of the image that was asked for. The finished picture
fades into the same frame. More pictures appear as small ones below it. Tapping one opens it in full size, with
**Save image**. If the image is stopped or fails, the frame says so, and a request that was sent from this page returns to the
message box.

Pictures in the chat are reduced to 1120 pixels. The original is loaded only when one is opened. A picture is served only
to a signed-in browser, only from a message it has read, and its type comes from its content. With reduced motion turned on in
the phone, the clouds stand still.

## Files and photos

**+** opens the photos, camera and files of the phone. In a browser on a computer, pasting and dropping work too. Files are
sent ahead and checked like in the window, so a problem shows before the message goes out. Up to 20 files of 50 MB each
fit in one message. The limits of the model apply as well.

- A HEIC photo, or one with more than 40 million pixels, is turned into a JPEG of up to 16 million pixels in the browser.
  HEIC needs a browser that can open it, such as Safari.
- An upload is kept like an unsent attachment of the window, encrypted in an encrypted profile. It is removed when it
  was sent or taken back, at a lock or quit, and at the latest with the first upload after two hours.
- Files can't be added to a task that is already running. They wait in the message box.

## Voice

Both online voice types of the window are here. Speech recognition on the computer itself is not.

- **Dictation** (microphone button) records up to six minutes. The check mark puts the text into the message box, the arrow
  sends it. GPT Transcribe does the work, on a connection of its own, so it also works while an answer is written.
  If it fails, the recording stays for another try.
- **Live** (wave button, while the message box is empty) is a spoken conversation with GPT-Live-1.2, 1.1 or 1. The model in the
  voice settings is chosen first. Another choice on the page lasts until the page is reloaded. Voice, language, personality and the
  reading of answers follow the settings of the computer.

The phone is only the microphone and speaker. The connection to OpenAI, the tasks and their approvals stay in the thread on
the computer. The screen shows only the orb and whether O.R.S.I. is listening. What she says and the tasks that wait are neither
shown nor sent, so tasks are changed by asking her. **Show chat** opens the messages while the conversation goes on, with the
button that stops a running task. Approvals still need a tap.

- One Live conversation from a page at a time. A new one ends the one before, and opening voice for the same thread
  on the computer takes over.
- It ends when the page closes, at a sign-out, lock or quit, and when no sound has arrived for 12 seconds. Running
  tasks continue in the thread.
- **Mute** already sends silence from the phone.
- The page holds back 0.3 seconds of what she says to cover an uneven network, and up to 0.8 on a worse one. After a stall it
  leaves out silence until it is back in time, so one stall doesn't delay the rest of the conversation.
- Voice needs the `https` address, because browsers give the microphone only to secure pages.

## How it is built

`app/session/page` has no build step and no outside code. The browser may load only from O.R.S.I. itself.

| File | Purpose |
| --- | --- |
| `index.html`, `app.css`, `app.js` | Layout, look and behavior |
| `text.js` | Turns the Markdown of an answer into page elements. Text is never read as HTML |
| `artwork.js` | The image placeholder, drawn like `app/ui/generation_placeholder.py` |
| `voice.js`, `sound.js` | Microphone and speaker, and the orb: the lines, colors and motion of `app/ui/voice_orb.py` with finer dots |
| `app/session/voice.py` | Gives a thread the microphone and speaker of the page |
| `app/session/content.py` | Pictures, code colors, notices and the reduced artwork, with the rules of the window |

Links open only `http` and `https` addresses without a name or password in them. Pictures that an answer points to on the web
are not loaded.

## Limits

- Choosing a skill, answering question forms and changing other settings need the computer. Question forms show as text and can be
  answered in the message box.
- With **Manual readback**, sending an excerpt of an answer to Live needs the window.
- A phone may stop the microphone when the page is in the background or the screen is locked. The screen stays on
  during Live where the browser allows it.
- Files that O.R.S.I. made are listed by name and stay on the computer.
- Interactive answers need the window.
- The steps of a run are shown again after it only if this page was open during it.
- Only the default theme and font. Texts are in English only.
- No notifications while the page is closed.

## Verification

On 26 December 2026, with synthetic models, pictures and text: 49 cases in `tests/test_phone_interface.py`. They use the real
task runtime, session host and web server, and run the text rules of the page in Qt's script engine. They cover pictures
and who may open them, a failed image, code colors, the settings, choosing the model, steps, reviews, unsafe links and very strange text.

Files and voice have 15 cases in `tests/test_phone_media.py`, with synthetic sound and stand-ins for OpenAI's transcription and
Live connection. They cover sending and refusing files, limits, dictation during an answer, spoken tasks, taking over at the
computer, a silent phone, a locked profile, an unknown page, and the address of the private network.

On 27 December 2026 the orb was matched to the window's and the lag of Live was reduced, with 7 cases in `tests/test_phone_sound.py`
that run the page's playback on simulated networks. The orb had taken about 12 ms a picture on a PC, up to 60 times a second,
on the thread that also passes on the sound. It now takes about 3 ms, 30 times a second. Not tried with a real phone and OpenAI.

The same day, Live on a ChatGPT plan was measured through its real voice page, with synthetic sound and a local stand-in for
OpenAI. After the phone's network stalled for 0.9 seconds, everything the user said stayed about 1.05 seconds late until the call
ended. It is now back at about 0.25 seconds at the next measurement, two seconds later. It was then measured through the whole
route, from the page in a browser over the server and the app to the voice page and back. Chromium ran the hidden voice page at
idle priority, so its delay grew from about 0.22 to 0.4 seconds and more within half a minute. At normal priority it stays at about
0.23. The page of the phone adds its 0.3 seconds. 4 cases in `tests/test_subscription_voice.py` cover both. Not tried with a real
phone and OpenAI.

As a check of the tests, 20 safeguards of the interface, 20 of files and voice and 10 of the later model choice
and voice screen were changed one at a time. All changes were
noticed.

The page was tried in a browser at phone size: sign-in, home, drawer, settings, a formatted answer, one and three pictures,
opening one, a stopped and a failed image, guidance, an approval, reloading during a run, going back, and closing O.R.S.I. with
the page open. Sending, closing the menu, attaching, dictation and voice were tried the same way: a message showed 3 ms after
sending, while the computer took 655 ms to answer. So were the model and effort, by drag, tap and keyboard, at widths from 320 to
1100 pixels, with a refused choice right before sending. This doesn't cover the browser, keyboard, microphone and connection of a real
phone, iPhone photos in HEIC, or a real conversation with OpenAI's voice models.

Repeating the voice tests showed a rare crash, about once in 200 runs, that is also possible on `main`: a stopped or failed task
left its worker for Python's garbage collection, which destroyed the Qt object on any thread. The worker now goes when its task
settles, with a test. 672 repeats passed after that, and 3 of 672 crashed before.

On 27 December 2026 the swipes of the drawer were tried with touch input in a browser at phone size: opening, closing, a short
flick, stopping halfway, turning around during the movement, scrolling, and swiping over wide code and the settings. Not tried
on a real phone. The page behind the open menu is blurred once, after the menu stands still, because a moving blur is made
anew for every picture. The orb pauses behind it. The same day, the keyboard was tried with stand-in values for a covered and shifted page. The Home Screen
mode was not opened, only its manifest and icons were checked.

Of 98 related modules, `test_gui_language` and `test_hungarian_ui` fail in 48 cases, the same number as on `main`.
`test_thread_open` had one failure that is also on `main` since guidance: the test answered a review right after typing, which
no longer takes the keyboard. It now waits like a user, with the same checks.
