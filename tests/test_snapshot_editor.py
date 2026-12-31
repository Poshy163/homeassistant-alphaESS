"""Validate the snapshot action's conditional fields with Home Assistant."""

from pathlib import Path

import pytest
from homeassistant.helpers.field_visibility import get_hidden_fields
from homeassistant.helpers.service import _SERVICES_SCHEMA
from homeassistant.util.yaml import load_yaml_dict

from custom_components.alphaess import services


@pytest.fixture(scope="module")
def snapshot_fields():
    path = Path(services.__file__).with_name("services.yaml")
    actions = _SERVICES_SCHEMA(load_yaml_dict(str(path)))
    return actions[services.SERVICE_EXPORT_RAW_SNAPSHOT]["fields"]


@pytest.mark.parametrize(("data", "hidden"), [
    ({}, set()),
    ({"serial": "AA123456789"}, set()),
    ({"config_entry_id": "one"}, {"serial"}),
    ({"device_id": "charger"}, {"config_entry_id", "serial"}),
    ({"device_id": "", "config_entry_id": None}, set()),
])
def test_snapshot_target_visibility(snapshot_fields, data, hidden):
    """A selected target stays editable. Clearing it exposes the alternatives."""
    assert list(snapshot_fields) == ["device_id", "config_entry_id", "serial"]
    visible = {key: field.get("visible", True) for key, field in snapshot_fields.items()}
    assert get_hidden_fields(visible, data) == hidden


def test_snapshot_single_account_needs_no_default_target(snapshot_fields):
    """Opening the action must never select an account for the user."""
    assert all(not field.get("required") and "default" not in field for field in snapshot_fields.values())
