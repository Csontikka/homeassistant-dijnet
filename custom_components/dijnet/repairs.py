"""Repairs for Dijnet registrations that Dijnet no longer lists."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Self

import voluptuous as vol
from homeassistant.components.repairs import RepairsFlow
from homeassistant.const import CONF_USERNAME
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .controller import DijnetError, get_controller, is_controller_exists

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.data_entry_flow import FlowResult

_LOGGER = logging.getLogger(__name__)


class RemoveRegistrationFlow(RepairsFlow):
    """Removes the sensors and the device of a registration Dijnet no longer lists."""

    def __init__(self: Self, data: dict[str, Any]) -> None:
        """
        Initializes a new instance of `RemoveRegistrationFlow` class.

        Args:
          data:
            The issue data: the config entry id and the device id.
        """
        self._entry_id: str = data["entry_id"]
        self._device_id: str = data["device_id"]

    async def async_step_init(self: Self, user_input: dict[str, Any] | None = None) -> FlowResult:  # noqa: ARG002
        """Starts the flow at the confirmation."""
        return await self.async_step_confirm()

    async def async_step_confirm(  # noqa: PLR0911 - every abort is a distinct reason
        self: Self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """
        Asks for confirmation, then checks Dijnet again before removing anything.

        The decision must not rest on the list loaded at startup: if Dijnet
        cannot be read now, or lists the registration again, nothing is removed.
        """
        device = dr.async_get(self.hass).async_get(self._device_id)
        config_entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if device is None or config_entry is None:
            return self.async_create_entry(data={})

        entity_registry = er.async_get(self.hass)
        entities = [
            entry
            for entry in er.async_entries_for_device(
                entity_registry, self._device_id, include_disabled_entities=True
            )
            if entry.config_entry_id == self._entry_id
        ]

        if user_input is None:
            return self.async_show_form(
                step_id="confirm",
                data_schema=vol.Schema({}),
                description_placeholders={
                    "registration": device.name or "",
                    "account": config_entry.title,
                    "amount": _open_amount(self.hass, entities),
                },
            )

        username = config_entry.data[CONF_USERNAME]
        if not is_controller_exists(self.hass, username):
            return self.async_abort(reason="cannot_verify")
        try:
            issuers = await get_controller(self.hass, username).load_registered_issuers_now()
        except DijnetError as error:
            _LOGGER.warning("Could not check the registration on Dijnet: %s", error)
            return self.async_abort(reason="cannot_verify")
        keys = {issuer.device_key for issuer in issuers}
        # A partial page must not remove anything: every registration listed at
        # setup, other than this one, has to be in the fresh list as well.
        known = {issuer.device_key for issuer in get_controller(self.hass, username).issuers}
        known -= {identifier for _, identifier in device.identifiers}
        if not keys or not known <= keys:
            return self.async_abort(reason="cannot_verify")
        if any(identifier in keys for _, identifier in device.identifiers):
            return self.async_abort(reason="listed_again")

        for entry in entities:
            entity_registry.async_remove(entry.entity_id)
        # A device belongs to one config entry, so it is removed, not detached.
        dr.async_get(self.hass).async_remove_device(self._device_id)
        _LOGGER.warning(
            "Removed the registration %s of %s and its sensors: %s",
            device.name,
            config_entry.title,
            ", ".join(entry.entity_id for entry in entities),
        )
        return self.async_create_entry(data={})


def _open_amount(hass: HomeAssistant, entities: list[er.RegistryEntry]) -> str:
    """The unpaid amount the sensors show now, formatted as "1 234"."""
    total = 0.0
    for entry in entities:
        state = hass.states.get(entry.entity_id)
        if state is None:
            continue
        for invoice in state.attributes.get("unpaid_invoices") or []:
            try:
                total += float(invoice.get("amount") or 0)
            except (TypeError, ValueError):
                continue
    return f"{total:,.0f}".replace(",", " ")


async def async_create_fix_flow(
    hass: HomeAssistant,  # noqa: ARG001
    issue_id: str,  # noqa: ARG001
    data: dict[str, Any] | None,
) -> RepairsFlow:
    """
    Creates the flow that fixes a Dijnet issue.

    Args:
      hass:
        The Home Assistant instance.
      issue_id:
        The id of the issue.
      data:
        The issue data.

    Returns:
      The repair flow.
    """
    return RemoveRegistrationFlow(data or {})
