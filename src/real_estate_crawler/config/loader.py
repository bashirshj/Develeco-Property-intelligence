from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from real_estate_crawler.config.models import SourceConfig


class SourceConfigError(ValueError):
    pass


def load_source_config(path: Path) -> SourceConfig:
    try:
        data: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise SourceConfigError(f"could not read source configuration {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise SourceConfigError(f"source configuration {path} must contain a mapping")

    try:
        return SourceConfig.model_validate(data)
    except ValidationError as exc:
        raise SourceConfigError(f"invalid source configuration {path}: {exc}") from exc


def load_source_configs(directory: Path) -> dict[str, SourceConfig]:
    paths = sorted((*directory.glob("*.yaml"), *directory.glob("*.yml")))
    if not paths:
        raise SourceConfigError(f"no source configurations found in {directory}")

    sources: dict[str, SourceConfig] = {}
    for path in paths:
        source = load_source_config(path)
        if source.id in sources:
            raise SourceConfigError(f"duplicate source identifier {source.id!r} in {path}")
        sources[source.id] = source
    return sources
