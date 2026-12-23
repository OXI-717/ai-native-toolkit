"""Artifact identity is stable across private/public package renaming."""

import re

# Do not use a literal private package prefix: the public exporter rewrites it.
_SCHEMA = re.compile(r"(?:oxi-)?seo-observer\.([a-z][a-z0-9_-]*\.v[1-9][0-9]*)")


def matches_artifact_schema(value: object, expected: str) -> bool:
    """Accept either package prefix, keeping artifact kind and version exact."""
    if not isinstance(value, str):
        return False
    actual_match = _SCHEMA.fullmatch(value)
    expected_match = _SCHEMA.fullmatch(expected)
    return bool(
        actual_match
        and expected_match
        and actual_match.group(1) == expected_match.group(1)
    )
