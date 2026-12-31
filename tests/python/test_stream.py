"""The reference receiver of byte streams and the length check by message id (issue 56)."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from ruamel.yaml import YAML

from wireforge import differential, generate, golden, nodes
from wireforge.codec import ReferenceCodec
from wireforge.cpp_interface import limited_messages
from wireforge.loader import load_project
from wireforge.stream import StreamReceiver

if TYPE_CHECKING:
    from collections.abc import Callable

    from wireforge.model import Project

ROOT = Path(__file__).resolve().parents[2]
LIMITS = ROOT / "tests" / "models" / "payload_limits"
CONDITIONS = ROOT / "tests" / "models" / "conditions"
STREAM = bytes.fromhex(
    "AA55080103 40E2010066 0801C76B"
    "AA550C0103 F0F9010066 0801E2B2"
    "AA55080103 08E3010066 08012660"
    "AA55080103 6CE3010066 0801FA12"
)


def _project(path: Path) -> Project:
    result = load_project(path)
    assert result.project is not None, result.issues
    return result.project


def _edited(tmp_path: Path, edit: Callable[[dict[str, Any]], None]) -> Project:
    """Load the payload_limits model after a change to its data."""
    yaml = YAML()
    data = copy.deepcopy(yaml.load(LIMITS / "project.yaml"))
    edit(data)
    with (tmp_path / "project.yaml").open("w", encoding="utf-8") as stream:
        yaml.dump(data, stream)
    return _project(tmp_path)


def _limited(project: Project, interface: str) -> list[tuple[str, bool, bool]]:
    found = limited_messages(project, project.interfaces[interface])
    return [(item.name, item.minimum, item.maximum) for item in found]


def test_stream_with_a_wrong_length_delivers_the_frame_inside() -> None:
    receiver = StreamReceiver(ReferenceCodec(_project(LIMITS)), "uart")
    received = receiver.receive(STREAM)
    assert [item.value["time_ms"] for item in received.frames] == [123456, 123656, 123756]
    assert received.errors == ["InvalidLength"]
    assert received.pending == 0
    receiver.sizes.clear()
    received = receiver.receive(STREAM)
    assert [item.value["time_ms"] for item in received.frames] == [123456, 123756]
    assert received.errors == ["TrailingBytes"]


def test_stream_receiver_waits_drops_and_reports() -> None:
    codec = ReferenceCodec(_project(LIMITS))
    good = STREAM[:14]
    bad = good[:-1] + b"\x00"
    uart, strict = StreamReceiver(codec, "uart"), StreamReceiver(codec, "strict")
    assert uart.receive(b"\x00" + good + good[:9]).pending == 9
    assert uart.receive(bad + good).errors == ["ChecksumMismatch"]
    assert len(uart.receive(bad + good).frames) == 1
    dropped = strict.receive(bad + good)
    assert (dropped.frames, dropped.errors, dropped.pending) == ([], ["ChecksumMismatch"], 0)
    assert uart.receive(b"\xaa\x55\xff\x01").errors == ["InvalidLength"]
    raw = _project(ROOT / "examples" / "03_edge_cases")
    with pytest.raises(ValueError, match="no framing"):
        StreamReceiver(ReferenceCodec(raw), "loopback")


def test_which_interfaces_check_the_length_against_the_message_id() -> None:
    project = _project(LIMITS)
    assert _limited(project, "uart") == [("Reading", True, True)]
    # Sorted by id: the decoder searches the table.
    names = [name for name, _, _ in _limited(project, "wide")]
    assert names == ["Reading", "Blob", "Track"]
    assert _limited(project, "open") == [("Reading", True, False), ("Track", True, False)]
    assert _limited(project, "trimmed") == [("Reading", False, True)]
    assert _limited(project, "strict") == []
    # No checksum: a sync value in a refused payload could start a false frame.
    assert _limited(project, "bare") == []
    # No message id in the header: frames of other types may share the line.
    crsf = _project(ROOT / "protocols" / "crsf")
    assert all(not limited_messages(crsf, item) for item in crsf.interfaces.values())


def test_no_limits_without_a_checksum_over_the_header(tmp_path: Path) -> None:
    def payload_only(data: dict[str, Any]) -> None:
        crc = data["interfaces"]["uart"]["trailer"]["fields"][0]
        crc["checksum"]["covers"]["scope"] = "payload"

    def constant_trailer(data: dict[str, Any]) -> None:
        data["interfaces"]["uart"]["trailer"]["fields"] = [
            {"name": "end", "type": "u16", "const": 0x0A0D}
        ]

    assert _limited(_edited(tmp_path, payload_only), "uart") == []
    assert _limited(_edited(tmp_path, constant_trailer), "uart") == []


def test_false_frame_in_a_wrong_payload_costs_nothing_without_a_checksum() -> None:
    """The payload of the first frame, which is too long, contains a sync value."""
    stream = bytes.fromhex("7e0c01 0100000002000000 7e0a6300 7e0202aabb 7e0202ccdd")
    receiver = StreamReceiver(ReferenceCodec(_project(LIMITS)), "bare")
    received = receiver.receive(stream)
    assert [item.value["code"] for item in received.frames] == [0xBBAA, 0xDDCC]
    assert received.errors == ["TrailingBytes"]
    # With limits the false frame 7e 0a 63 would take both good frames.
    receiver.sizes[1] = (8, 8)
    assert receiver.receive(stream).frames == []


def test_no_limits_for_length_prefixed_frames_and_messages_only_sent(tmp_path: Path) -> None:
    def prefixed(data: dict[str, Any]) -> None:
        header = data["interfaces"]["uart"]["header"]["fields"]
        del header[0]
        data["interfaces"]["uart"]["framing"]["kind"] = "length_prefixed"

    assert _limited(_edited(tmp_path, prefixed), "uart") == []
    system = _project(ROOT / "examples" / "08_system")
    for node in system.nodes:
        view = nodes.node_view(system, node)
        for interface in view.interfaces.values():
            way = nodes.entry_directions(view, interface)
            limited = {item.name for item in limited_messages(view, interface)}
            assert not {name for name in limited if way[name] == "send"}


def test_minimum_is_left_out_where_the_decoder_accepts_less(tmp_path: Path) -> None:
    """The decoder does not enforce `occurs.min` of a dynamic char array, also in a nested type."""

    def label(data: dict[str, Any]) -> None:
        data["types"] = {
            "Label": {
                "fields": [
                    {"name": "size", "type": "u8"},
                    {
                        "name": "text",
                        "type": "char",
                        "occurs": {"max": 4, "min": 2, "count": "size"},
                        "default": "ab",
                    },
                ]
            }
        }
        data["messages"]["Reading"]["fields"].append({"name": "label", "type": "Label"})
        data["interfaces"].pop("trimmed")

    project = _edited(tmp_path, label)
    assert _limited(project, "uart") == [("Reading", False, True)]
    assert _limited(project, "open") == [("Track", True, False)]


def test_messages_left_out_of_a_profile_have_no_limits() -> None:
    project = _project(CONDITIONS)
    files = generate.render(project, "0")
    header = next(text for name, text in files.items() if name.endswith("serial.hpp"))
    assert "wireforge::payload_limit(2U, 0U," in header
    assert "wireforge::kNoPayloadMaximum" in header
    basic = StreamReceiver(ReferenceCodec(project, "basic"), "serial")
    extended = StreamReceiver(ReferenceCodec(project, "extended"), "serial")
    assert basic.sizes == {1: (5, 5)}
    assert extended.sizes == {1: (13, 13), 2: (2, 2)}


@pytest.mark.parametrize("path", [LIMITS, ROOT / "protocols" / "mavlink1"], ids=lambda p: p.name)
def test_every_valid_frame_passes_the_length_check(path: Path) -> None:
    project = _project(path)
    plugins = {}
    for file in sorted((path / "plugins").glob("*.py")):
        if file.name != "__init__.py":
            plugins.update(golden.load_plugins(file))
    codec = ReferenceCodec(project, None, plugins)
    requests = differential.Generator(project, codec, 11).frame_requests(60, 0)
    assert requests
    for request in requests:
        received = StreamReceiver(codec, request.target).receive(request.data)
        assert (len(received.frames), received.errors) == (1, []), request.line()


def test_stream_requests_reach_the_length_check() -> None:
    project = _project(LIMITS)
    codec = ReferenceCodec(project)
    requests = differential.Generator(project, codec, 1).stream_requests(20)
    assert {request.target for request in requests} == {"uart", "wide", "open", "trimmed", "bare"}
    changed = 0
    for request in requests:
        receiver = StreamReceiver(codec, request.target)
        with_limits = receiver.receive(request.data)
        receiver.sizes.clear()
        without = receiver.receive(request.data)
        changed += with_limits.errors != without.errors
    assert changed > len(requests) // 4
    options = differential.Options(kinds="S", frames=2)
    oracle = differential.Oracle(codec)
    count, mismatches = differential.run(
        project, lambda items: [oracle.expect(item).answer for item in items], options
    )
    assert count > 0
    assert mismatches == []
