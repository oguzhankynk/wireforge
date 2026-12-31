"""Traceability: requirements to model elements, generated code and tests.

`trace()` renders the generated code and test sources of a valid project in memory and reports,
per enum, checksum, type, message, field and interface: the defining file and line of the model
(the ICD row), the C++ or C symbol, the generated file and line that defines it, the high-level
requirements it implements and the generated tests that exercise it. `trace_llrs()` reports the
low-level requirements derived from the model (`wireforge.llr`) with the same columns.

The test side of the link is read from the generated test sources themselves: every `TEST` records
the requirement ids it verifies as the first statement of its body, so the report cannot drift from
the tests. The report is exported as Markdown or CSV (`wireforge trace`).
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import asdict, dataclass, replace
from typing import TYPE_CHECKING

from wireforge import c_tests, cpp_tests, generate, golden, layout, llr, test_cases
from wireforge import vectors as requirement_vectors
from wireforge.c_model import CCodec, CModel
from wireforge.c_names import CNames
from wireforge.cpp import plain_count, source_text, wire_only
from wireforge.model import Struct
from wireforge.nodes import entry_directions

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from wireforge.codec import ChecksumPlugin
    from wireforge.model import Checksum, Enum, Field, Interface, Project

PROFILE_OR_TEST = re.compile(
    r"^#if defined\(WIREFORGE_PROFILE_(?P<opened>\w+)\)$"
    r"|^(?P<closed>#endif // WIREFORGE_PROFILE_\w+)$"
    r"|^TEST\((?P<suite>\w+), (?P<name>\w+)\) \{\n"
    r'(?:\s*::testing::Test::RecordProperty\("requirements", "(?P<ids>[^"]*)"\);)?',
    re.MULTILINE,
)
CSV_COLUMNS = ("element", "kind", "source", "symbol", "generated", "requirements", "llrs", "tests")
# Declaration of the generated C++ that implements a requirement kind; `{o}` is the owner name.
VALIDATE = r"Status validate\(const {o}& value"
LOCATIONS = {
    "VALUES": r"^enum class {o}\b",
    "ALGORITHM": r"^using {o} =",
    "LAYOUT": r"inline void encode\(const {o}& value",
    "SIZE": r"min_wire_size\(wireforge::TypeTag<{o}>",
    "TRUNCATED": r"Status deserialize\(.*\b{o}& value",
    "TRAILING": r"Status deserialize\(.*\b{o}& value",
    "RANGE": VALIDATE,
    "ENUM": VALIDATE,
    "BITS": VALIDATE,
    "COUNT": VALIDATE,
    "FRAME_ENCODE": r"Status encode_frame\(",
    "FRAME_SYNC": r"^class Receiver\b",
    "FRAME_LENGTH": r"^class Receiver\b",
    "FRAME_RESYNC": r"^class Receiver\b",
    "FRAME_MAX": r"^class Receiver\b",
    "FRAME_TRIM": r"Status write_frame\(",
    "DISPATCH": r"^class Handler\b",
    "DISPATCH_UNKNOWN": r"^class Handler\b",
    "RAW": r"^class Handler\b",
}
# A requirement of an interface that a unit does not get code for: it never sends (or receives).
NOT_GENERATED = "not generated for this unit"
# What the generated C leaves out of a requirement it carries out only in part; `LlrRow.generated`
# has these after the locations.
NO_ENCODE_CHECK = "no check on encode"
NO_MAXIMUM_CHECK = "no check of the maximum on encode"
NO_COUNT_FIELD_CHECK = "no check against the count field on encode"
NO_RECEIVE_CHECK = "no check on receive"
PARTIAL = (NO_ENCODE_CHECK, NO_MAXIMUM_CHECK, NO_COUNT_FIELD_CHECK, NO_RECEIVE_CHECK)


@dataclass(frozen=True)
class Place:
    """A definition of generated C that may implement a requirement, and what proves that it does.

    `definition` finds the first line of a function, object, type or macro and `evidence` must be
    in its text, so a function without the check, constant or assignment is never named. In both,
    `<name>` stands for a name of the model in its C spelling (`_CTracer.field_names`); a definition
    with `<message>` is looked up for every message the unit receives. `call` is the call
    that brings a received frame to the definition: without it nothing runs the definition, and it
    is not named.
    """

    file: str  # model.h, model.c, interface.h or interface.c
    definition: str
    evidence: str
    framed: bool | None = None  # only for interfaces with (without) a frame decoder
    call: str = ""

    @property
    def encodes(self) -> bool:
        """Whether the definition is on the sending side."""
        return self.definition in {ENCODE, WRITE_FRAME}


ENCODE = r"^void <owner>_encode\("
DECODE = r"^void <owner>_decode\("
DESERIALIZE = r"^wf_status <owner>_deserialize_with\("
WRITE_FRAME = r"^static wf_status <owner>_write_frame\("
DECODE_HEADER = r"^wf_status <owner>_decode_header\("
CHECK_FRAME = r"^static wf_status <owner>_check_frame\("
LINK_INIT = r"^void <owner>_link_init\("
# The receive path has `_check_frame`, and `_decode_header` through it, only with this call.
CHECKED = r"= <owner>_check_frame\(raw->frame,"
FRAME_FORMAT = r"^static const wf_frame_format <owner>_frame_format\b"
DEFAULT_RAW = r"^wf_status <owner>_<message>_default_raw\("
# With counters per message the work is in `_dispatch_counted`, written before `_dispatch_frame`.
DISPATCH = r"^(static )?wf_status <owner>_dispatch_(counted|frame)\("


NOTHING = r"(?!)"  # a pattern that matches nothing
# Kinds of requirements that make encoding or decoding fail.
CHECKS = frozenset({"RANGE", "ENUM", "BITS", "COUNT", "CONST", "CHECKSUM"})


def _both(encode: str, decode: str) -> tuple[Place, ...]:
    return Place("model.c", ENCODE, encode), Place("model.c", DECODE, decode)


def _checked(check: str) -> tuple[Place, ...]:
    return _both(rf"wf_enc_check_value\({check}", rf"wf_dec_check_value\({check}")


# Where generated C implements a requirement of an enum, a checksum, a struct or its fields.
C_MODEL_PLACES: dict[str, tuple[Place, ...]] = {
    "VALUES": (Place("model.h", r"^typedef \w+ <owner>;", r"^#define <owner>_\w+ "),),
    "ALGORITHM": (Place("model.c", r"^uint64_t <checksum>\(", r"return \w+\(.*data, length\);"),),
    # A type of constant and reserved bits has no member: the struct that holds it has the literals.
    "LAYOUT": _both(r"encoder.*(<layout>|<put>)", r"<layout>.*decoder|decoder, .*<get>"),
    "SIZE": (
        Place("model.h", r"^#define <owner>_MIN_WIRE_SIZE ", r"size_t"),
        Place("model.h", r"^#define <owner>_MAX_WIRE_SIZE ", r"size_t"),
    ),
    "TRUNCATED": (
        Place("model.c", DESERIALIZE, r"wf_decoder_init\(&decoder, payload, size, encoding\);"),
    ),
    "TRAILING": (Place("model.c", DESERIALIZE, r"wf_dec_finish\(&decoder\);"),),
    "DEFAULT": (
        Place(
            "model.c",
            r"^void <owner>_init\(",
            r"^ *value-><field>(_count|\[\w+\])? = |memcpy\(value-><field>,",
        ),
        # Reserved bits have no member; their default is what is written.
        Place("model.c", ENCODE, r"wf_enc_\w+\(.*<reserved>"),
    ),
    "RANGE": _checked(r"\w+, wf_check_(range|min|max)_\w\(.*<value>"),
    "ENUM": _checked(r"\w+, wf_check_true\(\w+_is_valid\(<value>"),
    "BITS": _checked(r"\w+, wf_check_bits_\w\(.*<value>"),
    "COUNT": _both(
        r"wf_check_count(_equals)?\(value-><field>_count,",
        r"wf_dec_resize\(decoder, &value-><field>_count,|wf_dec_text\(decoder, value-><field>,",
    ),
    # Only a text of fixed width is padded and stripped (the last argument of `wf_dec_text`).
    "CHARS": _both(
        r"wf_enc_text\(encoder, value-><field>, value-><field>_count, (?!value->)",
        r"wf_dec_text\(decoder, value-><field>, .*, true\);",
    ),
    "CONST": _both(r"wf_enc_\w+\(.*<const>", r"wf_dec_expect_\w+\(.*<const>"),
    "CHECKSUM": _both(
        r"wf_enc_checksum\(.*\b<checksum>,", r"wf_dec_verify_checksum\(.*\b<checksum>,"
    ),
}
# The check of a count against its limits, not only against the expression that gives it.
COUNT_LIMIT = Place("model.c", ENCODE, r"wf_check_count\(value-><field>_count,")
# The count is what is written in the count field, or is compared with the expression that gives it.
COUNT_SOURCE = Place(
    "model.c",
    ENCODE,
    r"wf_enc_count\(encoder, value-><field>_count,|wf_check_count_equals\(value-><field>_count,",
)
# The same for the header and trailer fields of an interface.
C_FRAME_PART_PLACES: dict[str, tuple[Place, ...]] = {
    "DEFAULT": (Place("interface.c", r"^void <owner>_header_init\(", r"^ *header-><field> = "),),
    # The write functions of the runtime refuse a value that does not fit the bytes of a field.
    "BITS": (Place("interface.c", WRITE_FRAME, r"wf_enc_\w+\(&head, .*\b<written>\b"),),
    "CONST": (
        Place("interface.c", WRITE_FRAME, r"wf_enc_\w+\(&(head|tail), .*<const>"),
        Place(
            "interface.c",
            DECODE_HEADER,
            r"wf_dec_expect_\w+\(&decoder, .*<const>",
            call=CHECKED,
        ),
        Place("interface.c", CHECK_FRAME, r"wf_dec_expect_\w+\(&tail, .*<const>", call=CHECKED),
        # The frame decoder compares the first sync field, and only that one.
        Place("interface.c", FRAME_FORMAT, r"^ *\(uint64_t\)\(<sync>\),$", framed=True),
    ),
    "CHECKSUM": (
        Place("interface.c", WRITE_FRAME, r"wf_enc_\w+\(&tail, .*\b<checksum>\("),
        Place("interface.c", LINK_INIT, r"wf_frame_decoder_init\(.*\b<checksum>, ", framed=True),
        Place(
            "interface.c",
            CHECK_FRAME,
            r"\b<checksum>\(.*WF_CHECKSUM_MISMATCH",
            framed=False,
            call=CHECKED,
        ),
    ),
    # Generated C has no range or enum check of a header field.
    "RANGE": (),
    "ENUM": (),
}
# The same for the framing and dispatch rules of an interface.
C_INTERFACE_PLACES: dict[str, tuple[Place, ...]] = {
    "FRAME_ENCODE": (Place("interface.c", WRITE_FRAME, r"= payload\(message, &buffer\["),),
    "FRAME_SYNC": (
        Place("interface.c", FRAME_FORMAT, r"^ *\(uint64_t\)\(<sync>\),$", framed=True),
    ),
    "FRAME_LENGTH": (
        # Without a frame decoder the receiver skips the length field, so nothing takes the length
        # of a frame from it.
        Place(
            "interface.c",
            WRITE_FRAME,
            r"wf_enc_count\(&head, |total == \w+_MAX_FRAME_SIZE",
            framed=True,
        ),
        Place("interface.c", FRAME_FORMAT, r"WF_LENGTH_|WF_FRAMING_FIXED", framed=True),
    ),
    "FRAME_RESYNC": (Place("interface.c", FRAME_FORMAT, r"^ *(true|false)$", framed=True),),
    "FRAME_MAX": (
        Place("interface.h", r"^#define <owner>_MAX_FRAME_SIZE ", r"size_t"),
        Place("interface.c", WRITE_FRAME, r"total [<=]= \w+_MAX_FRAME_SIZE, WF_INVALID_LENGTH"),
        Place("interface.c", FRAME_FORMAT, r"_MAX_FRAME_SIZE,", framed=True),
        Place("interface.c", LINK_INIT, r"_MAX_FRAME_SIZE,", framed=False),
    ),
    "FRAME_TRIM": (
        Place("interface.c", WRITE_FRAME, r"wf_trimmed_size\("),
        Place("interface.c", DEFAULT_RAW, r"wf_zero_extend\("),
    ),
    "DISPATCH": (Place("interface.c", DISPATCH, r"return <owner>_receive_\w+\("),),
    "DISPATCH_UNKNOWN": (Place("interface.c", DISPATCH, r"return WF_UNKNOWN_MESSAGE_ID;"),),
    "RAW": (
        Place(
            "interface.c",
            r"^static wf_status <owner>_receive_<message>\(",
            r"handler->on_<message>_raw\(",
        ),
        Place("interface.c", DEFAULT_RAW, r"handler->on_<message>_received\("),
    ),
}
# Requirements only a unit that sends (or receives) a message of the interface has code for.
C_NEEDS = {"FRAME_ENCODE": "send", "DISPATCH": "receive", "RAW": "receive"}


@dataclass(frozen=True)
class TraceRow:
    """One model element and where it went."""

    element: str
    kind: str
    source: str
    symbol: str
    generated: str
    requirements: tuple[str, ...]
    llrs: tuple[str, ...]
    tests: tuple[str, ...]


@dataclass(frozen=True)
class LlrRow:
    """One low-level requirement and where it went."""

    id: str
    kind: str
    element: str
    text: str
    parents: tuple[str, ...]
    derived: bool
    generated: str
    tests: tuple[str, ...]
    runtime_verified: bool
    realized_by: tuple[str, ...] = ()

    @property
    def places(self) -> tuple[str, ...]:
        """Return every `file:line` of `generated`."""
        words = self.generated.split(", ") if self.generated else []
        return tuple(word for word in words if word not in {NOT_GENERATED, *PARTIAL})

    @property
    def missing(self) -> tuple[str, ...]:
        """Return what the code leaves out of a requirement it carries out in part (`PARTIAL`)."""
        return tuple(word for word in self.generated.split(", ") if word in PARTIAL)


@dataclass(frozen=True)
class ParsedTest:
    """A `TEST` of the generated sources: its requirement ids and the profile block it sits in."""

    suite: str
    name: str
    ids: tuple[str, ...]
    profile: str | None
    file: str

    @property
    def id(self) -> str:
        """Return `Suite.Name`."""
        return f"{self.suite}.{self.name}"


@dataclass(frozen=True)
class Report:
    """Both views of the trace."""

    rows: list[TraceRow]
    llrs: list[LlrRow]


class _Locator:
    """Finds definitions in the generated files."""

    def __init__(self, files: dict[str, str]) -> None:
        self.lines = {name: text.splitlines() for name, text in files.items()}

    def find(self, file: str, pattern: re.Pattern[str], start: int = 0) -> int | None:
        for index, line in enumerate(self.lines.get(file, [])[start:], start=start):
            if pattern.search(line):
                return index + 1
        return None

    def body(self, file: str, line: int) -> str:
        """Return the text of the C definition that starts at a line, without a signature."""
        lines = self.lines[file]
        end = line - 1
        if lines[end].startswith("#define "):
            return lines[end]
        while end < len(lines) - 1 and lines[end] and not lines[end].startswith("}"):
            end += 1
        text = "\n".join(lines[line - 1 : end + 1])
        signature, brace, statements = text.partition("\n{\n")
        return statements if brace else signature


class _Tracer:
    def __init__(
        self,
        project: Project,
        files: dict[str, str],
        tests: list[tuple[str, str, tuple[str, ...]]],
        llrs: list[llr.Llr],
    ) -> None:
        self.project = project
        self.locator = _Locator(files)
        self.model = f"{project.name}/model.hpp"
        self.namespace = project.namespace or project.name
        self.llrs = llrs
        self.by_id: dict[str, list[str]] = {}
        for suite, name, ids in tests:
            for ident in ids:
                self.by_id.setdefault(ident, []).append(f"{suite}.{name}")
        self.lines: dict[str, str] = {}  # model pointer -> generated file and line

    def where(self, file: str, line: int | None) -> str:
        return f"{file}:{line}" if line is not None else ""

    def tests_of(self, llrs: list[llr.Llr]) -> tuple[str, ...]:
        found = {
            test
            for item in llrs
            for test in self.by_id.get(llr.display_id(item.key, self.project.llr_ids), ())
        }
        return tuple(sorted(found))

    def of_element(self, element: str, *, below: str | None = None) -> list[llr.Llr]:
        """Return the requirements of one element, plus those of the elements below it."""
        return [
            item
            for item in self.llrs
            if item.element == element or (below is not None and item.element.startswith(below))
        ]

    def link(self, row: TraceRow, below: str | None = None) -> TraceRow:
        """Fill the requirement and test columns of a row from the LLRs at (and below) it."""
        found = self.of_element(row.element, below=below)
        own = [item for item in found if row.kind == "interface" or item.element == row.element]
        return replace(
            row,
            llrs=tuple(llr.display_id(item.key, self.project.llr_ids) for item in own),
            tests=self.tests_of(found),
        )

    # --- where the code of an element is: symbol, file and line ---------------------------------

    def struct_code(self, item: Struct) -> tuple[str, int | None]:
        line = self.locator.find(self.model, re.compile(rf"^struct {item.name} \{{"))
        return f"{self.namespace}::{item.name}", line

    def member_code(self, item: Struct, field: Field, start: int | None) -> tuple[str, int | None]:
        pattern = re.compile(rf"\b{field.name}\b.*///<")
        line = self.locator.find(self.model, pattern, (start or 1) - 1) if start else None
        return f"{self.namespace}::{item.name}::{field.name}", line

    def wire_only_code(self, item: Struct) -> tuple[str, str, int | None]:
        line = self.locator.find(self.model, re.compile(rf"encode\(const {item.name}& value"))
        return f"{self.namespace}::encode({item.name}) (wire only)", self.model, line

    def enum_code(self, item: Enum) -> tuple[str, int | None]:
        line = self.locator.find(self.model, re.compile(rf"^enum class {item.name}\b"))
        return f"{self.namespace}::{item.name}", line

    def checksum_code(self, item: Checksum) -> tuple[str, int | None]:
        line = self.locator.find(self.model, re.compile(rf"^using {item.name} ="))
        return f"{self.namespace}::checksums::{item.name}", line

    def interface_code(self, item: Interface) -> tuple[str, str, int | None]:
        file = f"{self.project.name}/interfaces/{item.name}.hpp"
        line = self.locator.find(file, re.compile(rf"^namespace .*::{item.name} \{{"))
        return f"{self.namespace}::{item.name}", file, line

    def llr_code(self, item: llr.Llr, owner: str) -> tuple[str, int | None]:
        """Return the file of a requirement's owner and the line implementing it, if known."""
        if item.element.startswith("/interfaces/"):
            file = f"{self.project.name}/interfaces/{owner}.hpp"
        else:
            file = self.model
        pattern = LOCATIONS.get(item.kind)
        if pattern is None:
            return file, None
        return file, self.locator.find(file, re.compile(pattern.replace("{o}", re.escape(owner))))

    # --- rows -----------------------------------------------------------------------------------

    def struct(self, item: Struct, section: str) -> Iterator[TraceRow]:
        kind = "message" if item.message is not None else "type"
        symbol, start = self.struct_code(item)
        element = f"/{section}/{item.name}"
        self.lines[element] = self.where(self.model, start)
        row = TraceRow(
            element,
            kind,
            source_text(self.project, item.source),
            symbol,
            self.where(self.model, start),
            tuple(sorted(item.reqs)),
            (),
            (),
        )
        yield self.link(row, below=f"{element}/fields/")
        hidden = wire_only(item)
        for index, field in enumerate(item.fields):
            yield self.field(item, field, index, start, hidden)

    def field(
        self, item: Struct, field: Field, index: int, start: int | None, hidden: set[str]
    ) -> TraceRow:
        section = "messages" if item.message is not None else "types"
        file = self.model
        if field.name in hidden:
            symbol, file, line = self.wire_only_code(item)
        else:
            symbol, line = self.member_code(item, field, start)
        element = f"/{section}/{item.name}/fields/{index}"
        self.lines[element] = self.where(file, line)
        row = TraceRow(
            element,
            "field",
            source_text(self.project, field.source),
            symbol,
            self.where(file, line),
            tuple(sorted(field.reqs)),
            (),
            (),
        )
        return self.link(row)

    def rows(self) -> Iterator[TraceRow]:
        for enum in self.project.enums.values():
            symbol, line = self.enum_code(enum)
            row = TraceRow(
                f"/enums/{enum.name}",
                "enum",
                source_text(self.project, enum.source),
                symbol,
                self.where(self.model, line),
                tuple(sorted(enum.reqs)),
                (),
                (),
            )
            yield self.link(row)
        for checksum in self.project.checksums.values():
            symbol, line = self.checksum_code(checksum)
            row = TraceRow(
                f"/checksums/{checksum.name}",
                "checksum",
                source_text(self.project, checksum.source),
                symbol,
                self.where(self.model, line),
                tuple(sorted(checksum.reqs)),
                (),
                (),
            )
            yield self.link(row)
        for item in self.project.types.values():
            yield from self.struct(item, "types")
        for item in self.project.messages.values():
            yield from self.struct(item, "messages")
        for interface in self.project.interfaces.values():
            symbol, file, line = self.interface_code(interface)
            element = f"/interfaces/{interface.name}"
            self.lines[element] = self.where(file, line)
            row = TraceRow(
                element,
                "interface",
                source_text(self.project, interface.source),
                symbol,
                self.where(file, line),
                tuple(sorted(interface.reqs)),
                (),
                (),
            )
            yield self.link(row, below=f"{element}/")

    # --- low-level requirements -----------------------------------------------------------------

    def location(self, item: llr.Llr) -> str:
        """Return the generated file and line implementing a requirement ('' when unknown)."""
        owner = item.key.split(".", 1)[0]
        file, line = self.llr_code(item, owner)
        return (
            self.where(file, line)
            # a member of a field, or the element that holds the requirement
            or self.lines.get(item.element, "")
            or self.lines.get("/".join(item.element.split("/")[:3]), "")
        )

    def llr_rows(self) -> Iterator[LlrRow]:
        for item in self.llrs:
            ident = llr.display_id(item.key, self.project.llr_ids)
            yield LlrRow(
                ident,
                item.kind,
                item.element,
                item.text,
                item.parents,
                item.derived,
                self.location(item),
                self.tests_of([item]),
                item.runtime_verified,
                item.realized_by,
            )


def _fill(pattern: str, names: dict[str, str]) -> str:
    """Put the names into the pattern of a `Place`; a missing name is an error."""
    return re.sub(r"<(\w+)>", lambda match: names[match[1]], pattern)


class _CTracer(_Tracer):
    """The trace of the generated C code (`model.h`, `model.c`, `interfaces/<name>.h` and `.c`)."""

    def __init__(
        self,
        project: Project,
        files: dict[str, str],
        tests: list[tuple[str, str, tuple[str, ...]]],
        llrs: list[llr.Llr],
    ) -> None:
        super().__init__(project, files, tests, llrs)
        self.model = f"{project.name}/model.h"
        self.names = CNames(project)
        self.codec = CCodec(CModel(project, generate.Banner(project.name, None, "")))

    def struct_code(self, item: Struct) -> tuple[str, int | None]:
        name = self.names.tname(item.name)
        return name, self.locator.find(self.model, re.compile(rf"^typedef struct {name} \{{"))

    def member_code(self, item: Struct, field: Field, start: int | None) -> tuple[str, int | None]:
        pattern = re.compile(rf"^ +\w+ {field.name}[;\[]")
        line = self.locator.find(self.model, pattern, start) if start else None
        return f"{self.names.tname(item.name)}.{field.name}", line

    def wire_only_code(self, item: Struct) -> tuple[str, str, int | None]:
        # A type that is only part of a bit group is encoded by the structs that hold it.
        for owner, _ in self.coders(item):
            function = self.names.function(owner.name, "encode")
            file = f"{self.project.name}/model.c"
            line = self.locator.find(file, re.compile(rf"^void {function}\("))
            if line is not None:
                return f"{function} (wire only)", file, line
        name, line = self.struct_code(item)
        return f"{name} (wire only)", self.model, line

    def enum_code(self, item: Enum) -> tuple[str, int | None]:
        name = self.names.tname(item.name)
        return name, self.locator.find(self.model, re.compile(rf"^typedef \w+ {name};"))

    def checksum_code(self, item: Checksum) -> tuple[str, int | None]:
        name = self.names.checksum_function(item.name)
        return name, self.locator.find(self.model, re.compile(rf"^uint64_t {name}\("))

    def interface_code(self, item: Interface) -> tuple[str, str, int | None]:
        file = f"{self.project.name}/interfaces/{item.name}.h"
        name = f"{self.names.tname(item.name)}_link"
        return name, file, self.locator.find(file, re.compile(rf"^typedef struct {name} \{{"))

    def coders(self, item: Struct) -> list[tuple[Struct, str]]:
        """Return the structs whose functions encode the fields of `item`, with the C path to them.

        They are the struct itself and those that hold it inside a bit group.
        """
        holders = [
            (owner, f"{field.name}.")
            for owner in (*self.project.types.values(), *self.project.messages.values())
            for field in owner.fields
            if field.type == item.name and self.codec.model.group_bits(field) is not None
        ]
        return [(item, ""), *holders]

    def location(self, item: llr.Llr) -> str:
        """Name every definition that implements a requirement, `NOT_GENERATED` or '' (none)."""
        _, section, owner, *rest = item.element.split("/")
        if section == "interfaces":
            found = self.interface_places(item, self.project.interfaces[owner], rest)
        elif section in {"types", "messages"}:
            found = self.struct_places(item, owner, rest)
        else:
            names = {
                "owner": re.escape(self.names.tname(owner)),
                "checksum": re.escape(self.names.checksum_function(owner)),
            }
            found = [line for _, line in self.implementing(C_MODEL_PLACES[item.kind], names)]
        return found if isinstance(found, str) else ", ".join(dict.fromkeys(found))

    def implementing(
        self,
        places: tuple[Place, ...],
        names: dict[str, str],
        messages: tuple[str, ...] = (),
        interface: Interface | None = None,
    ) -> list[tuple[Place, str]]:
        """Return the places that exist and whose text has the evidence, with their `file:line`."""
        found: list[tuple[Place, str]] = []
        framed = interface is not None and interface.framing.kind != "none"
        for place in places:
            if place.framed is not None and place.framed != framed:
                continue
            file = place.file
            if interface is not None:
                file = file.replace("interface.", f"interfaces/{interface.name}.")
            file = f"{self.project.name}/{file}"
            call = re.compile(_fill(place.call, names))
            if place.call and self.locator.find(file, call) is None:
                continue
            for message in messages if "<message>" in place.definition else ("",):
                filled = {**names, "message": re.escape(message)}
                line = self.locator.find(file, re.compile(_fill(place.definition, filled)))
                if line is None:
                    continue
                evidence = re.compile(_fill(place.evidence, filled), re.MULTILINE)
                if evidence.search(self.locator.body(file, line)):
                    found.append((place, self.where(file, line)))
        return found

    def struct_places(self, item: llr.Llr, owner: str, rest: list[str]) -> list[str]:
        struct = {**self.project.types, **self.project.messages}[owner]
        field = struct.fields[int(rest[1])] if rest else None
        places = C_MODEL_PLACES[item.kind]
        if item.kind in {"RANGE", "ENUM", "BITS"}:
            # `Encoding shall fail`, `Decoding shall fail` or both: the checks of a message can be
            # off in one direction, and then the generated check does nothing there.
            who = item.text.partition(" shall ")[0].lower()
            wanted = [
                code for way, code in (("encoding", ENCODE), ("decoding", DECODE)) if way in who
            ]
            places = tuple(place for place in places if place.definition in wanted)
        found: list[tuple[Place, str]] = []
        unlimited = unequal = False
        for coder, path in self.coders(struct):
            put, get = self.literal_bits(struct) if path else (NOTHING, NOTHING)
            names = {
                "owner": re.escape(self.names.tname(coder.name)),
                "layout": re.escape(f"value->{path}") if path else "",
                "put": put,
                "get": get,
            }
            if field is not None:
                names |= self.field_names(struct, field, path)
            here = self.implementing(places, names)
            if item.kind == "COUNT" and any(place.encodes for place, _ in here):
                # Equal to an expression of the model is not yet within the array.
                unlimited |= not self.implementing((COUNT_LIMIT,), names)
                # Within the limits is not yet equal to the count field: another array gives its
                # value, or it is a member of its own.
                counted = field is not None and plain_count(field) is not None
                unequal |= counted and not self.implementing((COUNT_SOURCE,), names)
            found += here
        if not found and field is not None and item.kind == "RANGE" and self.fits_type(field):
            # The member cannot hold a value outside the range, so nothing is checked.
            _, start = self.struct_code(struct)
            _, line = self.member_code(struct, field, start)
            return [self.where(self.model, line)] if line is not None else []
        where = [line for _, line in found]
        if found and item.kind in CHECKS:
            absent = {place.encodes for place in places} - {place.encodes for place, _ in found}
            where += [NO_ENCODE_CHECK] if True in absent else []
            where += [NO_MAXIMUM_CHECK] if unlimited else []
            where += [NO_COUNT_FIELD_CHECK] if unequal else []
            where += [NO_RECEIVE_CHECK] if False in absent else []
        return where

    def literal_bits(self, struct: Struct) -> tuple[str, str]:
        """Return how the holder of a type without members writes and reads its bits."""
        if any(field.const is None and not field.reserved for field in struct.fields):
            return NOTHING, NOTHING
        put, get = [], []
        for field in struct.fields:
            literal = rf"int64_t\)\({re.escape(self.codec.const_literal(field))}\), {field.bits}U"
            put.append(literal)
            get.append(literal if field.const is not None else rf"&group, {field.bits}U\);")
        return f"({'|'.join(put)})", f"({'|'.join(get)})"

    def fits_type(self, field: Field) -> bool:
        """Whether the range of a field is no tighter than its integer type."""
        limits = self.names.type_limits(field)
        return (
            limits is not None
            and (field.min is None or (isinstance(field.min, int) and field.min <= limits[0]))
            and (field.max is None or (isinstance(field.max, int) and field.max >= limits[1]))
        )

    def field_names(self, struct: Struct, field: Field, path: str = "") -> dict[str, str]:
        """Return the C spelling of a field, of the values checked for it and of its constant."""
        values = [rf"value->{re.escape(path + field.name)}(\[index\])?"]
        for array in struct.fields:
            if plain_count(array) == field.name:  # the count on the wire, checked as a number
                values += [rf"value->{re.escape(array.name)}_count", f"count_{field.name}"]
        literal = NOTHING
        if field.const is not None or field.reserved:
            literal = rf"(?<![\w.-]){re.escape(self.codec.const_literal(field))}(?![\w.])"
        names = {
            "field": re.escape(path + field.name),
            "reserved": literal,
            "value": rf"({'|'.join(values)})(?![\w.\[])",
        }
        if field.const is not None:
            names["const"] = literal
        if field.checksum is not None:
            names["checksum"] = re.escape(self.names.checksum_function(field.checksum.use))
        return names

    def interface_places(
        self, item: llr.Llr, interface: Interface, rest: list[str]
    ) -> list[str] | str:
        names = {"owner": re.escape(self.names.tname(interface.name))}
        if rest:
            fields = interface.trailer if rest[0] == "trailer" else interface.header or ()
            field = fields[int(rest[2])]
            names |= self.field_names_of_part(field)
            sync = next((member for member in fields if member.role == "sync"), None)
            names["sync"] = names["const"] if field is sync else NOTHING
            found = self.implementing(C_FRAME_PART_PLACES[item.kind], names, (), interface)
            where = [line for _, line in found]
            if item.kind in {"CONST", "CHECKSUM"} and all(place.encodes for place, _ in found):
                where += [NO_RECEIVE_CHECK] if found else []
            return where
        ways = entry_directions(self.project, interface)
        needed = C_NEEDS.get(item.kind)
        if needed is not None and not {needed, "both"} & set(ways.values()):
            return NOT_GENERATED
        received = tuple(name for name, way in ways.items() if way != "send")
        for field in interface.header or ():
            if field.role == "sync" and field.const is not None:
                names["sync"] = re.escape(self.codec.const_literal(field))
        found = self.implementing(C_INTERFACE_PLACES[item.kind], names, received, interface)
        return [line for _, line in found]

    def field_names_of_part(self, field: Field) -> dict[str, str]:
        """Return the names of a header or trailer field (no array, no bit group)."""
        names = self.field_names(Struct("", (field,), field.source), field)
        written = "message_id" if field.role == "message_id" else rf"header->{field.name}"
        return names | {"written": written}

    def llr_rows(self) -> Iterator[LlrRow]:
        # The requirements and tests of the runtime library are those of its C++ headers, so no
        # requirement of the C code is realized or verified there.
        for row in super().llr_rows():
            yield replace(row, runtime_verified=False, realized_by=())


def c_locations(project: Project, files: dict[str, str], llrs: list[llr.Llr]) -> dict[str, str]:
    """Return where generated C (`files`) implements each requirement: key -> `LlrRow.generated`."""
    tracer = _CTracer(project, files, [], llrs)
    return {item.key: tracer.location(item) for item in llrs}


def render_test_sources(
    project: Project, plugins: dict[str, ChecksumPlugin] | None = None, language: str = "cpp"
) -> dict[str, str]:
    """Render the GoogleTest sources of a valid project: file name -> content."""
    profiles = test_cases.cases(project, plugins)
    golden_vectors = golden.vectors(project, plugins)
    sizes = layout.analyze(project)
    if language == "c":
        return {
            "golden_test.cpp": c_tests.golden_test_source(project, golden_vectors),
            "message_test.cpp": c_tests.message_test_source(project, profiles, sizes, plugins),
            "interface_test.cpp": c_tests.interface_test_source(project, profiles, sizes),
        }
    files = {
        "golden_test.cpp": cpp_tests.golden_test_source(project, golden_vectors),
        "message_test.cpp": cpp_tests.message_test_source(project, profiles, sizes),
        "interface_test.cpp": cpp_tests.interface_test_source(project, profiles, sizes),
    }
    if project.vectors:
        runs = requirement_vectors.run(project, plugins)
        files["hlr_vector_test.cpp"] = cpp_tests.hlr_vector_test_source(project, runs)
    return files


def parse_tests(sources: dict[str, str]) -> list[ParsedTest]:
    """Read every `TEST` of the generated sources with its requirements and profile block."""
    found: list[ParsedTest] = []
    for file, text in sources.items():
        profile: str | None = None
        for match in PROFILE_OR_TEST.finditer(text):
            if match["opened"]:
                profile = match["opened"]
            elif match["closed"]:
                profile = None
            else:
                ids = tuple(match["ids"].split(",")) if match["ids"] else ()
                found.append(ParsedTest(match["suite"], match["name"], ids, profile, file))
    return found


def report(
    project: Project,
    content_hash: str,
    plugins: dict[str, ChecksumPlugin] | None = None,
    language: str = "cpp",
) -> Report:
    """Trace rows and low-level requirement rows of a valid project, for its C++ or C code."""
    files = generate.render(project, content_hash, language)
    parsed = parse_tests(render_test_sources(project, plugins, language))
    tests = sorted({(item.suite, item.name, item.ids) for item in parsed})
    tracer = (_CTracer if language == "c" else _Tracer)(project, files, tests, llr.derive(project))
    return Report(list(tracer.rows()), list(tracer.llr_rows()))


def trace(
    project: Project,
    content_hash: str,
    plugins: dict[str, ChecksumPlugin] | None = None,
) -> list[TraceRow]:
    """Trace rows of a valid project."""
    return report(project, content_hash, plugins).rows


def trace_llrs(
    project: Project,
    content_hash: str,
    plugins: dict[str, ChecksumPlugin] | None = None,
) -> list[LlrRow]:
    """Low-level requirement rows of a valid project."""
    return report(project, content_hash, plugins).llrs


def to_csv(rows: list[TraceRow]) -> str:
    """One CSV row per traced element (requirements, LLRs and tests separated by spaces)."""
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=CSV_COLUMNS, lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow(
            {
                **asdict(row),
                "requirements": " ".join(row.requirements),
                "llrs": " ".join(row.llrs),
                "tests": " ".join(row.tests),
            }
        )
    return out.getvalue()


def in_part(llrs: Iterable[LlrRow]) -> list[str]:
    """Return the requirements the code carries out only in part, each with what is missing."""
    return [f"{item.id} ({', '.join(item.missing)})" for item in llrs if item.missing]


def _names(items: list[str]) -> str:
    return ", ".join(items) or "none"


def to_markdown(
    rows: list[TraceRow],
    project: Project,
    content_hash: str,
    llrs: list[LlrRow],
    language: str = "cpp",
) -> str:
    """Trace report: element, source, symbol, generated location, requirements and test count."""
    spelling = "C" if language == "c" else "C++"
    lines = [
        f"# Trace report {project.name} {project.version or ''}".rstrip(),
        "",
        f"Model hash `{content_hash}` (also in the banner of every generated file).",
        "",
        f"| Element | Kind | Source | {spelling} symbol | Generated | Requirements | Tests |",
        "|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        tests = str(len(row.tests)) if row.tests else "-"
        reqs = ", ".join(row.requirements) or "-"
        cells = (
            f"`{row.element}`",
            row.kind,
            row.source,
            f"`{row.symbol}`",
            row.generated,
            reqs,
            tests,
        )
        lines.append("| " + " | ".join(cells) + " |")
    untested = [
        row.element for row in rows if row.kind in {"message", "interface"} and not row.tests
    ]
    lines += ["", f"Messages and interfaces without tests: {', '.join(untested) or 'none'}."]
    empty = "-" if language == "c" else ""
    lines += ["", "## Low-level requirements", ""]
    lines += ["| ID | Kind | Parents | Generated | Tests |", "|---|---|---|---|---|"]
    for item in llrs:
        parents = ", ".join(item.parents) or "derived"
        tests = str(len(item.tests)) if item.tests else "-"
        lines.append(
            f"| `{item.id}` | {item.kind} | {parents} | {item.generated or empty} | {tests} |"
        )
    absent = [item.id for item in llrs if item.generated == NOT_GENERATED]
    untested_llrs = [
        item.id
        for item in llrs
        if not item.tests and not item.runtime_verified and item.id not in absent
    ]
    runtime = [item.id for item in llrs if item.runtime_verified]
    lines += ["", f"LLRs without tests: {_names(untested_llrs)}."]
    lines += [f"LLRs verified by the runtime tests: {_names(runtime)}."]
    if language == "c":
        nowhere = [item.id for item in llrs if not item.generated]
        lines += [f"LLRs the unit has no code for, as it only sends or receives: {_names(absent)}."]
        lines += [f"LLRs without code that implements them: {_names(nowhere)}."]
        lines += [f"LLRs carried out only in part: {_names(in_part(llrs))}."]
    if project.requirements:
        used = {parent for row in rows for parent in row.requirements}
        used |= {parent for item in llrs for parent in item.parents}
        unused = [name for name in project.requirements if name not in used]
        derived = [item.id for item in llrs if item.derived]
        lines += [f"Requirements without model elements: {_names(unused)}."]
        lines += [f"Derived LLRs (no requirement behind them): {_names(derived)}."]
    return "\n".join(lines) + "\n"
