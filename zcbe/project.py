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
import sys
from pathlib import Path
from typing import (TYPE_CHECKING, Any, Dict, List, Optional, TextIO,
                    Union)

import toml
import filelock

from .env import expandvars as expand
from .exceptions import BuildError, MappingTOMLError, ProjectTOMLError
from .stages import CLEAN_STAGE, parse_build_config

if TYPE_CHECKING:
    from .build import Build  # pragma: no cover


def _display_command(cmd: Union[str, Path]) -> str:
    """Use the same command description for previews and failures."""
    return f"sh -e {cmd.as_posix()}" if isinstance(cmd, Path) else cmd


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
        self._build_config = parse_build_config(
            cdict.get("build", {}),
            conf_toml.parent / "build.sh",
        )

    def _open_log(
            self,
            stack: contextlib.ExitStack,
            filename: Optional[str],
    ) -> Optional[TextIO]:
        """Open a log file relative to the project directory."""
        if filename is None:
            return None
        if filename == os.devnull:
            pth = Path(os.devnull)
        else:
            pth = self._proj_dir / filename.format(n=self._proj_name)
            pth.parent.mkdir(exist_ok=True, parents=True)
        # pylint: disable=unspecified-encoding # Use platform-default
        return stack.enter_context(pth.open("a"))

    async def _run_command(
            self,
            cmd: Union[str, Path],
            environ: Dict[str, str],
            stdout: Optional[TextIO],
            stderr: Optional[TextIO],
    ) -> None:
        """Run a script directly or a stage command in a POSIX shell."""
        try:
            if isinstance(cmd, str) and sys.platform != "win32":
                process = await asyncio.create_subprocess_shell(
                    cmd, stdout=stdout, stderr=stderr, env=environ,
                    cwd=self._proj_dir,
                )
            else:
                # Pass script paths as a single argument, even with spaces.
                args = (("-e", cmd.as_posix()) if isinstance(cmd, Path)
                        else ("-c", cmd))
                process = await asyncio.create_subprocess_exec(
                    "sh", *args, stdout=stdout, stderr=stderr, env=environ,
                    cwd=self._proj_dir,
                )
        except (OSError, ValueError) as err:
            raise BuildError(f"Could not launch build command: {err}") from err
        returncode = await process.wait()
        if returncode:
            raise BuildError(
                f'Command "{_display_command(cmd)}" returned non-zero '
                f"exit status {returncode}."
            )

    async def _run_clean_stage(
            self,
            environ: Dict[str, str],
            stdout: Optional[TextIO],
            stderr: Optional[TextIO],
    ) -> None:
        """Stop on the first cleanup error without masking the build error."""
        clean_cmds = self._build_config.stages.get(CLEAN_STAGE, [])
        if not clean_cmds:
            return
        print(f"Running clean stage for project {self._proj_name}")
        try:
            for cmd in clean_cmds:
                await self._run_command(cmd, environ, stdout, stderr)
        except BuildError as err:
            print(f"Clean failed for project {self._proj_name}: {err}")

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
        if self._settings["dryrun"]:
            for _, cmd in self._build_config.commands():
                print(f"[{self._proj_name}] (dry-run) {_display_command(cmd)}")
            return
        # Make sure no two build processes run in the same project
        # and limit concurrent jobs
        async with self._builder.job_semaphore:
            # Do not hold the lock while waiting for the semaphore
            async with self._lock:
                # Another process can finish while we wait for either lock.
                if not self._settings["rebuild"] and \
                        await self._dep_manager.check("req", self._proj_name):
                    print(f"Requirement already satisfied: {self._proj_name}")
                    return
                await self._build_locked(environ)

    async def _build_locked(self, environ: Dict[str, str]) -> None:
        """Run stages, cleanup and recipe updates under the project lock."""
        print(f"Entering project {self._proj_name}")
        config = self._build_config
        debug = self._settings["debug"] or config.debug
        with contextlib.ExitStack() as stack:
            stdout = self._open_log(stack, self._settings["stdout"])
            stderr = self._open_log(stack, self._settings["stderr"])
            for stage, cmd in config.commands():
                try:
                    await self._run_command(cmd, environ, stdout, stderr)
                except BuildError:
                    if not debug and (stage != "configure" or
                                      config.clean_on_configure_failure):
                        await self._run_clean_stage(environ, stdout, stderr)
                    self._dep_manager.add("req", self._proj_name,
                                          succeeded=False)
                    raise
        self._dep_manager.add("req", self._proj_name)
        print(f"Leaving project {self._proj_name} with status 0")
