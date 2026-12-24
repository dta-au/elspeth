"""Names for the mappings whose keys ELSPETH does not own.

A record that ELSPETH both writes and reads gets a closed type. These three
names are for the rest, so that an open mapping says why it is open. The
soft-mapping census counts each in its own column, and
``config/cicd/soft-mapping-increases.yaml`` records the exact number of uses per
file, whose data it is and why its shape is not ours.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

type PluginOptions = Mapping[str, Any]
"""A plugin's options: the plugin's own config model decides the keys."""

type JsonSchemaNode = Mapping[str, Any]
"""One node of a JSON Schema document: the JSON Schema standard decides the keys."""

type UnparsedObject = Mapping[str, Any]
"""An object from outside, before it is parsed into a type of ours."""
