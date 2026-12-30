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

from pathlib import Path
from typing import (Any, Dict, Iterator, List, Mapping, NamedTuple, Optional,
                    Tuple, Union)

from .exceptions import ProjectTOMLError

BUILD_STAGE_ORDER: Tuple[str, ...] = ("configure", "make", "install")
CLEAN_STAGE: str = "clean"
VALID_STAGES: Tuple[str, ...] = BUILD_STAGE_ORDER + (CLEAN_STAGE,)
VALID_BUILD_KEYS = frozenset({"preset", "stages", "debug"})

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
        "clean": ("cmake --build build --target clean",),
    },
}


class BuildConfig(NamedTuple):
    """Resolved build configuration for a project."""

    stages: Dict[str, List[str]]
    build_sh: Optional[Path] = None
    debug: bool = False
    clean_on_configure_failure: bool = True

    def commands(self) -> Iterator[Tuple[str, Union[str, Path]]]:
        """Yield commands in order, preserving script paths as paths."""
        if self.build_sh is not None:
            yield "buildsh", self.build_sh
            return
        for stage in BUILD_STAGE_ORDER:
            for command in self.stages.get(stage, []):
                yield stage, command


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
                isinstance(cmd, str) and cmd.strip() for cmd in commands):
            raise ProjectTOMLError(
                f"`build.stages.{stage}' must be a list of "
                "non-empty command strings"
            )
        parsed[stage] = list(commands)
    return parsed


def _ensure_has_build_commands(stages: Mapping[str, List[str]]) -> None:
    """Ensure at least one build stage contains a command."""
    if not any(stages.get(stage) for stage in BUILD_STAGE_ORDER):
        raise ProjectTOMLError(
            "No build commands configured in `build.stages'"
        )


def _resolve_preset(
        preset: str,
        custom_stages: Dict[str, List[str]],
        build_sh_path: Path,
        debug: bool,
) -> BuildConfig:
    """Resolve a named preset and apply any stage overrides."""
    if preset == "buildsh":
        conflicting = [s for s in BUILD_STAGE_ORDER if s in custom_stages]
        if conflicting:
            raise ProjectTOMLError(
                'Cannot combine preset "buildsh" with custom build stages: '
                f"{', '.join(conflicting)}"
            )
        stages: Dict[str, List[str]] = {}
        if CLEAN_STAGE in custom_stages:
            stages[CLEAN_STAGE] = list(custom_stages[CLEAN_STAGE])
        return BuildConfig(stages=stages, build_sh=build_sh_path, debug=debug)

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
    _ensure_has_build_commands(resolved)
    # A failed CMake configure may leave another project's cache in build/.
    return BuildConfig(
        stages=resolved, debug=debug,
        clean_on_configure_failure=(
            preset != "cmake" or CLEAN_STAGE in custom_stages
        ),
    )


def parse_build_config(
        build_cfg: Any,
        build_sh_path: Path,
) -> BuildConfig:
    """Resolve `[build]` configuration into a `BuildConfig`.

    Args:
        build_cfg: Raw `[build]` table parsed from `conf.toml` (or `{}`)
        build_sh_path: Path to the project's `build.sh` script

    Returns:
        Resolved `BuildConfig` with stage commands, optional `build.sh` path,
        and per-project debug flag.

    Raises:
        ProjectTOMLError: If the `[build]` section is malformed.
    """
    if not isinstance(build_cfg, dict):
        raise ProjectTOMLError("`build' section must be a table")

    unknown_keys = set(build_cfg) - VALID_BUILD_KEYS
    if unknown_keys:
        bad = ", ".join(sorted(unknown_keys))
        raise ProjectTOMLError(f"Unexpected key(s) in `build': {bad}")

    debug = build_cfg.get("debug", False)
    if not isinstance(debug, bool):
        raise ProjectTOMLError("`build.debug' must be a boolean")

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
        return _resolve_preset(preset, custom_stages, build_sh_path, debug)

    _ensure_has_build_commands(custom_stages)
    return BuildConfig(stages=custom_stages, debug=debug)
