"""Deterministic fakes of HubSpot and Salesforce.

Without a cursor: two pages. The next round brings the first record again, changed, and reports the
second as deleted, so a sync can be tried offline end to end.
"""

from typing import Optional

from arc.domain.models import ConnectorProvider
from arc.services.connector_providers.base import (
    ProviderAction,
    ProviderActionResult,
    ProviderCredential,
    ProviderFetchResult,
    ProviderRecord,
    ProviderValidationError,
)
from arc.services.connector_providers.fake import _FakeAdapter
from arc.services.connector_providers.hubspot import validate_hubspot_target
from arc.services.connector_providers.salesforce import validate_salesforce_target


class _FakeCrm(_FakeAdapter):
    #: The only target ``act`` may name.
    support_target: str

    def __init__(self, failure: Optional[str] = None):
        super().__init__(failure)
        #: Records this fake would have created, in order.
        self.created: list[tuple[str, str, str]] = []

    def _record(self, target: str, number: int, text: str) -> ProviderRecord:
        return ProviderRecord(
            source_id=f"{target}-{number}",
            title=f"Sample {target} {number}",
            content=f"Sample {target} {number}\n{text}",
            container_id=target,
        )

    def _read(self, target: str, cursor: Optional[str]) -> ProviderFetchResult:
        self._maybe_fail()
        deleted: tuple[str, ...] = ()
        if cursor is None:
            records = [self._record(target, 1, "Status: New\nDescription: Printer is offline.")]
            following, more = "page-2", True
        elif cursor == "page-2":
            records = [self._record(target, 2, "Status: New\nDescription: Invoice is missing.")]
            following, more = "round-2", False
        else:
            records = [self._record(target, 1, "Status: Closed\nDescription: Printer works.")]
            deleted = (f"{target}-2",)
            following, more = "round-2", False
        return ProviderFetchResult(
            provider=self.provider,
            records=records,
            cursor=following,
            has_more=more,
            deleted=deleted,
        )

    async def act(
        self, credential: ProviderCredential, action: ProviderAction
    ) -> ProviderActionResult:
        if action.target != self.support_target or not action.title:
            raise ProviderValidationError(f"Name the {self.support_target} target and a title")
        self._maybe_fail()
        self.created.append((action.target, action.title, action.body))
        reference = str(9000 + len(self.created))
        return ProviderActionResult(
            provider=self.provider,
            reference=reference,
            url=f"https://example.com/{self.provider.value}/{reference}",
        )


class FakeHubSpotProvider(_FakeCrm):
    provider = ConnectorProvider.HUBSPOT
    support_target = "tickets"

    async def fetch(
        self,
        credential: ProviderCredential,
        target: str,
        cursor: Optional[str] = None,
        limit: int = 100,
    ) -> ProviderFetchResult:
        validate_hubspot_target(target)
        return self._read(target, cursor)


class FakeSalesforceProvider(_FakeCrm):
    provider = ConnectorProvider.SALESFORCE
    support_target = "Case"

    async def fetch(
        self,
        credential: ProviderCredential,
        target: str,
        cursor: Optional[str] = None,
        limit: int = 100,
    ) -> ProviderFetchResult:
        validate_salesforce_target(target)
        return self._read(target, cursor)
