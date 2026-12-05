"""Deterministic schema-only PII column detection (never inspects row data)."""

from __future__ import annotations

import re
from collections.abc import Sequence

from ..source_model import SourceTable
from .models import PersonalDataColumn

_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")

_PERSON_TABLES = frozenset(
    {
        "user",
        "users",
        "customer",
        "customers",
        "patient",
        "patients",
        "employee",
        "employees",
        "contact",
        "contacts",
        "person",
        "people",
        "member",
        "members",
        "account_holder",
        "account_holders",
        "passenger",
        "passengers",
        "guest",
        "guests",
    }
)

_PII_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("email", re.compile(r"(^|_)(e_?mail|email_address)(_|$)")),
    (
        "ip_address",
        re.compile(
            r"(^|_)(ip_address|ip_addr|client_ip|remote_ip|user_ip|ipv4|ipv6)(_|$)"
        ),
    ),
    (
        "phone",
        re.compile(
            r"(^|_)(phone|phone_number|mobile|telephone|tel|cell|sms_number)(_|$)"
        ),
    ),
    (
        "postal_address",
        re.compile(
            r"(^|_)(address|street|street_address|home_address|billing_address|"
            r"shipping_address|mailing_address|postal_code|zip_code|zipcode)(_|$)"
        ),
    ),
    (
        "payment_card",
        re.compile(
            r"(^|_)(card_number|card_digits|card_last4|last4|pan|credit_card|"
            r"cc_number|cvv|cvc|card_cvv|iban|bank_account|routing_number)(_|$)"
        ),
    ),
    (
        "ssn",
        re.compile(
            r"(^|_)(ssn|social_security|social_security_number|tax_id|tin|national_id)(_|$)"
        ),
    ),
    (
        "date_of_birth",
        re.compile(r"(^|_)(dob|date_of_birth|birth_date|birthdate|birthday)(_|$)"),
    ),
    (
        "person_name",
        re.compile(
            r"(^|_)(full_name|first_name|last_name|given_name|family_name|surname|"
            r"middle_name|customer_name|user_name|patient_name|employee_name|"
            r"contact_name|holder_name|cardholder_name)(_|$)"
        ),
    ),
    (
        "government_id",
        re.compile(
            r"(^|_)(passport|passport_number|passport_no|license|license_number|"
            r"drivers_license|driver_license|driving_license|id_card_number)(_|$)"
        ),
    ),
)


def _normalize_identifier(name: str) -> str:
    snaked = _CAMEL_BOUNDARY_RE.sub(r"\1_\2", name)
    return re.sub(r"[^a-z0-9]+", "_", snaked.lower()).strip("_")


def detect_personal_data(tables: Sequence[SourceTable]) -> list[PersonalDataColumn]:
    """Deterministically classify PII columns from schema metadata alone."""
    findings: list[PersonalDataColumn] = []
    for table in tables:
        norm_table = _normalize_identifier(table.name)
        for col in table.columns:
            norm_col = _normalize_identifier(col.name)
            matched_kind: str | None = None
            for kind, pattern in _PII_PATTERNS:
                if pattern.search(norm_col):
                    matched_kind = kind
                    break
            if (
                matched_kind is None
                and norm_col == "name"
                and norm_table in _PERSON_TABLES
            ):
                matched_kind = "person_name"
            if matched_kind is not None:
                findings.append(
                    PersonalDataColumn(
                        table=table.name,
                        column=col.name,
                        kind=matched_kind,
                        action="replace_with_generated_data",
                    )
                )
    findings.sort(key=lambda item: (item.table, item.column))
    return findings
