"""Expected results of the generated C++ tests, computed with the reference codec.

For every profile of a project this module derives, per message:

- the encoding of the default value (`T{}`);
- boundary cases: every scalar member (and the first element of every array) at its minimum and
  maximum, one step outside its range when the C++ member type can hold that value, and an invalid
  value for enum members;
- element counts: every variable-size array emptied (the pattern value already fills arrays to
  their capacity);
- decode cases: single-byte mutations of the pattern payload, the first one for every distinct
  decode error and field (bad checksum, count above the maximum, wrong constant, value out of
  range, ...), plus a truncated and an extended payload;

and per interface the pattern frame of every message and a corrupted frame. The reference codec
is the oracle: every expectation is either the payload it produces or the status it reports.
"""

from __future__ import annotations

import dataclasses
import struct
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from wireforge.codec import FLOAT32_MAX, CodecError, ReferenceCodec
from wireforge.cpp import Names, wire_only
from wireforge.golden import Sampler, holds
from wireforge.model import BUILTIN_BITS, FLOAT_TYPES, Field, Interface, Project, Scalar, Struct
from wireforge.nodes import entry_directions

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from wireforge.codec import ChecksumPlugin

OK = "Ok"
BYTE_BITS = 8
BYTE_MASK = 0xFF
MUTATIONS: tuple[tuple[str, Callable[[int], int]], ...] = (
    ("inc", lambda byte: (byte + 1) & BYTE_MASK),
    ("x80", lambda byte: byte ^ 0x80),
    ("xff", lambda byte: byte ^ BYTE_MASK),
)
GARBAGE_BYTES = 3

# Payload bytes, or the name of the status the operation fails with.
Outcome = bytes | str


class Clear:
    """Edit value: empty the array (or string)."""

    def __repr__(self) -> str:
        """Readable form for test output."""
        return "Clear()"


CLEAR = Clear()


@dataclass(frozen=True)
class Edit:
    """Change applied to the pattern value: `target` is the C++ member path below the value."""

    field: Field
    target: str
    value: Scalar | Clear


@dataclass(frozen=True)
class EncodeCase:
    """Pattern value with one edit: expected serialize() outcome and validate() status."""

    name: str
    edit: Edit
    encoded: Outcome
    validated: str


@dataclass(frozen=True)
class FrameRoom:
    """A message that encodes on an interface and the size of its frame.

    `value` is None when that is the default value; a default outside its range (SR-29) does not
    encode, and `value` then has the fields moved inside.
    """

    index: int
    size: int
    overhead: int
    value: dict[str, Any] | None = None


def _sent(interface: Interface, payload: bytes) -> bytes:
    """Return the payload as a frame of the interface carries it (trimmed trailing zeros)."""
    if not interface.trim_trailing_zeros:
        return payload
    return payload[:1] + payload[1:].rstrip(b"\0")


@dataclass(frozen=True)
class DecodeCase:
    """Payload bytes and the status deserialize() must return.

    `path` is the codec error path (`/<field>/<index>/<field>`) of the failure, empty for `Ok`.
    """

    name: str
    payload: bytes
    status: str
    path: str = ""


@dataclass(frozen=True)
class MessageCases:
    """All cases of one message in one profile."""

    message: Struct
    pattern: dict[str, Any]
    default_encoded: Outcome
    default_validated: str
    encodes: tuple[EncodeCase, ...]
    decodes: tuple[DecodeCase, ...]
    pattern_encoded: Outcome = b""


@dataclass(frozen=True)
class InterfaceCases:
    """Frames of one interface in one profile.

    `frames` holds the pattern frame of every message the unit receives (index into the interface's
    message list) and `passive` that of every message it only sends: the frames of the latter are
    valid but not for this unit.
    `corrupt` is the first frame with its last byte inverted and `corrupt_status` the status it
    is rejected with (`Ok` when the change is harmless). `exact` is false when a frame decoder
    that resynchronizes could find a frame start inside the corrupted frame, so the number of
    errors and the recovery are not predictable byte by byte. `default_frame_size` is the frame
    size of the first message's default value, `overhead` the size of header and trailer.
    `defaults` has, for every message the unit sends, the index, the frame size of its default value
    (0 when it does not encode) and the size of header and trailer; `rooms` has a value of those
    messages that encodes. `raw_errors` has, for every
    message of `frames` whose pattern payload has a rejected mutation, the index and the first such
    decode case, computed with the settings (byte order) of this interface.
    """

    interface: Interface
    frames: tuple[tuple[int, bytes], ...]
    corrupt: bytes
    corrupt_status: str
    exact: bool
    sync: bytes
    default_frame_size: int
    overhead: int
    defaults: tuple[tuple[int, int, int], ...] = ()
    raw_errors: tuple[tuple[int, DecodeCase], ...] = ()
    passive: tuple[tuple[int, bytes], ...] = ()
    rooms: tuple[FrameRoom, ...] = ()


@dataclass(frozen=True)
class ProfileCases:
    """Cases of one profile (`None` for a project without profiles)."""

    profile: str | None
    messages: tuple[MessageCases, ...]
    interfaces: tuple[InterfaceCases, ...]


@dataclass(frozen=True)
class _Slot:
    """A member reachable from the message value: C++ path and JSON path."""

    field: Field
    target: str
    path: tuple[str | int, ...]
    element: bool


def _outcome(action: Callable[[], bytes]) -> Outcome:
    try:
        return action()
    except CodecError as error:
        return error.status


def _status(action: Callable[[], object]) -> str:
    try:
        action()
    except CodecError as error:
        return error.status
    return OK


def _identifier(target: str) -> str:
    return target.replace("[", "_").replace("U]", "").replace("]", "").replace(".", "_")


def _f32(value: float) -> float:
    return float(struct.unpack(">f", struct.pack(">f", value))[0])


def _replace(value: object, path: tuple[str | int, ...], new: object) -> object:
    """Return a copy of a JSON-like value with the element at `path` replaced."""
    if not path:
        return new
    head, rest = path[0], path[1:]
    if isinstance(value, dict) and isinstance(head, str):
        return {**value, head: _replace(value[head], rest, new)}
    if isinstance(value, list) and isinstance(head, int):
        copy = list(value)
        copy[head] = _replace(copy[head], rest, new)
        return copy
    message = f"cannot follow {path!r}"
    raise TypeError(message)


def _edited(pattern: dict[str, Any], slot: _Slot, value: Scalar | Clear) -> dict[str, Any]:
    """Return the pattern value with the member at `slot` set to `value`."""
    new: object = value
    if isinstance(value, Clear):
        new = "" if slot.field.type == "char" else []
    edited = _replace(pattern, slot.path, new)
    if not isinstance(edited, dict):
        message = "a message value is a mapping"
        raise TypeError(message)
    return edited


class _ProfileOracle:
    """Computes the cases of one profile."""

    def __init__(self, project: Project, profile: str | None, plugins: dict[str, Any]) -> None:
        self.project = project
        self.profile = profile
        self.codec = ReferenceCodec(project, profile, plugins)
        self.sampler = Sampler(self.codec)
        self.names = Names(project)

    # --- messages -------------------------------------------------------------------------------

    def messages(self) -> tuple[MessageCases, ...]:
        variant = self.codec.variant
        return tuple(
            self.message(item)
            for item in self.project.messages.values()
            if holds(item.condition, variant)
        )

    def encode(self, message: str, value: dict[str, Any]) -> Outcome:
        return _outcome(lambda: self.codec.encode_message(message, value))

    def validated(self, message: str, value: dict[str, Any]) -> str:
        settings = dataclasses.replace(
            self.codec.message_settings(message), check_encode=True, counts_with_arrays=True
        )
        return _status(lambda: self.codec.encode_message(message, value, settings=settings))

    def message(self, item: Struct) -> MessageCases:
        pattern = self.sampler.struct(item.fields)
        default = self.codec.default_value(item.name)
        encoded = self.encode(item.name, pattern)
        cases: list[EncodeCase] = []
        for slot in self.slots(item, pattern, "", ()):
            for suffix, value in self.edits(slot):
                edited = _edited(pattern, slot, value)
                cases.append(
                    EncodeCase(
                        f"{_identifier(slot.target)}_{suffix}",
                        Edit(slot.field, slot.target, value),
                        self.encode(item.name, edited),
                        self.validated(item.name, edited),
                    )
                )
        decodes = self.decodes(item.name, encoded) if isinstance(encoded, bytes) else ()
        return MessageCases(
            item,
            pattern,
            self.encode(item.name, default),
            self.validated(item.name, default),
            tuple(cases),
            decodes,
            encoded,
        )

    def slots(
        self, item: Struct, value: dict[str, Any], prefix: str, path: tuple[str | int, ...]
    ) -> Iterator[_Slot]:
        hidden = wire_only(item)
        for field in item.fields:
            if field.name in hidden or field.name not in value:
                continue
            target = f"{prefix}{field.name}"
            here = (*path, field.name)
            inner = self.project.types.get(field.type)
            current = value[field.name]
            if field.occurs is None:
                if inner is not None:
                    yield from self.slots(inner, current, f"{target}.", here)
                else:
                    yield _Slot(field, target, here, element=False)
                continue
            yield _Slot(field, target, here, element=False)
            if not isinstance(current, list) or not current:
                continue
            if inner is not None:
                yield from self.slots(inner, current[0], f"{target}[0U].", (*here, 0))
            else:
                yield _Slot(field, f"{target}[0U]", (*here, 0), element=True)

    def edits(self, slot: _Slot) -> list[tuple[str, Scalar | Clear]]:
        item = slot.field
        if item.occurs is not None and not slot.element:
            occurs = item.occurs
            dynamic = occurs.count is not None or occurs.fill or item.type == "char"
            return [("empty", CLEAR)] if dynamic else []
        if item.type in self.project.user_types:
            return []  # opaque N-byte value: no boundary/mutation strategy
        if item.type in self.project.enums:
            return self.enum_edits(item)
        if item.type in FLOAT_TYPES:
            return self.float_edits(item)
        if item.type in {"bool", "char"}:
            return []
        return self.int_edits(item)

    def enum_edits(self, item: Field) -> list[tuple[str, Scalar | Clear]]:
        """Every member once (each is a valid value), then the first value that is no member."""
        enum = self.project.enums[item.type]
        limits = self.names.type_limits(item)
        members = set(enum.values.values())
        high = limits[1] if limits is not None else 0
        invalid = next((value for value in range(high + 1) if value not in members), None)
        edits: list[tuple[str, Scalar | Clear]] = [
            (f"member_{name}", value) for name, value in enum.values.items()
        ]
        if invalid is not None:
            edits.append(("invalid", invalid))
        return edits

    def int_edits(self, item: Field) -> list[tuple[str, Scalar | Clear]]:
        low, high = self.codec.int_range(item)
        lower, upper = self.codec.bound(item.min), self.codec.bound(item.max)
        if lower is not None:
            low = max(low, int(lower))
        if upper is not None:
            high = min(high, int(upper))
        limits = self.names.type_limits(item)
        candidates = [("min", low), ("max", high)]
        if limits is not None and low - 1 >= limits[0]:
            candidates.append(("below_min", low - 1))
        if limits is not None and high + 1 <= limits[1]:
            candidates.append(("above_max", high + 1))
        return _unique(candidates)

    def float_edits(self, item: Field) -> list[tuple[str, Scalar | Clear]]:
        lower, upper = self.codec.bound(item.min), self.codec.bound(item.max)
        candidates: list[tuple[str, float]] = []
        if lower is not None:
            candidates += [("min", lower), ("below_min", lower - 1.0)]
        if upper is not None:
            candidates += [("max", upper), ("above_max", upper + 1.0)]
        if item.type == "f32":
            candidates = [
                (name, _f32(value)) for name, value in candidates if abs(value) <= FLOAT32_MAX
            ]
        return _unique(candidates)

    def decodes(
        self, message: str, payload: bytes, interface: str | None = None
    ) -> tuple[DecodeCase, ...]:
        def failure(data: bytes) -> tuple[str, str]:
            try:
                self.codec.decode_message(message, data, interface)
            except CodecError as error:
                return error.status, error.path
            return OK, ""

        def status(data: bytes) -> str:
            return failure(data)[0]

        cases: dict[tuple[str, str], DecodeCase] = {}
        for index, original in enumerate(payload):
            for name, change in MUTATIONS:
                data = payload[:index] + bytes([change(original)]) + payload[index + 1 :]
                found = failure(data)
                if found[0] != OK and found not in cases:
                    cases[found] = DecodeCase(f"byte{index}_{name}", data, found[0], found[1])
        extra = [DecodeCase("extended", payload + b"\x00", status(payload + b"\x00"))]
        if payload:
            extra.insert(0, DecodeCase("truncated", payload[:-1], status(payload[:-1])))
        return (*cases.values(), *extra)

    # --- interfaces -----------------------------------------------------------------------------

    def interfaces(self) -> tuple[InterfaceCases, ...]:
        result = []
        for _, interface in sorted(self.project.interfaces.items()):
            cases = self.interface(interface)
            if cases is not None:
                result.append(cases)
        return tuple(result)

    def interface(self, interface: Interface) -> InterfaceCases | None:
        frames: list[tuple[int, bytes]] = []
        variant = self.codec.variant
        for index, entry in enumerate(interface.messages):
            message = self.project.messages[entry.name]
            if not holds(entry.condition, variant) or not holds(message.condition, variant):
                continue
            frame = self.frame(interface, message)
            if isinstance(frame, bytes) and frame:
                frames.append((index, frame))
        if not frames:
            return None
        way = entry_directions(self.project, interface)
        sent = [item for item in frames if way[interface.messages[item[0]].name] != "receive"]
        passive = tuple(item for item in frames if way[interface.messages[item[0]].name] == "send")
        frames = [item for item in frames if way[interface.messages[item[0]].name] != "send"]
        first = (frames or list(passive))[0][1]
        corrupt = first[:-1] + bytes([first[-1] ^ BYTE_MASK])
        status = _status(lambda: self.codec.decode_frame(interface.name, corrupt))
        sync = self.sync_bytes(interface)
        resync = interface.framing.resync and interface.framing.kind != "none"
        exact = not resync or (bool(sync) and sync not in corrupt[1:])
        first_message = interface.messages[sent[0][0] if sent else frames[0][0]].name
        first_index = next(
            index for index, entry in enumerate(interface.messages) if entry.name == first_message
        )
        _, size, overhead = self.default_sizes(interface, first_index)
        defaults = tuple(self.default_sizes(interface, index) for index, _ in sent)
        raw_errors = tuple(
            found for index, _ in frames if (found := self.raw_error(interface, index)) is not None
        )
        return InterfaceCases(
            interface,
            tuple(frames),
            corrupt,
            status,
            exact,
            sync,
            size,
            overhead,
            defaults,
            raw_errors,
            passive,
            tuple(room for index, _ in sent for room in self.rooms(interface, index)),
        )

    def rooms(self, interface: Interface, index: int) -> Iterator[FrameRoom]:
        """Return the message with its default value, else with a value that encodes."""
        name = interface.messages[index].name
        for value in (None, self.sampler.start(name)):
            _, size, overhead = self.frame_sizes(interface, index, value)
            if size:
                yield FrameRoom(index, size, overhead, value)
                return

    def raw_error(self, interface: Interface, index: int) -> tuple[int, DecodeCase] | None:
        """Return the first rejected mutation of a message payload on this interface."""
        message = self.project.messages[interface.messages[index].name]
        pattern = self.sampler.struct(message.fields)
        try:
            payload = self.codec.encode_message(message.name, pattern, interface.name)
        except CodecError:
            return None
        # A receiver of trimmed payloads reads a short payload as zero padded, so a shortened
        # payload is not an error there.
        trimmed = interface.trim_trailing_zeros
        failing = next(
            (
                case
                for case in self.decodes(message.name, payload, interface.name)
                if case.status != OK and not (trimmed and len(case.payload) < len(payload))
            ),
            None,
        )
        return None if failing is None else (index, failing)

    def default_sizes(self, interface: Interface, index: int) -> tuple[int, int, int]:
        """Return (message index, frame size of the default value, header and trailer size)."""
        return self.frame_sizes(interface, index, None)

    def frame_sizes(
        self, interface: Interface, index: int, value: dict[str, Any] | None
    ) -> tuple[int, int, int]:
        """Return the same for any value; the size is 0 when it does not encode."""
        name = interface.messages[index].name
        payload = _outcome(lambda: self.codec.encode_message(name, value, interface.name))
        header = self.sampler.header(interface)
        frame = _outcome(lambda: self.codec.encode_frame(interface.name, name, value, header))
        if isinstance(payload, str) or isinstance(frame, str):
            return index, 0, 0
        return index, len(frame), len(frame) - len(_sent(interface, payload)) if frame else 0

    def frame(self, interface: Interface, message: Struct) -> Outcome:
        pattern = self.sampler.struct(message.fields)
        header = self.sampler.header(interface)
        return _outcome(
            lambda: self.codec.encode_frame(interface.name, message.name, pattern, header)
        )

    def sync_bytes(self, interface: Interface) -> bytes:
        settings = self.codec.interface_settings(interface)
        order: Literal["big", "little"] = "big" if settings.endian == "big" else "little"
        result = b""
        for item in interface.header or ():
            if item.role == "sync" and isinstance(item.const, int):
                width = BUILTIN_BITS[item.type] // BYTE_BITS
                result += item.const.to_bytes(width, order)
        return result


def _unique(candidates: list[tuple[str, Any]]) -> list[tuple[str, Scalar | Clear]]:
    seen: set[object] = set()
    result: list[tuple[str, Scalar | Clear]] = []
    for name, value in candidates:
        if value not in seen:
            seen.add(value)
            result.append((name, value))
    return result


def cases(
    project: Project, plugins: dict[str, ChecksumPlugin] | None = None
) -> tuple[ProfileCases, ...]:
    """Cases of every profile of a valid project (one entry without profiles)."""
    result = []
    profiles: list[str | None] = [*project.profiles] or [None]
    for profile in profiles:
        oracle = _ProfileOracle(project, profile, dict(plugins or {}))
        result.append(ProfileCases(profile, oracle.messages(), oracle.interfaces()))
    return tuple(result)
