# SB EMPIRE — Staff & Timesheets

A server-backed staff management and weekly timesheet app for SB EMPIRE, built for the `tracknow1984/sbwages` Render project.

## Included

- Admin tabs: Staff Details, Timesheets and Settings.
- Staff contact and emergency contact details; hourly rate in AUD; username; optional password; active/terminated status; saved per-staff timesheet work-week profiles.
- Searchable staff table with edit and email invitation actions.
- Separate `/admin/login` and `/employee/login` pages.
- Employee contact updates, daily start/finish times and activity notes across the selected date range, separate Save day and Commit day buttons, calculated hours, live totals and weekly submission.
- Committed days are locked on the server. Only administrators can correct or unlock them, with a required reason and a retained change history. Admins can see draft weeks as soon as a day is saved.
- Each daily entry shows its automatic First logged timestamp and, after an hours/activity change, Last updated timestamp, with the staff/admin name. These use the server's save time, displayed in Brisbane time (AEST), separately from work times or phone clocks. First logged is preserved through edits, commits and unlocking. Earlier entries without logging metadata are labelled as unknown; deployment never invents historical timestamps. Manual hours and BINFLOW workday entries use the same recording rules.
- Admin can save Monday–Sunday, Monday–Friday, or Saturday to the following Friday on each staff profile. New timesheets follow that choice; existing sheets retain their saved date range. Dates use Australia/Brisbane.
- Employees may submit at any time, including before Sunday when working a partial week. Entered days must be committed; days not worked can stay blank. Submitted records are locked and visible in the admin table and employee history.
- Submission snapshots the rate, hours and weekly amount. Later rate changes do not rewrite submitted records.
- Hashed passwords, server-side role and ownership checks, CSRF protection, login throttling and single-use 48-hour password setup invitations. Termination revokes existing employee sessions.

The weekly amount is base hourly rate × hours, rounded to cents. This is a timesheet tool, not a complete Australian payroll engine; it does not calculate overtime, awards, allowances, tax, leave or superannuation.

## Deploy to Render

The repository contains `render.yaml` for a Python web service with a persistent disk. This configuration requests a paid Starter service and disk; review Render's displayed charges before creating it. No Render deployment is created by committing this repository.

1. In Render, create a **Blueprint** and connect `tracknow1984/sbwages`.
2. Set `ADMIN_EMAIL` and a unique `ADMIN_PASSWORD` of at least 12 characters. The initial username is `admin` unless changed via `ADMIN_USERNAME`.
3. Set `APP_URL` to the actual HTTPS Render URL. If it is not known yet, set it after the service is created, before inviting staff.
4. Configure the SMTP variables below when ready to send email. The app works without SMTP; invitation attempts explain that setup is required. No staff invites are sent automatically.
5. Open `/admin/login`, add a staff member, then use **Email invite**. Employees use `/employee/login`.

For a manually configured Render web service:

- Build command: `pip install -r requirements.txt`
- Start command: `gunicorn 'app:create_app()' --bind 0.0.0.0:$PORT --workers 1 --threads 4`
- Health check: `/health`
- Persistent disk mount: `/var/data`
- `DATABASE_PATH=/var/data/sbwages.db`
- Generate a random `SECRET_KEY` of at least 32 characters and set the remaining environment variables from `.env.example`.

Do not use an ephemeral filesystem for live staff records. SQLite is configured for one service instance with a persistent disk. Back up the database using SQLite's backup API, and verify restoration before relying on it for business records. SQLite WAL files must not be copied independently as a backup. Multiple service replicas would require a shared database architecture.

The first admin is created only if no admin exists. Changing `ADMIN_PASSWORD` later does not reset the saved account. Use a controlled database maintenance procedure for admin password recovery; do not delete the live database. Keep the signing key stable across deployments unless intentionally revoking sessions.

## Nightly backup and recovery

The web worker starts an independent timer at application startup. The first run takes a baseline immediately. Daily backups start at 22:00 Australia/Brisbane without requiring a web request. After downtime the worker takes one current snapshot if the last deadline was missed. It cannot reconstruct changes already lost during an outage. Errors trigger retries every 15 minutes. Check the admin dashboards and search the Render service logs for `SBBackup`. A verified record includes the snapshot time, file sizes, number of copies and free space. Check that `var_data=True` in production.

SQLite's online backup API captures the shared database including staff records, uploads, PODs and BinFlow jobs. It excludes demo databases, unsubmitted device data, source code and Render environment secrets. Preserve the configured secrets separately, including the original application signing and integration keys. The service keeps up to seven verified archives in `$DATABASE_PATH.backups` on the same Render disk. It can remove older archives to reserve 160 MiB for operations. If the next copy cannot fit alongside the latest verified copy, increase storage. Loss of the entire disk can also destroy these archives. No external copies are sent.

### Recovery drill

1. In a private service shell list the archive names with `ls -1 "${DATABASE_PATH}.backups/"`. Choose a verified timestamp before the incident. Keep the digest in the filename. Treat these files as sensitive payroll and customer data. Never commit an archive.
2. In a secure location with free space for the uncompressed database, run `python database_backups.py /path/to/original-archive.sqlite3.gz /path/to/new-recovery.db`, substituting the actual paths. This command checks the checksum, SQLite integrity and core tables before creating a private file. It refuses to overwrite a database. If verification fails, keep the original and test an earlier copy.
3. Inspect counts, last job, staff timesheets and sample documents read-only in isolation. Keep automated integrations and notifications disabled. Confirm the expected recovery point and reconcile newer driver scans before any switch.
4. A production cutover requires a maintenance window and explicit approval for any lost changes. Stop writers, preserve the current database and matching sidecars together, and use a fresh persistent path for the verified database. Never mix an old WAL with restored data. Restart with the original secrets, check the dashboards and confirm a new verified backup. Do not replace the live disk as a recovery drill.

## Email configuration

Set these in Render's environment, never in GitHub source:

| Variable | Purpose |
|---|---|
| `SMTP_HOST` | Email provider's SMTP server |
| `SMTP_PORT` | Usually 587 for STARTTLS, or 465 for implicit TLS |
| `SMTP_USERNAME` | SMTP account username |
| `SMTP_PASSWORD` | Provider SMTP credential or app password |
| `SMTP_FROM` | Provider-authorised sender address |
| `SMTP_SSL` | `true` for implicit TLS; otherwise STARTTLS is required |
| `APP_URL` | Actual HTTPS app origin, without a trailing slash |

The SMTP integration uses password/app-password authentication over TLS. Providers requiring OAuth-only SMTP need a provider-supported SMTP relay or a future OAuth integration. Settings show configuration presence, not a verified connection. An email is reported sent only when SMTP accepts it; inbox delivery depends on the provider. Failed sends invalidate the new link and show an error. Re-inviting staff sends a new password setup link; raw passwords are never emailed or shown in the staff table.

## Local development

### Rental Income and consolidated BlockTexx rental

Admin BINFLOW → Rental Income (`/binflow/rental-income`) compares each client account's active proposed on-site bin targets with actual recorded customer-site custody, using the weekly rates in Bin sizes. Expand a client for site and size detail. Warehouse stock, rotation allowances, truck stock and undelivered reservations are excluded from actual rent. Retired proposals do not remove bins still recorded at those sites from actual rental review.

The national summary combines all clients into one **BlockTexx fortnightly charge estimate**: current actual weekly rental × 2, plus 10% GST rounded once on the consolidated subtotal. This is a current snapshot, not a historical billing-period calculation or an issued invoice. Review within-fortnight quantity/rate changes separately. The client/state filters affect only the detail table; the payer summary and CSV export remain national.

Unset rates remain incomplete rather than free. Zero is an explicit zero rental rate. Unlinked profiles and sites without proposed quantities remain visible and mark the proposed total incomplete. IN SERVICE bins are billable in the estimate; damaged/lost records are flagged for review and prevent a confirmed total, with the priced subtotal shown separately. Lost bins are excluded from on-site counts. No customer, stock or allocation records are changed by this report.

### Editable bin sizes and pricing

BINFLOW → Setup → Bin sizes provides an Edit action for each size's label, litre capacity, default empty tare, weekly rental and capital purchase amount. Prices are optional AUD amounts per bin excluding GST; rental is per week and purchase is a one-off unit cost. Blank means not set, while zero is recorded as $0.00. These are catalogue values, not automatic invoice charges.

Amounts are stored in cents. Manager and administrator edits use CSRF protection, version checks and an audit history. Changes preserve bin IDs, measured physical-bin tares and saved docket details. Updated defaults apply to newly registered bins, and renamed/resized standard sizes remain edited after restart without recreating the original size. Existing prices start unset.

### Supplier Register

BINFLOW → Client profiles shows **Supplier Register** directly below the Customer site register, with separate **Industry Supplier** and **Decomm Partners** registers. Both have direct links under **Supplier Register** in the staff menu.

Both supplier categories use the customer's 12 site/contact fields (with Supplier Site as the site-name label), responsive tables, search, filters, sorting, pagination and add/edit forms for managers and administrators. Supplier records have independent persistent storage, duplicate-site checks, CSRF protection, edit versions and an audit history. Existing customer records and operational allocations are preserved; supplier contact entries do not create customer accounts, collection locations or bin allocations.

Requires Python 3.12. Install `requirements.txt`, export environment variables from `.env.example` with your own values, and set `COOKIE_SECURE=false` only for local HTTP. `.env` is not loaded automatically.

```sh
python -m flask --app 'app:create_app()' run
```

No demo accounts or staff data are seeded. Only the configured admin is created. Do not commit database files, passwords or real staff records.

## Validation

```sh
python -m unittest discover -s tests -v
node --check static/app.js
```

The integration tests exercise staff creation/editing, employee field restrictions and isolation, all three work-week profiles, calculations and rounding, locked submission snapshots, invalid inputs, CSRF, termination, invitation activation and replay protection, SMTP failure and login throttling. SMTP is mocked in tests; live email and Render deployment require configuration. The daily entry workflow is also checked in a local browser when browser dependencies are available.

Existing employees default to Monday–Sunday. Monday–Friday has five dated rows and shows the just-ended Friday on weekend visits. Saturday to the following Friday has seven dated rows and advances weekly without overlap. Existing staff selections of the third option automatically use the corrected Saturday–Friday profile. Any saved records from the earlier nine-day option retain their original dates and are labelled as previous periods. Work-week choices survive restarts. Each new sheet snapshots its profile and start date; existing drafts, submitted sheets and payments retain their dates and totals after profile changes. Historical Friday-ending sheets retain their original seven-day range. Admin review, history and payment slips use each sheet’s saved range. Payroll exports are not included.


## Daily commits and administrator corrections

- Each date has its own start time, finish time, activity notes and Save day / Commit day actions. Committing one date does not save other unsaved dates. The interface warns before discarding unsaved edits elsewhere.
- Hours are elapsed minutes converted to decimal hours, rounded to two places. No break time is deducted automatically. Finish must be later than start on the same date; split overnight shifts across dates. Blank times represent zero hours.
- Weekly submission requires every entered day with hours or notes to be committed. Blank days can remain empty. Committed days and submitted weeks reject employee edits even through direct requests.
- Admin: TIMESHEETS → View week → Edit / unlock. A correction stays locked and recalculates the total using the submitted rate if already submitted. Unlocking reopens the week as a draft and requires the employee to recommit and resubmit; draft estimates use the employee's current rate. Other committed days stay locked.
- Administrator changes store the reason, administrator, timestamp and previous day/week values in `entry_audit`. No records are deleted.
- Startup applies an additive SQLite migration for time fields and daily locks. Existing hours, submissions and accounts are preserved; historical submitted entries are marked locked without inventing start/finish times. Existing draft hours remain visible until the user supplies times and saves/commits the day.

## Staff documents and annual leave

- Staff DOCUMENTS accepts PDF, JPG and PNG files up to 5 MB. Files are stored privately in SQLite alongside existing data on the persistent volume; no public upload URLs are created. Backups must include the database and its WAL correctly.
- Admin lands on DASHBOARD with active document and pending leave queues. DOCUMENTS provides View, Archive and Email actions. Archived documents remain available to admin and their owner. Email asks admin for one recipient, attaches the file through the existing SMTP settings, and records successful sends. No automatic emails are sent on upload.
- ANNUAL LEAVE accepts inclusive first/last dates starting today or later. Pending/approved requests cannot overlap. Admin approves or disapproves once and can add comments; employees see status and comments in their tab. Review records admin and time. This is an approval workflow, not an accrual balance or payroll integration.
- Existing users, timesheets and licence details are retained through additive schema creation.

## EMPIRE WIRE and staff home

- Staff log in to HOME, showing their EMPIRE WIRE notice board, daily timesheet status, licence expiry and shortcuts. Licence alerts highlight expiry within 30 days, expiry today and overdue dates; missing dates link to My Details.
- Admin EMPIRE WIRE selects one active employee and sends a title, pasted job/information text and normal/urgent priority. The recipient alone sees the notice and can mark it as read. Admin sees read status and time; viewing the dashboard does not mark messages read.
- Notices are in-app, not SMS, email or device push. While staff have Home or EMPIRE WIRE open, the app checks every 30 seconds for new notices and shows a View updates prompt without discarding forms.
- Mobile navigation uses a compact grid; timesheets, document lists and leave requests become cards on narrow screens. Existing daily commit locks and early submission remain in place.

## Date format and timesheet grouping

- Dates are displayed as DD.MM.YYYY throughout the app; timestamps show DD.MM.YYYY · HH:MM in Brisbane time. Licence and leave date entry uses DD.MM.YYYY with an optional native calendar picker. Storage and internal URLs retain ISO dates.
- Admin timesheets and staff history are grouped by their recorded week ending, newest first. Each expandable week shows date range, total hours, total amount and draft/submitted counts; the newest week starts open. Existing Friday-ending records keep their original dates.

## Payment records and staff pay slips

- Admin opens a submitted individual timesheet → Process Payment → enters cash, transfer and deduction amounts → Process. The three amounts must exactly equal the submitted total; any can be zero. This records payment only and initiates no transfer.
- Each timesheet can have only one payment. A database uniqueness constraint and write transaction prevent duplicate processing. Paid timesheets cannot be corrected or unlocked, preserving their recorded total.
- Payment records snapshot staff name, week, hours, hourly rate, cash/transfer/deduction amounts, processing date and administrator. Later staff changes do not rewrite slips. Staff see their own Pay Slips, payment status in history and the latest payment on Home. Admin can view the same slip.
- Print / Save PDF uses the browser print dialog. Slips show cash, transfer, manually entered deductions and net pay; they do not calculate tax or superannuation automatically.

## SB Empire branding

The header uses the SB EMPIRE .CO brand mark from the sbempire.co website icon asset (https://img1.wsimg.com/isteam/ip/9b8113f0-1359-42dd-8bb9-a95e43af7815/blob.png/:/rs=w:180,h:180,m), saved locally as static/sb-empire-logo.jpg. The visual palette is blue, black and grey; existing page layout and workflows are retained. The header and footer identify Staff, Timesheets & Operations.

The approved blue SB EMPIRE logo with “Building Opportunities and Delivering Solutions” is now used in the top header as static/sb-empire-header.webp. A clean white background replaces the supplied checkerboard, with responsive sizing and the Staff, Timesheets & Operations label retained.


## Staff prestarts

Staff use PRESTART to choose T595 BOBCAT, SUMITOMO EXCAVATOR, DEMAG ROLLER, MITSUBISHI RIGID or ACCO TIPPER. Machines record hour-meter readings; vehicles record odometer kilometres. Versioned checklist labels, answers, defect notes, employee name, drawn signature, declaration and Brisbane submission timestamp are saved together. Each check requires an answer, Fail/No requires a note, and only applicable optional checks accept N/A. Fit-for-duty Yes or No and an explicit signed acknowledgement are required; No can be submitted with notes so admin receives the concern.

Admin PRESTART lists completed signed records and has a failed-items/fitness-concerns filter with direct links. Staff can view only their own records. Submissions are immutable and duplicate submissions are deduplicated. No email is sent. These are basic operational checks to use alongside the equipment manual and site procedures; a submitted form is not a maintenance clearance or certification. This feature does not reset any existing data.

Prestart checks use compact Pass/Fail buttons (Yes/No for greasing), with N/A only for optional equipment. Notes are collapsed until needed. Each line supports one optional JPG/PNG/WebP photo, up to 5 MB and 20 megapixels (30 MB combined per form). Photos are decoded, orientation-corrected, resized and re-encoded without source metadata, then stored privately with the record. Signatures are drawn with touch, stylus or mouse; the server validates the stroke data and renders a PNG. Blank signatures are rejected. Original typed sign-offs remain readable on historical records. Photo and signature routes allow only admin or the submitting employee. On a validation error, staff must reselect their files; answers and drawn signature remain in the form.

Equipment also includes CAT D6 DOZER, HYSTER FORKLIFT and FORKFORCE 2.5T, with dozer/forklift-specific checks and hour-meter readings. One prestart per asset per Brisbane calendar day is accepted across all employees. Completed equipment is marked in the selector and shows the submitter/time when selected. A transaction locks the daily check and insert to prevent concurrent duplicate submissions. Existing history is retained. A completed equipment check does not transfer the signer's fitness-for-duty declaration to another operator.

The equipment selector groups Machines and Vehicles and immediately loads the appropriate checklist on selection, including the daily duplicate check. Machine choices are T595 BOBCAT, SUMITOMO EXCAVATOR, DEMAG ROLLER, CAT D6 DOZER, HYSTER FORKLIFT and FORKFORCE 2.5T; MITSUBISHI RIGID and ACCO TIPPER are vehicles.


## Timesheet archive and deletion

Admin timesheet rows include Archive (or Restore in the Archived view) and Delete beside View week. Archive only organises the admin list; staff history, committed locks, payment records and pay slips remain available. Delete requires a dedicated confirmation page and CSRF-protected POST. Deletion removes only the selected sheet, its daily entries and matching correction history, plus any linked payment/pay slip after explicit confirmation. If a payment is processed after the confirmation page was opened, deletion stops for a fresh review. Employee accounts and unrelated modules are retained.

Staff contact details include an optional emergency contact phone number, editable by admin and the employee and displayed in the admin staff table. Existing records are preserved.

Licence front/back photos can be uploaded separately from contact details by the employee or admin on the staff edit page. Preview and download require admin or owner access. Photos use the existing 5 MB JPEG/PNG/WebP validation and normalisation, are stored privately in SQLite, and replace only the selected side. Both files validate before either is saved.

Admin annual leave includes Archive/Restore and confirmed Delete controls. Archived requests leave the active admin queue and pending dashboard count but remain in staff history with their original decision and overlap rules. Delete permanently removes one request and its decision; if the decision changes after confirmation was opened, admin must review it again.

Payment deductions default to zero for historical payments. The payment-table constraint is migrated atomically while retaining payment IDs and snapshots. Cash + transfer + deductions must equal the submitted timesheet total. Net pay on slips and staff Home excludes deductions.

Payment processing prominently displays a live balance remaining and total allocated as cash, transfer and deductions are entered. Over-allocation is highlighted; processing is enabled only when all inputs are valid and the balance is zero.

## BlockTexx collection modelling

Admin → BLOCKTEXX MODEL provides a shared, saved collection-analysis model for QLD, NSW, VIC and SA. Import a prepared version-1 JSON model through the admin screen, review it, then Save model. Customer schedules and commercial assumptions belong in the private database/import file, not the public repository. No customer data is seeded by this change.

Each run row is one complete workday or contractor attendance, including all depot returns. Enter occurrences per four weeks, round-trip kilometres, driving, customer handling, depot handling, preparation, waiting and unpaid break minutes. Working time excludes breaks; elapsed time includes them. The contractor minimum applies once per run row. Combine trips sharing one attendance rather than billing the minimum repeatedly. Calendar-month totals use four-week values × 13 / 12. Eight-week services average 0.5 occurrences per four weeks; ad hoc frequencies remain blank until budgeted.

Customer source schedules and proposed grouped runs are separate. Rows retain source references, equipment descriptions, frequency and assumptions. Missing frequencies/measurements and unassigned customers prevent a complete collection-only per-kg result. Known cost subtotals remain visible; these are not final proposal prices. Depot or sequence changes invalidate the draft route distance/driving estimates. Verified measurements require source/date evidence. Kilograms are a single state intake denominator and are not re-added for later movements.

The later-stage partner address register is retained separately. Decom deliveries, returns, consolidation, Threadtexx delivery and shredding do not enter stage-one totals. Own-fleet monthly allowances and contractor rates are editable; unset prices stay unpriced.

Model data is stored in new additive SQLite tables with administrator attribution and revision history. Saves reject stale revisions so another admin's work cannot be overwritten silently. Every page, save and export requires admin access; saves use existing CSRF protection. JSON supports model transfer and draft recovery; CSV exports the saved run tables. The screen warns before closing an unsaved draft. Existing payroll, rental and staff tables are unchanged.

Focused checks: `python -m unittest discover -s tests -p test_blocktexx.py -v` and `node --check static/blocktexx.js`.

Collection sites now retain their original spreadsheet frequency alongside editable model frequency and visits per four weeks. State cards show dynamic visit demand and average calendar-month visits. Frequency changes flag discrepancies with linked run attendances; collection cost/kg remains incomplete until the grouped route plan is reconciled. Changing frequency does not invent new kilograms or silently multiply unrelated customers on a shared route.

Deployment can populate the initial model from private `BLOCKTEXX_INITIAL_MODEL_GZIP_B64` configuration (gzip-compressed UTF-8 version-1 JSON, base64-encoded). Bootstrap validates the full data, attributes the initial revision to an existing admin and logs only the imported count. It initializes an absent/empty customer model once. Any populated model is retained on subsequent restarts so saved frequency edits are never reset.

The BlockTexx collection model includes editable 14-pallet-position load planning
for NSW and QLD. Container quantities are inferred from physical equipment rows,
with separate editable quantities, space allowances and loaded weights. Load
splits preserve customer order and show depot returns; they are not road routing
or verified vehicle-fit calculations. Unknown payloads remain explicitly
space-only. Additional loads block complete collection rates until revised
distance and handling allowances are entered. Startup performs one audited
capacity migration of existing runs, preserving the previous revision.

## Daily company / contractor analysis

Each state's local planner offers company vehicles, contractors, or mixed operation.
Mixed operation uses the detailed cost profile and stores `day_operators` by
four-week calendar key (`1:0` is Week 1 Monday). Every scheduled day needs an
operator; missing assignments are flagged and their unknown variable costs are
excluded from provisional known-cost rates. Assignments remain attached to the
day when runs move, and Save model persists them with the existing revision check.

Daily and weekly/monthly analysis separates company costs, contractor costs,
shared building costs, operator days and pickup kilograms. Combined cost/kg is
summed costs divided by summed pickup kg, including zero-pickup-day overheads.
Local transfer kilograms are not counted as new pickups. Full-company and
full-contractor comparison columns are alternatives, not additional costs.

Mixed planning retains committed company wages, super, workers compensation,
truck lease/insurance and other company budgets for the full period. The entered
full-company monthly fuel budget is allocated evenly over all scheduled working
days in the four-week cycle and charged only to company days. Contractor minimums,
base charges and demurrage apply only to contractor days, grouped once per day;
contractor monthly overheads are included once if any contractor day exists in
the cycle. Building lease and insurance apply once, only in NSW and VIC.
Reduce committed budgets manually only when those costs can actually be avoided.

The Planner tab opens with the local calendar first. Historical workbook imports,
weight mappings and sample scenarios are in the Sample weights & scenarios tab.

## Storage cost centre

Storage is a separate, state-independent tab whose assumptions are saved inside
the private model JSON with the normal administrator access and revision checks.
Commercial figures are not seeded in the public source. It compares current
loading, the minimum repacked physical footprint and an editable retained lease
commitment. Stock is assumed to occupy current containers at the stated pallet
count; repacked containers are rounded up. Unused capacity inside reserved
containers remains available to the storage customer.

The repacking programme processes source containers at the entered daily rate,
using a five-, six- or seven-day workweek. Dates exclude no public holidays or
interruptions. Progress assumes unchanged inventory and progressive consolidation
with suitable staging space. Proposed lease commencement follows completion.
Recovery choices are provider-funded, customer upfront or amortized over the lease;
monthly charges round to cents and the last recovery payment reconciles the total.
Receipts after repacking exclude other operating/finance costs and are not profit.
Storage figures never flow into collection/interstate cost/kg.

Monthly transport financial analysis now contains four weekly summaries and
expandable daily tables, with a weighted full-month total.


## Interstate rate card

Blocktexx → Interstate transfers includes five quoted B-double lanes and three Single lanes, with the legacy Sydney–Brisbane semi retained separately. Base rates, per-lane fuel levy, tolls, other charges and payload are editable. A shared fuel-levy input updates all eight quoted routes. Save interstate persists edits using the existing revision and audit-history protections. The departure calendar determines scheduled monthly costs. The supplier comparison panel is not displayed.

The private `BLOCKTEXX_INTERSTATE_DEFAULTS_JSON` deployment setting contains `base_rates` keyed by the eight `QUOTED_LANES`, `fuel_pct` and `mainfreight_base_total`. Initialisation applies the configured base and fuel rates once, preserves bookings/payload/existing extras and saves an audited revision. Saved `rates_version: 1` edits survive restarts without being reset. Commercial amounts must remain out of the public repository.


## National monthly dashboard

The National Overview tab precedes QLD and is the default Blocktexx view. It aggregates the selected company/contractor/mixed daily cost rows across all states, converts four-week figures to average calendar months, adds booked interstate base/fuel/toll/other charges, resource rental scenarios and the national storage contract once. The breakdown identifies all components and shows state subtotals. Intake uses known calendar collection weights where established, otherwise the state's historical monthly intake, with the basis and missing inputs displayed. Transfers never add intake. The combined rate is total known recurring costs divided by total known intake; incomplete inputs remain explicitly provisional. Purchase and repacking amounts are shown separately as one-off scenarios, not added again to monthly rental costs. These are modelled budgets/entered costs, not an invoice ledger.

### BlockTexx RFI response workspace

The admin BlockTexx page includes an **RFI Response · 11.1–11.8** tab. It derives
58 response items from current state selling rates, Resources, Storage, Local /
Decomm / Production planners, interstate lanes, process notes and saved
clarification answers. Each item accepts a separate response note and status;
notes supplement live figures. Forecast ranges and 150t / 250t / 400t+ scenarios
are saved with the model under `rfi` using the existing revision/conflict checks.
Growth equipment and collection estimates are proportional planning assumptions,
not verified capacity. Proposed national scenario rates are entered explicitly.
Internal operating totals are excluded from response copy/print. Resource and
carrier input tables remain labelled as model inputs, not approved selling prices.

Confidential RFI reference figures are supplied using the private Render variable
`BLOCKTEXX_RFI_REFERENCE_JSON`; do not commit source documents or real source
figures to this public repository. Its JSON schema is `source`, `monthly_kg`,
`locations`, `equipment`, and `states`, with each state containing `kg`,
`locations`, and `equipment`. It is rendered only inside the admin page and is
not part of the public static files. Missing/malformed configuration is reported
on the response page without breaking the staff application.

Checks: `node tests/test_blocktexx_rfi.js` and
`python -m unittest discover -s tests -p test_blocktexx_rfi.py`.

### Private provisional pricing

National Overview presents provisional selling prices with GST shown separately.
The pricing policy is stored independently of operational model imports/exports,
with a revision check and audit history. The admin-only private settings section
is collapsed by default and excluded from printing. All authenticated admins can
open it; this is presentation privacy, not a separate user permission tier.

Initial policy comes from private runtime variable
`BLOCKTEXX_PRIVATE_PRICING_JSON` containing `administration_pct`, `profit_pct`,
`minimum_pct` and `gst_pct`. No business policy values are stored in source.
Saved settings take precedence over the bootstrap configuration. The combined
minimum and GST cannot be changed by the form; the server validates both markup
inputs and rejects stale writes. Apply the configured policy before issuing a
proposal. A missing policy leaves proposed prices unavailable.

Calculation: operating selling price = known recurring operating costs ×
(1 + administration_pct/100 + profit_pct/100). Storage/repacking stay separate.
National freight is allocated by intake kg for state comparisons and counted
once. RFI rate schedules use the same pricing layer. Growth scenarios use at
least the current provisional unit rate; capacity and future costs still need
validation. Private percentages are not included in model JSON/CSV or RFI copy /
print output. Unit resource and lane schedules form the same operating proposal,
not additional charges on top of it.

Checks: `node tests/test_blocktexx_pricing.js` and
`python -m unittest discover -s tests -p test_blocktexx_pricing.py`.

## Bin Management / Transport (BinFlow)

Open `/admin/bin-management` from the new main-navigation tab. This is the live
bin-custody module; the existing Transport Model remains a separate planning tool.

1. Under **Clients, sites & setup**, add warehouses and clients, then each client's
   collection sites. A client may have multiple sites in multiple states.
2. Under **Bins & QR labels**, register batches by warehouse, size and empty tare.
   IDs and QR tokens are permanent per physical bin. Print the same bin's label
   for its front and lid. Default sizes are 240 L, 660 L and 1100 L; add other sizes
   in setup. Physical stock is registered explicitly; planning estimates never create bins.
3. Create an allocation for one client site and same-state warehouse. Select
   collection bins and/or empty replacements by size and quantity. This reserves
   exact IDs without yet changing physical locations. Submit it for approval;
   an administrator reviews the client, date and manifest in **Allocation approvals**
   before it becomes available for truck assignment. A delivery-only job makes
   the initial client allocation; a collection-only job is also supported.
4. In **Driver day**, add each truck and assign approved jobs. Drivers choose their
   state and day, then accept the schedule before their prestart and loading. **Daily schedule**
   sets the driver, stop order and optional local arrival times before loading.
   The guided phone screen requires today's signed vehicle prestart, shows the
   full day's empty load by client and size, and scans every empty onto the truck.
   Only then can the driver start the first stop. At each ordered stop, scan
   empties off, full bins on, then record recipient signature or a reason for
   driver-only handover. The next client opens automatically. The server rejects
   skipped steps, wrong-client bins, another driver's run and future-day scans.
   Defects or unfitness hold the truck until an administrator records a resolution
   and a fresh inspection passes. These signed records also appear in Prestart.
5. After all client handovers, scan full bins back into their assigned warehouses.
   The driver can finish the day once every return is scanned and confirmed.
   **Daily PODs → Pending weigh-ins** lists unweighed warehouse returns across dates, grouped by state.
   Warehouse staff record gross and actual tare, then sign the POD when the run is ready.
   Weekly POD completion tracks bins weighed and collection PODs signed against the Sunday close. Approved client
   logins at `/binflow/client/login` can view/download only their final PODs.
6. Weighed contents stay in warehouse stock until the operator records their
   processing/release reference on the bin. The empty bin can then rotate again.

Each movement records operator, timestamp, location and docket. Reservations use a
unique partial index and stock transitions run in SQLite transactions. Repeated
job creation, individual movement scans and identical weighing submissions are handled
without repeating stock movements. A bin cannot be booked twice, collected from a
different client, or allocated outside its state pool. Cancelling an unexecuted
job releases its reservations. Unused loaded empties can be scanned back to their
warehouse before changing trucks or cancelling. Jobs with completed client
movements must finish their docket; cancellation cannot strand bins on a truck.
Existing dockets already in transit retain their original receipt workflow and
historical PODs. New jobs require individual scans; old scheduled jobs can be
assigned a truck to adopt the scan workflow. Startup migrations add custody and
scan fields without rewriting existing stock or historical movements.

Camera decoding uses the vendored jsQR 1.4.0 distribution (Apache-2.0; license in
`static/vendor/jsQR-LICENSE.txt`). Images stay in the browser; only the decoded
bin identity is posted with CSRF protection. A connection is required to save
scans. An uncertain response can safely be retried for the same movement; the
server never marks an offline scan as saved.

Administrators have full access. Under module setup, explicitly grant transport
access to active employees; operational routes, private bin records, evidence, PDFs
and exports enforce it on the server. The public QR menu only shows bin ID, size and the actions described below. Employees cannot change setup/access or
register new stock. Staff authentication and payroll permissions otherwise stay
unchanged. QR scans retain their target through the normal login flow. Client logins use separate accounts and an explicit client allowlist; they have no
staff, inventory or payroll access. Finer employee-area permissions can be added later.

Data uses additive `bf_*` tables in the existing persistent application database.
Only the bin-size lookup is seeded. Setup does not clear existing wages or
transport-model data. QR images are generated locally (`qrcode`); POD PDFs are
created locally (`reportlab`). Run the workflow regression checks with:

```sh
python -m unittest discover -s tests -p 'test_binflow*.py' -v
```

### State collection profiles and calendar

Managers have full access to the BinFlow office menus across all states. Managers and administrators can arrange work directly on the month/week collection calendar.
Drag a **Move day** handle onto another date to swap the complete day, including
its notes; an empty destination simply receives the run. Expand a day to reorder
stops or drag individual stops onto calendar dates. **Move…** date controls support
phones and keyboards. **Undo move** reverses staged moves. **Save changes** applies
the affected weeks together, with stale-edit checks, recorded revisions and the
existing started-job protections. Published weeks update for their assigned driver;
draft weeks still require weekly approval. Cross-week transfers retain the docket,
bin reservations and truck, and use the destination week's publication and driver
assignment. Route estimates are invalidated for edited days. Drivers can view their assigned schedules.

Calendar checks: `python -m unittest discover -s tests -p 'test_binflow_calendar_edit.py'`.
The isolated browser fixture `tests/browser_calendar_fixture.py` and
`tests/test_calendar_browser.cjs` exercise desktop dragging, expanded-day reorder,
cross-week moves, undo, persistence, network retry and mobile date controls.

**Collection calendar** (`/binflow/collection-calendar`) shows dated week/month
views, state tabs, proposed visits, linked allocations and operational job status.
The profile register includes each client location's frequency, weekdays, first
cycle date, same-state warehouse and current bin targets. Administrators can edit
frequency profiles from the calendar, state allocations, setup or bin requirements.
The existing **Daily schedule** also filters by state, including its live updates.

On first deployment, existing `bf_location_sources` identities are profiled from
the current saved Blocktexx model (falling back to their imported snapshot when
absent). Source frequency/revision and a full profile history are retained. Later
restarts preserve user edits. No customer records are committed to source code.
Weekly, fortnightly, 4-week and 8-week intervals remain distinct; multiple fixed
weekdays are supported. Calendar-month recurrence uses the first collection day,
clamped to month-end in shorter months. Ad hoc, paused and unconfirmed frequencies
never become automatic recurring visits. Decommissioning partners are identified
and flagged for review of movement purpose.

Consistent saved route slots supply proposed weekdays and cycle phase. Source
weekdays take precedence over conflicting routes. The numbered four-week planner
has no real start date, so imported profiles use the deployment week's Monday as
a proposed cycle anchor, with any supported route-week offset. All imported
profiles require confirmation; missing/mismatched days stay in **Dates to set**.
Edit the first cycle date before relying on a recurring calendar for dispatch.
Calendar entries create no bins, reservations, jobs or client promises. Clicking
**Allocate bins** preselects the site, date and warehouse in the existing approval
workflow. A collection allocation on that date replaces the proposed card; a
delivery-only docket does not satisfy a collection. Disapproval/cancellation makes
the proposed visit available again. Editing a frequency never rewrites a saved job.
Profile writes require administrator access, CSRF and the latest profile version.

### Allocation approvals

**New allocation** creates a pending proposal with an exact bin manifest. Its
reservations prevent double booking while the administrator reviews it at
`/binflow/allocation-approvals`. Pending allocations appear in that queue and
pickup records, but not driver runs, loading lists, the daily calendar or PODs.
Truck assignment, all scans, handover and weighing enforce approval on the server.

Only an administrator can **Approve allocation** or **Disapprove allocation**.
Approval checks that the reserved bins are still at the expected source and any
proposed driver still has transport access. Disapproval requires a reason and
releases all reservations; a linked public collection request returns to the office
queue. A revised allocation is submitted as a new record. Review decisions are
immutable, retain reviewer/time/notes, and duplicate or concurrent submissions
cannot create contradictory outcomes. Transport staff can submit allocations and
view decisions, but cannot approve them.

Existing dockets are migrated as approved so live runs and historical PODs continue
unchanged. The migration does not invent review records for old dockets. The state
allocation screen still manages site targets and rotation planning separately from
these approvals of actual physical bin movements.

### Private Blocktexx client register import

An explicitly enabled, one-time import copies the current saved `blocktexx_model` collection sites and decommissioning partners into BinFlow. The deployment setting `BINFLOW_IMPORT_BLOCKTEXX=blocktexx-clients-2026-10-19-v1` enables it; `BINFLOW_BLOCKTEXX_GROUPS_JSON` supplies the reviewed private client account groups. No customer data or account-group configuration is committed to source. Exact existing client/location identities are reused, and user-entered contacts, warehouses, bins, jobs and PODs are preserved. Different departments at one street address remain distinct sites.

The transaction records its source revision and summary in `bf_import_runs`, with immutable per-site source snapshots in `bf_location_sources`. Frequencies, equipment requirements, original notes and historical pickup samples are visible on location Edit and the pickup planner. These are planning references: importing does not create physical bins, allocations, jobs or operational weigh-ins. Missing source addresses are flagged for confirmation. Restarting the service does not repeat the import or overwrite later edits.

Checks: `python -m unittest discover -s tests -p 'test_binflow*.py' -v`.

BinFlow pages use the full available viewport width with aligned navigation and responsive client/physical-bin registers. Administrators can use **Edit location** in the physical register or bin detail page to correct a bin's warehouse/client location within its state. The permanent code and QR token are unchanged, and each change records its previous/new location, status, time, administrator and optional notes. Empty client returns require explicit confirmation. Active/reserved movements and pending weigh-ins must be resolved through their dockets; full client bins return through the pickup/weighing workflow, and weighed stock remains full until processing is recorded. Stale edit forms cannot overwrite newer movements.

### Daily schedules, targets and client POD access

`/binflow/calendar` displays a seven-day date strip and truck schedules: blue for
in-progress work, green after client handover, orange once received at the
warehouse. POD closure has its own label. The open screen refreshes every 20
seconds. `/binflow/driver/<truck>/day?date=YYYY-MM-DD` is the guided run;
`/binflow/driver/<truck>/load-list` is its printable loading list. There is one
ordered run per truck per scheduled day. Finish an earlier run before departure
on another day. The driver needs a new prestart on each actual working day.

Client-site requirements are editable in setup. New jobs calculate empties from
the target, current on-site bins, same/earlier-date reservations and selected
collections. The job keeps a snapshot of its loading calculation. Shortfalls are
visible; allocated physical bins, rather than a planning target, form the manifest.
State allocation plans distinguish site targets, editable rotation allowance and
physically registered stock. The default rotation allowance is one spare target
set, not a verified procurement minimum.

With the existing private Blocktexx import flag enabled, a separate one-time
ledger seeds site requirements from saved source equipment. Cages initially map
one-for-one to 1100 L; 660 L capacity converts to 1100 L rounded up per site; 240 L
stays 240 L; 120 L capacity converts to 240 L rounded up. Repeated service-line
counts use the maximum per type and are flagged for review. Pallecons and unknown
quantities need review. Existing manually edited profiles are preserved. No
physical bins, deliveries or purchase quantities are fabricated by this import.

Administrators create, disable and reset client logins under **Client POD access**.
Each login has explicit access to one or more client accounts. Passwords are
hashed, changes revoke sessions, login attempts are throttled and POSTs use CSRF.
The original client is snapshotted on each job; later site changes cannot change
ownership of historical PODs. Direct PDF requests enforce both account scope and
final status. Credentials and invitations are not automatically emailed.

### Wialon token and geofences

Open **Clients, sites & setup → GPS & Wialon token** (`/binflow/settings/gps`).
Select the Wialon Hosting region, paste a 72-character token with read access to
unit positions, then **Test connection & save token**. Match each truck to a unit
and configure circular arrival areas for client sites and warehouses. These
areas are stored in BinFlow; this integration does not edit Wialon geozones.

The token is encrypted with Fernet using a domain-separated key derived from the
application SECRET_KEY. Keep that existing secret stable and backed up; rotating
it requires entering the Wialon token again. Tokens/session IDs are never rendered
in pages or logged. Requests use a fixed HTTPS host allowlist, no redirects,
bounded response sizes and timeouts. Replacing a token clears truck mappings so
units must be explicitly re-linked. Wialon sessions are logged out after queries.

The open calendar polls cached positions at most every 30 seconds across web
workers. It records observed geofence transitions, marks positions older than
five minutes stale, and respects missing/private coordinates. This is an
open-screen position monitor, not an unattended geofence-history service. GPS
never moves stock or completes a job: scans, handovers and weighing do that.
The ChatGPT Wialon app connection is separate from the server token entered here.

Checks: `python -m unittest discover -s tests -p 'test_binflow*.py'` and the
existing `test_prestart.py` suite. New coverage exercises a complete four-stop day,
prestart holds/expiry, sequence/driver gates, concurrent scans, immutable weights,
client PDF isolation/session revocation and mocked Wialon protocol/privacy cases.

### Public QR collection requests

Existing permanent `/binflow/qr/<token>` labels show **New collection** publicly.
**Allocate to truck**, **Driver delivery** and **Driver pickup** appear only for
signed-in staff with BINFLOW access. A generic staff sign-in link returns to this
bin after authentication. There are no public driver movement, cancel-collection
or add-bin options. New collection accepts the requester's name,
phone or email, optional preferred date and notes without a login. It records a
request for office confirmation; it does not move stock or automatically book a
run. Requests require CSRF, have a rate limit, and duplicate submissions cannot
create multiple open requests for the same bin.

Staff use **Collection requests** (`/binflow/collection-requests`) to schedule the
requested bin on a docket. Names, contact details, site identity and request notes
are private. A pickup closes the request; cancelling an unexecuted staff booking
returns its request to the office queue. Administrators can resolve an unbooked
request with a recorded reason, without recording a bin movement.

Truck loading, driver pickup and delivery require an authorised staff login. Each confirmation
uses the existing scheduled truck, daily prestart, stop order and custody checks.
The route's scanned token identifies the bin. The server records the time and
staff identity when the movement succeeds, displaying seconds in Australia/Brisbane
time. Repeated scans keep the original timestamp. Handover, warehouse receipt and
weighing remain required for POD completion. Public QR access does not expose
inventory history, GPS, customer contacts or PODs.

### Standard empty-bin weights

The approved defaults are 240 L = 13 kg, 660 L = 42 kg and 1100 L = 42 kg.
A one-time, audited update applies these to existing physical bins and active
unweighed docket lines. Already recorded gross, tare and net weights, completed
PODs, and cancelled docket snapshots remain unchanged. Restarting does not
overwrite later measured tare adjustments. New registrations prefill the size
default and use it server-side when no tare is supplied; measured overrides
remain available.


### Driver schedule acceptance

Open **Driver schedules** (`/binflow/driver`), choose a state, then a day.
Only approved jobs assigned to a truck are available to accept. Each truck card
lists the ordered client stops, receiving/loading warehouse and allocated empty
bins by size. Recurring collection-calendar proposals remain office planning
entries until real bins are allocated, approved and assigned to a truck.

**Accept schedule** claims the truck/day for the signed-in transport user and
records their identity, timestamp and an immutable manifest snapshot. The driver
then passes the daily prestart and scans each allocated empty warehouse → truck.
Future schedules can be accepted ahead of time; their prestart and scans open on
the day. Another driver cannot claim or operate an accepted schedule, and one
driver cannot accept two unfinished trucks for the same date.

An office driver/order/truck change or job cancellation before loading clears
acceptance and records why. The driver must review and accept again. Once loading
has started, unload unused empties before changing the schedule; departed/client
movements must finish their run. Retrying an acceptance creates no duplicate
record or custody change. Existing physical runs underway when this feature is
first deployed continue without fabricated acceptance events. Fresh runs always
require acceptance, including after app restarts. Weighing changes never alter
the accepted client/bin schedule.


### National fleet map and navigation

The main operations tab is **BINFLOW**. The former **TRANSPORT MODEL** tab is
removed from navigation; its saved data and administrator URL `/admin/blocktexx`
remain available.

The National overview includes a Wialon map and accessible vehicle list beneath
the bin totals. Save/test the existing token under **GPS settings** to populate
available positions. Administrators can see unlinked Wialon units in the national
view immediately. Link each BinFlow truck to its GPS unit to assign a state and
make it visible to transport staff. The selected state means the truck's home
state, not a geographical guess from its current coordinates.

`/binflow/gps/map` requires transport access, shares the existing 30-second Wialon
refresh lease, and returns only display fields. It never returns credentials or
Wialon session IDs. Positions older than five minutes, failed refreshes and lost
browser connectivity are labelled stale; units whose access/position was removed
have no displayable coordinates. A failed/expired staff session clears the view.
GPS does not alter bin custody, schedules, PODs or completion.

Leaflet 1.9.4 is vendored under `static/vendor/leaflet`, with its BSD licence and
JS/CSS SHA-256 hashes verified against https://leafletjs.com/download.html.
OpenStreetMap standard tiles are loaded directly by the browser using normal HTTP
caching, visible attribution and an origin-only image referrer. Only the national
dashboard CSP permits that tile host; scripts stay self-hosted. No bulk/offline
tile download is provided. See https://operations.osmfoundation.org/policies/tiles/.
The map/list continues to show the last known data if background tiles fail.

Checks: BinFlow Python suite, `node tests/test_binflow_map.js`, and the document
access/isolation test for the shared response-header change. GPS tests use mocked
Wialon responses and do not connect or modify a production account.


### Individual QR loading and delivery

The signed-in QR menu includes **ALLOCATE TO TRUCK**. This records only the scanned
empty bin moving from its warehouse onto the truck already assigned to its
approved docket. The driver must first accept the schedule and pass the daily
prestart. The action never creates an allocation, skips approval or moves other
bins on the manifest. **DRIVER DELIVERY** similarly records only the scanned bin
leaving the truck for the current client. Both record staff/time, preserve the
original timestamp on a repeated scan, and offer **Scan next bin** to return to
the guided continuous scanner. Public visitors cannot see or execute these actions.
The new-allocation form remains the office planning step; physical scans happen
against the approved schedule.
