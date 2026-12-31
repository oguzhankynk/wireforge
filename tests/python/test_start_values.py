"""Fields that start outside their range (SR-29): warnings, and tests that use valid values."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from wireforge import generate, golden, importers, service, test_cases, test_project
from wireforge.codec import CodecError, ReferenceCodec
from wireforge.loader import load_project

if TYPE_CHECKING:
    from wireforge.model import Project

MODEL = Path(__file__).resolve().parents[1] / "models" / "start_values"
HEAD = 'schema_version: 1\nproject: demo\nversion: "1.0.0"\nnamespace: demo\nmessages:\n'
LINK = """\
interfaces:
  link:
    version: "1.0.0"
    direction: both
    header:
      fields:
        - { name: length, type: u8, role: payload_length, min: 1 }
        - { name: sender, type: u8, min: 5, max: 9 }
    framing: { kind: length_prefixed, max_frame_size: 32 }
    messages: [M]
"""


def _project(location: Path) -> Project:
    result = load_project(location)
    assert result.project is not None, result.issues
    return result.project


def _demo(directory: Path, fields: str, rest: str = "") -> Path:
    text = f"{HEAD}  M:\n    id: 1\n    fields:\n      - {fields}\n{rest}"
    (directory / "project.yaml").write_text(text, encoding="utf-8")
    return directory


def _samples(location: Path) -> dict[str, dict[str, Any]]:
    return {f"{v['message']}/{v['sample']}": v for v in golden.vectors(_project(location))}


def test_validate_warns_with_file_and_line(tmp_path: Path) -> None:
    result = service.validate(_demo(tmp_path, "{ name: node, type: u8, min: 1, max: 32 }"))
    assert result.ok, "a warning does not make the project invalid"
    (issue,) = result.issues
    assert (issue.severity, issue.line) == ("warning", 9)
    assert issue.pointer == "/messages/M/fields/0"
    assert "[SR-29] field node starts at 0, below min 1" in issue.message


@pytest.mark.parametrize(
    "field",
    [
        "{ name: a, type: u8, min: 1, default: 1 }",
        "{ name: a, type: u8, min: 1, const: 3 }",
        "{ name: a, type: u8, min: 1, reserved: true }",
        "{ name: a, type: u8, min: 1, occurs: { max: 4, fill: true } }",
        "{ name: a, type: u8, min: 1, occurs: { max: 2 }, default: [1, 2] }",
        "{ name: a, type: i8, min: -3, max: 3 }",
        "{ name: a, type: char, min: 65, occurs: { max: 3 } }",
    ],
)
def test_no_warning_when_the_start_value_is_valid(tmp_path: Path, field: str) -> None:
    assert service.validate(_demo(tmp_path, field)).issues == []


def test_the_samples_are_inside_the_ranges() -> None:
    samples = _samples(MODEL)
    settings = samples["Settings/default"]["value"]
    assert (settings["node"], settings["offset"], settings["pressure"]) == (1, -10, 5000.0)
    assert settings["limits"] == [20, 10, 10], "a given element stays"
    assert samples["Samples/default"]["value"]["count"] == 1
    assert len(samples["Samples/default"]["value"]["channels"]) == 1
    assert samples["Ready/default"]["value"] == {"node": 1}, "a valid default is not changed"


def test_the_new_value_is_expected_to_fail() -> None:
    (profile,) = test_cases.cases(_project(MODEL))
    settings = profile.messages[0]
    assert (settings.default_encoded, settings.default_validated) == ("OutOfRange", "OutOfRange")
    (link,) = profile.interfaces
    valid = [False, False, True, False, False]  # only Ready
    assert [size > 0 for _, size, _ in link.defaults] == valid
    assert [room.value is None for room in link.rooms] == valid


def test_the_first_error_in_field_order_is_expected() -> None:
    (profile,) = test_cases.cases(_project(MODEL))
    expected = {
        cases.message.name: (cases.default_encoded, cases.default_validated)
        for cases in profile.messages
    }
    assert expected["FieldFirst"] == ("OutOfRange", "OutOfRange")
    # serialize() writes the count before node; validate() checks it with the array, after node.
    assert expected["CountFirst"] == ("CountExceedsMax", "OutOfRange")


@pytest.mark.parametrize(
    ("value", "path"),
    [
        ({"node": 0, "samples": []}, "/node"),
        ({"node": 1, "samples": []}, "/samples"),
        ({"node": 1, "samples": [1] * 5}, "/samples"),
    ],
)
def test_a_count_is_checked_after_the_fields_before_it(value: dict[str, Any], path: str) -> None:
    codec = ReferenceCodec(_project(MODEL))
    with pytest.raises(CodecError) as error:
        codec.encode_message("FieldFirst", value)
    assert error.value.path == path


def test_every_array_on_a_count_is_checked(tmp_path: Path) -> None:
    fields = (
        "{ name: n, type: u8, min: 2 }\n"
        "      - { name: xs, type: u8, occurs: { max: 4, count: n } }\n"
        "      - { name: ys, type: u8, occurs: { min: 1, max: 3, count: n } }"
    )
    codec = ReferenceCodec(_project(_demo(tmp_path, fields)))
    assert codec.encode_message("M", {"xs": [1, 2], "ys": [3, 4]}) == b"\x02\x01\x02\x03\x04"
    for count, status in ((0, "CountExceedsMax"), (1, "OutOfRange"), (4, "CountExceedsMax")):
        with pytest.raises(CodecError) as error:
            codec.encode_message("M", {"xs": [7] * count, "ys": [7] * count})
        assert error.value.status == status, count


def test_a_header_field_is_reported_as_sent(tmp_path: Path) -> None:
    (issue,) = service.validate(_demo(tmp_path, "{ name: a, type: u8 }", LINK)).issues
    assert "field sender starts at 0, below min 5" in issue.message
    assert "the generated code does not check it and sends this value until" in issue.message


def test_a_reserved_header_field_is_not_moved(tmp_path: Path) -> None:
    link = LINK.replace("min: 5, max: 9", "min: 2, reserved: true")
    location = _demo(tmp_path, "{ name: a, type: u8 }", link)
    assert service.validate(location).issues == []
    for vector in _samples(location).values():
        assert "header" not in vector
        assert vector["frame"][2:4] == "00", "a reserved field is written as zero"


@pytest.mark.parametrize("language", ["cpp", "c"])
def test_the_test_project_is_written(tmp_path: Path, language: str) -> None:
    location = _demo(tmp_path, "{ name: node, type: u8, min: 1, max: 32 }", LINK)
    options = test_project.TestOptions(language=language)
    assert generate.generate(location, tmp_path / "out", options, language=language) == []
    tests = tmp_path / "out" / "demo" / "generated_tests"
    text = (tests / "golden_test.cpp").read_text(encoding="utf-8")
    assert "expected.node = 1U;" in text
    sender = "sent.sender" if language == "cpp" else "header.sender"
    assert f"{sender} = 5U;" in text, "the header field starts outside its range too"
    assert _samples(location)["M/default"]["frame"] == "010501"


def test_limits_beyond_the_usual_pattern(tmp_path: Path) -> None:
    fields = (
        "{ name: high, type: f32, min: 5000.0 }\n"
        "      - { name: low, type: f64, max: -5000.0 }\n"
        "      - { name: digit, type: char, min: 48, max: 57 }"
    )
    pattern = _samples(_demo(tmp_path, fields, LINK))["M/pattern"]["value"]
    assert pattern["high"] >= 5000.0
    assert pattern["low"] <= -5000.0
    assert "0" <= pattern["digit"] <= "9"


def test_the_size_of_an_element_does_not_need_a_valid_start_value() -> None:
    codec = ReferenceCodec(_project(MODEL))
    channel = bytes.fromhex("10" + "0000803f")
    value = codec.decode_message("Samples", b"\x01\x07\x00" + channel)
    assert value["channels"] == [{"number": 16, "gain": 1.0}]
    with pytest.raises(CodecError, match="number"):
        codec.decode_message("Samples", b"\x01\x07\x00" + bytes(5))


def test_a_reserved_field_is_not_checked(tmp_path: Path) -> None:
    fields = "{ name: a, type: u8 }\n      - { name: r, type: u8, min: 1, reserved: true }"
    codec = ReferenceCodec(_project(_demo(tmp_path, fields)))
    assert codec.encode_message("M", {"a": 7}) == b"\x07\x00"
    assert codec.decode_message("M", b"\x07\x00")["a"] == 7


def test_an_import_with_warnings_says_that_it_was_written(tmp_path: Path) -> None:
    source = tmp_path / "icd.csv"
    source.write_text("name,id,field,type,min,max\nM,1,node,u8,1,32\n", encoding="utf-8")
    options = importers.Project("demo", "demo")
    result = service.import_icd(source, tmp_path / "out", options)
    assert result.ok, result.text
    assert "SR-29" in result.text
    assert "imported icd.csv into" in result.text
