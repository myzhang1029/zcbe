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
from typing import (TYPE_CHECKING, Any, Dict, List, Optional, TextIO,
                    Tuple)

import toml
import filelock

from .env import expandvars as expand
from .exceptions import BuildError, MappingTOMLError, ProjectTOMLError
from .stages import BUILD_STAGE_ORDER, CLEAN_STAGE, parse_build_config

if TYPE_CHECKING:
    from .build import Build  # pragma: no cover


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
        self._build_stages = parse_build_config(
            cdict.get("build", {}),
            conf_toml.parent / "build.sh",
        )

    async def _get_stdout(self) -> Optional[TextIO]:
        """Get stdout after expanding {n} to self._proj_name."""
        stdout = self._settings["stdout"]
        if stdout is None:
            return None
        pth = Path(stdout.format(n=self._proj_name))
        pth.parent.mkdir(exist_ok=True, parents=True)
        # pylint: disable=unspecified-encoding # Use platform-default
        return pth.open("a")

    async def _get_stderr(self) -> Optional[TextIO]:
        """Get stderr after expanding {n} to self._proj_name."""
        stderr = self._settings["stderr"]
        if stderr is None:
            return None
        pth = Path(stderr.format(n=self._proj_name))
        pth.parent.mkdir(exist_ok=True, parents=True)
        # pylint: disable=unspecified-encoding # Use platform-default
        return pth.open("a")

    async def _run_command(
            self,
            cmd: str,
            environ: Dict[str, str],
            stdout: Optional[TextIO],
            stderr: Optional[TextIO],
    ) -> int:
        """Run a single shell command inside the project directory."""
        if self._settings["dryrun"]:
            print(f"[{self._proj_name}] (dry-run) {cmd}")
            return 0
        process = await asyncio.create_subprocess_shell(
            cmd,
            stdout=stdout,
            stderr=stderr,
            env=environ,
            cwd=self._proj_dir,
        )
        await process.wait()
        return process.returncode if process.returncode is not None else 1

    async def _run_build_stages(
            self,
            environ: Dict[str, str],
            stdout: Optional[TextIO],
            stderr: Optional[TextIO],
    ) -> Tuple[int, Optional[str]]:
        """Execute configured build stages sequentially, stopping on error."""
        for stage in BUILD_STAGE_ORDER:
            for cmd in self._build_stages.get(stage, []):
                returncode = await self._run_command(
                    cmd, environ, stdout, stderr
                )
                if returncode != 0:
                    return returncode, cmd
        return 0, None

    async def _run_clean_stage(
            self,
            environ: Dict[str, str],
            stdout: Optional[TextIO],
            stderr: Optional[TextIO],
    ) -> None:
        """Run configured clean commands after a failed build."""
        clean_cmds = self._build_stages.get(CLEAN_STAGE, [])
        if not clean_cmds:
            return
        print(f"Running clean stage for project {self._proj_name}")
        for cmd in clean_cmds:
            returncode = await self._run_command(
                cmd, environ, stdout, stderr
            )
            if returncode != 0:
                print(
                    f'Clean command "{cmd}" for project {self._proj_name} '
                    f"exited with status {returncode}"
                )
                break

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
                print(f"Entering project {self._proj_name}")
                with contextlib.ExitStack() as stack:
                    stdout = await self._get_stdout()
                    stderr = await self._get_stderr()
                    if stdout is not None:
                        stack.enter_context(stdout)
                    if stderr is not None:
                        stack.enter_context(stderr)
                    returncode, failed_cmd = await self._run_build_stages(
                        environ, stdout, stderr
                    )
                    if (returncode != 0
                            and not self._settings["dryrun"]
                            and not self._settings["debug"]):
                        await self._run_clean_stage(environ, stdout, stderr)
                print(f"Leaving project {self._proj_name} with status "
                      f"{returncode}")
        if not self._settings["dryrun"]:
            # write recipe
            self._dep_manager.add(
                "req", self._proj_name, succeeded=returncode == 0
            )
        if returncode:
            # Build failed
            # Lock is still released as no one is writing to that directory
            message = (
                f'Command "{failed_cmd}" returned non-zero exit status'
                f" {returncode}."
            )
            raise BuildError(message)
