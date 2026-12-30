"""Tests for build presets and stages (issue #3)."""

import asyncio
import contextlib
import io
import json
import os
import stat
from copy import deepcopy
from pathlib import Path

import pytest

import zcbe
from zcbe.build import Build
from zcbe.warner import ZCBEWarner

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


@pytest.mark.parametrize("fail_clean", [False, True])
def test_shell_launch_failure(monkeypatch, fail_clean):
    """A launch error must not bypass cleanup or mask the build error."""
    buildspec = deepcopy(BS_BASE)
    buildspec["projects"][0]["conf_toml"]["build"] = {
        "stages": {
            "make": ["exit 17", "echo unexpected > later"],
            "clean": ["echo cleaned > clean", "echo done > last"],
        }
    }
    launch = (asyncio.create_subprocess_exec if os.name == "nt"
              else asyncio.create_subprocess_shell)
    failing_cmd = "echo cleaned > clean" if fail_clean else "exit 17"

    async def fail_launch(*args, **kwargs):
        if args[-1] == failing_cmd:
            raise OSError("cannot start shell")
        return await launch(*args, **kwargs)

    monkeypatch.setattr(asyncio, launch.__name__, fail_launch)
    with base_test_invocator(monkeypatch, buildspec=buildspec) as (
            skeleton, stdout, stderr):
        assert "cannot start shell" in stdout.getvalue() + stderr.getvalue()
        if fail_clean:
            assert "exit status 17" in stderr.getvalue()
        assert not (skeleton / "later").exists()
        assert (skeleton / "last").exists() == (not fail_clean)
        recipe = json.loads((skeleton / "prefix/zcbe.recipe").read_text())
        assert recipe["req"]["pj"] is False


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
                "if [ \"$FAIL_BUILD\" = \"1\" ] && [ \"$1\" = \"--build\" ] "
                "&& [ \"$#\" = 2 ]; "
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

        # A failed build should only clean generated targets.
        monkeypatch.setenv("FAIL_BUILD", "1")
        stderr2 = io.StringIO()
        monkeypatch.setattr(
            "sys.argv", ["zcbe", "-s", "-C", skeleton.as_posix(), "pj2"]
        )
        monkeypatch.setattr("sys.stderr", stderr2)
        assert zcbe.start() == 1
        assert "cmake --build build" in stderr2.getvalue()
        assert (skeleton / "build").is_dir()
        assert "cmake (4) --build build --target clean" in (
            skeleton / "cmake.log"
        ).read_text(encoding="utf-8")


@pytest.mark.parametrize("custom_clean", [False, True])
def test_cmake_failed_configure(monkeypatch, custom_clean):
    """The cached build tree may belong to a different CMake project."""
    buildspec = deepcopy(BS_BASE)
    stages = {"configure": ["exit 12"]}
    if custom_clean:
        stages["clean"] = ["echo cleaned > custom.log"]
    buildspec["projects"][0]["conf_toml"]["build"] = {
        "preset": "cmake", "stages": stages,
    }
    with base_test_invocator(monkeypatch, buildspec=buildspec) as (
            skeleton, stdout, stderr):
        assert "exit status 12" in stderr.getvalue()
        assert ("Running clean stage" in stdout.getvalue()) == custom_clean
        assert (skeleton / "custom.log").exists() == custom_clean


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


@pytest.mark.parametrize("rebuild", [False, True])
def test_recheck_recipe_after_lock(monkeypatch, rebuild):
    """Another builder can finish while this one waits for the lock."""
    buildspec = deepcopy(BS_BASE)
    buildspec["projects"][0]["conf_toml"]["build"] = {
        "stages": {"make": ["echo ran > runs"]}
    }

    async def run():
        builder = Build(".", ZCBEWarner(), if_rebuild=rebuild)
        project = builder.get_proj("pj")

        @contextlib.asynccontextmanager
        async def lock():
            builder.get_dep_manager().add("req", "pj")
            yield

        monkeypatch.setattr(project, "_lock", lock())
        await project.build()

    with skel(buildspec) as skeleton, monkeypatch.context() as cwd:
        cwd.chdir(skeleton)
        asyncio.run(run())
        assert (skeleton / "runs").exists() is rebuild


def test_concurrent_stages_isolated_cwd(monkeypatch):
    """Concurrent builds with -j 2 execute in each project's own directory."""
    buildspec = deepcopy(BS_BASE)
    buildspec["mapping_toml"] = {"mapping": {"pj": "dir_a", "pj2": "dir_b"}}
    buildspec["projects"][0]["conf_toml"]["deps"]["req"] = []
    buildspec["projects"][1]["conf_toml"]["deps"]["req"] = []
    buildspec["projects"][0]["conf_toml"]["build"] = {
        "stages": {"make": ["echo pj > here.txt"]}
    }
    buildspec["projects"][1]["conf_toml"]["build"] = {
        "stages": {"make": ["echo pj2 > here.txt"]}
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
        # Git Bash's pwd can use /tmp or /c instead of Windows paths.
        assert (skeleton / "dir_a/here.txt").read_text().strip() == "pj"
        assert (skeleton / "dir_b/here.txt").read_text().strip() == "pj2"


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
