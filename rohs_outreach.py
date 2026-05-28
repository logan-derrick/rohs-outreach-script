#!/usr/bin/env python3
"""
RoHS/REACH supplier outreach helper.

This script reads a BOM/PLM CSV, finds the manufacturer for each component, uses a
human-visible browser session to look up the supplier contact on app.bom.com, and
creates email drafts requesting RoHS/REACH test reports.

Safety model:
- The script drafts emails only; it never sends messages.
- Browser automation runs non-headless by default so the user can sign in and
  verify any website interaction.
- Supplier/contact lookup is cached to avoid repeated website hits.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import email.utils
import json
import os
import re
import sys
import time
import traceback
import urllib.parse
import urllib.request
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Iterable, Optional

try:
    from playwright.async_api import BrowserContext, Page, TimeoutError as PlaywrightTimeoutError
    from playwright.async_api import async_playwright
except ImportError:  # pragma: no cover - handled at runtime with a clear message.
    async_playwright = None
    BrowserContext = Any  # type: ignore[assignment]
    Page = Any  # type: ignore[assignment]
    PlaywrightTimeoutError = TimeoutError  # type: ignore[assignment]


BOM_SUPPLIER_URL = "https://app.bom.com/suppliers/list-main?stay_here_p=1?stay_here_p=1"
DEFAULT_OUTPUT_DIR = "rohs_outreach_output"
CONTACT_CACHE_FILE = "supplier_contacts_cache.json"
REPORT_FILE = "rohs_outreach_report.csv"
DRAFTS_DIR = "drafts"

# Keep the typo the user called out first, while also accepting common corrected
# PLM/export header spellings. Matching is normalized, so casing and whitespace
# differences are tolerated.
MANUFACTURER_COL_CANDIDATES = [
    "proto_manuafacturer",
    "proto_manufacturer",
    "proto_manufacturer_name",
    "manufacturer",
    "manufacturer name",
    "mfr",
    "mfr name",
]
PART_NUMBER_COL_CANDIDATES = [
    "item_number",
    "item number",
    "number",
    "part number",
    "internal part number",
]
MANUFACTURER_PART_COL_CANDIDATES = [
    "proto_manufacturer_item_number",
    "manufacturer_item_number",
    "manufacturer item number",
    "manufacturer part number",
    "mfr part number",
    "mpn",
]
DESCRIPTION_COL_CANDIDATES = [
    "description",
    "item description",
    "part description",
    "item_name",
    "item name",
]
LEVEL_COL_CANDIDATES = [
    "level",
    "bom level",
    "bom_level",
]

EMAIL_RE = re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.IGNORECASE)
INVALID_FILENAME_CHARS_RE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass(frozen=True)
class Component:
    """A single BOM/PLM component needing collateral outreach."""

    row_number: int
    manufacturer: str
    internal_part_number: str
    manufacturer_part_number: str
    description: str
    end_products: tuple[str, ...] = ()

    @property
    def stable_key(self) -> str:
        # Reasoning: this key supports de-duplication while preserving the fields
        # most relevant to a RoHS/REACH request.
        return "|".join(
            normalize_text(x)
            for x in [self.manufacturer, self.internal_part_number, self.manufacturer_part_number]
        )


@dataclass
class SupplierContact:
    """Supplier contact details found or inferred from app.bom.com."""

    manufacturer: str
    contact_name: str = ""
    email: str = ""
    source_url: str = ""
    lookup_status: str = "not_run"
    notes: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "manufacturer": self.manufacturer,
            "contact_name": self.contact_name,
            "email": self.email,
            "source_url": self.source_url,
            "lookup_status": self.lookup_status,
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SupplierContact":
        return cls(
            manufacturer=str(data.get("manufacturer", "")),
            contact_name=str(data.get("contact_name", "")),
            email=str(data.get("email", "")),
            source_url=str(data.get("source_url", "")),
            lookup_status=str(data.get("lookup_status", "cached")),
            notes=str(data.get("notes", "")),
        )


@dataclass
class DraftResult:
    component_count: int
    manufacturer: str
    to_email: str
    subject: str
    draft_path: str
    status: str
    notes: str = ""


class CornelisAIClient:
    """
    Optional Cornelis AI integration.

    The exact internal endpoint can vary, so this adapter is intentionally
    configured by environment variables. If no endpoint is configured, the script
    falls back to deterministic local templates.
    """

    def __init__(self, endpoint: str = "", api_key: str = "", timeout_s: int = 30) -> None:
        self.endpoint = endpoint.strip()
        self.api_key = api_key.strip()
        self.timeout_s = timeout_s

    @property
    def enabled(self) -> bool:
        return bool(self.endpoint)

    @classmethod
    def from_env(cls) -> "CornelisAIClient":
        return cls(
            endpoint=os.environ.get("CORNELIS_AI_ENDPOINT", ""),
            api_key=os.environ.get("CORNELIS_AI_API_KEY", ""),
            timeout_s=int(os.environ.get("CORNELIS_AI_TIMEOUT_SECONDS", "30")),
        )

    def draft_email_body(
        self,
        *,
        contact: SupplierContact,
        components: list[Component],
        requester_name: str,
        requester_company: str,
    ) -> Optional[str]:
        if not self.enabled:
            return None

        payload = {
            "task": "draft_rohs_reach_supplier_email",
            "instructions": (
                "Draft a concise, professional supplier outreach email asking for "
                "current RoHS and REACH test reports/declarations for the listed components. "
                "Do not invent data. Do not include legal conclusions."
            ),
            "contact": contact.to_dict(),
            "components": [component_to_dict(c) for c in components],
            "requester_name": requester_name,
            "requester_company": requester_company,
        }

        data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            self.endpoint,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        if self.api_key:
            request.add_header("Authorization", f"Bearer {self.api_key}")

        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                response_text = response.read().decode("utf-8", errors="replace")
        except Exception as exc:
            print(f"Cornelis AI request failed; using local template. Details: {exc}", file=sys.stderr)
            return None

        try:
            response_json = json.loads(response_text)
        except json.JSONDecodeError:
            # Reasoning: some internal AI gateways return raw generated text rather
            # than JSON; accept that if it looks non-empty.
            return response_text.strip() or None

        for key in ("email_body", "body", "text", "content"):
            value = response_json.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None


def normalize_text(value: object) -> str:
    """Normalize text for matching, grouping, and de-duplication."""
    if value is None:
        return ""
    text = str(value).replace("\u00A0", " ").replace("\n", " ").strip()
    text = re.sub(r"\s+", " ", text)
    return text.upper()


def clean_text(value: object) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value).replace("\u00A0", " ").strip())


def find_column(headers: Iterable[str], candidates: Iterable[str], required_label: str) -> str:
    normalized_to_actual = {normalize_text(header): header for header in headers}
    for candidate in candidates:
        key = normalize_text(candidate)
        if key in normalized_to_actual:
            return normalized_to_actual[key]
    raise KeyError(
        f"Could not find required column for {required_label}. Tried: {list(candidates)}. "
        f"Available columns: {list(headers)}"
    )


def find_column_optional(headers: Iterable[str], candidates: Iterable[str]) -> Optional[str]:
    normalized_to_actual = {normalize_text(header): header for header in headers}
    for candidate in candidates:
        key = normalize_text(candidate)
        if key in normalized_to_actual:
            return normalized_to_actual[key]
    return None


def read_csv_components(csv_path: Path, limit: Optional[int] = None) -> list[Component]:
    """Read component rows from the input CSV using robust header detection."""
    encodings = ["utf-8-sig", "cp1252"]
    last_error: Optional[Exception] = None

    for encoding in encodings:
        try:
            with csv_path.open("r", newline="", encoding=encoding) as handle:
                reader = csv.DictReader(handle)
                if not reader.fieldnames:
                    raise ValueError(f"CSV has no header row: {csv_path}")

                manufacturer_col = find_column(
                    reader.fieldnames,
                    MANUFACTURER_COL_CANDIDATES,
                    "Manufacturer / proto_manuafacturer",
                )
                part_col = find_column_optional(reader.fieldnames, PART_NUMBER_COL_CANDIDATES)
                mpn_col = find_column_optional(reader.fieldnames, MANUFACTURER_PART_COL_CANDIDATES)
                description_col = find_column_optional(reader.fieldnames, DESCRIPTION_COL_CANDIDATES)
                level_col = find_column_optional(reader.fieldnames, LEVEL_COL_CANDIDATES)

                components_by_key: dict[str, Component] = {}
                current_end_product = ""
                for row_index, row in enumerate(reader, start=2):
                    level_text = clean_text(row.get(level_col, "")) if level_col else ""
                    part_number = clean_text(row.get(part_col, "")) if part_col else ""
                    description = clean_text(row.get(description_col, "")) if description_col else ""

                    if level_text == "0":
                        # Reasoning: the export is ordered as one level-0 end product
                        # followed by all rows used in that end product until the next
                        # level-0 row. Capture every level-0 row generically rather
                        # than hard-coding the expected product count.
                        current_end_product = " - ".join(x for x in [part_number, description] if x)
                        continue

                    manufacturer = clean_text(row.get(manufacturer_col, ""))
                    if not manufacturer:
                        continue

                    component = Component(
                        row_number=row_index,
                        manufacturer=manufacturer,
                        internal_part_number=part_number,
                        manufacturer_part_number=clean_text(row.get(mpn_col, "")) if mpn_col else "",
                        description=description,
                        end_products=(current_end_product,) if current_end_product else (),
                    )
                    existing = components_by_key.get(component.stable_key)
                    if existing:
                        merged_end_products = tuple(
                            dict.fromkeys([*existing.end_products, *component.end_products])
                        )
                        components_by_key[component.stable_key] = Component(
                            row_number=existing.row_number,
                            manufacturer=existing.manufacturer,
                            internal_part_number=existing.internal_part_number,
                            manufacturer_part_number=existing.manufacturer_part_number,
                            description=existing.description or component.description,
                            end_products=merged_end_products,
                        )
                        continue
                    components_by_key[component.stable_key] = component
                    if limit is not None and len(components_by_key) >= limit:
                        break
                return list(components_by_key.values())
        except UnicodeDecodeError as exc:
            last_error = exc
            continue

    if last_error:
        raise last_error
    return []


def group_components_by_manufacturer(components: list[Component]) -> dict[str, list[Component]]:
    grouped: dict[str, list[Component]] = {}
    for component in components:
        key = normalize_text(component.manufacturer)
        grouped.setdefault(key, []).append(component)
    return grouped


def safe_filename(value: str, max_len: int = 120) -> str:
    cleaned = INVALID_FILENAME_CHARS_RE.sub("_", value.strip())
    cleaned = cleaned.strip("._") or "unnamed"
    return cleaned[:max_len]


def load_contact_cache(cache_path: Path) -> dict[str, SupplierContact]:
    if not cache_path.exists():
        return {}
    with cache_path.open("r", encoding="utf-8") as handle:
        raw = json.load(handle)
    cache: dict[str, SupplierContact] = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            if isinstance(value, dict):
                cache[key] = SupplierContact.from_dict(value)
    return cache


def save_contact_cache(cache_path: Path, cache: dict[str, SupplierContact]) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {key: contact.to_dict() for key, contact in sorted(cache.items())}
    with cache_path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)


def extract_email(text: str) -> str:
    match = EMAIL_RE.search(text or "")
    return match.group(0) if match else ""


async def first_visible(locator: Any, timeout_ms: int = 1500) -> Optional[Any]:
    try:
        count = await locator.count()
    except Exception:
        return None
    for index in range(min(count, 20)):
        candidate = locator.nth(index)
        try:
            await candidate.wait_for(state="visible", timeout=timeout_ms)
            return candidate
        except Exception:
            continue
    return None


async def maybe_accept_signin(page: Page, manual_login_pause: bool) -> None:
    """Give the user a chance to authenticate in the visible browser."""
    if not manual_login_pause:
        return
    print("If the BOM site requires sign-in, complete login in the browser window now.")
    print("After the supplier list page is visible, press Enter here to continue.")
    await asyncio.to_thread(input, "Press Enter after login/navigation is complete...")
    await page.wait_for_load_state("domcontentloaded")


async def search_supplier(page: Page, manufacturer: str, timeout_ms: int) -> None:
    """Search/filter the supplier list for a manufacturer using common UI patterns."""
    search_locators = [
        page.get_by_role("searchbox"),
        page.locator("input[type='search']"),
        page.locator("input[placeholder*='Search' i]"),
        page.locator("input[aria-label*='Search' i]"),
        page.locator("input[name*='search' i]"),
    ]

    for locator in search_locators:
        element = await first_visible(locator, timeout_ms=1000)
        if element is None:
            continue
        await element.fill(manufacturer)
        await element.press("Enter")
        await page.wait_for_load_state("networkidle", timeout=timeout_ms)
        return

    # Reasoning: if no search box is discoverable, the table may still support
    # browser-side text location after initial load; continue without failing.
    print(f"No search input found; trying text match for supplier: {manufacturer}")


async def extract_primary_contact_from_supplier_row(page: Page, manufacturer: str) -> SupplierContact:
    """Extract the Primary Contact cell for the matching supplier row without clicking supplier name."""
    result = await page.evaluate(
        """
        ({ manufacturer }) => {
            const normalize = (value) => String(value || '')
                .replace(new RegExp('\\\\s+', 'g'), ' ')
                .trim()
                .toLowerCase();
            const wanted = normalize(manufacturer);
            const tables = Array.from(document.querySelectorAll('table'));

            for (const table of tables) {
                const rows = Array.from(table.querySelectorAll('tr'));
                if (!rows.length) continue;

                const headerRow = rows.find((row) => normalize(row.innerText).includes('primary contact'));
                if (!headerRow) continue;

                const headers = Array.from(headerRow.querySelectorAll('th,td')).map((cell) => normalize(cell.innerText));
                const primaryIndex = headers.findIndex((text) => text.includes('primary contact'));
                if (primaryIndex < 0) continue;

                const supplierRows = rows.filter((row) => row !== headerRow && normalize(row.innerText).includes(wanted));
                for (const supplierRow of supplierRows) {
                    const cells = Array.from(supplierRow.querySelectorAll('td,th'));
                    const primaryCell = cells[primaryIndex];
                    if (!primaryCell) continue;

                    const link = primaryCell.querySelector('a[href], [role="link"], button, [role="button"]');
                    const href = link && link.getAttribute ? (link.getAttribute('href') || '') : '';
                    const contactText = (primaryCell.innerText || '').replace(new RegExp('\\\\s+', 'g'), ' ').trim();
                    const linkText = link ? ((link.innerText || link.textContent || '').replace(new RegExp('\\\\s+', 'g'), ' ').trim()) : '';
                    return {
                        found: true,
                        contactText,
                        linkText,
                        href,
                        rowText: (supplierRow.innerText || '').replace(new RegExp('\\\\s+', 'g'), ' ').trim()
                    };
                }
            }
            return { found: false, contactText: '', linkText: '', href: '', rowText: '' };
        }
        """,
        {"manufacturer": manufacturer},
    )

    href = str(result.get("href", "")) if isinstance(result, dict) else ""
    contact_text = str(result.get("contactText", "")) if isinstance(result, dict) else ""
    link_text = str(result.get("linkText", "")) if isinstance(result, dict) else ""
    row_text = str(result.get("rowText", "")) if isinstance(result, dict) else ""
    email_from_href = extract_email(urllib.parse.unquote(href))
    email_from_text = extract_email(contact_text) or extract_email(row_text)
    contact_name = link_text or contact_text
    if "@" in contact_name:
        contact_name = ""

    if isinstance(result, dict) and result.get("found"):
        return SupplierContact(
            manufacturer=manufacturer,
            contact_name=contact_name,
            email=email_from_href or email_from_text,
            source_url=page.url,
            lookup_status="found" if (email_from_href or email_from_text) else "primary_contact_found_no_email",
            notes="Read from supplier list Primary Contact column without clicking supplier name.",
        )

    return SupplierContact(
        manufacturer=manufacturer,
        source_url=page.url,
        lookup_status="missing_primary_contact",
        notes="Supplier row or Primary Contact cell was not found in the supplier list.",
    )


async def click_supplier_result(page: Page, manufacturer: str, timeout_ms: int) -> None:
    """Fallback: click the supplier row/link that best matches the manufacturer name."""
    candidates = [
        page.get_by_role("link", name=re.compile(re.escape(manufacturer), re.IGNORECASE)),
        page.get_by_text(re.compile(re.escape(manufacturer), re.IGNORECASE)).locator("xpath=ancestor-or-self::a[1]"),
        page.locator("a").filter(has_text=re.compile(re.escape(manufacturer), re.IGNORECASE)),
        page.locator("tr").filter(has_text=re.compile(re.escape(manufacturer), re.IGNORECASE)).locator("a").first,
    ]

    for locator in candidates:
        try:
            await locator.first.click(timeout=timeout_ms)
            await page.wait_for_load_state("networkidle", timeout=timeout_ms)
            return
        except Exception:
            continue

    raise RuntimeError(f"Could not click a supplier result for '{manufacturer}'.")


async def click_primary_contact(page: Page, timeout_ms: int) -> None:
    """Click the page's primary contact link using accessible text/selector hints."""
    candidates = [
        page.get_by_role("link", name=re.compile(r"primary\s+contact", re.IGNORECASE)),
        page.get_by_text(re.compile(r"primary\s+contact", re.IGNORECASE)).locator("xpath=ancestor-or-self::a[1]"),
        page.locator("a[href^='mailto:']"),
        page.locator("[data-testid*='primary' i] a"),
        page.locator("[class*='primary' i] a"),
    ]

    for locator in candidates:
        try:
            href = await locator.first.get_attribute("href", timeout=1000)
            if href and href.lower().startswith("mailto:"):
                return
        except Exception:
            pass
        try:
            await locator.first.click(timeout=timeout_ms)
            await page.wait_for_load_state("networkidle", timeout=timeout_ms)
            return
        except Exception:
            continue

    # Reasoning: not every site renders a separate primary-contact detail link;
    # email extraction can still succeed from the supplier page itself.
    print("Primary contact link was not found; attempting to extract contact email from current page.")


async def extract_contact_from_page(page: Page, manufacturer: str) -> SupplierContact:
    current_url = page.url

    mailto_links = await page.locator("a[href^='mailto:']").evaluate_all(
        "links => links.map(a => a.getAttribute('href') || '')"
    )
    for href in mailto_links:
        parsed = urllib.parse.urlparse(href)
        email_addr = urllib.parse.unquote(parsed.path or "")
        if extract_email(email_addr):
            return SupplierContact(
                manufacturer=manufacturer,
                email=extract_email(email_addr),
                source_url=current_url,
                lookup_status="found",
                notes="Extracted from mailto link.",
            )

    body_text = await page.locator("body").inner_text(timeout=5000)
    found_email = extract_email(body_text)
    contact_name = ""
    if found_email:
        # Reasoning: contact names often appear near the email in plain text;
        # this best-effort extraction keeps the draft personable without blocking.
        lines = [line.strip() for line in body_text.splitlines() if line.strip()]
        for index, line in enumerate(lines):
            if found_email in line and index > 0:
                previous = lines[index - 1]
                if 2 <= len(previous) <= 80 and "@" not in previous:
                    contact_name = previous
                    break

    return SupplierContact(
        manufacturer=manufacturer,
        contact_name=contact_name,
        email=found_email,
        source_url=current_url,
        lookup_status="found" if found_email else "missing_email",
        notes="Extracted from page text." if found_email else "No email pattern found on supplier/contact page.",
    )


async def set_supplier_list_page_size(page: Page, page_size: int, timeout_ms: int) -> None:
    """Set the BOM.com supplier list page size without leaving the supplier list page."""
    changed = await page.evaluate(
        """
        ({ pageSize }) => {
            const wanted = String(pageSize);
            const selects = Array.from(document.querySelectorAll('select'));
            for (const select of selects) {
                const option = Array.from(select.options || []).find((candidate) => {
                    const text = (candidate.textContent || '').trim();
                    return candidate.value === wanted || text === wanted || text.includes(wanted);
                });
                if (!option) continue;
                select.value = option.value;
                select.dispatchEvent(new Event('input', { bubbles: true }));
                select.dispatchEvent(new Event('change', { bubbles: true }));
                return true;
            }
            return false;
        }
        """,
        {"pageSize": page_size},
    )
    if changed:
        # Reasoning: all contacts should be harvested from the one supplier-list
        # page; setting the page size to 400 makes the full list available in one pass.
        try:
            await page.wait_for_load_state("networkidle", timeout=timeout_ms)
        except PlaywrightTimeoutError:
            await page.wait_for_timeout(1500)
        return

    print(f"Could not automatically set supplier list page size to {page_size}; continuing with visible rows.")


async def pause_for_manual_supplier_list_setup(page_size: int) -> None:
    """Pause so the user can manually set the BOM.com grid to show 400 rows."""
    print(f"Set the BOM.com supplier list page size to {page_size} rows in the browser.")
    print("Leave the browser on the supplier list page; do not click supplier names or contacts.")
    await asyncio.to_thread(input, "Press Enter after the supplier list is visible and page size is set...")


async def extract_all_supplier_contacts_from_list(page: Page, timeout_ms: int) -> dict[str, SupplierContact]:
    """Extract supplier names and Primary Contact mailto links from the BOM.com grid/list page."""
    async def extract_visible_rows() -> list[dict[str, object]]:
        return await page.evaluate(
            """
            () => {
                const clean = (value) => String(value || '').replace(new RegExp('\\\\s+', 'g'), ' ').trim();
                const norm = (value) => clean(value).toLowerCase();
                const out = [];

                const readGridLikeLayouts = () => {
                    const headerCells = Array.from(document.querySelectorAll('[role="columnheader"], .ag-header-cell'));
                    if (!headerCells.length) return;

                    const headerMeta = headerCells.map((header, index) => ({
                        index,
                        text: norm(header.innerText || header.textContent),
                        colId: norm(header.getAttribute('col-id') || header.getAttribute('data-col-id') || header.getAttribute('aria-colindex')),
                        left: header.getBoundingClientRect().left,
                        right: header.getBoundingClientRect().right,
                        center: (header.getBoundingClientRect().left + header.getBoundingClientRect().right) / 2,
                    }));
                    const supplierHeader = headerMeta.find((h) => h.text.includes('supplier name') || h.text === 'supplier');
                    const primaryHeader = headerMeta.find((h) => h.text.includes('primary contact'));
                    if (!supplierHeader || !primaryHeader) return;

                    const rowNodes = Array.from(document.querySelectorAll('[role="row"], .ag-row'));
                    for (const row of rowNodes) {
                        const rowText = norm(row.innerText || row.textContent);
                        if (!rowText || rowText.includes('supplier name') || rowText.includes('primary contact')) continue;

                        const cells = Array.from(row.querySelectorAll('[role="gridcell"], .ag-cell, [col-id]'));
                        if (!cells.length) continue;

                        const cellMeta = cells.map((cell) => {
                            const rect = cell.getBoundingClientRect();
                            return {
                                element: cell,
                                text: clean(cell.innerText || cell.textContent),
                                colId: norm(cell.getAttribute('col-id') || cell.getAttribute('data-col-id') || cell.getAttribute('aria-colindex')),
                                center: (rect.left + rect.right) / 2,
                            };
                        });

                        const byHeader = (header) => {
                            const byColId = cellMeta.find((c) => c.colId && header.colId && c.colId === header.colId);
                            if (byColId) return byColId.element;
                            const inBounds = cellMeta.find((c) => c.center >= header.left - 3 && c.center <= header.right + 3);
                            if (inBounds) return inBounds.element;
                            return cells[header.index] || null;
                        };

                        const supplierCell = byHeader(supplierHeader);
                        const primaryCell = byHeader(primaryHeader);
                        if (!supplierCell || !primaryCell) continue;

                        const supplierName = clean(supplierCell.innerText || supplierCell.textContent);
                        const primaryText = clean(primaryCell.innerText || primaryCell.textContent);
                        const link = primaryCell.querySelector('a[href]') || primaryCell.querySelector('[href]');
                        const href = link ? (link.getAttribute('href') || '') : '';
                        const contactName = link ? clean(link.innerText || link.textContent) : primaryText;
                        if (supplierName) out.push({ supplierName, contactName, primaryText, href, source: 'grid' });
                    }
                };

                const readTableLayouts = () => {
                    for (const table of Array.from(document.querySelectorAll('table'))) {
                        const tableRows = Array.from(table.querySelectorAll('tr'));
                        const headerRow = tableRows.find((row) => norm(row.innerText).includes('primary contact'));
                        if (!headerRow) continue;
                        const headers = Array.from(headerRow.querySelectorAll('th,td')).map((cell) => norm(cell.innerText));
                        const primaryIndex = headers.findIndex((text) => text.includes('primary contact'));
                        const supplierIndex = headers.findIndex((text) => text.includes('supplier name') || text === 'supplier');
                        if (primaryIndex < 0 || supplierIndex < 0) continue;
                        for (const row of tableRows) {
                            if (row === headerRow) continue;
                            const cells = Array.from(row.querySelectorAll('td,th'));
                            if (cells.length <= Math.max(primaryIndex, supplierIndex)) continue;
                            const supplierName = clean(cells[supplierIndex].innerText);
                            const primaryCell = cells[primaryIndex];
                            const link = primaryCell.querySelector('a[href]');
                            const href = link ? (link.getAttribute('href') || '') : '';
                            const primaryText = clean(primaryCell.innerText);
                            const contactName = link ? clean(link.innerText || link.textContent) : primaryText;
                            if (supplierName) out.push({ supplierName, contactName, primaryText, href, source: 'table' });
                        }
                    }
                };

                readGridLikeLayouts();
                readTableLayouts();
                return out;
            }
            """
        )

    contacts: dict[str, SupplierContact] = {}
    seen_scroll_signatures: set[str] = set()
    stagnant_scrolls = 0

    async def scroll_supplier_grid_to_top() -> None:
        await page.evaluate(
            """
            () => {
                const scrollables = Array.from(document.querySelectorAll('*')).filter((el) => {
                    const style = window.getComputedStyle(el);
                    const canScrollY = ['auto', 'scroll'].includes(style.overflowY) || ['auto', 'scroll'].includes(style.overflow);
                    return canScrollY && el.scrollHeight > el.clientHeight + 20;
                });
                for (const el of scrollables) el.scrollTop = 0;
                if (document.scrollingElement) document.scrollingElement.scrollTop = 0;
            }
            """
        )
        await page.wait_for_timeout(500)

    async def advance_supplier_grid_scroll() -> dict[str, object]:
        return await page.evaluate(
            """
            () => {
                const isScrollable = (el) => {
                    const style = window.getComputedStyle(el);
                    const canScrollY = ['auto', 'scroll'].includes(style.overflowY) || ['auto', 'scroll'].includes(style.overflow);
                    return canScrollY && el.scrollHeight > el.clientHeight + 20;
                };
                const candidates = Array.from(document.querySelectorAll('*')).filter(isScrollable);
                const preferred = candidates.filter((el) => {
                    const text = `${el.className || ''} ${el.getAttribute('role') || ''}`.toLowerCase();
                    return text.includes('ag-body') || text.includes('viewport') || text.includes('grid') || text.includes('table');
                });
                const scrollables = [...preferred, ...candidates, document.scrollingElement].filter(Boolean);
                const before = scrollables.map((el, index) => ({
                    index,
                    top: Math.round(el.scrollTop || 0),
                    max: Math.round((el.scrollHeight || 0) - (el.clientHeight || 0)),
                }));
                for (const el of scrollables) {
                    const max = (el.scrollHeight || 0) - (el.clientHeight || 0);
                    if (max <= 0) continue;
                    const step = Math.max(450, Math.floor((el.clientHeight || 500) * 0.85));
                    el.scrollTop = Math.min(max, (el.scrollTop || 0) + step);
                    el.dispatchEvent(new Event('scroll', { bubbles: true }));
                }
                window.dispatchEvent(new Event('scroll'));
                const after = scrollables.map((el, index) => ({
                    index,
                    top: Math.round(el.scrollTop || 0),
                    max: Math.round((el.scrollHeight || 0) - (el.clientHeight || 0)),
                }));
                const signature = after.map((item) => `${item.index}:${item.top}/${item.max}`).join('|');
                const atBottom = after.length > 0 && after.every((item) => item.max <= 0 || item.top >= item.max - 2);
                const moved = before.some((item, index) => after[index] && after[index].top !== item.top);
                return { signature, atBottom, moved, scrollableCount: scrollables.length };
            }
            """
        )

    await scroll_supplier_grid_to_top()

    for _ in range(160):
        rows = await extract_visible_rows()
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                supplier_name = clean_text(row.get("supplierName", ""))
                if not supplier_name:
                    continue
                href = str(row.get("href", ""))
                primary_text = clean_text(row.get("primaryText", ""))
                contact_name = clean_text(row.get("contactName", ""))
                email = extract_email(urllib.parse.unquote(href)) or extract_email(primary_text)
                if "@" in contact_name:
                    contact_name = ""
                status = "found" if email else "primary_contact_found_no_email"
                contacts[normalize_text(supplier_name)] = SupplierContact(
                    manufacturer=supplier_name,
                    contact_name=contact_name,
                    email=email,
                    source_url=page.url,
                    lookup_status=status,
                    notes="Extracted from BOM.com supplier grid Primary Contact column without leaving list page.",
                )

        scroll_state = await advance_supplier_grid_scroll()
        # Reasoning: BOM.com renders a virtualized grid; rows only enter the DOM
        # after scrolling, so keep harvesting while the scroll signature changes.
        signature = str(scroll_state.get("signature", "")) if isinstance(scroll_state, dict) else ""
        moved = bool(scroll_state.get("moved", False)) if isinstance(scroll_state, dict) else False
        at_bottom = bool(scroll_state.get("atBottom", False)) if isinstance(scroll_state, dict) else False
        if not moved or signature in seen_scroll_signatures:
            stagnant_scrolls += 1
            await page.mouse.wheel(0, 700)
        else:
            stagnant_scrolls = 0
            seen_scroll_signatures.add(signature)
        await page.wait_for_timeout(600)
        if at_bottom or stagnant_scrolls >= 4:
            final_rows = await extract_visible_rows()
            if isinstance(final_rows, list):
                for row in final_rows:
                    if not isinstance(row, dict):
                        continue
                    supplier_name = clean_text(row.get("supplierName", ""))
                    if not supplier_name:
                        continue
                    href = str(row.get("href", ""))
                    primary_text = clean_text(row.get("primaryText", ""))
                    contact_name = clean_text(row.get("contactName", ""))
                    email = extract_email(urllib.parse.unquote(href)) or extract_email(primary_text)
                    if "@" in contact_name:
                        contact_name = ""
                    contacts[normalize_text(supplier_name)] = SupplierContact(
                        manufacturer=supplier_name,
                        contact_name=contact_name,
                        email=email,
                        source_url=page.url,
                        lookup_status="found" if email else "primary_contact_found_no_email",
                        notes="Extracted from BOM.com supplier grid Primary Contact column without leaving list page.",
                    )
            break

    return contacts


def supplier_match_key(value: str) -> str:
    """Build a relaxed match key for supplier/manufacturer names."""
    key = normalize_text(value)
    key = re.sub(r"\b(CO|CORP|CORPORATION|INC|INCORPORATED|LTD|LIMITED|LLC|GMBH|SA|AG)\b", " ", key)
    key = re.sub(r"[^A-Z0-9]+", " ", key)
    return re.sub(r"\s+", " ", key).strip()


def find_contact_for_manufacturer(
    manufacturer: str,
    supplier_contacts: dict[str, SupplierContact],
    supplier_list_url: str,
) -> SupplierContact:
    """Match a CSV manufacturer to an extracted supplier-list contact."""
    exact_key = normalize_text(manufacturer)
    if exact_key in supplier_contacts:
        contact = supplier_contacts[exact_key]
        contact.manufacturer = manufacturer
        return contact

    wanted = supplier_match_key(manufacturer)
    for supplier_key, contact in supplier_contacts.items():
        candidate = supplier_match_key(contact.manufacturer or supplier_key)
        if wanted and candidate and (wanted == candidate or wanted in candidate or candidate in wanted):
            return SupplierContact(
                manufacturer=manufacturer,
                contact_name=contact.contact_name,
                email=contact.email,
                source_url=contact.source_url,
                lookup_status=contact.lookup_status,
                notes=f"Matched CSV manufacturer to supplier-list row: {contact.manufacturer}. {contact.notes}",
            )

    return SupplierContact(
        manufacturer=manufacturer,
        source_url=supplier_list_url,
        lookup_status="missing_supplier_list_match",
        notes="Manufacturer was not matched to any visible supplier row after setting page size to 400.",
    )


async def load_supplier_contacts_once(
    context: BrowserContext,
    *,
    bom_url: str,
    page_size: int,
    timeout_ms: int,
    manual_login_pause: bool,
    manual_supplier_list_pause: bool,
) -> dict[str, SupplierContact]:
    """Open the supplier list once, set page size, and harvest all Primary Contact links."""
    page = await context.new_page()
    try:
        await page.goto(bom_url, wait_until="domcontentloaded", timeout=timeout_ms)
        await maybe_accept_signin(page, manual_login_pause=manual_login_pause)
        if manual_supplier_list_pause:
            await pause_for_manual_supplier_list_setup(page_size)
        else:
            await set_supplier_list_page_size(page, page_size=page_size, timeout_ms=timeout_ms)
        contacts = await extract_all_supplier_contacts_from_list(page, timeout_ms=timeout_ms)
        print(f"Extracted {len(contacts)} supplier contact row(s) from BOM.com supplier list.")
        return contacts
    finally:
        await page.close()


def build_subject(components: list[Component]) -> str:
    if len(components) == 1:
        component = components[0]
        identifier = component.manufacturer_part_number or component.internal_part_number or "component"
        return f"Request for RoHS/REACH test report - {identifier}"
    return f"Request for RoHS/REACH test reports - {len(components)} components"


def format_end_products(end_products: Iterable[str]) -> str:
    unique = [product for product in dict.fromkeys(clean_text(x) for x in end_products) if product]
    return "; ".join(unique) if unique else "End product not identified"


def batch_end_products(components: list[Component]) -> str:
    return format_end_products(product for component in components for product in component.end_products)


def format_component_list(components: list[Component]) -> str:
    lines: list[str] = []
    for index, component in enumerate(components, start=1):
        name = component.description or component.internal_part_number or "Unnamed component"
        sku = component.manufacturer_part_number or component.internal_part_number or "SKU not listed"
        used_in = format_end_products(component.end_products)
        # Reasoning: Logan requested plain component lines; append end-product usage
        # directly to each line so suppliers can see which finished goods need coverage.
        lines.append(f"Component {index}: {name} - SKU: {sku} - Used in: {used_in}")
    return "\n".join(lines)


def build_local_email_body(
    *,
    contact: SupplierContact,
    components: list[Component],
    requester_name: str,
    requester_company: str,
) -> str:
    return (
        "Hi,\n\n"
        f"My name is {requester_name}, I am the regulatory engineer here at Cornelis. "
        "I need to request RoHS/REACH test reports for the following components below. "
        "We are obtaining UAE compliance on our end products and they require us to provide "
        "RoHS/REACH test reports for components that make up our end product. Note this request "
        "is not for a DoC, but for the actual RoHS/REACH test report for the components below. "
        "Could you please help me obtain these or point me in the right direction?\n\n"
        f"{format_component_list(components)}\n"
    )


def component_to_dict(component: Component) -> dict[str, str | int]:
    return {
        "csv_row_number": component.row_number,
        "manufacturer": component.manufacturer,
        "internal_part_number": component.internal_part_number,
        "manufacturer_part_number": component.manufacturer_part_number,
        "description": component.description,
        "end_products": format_end_products(component.end_products),
    }


def create_eml_draft(
    *,
    output_dir: Path,
    contact: SupplierContact,
    components: list[Component],
    subject: str,
    body: str,
    requester_email: str,
    sequence: int,
) -> Path:
    drafts_dir = output_dir / DRAFTS_DIR
    drafts_dir.mkdir(parents=True, exist_ok=True)

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = requester_email or ""
    msg["To"] = contact.email or ""
    msg["Date"] = email.utils.formatdate(localtime=True)
    msg.set_content(body)

    manufacturer = safe_filename(contact.manufacturer)
    identifier = safe_filename(components[0].manufacturer_part_number or components[0].internal_part_number or "components")
    path = drafts_dir / f"{sequence:04d}_{manufacturer}_{identifier}.eml"
    with path.open("wb") as handle:
        handle.write(bytes(msg))
    return path


def build_mailto_url(to_email: str, subject: str, body: str) -> str:
    query = urllib.parse.urlencode({"subject": subject, "body": body})
    return f"mailto:{urllib.parse.quote(to_email)}?{query}"


def write_report(output_dir: Path, rows: list[dict[str, object]]) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    report_path = output_dir / REPORT_FILE
    fieldnames = [
        "manufacturer",
        "contact_email",
        "contact_name",
        "lookup_status",
        "draft_status",
        "component_count",
        "end_products",
        "draft_path",
        "subject",
        "source_url",
        "notes",
    ]
    with report_path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in fieldnames})
    return report_path


async def run(args: argparse.Namespace) -> int:
    if async_playwright is None:
        print("Missing dependency: playwright. Install with: pip install -r requirements.txt", file=sys.stderr)
        print("Then install browser binaries with: python -m playwright install chromium", file=sys.stderr)
        return 2

    csv_path = Path(args.csv).resolve()
    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    components = read_csv_components(csv_path, limit=args.limit)
    if not components:
        print("No components with a manufacturer value were found in the CSV.", file=sys.stderr)
        return 1

    grouped = group_components_by_manufacturer(components)
    cache_path = output_dir / CONTACT_CACHE_FILE
    contact_cache = load_contact_cache(cache_path) if not args.no_cache else {}
    ai_client = CornelisAIClient.from_env() if args.use_cornelis_ai else CornelisAIClient()

    report_rows: list[dict[str, object]] = []
    draft_sequence = 1

    print(f"Loaded {len(components)} unique component(s) across {len(grouped)} manufacturer(s).")
    print(f"Output directory: {output_dir}")

    async def create_outputs_from_contacts(
        supplier_contacts: dict[str, SupplierContact],
        context: Optional[BrowserContext] = None,
    ) -> None:
        nonlocal draft_sequence
        for manufacturer_key, manufacturer_components in grouped.items():
            manufacturer = manufacturer_components[0].manufacturer
            cache_key = normalize_text(manufacturer)
            contact = find_contact_for_manufacturer(
                manufacturer,
                supplier_contacts=supplier_contacts,
                supplier_list_url=args.bom_url,
            )
            contact_cache[cache_key] = contact
            if not args.no_cache and not args.skip_supplier_lookup:
                save_contact_cache(cache_path, contact_cache)

            batches = (
                [[component] for component in manufacturer_components]
                if args.email_mode == "per-component"
                else [manufacturer_components]
            )

            for batch in batches:
                subject = build_subject(batch)
                body = ai_client.draft_email_body(
                    contact=contact,
                    components=batch,
                    requester_name=args.requester_name,
                    requester_company=args.requester_company,
                ) or build_local_email_body(
                    contact=contact,
                    components=batch,
                    requester_name=args.requester_name,
                    requester_company=args.requester_company,
                )

                draft_status = "skipped_missing_email"
                draft_path = ""
                notes = contact.notes
                if contact.email:
                    path = create_eml_draft(
                        output_dir=output_dir,
                        contact=contact,
                        components=batch,
                        subject=subject,
                        body=body,
                        requester_email=args.requester_email,
                        sequence=draft_sequence,
                    )
                    draft_path = str(path)
                    draft_status = "draft_created"
                    draft_sequence += 1

                    if args.open_mailto and context is not None:
                        mailto_url = build_mailto_url(contact.email, subject, body)
                        # Reasoning: Playwright's Python API does not have a JavaScript-style
                        # .then() method; create the page first, then navigate it to the mailto URL.
                        mailto_page = await context.new_page()
                        await mailto_page.goto(mailto_url)
                    elif args.open_mailto and context is None:
                        notes = f"{notes}; mailto opening skipped because supplier lookup/browser was skipped.".strip("; ")
                else:
                    notes = f"{notes}; no email found, so no draft was created.".strip("; ")

                report_rows.append(
                    {
                        "manufacturer": manufacturer,
                        "contact_email": contact.email,
                        "contact_name": contact.contact_name,
                        "lookup_status": contact.lookup_status,
                        "draft_status": draft_status,
                        "component_count": len(batch),
                        "end_products": batch_end_products(batch),
                        "draft_path": draft_path,
                        "subject": subject,
                        "source_url": contact.source_url,
                        "notes": notes,
                    }
                )

    if args.skip_supplier_lookup:
        # Reasoning: this mode lets the user regenerate drafts/reports after CSV
        # parsing changes, such as end-product usage, without reopening BOM.com.
        print(f"Skipping BOM.com supplier lookup; using cached contacts from: {cache_path}")
        await create_outputs_from_contacts(contact_cache)
    else:
        async with async_playwright() as playwright:
            context = await playwright.chromium.launch_persistent_context(
                user_data_dir=str(Path(args.user_data_dir).resolve()),
                headless=args.headless,
                viewport={"width": 1400, "height": 950},
            )
            try:
                supplier_contacts = await load_supplier_contacts_once(
                    context,
                    bom_url=args.bom_url,
                    page_size=args.supplier_page_size,
                    timeout_ms=args.timeout_ms,
                    manual_login_pause=args.manual_login_pause,
                    manual_supplier_list_pause=args.manual_supplier_list_pause,
                )
                await create_outputs_from_contacts(supplier_contacts, context)
            finally:
                await context.close()

    report_path = write_report(output_dir, report_rows)
    print(f"Wrote outreach report: {report_path}")
    if not args.no_cache:
        print(f"Wrote/updated contact cache: {cache_path}")
    print(f"Drafts directory: {output_dir / DRAFTS_DIR}")
    print("Review all .eml drafts before sending.")
    return 0


def positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("Value must be positive.")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Create RoHS/REACH supplier outreach email drafts from a CSV BOM/PLM export."
    )
    parser.add_argument("csv", help="Path to the input CSV file.")
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR, help="Directory for report, cache, and .eml drafts.")
    parser.add_argument("--bom-url", default=BOM_SUPPLIER_URL, help="BOM supplier list URL.")
    parser.add_argument(
        "--user-data-dir",
        default=".playwright-bom-profile",
        help="Persistent browser profile directory used to retain BOM.com login cookies.",
    )
    parser.add_argument("--timeout-ms", type=positive_int, default=20000, help="Browser action timeout in milliseconds.")
    parser.add_argument("--supplier-page-size", type=positive_int, default=400, help="Supplier list rows per page to select before extracting contacts.")
    parser.add_argument("--limit", type=positive_int, default=None, help="Optional maximum number of unique components to process.")
    parser.add_argument(
        "--manual-supplier-list-pause",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Pause so you can manually set the BOM.com supplier grid page size to 400 before extraction.",
    )
    parser.add_argument("--headless", action="store_true", help="Run browser headless. Non-headless is safer for login/review.")
    parser.add_argument(
        "--manual-login-pause",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Pause after opening BOM.com so the user can sign in before automation continues.",
    )
    parser.add_argument(
        "--email-mode",
        choices=["per-component", "per-manufacturer"],
        default="per-manufacturer",
        help="Create one email listing all components for each manufacturer/supplier by default; use per-component only if separate requests are needed.",
    )
    parser.add_argument("--requester-name", default="Logan Derrick", help="Sender name in drafts.")
    parser.add_argument("--requester-company", default="Cornelis Networks", help="Company name in drafts.")
    parser.add_argument("--requester-email", default="", help="Optional From address for .eml drafts.")
    parser.add_argument("--refresh-contacts", action="store_true", help="Ignore cached contacts and re-query BOM.com.")
    parser.add_argument("--no-cache", action="store_true", help="Do not read/write the supplier contact cache.")
    parser.add_argument(
        "--skip-supplier-lookup",
        action="store_true",
        help="Do not open BOM.com; reuse supplier contacts already saved in the cache to regenerate reports/drafts.",
    )
    parser.add_argument(
        "--use-cornelis-ai",
        action="store_true",
        help="Use Cornelis AI for email body drafting when CORNELIS_AI_ENDPOINT is configured.",
    )
    parser.add_argument(
        "--open-mailto",
        action="store_true",
        help="Also open mailto draft windows. Disabled by default to avoid a flood of draft windows.",
    )
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        print("Interrupted by user.", file=sys.stderr)
        return 130
    except Exception:
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
