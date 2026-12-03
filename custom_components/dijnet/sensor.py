"""Support for Dijnet."""

import logging
from datetime import UTC, datetime
from typing import Any, Self

import homeassistant.helpers.config_validation as cv
import voluptuous as vol
from homeassistant.components.sensor import (
    PLATFORM_SCHEMA,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.config_entries import SOURCE_IMPORT, ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import PlatformNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import DeviceEntryType
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType

from .const import CONF_DOWNLOAD_DIR, DOMAIN
from .controller import (
    DijnetController,
    DijnetError,
    InvoiceIssuer,
    get_controller,
)
from .provider_names import pair_renamed
from .registrations import REMOVED, UNDECIDED, UNLISTED, classify, current_name

_LOGGER = logging.getLogger(__name__)

UNIQUE_ID_SUFFIX = "_amount"

# Entity registry option (under DOMAIN) of a sensor whose registration Dijnet
# ended: when that was first seen. It is the evidence at later setups, when the
# provider may be gone from the invoice search list too.
OPTION_REMOVED_SINCE = "registration_removed_since"

ISSUE_REMOVED = "registration_removed"
ISSUE_UNLISTED = "registration_unlisted"

PLATFORM_SCHEMA = PLATFORM_SCHEMA.extend(
    {
        vol.Required(CONF_USERNAME): cv.string,
        vol.Required(CONF_PASSWORD): cv.string,
        vol.Optional(CONF_DOWNLOAD_DIR, default=""): cv.string,
    }
)


async def async_setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    async_add_entities: AddEntitiesCallback,  # noqa: ARG001
    discovery_info: DiscoveryInfoType = None,  # noqa: ARG001
) -> None:
    """Import yaml config and initiates config flow for Dijnet integration."""
    # Check if entry config exists and skips import if it does.
    if hass.config_entries.async_entries(DOMAIN):
        _LOGGER.warning(
            "Setting up Dijnet integration from yaml is deprecated."
            "Please remove configuration from yaml."
        )
        return

    hass.async_create_task(
        hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_IMPORT},
            data=config,
        )
    )


async def async_setup_entry(
    hass: HomeAssistant, config_entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> bool:
    """
    Setup of Dijnet sensors for the specified config_entry.

    Args:
      hass:
        The Home Assistant instance.
      config_entry:
        The config entry which is used to create sensors.
      async_add_entities:
        The callback which can be used to add new entities to Home Assistant.

    Returns:
      The value indicates whether the setup succeeded.
    """
    _LOGGER.info("Setting up Dijnet sensors.")

    controller = get_controller(hass, config_entry.data[CONF_USERNAME])

    try:
        registered_invoice_issuers = await controller.get_issuers()
    except DijnetError as error:
        # Not a permanent failure (Dijnet or the network is down, or Dijnet
        # did not accept the session): let Home Assistant retry the platform
        # instead of leaving every entity unavailable until a restart.
        raise PlatformNotReady(str(error)) from error

    for registered_invoice_issuer in registered_invoice_issuers:
        _migrate_renamed_providers(hass, config_entry.entry_id, registered_invoice_issuer)

    for registered_invoice_issuer in registered_invoice_issuers:
        async_add_entities(
            [
                InvoiceAmountSensor(
                    controller, config_entry.entry_id, registered_invoice_issuer, provider
                )
                for provider in registered_invoice_issuer.providers
            ]
        )
        _LOGGER.debug("Sensor added (%s)", registered_invoice_issuer)

    async_add_entities(
        _handle_unlisted_registrations(hass, config_entry, controller, registered_invoice_issuers)
    )

    _LOGGER.info("Setting up Dijnet sensors completed.")
    return True


def _unique_id_prefix(config_entry_id: str, invoice_issuer: InvoiceIssuer) -> str:
    """The part of a sensor unique_id that precedes the provider name."""
    return f"{config_entry_id}_{invoice_issuer.issuer}_{invoice_issuer.issuer_id}_"


def _migrate_renamed_providers(
    hass: HomeAssistant, config_entry_id: str, invoice_issuer: InvoiceIssuer
) -> None:
    """
    Keeps the existing sensor when Dijnet renames a provider.

    The provider name is part of the unique_id, so without this a rename creates
    a new sensor with a new entity_id and leaves the old one unavailable, and
    everything that refers to the old entity_id silently stops seeing invoices.
    The old registry entry gets the new unique_id instead, so its entity_id,
    history and customizations stay.

    If a sensor for the new name already exists (created by a version without
    this step), nothing is changed and a warning says so. Which of the two to keep
    cannot be told safely: the user may already have moved to the new one, and
    the registry creation time is no guide, because Home Assistant restores it
    when an entity comes back under a previously deleted unique_id.

    Args:
      hass:
        The Home Assistant instance.
      config_entry_id:
        The id of the config entry the sensors belong to.
      invoice_issuer:
        The invoice issuer with the provider names Dijnet reports now.
    """
    registry = er.async_get(hass)
    prefix = _unique_id_prefix(config_entry_id, invoice_issuer)
    reported = {f"{prefix}{provider}{UNIQUE_ID_SUFFIX}" for provider in invoice_issuer.providers}

    vanished: dict[str, er.RegistryEntry] = {}
    for entry in er.async_entries_for_config_entry(registry, config_entry_id):
        unique_id = entry.unique_id
        if (
            entry.domain == "sensor"
            and unique_id.startswith(prefix)
            and unique_id.endswith(UNIQUE_ID_SUFFIX)
            and unique_id not in reported
        ):
            vanished[unique_id[len(prefix) : -len(UNIQUE_ID_SUFFIX)]] = entry

    if not vanished:
        return

    pairs = pair_renamed(list(vanished), invoice_issuer.providers)
    for old_provider, entry in vanished.items():
        new_provider = pairs.get(old_provider)
        if new_provider is None:
            _LOGGER.warning(
                "Provider '%s' of %s is no longer reported by Dijnet and no renamed "
                "provider could be matched to it unambiguously; %s is left as it is",
                old_provider,
                invoice_issuer.display_name,
                entry.entity_id,
            )
            continue

        new_unique_id = f"{prefix}{new_provider}{UNIQUE_ID_SUFFIX}"
        duplicate_id = registry.async_get_entity_id("sensor", DOMAIN, new_unique_id)
        if duplicate_id is not None:
            _LOGGER.warning(
                "Dijnet renamed provider '%s' to '%s', but %s already exists for the new "
                "name, so %s is left unavailable. Keep one of them: remove the one you do "
                "not use, and if that is the new one, restart to move its name onto the old",
                old_provider,
                new_provider,
                duplicate_id,
                entry.entity_id,
            )
            continue

        registry.async_update_entity(entry.entity_id, new_unique_id=new_unique_id)
        _LOGGER.warning(
            "Dijnet renamed provider '%s' to '%s'; %s keeps its entity_id",
            old_provider,
            new_provider,
            entry.entity_id,
        )


def _handle_unlisted_registrations(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    controller: DijnetController,
    invoice_issuers: list[InvoiceIssuer],
) -> list["InvoiceAmountSensor"]:
    """
    Deals with the sensors whose registration Dijnet no longer lists.

    A registration Dijnet ended keeps its sensor, marked removed: it is not
    missing data, and a closing invoice of it still shows. A repair offers to
    remove it. A registration that is gone without such evidence stays
    unavailable, with a repair as well. A registration that is listed again
    loses its mark and its repair.

    Args:
      hass:
        The Home Assistant instance.
      config_entry:
        The config entry the sensors belong to.
      controller:
        The Dijnet controller of the account.
      invoice_issuers:
        The registrations Dijnet lists now.

    Returns:
      The sensors of removed registrations, to be added.
    """
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    entry_id = config_entry.entry_id

    created, listed_keys, listed_providers = _listing(entry_id, invoice_issuers)

    sensors: list[InvoiceAmountSensor] = []
    issues: dict[str, tuple[str, dr.DeviceEntry, list[str]]] = {}
    for entry in er.async_entries_for_config_entry(entity_registry, entry_id):
        if entry.domain != "sensor" or not entry.unique_id.endswith(UNIQUE_ID_SUFFIX):
            continue
        since = entry.options.get(DOMAIN, {}).get(OPTION_REMOVED_SINCE)
        if entry.unique_id in created:
            if since is not None:
                entity_registry.async_update_entity_options(entry.entity_id, DOMAIN, None)
                _LOGGER.warning("Dijnet lists the registration of %s again", entry.entity_id)
            continue
        if entry.disabled_by is not None:
            continue

        device = device_registry.async_get(entry.device_id) if entry.device_id else None
        issuer = _issuer_of_device(device)
        provider = _provider_of_entry(entry, entry_id, issuer)

        verdict = classify(
            issuer.device_key if issuer else None,
            issuer.display_name if issuer else None,
            provider,
            since is not None,
            listed_keys,
            controller.invoice_providers,
            listed_providers,
        )
        if since is not None and verdict not in {REMOVED, UNDECIDED}:
            # Listed again, or superseded: the mark must not be evidence later.
            entity_registry.async_update_entity_options(entry.entity_id, DOMAIN, None)
            since = None
        if verdict == REMOVED:
            sensors.append(
                _removed_sensor(
                    entity_registry, entry, controller, entry_id, issuer, provider, since
                )
            )
        elif verdict == UNLISTED:
            _LOGGER.warning(
                "Dijnet no longer lists the registration %s, and nothing shows why; "
                "%s stays unavailable",
                issuer.display_name,
                entry.entity_id,
            )
        else:
            continue
        key = ISSUE_REMOVED if verdict == REMOVED else ISSUE_UNLISTED
        issues.setdefault(_issue_id(key, entry_id, device.id), (key, device, []))[2].append(
            provider
        )

    _sync_issues(hass, config_entry, issues)
    return sensors


def _sync_issues(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    issues: dict[str, tuple[str, dr.DeviceEntry, list[str]]],
) -> None:
    """Creates the given repairs, and deletes the others of the config entry."""
    device_registry = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(device_registry, config_entry.entry_id):
        for key in (ISSUE_REMOVED, ISSUE_UNLISTED):
            issue_id = _issue_id(key, config_entry.entry_id, device.id)
            if issue_id not in issues:
                ir.async_delete_issue(hass, DOMAIN, issue_id)
    for issue_id, (key, device, providers) in issues.items():
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=True,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=key,
            translation_placeholders={
                "registration": device.name or "",
                "providers": ", ".join(sorted(providers)),
                "account": config_entry.title,
            },
            data={"entry_id": config_entry.entry_id, "device_id": device.id},
        )


def _listing(
    config_entry_id: str, invoice_issuers: list[InvoiceIssuer]
) -> tuple[set[str], set[str], dict[str, list[str]]]:
    """
    What Dijnet lists now.

    Returns:
      The unique_ids of the sensors created from the list, the device keys of
      its rows, and the provider names that got a sensor by display name.
    """
    created: set[str] = set()
    listed_providers: dict[str, list[str]] = {}
    for issuer in invoice_issuers:
        prefix = _unique_id_prefix(config_entry_id, issuer)
        created.update(f"{prefix}{provider}{UNIQUE_ID_SUFFIX}" for provider in issuer.providers)
        listed_providers.setdefault(issuer.display_name, []).extend(issuer.providers)
    return created, {issuer.device_key for issuer in invoice_issuers}, listed_providers


def _removed_sensor(  # noqa: PLR0913, PLR0917
    entity_registry: er.EntityRegistry,
    entry: er.RegistryEntry,
    controller: DijnetController,
    config_entry_id: str,
    issuer: InvoiceIssuer,
    provider: str,
    since: str | None,
) -> "InvoiceAmountSensor":
    """The live, marked sensor of a registration Dijnet ended; marks it when first seen."""
    if since is None:
        since = datetime.now(tz=UTC).isoformat(timespec="seconds")
        entity_registry.async_update_entity_options(
            entry.entity_id, DOMAIN, {OPTION_REMOVED_SINCE: since}
        )
        _LOGGER.warning(
            "Dijnet ended the registration %s (%s); %s stays, marked removed",
            issuer.display_name,
            provider,
            entry.entity_id,
        )
    # Invoices carry the name Dijnet uses now, which a rename may have changed.
    invoice_name = (
        current_name(provider, controller.invoice_providers.get(issuer.display_name, []))
        or provider
    )
    return InvoiceAmountSensor(
        controller,
        config_entry_id,
        InvoiceIssuer(issuer.issuer_id, issuer.issuer, issuer.display_name, [provider]),
        provider,
        removed_since=since,
        invoice_provider=invoice_name,
    )


def _issue_id(key: str, config_entry_id: str, device_id: str) -> str:
    """The repair id: per config entry too, as two accounts may share a device."""
    return f"{key}_{config_entry_id}_{device_id}"


def _provider_of_entry(
    entry: er.RegistryEntry, config_entry_id: str, issuer: InvoiceIssuer | None
) -> str | None:
    """The provider name in a sensor's unique_id, None if it cannot be read."""
    if issuer is None:
        return None
    prefix = _unique_id_prefix(config_entry_id, issuer)
    if not entry.unique_id.startswith(prefix):
        return None
    return entry.unique_id[len(prefix) : -len(UNIQUE_ID_SUFFIX)] or None


def _issuer_of_device(device: dr.DeviceEntry | None) -> InvoiceIssuer | None:
    """The registration a device was created for, read back from the device."""
    if device is None:
        return None
    for domain, identifier in device.identifiers:
        if domain == DOMAIN and "|" in identifier:
            issuer, issuer_id = identifier.rsplit("|", 1)
            return InvoiceIssuer(issuer_id, issuer, device.name or issuer_id, [])
    return None


class InvoiceAmountSensor(SensorEntity):
    """Represents an invoice amount sensor."""

    def __init__(  # noqa: PLR0913
        self: Self,
        controller: DijnetController,
        config_entry_id: str,
        invoice_issuer: InvoiceIssuer,
        provider: str,
        *,
        removed_since: str | None = None,
        invoice_provider: str | None = None,
    ) -> None:
        """
        Initializes a new instance of `InvoiceAmountSensor` class.

        Args:
          controller:
            The Dijnet controller.
          config_entry_id:
            The unique id of the config entry.
          invoice_issuer:
            The invoice issuer.
          provider:
            The invoice provider.
          removed_since:
            When the registration was first seen ended by Dijnet, if it was.
          invoice_provider:
            The provider name on the invoices, if it differs from `provider`.
        """
        self._controller = controller
        self._removed_since = removed_since
        self._invoice_issuer = invoice_issuer
        self._state = None
        self._attr_unique_id = (
            f"{_unique_id_prefix(config_entry_id, invoice_issuer)}{provider}{UNIQUE_ID_SUFFIX}"
        )
        self._provider = provider
        self._invoice_provider = invoice_provider or provider
        self.entity_description = SensorEntityDescription(
            key="invoice_amount",
            device_class=SensorDeviceClass.MONETARY,
            native_unit_of_measurement="Ft",
            name=f"Dijnet - {provider} fizetendő összeg",
        )

    @property
    def device_info(self: Self) -> DeviceInfo:
        """Returns the device information."""
        return DeviceInfo(
            entry_type=DeviceEntryType.SERVICE,
            configuration_url="https://dijnet.hu/",
            manufacturer="Dijnet Zrt",
            identifiers={
                (DOMAIN, self._invoice_issuer.issuer + "|" + self._invoice_issuer.issuer_id)
            },
            name=self._invoice_issuer.display_name,
        )

    async def async_update(self: Self) -> None:
        """Called when the entity should update its state."""
        invoices = [
            invoice
            for invoice in await self._controller.get_unpaid_invoices()
            if invoice.display_name == self._invoice_issuer.display_name
            and invoice.provider == self._invoice_provider
        ]
        self._attr_native_value = sum([invoice.amount for invoice in invoices])
        attributes: dict[str, Any] = {
            "unpaid_invoices": [invoice.to_dictionary() for invoice in invoices]
        }
        if self._removed_since is not None:
            attributes["registration_removed"] = True
            attributes[OPTION_REMOVED_SINCE] = self._removed_since
        self._attr_extra_state_attributes = attributes
