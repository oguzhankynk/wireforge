"""Every requirement of generated C is traced to the functions that carry it out, only to those."""

from __future__ import annotations

import dataclasses
import re
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from wireforge import generate, lifecycle_c, llr, nodes, service, trace
from wireforge.c_names import prefix_of
from wireforge.loader import load_project

if TYPE_CHECKING:
    from wireforge.model import Project

ROOT = Path(__file__).resolve().parents[2]
MODELS = sorted(
    path.parent
    for folder in ("examples", "protocols", "tests/models")
    for path in (ROOT / folder).glob("*/project.yaml")
    if path.parent.name != "04_user_type"  # generated C refuses user types
)
UNITS = [
    (path, node)
    for path in MODELS
    for node in (["B", "C", "D", "E"] if path.name == "08_system" else [None])
]
# The definitions that implement a requirement, without the prefix of the project. Every kind and
# every place of the tables in trace.py is here; `test_every_place_is_expected_somewhere` checks it.
EXPECTED: dict[tuple[str, str | None], dict[str, list[str]]] = {
    ("02_multi_interface_avionics", None): {
        "NavMode.VALUES": ["NavMode"],
        "crc16ccitt.ALGORITHM": ["checksum_crc16ccitt"],
        "vendorSum.ALGORITHM": ["checksum_vendorSum"],
        "NavSolution.LAYOUT": ["NavSolution_encode", "NavSolution_decode"],
        "NavFlags.LAYOUT": ["NavSolution_encode", "NavSolution_decode"],
        "NavFlags.mode.ENUM": ["NavSolution_encode", "NavSolution_decode"],
        "NavFlags.mode.DEFAULT": ["NavFlags_init"],
        "NavSolution.SIZE": ["NavSolution_MIN_WIRE_SIZE", "NavSolution_MAX_WIRE_SIZE"],
        "NavSolution.TRUNCATED": ["NavSolution_deserialize_with"],
        "NavSolution.TRAILING": ["NavSolution_deserialize_with"],
        "NavSolution.lat.DEFAULT": ["NavSolution_init"],
        "NavSolution.lat.RANGE": ["NavSolution_encode", "NavSolution_decode"],
        "NavSolution.trackCount.RANGE": ["NavSolution_encode", "NavSolution_decode"],
        "NavSolution.tracks.COUNT": ["NavSolution_encode", "NavSolution_decode"],
        "NodeBStatus.diag.COUNT": ["NodeBStatus_decode", trace.NO_ENCODE_CHECK],
        "Command.sum.CHECKSUM": ["Command_encode", "Command_decode"],
        "our_to_nodeA.header.sync.CONST": [
            "our_to_nodeA_write_frame",
            "our_to_nodeA_decode_header",
            "our_to_nodeA_frame_format",
        ],
        "our_to_nodeA.trailer.crc.CHECKSUM": ["our_to_nodeA_write_frame", "our_to_nodeA_link_init"],
        "our_to_nodeA.FRAME_ENCODE": ["our_to_nodeA_write_frame"],
        "our_to_nodeA.FRAME_SYNC": ["our_to_nodeA_frame_format"],
        "our_to_nodeA.FRAME_LENGTH": ["our_to_nodeA_write_frame", "our_to_nodeA_frame_format"],
        "our_to_nodeA.FRAME_RESYNC": ["our_to_nodeA_frame_format"],
        "our_to_nodeA.FRAME_MAX": [
            "our_to_nodeA_MAX_FRAME_SIZE",
            "our_to_nodeA_write_frame",
            "our_to_nodeA_frame_format",
        ],
        "our_to_nodeA.DISPATCH": ["our_to_nodeA_dispatch_frame"],
        "our_to_nodeA.DISPATCH_UNKNOWN": ["our_to_nodeA_dispatch_frame"],
        "nodeB_to_our.FRAME_MAX": ["nodeB_to_our_MAX_FRAME_SIZE", "nodeB_to_our_link_init"],
        "nodeB_to_our.RAW": [
            "nodeB_to_our_receive_NodeBStatus",
            "nodeB_to_our_NodeBStatus_default_raw",
        ],
    },
    ("03_edge_cases", None): {
        "Everything.magic.CONST": ["Everything_encode", "Everything_decode"],
        # `range_check: { decode: false }`: only encoding has to fail.
        "Inner.value.RANGE": ["Inner_encode"],
        "Packed.level.ENUM": ["Everything_encode"],
        "Everything.big.RANGE": ["Everything.big"],  # a u64 holds nothing outside the range
        "Everything.name.CHARS": [],
        "Inner.value.DEFAULT": [],
    },
    ("07_can_dbc", None): {
        "BrakeStatus.AbsActive.BITS": ["BrakeStatus_encode", "BrakeStatus_decode"],
    },
    ("08_system", "B"): {
        # Only Command and VersionQuery are received; with message counters.
        "a_b.DISPATCH": ["a_b_dispatch_counted"],
        "a_b.DISPATCH_UNKNOWN": ["a_b_dispatch_counted"],
        "a_b.RAW": [
            "a_b_receive_Command",
            "a_b_receive_VersionQuery",
            "a_b_Command_default_raw",
            "a_b_VersionQuery_default_raw",
        ],
    },
    ("08_system", "C"): {
        "Note.text.CHARS": ["Note_encode", "Note_decode"],
        "Note.text.COUNT": ["Note_decode", trace.NO_ENCODE_CHECK],
        "Note.text.DEFAULT": ["Note_init"],
        "a_c.FRAME_MAX": ["a_c_MAX_FRAME_SIZE", "a_c_link_init"],
        "a_c.DISPATCH": ["a_c_dispatch_frame"],
    },
    ("j1939", None): {
        "Ccvs.reserved_0.DEFAULT": ["Ccvs_encode"],
        "can.header.control.DEFAULT": ["can_header_init"],
    },
    ("mavlink2", None): {
        "link.header.componentId.BITS": ["link_write_frame"],
        "link.header.messageId.BITS": ["link_write_frame"],
        "link.FRAME_TRIM": [
            "link_write_frame",
            "link_Heartbeat_default_raw",
            "link_GpsRawInt_default_raw",
            "link_Attitude_default_raw",
            "link_GlobalPositionInt_default_raw",
            "link_CommandLong_default_raw",
            "link_CommandAck_default_raw",
        ],
    },
    ("modbus_rtu", None): {
        "ReadHoldingRegistersResponse.registers.COUNT": [
            "ReadHoldingRegistersResponse_encode",
            "ReadHoldingRegistersResponse_decode",
            trace.NO_MAXIMUM_CHECK,
        ],
        "to_client.trailer.crc.CHECKSUM": ["to_client_write_frame", "to_client_check_frame"],
        "to_client.header.address.RANGE": [],
    },
    ("framed_tail", None): {
        "out.header.kind.ENUM": [],
        "out.trailer.mark.CONST": ["out_write_frame", "out_check_frame"],
        "out.trailer.crc.CHECKSUM": ["out_write_frame", "out_check_frame"],
        # Without a frame decoder the receiver skips the length and looks for no sync value.
        "out.FRAME_LENGTH": [],
        "plain.FRAME_LENGTH": [],
        "plain.FRAME_SYNC": [],
        "plain.header.start.CONST": ["plain_write_frame", "plain_decode_header"],
        "plain.trailer.mark.CONST": ["plain_write_frame", trace.NO_RECEIVE_CHECK],
        "framed.header.first.CONST": ["framed_write_frame", "framed_frame_format"],
        "framed.header.second.CONST": ["framed_write_frame", trace.NO_RECEIVE_CHECK],
        "framed.trailer.mark.CONST": ["framed_write_frame", trace.NO_RECEIVE_CHECK],
        "framed.trailer.crc.CHECKSUM": ["framed_write_frame", "framed_link_init"],
        # A type without members: the message that holds it writes and reads its bits.
        "Fixed.LAYOUT": ["Shapes_encode", "Shapes_decode"],
        "Spare.LAYOUT": ["Shapes_encode", "Shapes_decode"],
        "Shapes.rest.COUNT": ["Shapes_decode", trace.NO_ENCODE_CHECK],
    },
    ("shared_count", None): {
        "M.a.COUNT": ["M_encode", "M_decode"],  # its count is written as `n`
        "M.b.COUNT": ["M_encode", "M_decode", trace.NO_COUNT_FIELD_CHECK],
        "M.c.COUNT": ["M_decode", trace.NO_ENCODE_CHECK],
        # `k` is also used in an expression, so it is a member that `d` can differ from.
        "M.d.COUNT": ["M_encode", "M_decode", trace.NO_COUNT_FIELD_CHECK],
        "M.e.COUNT": ["M_encode", "M_decode"],
        "M.rest.COUNT": ["M_encode", "M_decode"],
    },
    ("one_way", "S"): {
        # `_check_frame` is generated, but a unit that only sends never calls it.
        "way.header.ver.CONST": ["way_write_frame", trace.NO_RECEIVE_CHECK],
        "way.trailer.crc.CHECKSUM": ["way_write_frame", trace.NO_RECEIVE_CHECK],
        "way.trailer.mark.CONST": ["way_write_frame", trace.NO_RECEIVE_CHECK],
    },
    ("one_way", "R"): {
        "way.header.ver.CONST": ["way_decode_header"],
        "way.trailer.crc.CHECKSUM": ["way_check_frame"],
        "way.trailer.mark.CONST": ["way_check_frame"],
    },
}
# No code of the generated C carries these out; the trace must show the gap, not hide it.
TABLES = (trace.C_MODEL_PLACES, trace.C_FRAME_PART_PLACES, trace.C_INTERFACE_PLACES)
GAPS = {
    ("03_edge_cases", "Everything.name.CHARS"),  # a text with a count is not padded
    ("03_edge_cases", "Inner.value.DEFAULT"),  # elements of a counted array get no default
    ("modbus_rtu", "to_client.header.address.RANGE"),  # header fields have no range check
    ("modbus_rtu", "to_server.header.address.RANGE"),
    ("start_values", "Settings.spare.RANGE"),  # reserved fields are not range checked
    ("start_values", "link.header.spare.RANGE"),
}
TAIL_MODEL = """\
schema_version: 1
project: framed_tail
version: "1.0.0"
enums:
  Kind: { type: u8, values: { a: 0, b: 1 } }
checksums:
  sum: { algo: crc32 }
types:
  Fixed: { fields: [{ name: k, type: u8, bits: 3, const: 5 }] }
  Spare: { fields: [{ name: s, type: u8, bits: 4, reserved: true }] }
messages:
  M:
    id: 7
    fields: [{ name: v, type: u8 }]
  Shapes:
    id: 8
    fields:
      - { name: fixed, type: Fixed }
      - { name: flag, type: u8, bits: 1 }
      - { name: spare, type: Spare }
      - { name: rest, type: u8, occurs: { fill: true, max: 4 } }
interfaces:
  plain:
    version: "1.0.0"
    direction: both
    header:
      fields:
        - { name: start, type: u8, const: 0x55, role: sync }
        - { name: id, type: u8, role: message_id }
        - { name: size, type: u16, role: payload_length }
    trailer: { fields: [{ name: mark, type: u8, const: 0x7D }] }
    framing: { kind: none }
    messages: [M]
  framed:
    version: "1.0.0"
    direction: both
    header:
      fields:
        - { name: first, type: u8, const: 0xB5, role: sync }
        - { name: second, type: u8, const: 0x62, role: sync }
        - { name: id, type: u8, role: message_id }
        - { name: size, type: u16, role: payload_length }
    trailer:
      fields:
        - { name: crc, type: u32, checksum: { use: sum, covers: { scope: payload } } }
        - { name: mark, type: u8, const: 0x7D }
    framing: { kind: sync_length, max_frame_size: 60 }
    messages: [M, Shapes]
  out:
    version: "1.0.0"
    direction: both
    header:
      fields:
        - { name: id, type: u8, role: message_id }
        - { name: kind, type: Kind }
        - { name: size, type: u16, role: payload_length }
    trailer:
      fields:
        - { name: mark, type: u8, const: 0x7D }
        - { name: crc, type: u32, checksum: { use: sum, covers: { scope: payload } } }
    framing: { kind: none }
    messages: [M]
"""
SHARED_COUNT_MODEL = """\
schema_version: 1
project: shared_count
version: "1.0.0"
requirements:
  HLR-1: { text: Both arrays have n elements. }
messages:
  M:
    id: 7
    reqs: [HLR-1]
    fields:
      - { name: n, type: u8 }
      - { name: a, type: u8, occurs: { count: n, max: 6 }, default: [1] }
      - { name: b, type: u8, occurs: { count: n, min: 1, max: 6 }, default: [1] }
      - { name: c, type: u8, occurs: { count: n, max: 6 }, default: [1] }
      - { name: k, type: u8, max: 6, default: 1 }
      - { name: d, type: u8, occurs: { count: k, min: 1, max: 4 }, default: [1] }
      - { name: e, type: u8, occurs: { count: k * 1, min: 1, max: 4 }, default: [1] }
      - { name: rest, type: u8, occurs: { fill: true, min: 1, max: 4 }, default: [1] }
interfaces:
  way:
    version: "1.0.0"
    direction: both
    header: { fields: [{ name: id, type: u8, role: message_id }] }
    framing: { kind: none }
    messages: [M]
"""
ONE_WAY_MODEL = """\
schema_version: 1
project: one_way
version: "1.0.0"
nodes: { S: { description: s, language: c }, R: { description: r, language: c } }
checksums:
  sum: { algo: crc32 }
messages:
  M:
    id: 7
    fields: [{ name: v, type: u8 }]
interfaces:
  way:
    version: "1.0.0"
    nodes: [S, R]
    header:
      fields:
        - { name: id, type: u8, role: message_id }
        - { name: ver, type: u8, const: 9 }
    trailer:
      fields:
        - { name: crc, type: u32, checksum: { use: sum, covers: { scope: payload } } }
        - { name: mark, type: u8, const: 0x7D }
    framing: { kind: none }
    messages: [{ name: M, from: S }]
"""


@dataclasses.dataclass(frozen=True)
class Traced:
    """The generated C of one unit and the trace of its requirements."""

    project: Project
    files: dict[str, str]
    prefix: str
    rows: list[trace.LlrRow]

    def symbol(self, place: str) -> str:
        """Return what is defined at `file:line`, without the prefix of the project."""
        file, _, number = place.rpartition(":")
        lines = self.files[file].splitlines()
        text = lines[int(number) - 1]
        found = re.match(
            rf"(?:static |const |typedef |#define )*(?:\w+ )*?{self.prefix}_(\w+)", text
        )
        if found:
            assert not text.endswith(";") or text.startswith("typedef"), f"a declaration: {text}"
            return found[1]
        member = re.match(r" +\w+ (\w+)[;\[]", text)
        assert member is not None, text
        above = next(x for x in reversed(lines[: int(number)]) if x.startswith("typedef struct "))
        return f"{above.split()[2].removeprefix(self.prefix + '_')}.{member[1]}"

    def body(self, place: str) -> str:
        """Return the text of the definition at `file:line`."""
        file, _, number = place.rpartition(":")
        lines = self.files[file].splitlines()[int(number) - 1 :]
        if lines[0].startswith("#define "):
            return lines[0]
        ends = (i for i, text in enumerate(lines) if text in {"}", "};", ""})
        return "\n".join(lines[: next(ends) + 1])


_TRACED: dict[tuple[str, str | None], Traced] = {}


def _trace(location: Path, node: str | None) -> Traced:
    key = (location.name, node)
    if key not in _TRACED:
        whole = load_project(location).project
        assert whole is not None
        project = whole if node is None else nodes.node_view(whole, node)
        plugins = service.load_plugins(service.find_plugins(location))
        files = generate.render(project, "hash", "c")
        rows = trace.report(project, "hash", plugins, "c").llrs
        _TRACED[key] = Traced(project, files, prefix_of(project), rows)
    return _TRACED[key]


@pytest.fixture(scope="module")
def tail(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Return the directory of the models of this file."""
    models = tmp_path_factory.mktemp("models")
    for name, text in (
        ("framed_tail", TAIL_MODEL),
        ("shared_count", SHARED_COUNT_MODEL),
        ("one_way", ONE_WAY_MODEL),
    ):
        (models / name).mkdir()
        (models / name / "project.yaml").write_text(text, encoding="utf-8")
    return models


def _located(model: str, node: str | None, tail: Path) -> dict[str, list[str]]:
    """Return what the expected requirements of a model are traced to."""
    traced = _trace(next((path for path in MODELS if path.name == model), tail / model), node)
    llrs = [item for item in llr.derive(traced.project) if item.key in EXPECTED[model, node]]
    return {
        key: [
            place if place in trace.PARTIAL else traced.symbol(place)
            for place in location.split(", ")
            if location
        ]
        for key, location in trace.c_locations(traced.project, traced.files, llrs).items()
    }


@pytest.mark.parametrize(("model", "node"), list(EXPECTED), ids=str)
def test_a_requirement_names_the_functions_that_implement_it(
    model: str, node: str | None, tail: Path
) -> None:
    assert _located(model, node, tail) == EXPECTED[model, node]


def _every_place() -> list[tuple[int, str, int]]:
    return [
        (table, kind, index)
        for table, kinds in enumerate(TABLES)
        for kind, places in kinds.items()
        for index in range(len(places))
    ]


@pytest.mark.parametrize(("table", "kind", "index"), _every_place())
def test_the_expectations_notice_a_missing_or_wrong_place(
    table: int, kind: str, index: int, tail: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every place of the tables is covered: without it, or pointed elsewhere, a test fails."""

    def noticed() -> bool:
        return any(_located(*unit, tail) != EXPECTED[unit] for unit in EXPECTED)

    places = TABLES[table][kind]
    monkeypatch.setitem(TABLES[table], kind, places[:index] + places[index + 1 :])
    assert noticed(), "no expectation depends on this place"
    # Another function of the same file, accepted whatever is in it.
    file = places[index].file
    other = {
        "model.c": r"^wf_status \w+_validate\(",
        "model.h": r"^typedef struct \w+ \{",
        "interface.c": r"^wf_poll_result \w+_link_poll\(",
        "interface.h": r"^typedef struct \w+_link \{",
    }[file]
    wrong = dataclasses.replace(places[index], definition=other, evidence="")
    monkeypatch.setitem(TABLES[table], kind, (*places[:index], wrong, *places[index + 1 :]))
    assert noticed(), "the wrong place is not noticed"


def test_the_expectations_notice_a_place_that_nothing_calls(
    tail: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the `call` of a place, a test fails."""
    called = [item for item in _every_place() if TABLES[item[0]][item[1]][item[2]].call]
    assert len(called) == 3
    for table, kind, index in called:
        places = TABLES[table][kind]
        changed = dataclasses.replace(places[index], call="")
        with monkeypatch.context() as patch:
            patch.setitem(TABLES[table], kind, (*places[:index], changed, *places[index + 1 :]))
            noticed = any(_located(*unit, tail) != EXPECTED[unit] for unit in EXPECTED)
        assert noticed, (kind, index)


def test_every_kind_has_a_table_entry() -> None:
    assert set().union(*TABLES) == set(llr.KINDS)
    traced = _trace(ROOT / "examples" / "01_basic_telemetry", None)
    for item in llr.derive(traced.project):
        unknown = dataclasses.replace(item, kind="NEW_KIND")
        with pytest.raises(KeyError):
            trace.c_locations(traced.project, traced.files, [unknown])


def _marks(row: trace.LlrRow) -> dict[str, str]:
    """Return what the text of each kind of definition must contain for a requirement."""
    name = re.escape(row.id.split(".")[-2])
    call = {
        "ALGORITHM": {"checksum_": r"return \w+\((&params, )?data, length\);"},
        "LAYOUT": {"_encode": r"wf_enc_|_encode\(&", "_decode": r"wf_dec_|_decode\(&"},
        "SIZE": {"_WIRE_SIZE": "size_t"},
        "TRUNCATED": {"_deserialize_with": r"payload, size, encoding"},
        "TRAILING": {"_deserialize_with": r"wf_dec_finish\("},
        "DEFAULT": {"_init": rf"->{name}\b.*[=,]", "_encode": r"wf_enc_"},
        "RANGE": {"_encode": "wf_check_(range|min|max)", "_decode": "wf_check_(range|min|max)"},
        "ENUM": {"_encode": r"wf_check_true\(", "_decode": r"wf_check_true\("},
        "BITS": {
            "_encode": rf"wf_check_bits_.*{name}",
            "_decode": rf"wf_check_bits_.*{name}",
            "_write_frame": r"wf_enc_unsigned\(&head, ",
        },
        "COUNT": {
            "_encode": rf"wf_check_count.*{name}_count",
            "_decode": rf"wf_dec_(resize|text)\(.*{name}",
        },
        "CHARS": {"_encode": rf"wf_enc_text.*{name}", "_decode": rf"wf_dec_text.*{name}.*true"},
        "CONST": {
            "_encode": "wf_enc_",
            "_decode": "wf_dec_expect_",
            "_write_frame": "wf_enc_",
            "_decode_header": "wf_dec_expect_",
            "_check_frame": "wf_dec_expect_",
            "_frame_format": r"\(uint64_t\)\(\w+\),",
        },
        "CHECKSUM": {
            "_encode": "wf_enc_checksum",
            "_decode": "wf_dec_verify_checksum",
            "_write_frame": "_checksum_",
            "_link_init": r"wf_frame_decoder_init\(.*_checksum_[\s\S]*transport, true",
            "_check_frame": "_checksum_.*WF_CHECKSUM_MISMATCH",
        },
        "FRAME_ENCODE": {"_write_frame": "payload\\("},
        "FRAME_SYNC": {"_frame_format": "WF_FRAMING_SYNC_LENGTH"},
        "FRAME_LENGTH": {
            "_write_frame": "wf_enc_count|total ==",
            "_frame_format": "WF_FRAMING_(FIXED|SYNC_LENGTH|LENGTH_PREFIXED)",
        },
        "FRAME_RESYNC": {"_frame_format": r"(true|false)\n\};"},
        "FRAME_MAX": {
            "_MAX_FRAME_SIZE": "#define",
            "_write_frame": "WF_INVALID_LENGTH",
            "_frame_format": "_MAX_FRAME_SIZE",
            "_link_init": r"transport, false[\s\S]*_MAX_FRAME_SIZE",
        },
        "FRAME_TRIM": {"_write_frame": "wf_trimmed_size", "_default_raw": "wf_zero_extend"},
        "DISPATCH": {"_dispatch_frame": "_receive_", "_dispatch_counted": "_receive_"},
        "DISPATCH_UNKNOWN": {
            "_dispatch_frame": "return WF_UNKNOWN_MESSAGE_ID;",
            "_dispatch_counted": "return WF_UNKNOWN_MESSAGE_ID;",
        },
        "RAW": {"_default_raw": "_deserialize_with", "_receive_": r"handler->on_\w+_raw\("},
    }
    return call[row.kind]


@pytest.mark.parametrize(("location", "node"), UNITS, ids=lambda item: getattr(item, "name", item))
def test_the_named_code_does_what_the_requirement_says(location: Path, node: str | None) -> None:
    """For every requirement of every model: check, constant or assignment is in the function."""
    traced = _trace(location, node)
    for row in traced.rows:
        key = row.id.removeprefix("LLR-")
        if row.generated == trace.NOT_GENERATED:
            assert not row.tests, f"{key}: a test cannot verify code that is not there"
            continue
        assert bool(row.places) != ((location.name, key) in GAPS), key
        if not row.places:
            continue  # a gap that is listed above
        if row.kind == "VALUES":
            text = traced.body(row.generated)
            assert all(
                re.search(rf"^#define \w+_{member} .*\b{abs(value)}", text, re.MULTILINE)
                for member, value in traced.project.enums[row.element.split("/")[2]].values.items()
            ), key
            continue
        marks = _marks(row)
        for place in row.places:
            symbol = traced.symbol(place)
            if "." in symbol:  # the type of the member is the range
                assert row.kind == "RANGE"
                continue
            mark = max((name for name in marks if name in symbol), key=len)
            assert re.search(marks[mark], traced.body(place)), (key, symbol)
        if row.kind in {"RANGE", "ENUM", "BITS"} and "/fields/" in row.element:
            if row.element.startswith("/interfaces/") or "." in traced.symbol(row.places[0]):
                continue
            assert not row.missing, key
            ways = {traced.symbol(place).rpartition("_")[2] for place in row.places}
            who = row.text.partition(" shall ")[0].lower()
            assert ways == {way for way in ("encode", "decode") if way[:-1] in who}, key


def test_code_a_unit_does_not_have_is_not_traced() -> None:
    """Unit C only receives on a_c: no encoder, and no test counts for one."""
    system = ROOT / "examples" / "08_system"
    rows = {row.id: row for row in _trace(system, "C").rows}
    encode = rows["LLR-a_c.FRAME_ENCODE"]
    assert (encode.generated, encode.tests) == (trace.NOT_GENERATED, ())
    assert "write_frame" not in "".join(_trace(system, "C").files.values())
    result = service.trace_report(system, node="C", language="c")
    assert (
        "LLRs the unit has no code for, as it only sends or receives: LLR-a_c.FRAME_ENCODE."
        in result.text
    )
    untested = next(x for x in result.text.splitlines() if x.startswith("LLRs without tests"))
    assert "FRAME_ENCODE" not in untested
    # Unit B sends only Status on a_b, so the frame of a received message is not encoded there.
    encode = {row.id: row for row in _trace(system, "B").rows}["LLR-a_b.FRAME_ENCODE"]
    assert not [test for test in encode.tests if "Command" in test or "VersionQuery" in test]
    assert "Golden.a_b_Status_default" in encode.tests
    assert "Interface_a_b.NotForThisUnit" not in encode.tests


def test_a_unit_that_only_sends_has_no_dispatch_of_messages(tmp_path: Path) -> None:
    system = tmp_path / "08_send"
    shutil.copytree(ROOT / "examples" / "08_system", system)
    path = system / "nodes.yaml"
    text = path.read_text(encoding="utf-8").replace("Flight computer, language: cpp", "x")
    path.write_text(text, encoding="utf-8")
    traced = _trace(system, "A")
    rows = {row.id: row for row in traced.rows}
    for kind in ("DISPATCH", "RAW"):
        assert (rows[f"LLR-a_c.{kind}"].generated, rows[f"LLR-a_c.{kind}"].tests) == (
            trace.NOT_GENERATED,
            (),
        )
    assert [traced.symbol(p) for p in rows["LLR-a_c.FRAME_ENCODE"].places] == ["a_c_write_frame"]
    assert [traced.symbol(p) for p in rows["LLR-a_c.DISPATCH_UNKNOWN"].places] == [
        "a_c_dispatch_frame"
    ]
    options = service.DocsOptions(node="A", language="c")
    assert service.lifecycle_docs(system, tmp_path / "docs", options=options).ok
    coupling = (tmp_path / "docs" / "interfaces_coupling.md").read_text(encoding="utf-8")
    sender = coupling.partition("### Interface a_c")[2].partition("### ")[0]
    assert "on_<Message>_received" not in sender
    assert "`Interface_a_c.NotForThisUnit`" in sender
    checklist = (tmp_path / "docs" / "review_checklists.md").read_text(encoding="utf-8")
    assert "[auto: PASS] every generated test records the requirements it verifies (" in checklist


def _gaps(text: str) -> list[str]:
    """Return the bullets of the section Gaps of `traceability.md`."""
    section = text.partition("\n## Gaps\n")[2].partition("\n## ")[0]
    return [line for line in section.splitlines() if line]


def _documents(location: Path, output: Path, node: str | None = None) -> dict[str, str]:
    options = service.DocsOptions(node=node, language="c")
    assert service.lifecycle_docs(location, output, options=options).ok
    return {path.name: path.read_text(encoding="utf-8") for path in output.glob("*.*")}


def test_no_test_counts_for_framing_an_unframed_interface_does_not_have(tail: Path) -> None:
    rows = {row.id: row for row in _trace(tail / "framed_tail", None).rows}
    for name in ("out.FRAME_LENGTH", "plain.FRAME_LENGTH", "plain.FRAME_SYNC"):
        assert (rows[f"LLR-{name}"].generated, rows[f"LLR-{name}"].tests) == ("", ()), name
    assert "Interface_framed.DispatchesEveryMessage" in rows["LLR-framed.FRAME_LENGTH"].tests
    assert "Interface_framed.SkipsBytesBeforeSync" in rows["LLR-framed.FRAME_SYNC"].tests
    assert "Interface_plain.DispatchesEveryMessage" in rows["LLR-plain.DISPATCH"].tests


def test_a_requirement_carried_out_in_part_is_reported(tail: Path, tmp_path: Path) -> None:
    text = service.trace_report(tail / "framed_tail", language="c").text
    line = next(x for x in text.splitlines() if x.startswith("LLRs carried out only in part"))
    parts = (
        "LLR-Shapes.rest.COUNT (no check on encode)",
        "LLR-framed.header.second.CONST (no check on receive)",
        "LLR-framed.trailer.mark.CONST (no check on receive)",
        "LLR-plain.trailer.mark.CONST (no check on receive)",
    )
    assert line == f"LLRs carried out only in part: {', '.join(parts)}."
    row = next(x for x in _trace(tail / "framed_tail", None).rows if x.missing)
    assert (len(row.places), row.missing) == (1, (trace.NO_ENCODE_CHECK,))
    documents = _documents(tail / "framed_tail", tmp_path)
    assert f"- low-level requirements carried out only in part: {', '.join(parts)}" in _gaps(
        documents["traceability.md"]
    )
    assert "| low-level requirements carried out only in part | 4 |" in documents["index.md"]
    in_cpp = service.trace_report(tail / "framed_tail").text
    assert "only in part" not in in_cpp
    assert "no check on" not in in_cpp


def test_a_count_not_compared_with_its_count_field_is_reported(tail: Path, tmp_path: Path) -> None:
    """With `min` the encoder checks the limits of a second array, not that it has `n` elements."""
    source = _trace(tail / "shared_count", None).files["shared_count/model.c"]
    encode = source.partition("shared_count_M_encode(")[2].partition("\n}")[0]
    assert "wf_enc_count(encoder, value->a_count," in encode
    assert "wf_check_count(value->b_count, 1U, 6U)" in encode
    assert "wf_check_count_equals(value->b_count," not in encode
    parts = (
        "LLR-M.b.COUNT (no check against the count field on encode), "
        "LLR-M.c.COUNT (no check on encode), "
        "LLR-M.d.COUNT (no check against the count field on encode)"
    )
    text = _documents(tail / "shared_count", tmp_path / "c")["traceability.md"]
    assert f"- low-level requirements carried out only in part: {parts}" in _gaps(text)
    table = text.partition("## Requirements to tests")[2].partition("\n## ")[0]
    row = next(line for line in table.splitlines() if "HLR-1" in line)
    assert f", {parts} |" in row
    options = service.DocsOptions(language="cpp")
    assert service.lifecycle_docs(tail / "shared_count", tmp_path / "cpp", options=options).ok
    in_cpp = (tmp_path / "cpp" / "traceability.md").read_text(encoding="utf-8")
    assert "no check" not in in_cpp


def test_the_documents_list_requirements_without_code(tmp_path: Path) -> None:
    """A test is recorded for the default, but no code of the C output sets it."""
    documents = _documents(ROOT / "examples" / "03_edge_cases", tmp_path)
    rows = {row.id: row for row in _trace(ROOT / "examples" / "03_edge_cases", None).rows}
    assert rows["LLR-Inner.value.DEFAULT"].tests
    assert (
        "- low-level requirements without code that implements them: "
        "LLR-Inner.value.DEFAULT, LLR-Everything.name.CHARS"
    ) in _gaps(documents["traceability.md"])
    count = "| low-level requirements without code that implements them | 2 |"
    assert count in documents["index.md"]


def test_the_documents_say_which_requirements_need_no_test(tmp_path: Path) -> None:
    documents = _documents(ROOT / "examples" / "08_system", tmp_path / "C", "C")
    checklist = documents["review_checklists.md"]
    # No strict rule reports a missing test without a requirements catalog; the checklist does.
    exempt = "FAIL] every low-level requirement has a test (1 not generated for this unit)"
    assert exempt in checklist
    assert "| low-level requirements without a test | 1 |" in documents["index.md"]
    assert "| low-level requirements not generated for this unit | 1 |" in documents["index.md"]
    gaps = _gaps(documents["traceability.md"])
    assert "- low-level requirements not generated for this unit: LLR-a_c.FRAME_ENCODE" in gaps
    # Nothing is exempt in a project without units.
    whole = _documents(ROOT / "examples" / "01_basic_telemetry", tmp_path / "whole")
    assert "PASS] every low-level requirement has a test\n" in whole["review_checklists.md"]


def test_the_overview_says_which_counts_encoding_does_not_check(tail: Path) -> None:
    """The cases of the overview are those the trace finds."""
    text = lifecycle_c.OVERVIEW
    for part in (
        "text of fixed width",
        "count of a `fill` array",
        "not that it equals the count that is written",
        "not with the maximum",
    ):
        assert part in text
    source = _trace(tail / "framed_tail", None).files["framed_tail/model.c"]
    encode = source.partition("framed_tail_Shapes_encode(")[2].partition("\n}")[0]
    assert "wf_check_count" not in encode


def test_what_reaches_on_unhandled_is_described_as_in_the_header(
    tail: Path, tmp_path: Path
) -> None:
    traced = _trace(tail / "framed_tail", None)
    header = " ".join(traced.files["framed_tail/interfaces/out.h"].replace("*", " ").split())
    coupling = _documents(tail / "framed_tail", tmp_path)["interfaces_coupling.md"]
    row = next(line for line in coupling.splitlines() if "`on_unhandled`" in line)
    for part in (
        "valid frame that reaches no received callback",
        "a payload the default raw callback could not decode",
    ):
        assert part in header
        assert part in row
    assert "check of header constants and checksum rejects do not come here" in row
    assert "frame that no message callback gets" not in coupling
