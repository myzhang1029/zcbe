"""Exercise project build stages through the CLI."""

import json
import os
from pathlib import Path

import pytest
import toml

import zcbe


@pytest.fixture
def project(tmp_path, monkeypatch):
    """Set up a mapped project without a build.sh."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "build.toml").write_text(
        '[info]\nbuild-name="test"\nprefix="local prefix"\nhostname="arm"\n')
    (tmp_path / "mapping.toml").write_text('[mapping]\npj="source dir"\n')
    src = tmp_path / "source dir"
    (src / "zcbe").mkdir(parents=True)

    def run(build, *args):
        conf = {"package": {"name": "pj", "ver": "1"},
                "env": {"TARGET": "$ZCHOST"}, "build": build}
        (src / "zcbe/conf.toml").write_text(toml.dumps(conf))
        monkeypatch.setattr("sys.argv", ["zcbe", *args, "pj"])
        return zcbe.start()

    return src, run


def test_order_and_environment(project):
    src, run = project
    stages = {"install": ["echo install"], "clean": ["echo clean"],
              "make": ["echo make"],
              "configure": ['echo "$TARGET"', "echo ok"]}
    assert run({"stages": stages}, "-o", "log/{n}") == 0
    assert Path.cwd() == src.parent
    assert (src / "log/pj").read_text().splitlines() == [
        "arm", "ok", "make", "install"]


@pytest.mark.parametrize("debug", [None, False, True])
def test_failure(project, capsys, debug):
    src, run = project
    stages = {"make": ["echo start > trace", "exit 7", "echo late >> trace"],
              "install": ["echo install >> trace"],
              "clean": ["echo clean >> trace", "exit 9", "echo late >> trace"]}
    build = {"stages": stages}
    if debug is not None:
        build["debug"] = debug
    assert run(build) == 1
    assert "exit status 7" in capsys.readouterr().err
    assert (src / "trace").read_text().splitlines() == (
        ["start"] if debug else ["start", "clean"])
    recipe = json.loads((src.parent / "local prefix/zcbe.recipe").read_text())
    assert recipe["req"]["pj"] is False


def test_dry_run(project):
    src, run = project
    assert run({"stages": {"make": ["echo built > marker"]}}, "-n") == 0
    assert not (src / "marker").exists()
    recipe = src.parent / "local prefix/zcbe.recipe"
    assert json.loads(recipe.read_text()) == {}


@pytest.mark.parametrize("build", [{}, {"preset": "buildsh"}])
def test_buildsh(project, build):
    src, run = project
    (src / "zcbe/build.sh").write_bytes(
        b"echo started > trace\nfalse\necho late >> trace\n")
    assert run(build) == 1
    assert (src / "trace").read_text().splitlines() == ["started"]


@pytest.mark.parametrize("build", [
    {"preset": "unknown"}, {"preset": "cmake", "stages": {"make": ["make"]}},
    {"stages": {"make": "make"}}, {"stages": {"make": [42]}},
    {"stages": {"mak": ["make"]}}, {"stages": {"make": [" "]}},
    {"stages": {"clean": ["make clean"]}}, {"debug": "false"},
    {"stage": {"make": ["make"]}}, {"stages": "make"},
])
def test_invalid_build(project, capsys, build):
    src, run = project
    (src / "zcbe/build.sh").write_text("echo built > marker\n")
    assert run(build) == 1
    output = capsys.readouterr()
    assert "build" in output.err
    assert "Entering project" not in output.out
    assert not (src / "marker").exists()


@pytest.mark.skipif(os.name == "nt", reason="Uses POSIX executable scripts")
@pytest.mark.parametrize("preset", ["cmake", "autoconf"])
def test_presets(project, monkeypatch, preset):
    src, run = project
    for name in ("configure", "make", "cmake"):
        tool = src / name
        tool.write_text('#!/bin/sh\necho "${0##*/} ($#) $*" >> trace\n')
        tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(src) + os.pathsep + os.environ["PATH"])
    prefix = src.parent / "local prefix"
    assert run({"preset": preset}) == 0
    assert (src / "trace").read_text().splitlines() == (
        [f"cmake (5) -S . -B build -DCMAKE_INSTALL_PREFIX={prefix}",
         "cmake (2) --build build", "cmake (2) --install build"]
        if preset == "cmake" else
        [f"configure (2) --host=arm --prefix={prefix}",
         "make (0) ", "make (1) install"])
