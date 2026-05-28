# RoHS/REACH Supplier Outreach Script

This utility reads a BOM/PLM CSV, looks up each component manufacturer in the BOM.com supplier list, opens the supplier/contact page in a visible browser, and creates one email draft per supplier/manufacturer requesting RoHS/REACH test reports for all matching components from that supplier.

## Safety Notes

- The script creates `.eml` draft files only. It does **not** send email.
- Browser automation runs visibly by default so you can sign in and verify actions.
- Contact lookup results are cached in `rohs_outreach_output/supplier_contacts_cache.json` to avoid repeated site lookups.
- Review every generated draft before sending.

## Input CSV Requirements

The script expects a manufacturer column. It checks these header names case-insensitively:

- `proto_manuafacturer` (matching the current requested field spelling)
- `proto_manufacturer`
- `proto_manufacturer_name`
- `manufacturer`
- `manufacturer name`
- `mfr`
- `mfr name`

Optional columns used in the draft when present:

- Internal part number: `item_number`, `item number`, `number`, `part number`, `internal part number`
- Manufacturer part number: `proto_manufacturer_item_number`, `manufacturer_item_number`, `manufacturer item number`, `manufacturer part number`, `mfr part number`, `mpn`
- Description: `description`, `item description`, `part description`, `item_name`, `item name`
- BOM/end-product level: `level`, `bom level`, `bom_level`

For BOM exports like `980245.csv`, the script treats each `level` = `0` row as the active end product until the next `level` = `0` row. Every outreach component below that section is tagged with the end product it is used in. If the same component appears under multiple end products, the generated email line and report list all detected end products.

## Install

From the repository root:

```bat
cd rohs-outreach-script
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python -m playwright install chromium
```

## Run

```bat
cd rohs-outreach-script
.venv\Scripts\activate
python rohs_outreach.py "..\path\to\your-input.csv" --requester-name "Logan Derrick" --requester-email "logan.derrick@cornelisnetworks.com"
```

The browser will open the BOM.com supplier page. If prompted, sign in. The script will then pause again so you can manually set the supplier grid page size to `400`. After the page shows the supplier grid like the screenshot, press Enter in the terminal and the script will extract the visible grid rows.

Outputs are written to `rohs_outreach_output/` by default:

- `rohs_outreach_report.csv`: lookup, draft status, and end-product usage summary
- `supplier_contacts_cache.json`: cached manufacturer/contact lookup data
- `drafts/*.eml`: email drafts for review in Outlook or another mail client

## Useful Options

The default behavior is one draft per manufacturer/supplier. For example, if 10 BOM components share the same supplier, the script creates one email to that supplier listing all 10 components.

Create separate drafts per component only when needed:

```bat
python rohs_outreach.py "..\path\to\your-input.csv" --email-mode per-component
```

Process only the first 10 unique components while testing:

```bat
python rohs_outreach.py "..\path\to\your-input.csv" --limit 10
```

Refresh cached contacts:

```bat
python rohs_outreach.py "..\path\to\your-input.csv" --refresh-contacts
```

Use a custom output directory:

```bat
python rohs_outreach.py "..\path\to\your-input.csv" --output-dir "outreach-output"
```

## Optional Cornelis AI Integration

The script can use Cornelis AI to draft the email body if your environment provides an HTTP endpoint.

Set these environment variables before running:

```bat
set CORNELIS_AI_ENDPOINT=https://your-cornelis-ai-endpoint.example/api
set CORNELIS_AI_API_KEY=your-token-if-required
set CORNELIS_AI_TIMEOUT_SECONDS=30
python rohs_outreach.py "..\path\to\your-input.csv" --use-cornelis-ai
```

If the endpoint is not configured or the request fails, the script automatically falls back to a local deterministic email template.

## Notes About BOM.com Automation

Because app.bom.com may change page structure or require SSO/MFA, the lookup logic uses best-effort selectors:

1. Open the supplier list URL once.
2. Pause for manual login by default.
3. Pause again so the user can manually change the supplier grid page size to `400` rows.
4. Stay on that supplier list page; do **not** click supplier names and do **not** navigate to supplier detail pages.
5. Read the visible grid layout shown by BOM.com, including `Supplier Name` and `Primary Contact` columns.
6. Scroll through the grid viewport to collect loaded supplier rows.
7. Extract the email address from each row's `Primary Contact` link/cell.
8. Match CSV manufacturers against the extracted supplier-list rows.

The script intentionally avoids clicking the `Primary Contact` link because BOM.com may launch the local email program automatically. Instead, it reads the contact email and creates controlled `.eml` draft files in the output folder. If a contact cannot be found, the report row is marked and no draft is created for that contact.
