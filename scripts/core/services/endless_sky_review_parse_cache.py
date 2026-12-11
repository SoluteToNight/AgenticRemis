"""Reuse review topology derived from exact source and translation bytes."""
from functools import lru_cache

from scripts.core.batch_repository import encode
from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
from scripts.core.game_adapters.endless_sky_review_units import build_review_units


@lru_cache(maxsize=16)
def _parse_source(path, raw):
    return EndlessSkyAdapter().parse_text(raw.decode("utf-8"), path)


def source_document(path):
    raw = path.read_bytes()
    parse = _parse_source if len(raw) <= 512_000 else _parse_source.__wrapped__
    return parse(path, raw)


@lru_cache(maxsize=16)
def _topology(source, target, relative, source_bytes, target_bytes):
    adapter = EndlessSkyAdapter()
    options = {"relative_path": relative}
    source_doc = adapter.parse_text(source_bytes.decode("utf-8"), source, options)
    target_doc = adapter.parse_text(target_bytes.decode("utf-8"), target, options)
    built = build_review_units(source_doc, target_doc)
    contexts = tuple((digest, encode(context).encode("utf-8"))
                     for digest, context in built["contexts"].items())
    return {unit["unit_id"]: unit for unit in built["units"]}, contexts


def validation_topology(source, target, relative, source_bytes, target_bytes):
    build = _topology if len(source_bytes) + len(target_bytes) <= 512_000 else _topology.__wrapped__
    return build(source, target, relative, source_bytes, target_bytes)
