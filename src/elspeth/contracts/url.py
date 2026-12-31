"""URL sanitization types for audit-safe storage.

These types prevent supported URL credential forms from entering the audit
trail. Callers must explicitly sanitize using the factory methods. Database
URLs remove passwords and sensitive query parameters. Webhook URLs
remove userinfo, sensitive query parameters, sensitive fragments, and known
Slack incoming-webhook path tokens.

Path segments are not a generic secret boundary: outside known webhook shapes,
an opaque path segment cannot be distinguished from a routing identifier. Callers
with path-borne secrets must avoid persisting those URLs or add a known-pattern
sanitizer before audit storage.

Usage:
    from elspeth.contracts.url import SanitizedDatabaseUrl, SanitizedWebhookUrl

    # Database URLs - extracts password, fingerprints it, returns sanitized URL
    sanitized = SanitizedDatabaseUrl.from_raw_url(raw_database_url)
    # sanitized.sanitized_url = "postgresql://user@host/db"
    # sanitized.fingerprint = "abc123..." (HMAC of password)

    # Webhook URLs - handles query params, fragments, Basic Auth, and Slack hooks
    sanitized = SanitizedWebhookUrl.from_raw_url("https://api.example.com?token=sk-xxx")
    # sanitized.sanitized_url = "https://api.example.com"
    # sanitized.fingerprint = "def456..." (HMAC of token value only)
"""

import json as json_module
from collections.abc import Mapping
from dataclasses import dataclass
from importlib.util import find_spec
from urllib.parse import ParseResult, parse_qs, unquote, unquote_plus, urlparse, urlunparse

from sqlalchemy.engine import URL
from sqlalchemy.engine.interfaces import ConnectArgsType
from sqlalchemy.exc import ArgumentError

from elspeth.contracts.database_dialect import DATABASE_DRIVERS
from elspeth.contracts.database_url import DatabaseURLRejection, InvalidDatabaseURL, parse_database_url
from elspeth.contracts.freeze import freeze_fields
from elspeth.contracts.security import (
    SecretFingerprintError,
    fingerprint_key_available,
    get_fingerprint_key,
    secret_fingerprint,
)


def _extract_raw_port(netloc: str) -> str:
    """Extract raw port string (including colon) from a URL netloc.

    Keep the original port spelling for webhook authorities.

    Returns empty string if no port is present.
    """
    # Strip userinfo (user:pass@)
    host_port = netloc.rsplit("@", 1)[-1]

    if host_port.startswith("["):
        # IPv6: [::1]:port or [::1]
        bracket_close = host_port.find("]")
        if bracket_close == -1:
            return ""
        after = host_port[bracket_close + 1 :]
        return after if after.startswith(":") else ""

    # Regular host or IPv4: host:port or host
    colon = host_port.rfind(":")
    return host_port[colon:] if colon != -1 else ""


# Sensitive query parameter names that should be stripped from webhook URLs.
# Expanded list per code review to cover OAuth, API keys, signed URLs, etc.
def _base_param_name(key: str) -> str:
    """Extract base parameter name, stripping bracket/dot suffixes.

    parse_qs preserves bracket notation (api_key[0] -> "api_key[0]") and
    dot notation (token.value -> "token.value") as literal key strings.
    This function extracts the base name for matching against SENSITIVE_PARAMS.

    Examples:
        _base_param_name("api_key[0]") -> "api_key"
        _base_param_name("token.value") -> "token"
        _base_param_name("api_key") -> "api_key"
    """
    # Bracket notation: take everything before first '['
    bracket = key.find("[")
    if bracket != -1:
        key = key[:bracket]
    # Dot notation: take everything before first '.'
    dot = key.find(".")
    if dot != -1:
        key = key[:dot]
    return key


SENSITIVE_PARAMS = frozenset(
    {
        # Common API authentication
        "token",
        "api_key",
        "apikey",
        "key",
        "secret",
        "password",
        "pwd",
        "passwd",
        "pass",
        "sslpassword",
        "auth",
        # OAuth patterns
        "access_token",
        "client_secret",
        "api_secret",
        "bearer",
        # Signed URL patterns
        "signature",
        "sig",
        # AWS SigV4 presigned URLs — the signature is the authenticator; the
        # credential/security-token params carry the access key id and session
        # token. _base_param_name does not strip the x-amz- prefix, so these
        # need their own entries.
        "x-amz-signature",
        "x-amz-credential",
        "x-amz-security-token",
        # Header-style params sometimes in query strings
        "authorization",
        "x-api-key",
        # Credential patterns
        "credential",
        "credentials",
    }
)

_SLACK_WEBHOOK_HOSTS = frozenset({"hooks.slack.com", "hooks.slack-gov.com"})
_KNOWN_WEBHOOK_PATH_SECRET_REDACTION = "REDACTED"


def _libpq_keywords() -> tuple[frozenset[str], frozenset[str]]:
    """Retain names alone. The PostgreSQL extra supplies psycopg for both drivers."""
    if find_spec("psycopg") is None:
        return frozenset(), frozenset()
    from psycopg.pq import Conninfo

    defaults = Conninfo.get_defaults()
    public = frozenset(option.keyword.decode("ascii") for option in defaults if option.dispchar not in {b"*", b"D"})
    private = frozenset(option.keyword.decode("ascii") for option in defaults if option.dispchar in {b"*", b"D"})
    return public, private


_POSTGRESQL_PUBLIC_PARAMS, _LIBPQ_PRIVATE = _libpq_keywords()
_FINGERPRINT_PARAMS = SENSITIVE_PARAMS | _LIBPQ_PRIVATE | {"dsn", "conninfo"}
# SQLite URI Filenames §3.3 and SQLAlchemy SQLiteDialect_pysqlite.create_connect_args.
_SQLITE_URI_PARAMS = frozenset({"cache", "immutable", "mode", "modeof", "nolock", "psow", "vfs"})
SQLITE_CONNECT_PARAMS = frozenset({"uri", "timeout", "isolation_level", "detect_types", "check_same_thread", "cached_statements"})


def _strip_sensitive_param_parts(raw_params: str) -> str:
    """Remove sensitive query/fragment pairs while preserving remaining raw text."""
    if not raw_params:
        return ""

    kept_parts: list[str] = []
    for part in raw_params.split("&"):
        key = part.split("=", 1)[0]
        if _base_param_name(unquote_plus(key).lower()) in SENSITIVE_PARAMS:
            continue
        kept_parts.append(part)
    return "&".join(kept_parts)


@dataclass(frozen=True, slots=True, repr=False)
class SQLiteArguments:
    filename: str | None
    kwargs: Mapping[str, str | float | int]

    def __post_init__(self) -> None:
        freeze_fields(self, "kwargs")


def _sqlite_query(parsed: URL, arguments: SQLiteArguments, *, landscape_cipher: bool) -> dict[str, str]:
    """Project connect options and URI parameters from their respective channels."""
    public: dict[str, str] = {}
    kwargs = arguments.kwargs
    # A record is read back through the ordinary sqlite compiler, so a
    # SQLCipher record keeps only the options that compiler also passes on.
    compiled = _driver_arguments(parsed)[1] if landscape_cipher else kwargs
    for key in SQLITE_CONNECT_PARAMS.intersection(kwargs):
        if key != "uri" and key not in compiled:
            continue
        if key in parsed.query or (landscape_cipher and key == "uri"):
            value = kwargs[key]
            # coerce_kw_type can stringify a tuple but skip the resulting
            # scalar on readback. Such a kwarg has no stable URL spelling.
            if isinstance(value, str) and key in parsed.query and isinstance(parsed.query[key], tuple):
                continue
            public[key] = str(value).lower() if isinstance(value, bool) else str(value)

    # SQLite splits URI parameters only from a name that starts with "file:";
    # any other name is opened literally, so its "?" part was not applied.
    if "uri" in kwargs and kwargs["uri"] and arguments.filename is not None and arguments.filename.startswith("file:"):
        # SQLite URI Filenames §3. Fragments end the URI, '+' is literal.
        # Split before decoding. Omit decoded ampersands that would create
        # another parameter on replay, and protect literal percent and hash.
        query = arguments.filename.partition("#")[0].partition("?")[2]
        seen: set[str] = set()
        for part in query.split("&"):
            name, _, encoded = part.partition("=")
            name = unquote(name).partition("\x00")[0]
            if name not in _SQLITE_URI_PARAMS:
                continue
            value = unquote(encoded).partition("\x00")[0]
            if name in seen:
                # A repeated URL key compiles to one tuple string. Omit an
                # ambiguous URI pair that cannot round-trip through that form.
                if name in public:
                    del public[name]
            elif value and "&" not in value:
                public[name] = value.replace("%", "%25").replace("#", "%23")
            seen.add(name)

    return public


def _driver_arguments(parsed: URL) -> ConnectArgsType:
    try:
        return parsed.get_dialect()().create_connect_args(parsed)
    except (ArgumentError, ValueError, TypeError, OverflowError):
        # Raise outside the handler so the input-bearing error is not retained.
        reason = DatabaseURLRejection.MALFORMED
    raise InvalidDatabaseURL(reason)


class SQLiteFilenameError(ValueError):
    """SQLite URI mode requires an explicit, unambiguous filename."""


def require_sqlite_filename(parsed: URL) -> None:
    """Require pysqlite to open the named target, including the :memory: sentinel."""
    if parsed.get_backend_name() != "sqlite" or "uri" not in parsed.query:
        return
    if parsed.database is None:
        # In URI mode pysqlite leaves the filename unset instead of defaulting
        # to :memory:. Ask it to coerce the flag alone, before it can try to
        # append URI parameters to the missing filename.
        _, options = _driver_arguments(parsed.set(query={"uri": parsed.query["uri"]}))
        if options["uri"]:
            raise SQLiteFilenameError("SQLite uri=true requires a database filename. Omit uri=true to use the in-memory default.")
        return
    if parsed.database.startswith("file:"):
        return
    # SQLite splits a query only on a file: URI. Compare the actual driver
    # filename so connection kwargs such as timeout remain valid on plain paths.
    args, kwargs = _driver_arguments(parsed)
    if "uri" in kwargs and kwargs["uri"] and args[0] != parsed.database:
        raise SQLiteFilenameError("Remove SQLite URI parameters from a plain filename or use a file: URI with uri=true where supported.")


def _scrub_database_query(parsed: URL, *, cipher: SQLiteArguments | None = None) -> tuple[URL, list[str]]:
    """Render only driver arguments with a public classification."""
    if parsed.drivername not in DATABASE_DRIVERS:
        raise InvalidDatabaseURL(DatabaseURLRejection.UNSUPPORTED_DRIVER)
    secrets: list[str] = []
    if cipher is None:
        args, kwargs = _driver_arguments(parsed)
        if DATABASE_DRIVERS[parsed.drivername] == "postgresql":
            public: dict[str, str | tuple[str, ...]] = {}
            # SQLAlchemy omits an explicitly empty authority password. Its
            # presence still counts for audit unless a query value replaced it.
            if parsed.password == "" and "password" not in kwargs:
                secrets.append(parsed.password)
            for key, value in kwargs.items():
                if key in _POSTGRESQL_PUBLIC_PARAMS:
                    if key in parsed.query or (key == "port" and "host" in parsed.query and isinstance(value, str)):
                        public[key] = value if isinstance(value, tuple) else str(value)
                elif _base_param_name(key.lower()) in _FINGERPRINT_PARAMS:
                    secrets.extend(value if isinstance(value, tuple) else [str(value)])
            # Query arguments take precedence over authority and path fields.
            target = parsed._replace(
                username=kwargs["user"] if "user" in kwargs and "user" not in parsed.query else None,
                password=None,
                host=kwargs["host"] if "host" in kwargs and "host" not in parsed.query else None,
                port=kwargs["port"] if "port" in kwargs and isinstance(kwargs["port"], int) else None,
                database=kwargs["dbname"] if "dbname" in kwargs and "dbname" not in parsed.query else None,
            )
            return target.set(query=public), secrets
        arguments = SQLiteArguments(args[0], kwargs)
    else:
        arguments = cipher

    # Credential selection affects only the existing keyed fingerprint.
    if parsed.password is not None:
        secrets.append(parsed.password)
    for name, values in parsed.normalized_query.items():
        if _base_param_name(name.lower()) in SENSITIVE_PARAMS - {"key"}:
            secrets.extend(values)
    query = _sqlite_query(parsed, arguments, landscape_cipher=cipher is not None)
    # SQLite consumes a filename without an authority. SQLCipher uses
    # password only during its connection callback.
    target = parsed._replace(username=None, password=None, host=None, port=None)
    if cipher is not None and cipher.filename is not None and cipher.filename.startswith("file:"):
        # Record the "file:" name SQLCipher opens, so its URI parameters read back as applied.
        target = target._replace(database=cipher.filename.partition("?")[0])
    return target.set(query=query), secrets


def _extract_known_webhook_path_secret(parsed: ParseResult, *, redacted_is_safe: bool = True) -> str | None:
    """Return the path token for known webhook URL shapes, if present."""
    hostname = (parsed.hostname or "").lower()
    if hostname not in _SLACK_WEBHOOK_HOSTS:
        return None

    path_parts = parsed.path.split("/")
    if len(path_parts) != 5:
        return None
    if path_parts[0] != "" or path_parts[1] != "services":
        return None
    if not all(path_parts[2:]):
        return None
    if redacted_is_safe and path_parts[4] == _KNOWN_WEBHOOK_PATH_SECRET_REDACTION:
        return None
    return unquote(path_parts[4])


def _redact_known_webhook_path_secret(parsed: ParseResult) -> str:
    path_parts = parsed.path.split("/")
    path_parts[4] = _KNOWN_WEBHOOK_PATH_SECRET_REDACTION
    return "/".join(path_parts)


@dataclass(frozen=True, slots=True)
class SanitizedDatabaseUrl:
    """Database URL with credentials removed. Cannot contain secrets.

    This is a frozen dataclass that guarantees the URL stored in `sanitized_url`
    has had any password removed. The `fingerprint` field contains an HMAC-SHA256
    of the original password (if present) for audit traceability.

    Use the `from_raw_url` factory method to create instances.
    """

    sanitized_url: str
    fingerprint: str | None  # None if original had no password

    def __post_init__(self) -> None:
        """Enforce invariant: sanitized_url must not contain credentials."""
        if self.sanitized_url in {reason.marker for reason in DatabaseURLRejection}:
            return
        parsed = parse_database_url(self.sanitized_url)
        if parsed.password is not None:
            raise ValueError(
                "SanitizedDatabaseUrl cannot contain a password in the URL. Use SanitizedDatabaseUrl.from_raw_url() to sanitize first."
            )
        public, _ = _scrub_database_query(parsed)
        if public.render_as_string() != parsed.render_as_string():
            raise ValueError(
                "SanitizedDatabaseUrl cannot contain sensitive query parameters. Use SanitizedDatabaseUrl.from_raw_url() to sanitize first."
            )
        if self.sanitized_url != parsed.render_as_string():
            raise ValueError("SanitizedDatabaseUrl requires the canonical database URL spelling")

    @classmethod
    def from_raw_url(
        cls,
        url: str,
        *,
        fail_if_no_key: bool = True,
    ) -> "SanitizedDatabaseUrl":
        """Create sanitized URL from raw database connection URL.

        Uses the configured database parser. Rejected inputs yield a category marker.

        Args:
            url: Raw database connection URL (SQLAlchemy format)
            fail_if_no_key: If True (default), raise SecretFingerprintError when
                            password is found but ELSPETH_FINGERPRINT_KEY is not set.
                            If False (dev mode), sanitize without fingerprint.

        Returns:
            SanitizedDatabaseUrl with credentials removed and fingerprint if available

        Raises:
            SecretFingerprintError: If password found, no key available,
                                    and fail_if_no_key=True
        """
        try:
            parsed = parse_database_url(url)
        except InvalidDatabaseURL as error:
            return cls(sanitized_url=error.reason.marker, fingerprint=None)
        try:
            record, _ = cls.from_parsed_url(parsed, fail_if_no_key=fail_if_no_key)
        except InvalidDatabaseURL as error:
            # A URL the driver cannot use is recorded like a parse refusal.
            return cls(sanitized_url=error.reason.marker, fingerprint=None)
        return record

    @classmethod
    def from_parsed_url(cls, parsed: URL, *, fail_if_no_key: bool) -> tuple["SanitizedDatabaseUrl", bool]:
        """Return the record and whether any parsed credentials were removed."""
        sanitized, fingerprint, removed = cls.record_fields(parsed, fail_if_no_key=fail_if_no_key)
        return cls(sanitized_url=sanitized, fingerprint=fingerprint), removed

    @staticmethod
    def record_fields(parsed: URL, *, fail_if_no_key: bool, cipher: SQLiteArguments | None = None) -> tuple[str, str | None, bool]:
        """Compile audit fields with the engine's argument convention."""
        target, sensitive_values = _scrub_database_query(parsed, cipher=cipher)

        # Compute fingerprint if we have a key
        fingerprint: str | None = None
        if sensitive_values:
            if fingerprint_key_available():
                if len(sensitive_values) == 1:
                    fingerprint = secret_fingerprint(sensitive_values[0])
                else:
                    combined = json_module.dumps(sorted(sensitive_values), separators=(",", ":"))
                    fingerprint = secret_fingerprint(combined)
            elif fail_if_no_key:
                raise SecretFingerprintError(
                    "Database URL contains a password but ELSPETH_FINGERPRINT_KEY "
                    "is not set. Either set the environment variable or use "
                    "ELSPETH_ALLOW_RAW_SECRETS=true for development "
                    "(not recommended for production)."
                )
            # else: dev mode - just remove password without fingerprint
        return target.render_as_string(), fingerprint, bool(sensitive_values)


@dataclass(frozen=True, slots=True)
class SanitizedWebhookUrl:
    """Webhook URL with supported credential forms removed.

    This is a frozen dataclass that guarantees the URL stored in `sanitized_url`
    has had userinfo, sensitive query parameters, sensitive fragments, and known
    Slack incoming-webhook path tokens removed. Known Slack incoming-webhook path tokens are redacted.
    Other path-borne secrets are not generically redacted. The `fingerprint`
    field contains an HMAC-SHA256 of the removed secret values (not the full URL)
    for audit traceability.

    Use the `from_raw_url` factory method to create instances.
    """

    sanitized_url: str
    fingerprint: str | None  # None if original had no secrets

    def __post_init__(self) -> None:
        """Enforce invariant: sanitized_url must not contain credentials."""
        parsed = urlparse(self.sanitized_url)
        # Check for ANY userinfo in netloc (username, password, or both).
        # Must match the sanitizer's rule: username OR password = sensitive.
        # Many services use username for bearer tokens (e.g., https://token@host).
        if parsed.username is not None or parsed.password is not None:
            raise ValueError(
                "SanitizedWebhookUrl cannot contain userinfo (username/password) in the URL. "
                "Use SanitizedWebhookUrl.from_raw_url() to sanitize first."
            )
        # Check for sensitive query parameters
        query_params = parse_qs(parsed.query, keep_blank_values=True)
        sensitive_in_query = [k for k in query_params if _base_param_name(k.lower()) in SENSITIVE_PARAMS]
        if sensitive_in_query:
            raise ValueError(
                f"SanitizedWebhookUrl cannot contain sensitive query parameters: "
                f"{sensitive_in_query}. "
                f"Use SanitizedWebhookUrl.from_raw_url() to sanitize first."
            )
        # Check for sensitive fragment parameters
        fragment_params = parse_qs(parsed.fragment, keep_blank_values=True)
        sensitive_in_fragment = [k for k in fragment_params if _base_param_name(k.lower()) in SENSITIVE_PARAMS]
        if sensitive_in_fragment:
            raise ValueError(
                f"SanitizedWebhookUrl cannot contain sensitive fragment parameters: "
                f"{sensitive_in_fragment}. "
                f"Use SanitizedWebhookUrl.from_raw_url() to sanitize first."
            )
        if _extract_known_webhook_path_secret(parsed) is not None:
            raise ValueError(
                "SanitizedWebhookUrl cannot contain a known webhook path secret. Use SanitizedWebhookUrl.from_raw_url() to sanitize first."
            )

    @classmethod
    def from_raw_url(
        cls,
        url: str,
        *,
        fail_if_no_key: bool = True,
    ) -> "SanitizedWebhookUrl":
        """Create sanitized URL from raw webhook URL.

        Handles:
        - Userinfo credentials (e.g., https://user:pass@host/path)
        - Query parameter tokens (e.g., ?token=xxx, ?api_key=xxx)
        - Fragment tokens (e.g., #access_token=xxx) - common in OAuth implicit flow
        - Known Slack incoming-webhook path tokens

        The fingerprint is computed from ONLY the secret values (not the full URL),
        so you can verify "same token was used" even if endpoint paths differ.
        Other path-borne secrets are not generically redacted.

        Args:
            url: Raw webhook URL that may contain tokens
            fail_if_no_key: If True (default), raise SecretFingerprintError when
                            secrets are found but ELSPETH_FINGERPRINT_KEY is not set.
                            If False (dev mode), sanitize without fingerprint.

        Returns:
            SanitizedWebhookUrl with secrets removed and fingerprint if available

        Raises:
            SecretFingerprintError: If secrets found, no key available,
                                    and fail_if_no_key=True
        """
        parsed = urlparse(url)
        query_params = parse_qs(parsed.query, keep_blank_values=True)

        # Parse fragment as query params (e.g., #access_token=xxx&state=yyy)
        # SECURITY: OAuth implicit flow and some APIs put tokens in fragments
        fragment_params = parse_qs(parsed.fragment, keep_blank_values=True)

        # Track which sensitive keys are present (even if empty)
        has_sensitive_query_keys = any(_base_param_name(k.lower()) in SENSITIVE_PARAMS for k in query_params)
        has_sensitive_fragment_keys = any(_base_param_name(k.lower()) in SENSITIVE_PARAMS for k in fragment_params)
        known_path_secret = _extract_known_webhook_path_secret(parsed, redacted_is_safe=False)

        # Collect only non-empty sensitive values for fingerprinting
        sensitive_values: list[str] = []

        # Check query params for sensitive keys
        for key, values in query_params.items():
            if _base_param_name(key.lower()) in SENSITIVE_PARAMS:
                # Only add non-empty values to fingerprint
                sensitive_values.extend(v for v in values if v)

        # Check fragment params for sensitive keys
        for key, values in fragment_params.items():
            if _base_param_name(key.lower()) in SENSITIVE_PARAMS:
                # Only add non-empty values to fingerprint
                sensitive_values.extend(v for v in values if v)

        # Check for Basic Auth credentials (user:pass@host OR user@host)
        # SECURITY: Treat BOTH username and password as sensitive.
        # Many services use username for bearer tokens (e.g., https://token@github.com)
        has_basic_auth = parsed.username is not None or parsed.password is not None
        # Decode percent-encoding before fingerprinting so the fingerprint
        # represents the actual secret value, not the URL encoding.
        if parsed.username:
            sensitive_values.append(unquote(parsed.username))
        if parsed.password:
            sensitive_values.append(unquote(parsed.password))
        if known_path_secret:
            sensitive_values.append(known_path_secret)

        # If no sensitive keys in query, fragment, or Basic Auth found, return URL unchanged
        if not has_sensitive_query_keys and not has_sensitive_fragment_keys and not has_basic_auth and known_path_secret is None:
            return cls(sanitized_url=url, fingerprint=None)

        # Compute fingerprint only if there are non-empty values
        fingerprint: str | None = None
        if sensitive_values:
            # We have non-empty secrets - need to fingerprint them
            try:
                get_fingerprint_key()
                have_key = True
            except ValueError:
                have_key = False

            if have_key:
                # Use canonical JSON array encoding for unambiguous fingerprinting.
                # Pipe-delimited join is collision-prone: "a|b" as one value
                # collides with "a" and "b" as two values. JSON array encoding
                # preserves structural boundaries between values.
                combined = json_module.dumps(sorted(sensitive_values), separators=(",", ":"))
                fingerprint = secret_fingerprint(combined)
            elif fail_if_no_key:
                raise SecretFingerprintError(
                    "Webhook URL contains tokens but ELSPETH_FINGERPRINT_KEY "
                    "is not set. Either set the environment variable or use "
                    "ELSPETH_ALLOW_RAW_SECRETS=true for development "
                    "(not recommended for production)."
                )
            # else: dev mode - sanitize without fingerprint
        # else: only empty values (e.g., ?token=) - no fingerprint needed

        sanitized_query = _strip_sensitive_param_parts(parsed.query)
        sanitized_fragment = _strip_sensitive_param_parts(parsed.fragment)

        # Reconstruct netloc without ANY Basic Auth credentials
        # SECURITY: Strip entire userinfo section when credentials present
        if has_basic_auth:
            # Remove both username and password - rebuild netloc without userinfo
            port_str = _extract_raw_port(parsed.netloc)
            # IPv6 addresses need brackets (hostname strips them, netloc preserves them)
            if parsed.hostname and ":" in parsed.hostname:
                netloc = f"[{parsed.hostname}]{port_str}"
            else:
                netloc = f"{parsed.hostname or ''}{port_str}"
        else:
            netloc = parsed.netloc

        sanitized_path = _redact_known_webhook_path_secret(parsed) if known_path_secret is not None else parsed.path

        # Reconstruct URL without secrets
        sanitized = urlunparse(
            (
                parsed.scheme,
                netloc,
                sanitized_path,
                parsed.params,
                sanitized_query,
                sanitized_fragment,
            )
        )

        return cls(sanitized_url=sanitized, fingerprint=fingerprint)
