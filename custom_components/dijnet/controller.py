"""Module for Dijnet controller."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import date, datetime, timedelta
from os import makedirs, path, remove
from typing import TYPE_CHECKING, Any, Self

import aiohttp
import anyio
import pytz
import yaml
from homeassistant.util import Throttle, slugify
from pyquery import PyQuery

from .const import DATA_CONTROLLER, DOMAIN
from .dijnet_session import DijnetSession

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


class DijnetError(Exception):
    """Dijnet could not be used for now; worth trying again later."""


class DijnetPageError(DijnetError):
    """
    Dijnet answered with a page the integration cannot read.

    Almost always the login screen, which is what Dijnet serves when
    it does not accept the session that the request carries.
    """


class DijnetConnectionError(DijnetError):
    """Dijnet could not be reached: DNS, connection or timeout error."""


class DijnetAuthError(DijnetError):
    """Dijnet did not accept the username and password."""


MIN_DATE = "1990-01-01"
DATE_FORMAT = "%Y.%m.%d"
MIN_TIME_BETWEEN_UPDATES = timedelta(hours=3)
MIN_TIME_BETWEEN_ISSUER_UPDATES = timedelta(days=1)
# After a failed page load, do not log in again for this long. Home
# Assistant retries a not-ready platform on its own schedule, and every
# attempt would otherwise be another login on dijnet.hu.
RETRY_COOLDOWN = timedelta(minutes=15)
# A rejected login is retried far less often: when the password has changed,
# a retry every RETRY_COOLDOWN would be close to a hundred failed logins a day.
AUTH_RETRY_COOLDOWN = timedelta(hours=2)
# Home Assistant waits 60 seconds for a platform to set up, and when that runs
# out it gives up for good, without retrying. A load that hangs (packets
# dropped instead of refused) must fail before that, as a retryable error.
ISSUER_LOAD_TIMEOUT = 45
PAID_INVOICES_FILENAME = ".dijnet_paid_invoices_{0}.yaml"
REGISTRY_FILENAME = ".dijnet_registry_{0}.yaml"
ATTR_REGISTRY_NEXT_QUERY_DATE = "next_query_date"

ATTR_PROVIDER = "provider"
ATTR_DISPLAY_NAME = "display_name"
ATTR_INVOICE_NO = "invoice_no"
ATTR_ISSUANCE_DATE = "issuance_date"
ATTR_DEADLINE = "deadline"
ATTR_AMOUNT = "amount"
ATTR_PAYMENT_METHOD = "payment_method"
PAID_KEY = "paid"
ATTR_PAID_AT = "paid_at"

TZ = pytz.timezone("Europe/Budapest")

# The bank collects the invoice (direct debit). Substring match on the state
# column. "Beszedésre vár" appeared in 2026-10, before "Beszedés alatt".
COLLECTION_STATES = ["Csoportos beszedés", "Beszedésre vár", "Beszedés alatt"]


class InvoiceIssuer:
    """Represents an invoice issuer."""

    def __init__(
        self: Self, issuer_id: str, issuer_name: str, display_name: str, providers: list[str]
    ) -> None:
        """
        Initialize a new instance of InvoiceIssuer class.

        Args:
          issuer_id:
            The registration ID at the invoice issuer.
          issuer_name:
            The name of the invoice issuer.
          display_name:
            The display name of the registration.
          providers:
            The list of providers belongs to issuer.
        """
        self._issuer_id = issuer_id
        self._issuer_name = issuer_name
        self._display_name = display_name
        self._providers = providers

    def __str__(self: Self) -> str:
        """Returns the string representation of the class."""
        return f"{self.issuer} - {self.issuer_id} - {self.display_name} - {self.providers}"

    @property
    def issuer_id(self: Self) -> str:
        """Gets the invoice issuer id."""
        return self._issuer_id

    @property
    def display_name(self: Self) -> str:
        """Gets the display name."""
        return self._display_name

    @property
    def issuer(self: Self) -> str:
        """Gets the invoice issuer name."""
        return self._issuer_name

    @property
    def providers(self: Self) -> list[str]:
        """Gets the list of providers belongs to the issuer"""
        return self._providers

    @property
    def device_key(self: Self) -> str:
        """The device identifier of the registration: "<issuer>|<issuer_id>"."""
        return f"{self._issuer_name}|{self._issuer_id}"


class Invoice:
    """Represents an invoice."""

    def __init__(  # noqa: PLR0913, PLR0917
        self: Self,
        provider: str,
        display_name: str,
        invoice_no: str,
        issuance_date: datetime,
        amount: int,
        deadline: datetime,
        payment_method: str | None = None,
    ):
        """
        Initialize a new instance of Invoice class.

        Args:
          provider:
            The provider.
          display_name:
            The display name.
          invoice_no:
            The invoice number.
          issuance_date:
            The issuance date.
          amount:
            The invoice amount.
          deadline:
            The deadline.
          payment_method:
            The raw text of the invoice state column on the Dijnet website.
            It carries the payment method ("Csoportos beszedes") next to the
            payment state, and Dijnet is free to reword it, so it is stored
            verbatim and interpreted by the consumer.
        """
        self._provider = provider
        self._display_name = display_name
        self._invoice_no = invoice_no
        self._issuance_date = issuance_date
        self._amount = amount
        self._deadline = deadline
        self._payment_method = payment_method

    @property
    def provider(self: Self) -> str:
        """Gets the provider."""
        return self._provider

    @property
    def display_name(self: Self) -> str:
        """Gets the display name."""
        return self._display_name

    @property
    def invoice_no(self: Self) -> str:
        """Gets the invoice number."""
        return self._invoice_no

    @property
    def issuance_date(self: Self) -> datetime:
        """Gets the issuance date."""
        return self._issuance_date

    @property
    def amount(self: Self) -> int:
        """Gets the issuance date."""
        return self._amount

    @property
    def deadline(self: Self) -> datetime:
        """Gets the deadline."""
        return self._deadline

    @property
    def payment_method(self: Self) -> str | None:
        """Gets the raw state column text of the invoice."""
        return self._payment_method

    def __eq__(self: Self, obj: object):
        """Implements the equality operator."""
        return (
            isinstance(obj, Invoice)
            and obj.provider == self.provider
            and obj.invoice_no == self.invoice_no
        )

    def __hash__(self: Self) -> int:
        """Implements hash so Invoice is hashable (based on provider and invoice_no)."""
        return hash((self.provider, self.invoice_no))

    def to_dictionary(self: Self) -> dict[str, Any]:
        """
        Converts the paid invoice to a dictionary.

        Returns:
          The dictionary contains information of paid invoice.
        """
        return {
            ATTR_PROVIDER: self._provider,
            ATTR_DISPLAY_NAME: self.display_name,
            ATTR_INVOICE_NO: self.invoice_no,
            ATTR_ISSUANCE_DATE: self.issuance_date,
            ATTR_AMOUNT: self.amount,
            ATTR_DEADLINE: self.deadline,
            ATTR_PAYMENT_METHOD: self.payment_method,
        }

    def __str__(self: Self):
        """Returns the string representation of the class."""
        return self.to_dictionary().__str__()


class PaidInvoice(Invoice):
    """Represents a paid invoice."""

    def __init__(  # noqa: PLR0913, PLR0917
        self: Self,
        provider: str,
        display_name: str,
        invoice_no: str,
        issuance_date: datetime,
        amount: int,
        deadline: datetime,
        paid_at: datetime,
        payment_method: str | None = None,
    ) -> None:
        """
        Initialize a new instance of Invoice class.

        Args:
          provider:
            The provider.
          display_name:
            The display name.
          invoice_no:
            The invoice number.
          issuance_date:
            The issuance date.
          amount:
            The invoice amount.
          deadline:
            The deadline.
          paid_at:
            The date of payment.
          payment_method:
            The raw text of the invoice state column on the Dijnet website.
        """
        super().__init__(
            provider, display_name, invoice_no, issuance_date, amount, deadline, payment_method
        )
        self._paid_at = paid_at

    @property
    def paid_at(self: Self) -> datetime:
        """Gets the date of payment."""
        return self._paid_at

    @staticmethod
    def from_dictionary(dictionary: dict[str, Any]) -> PaidInvoice:
        """
        Converts a dictionary to PaidInvoice instance.

        Args:
          dictionary:
            The dictionary to convert.

        Returns:
            The converted paid invoice.
        """
        return PaidInvoice(
            dictionary[ATTR_PROVIDER],
            dictionary[ATTR_DISPLAY_NAME],
            dictionary[ATTR_INVOICE_NO],
            dictionary[ATTR_ISSUANCE_DATE].date().isoformat()
            if isinstance(dictionary[ATTR_ISSUANCE_DATE], datetime)
            else dictionary[ATTR_ISSUANCE_DATE],
            dictionary[ATTR_AMOUNT],
            dictionary[ATTR_DEADLINE].date().isoformat()
            if isinstance(dictionary[ATTR_DEADLINE], datetime)
            else dictionary[ATTR_DEADLINE],
            dictionary[ATTR_PAID_AT],
            dictionary.get(ATTR_PAYMENT_METHOD),
        )

    def to_dictionary(self: Self) -> dict[str, Any]:
        """
        Converts the paid invoice to a dictionary.

        Returns:
          The dictionary contains information of paid invoice.
        """
        res = super().to_dictionary()
        res[ATTR_PAID_AT] = self.paid_at

        return res


class DijnetController:
    """Responsible for providing data from Dijnet website."""

    def __init__(
        self: Self,
        username: str,
        password: str,
        download_dir: str | None = None,
        encashment_reported_as_paid_after_deadline: bool = False,
    ) -> None:
        """
        Initialize a new instance of DijnetController class.

        Args:
          username:
            The registered username.
          password:
            The password for user.
          download_dir:
            Optional download directory. If set then the invoice
            files are downloaded to that location.
          encashment_reported_as_paid_after_deadline:
            The value indicates whether the encashment
            should be reported as paid after deadline,
        """
        self._username = username
        self._password = password
        self._download_dir = download_dir
        self._encashment_reported_as_paid_after_deadline = (
            encashment_reported_as_paid_after_deadline
        )
        self._registry: dict[str, str] = None
        self._unpaid_invoices: list[Invoice] = []
        self._paid_invoices: list[Invoice] = []
        self._issuers: list[InvoiceIssuer] = []
        # Provider names of the invoice search list, by registration display
        # name. It keeps providers whose registration Dijnet has ended.
        self._invoice_providers: dict[str, list[str]] = {}
        self._issuers_failed_at: datetime | None = None
        self._issuers_retry_after = RETRY_COOLDOWN
        self._issuers_updated_at: datetime | None = None
        self._remove_old_files()

    def _remove_old_files(self: Self) -> None:
        """
        Removes the old registry and paid invoices files,
        because they could be corrupted if multiple accounts handled.
        """
        # remove old registry and paid invoice files (they might be corrupted)
        if path.exists(".dijnet_paid_invoices.yaml"):
            try:
                remove(".dijnet_paid_invoices.yaml")
            except Exception:  # noqa: BLE001
                _LOGGER.warning("Failed to remove .dijnet_paid_invoices.yaml file")

        if path.exists(".dijnet_registry.yaml"):
            try:
                remove(".dijnet_registry.yaml")
            except Exception:  # noqa: BLE001
                _LOGGER.warning("Failed to remove .dijnet_registry.yaml file")

    async def get_unpaid_invoices(self: Self) -> list[Invoice]:
        """
        Gets the list of unpaid invoices.

        Returns:
          The list of unpaid invoices.
        """
        await self.update_invoices()
        return self._unpaid_invoices

    async def get_paid_invoices(self: Self) -> list[Invoice]:
        """
        Gets the list of paid invoices.

        Returns:
          The list of paid invoices.
        """
        await self.update_invoices()
        return self._paid_invoices

    async def get_issuers(self: Self) -> list[InvoiceIssuer]:
        """
        Gets the list of registered invoice issuers.

        Returns:
          The list of registered invoice issuers.
        """
        await self.update_registered_issuers()
        return self._issuers

    @property
    def invoice_providers(self: Self) -> dict[str, list[str]]:
        """Provider names of the invoice search list, by registration display name."""
        return self._invoice_providers

    @property
    def issuers(self: Self) -> list[InvoiceIssuer]:
        """The registered issuers loaded last, without contacting Dijnet."""
        return self._issuers

    async def load_registered_issuers_now(self: Self) -> list[InvoiceIssuer]:
        """
        Loads the registered issuers from Dijnet right now, past the daily limit.

        For a decision that must not rest on a list loaded earlier, such as
        removing the sensors of a registration Dijnet no longer lists. The list
        kept in memory is not changed.

        Returns:
          The list of registered invoice issuers.

        Raises:
          DijnetError:
            Dijnet could not be reached, did not accept the login, or
            answered with a page that cannot be read.
        """
        if (
            self._issuers_failed_at is not None
            and self._issuers_retry_after == AUTH_RETRY_COOLDOWN
            and datetime.now(tz=TZ) - self._issuers_failed_at < AUTH_RETRY_COOLDOWN
        ):
            # A rejected login is not tried again before its cooldown, from here
            # either: every try would count against the account.
            raise DijnetAuthError("Dijnet did not accept the login recently")
        try:
            async with asyncio.timeout(ISSUER_LOAD_TIMEOUT):
                issuers, _ = await self._load_registered_issuers()
        except Exception as error:
            failure = self._issuer_failure(error)
            if failure is error:
                raise
            raise failure from error
        return issuers

    async def update_registered_issuers(self: Self) -> None:
        """
        Updates the registered issuers list, at most once a day.

        Not a Throttle: a Throttle counts a failed call as a call, so the
        retry that follows a failure would get the empty list from memory
        for a whole day, and the platform would set up with no sensors.
        Only a successful load starts the one-day wait here.

        A failed refresh keeps a list that was loaded before; it raises only
        when there is no list yet.

        Raises:
          DijnetError:
            Dijnet could not be reached, did not accept the login, or
            answered with a page that cannot be read.
        """
        now = datetime.now(tz=TZ)
        if (
            self._issuers_updated_at is not None
            and now - self._issuers_updated_at < MIN_TIME_BETWEEN_ISSUER_UPDATES
        ):
            return

        if self._issuers_failed_at is not None:
            since = now - self._issuers_failed_at
            if since < self._issuers_retry_after:
                if self._issuers_updated_at is not None:
                    return
                # Answer from memory: no login, no request, nothing for Dijnet
                # to count against the account.
                wait = int((self._issuers_retry_after - since).total_seconds())
                raise DijnetError(
                    f"Waiting {wait} more seconds before contacting Dijnet again "
                    "after the previous failure"
                )

        try:
            async with asyncio.timeout(ISSUER_LOAD_TIMEOUT):
                issuers, invoice_providers = await self._load_registered_issuers()
        except Exception as error:
            # Whatever went wrong, it must not end in a platform that gave up
            # for good: Dijnet down, the network down, DNS, a timeout, a
            # maintenance page, or a page whose layout cannot be parsed.
            failure = self._issuer_failure(error)
            self._issuers_failed_at = datetime.now(tz=TZ)
            self._issuers_retry_after = (
                AUTH_RETRY_COOLDOWN if isinstance(failure, DijnetAuthError) else RETRY_COOLDOWN
            )
            if isinstance(failure, DijnetAuthError):
                _LOGGER.error(  # noqa: TRY400 - a rejected login needs no traceback
                    "Dijnet did not accept the login of %s. If the password was "
                    "changed, update it in the integration; the next try is in %s",
                    self._username,
                    self._issuers_retry_after,
                )
            if self._issuers_updated_at is not None:
                _LOGGER.warning(
                    "Could not refresh the Dijnet provider list, keeping the one loaded at %s: %s",
                    self._issuers_updated_at,
                    failure,
                )
                return
            if failure is error:
                raise
            raise failure from error

        self._issuers = issuers
        self._invoice_providers = invoice_providers
        self._issuers_updated_at = datetime.now(tz=TZ)
        self._issuers_failed_at = None

    @staticmethod
    def _issuer_failure(error: Exception) -> DijnetError:
        """The DijnetError that stands for an error of the issuer load."""
        if isinstance(error, DijnetError):
            return error
        if isinstance(error, (aiohttp.ClientError, TimeoutError)):
            return DijnetConnectionError(f"Could not reach Dijnet: {error or type(error).__name__}")
        if isinstance(error, (ValueError, KeyError)):
            # Expected while Dijnet is in maintenance: the login gets an HTML
            # page where it expects JSON. No traceback for every retry.
            _LOGGER.warning("Dijnet answered with a page that could not be read: %r", error)
        else:
            _LOGGER.exception("Dijnet answered with a page that could not be read")
        return DijnetPageError(f"Dijnet answered with an unreadable page: {error!r}")

    async def _load_registered_issuers(
        self: Self,
    ) -> tuple[list[InvoiceIssuer], dict[str, list[str]]]:
        """
        Loads the registered issuers from Dijnet.

        Returns:
          The list of registered invoice issuers, and the provider names of the
          invoice search list by registration display name.
        """
        issuers: list[InvoiceIssuer] = []

        _LOGGER.debug("Updating issuers.")

        async with DijnetSession() as session:
            await session.get_root_page()

            if not await session.post_login(self._username, self._password):
                raise DijnetAuthError("Dijnet did not accept the username and password")

            await session.get_main_page()

            search_page = await session.get_invoice_search_page()

            search_page_text = search_page.decode("iso-8859-2")
            providers_match = re.search(r"var ropts = (.*);", search_page_text)
            if providers_match is None:
                excerpt = " ".join(search_page_text.split())[:200]
                _LOGGER.error(
                    "The invoice search page did not contain the provider list "
                    "(%s bytes). This is usually the login screen, which means the "
                    "session was not accepted. Page starts with: %s",
                    len(search_page),
                    excerpt,
                )
                raise DijnetPageError("Dijnet did not return the invoice search page")

            providers_json = providers_match.groups(1)[0]

            raw_providers: list[Any] = json.loads(providers_json)
            invoice_providers: dict[str, list[str]] = {}
            for raw_provider in raw_providers:
                alias = raw_provider["alias"] or raw_provider["aliasnev"]
                invoice_providers.setdefault(alias, []).append(raw_provider["szlaszolgnev"])

            await session.get_new_providers_page()

            invoice_providers_response = await session.get_registered_providers_page()

            invoice_providers_response_pquery = PyQuery(
                invoice_providers_response.decode("iso-8859-2").encode("utf-8")
            )
            if not invoice_providers_response_pquery.find(".table"):
                # An account with no providers still gets the table, only
                # empty; no table at all is not the page that was asked for.
                raise DijnetPageError("Dijnet did not return the registered providers page")
            for row in invoice_providers_response_pquery.find(".table > tbody > tr").items():
                issuer_name = row.children("td:nth-child(1)").text()
                issuer_id = row.children("td:nth-child(2)").text()
                display_name = row.children("td:nth-child(3)").text() or issuer_id
                providers = [
                    raw_provider["szlaszolgnev"]
                    for raw_provider in raw_providers
                    if (raw_provider["alias"] or raw_provider["aliasnev"]) == display_name
                ]
                issuer = InvoiceIssuer(issuer_id, issuer_name, display_name, providers)
                issuers.append(issuer)
                _LOGGER.debug("Issuer found (%s)", issuer)

        return issuers, invoice_providers

    @Throttle(MIN_TIME_BETWEEN_UPDATES)
    async def update_invoices(self: Self) -> None:  # noqa: PLR0912, PLR0915, C901
        """Updates the invoice lists."""
        _LOGGER.debug("Updating invoices.")

        if self._registry is None:
            await self._initialize_registry_and_unpaid_invoices()

        async with DijnetSession() as session:
            await session.get_root_page()

            if not await session.post_login(self._username, self._password):
                return

            from_date = self._registry[ATTR_REGISTRY_NEXT_QUERY_DATE]
            to_date = datetime.now(TZ).date().isoformat()

            await session.get_main_page()

            search_page = await session.get_invoice_search_page()
            search_page_pyquery = PyQuery(search_page.decode("iso-8859-2").encode("utf-8"))

            vfw_token = next(
                search_page_pyquery.find(
                    "form[action=szamla_search_submit] input[name=vfw_token]"
                ).items()
            ).val()

            vfw_token = next(
                search_page_pyquery.find(
                    "form[action=szamla_search_submit] input[name=vfw_token]"
                ).items()
            ).val()

            search_result = await session.post_search_invoice("", "", vfw_token, from_date, to_date)

            invoices_pyquery = PyQuery(search_result.decode("iso-8859-2").encode("utf-8"))
            possible_new_paid_invoices: list[PaidInvoice] = []
            possible_new_unpaid_invoices: list[Invoice] = []
            # index is the row number Dijnet uses to open an invoice (vfw_rowid),
            # so it counts every row of the result.
            for index, row in enumerate(invoices_pyquery.find(".table > tbody > tr").items()):
                invoice: Invoice = None
                is_paid: bool = self._is_invoice_paid(row)

                if is_paid:
                    await session.get_invoice_page(index)
                    invoice_history_page = await session.get_invoice_history_page()
                    invoice_history_page_response_pyquery = PyQuery(
                        invoice_history_page.decode("iso-8859-2").encode("utf-8")
                    )
                    for history_row in invoice_history_page_response_pyquery.find(
                        ".table tr"
                    ).items():
                        if history_row.children("td:nth-child(4)").text() == "**Sikeres fizetés**":
                            paid_at = (
                                datetime.strptime(
                                    history_row.children("td:nth-child(1)").text(), DATE_FORMAT
                                )
                                .replace(tzinfo=TZ)
                                .date()
                                .isoformat()
                            )
                            invoice = self._create_invoice_from_row(row, paid_at)
                            possible_new_paid_invoices.append(invoice)
                        else:
                            # payment info not found, but invoice paid
                            paid_at = (
                                datetime.strptime(
                                    row.children("td:nth-child(6)").text(), DATE_FORMAT
                                )
                                .replace(tzinfo=TZ)
                                .date()
                                .isoformat()
                            )
                            invoice = self._create_invoice_from_row(row, paid_at)
                            possible_new_paid_invoices.append(invoice)

                else:
                    invoice = self._create_invoice_from_row(row)
                    possible_new_unpaid_invoices.append(invoice)

                if self._download_dir != "":
                    directory = path.join(self._download_dir, slugify(invoice.provider))
                    makedirs(directory, exist_ok=True)
                    if invoice is not PaidInvoice:
                        await session.get_invoice_page(index)

                    invoice_download_page = await session.get_invoice_download_page()

                    unpaid_invoice_download_page_response_pyquery = PyQuery(
                        invoice_download_page.decode("iso-8859-2").encode("utf-8")
                    )

                    for downloadable_link in unpaid_invoice_download_page_response_pyquery.find(
                        "#content_bs a[href*=szamla_pdf], a[href*=szamla_xml]"
                    ).items():
                        href = downloadable_link.attr("href")
                        extension = href.split("?")[0].split("_")[-1]
                        name = href.split("?")[0][:-4]
                        filename = (
                            slugify(
                                f"{datetime.fromisoformat(invoice.issuance_date).strftime('%Y%m%d')}_{invoice.invoice_no}_{name}"
                            )
                            + f".{extension}"
                        )
                        download_url = f"https://www.dijnet.hu/ekonto/control/{href}"
                        _LOGGER.debug("Downloadable file found (%s).", download_url)

                        full_path = path.join(directory, filename)

                        if await anyio.Path(full_path).exists():
                            _LOGGER.debug("File already downloaded (%s)", full_path)
                        else:
                            _LOGGER.info("Downloading file (%s -> %s).", download_url, full_path)
                            file_content = await session.download(download_url)
                            async with await anyio.open_file(full_path, "wb") as file:
                                await file.write(file_content)

                await session.get_invoice_list_page()

            paid_invoices = self._paid_invoices.copy()
            unpaid_invoices = self._unpaid_invoices.copy()
            new_paid_invoices: list[PaidInvoice] = []
            for possible_new_paid_invoice in possible_new_paid_invoices:
                already_exists = False
                for paid_invoice in paid_invoices:
                    if paid_invoice == possible_new_paid_invoice:
                        already_exists = True
                        break

                if not already_exists:
                    paid_invoices.append(possible_new_paid_invoice)
                    new_paid_invoices.append(possible_new_paid_invoice)
                    for unpaid_invoice in unpaid_invoices:
                        if unpaid_invoice == possible_new_paid_invoice:
                            unpaid_invoices.remove(unpaid_invoice)
                            break

            for possible_new_unpaid_invoice in possible_new_unpaid_invoices:
                already_exists = False
                for unpaid_invoice in unpaid_invoices:
                    if unpaid_invoice == possible_new_unpaid_invoice:
                        already_exists = True
                        break

                if not already_exists:
                    unpaid_invoices.append(possible_new_unpaid_invoice)

            if len(new_paid_invoices) > 0:
                async with await anyio.open_file(
                    get_paid_invoices_filename(self._username), "a"
                ) as file:
                    await file.write("\n")
                    await file.write(
                        yaml.dump(
                            [x.to_dictionary() for x in new_paid_invoices],
                            default_flow_style=False,
                        )
                    )

            next_query_date = (
                (datetime.fromisoformat(to_date) - timedelta(days=31)).date().isoformat()
            )

            for unpaid_invoice in unpaid_invoices:
                next_query_date = min(next_query_date, unpaid_invoice.issuance_date)

            registry = {ATTR_REGISTRY_NEXT_QUERY_DATE: next_query_date}

            async with await anyio.open_file(get_registry_filename(self._username), "w") as file:
                await file.write(yaml.dump(registry, default_flow_style=False))

            self._registry = registry
            self._unpaid_invoices = unpaid_invoices
            self._paid_invoices = paid_invoices

    def _create_invoice_from_row(
        self: Self, row: PyQuery, paid_at: datetime | None = None
    ) -> Invoice:
        provider = row.children("td:nth-child(1)").text()
        display_name = row.children("td:nth-child(2)").text()
        invoice_no = row.children("td:nth-child(3)").text()
        issuance_date = (
            datetime.strptime(row.children("td:nth-child(4)").text(), DATE_FORMAT)
            .replace(tzinfo=TZ)
            .date()
            .isoformat()
        )
        amount = float(re.sub(r"[^0-9\-]+", "", row.children("td:nth-child(7)").text()))
        deadline = (
            datetime.strptime(row.children("td:nth-child(6)").text(), DATE_FORMAT)
            .replace(tzinfo=TZ)
            .date()
            .isoformat()
        )

        payment_method = row.children("td:nth-child(8)").text()

        invoice: Invoice = None
        if paid_at:
            invoice = PaidInvoice(
                provider,
                display_name,
                invoice_no,
                issuance_date,
                amount,
                deadline,
                paid_at,
                payment_method,
            )
        else:
            invoice = Invoice(
                provider, display_name, invoice_no, issuance_date, amount, deadline, payment_method
            )

        _LOGGER.info("Invoice created. %s", invoice)

        return invoice

    def _is_invoice_paid(self: Self, row: PyQuery) -> bool:
        """
        Whether the invoice in the search result row is paid.

        A state text that is not known counts as unpaid. Skipping the row, as
        before, made a real open invoice disappear without a trace: Dijnet
        showed "Beszedésre vár" for a few hours on two direct debit invoices,
        and both were missing from every sensor until the state changed.
        Showing an invoice that turns out to be paid is the safer mistake.
        """
        state_text = row.children("td:nth-child(8)").text()

        paid_states: list[str] = ["Rendezett", "Fizetve"]
        unpaid_states: list[str] = [
            "Tovább a fizetéshez",
            "Rendezetlen",
            "Mobiltelefonra küldve",
            "Internetbanknak átadva",
        ]

        if any(state in state_text for state in paid_states):
            return True

        if any(state in state_text for state in unpaid_states):
            return False

        collection: bool = any(state in state_text for state in COLLECTION_STATES)
        if collection:
            if self._encashment_reported_as_paid_after_deadline:
                deadline = (
                    datetime.strptime(row.children("td:nth-child(6)").text(), DATE_FORMAT)
                    .replace(tzinfo=TZ)
                    .date()
                )
                return deadline < datetime.now(tz=TZ).date()
            return False

        _LOGGER.warning(
            "Unknown invoice state '%s' (invoice %s), reported as unpaid so that it stays visible",
            state_text,
            row.children("td:nth-child(3)").text(),
        )
        return False

    async def _initialize_registry_and_unpaid_invoices(self: Self) -> None:
        paid_invoices = None
        registry = None
        paid_invoices_filename = get_paid_invoices_filename(self._username)
        registry_filename = get_registry_filename(self._username)
        try:
            _LOGGER.debug('Loading registry from "%s"', registry_filename)
            async with await anyio.open_file(registry_filename) as file:
                registry_file_content = await file.read()
                registry = yaml.safe_load(registry_file_content)

            if isinstance(registry[ATTR_REGISTRY_NEXT_QUERY_DATE], datetime):
                registry[ATTR_REGISTRY_NEXT_QUERY_DATE] = (
                    registry[ATTR_REGISTRY_NEXT_QUERY_DATE].date().isoformat()
                )
            elif isinstance(registry[ATTR_REGISTRY_NEXT_QUERY_DATE], date):
                registry[ATTR_REGISTRY_NEXT_QUERY_DATE] = registry[
                    ATTR_REGISTRY_NEXT_QUERY_DATE
                ].isoformat()

            paid_invoices = []
            _LOGGER.debug('Loading invoices from "%s"', paid_invoices_filename)
            async with await anyio.open_file(paid_invoices_filename) as file:
                paid_invoices_file_content = await file.read()
                data = yaml.safe_load(paid_invoices_file_content)
                for paid_invoice_dict in data:
                    try:
                        paid_invoices.append(PaidInvoice.from_dictionary(paid_invoice_dict))
                    except Exception as exception:  # noqa: BLE001
                        _LOGGER.warning("Invalid paid invoice data: %s", exception)
        except FileNotFoundError:
            _LOGGER.debug('"%s" or "%s" not found.', paid_invoices_filename, registry_filename)
            paid_invoices = []
            registry = {ATTR_REGISTRY_NEXT_QUERY_DATE: MIN_DATE}

        self._paid_invoices = paid_invoices
        self._registry = registry


def set_controller(hass: HomeAssistant, user_name: str, controller: DijnetController) -> None:
    """
    Sets the controller instance for the specified username in Home Assistant data container.

    Args:
      hass:
        The Home Assistant instance.
      user_name:
        The registered username.
      controller:
        The controller instance to set.
    """
    hass.data[DOMAIN][DATA_CONTROLLER][user_name] = controller


def get_controller(hass: HomeAssistant, user_name: str) -> DijnetController:
    """
    Gets the controller instance for the specified username from Home Assistant data container.

    Args:
      hass:
        The Home Assistant instance.
      user_name:
        The registered username.

    Returns:
      The controller associated to the specified username.
    """
    return hass.data[DOMAIN][DATA_CONTROLLER].get(user_name)


def is_controller_exists(hass: HomeAssistant, user_name: str) -> bool:
    """
    Gets the value indicates whether a controller associated to the specified
    username in Home Assistant data container.

    Args:
      hass:
        The Home Assistant instance.
      user_name:
        The registered username.

    Returns:
      The value indicates whether a controller associated to the specified
      username in Home Assistant data container.

    """
    return user_name in hass.data[DOMAIN][DATA_CONTROLLER]


def get_paid_invoices_filename(username: str) -> str:
    """Gets the paid invoices filename."""
    return PAID_INVOICES_FILENAME.format(slugify(username))


def get_registry_filename(username: str) -> str:
    """Gets the registry filename."""
    return REGISTRY_FILENAME.format(slugify(username))
