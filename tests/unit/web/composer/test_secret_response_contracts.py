"""Secret discovery closes metadata shapes without introducing secret values."""

from __future__ import annotations

import json
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import MappingProxyType
from typing import get_args, get_type_hints

import pytest
from pydantic import BaseModel

from elspeth.contracts.errors import FrameworkBugError
from elspeth.contracts.secrets import SecretInventoryItem, SecretScope, SecretUnavailabilityReason
from elspeth.web.composer.discovery_response import NamedDiscoveryWire, admit_discovery_result, serialize_admitted_discovery_result
from elspeth.web.composer.response_contracts import ResponseContract
from elspeth.web.composer.tools._registry import response_contract_for
from elspeth.web.composer.tools.secrets import (
    SecretInventoryItemPayload,
    SecretRefStatusPayload,
    _encode_secret_inventory,
    _encode_secret_inventory_item,
    _encode_secret_status,
)
from tests.unit.web.composer.test_tools import _empty_state, _mock_catalog, _SecretServiceDouble, execute_tool


def _contract(name: str) -> ResponseContract:
    contract = response_contract_for(name)
    assert contract is not None, f"{name} needs its producer-selected response contract"
    return contract


def _item() -> dict[str, object]:
    return {"name": "ref", "scope": "user", "available": True, "source_kind": "stored", "reason": None}


def test_list_secret_refs_inventory_item_contract() -> None:
    service = _SecretServiceDouble()
    service.list_refs.return_value = [SecretInventoryItem(name="ref", scope="user", available=True, source_kind="stored")]
    result = execute_tool("list_secret_refs", {}, _empty_state(), _mock_catalog(), secret_service=service, user_id="response-test")
    assert result.success
    items = result.to_dict()["data"]
    wire = admit_discovery_result("list_secret_refs", result).to_dict()["data"]
    assert isinstance(items, list) and isinstance(items[0], dict)
    assert isinstance(wire, list) and isinstance(wire[0], dict)
    keys = ["name", "scope", "available", "source_kind", "reason"]
    assert list(SecretInventoryItemPayload.__annotations__) == list(items[0]) == list(wire[0]) == keys
    assert get_type_hints(SecretInventoryItemPayload) == {
        "name": str,
        "scope": SecretScope,
        "available": bool,
        "source_kind": str,
        "reason": SecretUnavailabilityReason | None,
    }
    assert get_type_hints(_encode_secret_inventory_item)["return"] is SecretInventoryItemPayload
    assert get_type_hints(_encode_secret_inventory)["return"] == list[SecretInventoryItemPayload]


def test_validate_secret_ref_unlisted_status_contract() -> None:
    service = _SecretServiceDouble()
    result = execute_tool(
        "validate_secret_ref", {"name": "UNLISTED"}, _empty_state(), _mock_catalog(), secret_service=service, user_id="response-test"
    )
    assert result.success
    status = result.to_dict()["data"]
    wire = admit_discovery_result("validate_secret_ref", result).to_dict()["data"]
    assert isinstance(status, dict) and isinstance(wire, dict)
    assert list(SecretRefStatusPayload.__annotations__) == list(status) == list(wire) == ["name", "available"]
    assert get_type_hints(SecretRefStatusPayload) == {"name": str, "available": bool}
    assert get_type_hints(_encode_secret_status)["return"] == SecretInventoryItemPayload | SecretRefStatusPayload


def test_every_secret_answer_is_a_named_discovery_wire() -> None:
    named = get_args(NamedDiscoveryWire.__value__)
    assert SecretInventoryItemPayload in named
    assert list[SecretInventoryItemPayload] in named
    assert SecretRefStatusPayload in named


@pytest.mark.parametrize(
    "case",
    [
        "empty_inventory",
        "inventory",
        "matched_ready",
        "matched_unavailable",
        "matched_env_unavailable",
        "unmatched_unavailable",
        "unmatched_ready",
    ],
)
def test_real_secret_producers_preserve_legacy_bytes(case: str) -> None:
    ready = SecretInventoryItem(name="clé", scope="user", available=True, source_kind="stored")
    unavailable = SecretInventoryItem(name="TEAM_REF", scope="org", available=False, source_kind="stored", reason="value_decryption_failed")
    server = SecretInventoryItem(name="SERVER_REF", scope="server", available=True, source_kind="env")
    service = _SecretServiceDouble()
    service.list_refs.return_value = []
    service.has_ref.return_value = False
    arguments: dict[str, object] = {}
    tool_name = "list_secret_refs" if case in {"empty_inventory", "inventory"} else "validate_secret_ref"
    if case == "inventory":
        service.list_refs.return_value = [ready, unavailable, server]
    elif case == "matched_ready":
        service.list_refs.return_value = [unavailable]
        service.has_ref.return_value = True
        arguments = {"name": "TEAM_REF"}
    elif case == "matched_unavailable":
        service.list_refs.return_value = [ready]
        arguments = {"name": "clé"}
    elif case == "matched_env_unavailable":
        service.list_refs.return_value = [server]
        arguments = {"name": "SERVER_REF"}
    elif case.startswith("unmatched_"):
        service.has_ref.return_value = case == "unmatched_ready"
        arguments = {"name": "UNLISTED"}
    result = execute_tool(tool_name, arguments, _empty_state(), _mock_catalog(), secret_service=service, user_id="response-test")
    assert result.success
    _contract(tool_name)
    admitted = admit_discovery_result(tool_name, result)
    fixture = json.loads(Path(__file__).with_name("secret_response_legacy_wire.json").read_text())
    assert serialize_admitted_discovery_result(admitted) == fixture["cases"][case]
    assert admitted.response is not None
    assert admitted.response.readmit(_contract(tool_name)).to_wire() == admitted.response.to_wire()


@pytest.mark.parametrize(
    "field,value", [("name", 7), ("scope", "private-value"), ("available", 1), ("source_kind", None), ("reason", "private-value")]
)
def test_secret_inventory_rejects_wrong_owned_scalar(field: str, value: object) -> None:
    item = _item()
    item[field] = value
    contract = _contract("list_secret_refs")
    with pytest.raises(FrameworkBugError) as caught:
        contract.admit([item])
    assert "private-value" not in str(caught.value)


@pytest.mark.parametrize("tool_name", ["list_secret_refs", "validate_secret_ref"])
def test_secret_inventory_rejects_extra_and_missing_fields(tool_name: str) -> None:
    contract = _contract(tool_name)
    for item in ({**_item(), "value": "PRIVATE_MATERIAL"}, {key: value for key, value in _item().items() if key != "reason"}):
        candidate = [item] if tool_name == "list_secret_refs" else item
        with pytest.raises(FrameworkBugError) as caught:
            contract.admit(candidate)
        assert "PRIVATE_MATERIAL" not in str(caught.value)


@pytest.mark.parametrize("available,reason", [(True, "env_var_not_set"), (False, None)])
def test_secret_inventory_rejects_incoherent_availability(available: bool, reason: str | None) -> None:
    with pytest.raises(FrameworkBugError):
        _contract("list_secret_refs").admit([{**_item(), "available": available, "reason": reason}])


def test_unmatched_ref_has_its_own_closed_shape() -> None:
    contract = _contract("validate_secret_ref")
    for available in (False, True):
        value = {"name": "", "available": available}
        assert contract.admit(value).to_wire() == value
    for malformed in ({"name": "ref", "available": "yes"}, {"name": "ref"}, {"name": "ref", "available": False, "reason": None}):
        with pytest.raises(FrameworkBugError):
            contract.admit(malformed)


def test_secret_admission_owns_immutable_copy_and_fresh_wire() -> None:
    raw = _item()
    contract = _contract("list_secret_refs")
    admitted = contract.admit([MappingProxyType(raw)])
    raw["name"] = "changed"
    wire = admitted.to_wire()
    assert isinstance(wire, list)
    assert wire == [_item()]
    wire.clear()
    assert admitted.to_wire() == [_item()]
    assert admitted.readmit(contract).to_wire() == [_item()]
    with pytest.raises(FrameworkBugError):
        admitted.readmit(_contract("validate_secret_ref"))


def test_secret_admission_rechecks_nominal_records_and_refuses_impostors() -> None:
    contract = _contract("list_secret_refs")
    valid = SecretInventoryItem(name="ref", scope="user", available=True, source_kind="stored")
    assert contract.admit((valid,)).to_wire() == [_item()]
    with pytest.raises(FrozenInstanceError):
        valid.name = "changed"
    malformed = SecretInventoryItem(name=7, scope="user", available=True)
    with pytest.raises(FrameworkBugError):
        contract.admit((malformed,))

    class InventoryImpostor(BaseModel):
        name: str = "ref"

    with pytest.raises(FrameworkBugError):
        contract.admit([InventoryImpostor()])
    with pytest.raises(FrameworkBugError):
        contract.admit({"items": []})
