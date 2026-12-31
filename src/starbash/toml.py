from abc import ABC, abstractmethod
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from string import Template
from typing import Any

import tomlkit
from tomlkit.exceptions import ConvertError
from tomlkit.items import Array, Item
from tomlkit.toml_file import TOMLFile

from starbash import url

__all__ = [
    "configure_http_cache",
    "toml_from_template",
]


def configure_http_cache() -> None:
    """Keep the recipe HTTP cache fresh enough that a pushed recipe is actually seen.

    ``toml_repo``'s shared session is a ``requests_cache.CachedSession`` whose default
    ``expire_after`` is ``-1``: **never expire**.  That is harmless for the version-tagged
    URLs the standard recipes come from (a new release is a new URL), but a recipe fetched
    from a floating ``.../refs/heads/main/...`` URL - the VeraLux recipe is - would then be
    pinned to whatever was first downloaded, so a recipe fix could never reach a user
    (issue #31's fix was invisible for exactly that reason).  A short expiry revalidates
    moving refs, while ``stale_if_error=True`` keeps the offline behaviour the cache exists
    for.
    """
    from datetime import timedelta

    from toml_repo.http_client import http_session

    http_session.settings.expire_after = timedelta(minutes=5)


class AsTomlMixin(ABC):
    """Mixin to provide a .as_toml property for converting to a tomlkit Item with comment."""

    @property
    @abstractmethod
    def get_comment(self) -> str | None:
        """Human friendly comment for this field."""
        return None

    @property
    def as_toml(self) -> Item:
        """As a formatted toml node with documentation comment"""
        s = self.__str__()
        result = tomlkit.string(s)
        c = self.get_comment
        if c:
            result.comment(c)
        return result


@dataclass
class CommentedString(AsTomlMixin):
    """A string with optional comment for toml serialization."""

    value: str
    comment: str | None

    @property
    def get_comment(self) -> str | None:
        """Human friendly comment for this field."""
        return self.comment

    def __str__(self) -> str:
        return self.value


def _toml_encoder(obj: Any) -> Item:
    if isinstance(obj, AsTomlMixin):
        return obj.as_toml
    if obj is None:
        return tomlkit.string(
            "NonePlaceholder"
        )  # FIXME if we have Nones inside of dicts it would be better to just drop that key?

    raise ConvertError(f"Object of type {obj.__class__.__name__} is not TOML serializable")


tomlkit.register_encoder(_toml_encoder)


def toml_from_list(items: list[Any]) -> Array:
    """Convert a list of items to a tomlkit Array - with nice AsTomlMixin comments."""
    arr = tomlkit.array()
    for item in items:
        if isinstance(item, AsTomlMixin):
            arr.add_line(item.as_toml, comment=item.get_comment)
        elif isinstance(item, dict):
            arr.add_line(tomlkit.item(item))
        else:
            arr.add_line(item)

    arr.add_line()  # MUST add a trailing line so the closing ] is on its own line
    return arr


def toml_from_template(
    template_name: str, dest_path: Path | None = None, overrides: dict[str, Any] | None = {}
) -> tomlkit.TOMLDocument:
    """Load a TOML document from a template file.
    expand {vars} in the template using the `overrides` dictionary.

    Args:
        template_name (str): name of the template file (without .toml extension)
        dest_path (Path | None, optional): if provided, write the resulting toml to
            this path. Defaults to None.
        overrides (dict[str, Any], optional): variables to override in the template. If None, no overrides.
    """

    tomlstr = (
        resources.files("starbash")
        .joinpath(f"templates/{template_name}.toml")
        .read_text(encoding="utf-8")
    )

    if overrides is not None:
        # add default vars always available
        vars = {"PROJECT_URL": url.project}
        vars.update(overrides)
        t = Template(tomlstr)
        tomlstr = t.substitute(vars)

    toml = tomlkit.parse(tomlstr)

    if dest_path is not None:
        # create parent dirs as needed
        dest_path.parent.mkdir(parents=True, exist_ok=True)

        # write the resulting toml
        TOMLFile(dest_path).write(toml)
    return toml
