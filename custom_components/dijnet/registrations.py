"""
Tells why a sensor that exists in the registry got no entity at setup.

Sensors are created from the registered-providers table of Dijnet, one device
per row. A sensor whose row is gone stays in the entity registry with no entity,
and Home Assistant shows it as unavailable for good. That is right while Dijnet
cannot be read, but wrong when Dijnet itself ended the registration: in 2026-12
Dijnet removed "MVM Next - Földgáz" and a Telekom registration, emailed the user
about it, and the leftover sensors looked like missing data from then on.

A registration counts as removed by Dijnet only on positive evidence: the
provider list loaded and parsed, it is not empty, the row of the sensor's
registration is missing from it, and the provider still appears in the invoice
search list (Dijnet keeps providers with invoice history there) or was already
marked removed at an earlier setup. Everything else keeps its present meaning.

One exception to the evidence: if a listed registration with the same display
name carries the same provider (the user registered again under a new id), the
invoices belong to that one. A live sensor for the old one would show the same
invoices twice, so the old one is only offered for removal.

This module has no Home Assistant imports so it can be tested on its own.
"""

from __future__ import annotations

from .provider_names import pair_renamed

# The registration was ended by Dijnet: the sensor stays, marked removed.
REMOVED = "removed"
# The row is gone but nothing shows that Dijnet ended it: unavailable, with a repair.
UNLISTED = "unlisted"
# The row is still there, only the provider is not: a rename that was not paired.
UNMATCHED = "unmatched"
# Nothing can be told: an empty list, or a sensor without a readable device.
UNDECIDED = "undecided"


def current_name(provider: str, names: list[str]) -> str | None:
    """The name under which `names` lists `provider` now, renamed or not; None if absent."""
    if provider in names:
        return provider
    return pair_renamed([provider], names).get(provider)


def classify(  # noqa: PLR0913, PLR0917
    device_key: str | None,
    display_name: str | None,
    provider: str | None,
    marked: bool,
    listed_device_keys: set[str],
    invoice_providers: dict[str, list[str]],
    listed_providers: dict[str, list[str]] | None = None,
) -> str:
    """
    Classifies a sensor that got no entity at setup.

    Args:
      device_key:
        "<issuer>|<issuer_id>" of the sensor's device, None if it has none.
      display_name:
        The registration's display name (the device name), None if unknown.
      provider:
        The provider name taken from the sensor's unique_id, None if unreadable.
      marked:
        The sensor was classified removed at an earlier setup.
      listed_device_keys:
        "<issuer>|<issuer_id>" of every row of the registered-providers table.
      invoice_providers:
        Provider names of the invoice search list, by registration display name.
      listed_providers:
        Provider names that got a sensor now, by registration display name.

    Returns:
      One of REMOVED, UNLISTED, UNMATCHED, UNDECIDED.
    """
    if not listed_device_keys or device_key is None or provider is None:
        return UNDECIDED
    if device_key in listed_device_keys:
        return UNMATCHED
    if current_name(provider, (listed_providers or {}).get(display_name or "", [])):
        return UNLISTED
    if marked:
        return REMOVED
    if current_name(provider, invoice_providers.get(display_name or "", [])):
        return REMOVED
    return UNLISTED
