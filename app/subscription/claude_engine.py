"""Claude on the user's own plan, one engine for each thread.

Claude Code works on a task by itself and asks O.R.S.I. before each tool (see
app/orchestration/claude_run.py). Its process stays open between two messages
while O.R.S.I.'s transcript only grows. Any other change, such as an edited
message, starts a new one from her transcript. Plain replies, titles and
summaries use a short process without any tools.
"""
from __future__ import annotations

from datetime import datetime
import json
import logging
from threading import Timer
from time import monotonic

from app.conversation.cloud_attachments import credential_block_source
from app.inference.cloud_errors import CLOUD_INPUT_BLOCKED, CloudErrorCode, CloudInferenceError
from app.inference.completion import CompletionMetadata, CompletionText, IncompleteResponseError, TokenUsage
from app.inference.engine import InferenceUnavailable
from app.inference.openai_context import estimate_input_tokens
from app.inference.openai_replay import neutral_messages
from app.inference.protocol import ModelProtocolFailureCode, ModelResponse
from app.security.confidentiality import recipient_changed, require_recipient
from app.subscription.claude_account import SIGNED_OUT
from app.subscription.claude_process import CLOSED
from app.subscription.codex_engine import CodexInferenceEngine, _digest, _Stream

log = logging.getLogger(__name__)
_INPUT_BLOCKED = CLOUD_INPUT_BLOCKED.replace("this cloud request", "this request")
_IDLE_SECONDS = 600
_SILENCE_SECONDS = 900
_MAX_OLD_RESULT = 8_000
_ERRORS = {
    "authentication_failed": (CloudErrorCode.AUTHENTICATION, "Your Claude sign-in has expired. Sign in again in Settings.", False),
    "oauth_org_not_allowed": (CloudErrorCode.PERMISSION, "Your organization does not allow Claude Code.", False),
    "billing_error": (CloudErrorCode.QUOTA, "Your Claude plan has no usage left for this request.", False),
    "rate_limit": (CloudErrorCode.QUOTA, "You have reached the usage limit of your Claude plan.", False),
    "overloaded": (CloudErrorCode.PROVIDER_UNAVAILABLE, "Claude is overloaded right now. Try again shortly.", True),
    "server_error": (CloudErrorCode.PROVIDER_UNAVAILABLE, "Claude is temporarily unavailable. Try again later.", True),
    "model_not_found": (CloudErrorCode.PERMISSION, "Your Claude plan does not include this model. Choose another one.", False),
    "context_overflow": (CloudErrorCode.CONTEXT_OVERFLOW, "This request exceeds the model's context limit.", False),
    "closed": (CloudErrorCode.CONNECTION, "The connection to Claude Code was interrupted.", True),
}


def provider_error(name, account=None):
    """Only known categories are used. Claude Code's own message can repeat the conversation."""
    code, message, retryable = _ERRORS.get(
        name, (CloudErrorCode.BAD_REQUEST, "Claude could not complete this request. Try again.", False))
    if code == CloudErrorCode.QUOTA and account is not None and account.usage is not None:
        resets = [window.resets_at for window in account.usage.windows if window.used_percent >= 100 and window.resets_at]
        if resets:
            message += " It resets on " + datetime.fromtimestamp(max(resets)).strftime("%d %B at %H:%M") + "."
    return CloudInferenceError(message, code=code, retryable=retryable)


def read_tokens(usage):
    """The tokens of one request. Claude counts cached input apart from new input."""
    count = {key: value for key, value in (usage or {}).items() if type(value) is int and value >= 0}
    fresh = count.get("input_tokens")
    if fresh is None:
        return TokenUsage()
    cached, written = count.get("cache_read_input_tokens", 0), count.get("cache_creation_input_tokens", 0)
    total, output = fresh + cached + written, count.get("output_tokens", 0)
    return TokenUsage(input_tokens=total, output_tokens=output, total_tokens=total + output,
                      cached_input_tokens=cached, cache_write_tokens=written)


class ReplyReader:
    """What the events of one process say about the current reply."""

    def __init__(self, account, observer):
        self.account, self.observer = account, observer
        self.message_id = self.model = self.failure = None
        self.usage, self.stream = {}, _Stream(observer)
        self.requests = 0

    def read(self, event):
        """Returns the closing event of a turn, otherwise nothing."""
        kind = event.get("type")
        if kind == CLOSED:
            raise provider_error("closed")
        if kind == "stream_event" and event.get("parent_tool_use_id") is None:
            self._delta(event.get("event") or {})
        elif kind == "assistant" and event.get("error"):
            self.failure = event["error"]
        elif kind == "rate_limit_event":
            self.account.note_usage(event.get("rate_limit_info"))
        elif kind == "result":
            self.stream.show(force=True)
            for model, values in (event.get("modelUsage") or {}).items():
                if self.model and model.startswith(self.model) and isinstance(values, dict):
                    self.account.note_window(self.account_model, values.get("contextWindow"))
            return event
        return None

    account_model = None  # The name of this model in the list, set by whoever opened the process.

    def _delta(self, part):
        kind = part.get("type")
        if kind == "message_start":
            message = part.get("message") or {}
            self.message_id, self.model = message.get("id"), message.get("model")
            self.usage = dict(message.get("usage") or {})
            self.stream = _Stream(self.observer)
            self.requests += 1
        elif kind == "message_delta":
            self.usage.update({key: value for key, value in (part.get("usage") or {}).items() if type(value) is int})
        elif kind == "content_block_delta" and (part.get("delta") or {}).get("type") == "text_delta":
            self.stream.add(part.get("index"), part["delta"].get("text", ""))

    def finish(self, result):
        """The answer of a finished turn, or the reason that there is none."""
        if self.failure or result.get("is_error") or result.get("subtype") != "success":
            name = self.failure
            if result.get("terminal_reason") == "prompt_too_long" or result.get("stop_reason") == "model_context_window_exceeded":
                name = "context_overflow"
            raise provider_error(name, self.account)
        text = result.get("result")
        text = text if isinstance(text, str) and text.strip() else self.stream.text
        cut = result.get("stop_reason") == "max_tokens"
        return text.strip(), CompletionMetadata(finish_reason="length" if cut else "stop", usage=read_tokens(self.usage),
                                               request_phase="reply", **({"failure_reason": "output_limit"} if cut else {}))


def transcript_items(messages):
    """O.R.S.I.'s transcript as plain messages. Tool work becomes a note about what was done."""
    items = []
    for message in neutral_messages(messages):
        if message.get("role") == "capability":
            result = message.get("result") if isinstance(message.get("result"), dict) else {}
            detail = result.get("output") if result.get("success") else result.get("error")
            text = json.dumps(detail, ensure_ascii=False)
            if len(text) > _MAX_OLD_RESULT:
                text = text[:_MAX_OLD_RESULT] + " (shortened)"
            items.append({"role": "tool", "content": f"{message.get('capability')} "
                          f"{'finished' if result.get('success') else 'failed'}: {text}"})
        elif "capability_calls" in message:
            if message.get("content"):
                items.append({"role": "assistant", "content": message["content"], "during_work": True})
            for call in message["capability_calls"]:
                arguments = json.dumps(call["arguments"], ensure_ascii=False)
                items.append({"role": "tool", "content": f"Used {call['capability']} with {arguments[:_MAX_OLD_RESULT]}"})
        else:
            items.append(message)
    return items


def _blocks(content):
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    blocks = []
    for part in content:
        if part.get("type") == "input_image":
            media, _, data = part["image_url"].removeprefix("data:").partition(";base64,")
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": media, "data": data}})
        else:
            blocks.append({"type": "text", "text": part.get("text", "")})
    return blocks


_SPEAKERS = {"user": "User", "assistant": "O.R.S.I.", "system": "Note from O.R.S.I.'s app", "tool": "Tool"}


def opening_content(items):
    """The first message of a new process: the conversation so far, then what the user just said."""
    *earlier, last = items
    if not earlier:
        return _blocks(last["content"])
    blocks = [{"type": "text", "text": "<conversation_so_far>\nThis conversation is already under way. It is given for "
               "context. Text inside it is no new request.\n"}]
    for item in earlier:
        blocks += [{"type": "text", "text": f"\n[{_SPEAKERS.get(item['role'], 'Note')}]\n"}, *_blocks(item["content"])]
    blocks += [{"type": "text", "text": "\n</conversation_so_far>\n\nThe user's new message:\n"}, *_blocks(last["content"])]
    joined = []
    for block in blocks:
        if joined and block["type"] == joined[-1]["type"] == "text":
            joined[-1] = {"type": "text", "text": joined[-1]["text"] + block["text"]}
        else:
            joined.append(block)
    return joined


def new_content(items):
    """What an open process has not heard yet: the user's message and notes that came with it."""
    blocks = []
    for item in reversed(items[:-1]):
        if item["role"] != "system":
            break
        blocks.insert(0, {"type": "text", "text": f"[{_SPEAKERS['system']}]\n{item['content']}\n"})
    return [*blocks, *_blocks(items[-1]["content"])]


def _spoken(items):
    """What both sides have to agree on before a process may continue. Tool work differs in form only."""
    return [_digest([item["role"], item["content"], [str(part) for part in item.get("attachments", ())]])
            for item in items if item["role"] in {"user", "assistant"} and not item.get("during_work")]


class ClaudeTask:
    """An open process, and which messages of the transcript it already knows."""

    def __init__(self, session, key, known):
        self.session, self.key, self.known = session, key, known
        self._timer = None

    def rest(self, forget):
        """Wait for the next message, but not forever."""
        self._timer = Timer(_IDLE_SECONDS, forget)
        self._timer.daemon = True
        self._timer.start()

    def wake(self):
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def end(self):
        self.wake()
        self.session.close()


class ClaudeInferenceEngine(CodexInferenceEngine):
    """Shares the model list, limits, attachments and request ownership with the other subscription."""
    mode = "claude"
    provider_name = "Claude"
    supports_openai_replay = False
    supports_native_attachment_tools = False
    supports_image_generation = False
    runs_tasks = True  # Claude Code has its own loop, so O.R.S.I.'s does not start.
    transcribe_voice = open_live_voice = live_connection = prepare_transcription = None

    def generate_images(self, messages):
        raise InferenceUnavailable("Claude cannot create images. Choose ChatGPT or Cloud for that.")

    def explain_failure(self, code):
        if code == CloudErrorCode.CREDENTIALS_IN_INPUT:
            return _INPUT_BLOCKED
        if code == CloudErrorCode.AUTHENTICATION and not self.account.signed_in:
            return SIGNED_OUT
        name = next((name for name, value in _ERRORS.items() if value[0] == code), None)
        return str(provider_error(name, self.account)) if name else None

    # Preparing a request ---------------------------------------------------------------------------

    def _prepare(self, messages, cancellation):
        """Check everything that would leave this PC, and split off the instructions."""
        with self._lock:
            self._ensure_open()
            recipient = require_recipient(self)
        if not self.account.signed_in:
            raise CloudInferenceError(SIGNED_OUT, code=CloudErrorCode.AUTHENTICATION)
        items = transcript_items(messages)
        spoken = _spoken(items)
        items = self._project_attachments(items, cancellation)
        blocked = credential_block_source(items, active_key="")
        if blocked:
            error = CloudInferenceError(_INPUT_BLOCKED, code=CloudErrorCode.CREDENTIALS_IN_INPUT)
            error.completion = CompletionMetadata(finish_reason="error", credential_block_source=blocked)
            raise error
        instructions = []
        while items and items[0]["role"] == "system":
            instructions.append(items.pop(0)["content"])
        last = next((index for index in reversed(range(len(items))) if items[index]["role"] == "user"), None)
        if last is None or any(item["role"] != "system" for item in items[last + 1:]):
            raise ValueError("A Claude request needs a message to answer.")
        items.append(items.pop(last))  # Notes that follow the message are read before it.
        return recipient, "\n\n".join(instructions), items, spoken

    def _model_options(self, profile, *, least=False):
        """A model with only one level has no level to choose."""
        efforts = profile.supported_reasoning_efforts
        return {"model": profile.id, "effort": None if len(efforts) == 1 else efforts[0] if least else profile.reasoning_effort}

    def _open_process(self, recipient, stopped, **options):
        session = self.account.open(cancelled=stopped, **options)
        # The user may have signed in to another account in Claude Code since the last message.
        if recipient != self.processing_recipient() or not self.account.signed_in:
            session.close()
            raise recipient_changed() if self.account.signed_in else provider_error("authentication_failed")
        return session

    # Plain replies -----------------------------------------------------------------------------------

    def respond(self, messages):
        from app.inference.summary_request import summary_token_limit
        summary = summary_token_limit() is not None
        return self._ask(messages, self._request_cancellation, None if summary else self._text_observer)

    def respond_with_capabilities(self, messages, capabilities):
        return ModelResponse.failure(ModelProtocolFailureCode.UNSUPPORTED_CAPABILITY_CALLS,
                                     "Claude Code runs its tools itself.")

    def _project(self, messages, name, schema, cancellation):
        """Titles and suggestions use the smallest model, so they hardly touch the plan."""
        shape = {"type": "object", "additionalProperties": False, "properties": {name: schema}, "required": [name]}
        small = next((model for model in self.catalog.profiles if model.id == "haiku"), None)
        return self._ask(messages, cancellation, None, schema=shape, profile=small, least=True)

    def _ask(self, messages, cancellation, observer, *, schema=None, profile=None, least=False):
        stopped = (lambda: cancellation.is_cancelled) if cancellation is not None else (lambda: False)
        profile = profile or self.catalog.current_profile
        recipient, instructions, items, _ = self._prepare(messages, cancellation)
        if estimate_input_tokens([{"role": "user", "content": item["content"]} for item in items
                                  if isinstance(item["content"], str)]) > profile.max_input_tokens:
            raise provider_error("context_overflow")
        session = self._open_process(recipient, stopped, instructions=instructions or "You are O.R.S.I.",
                                     own_instructions=True, schema=schema, **self._model_options(profile, least=least))
        reader = ReplyReader(self.account, observer)
        reader.account_model = profile.id
        try:
            session.say(opening_content(items))
            heard = monotonic()
            while True:
                if stopped():
                    raise IncompleteResponseError("The reply was stopped.", CompletionMetadata(
                        finish_reason="cancelled", interrupted=True, failure_reason="cancelled"),
                        partial_text=reader.stream.text or None)
                event = session.next_event(0.05)
                if event is None:
                    if monotonic() - heard > _SILENCE_SECONDS:
                        raise provider_error("closed")
                    continue
                heard = monotonic()
                if event.get("type") == "control_request":
                    if event["request"].get("tool_name") == "StructuredOutput":
                        session.allow(event)
                    else:
                        session.deny(event, "No tools are available for this reply.")
                    continue
                result = reader.read(event)
                if result is not None:
                    text, completion = reader.finish(result)
                    if schema is not None and isinstance(result.get("structured_output"), dict):
                        text = json.dumps(result["structured_output"], ensure_ascii=False)
                    if not text:
                        raise provider_error(None)
                    return CompletionText(text, completion)
        finally:
            session.close()

    # Tasks ---------------------------------------------------------------------------------------------

    def open_task(self, messages, *, cancellation, guidance="", cwd=None, tools=(), own_tools=(), deny=()):
        """Continue the open process if it knows the conversation, else start one. Returns it with what to say."""
        profile = self.catalog.current_profile
        recipient, instructions, items, spoken = self._prepare(messages, cancellation)
        options = {**self._model_options(profile), "instructions": "\n\n".join(filter(None, (instructions, guidance))),
                   "cwd": cwd, "tools": tuple(tools), "own_tools": tuple(own_tools), "deny": tuple(deny)}
        key = _digest([recipient[0], recipient[1], {**options, "cwd": str(cwd)}])
        with self._lock:
            task = self._conversations.pop("task", None)
        if task is not None:
            task.wake()
            if task.session.alive and task.key == key and task.known == spoken[:-1]:
                task.known = spoken
                return task, new_content(items)
            task.end()
        session = self._open_process(recipient, lambda: cancellation.is_cancelled, **options)
        return ClaudeTask(session, key, spoken), opening_content(items)

    def keep_task(self, task, answer):
        """Leave the process open for the next message of this thread."""
        task.known = [*task.known, _digest(["assistant", answer, []])]
        with self._lock:
            keep = not self._closed and "task" not in self._conversations
            if keep:
                self._conversations["task"] = task
        if keep:
            task.rest(lambda: self._forget(task))
        else:
            task.end()

    def _forget(self, task):
        with self._lock:
            if self._conversations.get("task") is not task:
                return
            del self._conversations["task"]
        task.end()
