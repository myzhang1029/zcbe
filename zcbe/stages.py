# zcbe/stages.py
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

"""Build script presets and stage configuration for ZCBE."""

import shlex
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .exceptions import ProjectTOMLError

BUILD_STAGE_ORDER: Tuple[str, ...] = ("configure", "make", "install")
CLEAN_STAGE: str = "clean"
VALID_STAGES: Tuple[str, ...] = BUILD_STAGE_ORDER + (CLEAN_STAGE,)

PRESETS: Mapping[str, Mapping[str, Tuple[str, ...]]] = {
    "autoconf": {
        "configure": ('./configure --host="$ZCHOST" --prefix="$ZCPREF"',),
        "make": ("make",),
        "install": ("make install",),
        "clean": ("make distclean",),
    },
    "cmake": {
        "configure": (
            'cmake -S . -B build -DCMAKE_INSTALL_PREFIX="$ZCPREF"',
        ),
        "make": ("cmake --build build",),
        "install": ("cmake --install build",),
        "clean": ("rm -rf build",),
    },
}


def _validate_stages(raw_stages: Any) -> Dict[str, List[str]]:
    """Validate and normalize a `[build.stages]` mapping."""
    if not isinstance(raw_stages, dict):
        raise ProjectTOMLError("`build.stages' must be a table")
    parsed: Dict[str, List[str]] = {}
    for stage, commands in raw_stages.items():
        if stage not in VALID_STAGES:
            raise ProjectTOMLError(
                f"Unknown build stage `{stage}'. "
                f"Expected one of: {', '.join(VALID_STAGES)}"
            )
        if not isinstance(commands, list) or not all(
                isinstance(cmd, str) for cmd in commands):
            raise ProjectTOMLError(
                f"`build.stages.{stage}' must be a list of command strings"
            )
        parsed[stage] = list(commands)
    return parsed


def _buildsh_command(build_sh_path: Path) -> str:
    """Construct the shell command to invoke build.sh."""
    return f"sh -e {shlex.quote(build_sh_path.as_posix())}"


def _resolve_preset(
        preset: str,
        custom_stages: Dict[str, List[str]],
        build_sh_path: Path,
) -> Dict[str, List[str]]:
    """Resolve a named preset and apply any stage overrides."""
    if preset == "buildsh":
        conflicting = [s for s in BUILD_STAGE_ORDER if s in custom_stages]
        if conflicting:
            raise ProjectTOMLError(
                'Cannot combine preset "buildsh" with custom build stages: '
                f"{', '.join(conflicting)}"
            )
        resolved: Dict[str, List[str]] = {
            "make": [_buildsh_command(build_sh_path)],
        }
        if CLEAN_STAGE in custom_stages:
            resolved[CLEAN_STAGE] = list(custom_stages[CLEAN_STAGE])
        return resolved

    if preset not in PRESETS:
        valid = ", ".join(sorted(["buildsh", *PRESETS]))
        raise ProjectTOMLError(
            f'Unknown build preset "{preset}". '
            f"Expected one of: {valid}"
        )
    resolved = {
        stage: list(cmds) for stage, cmds in PRESETS[preset].items()
    }
    resolved.update(custom_stages)
    return resolved


def parse_build_config(
        build_cfg: Any,
        build_sh_path: Path,
) -> Dict[str, List[str]]:
    """Resolve `[build]` configuration into ordered stage command lists.

    Args:
        build_cfg: Raw `[build]` table parsed from `conf.toml` (or `{}`)
        build_sh_path: Path to the project's `build.sh` script

    Returns:
        Mapping from stage name to list of shell commands.

    Raises:
        ProjectTOMLError: If the `[build]` section is malformed.
    """
    if not isinstance(build_cfg, dict):
        raise ProjectTOMLError("`build' section must be a table")

    unknown_keys = set(build_cfg) - {"preset", "stages"}
    if unknown_keys:
        bad = ", ".join(sorted(unknown_keys))
        raise ProjectTOMLError(f"Unexpected key(s) in `build': {bad}")

    preset: Optional[Any] = build_cfg.get("preset")
    if preset is not None and not isinstance(preset, str):
        raise ProjectTOMLError("`build.preset' must be a string")

    raw_stages = build_cfg.get("stages")
    custom_stages = (
        _validate_stages(raw_stages) if raw_stages is not None else {}
    )

    if preset is None and raw_stages is None:
        preset = "buildsh"

    if preset is not None:
        return _resolve_preset(preset, custom_stages, build_sh_path)

    if not any(custom_stages.get(stage) for stage in BUILD_STAGE_ORDER):
        raise ProjectTOMLError(
            "No build commands configured in `build.stages'"
        )
    return custom_stages
