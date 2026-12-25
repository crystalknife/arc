"""Deterministic fakes of the Google connectors, in the manner of ``fake.py``."""

from typing import Optional

from arc.domain.models import ConnectorProvider
from arc.services.connector_providers.base import (
    ProviderCredential,
    ProviderFetchResult,
    ProviderRecord,
)
from arc.services.connector_providers.fake import _FakeAdapter
from arc.services.connector_providers.gmail import validate_gmail_target
from arc.services.connector_providers.google_drive import validate_drive_target


class _FakeHistory(_FakeAdapter):
    """Two pages on the first read, then one change and one deletion, then nothing."""

    def _step(
        self, cursor: Optional[str], records: list[ProviderRecord], changed: ProviderRecord
    ) -> ProviderFetchResult:
        self._maybe_fail()
        step = int(cursor or 0)
        pages = [(records[:2], ()), (records[2:], ()), ([changed], (records[1].source_id,))]
        page, deleted = pages[step] if step < len(pages) else ([], ())
        return ProviderFetchResult(
            provider=self.provider,
            records=page,
            cursor=str(min(step + 1, len(pages))),
            has_more=step == 0,
            deleted=deleted,
        )


def _drive_file(target: str, number: int, name: str, text: str) -> ProviderRecord:
    return ProviderRecord(
        source_id=f"fake-file-{number}",
        title=name,
        content=f"{name}\n\n{text}",
        url=f"https://drive.google.com/file/d/fake-file-{number}/view",
        author="Acme Operations",
        external_created_at="2026-01-10T09:00:00Z",
        external_updated_at="2026-01-11T10:00:00Z",
        container_id=target,
    )


class FakeGoogleDriveProvider(_FakeHistory):
    provider = ConnectorProvider.GOOGLE_DRIVE

    async def fetch(
        self,
        credential: ProviderCredential,
        target: str,
        cursor: Optional[str] = None,
        limit: int = 100,
    ) -> ProviderFetchResult:
        validate_drive_target(target)
        records = [
            _drive_file(target, 1, "Refund policy", "Refunds are accepted within 30 days."),
            _drive_file(target, 2, "Old price list", "The starter plan costs 10 dollars."),
            _drive_file(target, 3, "Support hours", "Support answers from 9 to 17."),
        ]
        changed = _drive_file(target, 1, "Refund policy", "Refunds are accepted within 14 days.")
        return self._step(cursor, records, changed)


def _mail(label: str, number: int, subject: str, text: str) -> ProviderRecord:
    return ProviderRecord(
        source_id=f"fake-thread-{number}",
        title=subject,
        content=f"Email conversation: {subject}\n\nFrom: customer@example.com\n\n{text}",
        author="customer@example.com",
        external_created_at="2026-02-10T09:00:00Z",
        external_updated_at="2026-02-10T09:00:00Z",
        container_id=label,
    )


class FakeGmailProvider(_FakeHistory):
    provider = ConnectorProvider.GMAIL

    async def fetch(
        self,
        credential: ProviderCredential,
        target: str,
        cursor: Optional[str] = None,
        limit: int = 100,
    ) -> ProviderFetchResult:
        validate_gmail_target(target)
        records = [
            _mail(target, 1, "Question about billing", "When is the invoice sent?"),
            _mail(target, 2, "Trial request", "Can we try the product for a week?"),
            _mail(target, 3, "Delivery date", "Please confirm the delivery date."),
        ]
        changed = _mail(target, 1, "Question about billing", "The invoice is sent on the first.")
        return self._step(cursor, records, changed)
