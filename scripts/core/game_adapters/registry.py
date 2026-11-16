"""Explicit adapter registration, independent of providers and user state."""
from pathlib import Path

from .contracts import GameAdapter

ADAPTER_FACTORIES = {
    "project_zomboid": ("project_zomboid", "ProjectZomboidAdapter"),
    "rimworld": ("rimworld", "RimWorldAdapter"),
    "endless_sky": ("endless_sky", "EndlessSkyAdapter"),
}


def resource_adapter(profile: dict | str | None) -> GameAdapter | None:
    """Return a structured resource adapter, preserving legacy workflow defaults."""
    game_id = profile if isinstance(profile, str) else (profile or {}).get("id", "")
    factory = ADAPTER_FACTORIES.get(game_id)
    if not factory:
        return None
    from importlib import import_module
    module, name = factory
    return getattr(import_module(f"{__package__}.{module}"), name)()


def get_adapter(profile: dict) -> GameAdapter:
    adapter = resource_adapter(profile)
    if adapter:
        return adapter
    from .legacy import LegacyAdapter
    return LegacyAdapter(profile)


def adapter_for_path(path: str | Path) -> GameAdapter | None:
    """Recognize only game resource directories; generic JSON remains interchange."""
    candidate = Path(path)
    parts = [part.casefold() for part in candidate.parts]
    suffix = candidate.suffix.casefold()
    if "translate" in parts and suffix in {".txt", ".json"}:
        return resource_adapter("project_zomboid")
    if suffix in {".xml", ".txt"}:
        if "languages" in parts and any(p in parts for p in ("keyed", "definjected", "strings")):
            return resource_adapter("rimworld")
        if "defs" in parts and suffix == ".xml":
            return resource_adapter("rimworld")
    # Endless Sky data trees live in a ``data`` source tree mirrored by the
    # ``zh_cn`` translation tree. The claim itself runs the same root-structure
    # probe ``discover`` uses (``_is_endless_sky_file``): a ``.txt`` under those
    # folders is an ES resource only when its first content line starts a
    # registered ES root, so an unrelated .txt stays interchange. Paths that do
    # not exist on disk cannot be probed and keep the folder-shape claim.
    if suffix == ".txt" and any(part in _ENDLESS_SKY_TREE_FOLDERS for part in parts):
        endless_sky = resource_adapter("endless_sky")
        if not candidate.is_file() or endless_sky._is_endless_sky_file(candidate):
            return endless_sky
    return None


_ENDLESS_SKY_TREE_FOLDERS = frozenset({"data", "zh_cn", "zh-cn"})


def game_capabilities(game_id: str) -> dict:
    structured = game_id in ADAPTER_FACTORIES
    csv = game_id == "surviving_mars"
    return {
        "resource_adapter": game_id if structured else ("surviving_mars_csv" if csv else "paradox"),
        "independent_translation_mod": structured or csv,
        "paradox_deployment": not (structured or csv),
        "source_cleanup": not (structured or csv),
        "runtime_verified": False if structured or csv else None,
        "coverage_kind": "recognized_resources" if structured else "localization_files",
    }
