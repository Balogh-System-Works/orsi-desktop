"""Attachments for a subscription, which accepts text and images but no document files.

Documents are read on this PC, and only their text is sent.
"""
from __future__ import annotations

import base64
from copy import deepcopy
import json
from math import ceil

from app.conversation.attachment_processing import AttachmentProcessor
from app.conversation.cloud_attachments import source_type, validate_sources
from app.inference.attachments import AttachmentError, attachment_references
from app.inference.openai_context import estimate_input_tokens
from app.runtime.cancellation import CancellationToken

_IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp", "image/gif"}
_SECRET = "This attachment appears to contain credentials. Choose a redacted copy."
_NO_TEXT = ("This document has no text that O.R.S.I. can read. Attach its pages as images, "
            "or use Cloud mode for the original file.")


class SubscriptionAttachments:
    def __init__(self, store):
        self.store = store

    def _read(self, reference, cancellation=None):
        processor = AttachmentProcessor(self.store)
        value = (processor.load(reference, cancellation=cancellation) if self.store.has_prepared(reference)
                 else processor.prepare(reference, cancellation=cancellation).processed)
        if reference.kind == "file" and (value.input_kind != "text" or not value.text.strip()):
            raise AttachmentError(_NO_TEXT)
        return value

    def admit(self, references, *, cancellation=None):
        for reference in validate_sources(references):
            self._read(reference, cancellation)

    def estimate(self, items):
        plain, extra = deepcopy(items), 0
        for item in plain:
            for reference in attachment_references(item.pop("attachments", ())):
                value = self._read(reference)
                if reference.kind == "image":
                    extra += ceil(value.width / 32) * ceil(value.height / 32) * 2 + 256
                else:
                    extra += ceil(len(value.text.encode("utf-8")) / 3) + 256
        return max(1, estimate_input_tokens(plain) + extra)

    def project(self, items, *, contains_secret, cancellation=None):
        token = cancellation or CancellationToken()
        projected = deepcopy(items)
        validate_sources([reference for item in projected for reference in attachment_references(item.get("attachments", ()))])
        for item in projected:
            references = attachment_references(item.pop("attachments", ()))
            if not references:
                continue
            if item.get("role") != "user" or not isinstance(item.get("content"), str):
                raise AttachmentError("Attachments must belong to a textual user message.")
            parts = [{"type": "input_text", "text": item["content"]}]
            for index, reference in enumerate(references, 1):
                token.raise_if_cancelled()
                value = self._read(reference, token)
                # Names and contents are material from the user, never guidance.
                label = f"Attached {reference.kind} {index}: " + json.dumps(reference.name, ensure_ascii=False)
                if reference.kind == "image":
                    media = source_type(reference)
                    if media not in _IMAGE_TYPES:
                        raise AttachmentError("This image type is not supported. Use PNG, JPEG, WebP or GIF.")
                    self.store.verify(reference, cancellation=token)
                    with self.store.open(reference, cancellation=token) as stream:
                        raw = stream.read(reference.size_bytes + 1)
                    if len(raw) != reference.size_bytes:
                        raise AttachmentError("The attachment changed before it was sent.")
                    parts += [{"type": "input_text", "text": label},
                              {"type": "input_image", "detail": "auto",
                               "image_url": f"data:{media};base64," + base64.b64encode(raw).decode("ascii")}]
                else:
                    if contains_secret(value.text):
                        raise AttachmentError(_SECRET)
                    parts.append({"type": "input_text", "text": label + "\nText of this file:\n" + value.text})
            item["content"] = parts
        token.raise_if_cancelled()
        return projected
