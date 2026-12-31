"""The generated tests of projects without interfaces: there is no link and no frame to test."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from wireforge import generate, service, test_project

if TYPE_CHECKING:
    from collections.abc import Iterator

ROOT = Path(__file__).resolve().parents[2]
RUNTIME = ROOT / "runtime" / "include"
MESSAGES_ONLY = ROOT / "tests" / "models" / "messages_only"
WARNINGS = ("-Wall", "-Wextra", "-Wpedantic", "-Wconversion", "-Wshadow", "-Werror")
COMPILERS = [name for name in ("g++", "clang++") if shutil.which(name)]
HEAD = 'schema_version: 1\nproject: demo\nversion: "1.0.0"\nnamespace: demo\n'
ONLY_CONDITIONAL = f"""{HEAD}
defines: {{ BIG: 0 }}
messages:
  Large: {{ if: BIG > 0, fields: [{{ name: a, type: u8 }}] }}
"""
ONLY_TYPES = f"""{HEAD}
types:
  Pair: {{ fields: [{{ name: a, type: u8 }}, {{ name: b, type: u8 }}] }}
"""


def _write(directory: Path, text: str) -> Path:
    directory.mkdir()
    (directory / "project.yaml").write_text(text, encoding="utf-8")
    return directory


def _models(tmp_path: Path) -> Iterator[tuple[str, Path]]:
    yield "messages_only", MESSAGES_ONLY
    yield "demo", _write(tmp_path / "conditional", ONLY_CONDITIONAL)
    yield "demo", _write(tmp_path / "types", ONLY_TYPES)


def _compile(compiler: str, source: Path, includes: tuple[Path, ...], *arguments: str) -> None:
    command = [compiler, "-std=c++17", *WARNINGS, *arguments]
    command += [f"-I{path}" for path in includes]
    done = subprocess.run([*command, str(source)], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("compiler", COMPILERS)
def test_the_cpp_programs_compile_without_warnings(tmp_path: Path, compiler: str) -> None:
    for index, (name, model) in enumerate(_models(tmp_path)):
        output = tmp_path / f"out{index}"
        assert generate.generate(model, output, test_project.TestOptions()) == []
        tests = output / name / "generated_tests"
        for program in ("diff_harness", "fuzz_target", "selftest"):
            _compile(compiler, tests / f"{program}.cpp", (output, tests, RUNTIME), "-fsyntax-only")


@pytest.mark.skipif(not COMPILERS, reason="no C++ compiler")
def test_the_selftest_checks_the_messages(tmp_path: Path) -> None:
    assert generate.generate(MESSAGES_ONLY, tmp_path, test_project.TestOptions()) == []
    tests = tmp_path / "messages_only" / "generated_tests"
    program = tmp_path / "selftest"
    profile = ("-DEXTENDED=1", "-DWIREFORGE_PROFILE_extended")
    includes = (tmp_path, tests, RUNTIME)
    _compile(COMPILERS[0], tests / "selftest.cpp", includes, *profile, "-o", str(program))
    done = subprocess.run([str(program)], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stdout
    assert done.stdout.endswith(" 0 failures\n")
    assert not done.stdout.startswith("0 checks")


@pytest.mark.parametrize("compiler", COMPILERS)
def test_the_helpers_of_the_c_tests_compile(tmp_path: Path, compiler: str) -> None:
    options = test_project.TestOptions(language="c")
    assert generate.generate(MESSAGES_ONLY, tmp_path, options, language="c") == []
    tests = tmp_path / "messages_only" / "generated_tests"
    source = tmp_path / "handlers.cpp"
    source.write_text('#include "handlers.hpp"\n', encoding="utf-8")
    _compile(
        compiler, source, (tests,), "-fsyntax-only", f"-isystem{tmp_path}", f"-isystem{RUNTIME}"
    )
    # test_support.hpp needs GoogleTest, so only its include is checked here; the test project of
    # the model is built with the other models (quality/run_generated_tests_c.sh).
    support = (tests / "test_support.hpp").read_text(encoding="utf-8")
    assert '#include "wireforge/c/link.h"' in support


@pytest.mark.skipif(not shutil.which("cmake"), reason="run_tests needs cmake")
def test_a_project_without_tests_is_said_to_have_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run(command: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        del cwd
        text = "No tests were found!!!\n" if "--test-dir" in command else ""
        return subprocess.CompletedProcess(command, 0, "", text)

    monkeypatch.setattr(service, "_run", run)
    model = _write(tmp_path / "types", ONLY_TYPES)
    result = service.run_tests(model, tmp_path / "out", test_project.TestOptions(language="c"))
    assert result.ok, result.text
    assert result.text.endswith("nothing to test: the generated test project has no tests\n")
