import copy
import shutil
from pathlib import Path
from typing import Any

import pytest
from ruamel.yaml import YAML

from wireforge import compat, service

HERE = Path(__file__).parent
BASE: dict[str, Any] = YAML(typ="safe").load((HERE / "semantic_base.yaml").read_text("utf-8"))


def _apply(document: dict[str, Any], operation: dict[str, Any]) -> None:
    key = next(name for name in ("set", "del", "append", "insert") if name in operation)
    path: list[str | int] = operation[key]
    parent: Any = document
    for part in path[:-1]:
        parent = parent[part]
    if key == "set":
        parent[path[-1]] = operation["value"]
    elif key == "del":
        del parent[path[-1]]
    elif key == "insert":
        parent.insert(path[-1], operation["value"])
    else:
        parent[path[-1]].append(operation["value"])


def _write(directory: Path, operations: list[dict[str, Any]]) -> Path:
    document = copy.deepcopy(BASE)
    for operation in operations:
        _apply(document, operation)
    directory.mkdir()
    yaml = YAML(typ="safe")
    yaml.default_flow_style = False
    with (directory / "project.yaml").open("w", encoding="utf-8") as stream:
        yaml.dump(document, stream)
    return directory


def _version(interface: str, version: str) -> dict[str, Any]:
    return {"set": ["interfaces", interface, "version"], "value": version}


def _report(
    tmp_path: Path, operations: list[dict[str, Any]], interface: str = "main"
) -> compat.InterfaceReport:
    old = _write(tmp_path / "old", [])
    new = _write(tmp_path / "new", operations)
    reports, issues = compat.compare_paths(old, new, [interface])
    assert issues == [], [str(issue) for issue in issues]
    return reports[0]


# (name, patch, expected severity, fragment of the change text)
MATRIX: list[tuple[str, list[dict[str, Any]], str, str]] = [
    (
        "field_type_widened",
        [{"set": ["messages", "Command", "fields", 0, "type"], "value": "u32"}],
        "breaking",
        "type 'u16' -> 'u32'",
    ),
    ("field_removed", [{"del": ["messages", "Command", "fields", 1]}], "breaking", "removed"),
    (
        "field_inserted_in_middle",
        [{"insert": ["messages", "Command", "fields", 1], "value": {"name": "pad", "type": "u32"}}],
        "breaking",
        "field pad: field inserted or moved",
    ),
    (
        "range_narrowed",
        [{"set": ["messages", "Command", "fields", 0, "max"], "value": 50}],
        "breaking",
        "accepted values changed: max 100 -> 50",
    ),
    (
        "enum_value_added",
        [{"set": ["enums", "Mode", "values", "pause"], "value": 3}],
        "breaking",
        "accepted values changed",
    ),
    (
        "message_id_changed",
        [{"set": ["messages", "Command", "id"], "value": 7}],
        "breaking",
        "id 2 -> 7",
    ),
    (
        "message_removed",
        [{"set": ["interfaces", "main", "messages"], "value": ["Status", "Command"]}],
        "breaking",
        "message Blob: removed",
    ),
    (
        "header_changed",
        [{"set": ["interfaces", "main", "header", "fields", 1, "type"], "value": "u16"}],
        "breaking",
        "header / field id",
    ),
    (
        "max_frame_size_changed",
        [{"set": ["interfaces", "main", "framing", "max_frame_size"], "value": 200}],
        "breaking",
        "max_frame_size",
    ),
    (
        "endian_changed",
        [{"set": ["messages", "Command", "endian"], "value": "little"}],
        "breaking",
        "endian big -> little",
    ),
    (
        "checksum_algorithm_changed",
        [
            {"set": ["checksums", "crc16", "init"], "value": 0},
            {"del": ["checksums", "crc16", "check"]},
        ],
        "breaking",
        "field sum",
    ),
    (
        "nested_struct_field_changed",
        [
            {"set": ["types", "Point", "fields", 1, "type"], "value": "i16"},
            {"set": ["types", "Point", "fields", 1, "min"], "value": -100},
        ],
        "breaking",
        "field points[].y",
    ),
    (
        "profile_specific_capacity",
        [{"set": ["profiles", "large", "defines", "MAX_ITEMS"], "value": 7}],
        "breaking",
        "[large]",
    ),
    (
        "trailing_field_rejected_by_old_receivers",
        [
            {"append": ["messages", "Blob", "fields"], "value": {"name": "tail", "type": "u8"}},
            {"set": ["messages", "Blob", "fields", 1, "occurs"], "value": {"max": 32}},
        ],
        "breaking",
        "field data",
    ),
    (
        "field_renamed",
        [{"set": ["messages", "Command", "fields", 1, "name"], "value": "unused"}],
        "compatible",
        "renamed from spare",
    ),
    (
        "default_changed",
        [{"set": ["messages", "Command", "fields", 0, "default"], "value": 5}],
        "compatible",
        "default changed",
    ),
    (
        "message_added",
        [
            {
                "set": ["messages", "Ping"],
                "value": {"id": 5, "fields": [{"name": "a", "type": "u8"}]},
            },
            {"append": ["interfaces", "main", "messages"], "value": "Ping"},
        ],
        "compatible",
        "message Ping: added",
    ),
    (
        "resync_changed",
        [{"set": ["interfaces", "main", "framing", "resync"], "value": False}],
        "compatible",
        "resync True -> False",
    ),
    (
        "description_changed",
        [{"set": ["messages", "Command", "fields", 0, "description"], "value": "Opcode."}],
        "doc",
        "documentation changed",
    ),
]


@pytest.mark.parametrize(
    ("patch", "severity", "fragment"),
    [row[1:] for row in MATRIX],
    ids=[row[0] for row in MATRIX],
)
def test_change_matrix(
    tmp_path: Path, patch: list[dict[str, Any]], severity: str, fragment: str
) -> None:
    report = _report(tmp_path, patch)
    text = "\n".join(str(change) for change in report.changes)
    assert any(
        change.severity == severity and fragment in str(change) for change in report.changes
    ), text
    assert report.required_bump == compat.BUMP_FOR[severity]
    assert not report.version_ok, "the version was not bumped"


def test_identical_projects_have_no_changes(tmp_path: Path) -> None:
    report = _report(tmp_path, [])
    assert report.changes == []
    assert report.required_bump == "none"
    assert report.version_ok


def test_trailing_field_is_compatible_when_old_receivers_ignore_trailing_bytes(
    tmp_path: Path,
) -> None:
    old = _write(
        tmp_path / "old",
        [
            {"set": ["interfaces", "raw", "allow_trailing_bytes"], "value": True},
            {"set": ["messages", "Blob", "fields", 1, "occurs"], "value": {"max": 4}},
        ],
    )
    new = _write(
        tmp_path / "new",
        [
            {"set": ["interfaces", "raw", "allow_trailing_bytes"], "value": True},
            {"set": ["messages", "Blob", "fields", 1, "occurs"], "value": {"max": 4}},
            {"append": ["messages", "Blob", "fields"], "value": {"name": "tail", "type": "u8"}},
        ],
    )
    reports, _ = compat.compare_paths(old, new, ["raw"])
    assert [change.severity for change in reports[0].changes] == ["compatible"]
    assert "old receivers ignore trailing bytes" in reports[0].changes[0].message


@pytest.mark.parametrize(
    ("new_version", "verdict"),
    [("2.0.0", "ok"), ("1.1.0", "too small"), ("1.0.1", "too small"), ("0.9.0", "too small")],
)
def test_breaking_change_needs_major_bump(tmp_path: Path, new_version: str, verdict: str) -> None:
    patch = [{"del": ["messages", "Command", "fields", 1]}, _version("main", new_version)]
    report = _report(tmp_path, patch)
    assert report.required_bump == "major"
    assert report.version_ok is (verdict == "ok")


def test_compatible_change_accepts_minor_bump(tmp_path: Path) -> None:
    patch = [
        {"set": ["messages", "Command", "fields", 0, "default"], "value": 5},
        _version("main", "1.1.0"),
    ]
    report = _report(tmp_path, patch)
    assert report.version_ok
    assert "requires minor bump: OK" in report.summary()


def test_interface_added_and_removed(tmp_path: Path) -> None:
    old = _write(tmp_path / "old", [])
    new = _write(tmp_path / "new", [{"del": ["interfaces", "fixed"]}])
    reports, _ = compat.compare_paths(old, new)
    by_name = {report.name: report for report in reports}
    assert by_name["fixed"].changes[0].severity == "breaking"
    reversed_reports, _ = compat.compare_paths(new, old, ["fixed"])
    assert reversed_reports[0].changes[0].message == "interface added"
    assert reversed_reports[0].version_ok


@pytest.mark.parametrize(
    ("old", "new", "bump"),
    [
        ("1.0.0", "2.0.0", "major"),
        ("1.0.0", "1.2.0", "minor"),
        ("1.0.0", "1.0.3", "patch"),
        ("1.0.0", "1.0.0", "none"),
        ("2.0.0", "1.9.9", "downgrade"),
        ("x", "1.0.0", "none"),
    ],
)
def test_version_bump(old: str, new: str, bump: str) -> None:
    assert compat.version_bump(old, new) == bump


def test_invalid_project_gives_issues_and_no_reports(tmp_path: Path) -> None:
    old = _write(tmp_path / "old", [])
    new = _write(
        tmp_path / "new", [{"set": ["messages", "Command", "fields", 0, "default"], "value": 500}]
    )
    reports, issues = compat.compare_paths(old, new)
    assert reports == []
    assert any("SR-6" in issue.message for issue in issues)


def test_main_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    old = _write(tmp_path / "old", [])
    same = _write(tmp_path / "same", [])
    broken = _write(tmp_path / "broken", [{"del": ["messages", "Command", "fields", 1]}])
    assert compat.main([str(old), str(same)]) == 0
    assert compat.main([str(old), str(broken), "--interface", "main"]) == 1
    output = capsys.readouterr().out
    assert "VERSION BUMP TOO SMALL" in output
    assert "breaking: interface main / message Command" in output


def _command_fields(*names: str) -> dict[str, Any]:
    fields = [{"name": name, "type": "u8"} for name in names]
    return {"set": ["messages", "Command", "fields"], "value": fields}


def _point_fields(*names: str) -> dict[str, Any]:
    fields = [{"name": name, "type": "i32"} for name in names]
    return {"set": ["types", "Point", "fields"], "value": fields}


def _flag_fields(*names: str) -> dict[str, Any]:
    fields = [{"name": name, "type": "u8", "bits": 4} for name in names]
    return {"set": ["types", "Flags", "fields"], "value": fields}


def _arrays(*names: str) -> dict[str, Any]:
    fields = [{"name": name, "type": "Flags", "occurs": {"max": 2, "min": 2}} for name in names]
    return {"set": ["messages", "Command", "fields"], "value": fields}


def _nested_and_flat(inner: str, outer: str) -> list[dict[str, Any]]:
    fields = [{"name": "point", "type": "Point"}, {"name": outer, "type": "i32"}]
    return [
        _point_fields("x", inner),
        {"set": ["messages", "Command", "fields"], "value": fields},
    ]


def _between(
    tmp_path: Path, old: list[dict[str, Any]], new: list[dict[str, Any]]
) -> compat.InterfaceReport:
    before, after = _write(tmp_path / "old", old), _write(tmp_path / "new", new)
    reports, issues = compat.compare_paths(before, after, ["main"])
    assert issues == [], [str(issue) for issue in issues]
    return reports[0]


# (name, old, new, fields that are reported as moved)
MOVES: list[tuple[str, list[dict[str, Any]], list[dict[str, Any]], set[str]]] = [
    ("neighbours", [_command_fields("a", "b")], [_command_fields("b", "a")], {"a", "b"}),
    ("apart", [_command_fields("a", "b", "c")], [_command_fields("c", "b", "a")], {"a", "c"}),
    ("rotation", [_command_fields("a", "b", "c")], [_command_fields("c", "a", "b")], set("abc")),
    ("shift", [_command_fields("a", "b")], [_command_fields("b", "c")], {"b"}),
    ("nested", [_point_fields("x", "y")], [_point_fields("y", "x")], {"points[].x", "points[].y"}),
    ("bits", [_flag_fields("p", "q")], [_flag_fields("q", "p")], {"flags.p", "flags.q"}),
    ("arrays", [_arrays("a", "b")], [_arrays("b", "a")], {"a", "b"}),
    ("across", _nested_and_flat("y", "z"), _nested_and_flat("z", "y"), {"point.z", "y"}),
]


@pytest.mark.parametrize(("old", "new", "moved"), [r[1:] for r in MOVES], ids=[r[0] for r in MOVES])
def test_fields_of_one_type_that_trade_places_are_breaking(
    tmp_path: Path, old: list[dict[str, Any]], new: list[dict[str, Any]], moved: set[str]
) -> None:
    report = _between(tmp_path, old, new)
    assert report.required_bump == "major"
    found = {
        change.where.rsplit("field ", 1)[1]
        for change in report.changes
        if "moved from another position" in change.message
    }
    assert found == moved, [str(change) for change in report.changes]


def test_a_field_put_before_one_of_its_type_is_breaking_with_trailing_bytes(tmp_path: Path) -> None:
    trailing = {"set": ["interfaces", "main", "allow_trailing_bytes"], "value": True}
    report = _between(
        tmp_path, [trailing, _command_fields("a")], [trailing, _command_fields("x", "a")]
    )
    assert report.required_bump == "major"
    text = "\n".join(str(change) for change in report.changes)
    assert "field x: takes the place of a, which moved" in text
    assert "field a: moved to the end" in text


def test_genuine_renames_stay_compatible(tmp_path: Path) -> None:
    def message(name: str) -> dict[str, Any]:
        fields = [{"name": name, "type": "Point"}, {"name": "flags", "type": "Flags"}]
        return {"set": ["messages", "Command", "fields"], "value": fields}

    report = _between(
        tmp_path,
        [message("point"), _point_fields("x", "y"), _flag_fields("p", "x")],
        # `x` leaves Flags but stays in Point, so it is not the `x` of Point that moved.
        [message("place"), _point_fields("x", "z"), _flag_fields("p", "w")],
    )
    assert {change.severity for change in report.changes} == {"compatible"}, report.changes
    assert report.required_bump == "minor"


def _two_structs(
    first: tuple[str, ...], middle: str, last: tuple[str, ...], *appended: str
) -> list[dict[str, Any]]:
    """Return a Command of struct `inn`, a plain field and struct `ot`, all of them bytes."""

    def struct(names: tuple[str, ...]) -> dict[str, Any]:
        return {"fields": [{"name": name, "type": "u8"} for name in names]}

    fields = [
        {"name": "inn", "type": "In"},
        {"name": middle, "type": "u8"},
        {"name": "ot", "type": "Ot"},
        *({"name": name, "type": "u8"} for name in appended),
    ]
    return [
        {"set": ["types", "In"], "value": struct(first)},
        {"set": ["types", "Ot"], "value": struct(last)},
        {"set": ["messages", "Command", "fields"], "value": fields},
    ]


STRUCTS = _two_structs(("seq", "status"), "temp", ("aa", "bb"))
TRAILING: dict[str, Any] = {
    "set": ["interfaces", "main", "allow_trailing_bytes"],
    "value": True,
}


@pytest.mark.parametrize(
    ("new", "expected"),
    [
        (
            _two_structs(("seq", "temp"), "mode", ("aa", "bb")),
            ["field inn.temp: moved from", "field mode: takes the place of temp"],
        ),
        (
            _two_structs(("seq", "aa"), "temp", ("zz", "bb")),
            ["field inn.aa: moved from", "field ot.zz: takes the place of ot.aa"],
        ),
        (
            _two_structs(("seq", "x"), "temp", ("aa", "bb"), "status"),
            ["field inn.x: takes the place of inn.status", "field status: moved to the end"],
        ),
    ],
    ids=["out_of_a_message", "between_structs", "to_the_end"],
)
def test_a_field_that_moves_across_a_struct_boundary_is_breaking(
    tmp_path: Path, new: list[dict[str, Any]], expected: list[str]
) -> None:
    report = _between(tmp_path, [TRAILING, *STRUCTS], [TRAILING, *new])
    assert report.required_bump == "major"
    text = "\n".join(str(change) for change in report.changes)
    assert all(fragment in text for fragment in expected), text
    assert {change.severity for change in report.changes} == {"breaking"}, text


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (STRUCTS, _two_structs(("seq", "state"), "mode", ("first", "bb"))),
        (STRUCTS, _two_structs(("seq", "status"), "temp", ("aa", "bb"), "tail")),
        # `x` stays in the other struct, so it did not leave it.
        (
            _two_structs(("x", "y"), "temp", ("x", "z")),
            _two_structs(("x", "y"), "temp", ("w", "z"), "tail"),
        ),
        (STRUCTS, _two_structs(("seq", "status"), "temp", ("seq", "bb"), "status")),
    ],
    ids=["renames", "append", "common_name_left_one", "common_name_added"],
)
def test_independent_renames_and_appended_fields_stay_compatible(
    tmp_path: Path, old: list[dict[str, Any]], new: list[dict[str, Any]]
) -> None:
    report = _between(tmp_path, [TRAILING, *old], [TRAILING, *new])
    assert report.required_bump == "minor", [str(change) for change in report.changes]


def _with_header(name: str, *payload: str) -> list[dict[str, Any]]:
    field = {"name": name, "type": "u8"}
    return [
        {"insert": ["interfaces", "main", "header", "fields", 3], "value": field},
        _command_fields(*payload),
    ]


@pytest.mark.parametrize(
    ("new", "required"),
    [
        (_with_header("q", "src", "z"), "major"),
        (_with_header("q", "p", "z"), "major"),
        (_with_header("origin", "q", "z", "src"), "major"),
        (_with_header("origin", "p", "z"), "minor"),
    ],
    ids=["trade", "into_the_header", "to_the_end", "renames"],
)
def test_a_field_that_moves_between_header_and_payload_is_breaking(
    tmp_path: Path, new: list[dict[str, Any]], required: str
) -> None:
    report = _between(tmp_path, [TRAILING, *_with_header("src", "q", "z")], [TRAILING, *new])
    assert report.required_bump == required, [str(change) for change in report.changes]


def test_swapped_enum_values_are_breaking(tmp_path: Path) -> None:
    values = {"idle": 0, "run": 2, "stop": 1}
    report = _report(tmp_path, [{"set": ["enums", "Mode", "values"], "value": values}])
    assert report.required_bump == "major"


def _renamed(document: dict[str, Any], old: str, new: str) -> list[dict[str, Any]]:
    return [
        {"del": ["interfaces", old]},
        {"set": ["interfaces", new], "value": copy.deepcopy(document["interfaces"][old])},
    ]


PROJECT_MAJOR: dict[str, Any] = {"set": ["version"], "value": "2.0.0"}


def _reports(
    tmp_path: Path, old: list[dict[str, Any]], new: list[dict[str, Any]]
) -> dict[str, compat.InterfaceReport]:
    before, after = _write(tmp_path / "old", old), _write(tmp_path / "new", new)
    reports, issues = compat.compare_paths(before, after)
    assert issues == [], [str(issue) for issue in issues]
    return {report.name: report for report in reports}


def test_a_renamed_interface_is_compared_with_its_old_self(tmp_path: Path) -> None:
    patch = [
        *_renamed(BASE, "main", "serial"),
        {"set": ["messages", "Command", "fields", 0, "type"], "value": "u32"},
    ]
    reports = _reports(tmp_path, [], patch)
    assert set(reports) == {"serial", "raw", "fixed"}
    serial = reports["serial"]
    assert serial.renamed_from == "main"
    assert (serial.required_bump, serial.version_ok) == ("major", False)
    text = "\n".join(str(change) for change in serial.changes)
    assert "breaking: interface serial / message Command / field op: wire layout changed" in text
    assert "compatible: interface serial: renamed from main" in text
    assert serial.summary().startswith("interface serial (renamed from main): 1.0.0 -> 1.0.0")
    for name in ("main", "serial"):
        selected, _ = compat.compare_paths(tmp_path / "old", tmp_path / "new", [name])
        assert [report.name for report in selected] == ["serial"]


def test_a_rename_alone_is_compatible(tmp_path: Path) -> None:
    patch = [*_renamed(BASE, "main", "serial"), _version("serial", "1.1.0")]
    report = _reports(tmp_path, [], patch)["serial"]
    assert [change.severity for change in report.changes] == ["compatible"]
    assert report.version_ok


def test_an_ambiguous_rename_is_not_guessed(tmp_path: Path) -> None:
    twin = copy.deepcopy(BASE["interfaces"]["main"])
    patch = [*_renamed(BASE, "main", "left"), {"set": ["interfaces", "right"], "value": twin}]
    reports = _reports(tmp_path, [], patch)
    assert {"main", "left", "right"} <= set(reports)
    assert "perhaps renamed: left, right have the same header" in reports["main"].changes[0].message
    assert not reports["main"].version_ok


def test_two_removed_interfaces_do_not_share_one_new_name(tmp_path: Path) -> None:
    twin = copy.deepcopy(BASE["interfaces"]["main"])
    old = [{"set": ["interfaces", "second"], "value": twin}]
    new = _renamed(BASE, "main", "serial")
    reports = _reports(tmp_path, old, new)
    assert reports["main"].removed
    assert reports["second"].removed
    assert "perhaps renamed: serial has the same header" in reports["main"].changes[0].message
    assert reports["serial"].renamed_from is None


@pytest.mark.parametrize(
    ("change", "value"),
    [
        (["header", "fields", 1, "type"], "u16"),
        (["framing", "max_frame_size"], 200),
        (["messages"], ["Status", "Command"]),
    ],
)
def test_a_rename_with_another_frame_is_a_removal_the_project_version_covers(
    tmp_path: Path, change: list[str | int], value: object
) -> None:
    patch = [
        *_renamed(BASE, "main", "serial"),
        {"set": ["interfaces", "serial", *change], "value": value},
    ]
    report = _reports(tmp_path, [], patch)["main"]
    assert not report.version_ok
    assert "of the project version (1.0.0 -> 1.0.0): VERSION BUMP TOO SMALL" in report.summary()
    (tmp_path / "next").mkdir()
    assert _reports(tmp_path / "next", [], [*patch, PROJECT_MAJOR])["main"].version_ok


@pytest.mark.parametrize(
    ("old", "new", "required", "verdict"),
    [
        ("1.0.0", "2.0.0", "major", "ok"),
        ("1.0.0", "1.1.0", "major", "too small"),
        ("1.0.0", None, "major", "too small"),
        (None, None, "major", "too small"),
        (None, None, "minor", "ok"),
        (None, "1.0.0", "major", "ok"),
        ("1.0.0", "1.0.0", "none", "ok"),
    ],
)
def test_project_version_step(
    old: str | None, new: str | None, required: str, verdict: str
) -> None:
    assert compat.project_version_ok((old, new), required) is (verdict == "ok")


@pytest.mark.parametrize(
    ("old", "required", "expected"),
    [
        ("1.2.3", "major", "2.0.0"),
        ("1.2.3", "minor", "1.3.0"),
        ("1.2.3", "patch", "1.2.4"),
        (None, "major", "1.0.0"),
    ],
)
def test_the_next_version_is_the_lowest_that_passes(
    old: str | None, required: str, expected: str
) -> None:
    assert compat.next_version(old, required) == expected
    if old is not None:
        assert compat.version_bump(old, expected) == required


def test_a_failure_names_the_version_and_the_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    default = {"set": ["messages", "Command", "fields", 0, "default"], "value": 5}
    report = _report(tmp_path, [default])
    file = str(tmp_path / "new" / "project.yaml")
    advice = f"raise the `version` of interface main in {file} to 1.1.0 or higher"
    assert report.advice == f"if this is intended, {advice}"
    assert compat.main([str(tmp_path / "old"), str(tmp_path / "new")]) == 1
    assert advice in capsys.readouterr().out
    result = service.compatibility(tmp_path / "old", tmp_path / "new")
    assert advice in result.text
    assert result.data["interfaces"][1]["advice"] == report.advice
    (tmp_path / "next").mkdir()
    assert _report(tmp_path / "next", [default, _version("main", "1.1.0")]).advice is None


@pytest.mark.parametrize(
    ("old", "new", "step", "advice"),
    [
        ("1.4.0", "1.5.0", "1.4.0 -> 1.5.0", "raise the top-level `version` in {} to 2.0.0"),
        ("1.4.0", None, "1.4.0 -> none", "add a top-level `version` of 2.0.0 or higher to {}"),
        (None, None, "version not set", "add a top-level `version` to {}, for example 1.0.0"),
    ],
)
def test_a_removal_says_what_to_do_with_the_project_version(
    tmp_path: Path, old: str | None, new: str | None, step: str, advice: str
) -> None:
    def version(value: str | None) -> dict[str, Any]:
        return {"del": ["version"]} if value is None else {"set": ["version"], "value": value}

    gone = {"del": ["interfaces", "fixed"]}
    report = _reports(tmp_path, [version(old)], [gone, version(new)])["fixed"]
    assert f"of the project version ({step}): VERSION BUMP TOO SMALL" in report.summary()
    assert advice.format(tmp_path / "new" / "project.yaml") in str(report.advice)


def _byte_header(*, bits: bool) -> dict[str, Any]:
    """Return an interface without a field wider than a byte in its header."""
    extra: list[dict[str, Any]] = [{"name": "hop", "type": "u8"}]
    if bits:
        extra = [{"name": "hi", "type": "u8", "bits": 4}, {"name": "lo", "type": "u8", "bits": 4}]
    return {
        "set": ["interfaces", "fixed", "header", "fields"],
        "value": [{"name": "id", "type": "u8", "role": "message_id"}, *extra],
    }


OWN_ORDER: list[dict[str, Any]] = [
    {"set": ["messages", name, key], "value": value}
    for name in ("Status", "Command", "Blob")
    for key, value in (("endian", "big"), ("bit_order", "msb_first"))
]


@pytest.mark.parametrize("renamed", [False, True])
@pytest.mark.parametrize("path", [["interfaces", "main", "endian"], ["defaults", "endian"]])
def test_the_byte_order_of_header_and_trailer_is_compared(
    tmp_path: Path, path: list[str], *, renamed: bool
) -> None:
    patch: list[dict[str, Any]] = [{"set": path, "value": "little"}]
    patch += _renamed(BASE, "main", "serial") if renamed else []
    name = "serial" if renamed else "main"
    if renamed and path[0] == "interfaces":
        patch = [*patch[1:], {"set": ["interfaces", name, "endian"], "value": "little"}]
    reports = _reports(tmp_path, OWN_ORDER, [*OWN_ORDER, *patch])
    report = reports[name]
    assert report.renamed_from == ("main" if renamed else None)
    breaking = {str(change) for change in report.changes if change.severity == "breaking"}
    assert breaking == {
        f"breaking: interface {name} / {part}: endian big -> little"
        for part in ("header", "trailer")
    }
    assert reports["raw"].changes == [], "no header and no trailer"
    assert reports["fixed"].changes == [], "a header of one byte"


@pytest.mark.parametrize(
    ("bits", "key", "value", "expected"),
    [
        (True, "bit_order", "lsb_first", ["header: bit_order msb_first -> lsb_first"]),
        (True, "endian", "little", []),
        (False, "bit_order", "lsb_first", []),
    ],
)
def test_an_order_without_an_effect_on_the_header_is_not_reported(
    tmp_path: Path, *, bits: bool, key: str, value: str, expected: list[str]
) -> None:
    base = [*OWN_ORDER, _byte_header(bits=bits)]
    change = {"set": ["interfaces", "fixed", key], "value": value}
    report = _reports(tmp_path, base, [*base, change])["fixed"]
    assert [str(item) for item in report.changes] == [
        f"breaking: interface fixed / {text}" for text in expected
    ]


def _conditional(condition: str | None) -> dict[str, Any]:
    entry: dict[str, Any] = {"name": "Command"}
    if condition is not None:
        entry["if"] = condition
    return {"set": ["interfaces", "main", "messages", 1], "value": entry}


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        ("LIMIT == 100", "LIMIT == 1", ["breaking: interface main / message Command: removed"]),
        (None, "MAX_ITEMS > 2", ["breaking: interface main / message Command: removed [small]"]),
        ("MAX_ITEMS > 2", None, ["compatible: interface main / message Command: added [small]"]),
        ("MAX_ITEMS > 2", "MAX_ITEMS > 3", []),
        ("LIMIT == 1", "LIMIT == 2", []),
    ],
)
def test_the_condition_of_a_message_is_evaluated_per_profile(
    tmp_path: Path, old: str | None, new: str | None, expected: list[str]
) -> None:
    report = _between(tmp_path, [_conditional(old)], [_conditional(new)])
    assert [str(change) for change in report.changes] == expected


def test_the_condition_in_the_definition_of_a_message_counts(tmp_path: Path) -> None:
    gone = {"set": ["messages", "Command", "if"], "value": "MAX_ITEMS > 2"}
    changes = _reports(tmp_path, [], [gone])["main"].changes
    assert [str(change) for change in changes] == [
        "breaking: interface main / message Command: removed [small]"
    ]
    (tmp_path / "next").mkdir()
    base = _without_interfaces()
    changes = _reports(tmp_path / "next", base, [*base, gone])[LOOSE].changes
    assert [str(change) for change in changes] == ["breaking: message Command: removed [small]"]


def test_a_message_that_no_profile_sends_is_still_compared(tmp_path: Path) -> None:
    never = _conditional("LIMIT == 1")
    report = _between(tmp_path, [never], [never, WIDER])
    assert report.required_bump == "major"
    assert "field op: wire layout changed" in str(report.changes[0])


def test_an_unknown_interface_is_an_error(tmp_path: Path) -> None:
    old, new = _write(tmp_path / "old", []), _write(tmp_path / "new", [])
    reports, issues = compat.compare_paths(old, new, ["mian"])
    assert reports == []
    assert "no such interface in either version" in issues[0].message
    assert compat.main([str(old), str(new), "--interface", "mian"]) == 1


LOOSE = "messages outside compared interfaces"
WIDER: dict[str, Any] = {"set": ["messages", "Command", "fields", 0, "type"], "value": "u32"}


def _without_interfaces() -> list[dict[str, Any]]:
    return [{"del": ["interfaces"]}]


@pytest.mark.parametrize(
    ("patch", "required"),
    [
        (WIDER, "major"),
        ({"set": ["messages", "Command", "id"], "value": 7}, "major"),
        ({"set": ["defaults", "endian"], "value": "little"}, "major"),
        ({"del": ["messages", "Command"]}, "major"),
        ({"set": ["messages", "Command", "fields", 0, "default"], "value": 5}, "minor"),
        ({"set": ["messages", "Command", "description"], "value": "Text."}, "patch"),
        (
            {"set": ["messages", "Ping"], "value": {"fields": [{"name": "a", "type": "u8"}]}},
            "minor",
        ),
    ],
)
def test_messages_without_an_interface_follow_the_project_version(
    tmp_path: Path, patch: dict[str, Any], required: str
) -> None:
    base = _without_interfaces()
    reports = _reports(tmp_path, base, [*base, patch])
    assert set(reports) == {LOOSE}
    assert reports[LOOSE].required_bump == required
    assert not reports[LOOSE].version_ok
    lowest = compat.next_version("1.0.0", required)
    assert f"to {lowest} or higher" in str(reports[LOOSE].advice)
    assert compat.main([str(tmp_path / "old"), str(tmp_path / "new")]) == 1
    step = {"major": "2.0.0", "minor": "1.1.0", "patch": "1.0.1"}[required]
    (tmp_path / "next").mkdir()
    raised = [*base, patch, {"set": ["version"], "value": step}]
    assert _reports(tmp_path / "next", base, raised)[LOOSE].version_ok


def test_unchanged_messages_without_an_interface_pass(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _without_interfaces()
    old, new = _write(tmp_path / "old", base), _write(tmp_path / "new", base)
    assert compat.main([str(old), str(new)]) == 0
    assert "0 change(s), requires none bump of the project version: OK" in capsys.readouterr().out


def test_a_message_that_moves_into_a_new_interface_is_compared(tmp_path: Path) -> None:
    reports = _reports(tmp_path, _without_interfaces(), [WIDER])
    assert reports["main"].version_ok, "an added interface needs no step"
    assert "field op: wire layout changed" in str(reports[LOOSE].changes[0])
    assert not reports[LOOSE].version_ok


def test_the_messages_of_a_removed_interface_are_listed(tmp_path: Path) -> None:
    old: list[dict[str, Any]] = [{"set": ["interfaces", "fixed", "messages"], "value": ["Status"]}]
    old += [{"set": ["interfaces", "fixed", "framing", "frame_size"], "value": 200}]
    old += [{"set": ["interfaces", "main", "messages"], "value": ["Blob"]}]
    gone = {"del": ["interfaces", "fixed"]}
    status: dict[str, Any] = {
        "set": ["messages", "Status", "fields", 5, "default"],
        "value": "stop",
    }
    reports = _reports(tmp_path, old, [*old, gone])
    assert reports[LOOSE].changes == [], "Command is in no interface and did not change"
    (tmp_path / "next").mkdir()
    reports = _reports(tmp_path / "next", old, [*old, gone, status])
    assert [change.where for change in reports[LOOSE].changes] == ["message Status / field mode"]


def test_a_message_in_a_compared_interface_is_not_reported_twice(tmp_path: Path) -> None:
    assert LOOSE not in _reports(tmp_path, [], [WIDER, *_renamed(BASE, "main", "serial")])


def test_a_project_without_a_version(tmp_path: Path) -> None:
    base = [*_without_interfaces(), {"del": ["version"]}]
    default = {"set": ["messages", "Command", "fields", 0, "default"], "value": 5}
    assert _reports(tmp_path, base, [*base, default])[LOOSE].version_ok
    (tmp_path / "next").mkdir()
    report = _reports(tmp_path / "next", base, [*base, WIDER])[LOOSE]
    assert not report.version_ok
    assert report.summary().startswith(f"{LOOSE}: project version not set, 1 change(s)")
    file = tmp_path / "next" / "new" / "project.yaml"
    assert f"add a top-level `version` to {file}, for example 1.0.0" in str(report.advice)


def test_a_project_with_nothing_to_compare_says_so(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty = [*_without_interfaces(), {"del": ["messages"]}, {"del": ["vectors"]}]
    old, new = _write(tmp_path / "old", empty), _write(tmp_path / "new", empty)
    assert compat.main([str(old), str(new)]) == 0
    assert "nothing was compared" in capsys.readouterr().out
    result = service.compatibility(old, new)
    assert result.ok
    assert "nothing was compared" in result.text


def test_a_node_report_mentions_messages_it_does_not_check(tmp_path: Path) -> None:
    source = HERE / "system_fixture"
    for name in ("old", "new"):
        shutil.copytree(source, tmp_path / name)
        path = tmp_path / name / "messages" / "loose.yaml"
        path.parent.mkdir(exist_ok=True)
        kind = "u8" if name == "old" else "u16"
        path.write_text(
            "schema_version: 1\nmessages:\n  Loose:\n    fields:\n"
            f"      - {{ name: a, type: {kind} }}\n",
            encoding="utf-8",
        )
        root = tmp_path / name / "project.yaml"
        yaml = YAML()
        document = yaml.load(root.read_text("utf-8"))
        document.setdefault("include", []).append("messages/loose.yaml")
        with root.open("w", encoding="utf-8") as stream:
            yaml.dump(document, stream)
    result = service.compatibility(tmp_path / "old", tmp_path / "new", node="A")
    assert result.issues == []
    assert result.ok
    assert result.text.startswith("affects A: no\n")
    assert "not checked for A: 1 change(s) of messages outside" in result.text
    system = service.compatibility(tmp_path / "old", tmp_path / "new")
    assert not system.ok
    assert system.data["messages"]["required_bump"] == "major"
    assert system.text.splitlines()[-1] == "affected nodes: none"
