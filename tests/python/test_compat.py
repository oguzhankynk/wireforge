import copy
from pathlib import Path
from typing import Any

import pytest
from ruamel.yaml import YAML

from wireforge import compat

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
