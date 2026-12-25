"""Check config data against the JSON Schemas in schema/.

The schemas are plain JSON Schema, so editors and other tools can use them
too. This module only supports the keywords they use (type, enum, minimum,
maximum, properties, additionalProperties, items, $ref) so Simklarr needs no
extra dependency.
"""

import json
import os
import re
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Tuple

SCHEMA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schema")

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


class Violation(NamedTuple):
    path: str  # field path, for example "redirect_uris.simkl.active"
    message: str
    kind: str  # type, enum, range or unknown_key


def load_schema(name: str) -> dict:
    """Load schema/<name>.schema.json, where name is "settings" or "env"."""
    with open(os.path.join(SCHEMA_DIR, f"{name}.schema.json"), encoding="utf-8") as f:
        return json.load(f)


def _join(path: str, key: str) -> str:
    return f"{path}.{key}" if path else key


def _is_type(value: Any, expected: str) -> bool:
    if expected == "integer":
        # JSON Schema counts 60.0 as an integer, and the app reads it with int().
        return (isinstance(value, int) and not isinstance(value, bool)) or (
            isinstance(value, float) and value.is_integer()
        )
    return {
        "string": isinstance(value, str),
        "boolean": isinstance(value, bool),
        "object": isinstance(value, dict),
        "array": isinstance(value, list),
    }[expected]


def validate(value: Any, schema: dict, root: Optional[dict] = None, path: str = "") -> List[Violation]:
    """Return the problems in ``value``, each with its field path. Empty means valid."""
    root = root or schema
    if "$ref" in schema:
        target = root
        for part in schema["$ref"].lstrip("#/").split("/"):
            target = target[part]
        schema = {**target, **{k: v for k, v in schema.items() if k != "$ref"}}
    expected = schema.get("type")
    if expected and not _is_type(value, expected):
        return [Violation(path, f"expected {expected}", "type")]
    if "enum" in schema and value not in schema["enum"]:
        return [Violation(path, "must be one of " + ", ".join(map(str, schema["enum"])), "enum")]
    problems: List[Violation] = []
    if "minimum" in schema and value < schema["minimum"]:
        problems.append(Violation(path, f"must be at least {schema['minimum']}", "range"))
    if "maximum" in schema and value > schema["maximum"]:
        problems.append(Violation(path, f"must be at most {schema['maximum']}", "range"))
    if expected == "object":
        props = schema.get("properties", {})
        for key, item in value.items():
            if key in props:
                problems += validate(item, props[key], root, _join(path, key))
            elif schema.get("additionalProperties") is False:
                problems.append(Violation(_join(path, key), "unknown setting", "unknown_key"))
    if expected == "array" and "items" in schema:
        for index, item in enumerate(value):
            problems += validate(item, schema["items"], root, f"{path}[{index}]")
    return problems


def _coerce(raw: str, schema: dict) -> Tuple[Any, str]:
    """Turn an env string into the type the schema declares. Returns (value, error).

    Strings are kept as they are, because the app uses most of them verbatim.
    Booleans, integers and case-insensitive enums are trimmed, as the app does.
    """
    expected = schema.get("type")
    if expected in ("boolean", "integer") or schema.get("x-case-insensitive"):
        raw = raw.strip()
    if expected == "boolean":
        if raw.lower() in _TRUE:
            return True, ""
        if raw.lower() in _FALSE:
            return False, ""
        return raw, "expected true, false, 1, 0, yes, no, on or off"
    if expected == "integer":
        if re.fullmatch(r"[+-]?[0-9]+", raw):
            return int(raw), ""
        return raw, "expected a whole number"
    if "enum" in schema and schema.get("x-case-insensitive"):
        by_lower = {str(v).lower(): v for v in schema["enum"]}
        if raw.lower() in by_lower:
            return by_lower[raw.lower()], ""
    return raw, ""


def coerce_env(environ: Mapping[str, str], schema: dict) -> Tuple[Dict[str, Any], List[Violation]]:
    """Read the schema's variables from ``environ`` the way Simklarr does.

    Returns the typed values keyed by their SIMKLARR_* (or unprefixed) name, and
    the problems found. A legacy PLEXYTRACK_* name is the fallback for a
    SIMKLARR_* one, and empty values count as unset. Problems are reported under
    the variable that is actually set. Unknown SIMKLARR_* and PLEXYTRACK_* names
    are reported as typos.
    """
    legacy = schema.get("x-legacy-prefix", {})
    props = schema["properties"]
    values: Dict[str, Any] = {}
    problems: List[Violation] = []
    for name, spec in props.items():
        candidates = [name]
        if legacy and name.startswith(legacy["from"]):
            candidates.append(legacy["to"] + name[len(legacy["from"]):])
        for candidate in candidates:
            raw = environ.get(candidate)
            if raw is None or raw == "":
                continue
            value, error = _coerce(raw, spec)
            if error:
                problems.append(Violation(candidate, error, "type"))
            else:
                problems += validate(value, spec, schema, candidate)
                values[name] = value
            break
    known = set(props) | {legacy["to"] + n[len(legacy["from"]):] for n in props if legacy and n.startswith(legacy["from"])}
    for name in environ:
        if name.startswith(("SIMKLARR_", "PLEXYTRACK_")) and name not in known:
            problems.append(Violation(name, "unknown variable", "unknown_key"))
    return values, problems
