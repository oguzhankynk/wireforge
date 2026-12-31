"""Compare two versions of a project interface by interface and classify every difference.

- breaking: the wire format, the accepted values or the place of a field changed; old and new peers
  cannot interoperate;
- compatible: peers still interoperate (renames, new messages, defaults, trailing fields that old
  receivers ignore);
- doc: only descriptions or units changed.

The required version bump is major / minor / patch for the most severe class found, and the
report checks it against the interface versions of both projects.

Interfaces are matched by name. A removed and an added interface with the same header, framing and
message ids are one renamed interface, unless several fit. An interface that is gone has no new
version, so its removal is checked against the version of the project. The same version covers the
messages that no interface comparison reached: messages in no interface, and those of an interface
that is gone.
"""

from __future__ import annotations

import argparse
import difflib
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from wireforge import expr
from wireforge.expr import ExprError
from wireforge.issues import Issue, errors_only
from wireforge.loader import load_project
from wireforge.model import BUILTIN_BITS, Field, Interface, InterfaceMessage, Project, Struct, Value
from wireforge.validate import Validator, Variant

if TYPE_CHECKING:
    from collections.abc import Iterable

BREAKING = "breaking"
COMPATIBLE = "compatible"
DOC = "doc"
SEVERITIES = (BREAKING, COMPATIBLE, DOC)
BUMP_FOR = {BREAKING: "major", COMPATIBLE: "minor", DOC: "patch"}
BUMP_RANK = {"downgrade": -1, "none": 0, "patch": 1, "minor": 2, "major": 3}
_SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_MESSAGE = re.compile(r"/ message (\w+)")
BYTE_BITS = 8
NOTHING_COMPARED = "nothing was compared: neither version has an interface or a message"

Pairs = tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Change:
    """One classified difference."""

    severity: str
    where: str
    message: str

    def __str__(self) -> str:
        """Render as `severity: where: message`."""
        return f"{self.severity}: {self.where}: {self.message}"


def _version(text: str | None) -> tuple[int, int, int] | None:
    match = _SEMVER.match(text or "")
    return None if match is None else (int(match[1]), int(match[2]), int(match[3]))


def version_bump(old: str | None, new: str | None) -> str:
    """Classify the step between two semantic versions: major, minor, patch, none or downgrade."""
    before = _version(old)
    after = _version(new)
    if before is None or after is None or after < before:
        return "downgrade" if before and after else "none"
    for index, name in enumerate(("major", "minor", "patch")):
        if after[index] != before[index]:
            return name
    return "none"


def next_version(old: str | None, required: str) -> str:
    """Return the smallest version that is the required step above the old one."""
    before = _version(old)
    if before is None:
        return "1.0.0"
    major, minor, patch = before
    steps = {
        "major": (major + 1, 0, 0),
        "minor": (major, minor + 1, 0),
        "patch": (major, minor, patch + 1),
    }
    return ".".join(str(part) for part in steps.get(required, before))


def project_step(versions: tuple[str | None, str | None], arrow: str = "->") -> str:
    """Return the step of the optional project version as text."""
    old, new = versions
    if old is None and new is None:
        return "version not set"
    return f"{old or 'none'} {arrow} {new or 'none'}"


def project_version_ok(versions: tuple[str | None, str | None], required: str) -> bool:
    """Whether the step of the project version covers changes that no interface version covers.

    The project version is optional. Without one only a breaking change fails, and the first
    version a project gets is accepted as the start of its versioning.
    """
    old, new = versions
    if old is None:
        return new is not None or required != BUMP_FOR[BREAKING]
    return BUMP_RANK[version_bump(old, new)] >= BUMP_RANK[required]


@dataclass
class InterfaceReport:
    """Differences of one interface between the old and the new project."""

    name: str
    old_version: str | None
    new_version: str | None
    changes: list[Change] = field(default_factory=list)
    nodes: tuple[str, ...] = ()
    renamed_from: str | None = None
    project_versions: tuple[str | None, str | None] = (None, None)
    file: str = ""
    project_file: str = ""

    @property
    def removed(self) -> bool:
        """Whether the new project no longer has the interface."""
        return self.new_version is None

    @property
    def messages(self) -> list[str]:
        """Names of the messages that the changes of this interface mention."""
        found = {name for change in self.changes for name in _MESSAGE.findall(change.where)}
        return sorted(found)

    @property
    def required_bump(self) -> str:
        """Smallest version step that the changes require."""
        for severity in SEVERITIES:
            if any(change.severity == severity for change in self.changes):
                return BUMP_FOR[severity]
        return "none"

    @property
    def actual_bump(self) -> str:
        """Step of the version that must cover the changes (of the project after a removal)."""
        if self.removed:
            return version_bump(*self.project_versions)
        return version_bump(self.old_version, self.new_version)

    @property
    def version_ok(self) -> bool:
        """Whether the new version is at least the required step above the old one."""
        if self.removed:
            return project_version_ok(self.project_versions, self.required_bump)
        if self.old_version is None:
            return True
        return BUMP_RANK[self.actual_bump] >= BUMP_RANK[self.required_bump]

    def summary(self) -> str:
        """One line: versions, required step and verdict."""
        verdict = "OK" if self.version_ok else "VERSION BUMP TOO SMALL"
        origin = "" if self.renamed_from is None else f" (renamed from {self.renamed_from})"
        step = project_step(self.project_versions)
        scope = f" of the project version ({step})" if self.removed else ""
        return (
            f"interface {self.name}{origin}: {self.old_version} -> {self.new_version}, "
            f"{len(self.changes)} change(s), requires {self.required_bump} bump{scope}: {verdict}"
        )

    def _project_advice(self) -> str:
        old, new = self.project_versions
        version = next_version(old, self.required_bump)
        if new is not None:
            return f"raise the top-level `version` in {self.project_file} to {version} or higher"
        if old is not None:
            return f"add a top-level `version` of {version} or higher to {self.project_file}"
        return f"add a top-level `version` to {self.project_file}, for example {version}"

    @property
    def advice(self) -> str | None:
        """What to change so that the check passes, or None when it does."""
        if self.version_ok:
            return None
        if self.removed:
            step = self._project_advice()
        else:
            version = next_version(self.old_version, self.required_bump)
            step = (
                f"raise the `version` of interface {self.name} in {self.file} to {version} "
                "or higher"
            )
        return f"if this is intended, {step}"

    def text(self) -> str:
        """Return the summary, the changes and what to do about a failure, as lines."""
        lines = [self.summary(), *(f"  {change}" for change in self.changes)]
        if self.advice is not None:
            lines.append(f"  {self.advice}")
        return "\n".join(lines) + "\n"


class MessagesReport(InterfaceReport):
    """Differences of the messages that no interface comparison covers.

    Both versions are those of the project.
    """

    @property
    def removed(self) -> bool:
        """Messages have no version of their own, so nothing counts as a removed interface."""
        return False

    @property
    def version_ok(self) -> bool:
        """Whether the project version makes at least the required step."""
        return project_version_ok(self.project_versions, self.required_bump)

    def summary(self) -> str:
        """One line: project versions, required step and verdict."""
        verdict = "OK" if self.version_ok else "VERSION BUMP TOO SMALL"
        return (
            f"{self.name}: project {project_step(self.project_versions)}, "
            f"{len(self.changes)} change(s), requires {self.required_bump} bump of the project "
            f"version: {verdict}"
        )

    @property
    def advice(self) -> str | None:
        """What to change so that the check passes, or None when it does."""
        return None if self.version_ok else f"if this is intended, {self._project_advice()}"


@dataclass(frozen=True)
class _Element:
    """One field on the wire, flattened (nested struct fields get dotted paths)."""

    path: str
    layout: Pairs
    semantics: Pairs
    compatible: Pairs
    doc: Pairs


def _pairs(values: dict[str, object]) -> Pairs:
    return tuple((key, repr(value)) for key, value in values.items() if value is not None)


class _Flattener:
    """Builds the wire elements of fields for one project variant."""

    def __init__(self, project: Project, validator: Validator, variant: Variant) -> None:
        self.project = project
        self.validator = validator
        self.variant = variant

    def value(self, raw: Value | None) -> object:
        if raw is None or isinstance(raw, (int, float)):
            return raw
        evaluated = self.validator.static_value(raw, self.variant)
        return raw if evaluated is None else evaluated

    def count_text(self, raw: Value | None) -> str | None:
        if raw is None or isinstance(raw, float):
            return None
        try:
            return repr(expr.as_expression(raw))
        except ExprError:
            return str(raw)

    def checksum(self, item: Field) -> tuple[object, ...] | None:
        use = item.checksum
        if use is None:
            return None
        algo = self.project.checksums.get(use.use)
        params = (
            None
            if algo is None
            else (
                algo.algo,
                algo.width,
                algo.poly,
                algo.init,
                algo.refin,
                algo.refout,
                algo.xorout,
                algo.impl,
                algo.size_bytes,
            )
        )
        return (params, use.scope, use.first, use.last)

    def element(self, item: Field, prefix: str) -> _Element:
        enum = self.project.enums.get(item.type)
        base = enum.type if enum is not None else item.type
        occurs = item.occurs
        user = self.project.user_types.get(item.type)
        if user is not None:
            type_value: object = {
                "kind": "user_type",
                "cpp": user.cpp,
                "size_bytes": user.size_bytes,
            }
        elif base in self.project.types:
            type_value = "struct"
        else:
            type_value = base
        layout: dict[str, object] = {
            "type": type_value,
            "bits": item.bits or BUILTIN_BITS.get(base),
            "occurs": None
            if occurs is None
            else (
                self.value(occurs.min) or 0,
                self.value(occurs.max),
                self.count_text(occurs.count),
                occurs.fill,
            ),
            "const": item.const,
            "reserved": item.reserved or None,
            "checksum": self.checksum(item),
            "role": item.role,
        }
        semantics: dict[str, object] = {
            "min": self.value(item.min),
            "max": self.value(item.max),
            "enum": None if enum is None else tuple(sorted(enum.values.items())),
            "scale": item.scale,
            "offset": item.offset,
        }
        return _Element(
            path=prefix + item.name,
            layout=_pairs(layout),
            semantics=_pairs(semantics),
            compatible=_pairs({"default": item.default}),
            doc=_pairs({"description": item.description, "units": item.units}),
        )

    def holds(self, condition: str | None) -> bool:
        """Whether an `if:` condition holds in this variant (true when unknown)."""
        if condition is None:
            return True
        try:
            return expr.evaluate(expr.parse_condition(condition), self.variant.scope) != 0
        except ExprError:
            return True

    def sends(self, entry: InterfaceMessage) -> bool:
        """Whether an interface carries the message of this entry in this variant."""
        message = self.project.messages.get(entry.name)
        return self.holds(entry.condition) and (message is None or self.holds(message.condition))

    def _leaves(self, fields: Iterable[Field]) -> Iterable[Field]:
        for item in fields:
            if self.validator.present(item, self.variant):
                inner = self.project.types.get(item.type)
                if inner is None:
                    yield item
                else:
                    yield from self._leaves(inner.fields)

    def order_matters(self, fields: Iterable[Field], key: str) -> bool:
        """Whether another `endian` or `bit_order` changes the bytes of these fields.

        The code of a user type sees both, so a user type counts for both.
        """
        group = 0
        for item in self._leaves(fields):
            if item.type in self.project.user_types:
                return True
            if item.bits is not None:
                group += item.bits
                if key == "bit_order" or group > BYTE_BITS:
                    return True
                continue
            group = 0
            enum = self.project.enums.get(item.type)
            width = BUILTIN_BITS.get(item.type if enum is None else enum.type, 0)
            if key == "endian" and width > BYTE_BITS:
                return True
        return False

    def fields(self, fields: Iterable[Field], prefix: str = "") -> list[_Element]:
        elements: list[_Element] = []
        for item in fields:
            if not self.validator.present(item, self.variant):
                continue
            elements.append(self.element(item, prefix))
            inner = self.project.types.get(item.type)
            if inner is not None:
                marker = "[]" if item.occurs is not None else ""
                elements += self.fields(inner.fields, f"{prefix}{item.name}{marker}.")
        return elements


@dataclass
class _Side:
    """One project, its validator and the flattener of the variant being compared."""

    project: Project
    validator: Validator
    flattener: _Flattener


class _Comparison:
    """Collects the changes of one interface over all variants, labelling variant-specific ones."""

    def __init__(self, old: Project, new: Project) -> None:
        self.old = old
        self.new = new
        self.old_validator = Validator(old)
        self.new_validator = Validator(new)
        self.found: dict[Change, list[str]] = {}
        self.variant_names: list[str] = []

    def pairs(self) -> list[tuple[_Side, _Side]]:
        old_variants = {variant.name: variant for variant in self.old_validator.variants}
        new_variants = {variant.name: variant for variant in self.new_validator.variants}
        common = [name for name in old_variants if name in new_variants]
        matched = (
            [(old_variants[name], new_variants[name]) for name in common]
            if common
            else [(self.old_validator.variants[0], self.new_validator.variants[0])]
        )
        self.variant_names = [pair[1].name for pair in matched]
        return [
            (
                _Side(self.old, self.old_validator, _Flattener(self.old, self.old_validator, a)),
                _Side(self.new, self.new_validator, _Flattener(self.new, self.new_validator, b)),
            )
            for a, b in matched
        ]

    def add(self, change: Change, variant: str) -> None:
        self.found.setdefault(change, []).append(variant)

    def changes(self) -> list[Change]:
        result = []
        for change, variants in self.found.items():
            partial = len(set(variants)) < len(set(self.variant_names)) and any(variants)
            if partial:
                label = ", ".join(sorted(set(variants)))
                result.append(Change(change.severity, change.where, f"{change.message} [{label}]"))
            else:
                result.append(change)
        order = {severity: index for index, severity in enumerate(SEVERITIES)}
        return sorted(result, key=lambda change: (order[change.severity], change.where))


def _differences(old: Pairs, new: Pairs) -> str:
    before = dict(old)
    after = dict(new)
    keys = sorted(set(before) | set(after))
    return ", ".join(
        f"{key} {before.get(key, '-')} -> {after.get(key, '-')}"
        for key in keys
        if before.get(key) != after.get(key)
    )


def _split(path: str) -> tuple[str, str]:
    """Split a dotted path into the prefix of its struct (with the dot, or empty) and the name."""
    head, dot, name = path.rpartition(".")
    return head + dot, name


def _name(item: _Element) -> str:
    return _split(item.path)[1]


class _Matching:
    """Two lists of elements, matched by position and layout.

    `left` has the names that are no longer where they were in the old list, `arrived` the names
    that are new at their place in the new list. A name that both elements of a pair have stayed,
    also when the struct around it was renamed.
    """

    def __init__(self, old: list[_Element], new: list[_Element]) -> None:
        self.old = old
        self.new = new
        self.pairs: list[tuple[_Element, _Element]] = []
        self.rest: list[tuple[str, int, int, int, int]] = []
        matcher = difflib.SequenceMatcher(
            a=[item.layout for item in old], b=[item.layout for item in new], autojunk=False
        )
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal" or (tag == "replace" and i2 - i1 == j2 - j1):
                self.pairs += zip(old[i1:i2], new[j1:j2], strict=True)
            else:
                self.rest.append((tag, i1, i2, j1, j2))
        stayed = [(a.path, b.path) for a, b in self.pairs if _name(a) == _name(b)]
        old_stayed = {path for path, _ in stayed}
        new_stayed = {path for _, path in stayed}
        self.left = {_name(item) for item in old if item.path not in old_stayed}
        self.arrived = {_name(item) for item in new if item.path not in new_stayed}


@dataclass(frozen=True)
class _Scope:
    """Where a list of elements lives and whether appended elements are tolerated.

    `around` holds the other parts of the same frame: a field can move between them.
    """

    where: str
    trailing_ok: bool
    variant: str
    around: tuple[_Matching, ...] = ()


class _Moves:
    """Tells a rename from a move among elements that were matched by position and layout.

    A name that both versions know is the same field: when it is at another position, the bytes
    changed their meaning although the layout is equal. Inside one struct every name of the other
    version counts. In another struct or another part of the frame a name counts when it left its
    old place or is new at its place; a name that several structs have and that stayed in the
    others says nothing about this one.
    """

    def __init__(self, matching: _Matching, around: tuple[_Matching, ...]) -> None:
        self.old_paths = {item.path for item in matching.old}
        self.new_paths = {item.path for item in matching.new}
        self.left = matching.left.union(*(part.left for part in around))
        self.arrived = matching.arrived.union(*(part.arrived for part in around))

    def describe(self, old: _Element, new: _Element) -> str | None:
        """Return how the field at this position changed its meaning, or None (same or renamed)."""
        old_struct, before = _split(old.path)
        new_struct, after = _split(new.path)
        if before == after:
            return None
        if old_struct + after in self.old_paths or after in self.left:
            return f"moved from another position; its place held {old.path}"
        if new_struct + before in self.new_paths or before in self.arrived:
            return f"takes the place of {old.path}, which moved"
        return None

    def known(self, item: _Element) -> bool:
        """Whether an appended field was somewhere else in the old version."""
        return item.path in self.old_paths or _name(item) in self.left


def _compare_matched(
    old: _Element, new: _Element, moves: _Moves, scope: _Scope, report: _Comparison
) -> None:
    where = f"{scope.where} / field {new.path}"
    checks = (
        (old.layout, new.layout, BREAKING, "wire layout changed"),
        (old.semantics, new.semantics, BREAKING, "accepted values changed"),
        (old.compatible, new.compatible, COMPATIBLE, "default changed"),
        (old.doc, new.doc, DOC, "documentation changed"),
    )
    moved = moves.describe(old, new)
    if moved is not None:
        report.add(Change(BREAKING, where, moved), scope.variant)
    elif _name(old) != _name(new):
        report.add(Change(COMPATIBLE, where, f"renamed from {old.path}"), scope.variant)
    for before, after, severity, text in checks:
        if before != after:
            report.add(
                Change(severity, where, f"{text}: {_differences(before, after)}"), scope.variant
            )


def _compare_elements(matching: _Matching, scope: _Scope, report: _Comparison) -> None:
    old, new = matching.old, matching.new
    moves = _Moves(matching, scope.around)
    for before, after in matching.pairs:
        _compare_matched(before, after, moves, scope, report)
    for tag, i1, i2, j1, j2 in matching.rest:
        if tag == "insert" and i1 == len(old):
            severity = COMPATIBLE if scope.trailing_ok else BREAKING
            reason = (
                "old receivers ignore trailing bytes"
                if scope.trailing_ok
                else "old receivers reject the extra bytes (allow_trailing_bytes is false)"
            )
            for item in new[j1:j2]:
                where = f"{scope.where} / field {item.path}"
                change = (
                    Change(BREAKING, where, "moved to the end")
                    if moves.known(item)
                    else Change(severity, where, f"field appended; {reason}")
                )
                report.add(change, scope.variant)
        else:
            for item in old[i1:i2]:
                where = f"{scope.where} / field {item.path}"
                report.add(Change(BREAKING, where, "field removed or moved"), scope.variant)
            for item in new[j1:j2]:
                where = f"{scope.where} / field {item.path}"
                report.add(Change(BREAKING, where, "field inserted or moved"), scope.variant)


def _shared_order(project: Project, interface: Interface | None, key: str) -> str:
    """Return the `endian` or `bit_order` of an interface: of its header, trailer and messages."""
    builtin = {"endian": "big", "bit_order": "msb_first"}[key]
    own = None if interface is None else getattr(interface, key)
    return str(own or project.defaults.get(key) or builtin)


def _effective(project: Project, interface: Interface | None, message: Struct, key: str) -> str:
    info = message.message
    own = getattr(info, key) if info is not None else None
    return str(own or _shared_order(project, interface, key))


def _dormant(old: Interface, new: Interface, pairs: list[tuple[_Side, _Side]]) -> frozenset[str]:
    """Return the messages that no compared profile of either version sends.

    Their conditions are not respected: a build with other defines may still send them, so they
    are compared as if they had none.
    """
    listed = {entry.name for entry in (*old.messages, *new.messages)}
    for before, after in pairs:
        listed -= {entry.name for entry in old.messages if before.flattener.sends(entry)}
        listed -= {entry.name for entry in new.messages if after.flattener.sends(entry)}
    return frozenset(listed)


def _message_ids(
    side: _Side, interface: Interface, dormant: frozenset[str] = frozenset()
) -> dict[str, int | None]:
    """Return the messages that the interface carries in this profile, and `dormant` ones."""
    ids: dict[str, int | None] = {}
    for entry in interface.messages:
        if entry.name not in dormant and not side.flattener.sends(entry):
            continue
        message = side.project.messages.get(entry.name)
        declared = message.message.id if message is not None and message.message else None
        ids[entry.name] = entry.id if entry.id is not None else declared
    return ids


def _compare_framing(
    old: Interface, new: Interface, sides: tuple[_Side, _Side], report: _Comparison
) -> None:
    where = f"interface {new.name} / framing"
    variant = sides[1].flattener.variant.name
    old_framing, new_framing = old.framing, new.framing
    breaking = {
        "kind": (old_framing.kind, new_framing.kind),
        "frame_size": (
            sides[0].flattener.value(old_framing.frame_size),
            sides[1].flattener.value(new_framing.frame_size),
        ),
        "max_frame_size": (
            sides[0].flattener.value(old_framing.max_frame_size),
            sides[1].flattener.value(new_framing.max_frame_size),
        ),
        "length_counts": (old_framing.length_counts, new_framing.length_counts),
        "direction": (old.direction, new.direction),
        "trim_trailing_zeros": (old.trim_trailing_zeros, new.trim_trailing_zeros),
    }
    for key, (before, after) in breaking.items():
        if before != after:
            report.add(Change(BREAKING, where, f"{key} {before} -> {after}"), variant)
    compatible = {
        "resync": (old_framing.resync, new_framing.resync),
        "allow_trailing_bytes": (old.allow_trailing_bytes, new.allow_trailing_bytes),
    }
    for key, (before, after) in compatible.items():
        if before != after:
            report.add(Change(COMPATIBLE, where, f"{key} {before} -> {after}"), variant)


def _match_fields(
    old: tuple[Field, ...] | None, new: tuple[Field, ...] | None, sides: tuple[_Side, _Side]
) -> _Matching:
    return _Matching(sides[0].flattener.fields(old or ()), sides[1].flattener.fields(new or ()))


def _compare_part_order(
    part: str,
    interfaces: tuple[Interface, Interface],
    sides: tuple[_Side, _Side],
    report: _Comparison,
) -> None:
    """Compare the byte and bit order of a header or trailer, which follow the interface."""
    old, new = interfaces
    for key in ("endian", "bit_order"):
        before = _shared_order(sides[0].project, old, key)
        after = _shared_order(sides[1].project, new, key)
        if before != after and any(
            side.flattener.order_matters(getattr(interface, part) or (), key)
            for side, interface in zip(sides, interfaces, strict=True)
        ):
            where = f"interface {new.name} / {part}"
            variant = sides[1].flattener.variant.name
            report.add(Change(BREAKING, where, f"{key} {before} -> {after}"), variant)


def _compare_frame(
    old: Interface,
    new: Interface,
    sides: tuple[_Side, _Side],
    dormant: frozenset[str],
    report: _Comparison,
) -> None:
    """Compare the header, the trailer and the messages, which can exchange fields."""
    where = f"interface {new.name}"
    header = _match_fields(old.header, new.header, sides)
    trailer = _match_fields(old.trailer, new.trailer, sides)
    ids = (_message_ids(sides[0], old, dormant), _message_ids(sides[1], new, dormant))
    messages = (sides[0].project.messages, sides[1].project.messages)
    payloads = {
        name: _match_fields(messages[0][name].fields, messages[1][name].fields, sides)
        for name in ids[1]
        if name in ids[0]
    }
    variant = sides[1].flattener.variant.name
    if (old.header is None) != (new.header is None):
        text = "added" if old.header is None else "removed"
        report.add(Change(BREAKING, f"{where} / header", text), variant)
    else:
        around = (trailer, *payloads.values())
        scope = _Scope(f"{where} / header", trailing_ok=False, variant=variant, around=around)
        _compare_elements(header, scope, report)
    around = (header, *payloads.values())
    scope = _Scope(f"{where} / trailer", trailing_ok=False, variant=variant, around=around)
    _compare_elements(trailer, scope, report)
    for part in ("header", "trailer"):
        _compare_part_order(part, (old, new), sides, report)
    _compare_messages((old, new), sides, _Frame(ids, payloads, (header, trailer)), report)


@dataclass(frozen=True)
class _Frame:
    """Message ids of both versions, matched payloads, and the matched parts around them."""

    ids: tuple[dict[str, int | None], dict[str, int | None]]
    payloads: dict[str, _Matching]
    around: tuple[_Matching, ...]


def _compare_messages(
    interfaces: tuple[Interface, Interface],
    sides: tuple[_Side, _Side],
    frame: _Frame,
    report: _Comparison,
) -> None:
    variant = sides[1].flattener.variant.name
    prefix = f"interface {interfaces[1].name}"
    old_ids, new_ids = frame.ids
    for name in old_ids:
        if name not in new_ids:
            report.add(Change(BREAKING, f"{prefix} / message {name}", "removed"), variant)
    for name, identifier in new_ids.items():
        where = f"{prefix} / message {name}"
        if name not in old_ids:
            report.add(Change(COMPATIBLE, where, "added"), variant)
            continue
        if old_ids[name] != identifier:
            report.add(Change(BREAKING, where, f"id {old_ids[name]} -> {identifier}"), variant)
        _compare_message_body(name, interfaces, sides, frame, report)


def _compare_message_body(
    name: str,
    interfaces: tuple[Interface, Interface],
    sides: tuple[_Side, _Side],
    frame: _Frame,
    report: _Comparison,
) -> None:
    old_project, new_project = sides[0].project, sides[1].project
    before, after = old_project.messages[name], new_project.messages[name]
    old_iface, new_iface = interfaces
    variant = sides[1].flattener.variant.name
    where = f"interface {new_iface.name} / message {name}"
    for key in ("endian", "bit_order"):
        old_value = _effective(old_project, old_iface, before, key)
        new_value = _effective(new_project, new_iface, after, key)
        if old_value != new_value:
            report.add(Change(BREAKING, where, f"{key} {old_value} -> {new_value}"), variant)
    trailing_ok = old_iface.allow_trailing_bytes
    scope = _Scope(where, trailing_ok=trailing_ok, variant=variant, around=frame.around)
    _compare_definition((before, after), frame.payloads[name], scope, report)


def _compare_definition(
    messages: tuple[Struct, Struct], matching: _Matching, scope: _Scope, report: _Comparison
) -> None:
    """Compare what a message says itself: its description and its fields."""
    if messages[0].description != messages[1].description:
        report.add(Change(DOC, scope.where, "description changed"), scope.variant)
    _compare_elements(matching, scope, report)


def _signature(side: _Side, interface: Interface) -> tuple[object, ...]:
    """Return what identifies an interface apart from its name: header, framing and message ids."""
    framing = interface.framing
    header = interface.header
    ids = _message_ids(side, interface)
    return (
        None if header is None else tuple(item.layout for item in side.flattener.fields(header)),
        framing.kind,
        side.flattener.value(framing.frame_size),
        side.flattener.value(framing.max_frame_size),
        framing.length_counts,
        frozenset(name if identifier is None else identifier for name, identifier in ids.items()),
    )


def _rename_candidates(old: Project, new: Project) -> dict[str, list[str]]:
    """Map every removed interface to the added ones with the same signature in every variant."""
    removed = sorted(set(old.interfaces) - set(new.interfaces))
    added = sorted(set(new.interfaces) - set(old.interfaces))
    if not removed or not added:
        return {name: [] for name in removed}
    pairs = _Comparison(old, new).pairs()
    before = {
        name: [_signature(side, old.interfaces[name]) for side, _ in pairs] for name in removed
    }
    after = {name: [_signature(side, new.interfaces[name]) for _, side in pairs] for name in added}
    return {name: [other for other in added if after[other] == before[name]] for name in removed}


def _renames(candidates: dict[str, list[str]]) -> dict[str, str]:
    """Return old name -> new name for the candidates that are the only match on both sides."""
    claims = [name for names in candidates.values() for name in names]
    return {
        name: found[0]
        for name, found in candidates.items()
        if len(found) == 1 and claims.count(found[0]) == 1
    }


def compare_interface(
    old: Project, new: Project, name: str, renamed_from: str | None = None
) -> InterfaceReport:
    """Compare interface `name` of two valid projects; `renamed_from` is its name in `old`."""
    before, after = old.interfaces.get(renamed_from or name), new.interfaces.get(name)
    report = InterfaceReport(
        name,
        None if before is None else before.version,
        None if after is None else after.version,
        renamed_from=renamed_from,
        project_versions=(old.version, new.version),
        file="" if after is None else after.source.file,
        project_file=new.source.file,
    )
    report.nodes = tuple(
        sorted(set(before.nodes if before else ()) | set(after.nodes if after else ()))
    )
    if before is None or after is None:
        severity, text = (
            (COMPATIBLE, "interface added") if before is None else (BREAKING, "removed")
        )
        report.changes.append(Change(severity, f"interface {name}", text))
        return report
    comparison = _Comparison(old, new)
    if renamed_from is not None:
        text = f"renamed from {renamed_from} (the name is not on the wire)"
        comparison.add(Change(COMPATIBLE, f"interface {name}", text), "")
    pairs = comparison.pairs()
    dormant = _dormant(before, after, pairs)
    for sides in pairs:
        _compare_framing(before, after, sides, comparison)
        _compare_frame(before, after, sides, dormant, comparison)
    if before.description != after.description:
        comparison.add(Change(DOC, f"interface {name}", "description changed"), "")
    _compare_units(before, after, comparison)
    report.changes = comparison.changes()
    return report


def _compare_units(before: Interface, after: Interface, report: _Comparison) -> None:
    """Report changes of the participants and of the senders of the messages."""
    where = f"interface {after.name}"
    if before.nodes != after.nodes:
        text = f"participants {', '.join(before.nodes)} -> {', '.join(after.nodes)}"
        report.add(Change(COMPATIBLE, where, text), "")
    old = {entry.name: entry.senders for entry in before.messages}
    for entry in after.messages:
        if entry.name in old and old[entry.name] != entry.senders:
            text = f"senders {', '.join(old[entry.name])} -> {', '.join(entry.senders)}"
            report.add(Change(COMPATIBLE, f"{where} / message {entry.name}", text), "")


def affected_nodes(reports: list[InterfaceReport]) -> list[str]:
    """Return the units that take part in an interface with a change."""
    names = {node for item in reports if item.changes for node in item.nodes}
    return sorted(names)


def _users(project: Project, name: str) -> list[Interface]:
    """Return the interfaces that carry a message."""
    return [
        interface
        for interface in project.interfaces.values()
        if any(entry.name == name for entry in interface.messages)
    ]


def _orders(side: _Side, message: Struct, key: str) -> set[str]:
    """Return every `endian` or `bit_order` the message is sent with."""
    listed = _users(side.project, message.name)
    users = [user for user in listed if message.name in _message_ids(side, user)] or listed
    if not users:
        return {_effective(side.project, None, message, key)}
    return {_effective(side.project, user, message, key) for user in users}


def _compare_loose_message(
    name: str, pairs: list[tuple[_Side, _Side]], report: _Comparison
) -> None:
    """Compare a message of both projects in the profiles that have it (all when none has it)."""
    exists = [
        (
            before.flattener.holds(before.project.messages[name].condition),
            after.flattener.holds(after.project.messages[name].condition),
        )
        for before, after in pairs
    ]
    dormant = not any(old or new for old, new in exists)
    for sides, (old, new) in zip(pairs, exists, strict=True):
        if dormant or (old and new):
            _compare_loose_definition(name, sides, report)
        elif old or new:
            change = (
                Change(BREAKING, f"message {name}", "removed")
                if old
                else Change(COMPATIBLE, f"message {name}", "added")
            )
            report.add(change, sides[1].flattener.variant.name)


def _compare_loose_definition(name: str, sides: tuple[_Side, _Side], report: _Comparison) -> None:
    """Compare a message of both projects without an interface around it."""
    old, new = sides[0].project, sides[1].project
    before, after = old.messages[name], new.messages[name]
    variant = sides[1].flattener.variant.name
    where = f"message {name}"
    old_id = before.message.id if before.message else None
    new_id = after.message.id if after.message else None
    if old_id != new_id:
        report.add(Change(BREAKING, where, f"id {old_id} -> {new_id}"), variant)
    for key in ("endian", "bit_order"):
        # An interface may set the order of its messages; the old order has to stay available.
        old_values = _orders(sides[0], before, key)
        new_values = _orders(sides[1], after, key)
        if not old_values <= new_values:
            text = f"{key} {'/'.join(sorted(old_values))} -> {'/'.join(sorted(new_values))}"
            report.add(Change(BREAKING, where, text), variant)
    scope = _Scope(where, trailing_ok=False, variant=variant)
    matching = _match_fields(before.fields, after.fields, sides)
    _compare_definition((before, after), matching, scope, report)


def _compare_loose_messages(
    old: Project, new: Project, renames: dict[str, str]
) -> MessagesReport | None:
    """Compare the messages that no compared interface carried in the old version.

    Returns None when there is nothing to say: every message was compared in an interface, or
    belonged to a removed interface (which has its own report) and did not change.
    """
    kept = {name for name in old.interfaces if name in new.interfaces or name in renames}
    loose = {
        name: _users(old, name)
        for name in old.messages
        if not any(user.name in kept for user in _users(old, name))
    }
    added = [name for name in new.messages if name not in old.messages and not _users(new, name)]
    comparison = _Comparison(old, new)
    pairs = comparison.pairs()
    for name, users in loose.items():
        if name in new.messages:
            _compare_loose_message(name, pairs, comparison)
        elif not users:
            comparison.add(Change(BREAKING, f"message {name}", "removed"), "")
    for name in added:
        comparison.add(Change(COMPATIBLE, f"message {name}", "added"), "")
    changes = comparison.changes()
    if not changes and all(loose.values()):
        return None
    versions = (old.version, new.version)
    return MessagesReport(
        "messages outside compared interfaces",
        *versions,
        changes,
        project_versions=versions,
        project_file=new.source.file,
    )


def compare_projects(
    old: Project, new: Project, interfaces: list[str] | None = None
) -> list[InterfaceReport]:
    """Compare the named interfaces (default: every interface of either project).

    A renamed interface can be named by its old or its new name and gives one report. Without
    `interfaces` the last report may be a `MessagesReport`: the messages that no interface covers.
    """
    candidates = _rename_candidates(old, new)
    renames = _renames(candidates)
    origins = {after: before for before, after in renames.items()}
    names = interfaces or sorted(set(old.interfaces) | set(new.interfaces))
    reports = []
    for name in dict.fromkeys(renames.get(name, name) for name in names):
        report = compare_interface(old, new, name, origins.get(name))
        similar = candidates.get(name)
        if report.removed and similar:
            have = "has" if len(similar) == 1 else "have"
            text = (
                f"removed; perhaps renamed: {', '.join(similar)} {have} the same header, framing "
                "and message ids, but the match is not unique"
            )
            report.changes = [Change(BREAKING, f"interface {name}", text)]
        reports.append(report)
    loose = None if interfaces else _compare_loose_messages(old, new, renames)
    if loose is not None:
        reports.append(loose)
    return reports


def _unknown_interfaces(old: Project, new: Project, names: list[str] | None) -> list[Issue]:
    """Return an error for every requested interface that neither version has."""
    known = set(old.interfaces) | set(new.interfaces)
    return [
        Issue(new.source.file, None, f"/interfaces/{name}", "no such interface in either version")
        for name in names or ()
        if name not in known
    ]


def _load_valid(location: Path) -> tuple[Project | None, list[Issue]]:
    result = load_project(location)
    issues = list(result.issues)
    if result.project is not None:
        issues += Validator(result.project).run()
    return (None if errors_only(issues) else result.project), issues


def compare_paths(
    old: Path, new: Path, interfaces: list[str] | None = None
) -> tuple[list[InterfaceReport], list[Issue]]:
    """Load, validate and compare two project versions; reports are empty when either is invalid."""
    old_project, old_issues = _load_valid(old)
    new_project, new_issues = _load_valid(new)
    issues = old_issues + new_issues
    if old_project is None or new_project is None:
        return [], issues
    unknown = _unknown_interfaces(old_project, new_project, interfaces)
    if unknown:
        return [], issues + unknown
    return compare_projects(old_project, new_project, interfaces), issues


def main(argv: list[str] | None = None) -> int:
    """Print the compatibility report; exit 1 on invalid input or an insufficient version bump."""
    parser = argparse.ArgumentParser(prog="python -m wireforge.compat")
    parser.add_argument("old", type=Path)
    parser.add_argument("new", type=Path)
    parser.add_argument("--interface", action="append", dest="interfaces")
    args = parser.parse_args(argv)
    reports, issues = compare_paths(args.old, args.new, args.interfaces)
    for issue in issues:
        sys.stdout.write(f"{issue}\n")
    for report in reports:
        sys.stdout.write(report.text())
    if not reports and not errors_only(issues):
        sys.stdout.write(f"{NOTHING_COMPARED}\n")
    failed = errors_only(issues) or any(not report.version_ok for report in reports)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
