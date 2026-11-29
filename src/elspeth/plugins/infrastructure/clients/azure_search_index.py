"""Azure AI Search document-write client for the azure_ai_search_index sink.

A protocol client only: it sends one index action or one document lookup per
call and parses the response at the Tier-3 boundary into owned types. It does
NOT record audit calls; the sink-effect coordinator records each commit and
reconcile attempt around the sink method that calls it.

Every request connects to an SSRF-validated, pinned IP with the original
hostname in the Host header and TLS SNI, never follows a redirect, and runs
inside one absolute deadline (``http_deadline_scope``).
"""

from __future__ import annotations

import urllib.parse
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast

import httpx

from elspeth.contracts.json_parser import parse_json_strict
from elspeth.core.security.web import NetworkError, SSRFBlockedError, validate_url_for_ssrf
from elspeth.plugins.infrastructure.clients.deadline import deadline_bound_client, http_deadline_scope

if TYPE_CHECKING:
    from elspeth.contracts.contexts import LimiterProtocol

_AZURE_SEARCH_TOKEN_SCOPE = "https://search.azure.com/.default"

# A document value the sink writes: a scalar, or a vector of numbers.
IndexValue = str | int | float | bool | None | tuple[float, ...]
# A scalar field read back from Azure; the reconcile step compares only scalars (never the vector).
IndexScalar = str | int | float | bool | None
# One document as sent: field values with the vector as a JSON list, plus the action name.
_SentDocument = dict[str, IndexValue | list[float]]


class AzureSearchIndexClientError(Exception):
    """A request that did not produce a parseable, successful Azure response.

    ``status_code`` is the HTTP status when Azure answered, else None.
    """

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class IndexActionOutcome:
    """Azure's per-document verdict for one index action (Tier-3 parsed)."""

    key: str
    succeeded: bool
    status_code: int


class _TokenCredential(Protocol):
    def get_token(self, *scopes: str) -> Any:
        """Return an Azure access token for the requested scopes."""
        ...

    def close(self) -> None:
        """Release credential-owned resources."""
        ...


def _document_body(action: Literal["upload"], document: dict[str, IndexValue]) -> dict[str, list[_SentDocument]]:
    item: _SentDocument = {"@search.action": action}
    for name, value in document.items():
        item[name] = list(value) if type(value) is tuple else value
    return {"value": [item]}


class AzureSearchIndexClient:
    """Writes and reads single documents of one Azure AI Search index."""

    def __init__(
        self,
        *,
        endpoint: str,
        index: str,
        api_version: str,
        api_key: str | None,
        use_managed_identity: bool,
        client_id: str | None,
        request_timeout: float,
        limiter: LimiterProtocol | None,
    ) -> None:
        self._base = f"{endpoint.rstrip('/')}/indexes/{urllib.parse.quote(index, safe='')}"
        self._api_version = api_version
        self._api_key = api_key
        self._use_managed_identity = use_managed_identity
        self._client_id = client_id
        self._request_timeout = request_timeout
        self._limiter = limiter
        self._credential: _TokenCredential | None = None
        self._http = deadline_bound_client(timeout=request_timeout)

    def _auth_headers(self) -> dict[str, str]:
        if self._api_key is not None:
            return {"api-key": self._api_key}
        if not self._use_managed_identity:
            raise AzureSearchIndexClientError("Azure AI Search index client has no authentication configured")
        if self._credential is None:
            try:
                from azure.identity import ManagedIdentityCredential
            except ImportError as exc:
                raise AzureSearchIndexClientError(
                    "Azure managed identity needs azure-identity: install elspeth with the 'azure' extra or use api_key."
                ) from exc
            # ManagedIdentityCredential, never DefaultAzureCredential: the default
            # chain would authenticate as any service principal in the environment
            # while the configuration says managed identity.
            credential = (
                ManagedIdentityCredential(client_id=self._client_id) if self._client_id is not None else ManagedIdentityCredential()
            )
            self._credential = cast(_TokenCredential, credential)
        from azure.core.exceptions import AzureError

        try:
            token = self._credential.get_token(_AZURE_SEARCH_TOKEN_SCOPE)
        except AzureError as exc:
            raise AzureSearchIndexClientError(f"Azure managed identity token acquisition failed: {type(exc).__name__}") from exc
        # azure-core's AccessToken: a foreign object, read and checked at this one site.
        access = token.token
        if type(access) is not str or not access:
            raise AzureSearchIndexClientError("Azure managed identity returned no usable access token")
        return {"Authorization": f"Bearer {access}"}

    def _send(self, method: Literal["GET", "POST"], url: str, body: dict[str, list[_SentDocument]] | None) -> httpx.Response:
        if self._limiter is not None:
            try:
                self._limiter.acquire(timeout=self._request_timeout)
            except TimeoutError as exc:
                raise AzureSearchIndexClientError(f"rate-limiter wait exceeded {self._request_timeout}s; no request was sent") from exc
        headers = {"Accept": "application/json", **self._auth_headers()}
        try:
            safe = validate_url_for_ssrf(url)
        except (SSRFBlockedError, NetworkError) as exc:
            raise AzureSearchIndexClientError(f"Azure AI Search endpoint failed SSRF validation: {type(exc).__name__}") from exc
        headers["Host"] = safe.host_header
        extensions = {"sni_hostname": safe.sni_hostname.encode("ascii")} if safe.scheme == "https" else None
        try:
            with http_deadline_scope(self._request_timeout):
                if method == "POST":
                    return self._http.post(safe.connection_url, json=body, headers=headers, extensions=extensions)
                return self._http.get(safe.connection_url, headers=headers, extensions=extensions)
        except httpx.HTTPError as exc:
            raise AzureSearchIndexClientError(f"Azure AI Search request failed: {type(exc).__name__}") from exc

    def index_document(self, document: dict[str, IndexValue], *, key_field: str) -> IndexActionOutcome:
        """Send one ``upload`` action and parse Azure's verdict for that document.

        Raises AzureSearchIndexClientError for a redirect, any status other than
        200/207, or a body that is not exactly one well-formed result for the
        sent key. A per-document failure inside a well-formed body is returned,
        not raised: the caller decides whether that status is row-attributable.
        """
        url = f"{self._base}/docs/index?api-version={self._api_version}"
        response = self._send("POST", url, _document_body("upload", document))
        if response.status_code not in (200, 207):
            raise AzureSearchIndexClientError(
                f"Azure AI Search index request returned HTTP {response.status_code}", status_code=response.status_code
            )
        return self._parse_index_response(response, expected_key=document[key_field])

    @staticmethod
    def _parse_index_response(response: httpx.Response, *, expected_key: IndexValue) -> IndexActionOutcome:
        parsed, error = parse_json_strict(response.text)
        status = response.status_code
        if error is not None:
            raise AzureSearchIndexClientError("Azure AI Search index response is not valid JSON", status_code=status)
        if type(parsed) is not dict or "value" not in parsed or type(parsed["value"]) is not list or len(parsed["value"]) != 1:
            raise AzureSearchIndexClientError("Azure AI Search index response does not hold exactly one result", status_code=status)
        item = parsed["value"][0]
        if type(item) is not dict or any(name not in item for name in ("key", "status", "statusCode")):
            raise AzureSearchIndexClientError("Azure AI Search index result is missing key, status or statusCode", status_code=status)
        key, succeeded, item_status = item["key"], item["status"], item["statusCode"]
        if type(key) is not str or type(succeeded) is not bool or type(item_status) is not int:
            raise AzureSearchIndexClientError("Azure AI Search index result has a mistyped key, status or statusCode", status_code=status)
        if key != expected_key:
            raise AzureSearchIndexClientError("Azure AI Search index result names a different document key", status_code=status)
        if succeeded != (item_status in (200, 201)):
            raise AzureSearchIndexClientError("Azure AI Search index result status disagrees with its statusCode", status_code=status)
        return IndexActionOutcome(key=key, succeeded=succeeded, status_code=item_status)

    def lookup_document(self, key: str, *, select: tuple[str, ...]) -> dict[str, IndexScalar] | None:
        """Read one document's selected scalar fields; None when Azure answers 404.

        The body is Tier 3: only the selected names are kept, and each must be a
        JSON scalar (every compared field was written as one), or the lookup
        raises AzureSearchIndexClientError. A selected name the body lacks is
        left out, for the caller to classify.

        ``key`` is a validated Azure document key (letters, digits, ``_``,
        ``-``, ``=``), so it needs no escaping in the path.
        """
        query = urllib.parse.urlencode({"api-version": self._api_version, "$select": ",".join(select)})
        response = self._send("GET", f"{self._base}/docs/{key}?{query}", None)
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise AzureSearchIndexClientError(
                f"Azure AI Search document lookup returned HTTP {response.status_code}", status_code=response.status_code
            )
        parsed, error = parse_json_strict(response.text)
        if error is not None or type(parsed) is not dict:
            raise AzureSearchIndexClientError("Azure AI Search document lookup did not return a JSON object", status_code=200)
        found: dict[str, IndexScalar] = {}
        for name in select:
            if name not in parsed:
                continue
            value = parsed[name]
            if value is not None and type(value) not in (str, int, float, bool):
                raise AzureSearchIndexClientError("Azure AI Search document lookup returned a non-scalar field", status_code=200)
            found[name] = value
        return found

    def close(self) -> None:
        self._http.close()
        credential = self._credential
        self._credential = None
        if credential is not None:
            credential.close()
