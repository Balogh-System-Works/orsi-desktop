"""Conversation-owned authority; bodies stay out of prompts and diagnostics."""
from copy import copy
from hashlib import sha256
import json

from app.capabilities.contracts import PermissionClass
from app.capabilities.registry import CapabilityRegistration
from app.capabilities.skill_read_reference import SkillReadReferenceCapability
from app.runtime.skills.reference_reader import SkillReferenceReader, ReferenceReadError
from app.runtime.skills.reference_storage import FilesystemReferenceStorage
from app.security.permissions import PermissionGate, PermissionRule, PermissionDecision


def _merge(ranges):
    """Canonical union of half-open byte ranges, including touching pages."""
    merged = []
    for left, right in sorted(ranges):
        if merged and left <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], right))
        else:
            merged.append((left, right))
    return merged


def _added(merged, previous):
    """Subtract the prior union so replayed history is never saved a second time."""
    prior = iter(previous)
    old = next(prior, None)
    for start, end in merged:
        while old and old[0] < end:
            if start < old[0]:
                yield start, old[0]
            start = old[1]
            old = next(prior, None)
        if start < end:
            yield start, end


class ReferenceCoverage:
    """One scoped runtime's acknowledged deliveries. Never retain excerpt text."""

    def __init__(self, binding, history=()):
        self.binding = binding
        self.resources = {r.path: r for r in binding.resources}
        self.ranges = {}
        self.changes = {}
        # A durable key binds the reader's exact coordinates as well as storage
        # identity. A fresh activation nonce is deliberately not a revision.
        self.keys = {r.path: sha256(json.dumps([
            binding.skill_name, binding.package_id, binding.version, r.path, r.sha256, r.total_text_bytes
        ]).encode()).hexdigest() for r in binding.resources}
        self.delivered(self._matching_ranges(history))
        self.changes.clear()

    def _matching_ranges(self, history):
        for delivered in history:
            for path, key in self.keys.items():
                for start, end in delivered.get(key, ()):
                    if (type(start) is int and type(end) is int
                            and 0 <= start < end <= self.resources[path].total_text_bytes):
                        yield path, start, end

    def restore(self, delivered):
        self.delivered(self._matching_ranges([delivered]))

    def admitted(self, messages):
        """Select only actual reader pages after context and recipient projection."""
        for message in messages:
            if message.get("role") != "capability":
                continue
            result = message.get("result") or {}
            if result.get("capability") != "skill.read_reference" or result.get("success") is not True:
                continue
            page = result.get("output")
            if not isinstance(page, dict) or not isinstance(page.get("path"), str):
                continue
            resource = self.resources.get(page["path"])
            if (resource is None or page.get("skill") != self.binding.skill_name
                    or page.get("package_id") != self.binding.package_id or page.get("version") != self.binding.version
                    or page.get("sha256") != resource.sha256 or page.get("total_text_bytes") != resource.total_text_bytes):
                continue
            start, end, text = page.get("offset"), page.get("end_offset"), page.get("text")
            if (type(start) is int and type(end) is int and 0 <= start < end <= resource.total_text_bytes
                    and isinstance(text, str) and len(text.encode("utf-8")) == end - start == page.get("bytes_returned")):
                yield resource.path, start, end, text

    def delivered(self, verified):
        pages = {}
        for path, start, end in verified:
            pages.setdefault(path, []).append((start, end))
        for path, ranges in pages.items():
            previous = self.ranges.get(path, [])
            merged = _merge([*previous, *ranges])
            if merged != previous:
                self.ranges[path] = merged
                key = self.keys[path]
                self.changes[key] = _merge([*self.changes.get(key, ()), *_added(merged, previous)])

    def guidance(self):
        if not self.ranges:
            return ""
        # Bound prompt cost by the inventory size, even for fragmented reads.
        progress = []
        for path, resource in self.resources.items():
            ranges = self.ranges.get(path)
            if not ranges:
                progress.append(None)
            elif ranges == [(0, resource.total_text_bytes)]:
                progress.append("complete")
            else:
                gap = ranges[0][1] if ranges[0][0] == 0 else 0
                progress.append([sum(end - start for start, end in ranges), gap])
        return ("\nPrior reference delivery in inventory order uses UTF-8 [covered bytes, first gap offset], "
                "null for none, or complete. " + json.dumps(progress, separators=(",", ":")))


class ConversationSkillReferences:
    def __init__(self, *, enabled=True, storage=None):
        if type(enabled) is not bool:
            raise TypeError("Skill reference access requires an explicit boolean.")
        self.enabled = enabled
        self.reader = SkillReferenceReader(storage if storage is not None else FilesystemReferenceStorage())
        self.coverage = None
        self.binding = None
        self.status = None
        self._expected = None
        self._blocked_key = None

    def finish(self):
        self.reader.deactivate()
        self.coverage = None
        self.binding = None
        self.status = None

    def reset(self):
        self.finish()
        self._expected = None
        self._blocked_key = None

    def prepare(self, skill, *, tools_enabled, cancellation):
        self.finish()
        if skill is None:
            self.reset()
            return
        key = (skill.name, skill.root_path)
        known = self._expected is not None and self._expected[0] == key and self._expected[3]
        required = "references/" in skill.instructions or known
        if not tools_enabled or not self.enabled:
            self.reset()
            self.status = "tools_disabled" if required else None
            return
        if self._blocked_key == key:
            self.status = "stale"
            return
        self._blocked_key = None
        try:
            binding = self.reader.activate(skill, cancellation)
        except ReferenceReadError as error:
            self._blocked_key = key
            self.status = error.code.value
            return
        if (self._expected is not None and self._expected[0] == key
                and self._expected[1:3] != (binding.package_id, binding.version)):
            self.reader.deactivate()
            self._blocked_key = key
            self.status = "stale"
            return
        self._expected = (key, binding.package_id, binding.version, bool(binding.resources))
        if binding.resources:
            self.binding = binding
        else:
            self.reader.deactivate()
            self.status = "missing" if required else None

    @property
    def scope(self):
        return (self.binding.package_id, self.binding.version) if self.binding is not None else None

    def prompt_payload(self, *, available):
        if available and self.binding is not None:
            return {"available": True, "package_id": self.binding.package_id,
                    "version": self.binding.version, "paths": [r.path for r in self.binding.resources]}
        if self.binding is not None or self.status is not None:
            return {"available": False, "reason": self.status or "tools_disabled"}
        return None

    def continuation_error(self, cancellation, excerpts=()):
        if self.binding is None:
            return None
        try:
            if not self.enabled:
                self.reader.deactivate()
            verified = self.reader.validate(self.binding, cancellation, excerpts=excerpts)
            if verified and self.coverage is not None:
                self.coverage.delivered(verified)
        except ReferenceReadError as error:
            self._blocked_key = self._expected[0] if self._expected is not None else None
            self.status = error.code.value
            return "The active skill references are unavailable or changed. Refresh the skill before retrying."
        return None

    def scoped_runtime(self, base, *, session_id, turn_id, history=()):
        if base is None or self.binding is None:
            return None
        tool = SkillReadReferenceCapability(self.reader, self.binding, session_id=session_id, turn_id=turn_id)
        # Share executor, approvals, model and limits; never mutate the production
        # catalog/policy or shut down this short-lived view independently.
        runtime = copy(base)
        runtime.reference_coverage = self.coverage = ReferenceCoverage(self.binding, history)
        runtime.registry = base.registry.extended((CapabilityRegistration(tool, enabled=True, model_visible=True),))
        runtime.permission_gate = PermissionGate((*base.permission_gate.rules,
            PermissionRule("active-skill-reference-read", PermissionDecision.ALLOW,
                           permission=PermissionClass.READ, capability_pattern=tool.name)))
        return runtime
