"""Golden vectors: reference encodings of every message of a project, per profile and interface.

Each vector holds a value, its payload bytes and its complete frame. Two samples are produced per
message: `default` (the `init()` value, with a value inside the range for every field that starts
outside it, SR-29) and `pattern` (every field set to a non-trivial value inside its range, arrays
filled to capacity, optional fields present). A vector has a `header` when a header field starts
outside its range: the values the sender sets. Vectors are stored as JSON
and are the shared truth for the reference codec and the generated C++ tests.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import struct
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from wireforge import expr
from wireforge.codec import FLOAT32_MAX, CodecError, ReferenceCodec
from wireforge.expr import ExprError
from wireforge.loader import load_project
from wireforge.model import FLOAT_TYPES, Field, Interface, Project
from wireforge.validate import FILLED_ROLES

if TYPE_CHECKING:
    from wireforge.codec import ChecksumPlugin
    from wireforge.validate import Variant

FLOAT_SPAN = 1000.0
CHAR_PATTERN = "WireForge"
BYTE_MAX = 255


def _f32(value: float) -> float:
    return float(struct.unpack(">f", struct.pack(">f", value))[0])


class Sampler:
    """Builds the samples of a message."""

    def __init__(self, codec: ReferenceCodec) -> None:
        """Sample values in the profile of `codec`."""
        self.codec = codec
        self.project = codec.project

    def struct(self, fields: tuple[Field, ...]) -> dict[str, Any]:
        """Return the pattern value of a struct with these fields."""
        value: dict[str, Any] = {}
        for item in fields:
            if not self.codec.validator.present(item, self.codec.variant):
                continue
            if item.checksum is not None or item.const is not None or item.reserved:
                continue
            value[item.name] = self.field(item, value)
        return value

    # --- start values inside their ranges (SR-29) -----------------------------------------------

    def start(self, message: str) -> dict[str, Any]:
        """Return the `init()` value of a message with the fields outside their range moved in."""
        fields = self.project.messages[message].fields
        return self._inside_struct(fields, self.codec.default_value(message))

    def header(self, interface: Interface) -> dict[str, Any]:
        """Return a value for every header field the sender sets that starts outside its range."""
        values: dict[str, Any] = {}
        for item in interface.header or ():
            if item.const is not None or item.role in FILLED_ROLES or item.checksum is not None:
                continue
            if item.reserved:  # not a member of the header, and its range is not checked
                continue
            start = 0 if item.default is None else item.default
            inside = self._inside_scalar(item, start, 0)
            if inside != start:
                values[item.name] = inside
        return values

    def _inside_struct(self, fields: tuple[Field, ...], value: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for item in fields:
            if item.name not in value:
                continue
            start = value[item.name]
            if item.checksum is None and item.const is None and not item.reserved:
                start = self._inside_field(item, start, fields, result)
            result[item.name] = start
        return result

    def _inside_field(
        self, item: Field, start: object, fields: tuple[Field, ...], before: dict[str, Any]
    ) -> object:
        if item.occurs is None:
            return self._inside_element(item, start, 0)
        if not isinstance(start, (list, str)):
            return start
        count = self._start_length(item, len(start), fields, before)
        more = self._array_field(item, before)
        if isinstance(start, str) or not isinstance(more, list):
            text = f"{start}{str(more)[len(start) :]}"
            return text[:count]
        kept = [self._inside_element(item, element, index) for index, element in enumerate(start)]
        return [*kept, *more[len(kept) :]][:count]

    def _start_length(
        self, item: Field, given: int, fields: tuple[Field, ...], before: dict[str, Any]
    ) -> int:
        """Return how many elements an array needs to be valid, at least the ones it starts with."""
        occurs = item.occurs
        if occurs is None:
            return given
        if occurs.count is None and not occurs.fill:
            padded = item.type == "char" and self._accepts(item, 0)
            return given if padded else self.length(item, before)
        name = occurs.count.strip() if isinstance(occurs.count, str) else ""
        if occurs.count is not None and not name.isidentifier():
            return self.length(item, before)
        least = (
            0
            if occurs.min is None
            else self.codec.validator.static_value(occurs.min, self.codec.variant)
        )
        limits = [self.codec.bound(counter.min) for counter in fields if counter.name == name]
        return max([given, least or 0, *(int(limit or 0) for limit in limits)])

    def _inside_element(self, item: Field, start: object, index: int) -> object:
        inner = self.project.types.get(item.type)
        if inner is not None and isinstance(start, dict):
            return self._inside_struct(inner.fields, start)
        return self._inside_scalar(item, start, index)

    def _inside_scalar(self, item: Field, start: object, index: int) -> object:
        """Return `start`, or the nearest value the range of the field accepts."""
        enum = self.project.enums.get(item.type)
        number = enum.values.get(start) if enum is not None and isinstance(start, str) else start
        if isinstance(number, str) and len(number) == 1:
            number = ord(number)
        if not isinstance(number, (int, float)) or self._accepts(item, number):
            return start
        if enum is not None or item.type == "char":
            return self.scalar(item, index)
        low, high = self.bounds(item)
        nearest = low if number < low else high
        if item.type in FLOAT_TYPES:
            rounded = _f32(nearest) if item.type == "f32" else float(nearest)
            return rounded if self._accepts(item, rounded) else self.scalar(item, index)
        return int(nearest)

    def _accepts(self, item: Field, number: float) -> bool:
        low, high = self.codec.bound(item.min), self.codec.bound(item.max)
        return (low is None or number >= low) and (high is None or number <= high)

    # --- pattern --------------------------------------------------------------------------------

    def length(self, item: Field, value: dict[str, Any]) -> int:
        """Return the element count of an array (capacity, or its count expression)."""
        occurs = item.occurs
        capacity = (
            self.codec.validator.static_value(occurs.max, self.codec.variant) if occurs else 1
        )
        count = occurs.count if occurs is not None else None
        if not isinstance(count, str) or count.strip().isidentifier():
            return capacity or 0
        scope_values = dict(self.codec.variant.scope.values)
        scope_values.update({k: int(v) for k, v in value.items() if isinstance(v, (bool, int))})
        try:
            node = expr.parse(count)
            scope = self.codec.variant.scope
            return expr.evaluate(node, type(scope)(scope_values, scope.members, scope.sizes))
        except ExprError:
            return 0

    def field(self, item: Field, value: dict[str, Any]) -> object:
        """Return the pattern value of one field (`value` holds the fields before it)."""
        if item.occurs is None:
            return self._scalar_field(item)
        return self._array_field(item, value)

    def _scalar_field(self, item: Field) -> object:
        inner = self.project.types.get(item.type)
        if inner is not None:
            return self.struct(inner.fields)
        user = self.project.user_types.get(item.type)
        if user is not None:
            return self._user_bytes(user.size_bytes, 0)
        return self.scalar(item, 0)

    def _array_field(self, item: Field, value: dict[str, Any]) -> object:
        count = self.length(item, value)
        if item.type == "char":
            return (CHAR_PATTERN * (count // len(CHAR_PATTERN) + 1))[:count]
        inner = self.project.types.get(item.type)
        if inner is not None:
            return [self.struct(inner.fields) for _ in range(count)]
        user = self.project.user_types.get(item.type)
        if user is not None:
            return [self._user_bytes(user.size_bytes, index) for index in range(count)]
        return [self.scalar(item, index) for index in range(count)]

    def _user_bytes(self, size_bytes: int, index: int) -> bytes:
        """Deterministic, position-distinct byte pattern for an opaque user type."""
        return bytes((index + offset) % 256 for offset in range(size_bytes))

    def scalar(self, item: Field, index: int) -> object:
        """Return the pattern value of element `index` of a scalar field."""
        enum = self.project.enums.get(item.type)
        if enum is not None:
            members = sorted(enum.values, key=lambda name: enum.values[name])
            members = [m for m in members if self._accepts(item, enum.values[m])] or members
            return members[(len(members) - 1 - index) % len(members)]
        if item.type == "bool":
            return index % 2 == 0
        if item.type == "char":
            code = ord("A") + index % 26
            if self._accepts(item, code):
                return chr(code)
            first = int(self.codec.bound(item.min) or 0)
            last = int(self.codec.bound(item.max) or BYTE_MAX)
            return chr(first + index % (last - first + 1))
        low, high = self.bounds(item)
        if item.type in FLOAT_TYPES:
            number = low + (high - low) * 0.75
            return _f32(number) if item.type == "f32" else number
        return max(int(low), int(low) + (int(high) - int(low)) * 2 // 3 - index)

    def bounds(self, item: Field) -> tuple[float, float]:
        """Return the valid range of a numeric field in this profile."""
        if item.type in FLOAT_TYPES:
            low, high = -FLOAT_SPAN, FLOAT_SPAN
        else:
            low, high = self.codec.int_range(item)
        lower = self.codec.bound(item.min)
        upper = self.codec.bound(item.max)
        if item.type in FLOAT_TYPES:  # a limit beyond the usual span moves the span there
            largest = FLOAT32_MAX if item.type == "f32" else sys.float_info.max
            if lower is not None and lower > high:
                high = min(lower + max(FLOAT_SPAN, abs(lower)), largest)
            if upper is not None and upper < low:
                low = max(upper - max(FLOAT_SPAN, abs(upper)), -largest)
        return (
            low if lower is None else max(low, lower),
            high if upper is None else min(high, upper),
        )


def holds(condition: str | None, variant: Variant) -> bool:
    """Return whether an `if:` condition is true in a profile (a missing one always is)."""
    if condition is None:
        return True
    try:
        return expr.evaluate(expr.parse_condition(condition), variant.scope) != 0
    except ExprError:
        return True


def _profiles(project: Project) -> list[str | None]:
    return list(project.profiles) or [None]


def _vector(
    codec: ReferenceCodec,
    interface: str,
    message: str,
    sample: tuple[str, dict[str, Any]],
    header: dict[str, Any],
) -> dict[str, Any]:
    name, value = sample
    payload = codec.encode_message(message, value, interface)
    frame = codec.encode_frame(interface, message, value, header)
    return {
        "interface": interface,
        "message": message,
        "sample": name,
        "value": codec.decode_message(message, payload, interface),
        "payload": payload.hex(),
        "frame": frame.hex(),
        **({"header": header} if header else {}),
    }


def vectors(
    project: Project, plugins: dict[str, ChecksumPlugin] | None = None
) -> list[dict[str, Any]]:
    """Every golden vector of a valid project, in a stable order."""
    result: list[dict[str, Any]] = []
    for profile in _profiles(project):
        codec = ReferenceCodec(project, profile, plugins)
        sampler = Sampler(codec)
        for interface_name, interface in sorted(project.interfaces.items()):
            header = sampler.header(interface)
            for entry in interface.messages:
                message = project.messages[entry.name]
                if not holds(entry.condition, codec.variant) or not holds(
                    message.condition, codec.variant
                ):
                    continue  # the message does not exist in this profile
                fields = message.fields
                samples = (
                    ("default", sampler.start(entry.name)),
                    ("pattern", sampler.struct(fields)),
                )
                for sample in samples:
                    vector = _vector(codec, interface_name, entry.name, sample, header)
                    result.append({"profile": profile, **vector})
    return result


def _jsonable(value: object) -> object:
    """Replace raw bytes (an opaque user type's value) with a JSON-safe, unambiguous wrapper.

    `__bytes_hex__` can never collide with a field name: SR-2 rejects any identifier containing
    `__`.
    """
    if isinstance(value, bytes):
        return {"__bytes_hex__": value.hex()}
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    return value


def render(project: Project, plugins: dict[str, ChecksumPlugin] | None = None) -> str:
    """Golden vectors as canonical JSON text."""
    return json.dumps(_jsonable(vectors(project, plugins)), indent=2, sort_keys=True) + "\n"


def load_plugins(path: Path) -> dict[str, ChecksumPlugin]:
    """Load `PLUGINS` (custom checksum impl name -> function) from a Python file."""
    spec = importlib.util.spec_from_file_location(f"wireforge_plugins_{path.stem}", path)
    if spec is None or spec.loader is None:
        message = f"cannot load plugins from {path}"
        raise ValueError(message)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    plugins: dict[str, ChecksumPlugin] = dict(module.PLUGINS)
    return plugins


def main(argv: list[str] | None = None) -> int:
    """Write (or with --check compare) the golden vector file of a project."""
    parser = argparse.ArgumentParser(prog="python -m wireforge.golden")
    parser.add_argument("project", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--check", action="store_true", help="fail when the file is outdated")
    parser.add_argument("--plugins", type=Path, help="Python file defining PLUGINS")
    args = parser.parse_args(argv)
    result = load_project(args.project)
    if result.project is None:
        for issue in result.issues:
            sys.stdout.write(f"{issue}\n")
        return 1
    try:
        text = render(result.project, load_plugins(args.plugins) if args.plugins else None)
    except CodecError as error:
        sys.stdout.write(f"{error}\n")
        return 1
    if args.check:
        current = args.output.read_text(encoding="utf-8") if args.output.exists() else ""
        if current != text:
            sys.stdout.write(f"{args.output} is outdated; regenerate it\n")
            return 1
        return 0
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
