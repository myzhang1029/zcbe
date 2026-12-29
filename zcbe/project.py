# zcbe/project.py
#
# Copyright 2019-2026 Zhang Maiyun
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""ZCBE project."""

import asyncio
import contextlib
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, TextIO, Tuple

import toml
import filelock

from .env import expandvars as expand
from .exceptions import BuildError, MappingTOMLError, ProjectTOMLError

if TYPE_CHECKING:
    from .build import Build  # pragma: no cover


_STAGES = ("configure", "make", "install")
_PRESETS = {
    "cmake": {
        "configure": ['cmake -S . -B build -DCMAKE_INSTALL_PREFIX="$ZCPREF"'],
        "make": ["cmake --build build"],
        "install": ["cmake --install build"],
        "clean": ["cmake --build build --target clean"],
    },
    "autoconf": {
        "configure": ['./configure --host="$ZCHOST" --prefix="$ZCPREF"'],
        "make": ["make"],
        "install": ["make install"],
        "clean": ["make distclean"],
    },
}


def _build_commands(build: Any) -> Tuple[Optional[List[str]], List[str]]:
    """Resolve conf.toml into ordered build and failure recovery commands."""
    if not isinstance(build, dict):
        raise ProjectTOMLError("build must be a table")
    for key in build:
        if key not in ("preset", "stages", "debug"):
            raise ProjectTOMLError(f"Unknown build option: {key}")
    debug = build.get("debug", False)
    if not isinstance(debug, bool):
        raise ProjectTOMLError("build.debug must be a boolean")
    if "stages" in build:
        if "preset" in build:
            raise ProjectTOMLError("Use either build.preset or build.stages")
        stages = build["stages"]
    else:
        preset = build.get("preset", "buildsh")
        if preset == "buildsh":
            return None, []
        if not isinstance(preset, str) or preset not in _PRESETS:
            raise ProjectTOMLError(f"Unknown build.preset: {preset}")
        stages = _PRESETS[preset]

    if not isinstance(stages, dict):
        raise ProjectTOMLError("build.stages must be a table")
    for name, commands in stages.items():
        if name not in (*_STAGES, "clean"):
            raise ProjectTOMLError(f"Unknown build stage: {name}")
        if not isinstance(commands, list) or not all(
                isinstance(cmd, str) and cmd.strip() for cmd in commands):
            raise ProjectTOMLError(
                f"build.stages.{name} must be an array of non-empty strings")
    steps = [cmd for name in _STAGES for cmd in stages.get(name, [])]
    if not steps:
        raise ProjectTOMLError("build.stages needs at least one build command")
    return steps, [] if debug else stages.get("clean", [])


class Project:
    """Represents a project (see concepts).

    Args:
        proj_dir: the directory to the project
        proj_name: the name in mapping toml of the project
        builder: used to resolve dependencies, get warner and settings
    """

    # pylint: disable=too-many-instance-attributes
    def __init__(self,
                 proj_dir: os.PathLike[Any],
                 proj_name: str,
                 builder: "Build"
                 ):
        self._proj_dir = Path(proj_dir)
        if not self._proj_dir.is_dir():
            raise MappingTOMLError(
                f'project "{proj_name}" not found at {proj_dir}')
        self._proj_name = proj_name
        self._builder = builder
        self._warner = builder.get_warner()
        self._dep_manager = builder.get_dep_manager()
        self._settings = builder.get_settings()
        self._parse_conf_toml()
        lock_path = self._settings["locks_path"] / "projects" / proj_name
        self._lock = filelock.AsyncFileLock(lock_path)

    def locate_conf_toml(self) -> Path:
        """Try to locate conf.toml.

        Possible locations:
            $ZCTOP/zcbe/{name}.zcbe/conf.toml
            ./zcbe/conf.toml
        """
        toplevel_try = Path(os.environ["ZCTOP"]) / \
            "zcbe"/(self._proj_name+".zcbe")/"conf.toml"
        if toplevel_try.exists():
            return toplevel_try
        local_try = self._proj_dir / "zcbe/conf.toml"
        if local_try.exists():
            return local_try
        raise ProjectTOMLError("conf.toml not found")

    async def solve_deps(self, depdict: Dict[str, List[str]]) -> None:
        """Solve dependencies.

        Args:
            depdict: dependency dictionary
        """
        message = "Dependency failed to build, stopping."
        # Circular dependency TODO
        # if False:
        #     say = f"Circular dependency found near {proj_name}"
        for table in depdict:
            if table == "build":
                for item in depdict[table]:
                    await self._dep_manager.check(table, item)
            elif not await self._builder.build_many(depdict[table]):
                # table != "build"
                raise BuildError(message)
            # table == "build" or build_many returned True

    def _parse_conf_toml(self) -> None:
        """Load the conf toml and set envs."""
        # Make sure of conf.toml's presence
        conf_toml = self.locate_conf_toml()
        # TOML decode the file
        cdict = toml.load(conf_toml)
        pkg = cdict["package"]
        try:
            self._package_name = pkg["name"]
            if self._package_name != self._proj_name:
                # conf.toml and mapping.toml specified different project names.
                # those config files could have been copied from elsewhere, so
                # possibly some other adaptations haven't been done
                self._warner.warn(
                    "name-mismatch",
                    f"{self._package_name} mismatches with {self._proj_name}"
                )
            self._version = pkg["ver"]
        except KeyError as err:
            raise ProjectTOMLError(
                f"Expected key `package.{err}' not found") from err
        self._depdict = cdict["deps"] if "deps" in cdict else {}
        self._envdict = cdict["env"] if "env" in cdict else {}
        self._commands, self._clean = _build_commands(cdict.get("build", {}))
        self._script = (conf_toml.parent / "build.sh").as_posix()

    def _open_log(self, stack: contextlib.ExitStack,
                  filename: Optional[str]) -> Optional[TextIO]:
        """Keep relative logs in the project without changing process cwd."""
        if filename is None:
            return None
        pth = self._proj_dir / filename.format(n=self._proj_name)
        pth.parent.mkdir(exist_ok=True, parents=True)
        # pylint: disable=unspecified-encoding # Use platform-default
        return stack.enter_context(pth.open("a"))

    async def _run_commands(self, environ: Dict[str, str]) -> Tuple[str, int]:
        """Stop on failure and preserve its status even if cleanup fails."""
        with contextlib.ExitStack() as stack:
            stdout = self._open_log(stack, self._settings["stdout"])
            stderr = self._open_log(stack, self._settings["stderr"])
            if self._commands is None:
                process = await asyncio.create_subprocess_exec(
                    "sh", "-e", self._script, cwd=self._proj_dir, env=environ,
                    stdout=stdout, stderr=stderr)
                return f"sh -e {self._script}", await process.wait()

            async def run(command: str) -> int:
                if os.name == "nt":
                    # Use the same POSIX shell syntax on Windows.
                    process = await asyncio.create_subprocess_exec(
                        "sh", "-c", command, cwd=self._proj_dir, env=environ,
                        stdout=stdout, stderr=stderr)
                else:
                    process = await asyncio.create_subprocess_shell(
                        command, cwd=self._proj_dir, env=environ,
                        stdout=stdout, stderr=stderr)
                return await process.wait()

            for command in self._commands:
                status = await run(command)
                if status:
                    for cleanup in self._clean:
                        if await run(cleanup):
                            break
                    return command, status
        return "", 0

    async def build(self) -> None:
        """Solve dependencies and build the project."""
        # Solve dependencies recursively
        await self.solve_deps(self._depdict)
        # Not infecting the environ of other projects
        # Expand sh-style variable
        environ = {**os.environ, **
                   {k: expand(self._envdict[k]) for k in self._envdict}}
        # Check if this project has already been built
        # Skip if if_rebuild is set to True
        if not self._settings["rebuild"] and \
                await self._dep_manager.check("req", self._proj_name):
            print(f"Requirement already satisfied: {self._proj_name}")
            return
        # Make sure no two build processes run in the same project
        # and limit concurrent jobs
        async with self._builder.job_semaphore:
            # Check again in case someone finished it while we were waiting
            # for the semaphore
            if not self._settings["rebuild"] and \
                    await self._dep_manager.check("req", self._proj_name):
                print(f"Requirement already satisfied: {self._proj_name}")
                return
            # Do not hold the lock while waiting for the semaphore
            async with self._lock:
                if self._settings["dryrun"]:
                    return
                print(f"Entering project {self._proj_name}")
                command, status = await self._run_commands(environ)
                self._dep_manager.add("req", self._proj_name,
                                      succeeded=status == 0)
                print(f"Leaving project {self._proj_name} with status "
                      f"{status}")
        if status:
            raise BuildError(
                f'Command "{command}" returned non-zero exit status {status}.')
