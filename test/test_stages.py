"""Tests for build presets and stages (issue #3)."""

import io
import json
import os
import stat
from copy import deepcopy
from pathlib import Path

import pytest

import zcbe

from .test_zcbe import BS_BASE, base_test_invocator, skel


def _make_executable(path: Path, content: str) -> None:
    """Write an executable POSIX shell script to path."""
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def test_stages_order_and_no_clean_on_success(monkeypatch):
    """Stages run configure -> make -> install and skip clean on success."""
    buildspec = deepcopy(BS_BASE)
    buildspec["projects"][0]["conf_toml"]["build"] = {
        "stages": {
            "install": ["echo install1 >> order.log"],
            "configure": [
                "echo cfg1 >> order.log",
                "echo cfg2 >> order.log",
            ],
            "make": ["echo make1 >> order.log"],
            "clean": ["echo cleaned >> order.log"],
        }
    }
    with base_test_invocator(monkeypatch, buildspec=buildspec, args=["-s"]) \
            as (skeleton, _, stderr):
        assert stderr.getvalue() == ""
        assert (skeleton / "order.log").read_text(encoding="utf-8") == (
            "cfg1\ncfg2\nmake1\ninstall1\n"
        )


def test_stages_stop_on_failure_and_auto_clean(monkeypatch):
    """Any failing command halts subsequent stages and triggers clean."""
    buildspec = deepcopy(BS_BASE)
    buildspec["projects"][0]["conf_toml"]["build"] = {
        "stages": {
            "configure": [
                "echo cfg1 >> log.txt",
                "exit 42",
                "echo cfg_after_fail >> log.txt",
            ],
            "make": ["echo make_should_not_run >> log.txt"],
            "install": ["echo install_should_not_run >> log.txt"],
            "clean": [
                "echo clean1 >> log.txt",
                "echo clean2 >> log.txt",
            ],
        }
    }
    with base_test_invocator(monkeypatch, buildspec=buildspec, args=["-s"]) \
            as (skeleton, _, stderr):
        assert 'Command "exit 42" returned non-zero exit status 42.' in (
            stderr.getvalue()
        )
        assert (skeleton / "log.txt").read_text(encoding="utf-8") == (
            "cfg1\nclean1\nclean2\n"
        )
        recipe = json.loads(
            (skeleton / "prefix/zcbe.recipe").read_text(encoding="utf-8")
        )
        assert recipe["req"]["pj"] is False


def test_debug_flag_skips_clean_stage(monkeypatch):
    """Passing -d/--debug skips automatic clean stage on failure."""
    buildspec = deepcopy(BS_BASE)
    buildspec["projects"][0]["conf_toml"]["build"] = {
        "stages": {
            "make": ["echo building >> log.txt", "exit 3"],
            "clean": ["echo cleaned >> log.txt"],
        }
    }
    with base_test_invocator(
        monkeypatch, buildspec=buildspec, args=["-s", "--debug"]
    ) as (skeleton, _, stderr):
        assert 'Command "exit 3" returned non-zero exit status 3.' in (
            stderr.getvalue()
        )
        assert (skeleton / "log.txt").read_text(encoding="utf-8") == (
            "building\n"
        )


@pytest.mark.parametrize("debug", [False, True])
def test_build_toml_debug_option(monkeypatch, debug):
    """Per-project [build] debug option controls clean stage on failure."""
    buildspec = deepcopy(BS_BASE)
    buildspec["projects"][0]["conf_toml"]["build"] = {
        "debug": debug,
        "stages": {
            "make": ["echo building >> log.txt", "exit 4"],
            "clean": ["echo cleaned >> log.txt"],
        },
    }
    with base_test_invocator(monkeypatch, buildspec=buildspec, args=["-s"]) \
            as (skeleton, _, stderr):
        assert 'Command "exit 4" returned non-zero exit status 4.' in (
            stderr.getvalue()
        )
        expected = "building\n" if debug else "building\ncleaned\n"
        assert (skeleton / "log.txt").read_text(encoding="utf-8") == expected


def test_clean_failure_preserves_original_build_error(monkeypatch):
    """A failing clean command stops clean but keeps original BuildError."""
    buildspec = deepcopy(BS_BASE)
    buildspec["projects"][0]["conf_toml"]["build"] = {
        "stages": {
            "make": ["exit 7"],
            "clean": [
                "echo clean_start >> log.txt",
                "exit 9",
                "echo clean_after_fail >> log.txt",
            ],
        }
    }
    with base_test_invocator(monkeypatch, buildspec=buildspec, args=["-s"]) \
            as (skeleton, _, stderr):
        assert 'Command "exit 7" returned non-zero exit status 7.' in (
            stderr.getvalue()
        )
        assert (skeleton / "log.txt").read_text(encoding="utf-8") == (
            "clean_start\n"
        )


def test_explicit_buildsh_preset_and_clean(monkeypatch):
    """Explicit preset='buildsh' executes build.sh and supports clean."""
    buildspec = deepcopy(BS_BASE)
    buildspec["projects"][0]["conf_toml"]["build"] = {
        "preset": "buildsh",
    }
    buildspec["projects"][0]["build_sh"] = "#!/bin/sh\necho from_sh > sh.out\n"
    buildspec["projects"][1]["conf_toml"]["build"] = {
        "preset": "buildsh",
        "stages": {
            "clean": ["echo sh_cleaned > sh_clean.out"],
        },
    }
    buildspec["projects"][1]["build_sh"] = "#!/bin/sh\nexit 5\n"
    with base_test_invocator(monkeypatch, buildspec=buildspec, args=["-s"]) \
            as (skeleton, _, stderr):
        assert (skeleton / "sh.out").read_text(encoding="utf-8") == (
            "from_sh\n"
        )
        assert (skeleton / "sh_clean.out").read_text(encoding="utf-8") == (
            "sh_cleaned\n"
        )
        assert "returned non-zero exit status 5." in stderr.getvalue()


def test_build_debug_only_defaults_to_buildsh(monkeypatch):
    """[build] with only debug=true still defaults to running build.sh."""
    buildspec = deepcopy(BS_BASE)
    buildspec["projects"][0]["conf_toml"]["build"] = {"debug": True}
    buildspec["projects"][0]["build_sh"] = (
        "#!/bin/sh\necho default_sh > sh.out\n"
    )
    with base_test_invocator(monkeypatch, buildspec=buildspec, args=["-s"]) \
            as (skeleton, _, stderr):
        assert stderr.getvalue() == ""
        assert (skeleton / "sh.out").read_text(encoding="utf-8") == (
            "default_sh\n"
        )


@pytest.mark.skipif(os.name == "nt", reason="Uses POSIX executable scripts")
def test_autoconf_preset_with_spaces_in_prefix(monkeypatch):
    """preset='autoconf' quotes $ZCPREF/$ZCHOST properly even with spaces."""
    buildspec = deepcopy(BS_BASE)
    buildspec["build_toml"]["info"]["prefix"] = "local prefix"
    buildspec["projects"][0]["conf_toml"]["build"] = {"preset": "autoconf"}
    with skel(buildspec) as skeleton, monkeypatch.context() as cwd:
        cwd.chdir(skeleton)
        fake_bin = skeleton / "fakebin"
        fake_bin.mkdir()
        _make_executable(
            skeleton / "configure",
            "#!/bin/sh\necho \"configure ($#) $*\" >> \"$ZCTOP/auto.log\"\n",
        )
        _make_executable(
            fake_bin / "make",
            "#!/bin/sh\necho \"make ($#) $*\" >> \"$ZCTOP/auto.log\"\n",
        )
        monkeypatch.setenv(
            "PATH",
            f"{fake_bin.as_posix()}{os.pathsep}{os.environ.get('PATH', '')}",
        )

        stdout = io.StringIO()
        stderr = io.StringIO()
        monkeypatch.setattr(
            "sys.argv", ["zcbe", "-s", "-C", skeleton.as_posix(), "pj"]
        )
        monkeypatch.setattr("sys.stdin", io.StringIO(""))
        monkeypatch.setattr("sys.stdout", stdout)
        monkeypatch.setattr("sys.stderr", stderr)
        assert zcbe.start() == 0
        assert stderr.getvalue() == ""
        prefix = (skeleton / "local prefix").resolve().as_posix()
        assert (skeleton / "auto.log").read_text(encoding="utf-8") == (
            f"configure (2) --host=i486-linux-gnu --prefix={prefix}\n"
            "make (0) \n"
            "make (1) install\n"
        )


@pytest.mark.skipif(os.name == "nt", reason="Uses POSIX executable scripts")
def test_cmake_preset_success_and_clean_on_failure(monkeypatch):
    """preset='cmake' configures, builds, installs, and cleans on failure."""
    buildspec = deepcopy(BS_BASE)
    buildspec["build_toml"]["info"]["prefix"] = "local prefix"
    buildspec["projects"][0]["conf_toml"]["build"] = {"preset": "cmake"}
    buildspec["projects"][1]["conf_toml"]["build"] = {"preset": "cmake"}
    with skel(buildspec) as skeleton, monkeypatch.context() as cwd:
        cwd.chdir(skeleton)
        fake_bin = skeleton / "fakebin"
        fake_bin.mkdir()
        _make_executable(
            fake_bin / "cmake",
            (
                "#!/bin/sh\n"
                "echo \"cmake ($#) $*\" >> \"$ZCTOP/cmake.log\"\n"
                "if [ \"$1\" = \"-S\" ]; then mkdir -p build; fi\n"
                "if [ \"$1\" = \"-E\" ] && [ \"$2\" = \"rm\" ]; "
                "then rm -rf \"$4\"; fi\n"
                "if [ \"$FAIL_BUILD\" = \"1\" ] && [ \"$1\" = \"--build\" ]; "
                "then exit 2; fi\n"
            ),
        )
        monkeypatch.setenv(
            "PATH",
            f"{fake_bin.as_posix()}{os.pathsep}{os.environ.get('PATH', '')}",
        )

        stdout = io.StringIO()
        stderr = io.StringIO()
        monkeypatch.setattr(
            "sys.argv", ["zcbe", "-s", "-C", skeleton.as_posix(), "pj"]
        )
        monkeypatch.setattr("sys.stdin", io.StringIO(""))
        monkeypatch.setattr("sys.stdout", stdout)
        monkeypatch.setattr("sys.stderr", stderr)
        assert zcbe.start() == 0
        assert stderr.getvalue() == ""
        prefix = (skeleton / "local prefix").resolve().as_posix()
        assert (skeleton / "cmake.log").read_text(encoding="utf-8") == (
            f"cmake (5) -S . -B build -DCMAKE_INSTALL_PREFIX={prefix}\n"
            "cmake (2) --build build\n"
            "cmake (2) --install build\n"
        )
        assert (skeleton / "build").is_dir()

        # Now fail during --build and verify clean stage removes build/
        monkeypatch.setenv("FAIL_BUILD", "1")
        stderr2 = io.StringIO()
        monkeypatch.setattr(
            "sys.argv", ["zcbe", "-s", "-C", skeleton.as_posix(), "pj2"]
        )
        monkeypatch.setattr("sys.stderr", stderr2)
        assert zcbe.start() == 1
        assert "cmake --build build" in stderr2.getvalue()
        assert not (skeleton / "build").exists()
        assert "cmake (4) -E rm -rf build" in (
            skeleton / "cmake.log"
        ).read_text(encoding="utf-8")


def test_preset_with_stage_override(monkeypatch):
    """Custom [build.stages] entries override only the specified stages."""
    buildspec = deepcopy(BS_BASE)
    buildspec["projects"][0]["conf_toml"]["build"] = {
        "preset": "autoconf",
        "stages": {
            "configure": ["echo custom_cfg >> override.log"],
            "make": ["echo custom_make >> override.log"],
            "install": ["echo custom_install >> override.log"],
        },
    }
    with base_test_invocator(monkeypatch, buildspec=buildspec, args=["-s"]) \
            as (skeleton, _, stderr):
        assert stderr.getvalue() == ""
        assert (skeleton / "override.log").read_text(encoding="utf-8") == (
            "custom_cfg\ncustom_make\ncustom_install\n"
        )


def test_stages_env_shell_and_dryrun(monkeypatch):
    """Stages run in a shell with project env and respect --dry-run."""
    buildspec = deepcopy(BS_BASE)
    buildspec["projects"][0]["conf_toml"]["env"] = {"GREETING": "hello"}
    buildspec["projects"][0]["conf_toml"]["build"] = {
        "stages": {
            "make": ["echo \"$GREETING $ZCHOST\" | tr a-z A-Z > out.txt"],
        }
    }
    # First dry-run should not execute commands or create log files
    with base_test_invocator(
        monkeypatch, buildspec=buildspec, args=["-n", "-o", "dry/{n}.log"]
    ) as (skeleton, stdout, stderr):
        assert stderr.getvalue() == ""
        assert not (skeleton / "out.txt").exists()
        assert not (skeleton / "dry").exists()
        assert "(dry-run)" in stdout.getvalue()
        assert "sh -e" in stdout.getvalue()

    # Real run executes shell pipeline with expanded env
    with base_test_invocator(monkeypatch, buildspec=buildspec, args=["-s"]) \
            as (skeleton, _, stderr):
        assert stderr.getvalue() == ""
        assert (skeleton / "out.txt").read_text(encoding="utf-8") == (
            "HELLO I486-LINUX-GNU\n"
        )


def test_concurrent_stages_isolated_cwd(monkeypatch):
    """Concurrent builds with -j 2 execute in each project's own directory."""
    buildspec = deepcopy(BS_BASE)
    buildspec["mapping_toml"] = {"mapping": {"pj": "dir_a", "pj2": "dir_b"}}
    buildspec["projects"][0]["conf_toml"]["deps"]["req"] = []
    buildspec["projects"][1]["conf_toml"]["deps"]["req"] = []
    buildspec["projects"][0]["conf_toml"]["build"] = {
        "stages": {"make": ["pwd > here.txt"]}
    }
    buildspec["projects"][1]["conf_toml"]["build"] = {
        "stages": {"make": ["pwd > here.txt"]}
    }
    with skel(buildspec) as skeleton, monkeypatch.context() as cwd:
        cwd.chdir(skeleton)
        (skeleton / "dir_a").mkdir()
        (skeleton / "dir_b").mkdir()

        stdout = io.StringIO()
        stderr = io.StringIO()
        monkeypatch.setattr(
            "sys.argv",
            ["zcbe", "-s", "-j", "2", "-C", skeleton.as_posix(), "pj", "pj2"],
        )
        monkeypatch.setattr("sys.stdin", io.StringIO(""))
        monkeypatch.setattr("sys.stdout", stdout)
        monkeypatch.setattr("sys.stderr", stderr)
        assert zcbe.start() == 0
        assert stderr.getvalue() == ""
        assert Path.cwd().resolve() == skeleton.resolve()
        assert Path(
            (skeleton / "dir_a/here.txt").read_text(encoding="utf-8").strip()
        ).resolve() == (skeleton / "dir_a").resolve()
        assert Path(
            (skeleton / "dir_b/here.txt").read_text(encoding="utf-8").strip()
        ).resolve() == (skeleton / "dir_b").resolve()


def test_relative_logs_in_mapped_subdir_and_no_clean(monkeypatch):
    """Relative -o/-e logs resolve inside the mapped project directory."""
    buildspec = deepcopy(BS_BASE)
    buildspec["mapping_toml"] = {
        "mapping": {"pj": "source dir", "pj2": "source dir"}
    }
    buildspec["projects"][0]["conf_toml"]["build"] = {
        "stages": {
            "configure": ["echo cfg_out", "echo cfg_err >&2"],
            "make": ["echo make_out", "echo make_err >&2", "exit 11"],
        }
    }
    with skel(buildspec) as skeleton, monkeypatch.context() as cwd:
        cwd.chdir(skeleton)
        src = skeleton / "source dir"
        src.mkdir()
        stdout = io.StringIO()
        stderr = io.StringIO()
        monkeypatch.setattr(
            "sys.argv",
            [
                "zcbe",
                "-o",
                "logs/{n}.out",
                "-e",
                "logs/{n}.err",
                "-C",
                skeleton.as_posix(),
                "pj",
            ],
        )
        monkeypatch.setattr("sys.stdin", io.StringIO(""))
        monkeypatch.setattr("sys.stdout", stdout)
        monkeypatch.setattr("sys.stderr", stderr)
        assert zcbe.start() == 1
        assert 'Command "exit 11" returned non-zero exit status 11.' in (
            stderr.getvalue()
        )
        assert Path.cwd().resolve() == skeleton.resolve()
        assert (src / "logs/pj.out").read_text(encoding="utf-8") == (
            "cfg_out\nmake_out\n"
        )
        assert (src / "logs/pj.err").read_text(encoding="utf-8") == (
            "cfg_err\nmake_err\n"
        )


def test_windows_uses_posix_sh_for_stage_commands(monkeypatch):
    """On Windows, stage commands are invoked via `sh -c`."""
    calls = []

    class FakeProcess:
        returncode = 0

        async def wait(self):
            return 0

    async def fake_exec(*args, **kwargs):
        calls.append((args, kwargs))
        return FakeProcess()

    buildspec = deepcopy(BS_BASE)
    buildspec["projects"][0]["conf_toml"]["build"] = {
        "stages": {"make": ['echo "$ZCHOST"']}
    }
    monkeypatch.setattr("zcbe.project.sys.platform", "win32")
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)
    with skel(buildspec) as skeleton, monkeypatch.context() as cwd:
        cwd.chdir(skeleton)
        stdout = io.StringIO()
        stderr = io.StringIO()
        monkeypatch.setattr(
            "sys.argv", ["zcbe", "-s", "-C", skeleton.as_posix(), "pj"]
        )
        monkeypatch.setattr("sys.stdin", io.StringIO(""))
        monkeypatch.setattr("sys.stdout", stdout)
        monkeypatch.setattr("sys.stderr", stderr)
        assert zcbe.start() == 0
        assert stderr.getvalue() == ""
        assert len(calls) == 1
        assert calls[0][0] == ("sh", "-c", 'echo "$ZCHOST"')


def test_invalid_build_configs_raise_project_toml_error(monkeypatch):
    """Invalid [build] configurations report ProjectTOMLError cleanly."""
    bad_configs = [
        "not-a-table",
        {"preset": "nonexistent"},
        {"preset": 123},
        {"debug": "false"},
        {"debug": 1},
        {"unknown_key": "value"},
        {"stages": {"invalid_stage": ["echo hi"]}},
        {"stages": {"make": "not-a-list"}},
        {"stages": {"make": [123]}},
        {"stages": {"make": [""]}},
        {"stages": {"make": ["   "]}},
        {"stages": "not-a-table"},
        {"stages": {"clean": ["rm -rf build"]}},
        {"preset": "buildsh", "stages": {"make": ["make"]}},
        {
            "preset": "cmake",
            "stages": {"configure": [], "make": [], "install": []},
        },
    ]
    for bad in bad_configs:
        buildspec = deepcopy(BS_BASE)
        buildspec["projects"][0]["conf_toml"]["build"] = bad
        with base_test_invocator(
            monkeypatch, buildspec=buildspec, args=["-s"]
        ) as (_, _, stderr):
            assert stderr.getvalue() != "", f"Expected error for {bad}"
