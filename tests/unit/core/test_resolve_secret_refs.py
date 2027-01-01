"""Tests for resolve_secret_refs(): resolution at admitted document positions only."""

from __future__ import annotations

from collections.abc import Iterator
from copy import deepcopy
from typing import TYPE_CHECKING, Annotated, Any, cast

import pytest
from pydantic import BaseModel, ConfigDict, Field

from elspeth.contracts import emitted_option as emitted_option_contract
from elspeth.contracts.emitted_option import EmittedToOutput
from elspeth.contracts.secrets import (
    AdmittedSecretSite,
    AdmittedSecretSites,
    DocumentPathSegment,
    NamedListEntry,
    ResolvedSecret,
    ScopedSecretResolverContract,
    SecretInventoryItem,
    SecretScope,
)
from elspeth.core.secrets import (
    SECRET_REF_VALIDATION_PLACEHOLDER,
    AdmittedSecretSiteMismatch,
    SecretResolutionError,
    collect_credential_field_violations,
    collect_disallowed_secret_ref_markers,
    is_secret_field,
    redact_secret_refs_for_validation,
    replace_at_admitted_sites,
)
from elspeth.core.secrets import (
    resolve_secret_refs as _resolve_secret_refs,
)

if TYPE_CHECKING:
    from elspeth.core.security.secret_audit import SecretAccessRecorder

_VALID_FINGERPRINT = "a" * 64


def resolve_secret_refs(
    config: dict[str, Any],
    resolver: Any,
    user_id: str,
    *,
    sites: AdmittedSecretSites,
) -> tuple[dict[str, Any], list[ResolvedSecret]]:
    """Test adapter installed by the audit fixture before every resolver call."""
    raise AssertionError(f"audit fixture not installed for {user_id}: {len(sites.sites)} sites")


class _SecretAttemptDouble:
    def __init__(self, recorder: _SecretRecorderDouble) -> None:
        self._recorder = recorder
        self._settled = False

    def success(self, **_kwargs: object) -> None:
        self._settle()

    def failure(self, *_args: object, **_kwargs: object) -> None:
        self._settle()

    def _settle(self) -> None:
        assert not self._settled
        self._settled = True
        self._recorder.settled += 1


class _SecretRecorderDouble:
    def __init__(self) -> None:
        self.begun = 0
        self.settled = 0

    def begin(self, _declaration: object) -> _SecretAttemptDouble:
        self.begun += 1
        return _SecretAttemptDouble(self)


@pytest.fixture(autouse=True)
def _record_resolver_accesses(monkeypatch: pytest.MonkeyPatch) -> Iterator[_SecretRecorderDouble]:
    """Keep the resolver unit tests on the mandatory audited call contract."""
    recorder = _SecretRecorderDouble()
    implementation = _resolve_secret_refs

    def audited(
        config: dict[str, Any], resolver: Any, user_id: str, *, sites: AdmittedSecretSites
    ) -> tuple[dict[str, Any], list[ResolvedSecret]]:
        return implementation(config, resolver, user_id, sites=sites, recorder=cast("SecretAccessRecorder", recorder))

    monkeypatch.setitem(globals(), "resolve_secret_refs", audited)
    yield recorder
    assert recorder.settled == recorder.begun


def test_aws_access_key_id_is_a_credential_field() -> None:
    assert is_secret_field("aws_access_key_id") is True


def test_literal_aws_access_key_id_is_rejected_as_credential() -> None:
    options = {"aws_access_key_id": "literal-access-key-id"}
    assert collect_credential_field_violations(options, (("aws_access_key_id",),)) == ["aws_access_key_id"]


def test_secret_ref_is_allowed_in_aws_access_key_id() -> None:
    options = {"aws_access_key_id": {"secret_ref": "AWS_ACCESS_KEY_ID"}}
    assert collect_disallowed_secret_ref_markers(options, (("aws_access_key_id",),), emitted_option_values=()) == []


def _require_emitted_option_records() -> None:
    """Emitted option walks yield records that carry the key each value was written under."""
    assert "EmittedOptionValue" in vars(emitted_option_contract), "emitted option walks must yield EmittedOptionValue records"
    assert "emitted_option_entries" in vars(emitted_option_contract), "emitted_option_entries must yield the records"


def test_secret_ref_at_emitted_option_with_credential_name_is_refused_once() -> None:
    _require_emitted_option_records()
    marker = {"secret_ref": "AWS_ACCESS_KEY_ID"}
    entry = emitted_option_contract.EmittedOptionValue(
        path="api_key", authored_path=("api_key",), value=marker, reason="this value is written to output"
    )
    violations = collect_disallowed_secret_ref_markers({"api_key": marker}, (("api_key",),), emitted_option_values=(entry,))
    assert [(item.field_path, item.secret_name, item.emitted_reason) for item in violations] == [
        ("api_key", "AWS_ACCESS_KEY_ID", "this value is written to output")
    ]


_EMITTED_REASON = "this value is written to output"


class _AliasedEmitted(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    secret_key: Annotated[str, EmittedToOutput(_EMITTED_REASON)] = Field(alias="label")


class _DottedAliasEmitted(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    label: Annotated[str, EmittedToOutput(_EMITTED_REASON)] = Field(alias="out.data_key")


class _LabelA(BaseModel):
    kind: str = "a"
    label: Annotated[dict[str, object], EmittedToOutput(_EMITTED_REASON)]


class _LabelB(BaseModel):
    kind: str = "b"
    label: Annotated[dict[str, object], EmittedToOutput(_EMITTED_REASON)]


class _UnionEmitted(BaseModel):
    x: _LabelA | _LabelB


def _placement(model: type[BaseModel], options: dict[str, object], *declared: tuple[str, ...]) -> list[tuple[str, str, str | None]]:
    _require_emitted_option_records()
    entries = tuple(emitted_option_contract.emitted_option_entries(model, options))
    violations = collect_disallowed_secret_ref_markers(options, declared, emitted_option_values=entries)
    return [(item.field_path, item.secret_name, item.emitted_reason) for item in violations]


def test_aliased_emitted_option_written_by_its_field_name_is_refused() -> None:
    options: dict[str, object] = {"secret_key": {"secret_ref": "K"}}
    assert _placement(_AliasedEmitted, options, ("secret_key",)) == [("label", "K", _EMITTED_REASON)]


def test_control_an_emitted_option_that_is_no_declared_credential_has_the_ordinary_refusal() -> None:
    options: dict[str, object] = {"label": {"secret_ref": "K"}}
    assert _placement(_AliasedEmitted, options) == [("label", "K", None)]


def test_emitted_option_with_a_dotted_alias_is_refused() -> None:
    options: dict[str, object] = {"out.data_key": {"secret_ref": "K"}}
    assert _placement(_DottedAliasEmitted, options, ("out.data_key",)) == [("out.data_key", "K", _EMITTED_REASON)]


def test_emitted_option_declared_in_two_union_members_is_refused_once() -> None:
    options: dict[str, object] = {"x": {"label": {"api_key": {"secret_ref": "K"}}}}
    assert _placement(_UnionEmitted, options, ("x", "label", "api_key")) == [("x.label.api_key", "K", _EMITTED_REASON)]


_NAMING_REASON = "this option names a field the plugin writes"


class _NamingFirst(BaseModel):
    """The naming option precedes the declared one in field order and by name, so only the rule orders them."""

    a_naming: str
    z_declared: Annotated[str, EmittedToOutput(_EMITTED_REASON)]


class _InnerEmitted(BaseModel):
    label: Annotated[str, EmittedToOutput(_EMITTED_REASON)]


class _NamingThenNested(BaseModel):
    a_naming: str
    z_inner: _InnerEmitted


def _entries(
    model: type[BaseModel] | None, value: object, declarations: dict[str, str] | None
) -> list[tuple[str, tuple[str | int, ...], object, str]]:
    _require_emitted_option_records()
    return [
        (entry.path, entry.authored_path, entry.value, entry.reason)
        for entry in emitted_option_contract.emitted_option_entries(model, value, top_level_declarations=declarations)
    ]


def test_top_level_declarations_follow_the_model_entries() -> None:
    options: dict[str, object] = {"a_naming": "n", "z_declared": "d"}
    assert _entries(_NamingFirst, options, {"a_naming": _NAMING_REASON}) == [
        ("z_declared", ("z_declared",), "d", _EMITTED_REASON),
        ("a_naming", ("a_naming",), "n", _NAMING_REASON),
    ]


def test_top_level_declarations_follow_nested_model_entries() -> None:
    options: dict[str, object] = {"a_naming": "n", "z_inner": {"label": "l"}}
    assert _entries(_NamingThenNested, options, {"a_naming": _NAMING_REASON}) == [
        ("z_inner.label", ("z_inner", "label"), "l", _EMITTED_REASON),
        ("a_naming", ("a_naming",), "n", _NAMING_REASON),
    ]


def test_a_top_level_declaration_the_model_already_declares_keeps_the_model_reason() -> None:
    options: dict[str, object] = {"z_declared": "d"}
    assert _entries(_NamingFirst, options, {"z_declared": _NAMING_REASON}) == [("z_declared", ("z_declared",), "d", _EMITTED_REASON)]


def test_top_level_declarations_apply_without_a_config_model() -> None:
    assert _entries(None, {"naming": "n"}, {"naming": _NAMING_REASON}) == [("naming", ("naming",), "n", _NAMING_REASON)]


@pytest.mark.parametrize(
    ("value", "declarations"),
    [({"naming": "n"}, None), ("naming", {"naming": _NAMING_REASON}), ({"other": "n"}, {"naming": _NAMING_REASON})],
)
def test_control_no_config_model_yields_nothing_without_a_matching_declaration(value: object, declarations: dict[str, str] | None) -> None:
    assert _entries(None, value, declarations) == []


class FakeResolver:
    def __init__(self, secrets: dict[str, str]):
        self._secrets = secrets

    def list_refs(self, user_id: str) -> list[SecretInventoryItem]:
        return [SecretInventoryItem(name=k, scope="user", available=True) for k in self._secrets]

    def has_ref(self, user_id: str, name: str) -> bool:
        return name in self._secrets

    def resolve(self, user_id: str, name: str) -> ResolvedSecret | None:
        if name not in self._secrets:
            return None
        return ResolvedSecret(name=name, value=self._secrets[name], scope="user", fingerprint=_VALID_FINGERPRINT)


class _StructuralScopedImpostor(FakeResolver):
    """Duck-typed lookalike: has resolve_scoped but does NOT inherit the contract."""

    def resolve_scoped(self, user_id: str, name: str, scope: SecretScope) -> ResolvedSecret | None:
        del scope
        return self.resolve(user_id, name)


class _NominalScopedResolver(FakeResolver, ScopedSecretResolverContract):
    def declares_ref(self, user_id: str, name: str, scope: SecretScope | None) -> bool:
        del user_id, scope
        return name in self._secrets

    def resolve_scoped(self, user_id: str, name: str, scope: SecretScope) -> ResolvedSecret | None:
        del scope
        return self.resolve(user_id, name)


class _DeclaredScopedResolver(_NominalScopedResolver):
    def declares_ref(self, user_id: str, name: str, scope: SecretScope | None) -> bool:
        del user_id, scope
        return name in self._secrets


def _marker(*path: DocumentPathSegment, name: str, scope: SecretScope | None = None) -> AdmittedSecretSite:
    return AdmittedSecretSite(path, name, scope, "marker", "authored")


def _env(*path: DocumentPathSegment, name: str) -> AdmittedSecretSite:
    return AdmittedSecretSite(path, name, None, "env", "authored")


def _sites(*sites: AdmittedSecretSite) -> AdmittedSecretSites:
    return AdmittedSecretSites(sites)


def test_scoped_marker_rejects_structural_impostor() -> None:
    """ADR-032: scoped-marker admission is nominal (the owned ABC), never the
    runtime_checkable Protocol — a duck-typed lookalike must not be handed a
    scope-pinned credential resolution."""
    resolver = _StructuralScopedImpostor({"PINNED": "sk-1"})
    config = {"api_key": {"secret_ref": "PINNED", "secret_scope": "server"}}
    with pytest.raises(TypeError, match="ScopedSecretResolverContract"):
        resolve_secret_refs(config, resolver, "user1", sites=_sites(_marker("api_key", name="PINNED", scope="server")))


def test_scoped_marker_admits_nominal_inheritor() -> None:
    resolver = _NominalScopedResolver({"PINNED": "sk-1"})
    config = {"api_key": {"secret_ref": "PINNED", "secret_scope": "server"}}
    result, resolutions = resolve_secret_refs(config, resolver, "user1", sites=_sites(_marker("api_key", name="PINNED", scope="server")))
    assert result == {"api_key": "sk-1"}
    assert len(resolutions) == 1


@pytest.mark.parametrize("name", ("not-declared", "x" * 408))
def test_undeclared_reference_starts_no_access_record(
    name: str,
    _record_resolver_accesses: _SecretRecorderDouble,
) -> None:
    resolver = _DeclaredScopedResolver({})
    config = {"api_key": {"secret_ref": name, "secret_scope": "server"}}

    with pytest.raises(SecretResolutionError, match="Cannot resolve secret references"):
        resolve_secret_refs(config, resolver, "user1", sites=_sites(_marker("api_key", name=name, scope="server")))

    assert _record_resolver_accesses.begun == 0


def test_replaces_secret_ref_at_its_admitted_site() -> None:
    resolver = FakeResolver({"MY_KEY": "sk-123"})
    config = {"api_key": {"secret_ref": "MY_KEY"}, "model": "gpt-4"}
    result, resolutions = resolve_secret_refs(config, resolver, "user1", sites=_sites(_marker("api_key", name="MY_KEY")))
    assert result == {"api_key": "sk-123", "model": "gpt-4"}
    assert len(resolutions) == 1
    assert resolutions[0].name == "MY_KEY"
    assert resolutions[0].value == "sk-123"


def test_replaces_nested_secret_ref_at_its_admitted_site() -> None:
    resolver = FakeResolver({"DB_PASS": "hunter2"})
    config = {"database": {"host": "localhost", "password": {"secret_ref": "DB_PASS"}}}
    result, resolutions = resolve_secret_refs(config, resolver, "user1", sites=_sites(_marker("database", "password", name="DB_PASS")))
    assert result == {"database": {"host": "localhost", "password": "hunter2"}}
    assert [resolution.name for resolution in resolutions] == ["DB_PASS"]


def test_replaces_secret_refs_at_admitted_list_indices() -> None:
    resolver = FakeResolver({"TOKEN_A": "abc", "TOKEN_B": "def"})
    config = {"tokens": [{"secret_ref": "TOKEN_A"}, "literal", {"secret_ref": "TOKEN_B"}]}
    sites = _sites(_marker("tokens", 0, name="TOKEN_A"), _marker("tokens", 2, name="TOKEN_B"))
    result, resolutions = resolve_secret_refs(config, resolver, "user1", sites=sites)
    assert result == {"tokens": ["abc", "literal", "def"]}
    assert {resolution.name for resolution in resolutions} == {"TOKEN_A", "TOKEN_B"}


def test_resolves_through_a_named_list_entry() -> None:
    resolver = FakeResolver({"KEY": "resolved"})
    config = {"transforms": [{"name": "a", "options": {"k": "x"}}, {"name": "b", "options": {"api_key": {"secret_ref": "KEY"}}}]}
    sites = _sites(_marker("transforms", NamedListEntry("b"), "options", "api_key", name="KEY"))
    result, _ = resolve_secret_refs(config, resolver, "user1", sites=sites)
    assert result["transforms"][1]["options"]["api_key"] == "resolved"
    assert result["transforms"][0] == {"name": "a", "options": {"k": "x"}}


def test_replaces_exact_env_marker_at_its_admitted_site_only() -> None:
    resolver = FakeResolver({"OPENROUTER_API_KEY": "sk-or-test"})
    config = {
        "api_key": "${OPENROUTER_API_KEY}",
        "label": "prefix-${OPENROUTER_API_KEY}",
        "echo": "${OPENROUTER_API_KEY}",
    }

    result, resolutions = resolve_secret_refs(config, resolver, "user1", sites=_sites(_env("api_key", name="OPENROUTER_API_KEY")))

    assert result == {
        "api_key": "sk-or-test",
        "label": "prefix-${OPENROUTER_API_KEY}",
        "echo": "${OPENROUTER_API_KEY}",
    }
    assert [resolution.name for resolution in resolutions] == ["OPENROUTER_API_KEY"]


def test_a_reference_outside_the_admitted_sites_is_never_resolved() -> None:
    # The resolver resolves positions, never whatever the document holds: an
    # exact reference to an admitted name, in either form, at a position that
    # was not admitted stays the text the author wrote.
    resolver = FakeResolver({"KEY": "resolved-value"})
    config = {
        "sources": {"s": {"options": {"api_key": {"secret_ref": "KEY"}}}},
        "metadata": {"description": {"secret_ref": "KEY"}, "name": "${KEY}"},
        "items": [{"secret_ref": "KEY"}, "${KEY}"],
    }
    result, resolutions = resolve_secret_refs(
        config, resolver, "user1", sites=_sites(_marker("sources", "s", "options", "api_key", name="KEY"))
    )
    assert result["sources"]["s"]["options"]["api_key"] == "resolved-value"
    assert result["metadata"] == {"description": {"secret_ref": "KEY"}, "name": "${KEY}"}
    assert result["items"] == [{"secret_ref": "KEY"}, "${KEY}"]
    assert len(resolutions) == 1


def test_no_admitted_sites_resolves_nothing_and_asks_nothing() -> None:
    class Counting(FakeResolver):
        calls = 0

        def resolve(self, user_id: str, name: str) -> ResolvedSecret | None:
            Counting.calls += 1
            return super().resolve(user_id, name)

    config = {"api_key": {"secret_ref": "KEY"}, "token": "${KEY}"}
    result, resolutions = resolve_secret_refs(config, Counting({"KEY": "v"}), "user1", sites=_sites())
    assert result == config
    assert resolutions == []
    assert Counting.calls == 0


_MISMATCHES = [
    pytest.param({"other": 1}, _marker("api_key", name="KEY"), id="position-missing"),
    pytest.param({"api_key": "literal"}, _marker("api_key", name="KEY"), id="literal-at-site"),
    pytest.param({"api_key": {"secret_ref": "OTHER"}}, _marker("api_key", name="KEY"), id="different-name"),
    pytest.param(
        {"api_key": {"secret_ref": "KEY", "secret_scope": "user"}}, _marker("api_key", name="KEY", scope="server"), id="different-scope"
    ),
    pytest.param({"api_key": {"secret_ref": "KEY"}}, _env("api_key", name="KEY"), id="marker-where-env-admitted"),
    pytest.param({"api_key": "${KEY}"}, _marker("api_key", name="KEY"), id="env-where-marker-admitted"),
    pytest.param({"api_key": {"secret_ref": 42}}, _marker("api_key", name="KEY"), id="non-string-ref"),
    pytest.param({"api_key": {"secret_ref": "KEY", "extra": "y"}}, _marker("api_key", name="KEY"), id="extra-keys"),
    pytest.param({"api_key": ["${KEY}"]}, _marker("api_key", "k", name="KEY"), id="key-into-list"),
    pytest.param({"api_key": {"k": "v"}}, _marker("api_key", 0, name="KEY"), id="index-into-mapping"),
    pytest.param(
        {"transforms": [{"name": "b", "options": {"api_key": {"secret_ref": "KEY"}}}, {"name": "b", "options": {}}]},
        _marker("transforms", NamedListEntry("b"), "options", "api_key", name="KEY"),
        id="named-entry-ambiguous",
    ),
    pytest.param(
        {"transforms": [{"name": "a", "options": {"api_key": {"secret_ref": "KEY"}}}]},
        _marker("transforms", NamedListEntry("b"), "options", "api_key", name="KEY"),
        id="named-entry-absent",
    ),
]


@pytest.mark.parametrize(("config", "site"), _MISMATCHES)
def test_a_site_that_does_not_hold_its_admitted_reference_fails_closed(config: dict[str, object], site: AdmittedSecretSite) -> None:
    resolver = FakeResolver({"KEY": "resolved-value"})
    with pytest.raises(AdmittedSecretSiteMismatch) as caught:
        resolve_secret_refs(config, resolver, "user1", sites=_sites(site))
    assert caught.value.document_path == site.document_path
    assert "resolved-value" not in str(caught.value)


@pytest.mark.parametrize(
    ("config", "site"),
    [
        *_MISMATCHES,
        pytest.param(["${KEY}"], _env(0, name="KEY"), id="list-root"),
        pytest.param("${KEY}", _env("api_key", name="KEY"), id="string-root"),
        pytest.param(None, _env("api_key", name="KEY"), id="none-root"),
    ],
)
def test_the_admitted_site_walk_refuses_a_malformed_document_before_writing(config: object, site: AdmittedSecretSite) -> None:
    """The walk's own boundary: a document that does not hold the admitted reference is refused, and nothing is written."""
    before = deepcopy(config)
    asked: list[AdmittedSecretSite] = []

    def replacement(asked_site: AdmittedSecretSite, _held: object) -> str:
        asked.append(asked_site)
        return "written"

    with pytest.raises(AdmittedSecretSiteMismatch) as caught:
        replace_at_admitted_sites(config, _sites(site), replacement)
    assert caught.value.document_path == site.document_path
    assert asked == []
    assert config == before


def test_control_the_admitted_site_walk_writes_a_held_reference() -> None:
    config: dict[str, object] = {"api_key": "${KEY}", "other": "${KEY}"}
    replace_at_admitted_sites(config, _sites(_env("api_key", name="KEY")), lambda site, held: "written")
    assert config == {"api_key": "written", "other": "${KEY}"}


def test_a_replacement_that_returns_none_leaves_its_position_untouched() -> None:
    """None means "no write": the held reference and its container stay as they are; later sites still apply."""
    nested: dict[str, object] = {"api_key": "${KEY}"}
    config: dict[str, object] = {"nested": nested, "token": "${KEY}"}
    replace_at_admitted_sites(
        config,
        _sites(_env("nested", "api_key", name="KEY"), _env("token", name="KEY")),
        lambda site, held: None if site.document_path[0] == "nested" else "written",
    )
    assert config == {"nested": {"api_key": "${KEY}"}, "token": "written"}
    assert config["nested"] is nested


def test_a_container_shared_with_another_position_is_not_written_through() -> None:
    """Only the admitted position changes, even when its container is also reachable from elsewhere."""
    shared = {"api_key": {"secret_ref": "KEY"}}
    config: dict[str, object] = {"allowed": shared, "other": shared, "listed": [shared]}
    result, _ = resolve_secret_refs(
        config, FakeResolver({"KEY": "resolved-value"}), "user1", sites=_sites(_marker("allowed", "api_key", name="KEY"))
    )
    assert result == {
        "allowed": {"api_key": "resolved-value"},
        "other": {"api_key": {"secret_ref": "KEY"}},
        "listed": [{"api_key": {"secret_ref": "KEY"}}],
    }
    assert config == {"allowed": shared, "other": shared, "listed": [shared]}
    assert shared == {"api_key": {"secret_ref": "KEY"}}


def test_the_walk_hands_the_replacement_the_reference_it_holds() -> None:
    held: list[object] = []
    config: dict[str, object] = {"api_key": "${KEY}", "token": {"secret_ref": "TOKEN", "secret_scope": "user"}}
    replace_at_admitted_sites(
        config,
        _sites(_env("api_key", name="KEY"), _marker("token", name="TOKEN", scope="user")),
        lambda site, reference: held.append(reference),
    )
    assert held == ["${KEY}", {"secret_ref": "TOKEN", "secret_scope": "user"}]


def test_missing_secrets_are_all_reported_in_both_forms() -> None:
    resolver = FakeResolver({})
    config = {
        "api_key": "${OPENROUTER_API_KEY}",
        "token": {"secret_ref": "TOKEN"},
    }

    with pytest.raises(SecretResolutionError) as exc_info:
        resolve_secret_refs(
            config, resolver, "user1", sites=_sites(_env("api_key", name="OPENROUTER_API_KEY"), _marker("token", name="TOKEN"))
        )

    assert exc_info.value.missing == ["OPENROUTER_API_KEY", "TOKEN"]
    assert "TOKEN" in str(exc_info.value)


def test_does_not_mutate_original() -> None:
    import copy

    resolver = FakeResolver({"API_KEY": "secret-value"})
    original = {"key": {"secret_ref": "API_KEY"}, "nested": {"inner": {"secret_ref": "API_KEY"}}}
    original_copy = copy.deepcopy(original)
    resolve_secret_refs(
        original, resolver, "user1", sites=_sites(_marker("key", name="API_KEY"), _marker("nested", "inner", name="API_KEY"))
    )
    assert original == original_copy


def test_ordered_dict_marker_at_an_admitted_site_is_resolved() -> None:
    from collections import OrderedDict

    resolver = FakeResolver({"KEY": "resolved"})
    config = {"items": [OrderedDict({"secret_ref": "KEY"})]}
    result, resolutions = resolve_secret_refs(config, resolver, "user1", sites=_sites(_marker("items", 0, name="KEY")))
    assert result == {"items": ["resolved"]}
    assert len(resolutions) == 1


class TestRedactSecretRefsForValidation:
    """The no-resolver substitution used by export preflight."""

    def test_replaces_marker_with_placeholder(self) -> None:
        config = {"transforms": [{"plugin": "llm", "options": {"api_key": {"secret_ref": "OPENROUTER_API_KEY"}}}]}
        result = redact_secret_refs_for_validation(config)
        assert result["transforms"][0]["options"]["api_key"] == SECRET_REF_VALIDATION_PLACEHOLDER

    def test_preserves_non_marker_values(self) -> None:
        config = {"a": "literal", "b": 7, "c": {"model": "openai/gpt-4o-mini"}, "d": ["x", {"secret_ref": "K"}]}
        result = redact_secret_refs_for_validation(config)
        assert result["a"] == "literal"
        assert result["b"] == 7
        assert result["c"]["model"] == "openai/gpt-4o-mini"
        assert result["d"][0] == "x"
        assert result["d"][1] == SECRET_REF_VALIDATION_PLACEHOLDER

    def test_does_not_mutate_input(self) -> None:
        config = {"options": {"api_key": {"secret_ref": "K"}}}
        redact_secret_refs_for_validation(config)
        # Original marker is intact — only the returned deep copy is rewritten.
        assert config["options"]["api_key"] == {"secret_ref": "K"}

    def test_placeholder_is_a_nonempty_non_secret_string(self) -> None:
        assert isinstance(SECRET_REF_VALIDATION_PLACEHOLDER, str)
        assert len(SECRET_REF_VALIDATION_PLACEHOLDER) >= 8
