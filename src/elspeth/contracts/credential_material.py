"""Credential-material classification for ELSPETH control-plane boundaries.

This detector defines a finite, versioned product boundary.  It recognizes
declared credential fields, a closed set of credential token shapes, private
keys, and credentials embedded in HTTP URLs.  It does not decode arbitrary
base64, hex, compressed, encrypted, or cross-field content and is not a
general-purpose DLP system.

One set serves every consumer: refusing at an authoring or model-output
boundary, audit scrubbing, redaction, withholding and engine evidence checks.
The set names known credential formats. The words around a value and shapes
of personal data play no part in it.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Set
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final, Literal, NamedTuple, cast
from urllib.parse import ParseResult, parse_qs, urlparse

from elspeth.contracts.trust_boundary import trust_boundary
from elspeth.contracts.url import SENSITIVE_PARAMS

CREDENTIAL_DETECTOR_VERSION: Final[str] = "4"
REDACTED_CREDENTIAL_TEXT: Final[str] = "<redacted-secret>"

CredentialCategory = Literal[
    "credential_field",
    "token_shape",
    "private_key",
    "credential_url",
    "sensitive_url_parameter",
    "traversal_limit",
    "unsupported_value",
]
CredentialLocation = Literal["root", "mapping_key", "mapping_value", "sequence_item", "traversal_boundary"]
# Which traversal limit stopped a scan. Set exactly when the category is
# ``traversal_limit``; everything after a limit goes unscanned.
CredentialScanBound = Literal["depth", "nodes", "width", "string_bytes", "reference_bytes"]
CredentialMatchWord = Literal["starting", "containing"]
CredentialTextAuthor = Literal["user", "model"]
CredentialTextPlace = Literal["message", "file", "tool_call", "stored_history", "content"]

SECRET_FIELD_NAMES: Final[frozenset[str]] = frozenset(
    {
        "api_key",
        "apikey",
        "access_token",
        "aws_access_key_id",
        "authorization",
        "auth_cookie",
        "auth_token",
        "bearer_token",
        "client_secret",
        "connection_string",
        "conn_string",
        "credential",
        "credentials",
        "id_token",
        "password",
        "passwd",
        "private_key",
        "proxy_authorization",
        "refresh_token",
        "sas_token",
        "secret",
        "secret_key",
        "session_token",
        "token",
        "x_api_key",
        "x_auth_token",
    }
)
SECRET_FIELD_SUFFIXES: Final[tuple[str, ...]] = (
    "_secret",
    "_key",
    "_token",
    "_password",
    "_credential",
    "_connection_string",
)
STRUCTURAL_FIELD_EXEMPTIONS: Final[frozenset[str]] = frozenset({"data_key", "alternate_key"})
_NORMALIZED_STRUCTURAL_FIELD_EXEMPTIONS = frozenset(name.replace("_", "").replace("-", "") for name in STRUCTURAL_FIELD_EXEMPTIONS)
_EXACT_ENV_VAR_REF_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_SECRET_REFERENCE_NAME_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_SECRET_REFERENCE_NAME_MAX_BYTES = 256
_URL_PARSE_ERROR: Final[Literal["invalid-url"]] = "invalid-url"


class CredentialPattern(NamedTuple):
    """One maker-marked credential format and its candidate-free description.

    A tuple type, because the runtime VAL manifest reaches the whole table
    below from every redaction caller. It records a tuple's values, but would
    hash every method of an object again for each row and caller.
    """

    name: str
    pattern: re.Pattern[str]
    marker: str
    kind: str
    match_word: CredentialMatchWord = "starting"


_WRITTEN_BLANK_BOUNDARY = r"(?<=\\[nrt])"
_LEFT_TOKEN_BOUNDARY = rf"(?:(?<![A-Za-z0-9_-])|{_WRITTEN_BLANK_BOUNDARY})"
_LEFT_ALNUM_BOUNDARY = rf"(?:(?<![A-Za-z0-9])|{_WRITTEN_BLANK_BOUNDARY})"
_LEFT_AZURE_AD_BOUNDARY = rf"(?:(?<![A-Za-z0-9_~.-])|{_WRITTEN_BLANK_BOUNDARY})"
_RIGHT_ALNUM_BOUNDARY = r"(?![A-Za-z0-9])"
_RIGHT_TOKEN_BOUNDARY = r"(?![A-Za-z0-9_-])"
_OPENAI_KEY_BODY = r"[A-Za-z0-9_-]{20,}T3BlbkFJ[A-Za-z0-9_-]{20,}"
_WEB_TOKEN_BODY = r"eyJ[A-Za-z0-9_-]{14,}\.eyJ[A-Za-z0-9_-]{14,}\.[A-Za-z0-9_-]+"
_SLACK_GROUPS = r"[0-9]+-[0-9]+(?:-[A-Za-z0-9]+)+"
_SLACK_APP_BODY = r"[0-9]-[A-Za-z0-9]+-[0-9]+-[A-Za-z0-9]+"


def _pattern(
    name: str,
    body: str,
    marker: str,
    kind: str,
    match_word: CredentialMatchWord = "starting",
    *,
    left_boundary: str = _LEFT_TOKEN_BOUNDARY,
    right_boundary: str = "",
    flags: int = 0,
) -> CredentialPattern:
    return CredentialPattern(name, re.compile(f"{left_boundary}{body}{right_boundary}", flags), marker, kind, match_word)


# Every free-text entry has a maker-chosen marker plus that maker's character
# and length shape. The left boundary keeps a marker inside an ordinary word
# (for example ``desk-``) from becoming a match.
CREDENTIAL_PATTERNS: Final[tuple[CredentialPattern, ...]] = (
    _pattern("openai_project_key", rf"sk-proj-{_OPENAI_KEY_BODY}", "sk-proj-", "OpenAI API key"),
    _pattern("openai_service_account_key", rf"sk-svcacct-{_OPENAI_KEY_BODY}", "sk-svcacct-", "OpenAI API key"),
    _pattern("openai_service_key", rf"sk-service-{_OPENAI_KEY_BODY}", "sk-service-", "OpenAI API key"),
    _pattern("openai_admin_key", rf"sk-admin-{_OPENAI_KEY_BODY}", "sk-admin-", "OpenAI API key"),
    _pattern(
        "api_key",
        rf"sk-(?:{_OPENAI_KEY_BODY}|(?:(?:[a-z0-9]{{32}}|[A-Za-z0-9]{{48}}){_RIGHT_TOKEN_BOUNDARY}))",
        "sk-",
        "API key",
    ),
    _pattern(
        "langfuse_secret_key",
        r"sk-lf-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
        "sk-lf-",
        "Langfuse secret key",
    ),
    _pattern(
        "anthropic_api_key",
        r"sk-ant-api03-[A-Za-z0-9_-]{93}AA",
        "sk-ant-api03-",
        "Anthropic API key",
        right_boundary=_RIGHT_ALNUM_BOUNDARY,
    ),
    _pattern(
        "anthropic_admin_key",
        r"sk-ant-admin01-[A-Za-z0-9_-]{93}AA",
        "sk-ant-admin01-",
        "Anthropic admin key",
        right_boundary=_RIGHT_ALNUM_BOUNDARY,
    ),
    _pattern(
        "anthropic_token",
        r"sk-ant-[A-Za-z0-9]{2,}-[A-Za-z0-9_-]{80,}",
        "sk-ant-",
        "Anthropic token",
    ),
    _pattern(
        "openrouter_key",
        r"sk-or-v1-[A-Za-z0-9]{40,}",
        "sk-or-v1-",
        "OpenRouter API key",
    ),
    _pattern("github_server_token", rf"ghs_[0-9]+_{_WEB_TOKEN_BODY}", "ghs_", "GitHub server token"),
    _pattern(
        "github_fine_grained_pat",
        r"github_pat_[A-Za-z0-9_]{82,}",
        "github_pat_",
        "GitHub fine-grained token",
    ),
    *(
        _pattern(
            f"github_{prefix}_token",
            rf"{prefix}_[A-Za-z0-9]{{36,}}",
            f"{prefix}_",
            "GitHub token",
        )
        for prefix in ("ghp", "gho", "ghu", "ghs", "ghr")
    ),
    _pattern(
        "google_api_key",
        r"AIza[0-9A-Za-z_-]{35}",
        "AIza",
        "Google API key",
        right_boundary=_RIGHT_ALNUM_BOUNDARY,
    ),
    *(
        _pattern(
            f"aws_{prefix.lower()}_access_key",
            rf"{prefix}[A-Z0-9]{{16}}",
            prefix,
            "AWS access key ID",
            right_boundary=_RIGHT_ALNUM_BOUNDARY,
        )
        for prefix in ("AKIA", "ASIA", "ABIA", "ACCA")
    ),
    _pattern("slack_extended_app_token", rf"xoxe\.xapp-{_SLACK_APP_BODY}", "xoxe.xapp-", "Slack app token"),
    _pattern("slack_app_token", rf"xapp-{_SLACK_APP_BODY}", "xapp-", "Slack app token"),
    _pattern("slack_workflow_token", rf"xwfp-{_SLACK_GROUPS}", "xwfp-", "Slack workflow token"),
    _pattern(
        "slack_bot_token",
        r"(?:xoxb-[0-9]{8,14}-(?:[0-9]{10,13}-)?[A-Za-z0-9]{18,}|xoxe\.xoxb-[0-9]+-[A-Za-z0-9]{80,})",
        "xoxb-",
        "Slack bot token",
    ),
    _pattern(
        "slack_user_token",
        r"(?:xoxp-[0-9]+-[A-Za-z0-9-]{10,}|xoxe\.xoxp-[0-9]+-[A-Za-z0-9]{80,})",
        "xoxp-",
        "Slack user token",
    ),
    _pattern(
        "slack_workspace_token",
        r"xoxa-[0-9]+-[A-Za-z0-9-]{10,}",
        "xoxa-",
        "Slack workspace token",
    ),
    _pattern(
        "slack_refresh_token",
        r"xoxr-[0-9]+-[A-Za-z0-9-]{10,}",
        "xoxr-",
        "Slack workspace refresh token",
    ),
    _pattern(
        "slack_xoxe_token",
        r"xoxe-(?:(?:[0-9]{10,13}-){3}[A-Za-z0-9-]{28,}|[0-9]+-[A-Za-z0-9-]{80,})",
        "xoxe-",
        "Slack refresh token",
    ),
    _pattern("oauth_web_token", _WEB_TOKEN_BODY, "eyJ", "OAuth web token"),
    _pattern(
        "azure_storage_key",
        r"[A-Za-z0-9+/]{76}\+ASt[A-Za-z0-9+/]{5}[AQgw]==",
        "+ASt",
        "Azure Storage key",
        "containing",
        right_boundary=_RIGHT_ALNUM_BOUNDARY,
    ),
    _pattern(
        "azure_function_key",
        r"[A-Za-z0-9_-]{44}AzFu[A-Za-z0-9_-]{5}[AQgw]==",
        "AzFu",
        "Azure Functions key",
        "containing",
        right_boundary=_RIGHT_ALNUM_BOUNDARY,
    ),
    _pattern(
        "azure_cosmos_key",
        r"[A-Za-z0-9+/]{76}ACDb[A-Za-z0-9+/]{5}[AQgw]==",
        "ACDb",
        "Azure Cosmos DB key",
        "containing",
        right_boundary=_RIGHT_ALNUM_BOUNDARY,
    ),
    _pattern(
        "azure_batch_key",
        r"[A-Za-z0-9+/]{76}\+ABa[A-Za-z0-9+/]{5}[AQgw]==",
        "+ABa",
        "Azure Batch key",
        "containing",
        right_boundary=_RIGHT_ALNUM_BOUNDARY,
    ),
    _pattern(
        "azure_service_bus_key",
        r"[A-Za-z0-9+/]{33}\+ASb[A-P][A-Za-z0-9+/]{5}=",
        "+ASb",
        "Azure Service Bus key",
        "containing",
        right_boundary=_RIGHT_ALNUM_BOUNDARY,
    ),
    _pattern(
        "azure_event_hubs_key",
        r"[A-Za-z0-9+/]{33}\+AEh[A-P][A-Za-z0-9+/]{5}=",
        "+AEh",
        "Azure Event Hubs key",
        "containing",
        right_boundary=_RIGHT_ALNUM_BOUNDARY,
    ),
    _pattern(
        "azure_search_key",
        r"[A-Za-z0-9]{42}AzSe[A-D][A-Za-z0-9]{5}",
        "AzSe",
        "Azure AI Search key",
        "containing",
        left_boundary=_LEFT_ALNUM_BOUNDARY,
        right_boundary=_RIGHT_ALNUM_BOUNDARY,
    ),
    _pattern(
        "azure_container_registry_key",
        r"[A-Za-z0-9+/]{42}\+ACR[A-Za-z0-9][A-Za-z0-9+/]{5}",
        "+ACR",
        "Azure Container Registry key",
        "containing",
        right_boundary=_RIGHT_ALNUM_BOUNDARY,
    ),
    _pattern(
        "azure_ad_client_secret",
        r"[A-Za-z0-9_~.-]{3}[0-9]Q~[A-Za-z0-9_~.-]{31,34}",
        "Q~",
        "Azure AD client secret",
        "containing",
        left_boundary=_LEFT_AZURE_AD_BOUNDARY,
        right_boundary=_RIGHT_ALNUM_BOUNDARY,
    ),
    _pattern(
        "authorization_bearer",
        r"""(?:(?:Proxy-)?Authorization\\*["']?\s*:\s*\\*["']?)Bearer\s+[A-Za-z0-9._~+/=-]{20,}""",
        "Authorization: Bearer",
        "Authorization bearer credential",
        "containing",
        flags=re.IGNORECASE,
    ),
)


_PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
_PRIVATE_KEY_PATTERN = CredentialPattern(
    "private_key",
    _PRIVATE_KEY_RE,
    "-----BEGIN … PRIVATE KEY-----",
    "private key",
    "containing",
)
_HTTP_URL_CANDIDATE_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
# Userinfo in http(s) text the URL parser rejects: the parsed path's
# ``username is not None`` rule, applied to the raw text.
_UNPARSED_URL_USERINFO_RE = re.compile(r"https?://[^\s/?#@]*@", re.IGNORECASE)
# A rejected address such as host:[port]/path@version cannot be told apart from
# a login and is hidden in stored text, the safe side.
_UNPARSED_URL_LOGIN_RE = re.compile(r"https?://[^\s/?#@:\[\]]*:[^\s@]*@", re.IGNORECASE)
# A database address with a password before the host. The scheme may name its
# driver ("postgresql+psycopg"); a Redis address needs no user. Neither part
# runs over a double quote, which an address writes as %22: in JSON text the
# next field is not part of the address.
_CREDENTIAL_URL_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r'(?:postgres(?:ql)?|mysql|mariadb|mongodb|mssql|amqps?)(?:\+[a-z0-9_]+)?://[^:/\s"]+:[^@/\s"]+@', re.IGNORECASE),
    re.compile(r'rediss?(?:\+[a-z0-9_]+)?://[^:/\s"]*:[^@/\s"]+@', re.IGNORECASE),
)
_CREDENTIAL_URL_REDACTION_MARKER = "<redacted-sensitive:credential_url>"
_CREDENTIAL_URL_ADDRESS_REST_RE = re.compile(re.escape(_CREDENTIAL_URL_REDACTION_MARKER) + r"([^\s'\"<>]*)")


@dataclass(frozen=True, slots=True)
class CredentialTraversalPolicy:
    """Explicit resource and reference policy for one detector traversal."""

    env_ref_names: Collection[str] = frozenset()
    additional_credential_fields: Collection[str] = frozenset()
    max_depth: int = 32
    max_nodes: int = 4096
    max_width: int = 512
    max_string_bytes: int = 262_144


@dataclass(frozen=True, slots=True)
class CredentialMaterialFinding:
    """Value-free evidence returned by the credential detector."""

    category: CredentialCategory
    location: CredentialLocation
    detector_version: str = CREDENTIAL_DETECTOR_VERSION
    bound: CredentialScanBound | None = None
    signature: str | None = None
    kind: str | None = None
    match_word: CredentialMatchWord | None = None
    line: int | None = None
    field_name: str | None = None
    field_suffix: str | None = None
    pattern_name: str | None = None

    def __post_init__(self) -> None:
        if (self.bound is None) == (self.category == "traversal_limit"):
            raise ValueError("A credential finding names a bound exactly when it is a traversal limit")
        if (self.signature is None) != (self.match_word is None):
            raise ValueError("A credential finding pairs its fixed signature and match word")
        if self.line is not None and self.line < 1:
            raise ValueError("A credential finding line must be positive")
        if self.field_name is not None and self.field_suffix is not None:
            raise ValueError("A credential finding names either a closed field or a closed suffix")


@dataclass(frozen=True, slots=True)
class CredentialRefusalCopy:
    """One consistent refusal split for full-detail and progress surfaces."""

    detail: str
    headline: str
    next_step: str


def credential_refusal_copy(
    finding: CredentialMaterialFinding,
    *,
    author: CredentialTextAuthor,
    stopped_before_model: bool,
    place: CredentialTextPlace = "message",
) -> CredentialRefusalCopy:
    """Build candidate-free refusal text from fixed detector metadata."""
    if finding.signature is not None:
        assert finding.match_word is not None
        kind = finding.kind or "secret key"
        relation = "starting with" if finding.match_word == "starting" else "containing"
        description = f'text {relation} "{finding.signature}" ({kind})'
    elif finding.field_name is not None:
        description = f'{finding.kind or "secret value"} in field "{finding.field_name}"'
    elif finding.field_suffix is not None:
        description = f'{finding.kind or "secret value"} in a field ending in "{finding.field_suffix}"'
    else:
        description = finding.kind or "a recognized secret key"
    if finding.line is not None:
        description += f", in line {finding.line}"

    if author == "model":
        headline = f"The model's answer seems to contain a secret key: {description}, so it was blocked."
        next_step = "Please try again. If this keeps happening and no key is involved, please contact your administrator."
    else:
        subject = {
            "message": "Your message",
            "file": "This file",
            "tool_call": "The tool call",
            "stored_history": "Stored session history",
            "content": "This content",
        }[place]
        headline = f"{subject} seems to contain a secret key: {description}."
        outcome = "It was not sent to the model." if place == "message" and stopped_before_model else "It was stopped."
        if place == "message":
            guidance = "Please remove the key and store it under Secrets instead. If this is not a key, please contact your administrator."
        elif place == "tool_call":
            guidance = "Please remove the key and try again. If this is not a key, please contact your administrator."
        elif place == "stored_history":
            guidance = (
                "Please remove the key and try again. If you can't find or remove it, start a new session. "
                "If this is not a key, please contact your administrator."
            )
        else:
            guidance = "Please remove the key. If this is not a key, please contact your administrator."
        next_step = f"{outcome} {guidance}"
    return CredentialRefusalCopy(f"{headline} {next_step}", headline, next_step)


@dataclass(frozen=True, slots=True)
class _DetectedMaterial:
    category: CredentialCategory
    pattern: CredentialPattern | None = None
    line: int | None = None
    field_name: str | None = None
    field_suffix: str | None = None
    kind: str | None = None

    def finding(self, location: CredentialLocation, *, field_name: str | None = None) -> CredentialMaterialFinding:
        pattern = self.pattern
        return CredentialMaterialFinding(
            self.category,
            location,
            signature=pattern.marker if pattern is not None else None,
            kind=pattern.kind if pattern is not None else self.kind,
            match_word=pattern.match_word if pattern is not None else None,
            line=self.line,
            field_name=self.field_name or field_name,
            field_suffix=self.field_suffix,
            pattern_name=pattern.name if pattern is not None else None,
        )


DEFAULT_CREDENTIAL_TRAVERSAL_POLICY: Final[CredentialTraversalPolicy] = CredentialTraversalPolicy()


def is_secret_field(field_name: str, additional_fields: Collection[str] = frozenset()) -> bool:
    """Return whether ``field_name`` is in the closed credential vocabulary."""
    field, suffix = _credential_field_evidence(field_name, additional_fields)
    return field is not None or suffix is not None


def _credential_field_evidence(field_name: str, additional_fields: Collection[str]) -> tuple[str | None, str | None]:
    """Return only field evidence drawn from a closed owned vocabulary."""
    normalized = field_name.lower()
    compact = normalized.replace("_", "").replace("-", "")
    if compact in _NORMALIZED_STRUCTURAL_FIELD_EXEMPTIONS:
        return None, None
    declared = next((field for field in additional_fields if normalized == field.lower()), None)
    if declared is not None:
        return declared, None
    separator_normalized = normalized.replace("-", "_")
    if separator_normalized in SECRET_FIELD_NAMES:
        return separator_normalized, None
    known = next((field for field in SECRET_FIELD_NAMES if compact == field.replace("_", "")), None)
    if known is not None:
        return known, None
    suffix = next((ending for ending in SECRET_FIELD_SUFFIXES if separator_normalized.endswith(ending)), None)
    return None, suffix


def find_credential_material(
    value: Any,
    policy: CredentialTraversalPolicy = DEFAULT_CREDENTIAL_TRAVERSAL_POLICY,
) -> CredentialMaterialFinding | None:
    """Return the first value-free credential finding in a bounded tree.

    Mappings, lists, and tuples form the admitted control-tree vocabulary.
    Exact managed-reference markers and declared exact environment references
    are allowed only as complete values under credential fields.
    """
    state = _TraversalState(policy=policy, active_ids=set())
    return _find(value, state=state, depth=0, location="root", credential_parent=False, field_name=None)


@dataclass(slots=True)
class _TraversalState:
    policy: CredentialTraversalPolicy
    active_ids: set[int]
    nodes: int = 0


def _find(
    value: Any,
    *,
    state: _TraversalState,
    depth: int,
    location: CredentialLocation,
    credential_parent: bool,
    field_name: str | None,
) -> CredentialMaterialFinding | None:
    state.nodes += 1
    if depth > state.policy.max_depth:
        return _limit("depth")
    if state.nodes > state.policy.max_nodes:
        return _limit("nodes")
    if credential_parent:
        if _is_empty(value):
            return None
        reference_finding = _allowed_reference_finding(value, state.policy)
        if reference_finding is not False:
            return reference_finding
        assert field_name is not None
        safe_field, safe_suffix = _credential_field_evidence(field_name, state.policy.additional_credential_fields)
        return CredentialMaterialFinding(
            "credential_field",
            location,
            field_name=safe_field,
            field_suffix=safe_suffix,
            kind="secret value",
        )
    if type(value) is str:
        if len(value.encode("utf-8", errors="replace")) > state.policy.max_string_bytes:
            return _limit("string_bytes")
        detected = _classify_string(value)
        return detected.finding(location, field_name=field_name) if detected is not None else None
    if value is None or type(value) in (bool, int, float):
        return None
    if type(value) in (dict, MappingProxyType):
        if len(value) > state.policy.max_width:
            return _limit("width")
        object_id = id(value)
        if object_id in state.active_ids:
            return CredentialMaterialFinding("unsupported_value", "traversal_boundary")
        state.active_ids.add(object_id)
        try:
            for key, child in value.items():
                if type(key) is not str:
                    return CredentialMaterialFinding("unsupported_value", "mapping_key")
                if len(key.encode("utf-8", errors="replace")) > state.policy.max_string_bytes:
                    return _limit("string_bytes")
                key_detected = _classify_string(key)
                if key_detected is not None:
                    return key_detected.finding("mapping_key")
                finding = _find(
                    child,
                    state=state,
                    depth=depth + 1,
                    location="mapping_value",
                    credential_parent=is_secret_field(key, state.policy.additional_credential_fields),
                    field_name=key,
                )
                if finding is not None:
                    return finding
        finally:
            state.active_ids.remove(object_id)
        return None
    if type(value) in (list, tuple):
        if len(value) > state.policy.max_width:
            return _limit("width")
        object_id = id(value)
        if object_id in state.active_ids:
            return CredentialMaterialFinding("unsupported_value", "traversal_boundary")
        state.active_ids.add(object_id)
        try:
            for child in value:
                finding = _find(
                    child,
                    state=state,
                    depth=depth + 1,
                    location="sequence_item",
                    credential_parent=False,
                    field_name=None,
                )
                if finding is not None:
                    return finding
        finally:
            state.active_ids.remove(object_id)
        return None
    return CredentialMaterialFinding("unsupported_value", location)


# A match refuses; a traversal limit or an unsupported value does not.
CREDENTIAL_MATCH_CATEGORIES: Final[frozenset[CredentialCategory]] = frozenset(
    {"credential_field", "token_shape", "private_key", "credential_url", "sensitive_url_parameter"}
)


def is_credential_match(finding: CredentialMaterialFinding) -> bool:
    """Return whether a finding is a match (refusal), not a skipped scan."""
    return finding.category in CREDENTIAL_MATCH_CATEGORIES


def _limit(bound: CredentialScanBound) -> CredentialMaterialFinding:
    return CredentialMaterialFinding("traversal_limit", "traversal_boundary", bound=bound)


def _is_empty(value: Any) -> bool:
    if value is None or (type(value) is str and value == ""):
        return True
    return type(value) in (dict, MappingProxyType, list, tuple) and len(value) == 0


def _allowed_reference_finding(
    value: Any,
    policy: CredentialTraversalPolicy,
) -> CredentialMaterialFinding | None | Literal[False]:
    if type(value) in (dict, MappingProxyType) and set(value) in ({"secret_ref"}, {"secret_ref", "secret_scope"}):
        ref = value["secret_ref"]
        scope = value["secret_scope"] if "secret_scope" in value else None
        if type(ref) is not str or not ref or (scope is not None and scope not in ("user", "server", "org")):
            return False
        ref_size = len(ref.encode("utf-8", errors="replace"))
        if ref_size > policy.max_string_bytes:
            return _limit("reference_bytes")
        if ref_size > _SECRET_REFERENCE_NAME_MAX_BYTES:
            # Longer than any reference name: not a reference, so the
            # credential field holds a literal.
            return False
        detected = _classify_string(ref)
        if detected is not None:
            return detected.finding("mapping_value", field_name="secret_ref")
        if _SECRET_REFERENCE_NAME_PATTERN.fullmatch(ref) is None:
            return False
        return None
    if type(value) is not str:
        return False
    match = _EXACT_ENV_VAR_REF_PATTERN.fullmatch(value)
    if match is None or match.group(1) not in policy.env_ref_names:
        return False
    if len(value.encode("utf-8", errors="replace")) > policy.max_string_bytes:
        return _limit("reference_bytes")
    return None


def _match_token_shape(value: str) -> tuple[CredentialPattern, re.Match[str]] | None:
    for credential_pattern in CREDENTIAL_PATTERNS:
        if credential_pattern.name != "authorization_bearer" and credential_pattern.marker not in value:
            continue
        match = credential_pattern.pattern.search(value)
        if match is not None:
            return credential_pattern, match
    return None


def _has_token_shape(value: str) -> bool:
    return _match_token_shape(value) is not None


def _classify_string(value: str) -> _DetectedMaterial | None:
    private_key_match = _PRIVATE_KEY_RE.search(value)
    if private_key_match is not None:
        return _DetectedMaterial(
            "private_key",
            _PRIVATE_KEY_PATTERN,
            line=value.count("\n", 0, private_key_match.start()) + 1,
        )
    if any(pattern.search(value) for pattern in _CREDENTIAL_URL_PATTERNS):
        return _DetectedMaterial("credential_url", kind="credential URL")
    for candidate in _http_url_candidates(value):
        detected = _classify_http_url(candidate)
        if detected is not None:
            return detected
    token_match = _match_token_shape(value)
    if token_match is not None:
        credential_pattern, match = token_match
        return _DetectedMaterial(
            "token_shape",
            credential_pattern,
            line=value.count("\n", 0, match.start()) + 1,
        )
    return None


def _http_url_candidates(value: str) -> tuple[str, ...]:
    parsed = _parse_url(value)
    standalone: tuple[str, ...]
    if parsed == _URL_PARSE_ERROR:
        standalone = (value,)
    else:
        assert type(parsed) is ParseResult
        standalone = (value,) if parsed.scheme.lower() in {"http", "https"} and parsed.netloc else ()
    embedded = tuple(match.group(0).rstrip(".,;:!?)]}") for match in _HTTP_URL_CANDIDATE_RE.finditer(value))
    return tuple(dict.fromkeys(standalone + embedded))


def _classify_http_url(value: str) -> _DetectedMaterial | None:
    parsed = _parse_url(value)
    if parsed == _URL_PARSE_ERROR:
        # Text the URL parser rejects still gets the userinfo and
        # query/fragment parameter checks on its raw text, and the string's
        # remaining checks still run.
        if _UNPARSED_URL_USERINFO_RE.search(value):
            return _DetectedMaterial("credential_url", kind="credential URL")
        encoded_parts = tuple(value.partition(separator)[2] for separator in ("?", "#") if separator in value)
        return _classify_url_parameters(encoded_parts)
    assert type(parsed) is ParseResult
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None
    if parsed.username is not None or parsed.password is not None:
        return _DetectedMaterial("credential_url", kind="credential URL")
    return _classify_url_parameters((parsed.query, parsed.fragment))


def _classify_url_parameters(encoded_parts: tuple[str, ...]) -> _DetectedMaterial | None:
    for encoded in encoded_parts:
        # parse_qs performs the boundary's single percent-decoding pass.
        params = parse_qs(encoded, keep_blank_values=True)
        for key, values in params.items():
            field_name = _base_param_name(key.lower())
            if field_name in SENSITIVE_PARAMS:
                return _DetectedMaterial("sensitive_url_parameter", field_name=field_name, kind="credential URL parameter")
            for item in values:
                detected = _classify_decoded_url_value(item)
                if detected is not None:
                    return _DetectedMaterial(
                        "sensitive_url_parameter",
                        pattern=detected.pattern,
                        kind=detected.kind or "credential URL parameter",
                    )
    return None


def _parse_url(value: str) -> ParseResult | Literal["invalid-url"]:
    """Parse external URL text without allowing parser errors to escape."""
    try:
        return urlparse(value)
    except ValueError:
        return _URL_PARSE_ERROR


def _classify_decoded_url_value(value: str) -> _DetectedMaterial | None:
    """Classify one once-decoded query/fragment value without URL recursion."""
    private_key_match = _PRIVATE_KEY_RE.search(value)
    if private_key_match is not None:
        return _DetectedMaterial("private_key", _PRIVATE_KEY_PATTERN)
    if any(pattern.search(value) for pattern in _CREDENTIAL_URL_PATTERNS):
        return _DetectedMaterial("credential_url", kind="credential URL")
    token_match = _match_token_shape(value)
    if token_match is not None:
        return _DetectedMaterial("token_shape", token_match[0])
    return None


def _base_param_name(key: str) -> str:
    return key.split("[", 1)[0].split(".", 1)[0]


def redact_credential_urls(value: str) -> str:
    """Substitute each address in which the detector finds a credential, and keep the text around it."""

    def remove_database_address_rest(match: re.Match[str]) -> str:
        address_rest = match.group(1)
        return _CREDENTIAL_URL_REDACTION_MARKER + address_rest[len(address_rest.rstrip(".,;:!?)]}\\")) :]

    def substitute(match: re.Match[str]) -> str:
        address = match.group(0)
        if _classify_http_url(address) is None and not (_parse_url(address) == _URL_PARSE_ERROR and _UNPARSED_URL_LOGIN_RE.match(address)):
            return address
        # Preserve every escape layer surrounding an address in nested JSON.
        return _CREDENTIAL_URL_REDACTION_MARKER + address[len(address.rstrip("\\")) :]

    for pattern in _CREDENTIAL_URL_PATTERNS:
        value = pattern.sub(_CREDENTIAL_URL_REDACTION_MARKER, value)
    if _CREDENTIAL_URL_REDACTION_MARKER in value:
        value = _CREDENTIAL_URL_ADDRESS_REST_RE.sub(remove_database_address_rest, value)
    return _HTTP_URL_CANDIDATE_RE.sub(substitute, value)


def _scrubs_text(value: str) -> bool:
    return _classify_string(value) is not None or any(
        _parse_url(url) == _URL_PARSE_ERROR and _UNPARSED_URL_LOGIN_RE.match(url) for url in _http_url_candidates(value)
    )


def scrub_credential_material(value: Any, *, parent_key: str | None = None) -> Any:
    """Return a deep credential-redacted copy using the detector authority.

    Audit scrubbing is a non-raising backstop.  Unsupported objects pass
    through unchanged; every recognized credential-bearing value becomes one
    fixed sentinel, avoiding partial disclosure through preserved structure.
    """
    try:
        return _scrub(value, parent_key=parent_key, active_ids=set(), depth=0, nodes=[0])
    except Exception:
        # This is the final audit-persistence backstop for hostile external
        # containers. Never preserve a value from a traversal that did not
        # complete, and never include exception text in the replacement.
        return REDACTED_CREDENTIAL_TEXT


@trust_boundary(
    tier=3,
    source="an arbitrary audit value whose concrete container or string implementation is external",
    source_param="value",
    suppresses=("R5",),
    invariant="classifies only legacy scrub-compatible Mapping, str, sequence, and Set shapes without coercion",
    non_raising=True,
)
def _audit_scrub_shape(value: Any) -> Literal["mapping", "string", "sequence", "set", "other"]:
    if isinstance(value, Mapping):
        return "mapping"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (list, tuple)):
        return "sequence"
    if isinstance(value, Set):
        return "set"
    return "other"


def _scrub_mapping(
    value: Mapping[Any, Any],
    *,
    active_ids: set[int],
    depth: int,
    nodes: list[int],
) -> Any:
    object_id = id(value)
    if object_id in active_ids:
        return REDACTED_CREDENTIAL_TEXT
    active_ids.add(object_id)
    try:
        if len(value) > 512:
            return REDACTED_CREDENTIAL_TEXT
        result: dict[Any, Any] = {}
        for item_index, (key, child) in enumerate(value.items()):
            if item_index >= 512:
                return REDACTED_CREDENTIAL_TEXT
            scrubbed_key = REDACTED_CREDENTIAL_TEXT if isinstance(key, str) and _scrubs_text(key) else key
            result[scrubbed_key] = _scrub(
                child,
                parent_key=key if isinstance(key, str) else None,
                active_ids=active_ids,
                depth=depth + 1,
                nodes=nodes,
            )
        return result
    except Exception:
        # A custom Mapping can fail from len(), iteration, item access, or
        # key hashing. Partial output is unsafe because the unread remainder
        # may contain credentials, so redact the whole mapping value.
        return REDACTED_CREDENTIAL_TEXT
    finally:
        active_ids.remove(object_id)


def _scrub_sequence(
    value: list[Any] | tuple[Any, ...],
    *,
    active_ids: set[int],
    depth: int,
    nodes: list[int],
) -> Any:
    object_id = id(value)
    if object_id in active_ids:
        return REDACTED_CREDENTIAL_TEXT
    active_ids.add(object_id)
    try:
        if len(value) > 512:
            return REDACTED_CREDENTIAL_TEXT
        result: list[Any] = []
        for item_index, child in enumerate(value):
            if item_index >= 512:
                return REDACTED_CREDENTIAL_TEXT
            result.append(_scrub(child, parent_key=None, active_ids=active_ids, depth=depth + 1, nodes=nodes))
        return result
    except Exception:
        return REDACTED_CREDENTIAL_TEXT
    finally:
        active_ids.remove(object_id)


def _scrub_set(
    value: Set[Any],
    *,
    active_ids: set[int],
    depth: int,
    nodes: list[int],
) -> Any:
    object_id = id(value)
    if object_id in active_ids:
        return REDACTED_CREDENTIAL_TEXT
    active_ids.add(object_id)
    try:
        if len(value) > 512:
            return REDACTED_CREDENTIAL_TEXT
        result: list[Any] = []
        for item_index, child in enumerate(value):
            if item_index >= 512:
                return REDACTED_CREDENTIAL_TEXT
            result.append(_scrub(child, parent_key=None, active_ids=active_ids, depth=depth + 1, nodes=nodes))
        return sorted(result, key=repr)
    except Exception:
        return REDACTED_CREDENTIAL_TEXT
    finally:
        active_ids.remove(object_id)


def _scrub(
    value: Any,
    *,
    parent_key: str | None,
    active_ids: set[int],
    depth: int,
    nodes: list[int],
) -> Any:
    nodes[0] += 1
    if depth > 32 or nodes[0] > 4096:
        return REDACTED_CREDENTIAL_TEXT
    if parent_key is not None and is_secret_field(parent_key):
        return REDACTED_CREDENTIAL_TEXT
    shape = _audit_scrub_shape(value)
    if shape == "mapping":
        return _scrub_mapping(cast(Mapping[Any, Any], value), active_ids=active_ids, depth=depth, nodes=nodes)
    if shape == "string":
        text = cast(str, value)
        return REDACTED_CREDENTIAL_TEXT if _scrubs_text(text) else text
    if shape == "sequence":
        return _scrub_sequence(cast(list[Any] | tuple[Any, ...], value), active_ids=active_ids, depth=depth, nodes=nodes)
    if shape == "set":
        return _scrub_set(cast(Set[Any], value), active_ids=active_ids, depth=depth, nodes=nodes)
    return value
