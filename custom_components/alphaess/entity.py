"""Entity descriptions and shared entity helpers for AlphaESS."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import BinarySensorEntityDescription
from homeassistant.components.button import ButtonEntityDescription
from homeassistant.components.number import NumberEntityDescription
from homeassistant.components.sensor import SensorEntityDescription
from homeassistant.components.switch import SwitchEntityDescription
from homeassistant.components.time import TimeEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.entity import Entity
from homeassistant.util import slugify

from .const import CONF_USE_HA_ENTITY_IDS


def default_object_id(serial: str, name: str) -> str:
    """Return the object ID of the documented entity ID, ``<serial>_<name>``.

    Compatibility mode supplies
    ``<domain>.<serial>_<name>`` for new entities. Existing registry
    entries retain their current IDs.
    """
    return slugify(f"{serial} {name}")


def configure_entity_identity(
    entity: Entity, entry: ConfigEntry, serial: str, name: str, entity_id_format: str,
) -> None:
    """Choose defaults for new entities without changing their registry identity.

    Native naming leaves the ID unset so Core can use the translated entity
    name and device context. Both modes keep the historical unique ID, which
    gives registered entities precedence over these defaults on every reload.
    """
    if entry.options.get(CONF_USE_HA_ENTITY_IDS, False):
        entity._attr_has_entity_name = True
        entity._attr_translation_key = slugify(name)
    else:
        entity._attr_name = name
        entity.entity_id = entity_id_format.format(default_object_id(serial, name))


@dataclass(frozen=True)
class AlphaESSSensorDescription(SensorEntityDescription):
    """Class to describe an AlphaESS sensor."""

    native_value: Callable[
                      [str | int | float], str | int | float
                  ] | None = lambda val: val


@dataclass(frozen=True)
class AlphaESSButtonDescription(ButtonEntityDescription):
    """Class to describe an AlphaESS Button."""

    native_value: Callable[
                      [str | int | float], str | int | float
                  ] | None = lambda val: val


@dataclass(frozen=True)
class AlphaESSBinarySensorDescription(BinarySensorEntityDescription):
    """Class to describe an AlphaESS Binary Sensor."""

    direction: int | None = None


@dataclass(frozen=True)
class AlphaESSNumberDescription(NumberEntityDescription):
    """Class to describe an AlphaESS Number."""

    native_value: Callable[
                      [str | int | float], str | int | float
                  ] | None = lambda val: val


@dataclass(frozen=True)
class AlphaESSSwitchDescription(SwitchEntityDescription):
    """Class to describe an AlphaESS Switch."""

    coordinator_key: str | None = None


@dataclass(frozen=True)
class AlphaESSTimeDescription(TimeEntityDescription):
    """Class to describe an AlphaESS Time entity."""

    coordinator_key: str | None = None
