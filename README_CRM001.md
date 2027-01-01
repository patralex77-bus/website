# CRM-001 – Customer enquiry acknowledgements

Deployment: existing Render web service. Startup `flask --app run.py init-db` uses SQLAlchemy `create_all()` to create only two new tables, `crm_inquiry_confirmations` and `crm_confirmation_templates`. No updates, deletions or email sends to existing enquiries are part of migration. No new environment variables are required; the existing SMTP configuration applies. If SMTP fails, the original enquiry remains committed and the CRM records the failure.

New non-spam Bus Rental and Schulfahrten enquiries receive an email with an immutable PDF copy, generated in memory from the submitted fields and the original brand logo. Contact enquiries receive an email without a PDF. Customers select DE/EN (default DE). The public confirmation displays their reference; no public PDF route exposes personal data. References use the original inquiry's ID and Vienna receipt year (AE-YYYY-ID for bus; AE-K-YYYY-ID for contact). SMTP accepted means sent, not guaranteed inbox delivery.

Authenticated Backoffice: request detail pages show reference, status, timestamps, attempts and a generic error; download PDF and confirm explicit resend. Existing requests are never mailed automatically; their PDF can be downloaded and they can be explicitly sent. Templates for all four combinations are editable under E-Mail Benachrichtigungen. The reference, disclaimer and contact details are appended independently of editable text. No automatic replay on ambiguous SMTP outcome; manual retry after five minutes. Spam (including manually marked records) cannot be sent/downloaded; confirmed spam deletion removes the associated receipt.

PDF supports European Latin, Greek and Cyrillic characters via embedded DejaVu subsets with the accompanying font license. Original text remains in the enquiry database even for other scripts. No credentials in this feature.

Tests: `python -m unittest -v test_crm001 test_sec001 test_ae1_sync`. Tests use local SQLite and mocked SMTP; the MIME attachment is checked directly. No real emails are sent by the test suite.
