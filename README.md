[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)

# USER

This repository contains the source for a commercial application.

Short description: Commercial app — add project details here (purpose, installation, usage).

Installation
------------

Prerequisites: Git and your project's runtime (e.g., Node.js or Python).

Clone and enter the repository:

```
git clone https://github.com/iRish-wINe/USER.git
cd USER
```

Node.js example:

```
npm install
npm run build
npm start
```

Python example:

```
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
python -m your_package
```

Replace the commands above with those specific to your project.

Usage
-----

Examples for running the application:

Node.js:

```
npm start
# or
node dist/index.js
```

Python:

```
python -m your_package
```

Add command-line options, environment variables, or example configuration snippets here to help users run the app.

Configuration
-------------

The application reads configuration from environment variables or a .env file. Example variables:

```
# Example .env
APP_ENV=production
APP_PORT=8080
DATABASE_URL=postgres://user:pass@localhost:5432/dbname
LOG_LEVEL=info
```

Alternatively, use a config.json / config.yaml file and pass its path via CLI or an env var (e.g., CONFIG_PATH=./config.yaml).

Document any required secrets and recommended defaults here (do not commit secrets).

TOZOTS Hive payments
-------------------

Set `HIVE_MODE=live`, `PAYSTACK_SECRET_KEY`, and optionally `PAYSTACK_CALLBACK_URL` in the deployment environment (or `.env`) to enable Hive checkout. Configure Paystack to send signed webhooks to `/paystack/webhook`. Hive checkouts currently collect GHS through the payment channels enabled on the Paystack account; balances are credited only after server-side verification. Payouts require Paystack Transfers to be enabled and funded.

Hosted checkout supports test mode without replacing the live credential: set `PAYSTACK_MODE=test` and `PAYSTACK_TEST_SECRET_KEY` to a Paystack test secret (`sk_test_...`). The existing `PAYSTACK_SECRET_KEY` remains the live secret and is not used in test mode. This server-initialized, server-verified flow cannot use a public `pk_test_...` key by itself; never expose or commit secret keys.

Paystack Dedicated Virtual Accounts are separately gated by `PAYSTACK_DVA_ENABLED=1`. Keep this set to `0` until Paystack has approved the business and use case, and only set it after configuring the live Paystack key. The feature is limited by Paystack's account and country eligibility; a secret key alone does not grant access.

Emergency transfers and locked-Hive unlock use server-verified WebAuthn passkeys (the authenticator may use a device PIN, fingerprint, or face unlock). Set `HIVE_WEBAUTHN_RP_ID` and `HIVE_WEBAUTHN_ORIGIN` to the exact production domain and HTTPS origin before enrolling passkeys; browser-host-derived defaults are for local development only. Passkeys must be enrolled while signed in and with the Hive PIN. Configure backups/recovery before relying on a single device.

`FLUTTERWAVE_SECRET_KEY` does not issue virtual Visa/Mastercard cards. Card issuance remains disabled until an issuer that supports Ghana, approves the business, and provides its issuing API and webhook documentation is selected. Never paste live secret keys into source control, chat, or the browser; restart the app after changing environment settings.

AI listing and media features
-----------------------------

Set `GEMINI_API_KEY` and optionally `GEMINI_MODEL` to enable vendor listing suggestions, image-based category/tag suggestions, and a server-side Gemini moderation check before a new listing is published. Moderation is an automated aid, not a guarantee; vendors remain responsible for accurate listings and admins should review reports.

Set `CLOUDINARY_URL` (or all of `CLOUDINARY_CLOUD_NAME`, `CLOUDINARY_API_KEY`, and `CLOUDINARY_API_SECRET`) to enable signed browser-to-Cloudinary product image and premium video uploads. The API secret is used only by Flask to create upload signatures; only the Cloudinary cloud name and public API key are sent to the browser. Product media is delivered with automatic format/quality selection, responsive sizing, and the optional `CLOUDINARY_WATERMARK=1` display watermark.

Vendor working hours
--------------------

Stores and Fast Food kitchens select their open days and local opening/closing times during registration. Vendors can change the schedule in Settings; it is saved asynchronously and shown on their profile. Store and kitchen directories use two-column cards that open an AJAX-loaded profile sheet with current open/closed status, verification, contact, and weekly hours. The schedule status uses Ghana local time (`Africa/Accra`, UTC year-round); businesses without a saved schedule are shown as having no hours listed rather than assumed open or closed.

Subscriptions, live video, and Sparks
------------------------------------

Vendor plans are Basic, Premium (GH₵35/month or GH₵378/year), and Super (GH₵65/month or GH₵663/year). Delivery plans are Premium (GH₵25/month or GH₵270/year, up to 50 vendor requests per calendar month) and Super (GH₵45/month or GH₵459/year, unlimited requests). New Vendor, Fast Food, and Delivery Service accounts receive 60 days of Super from registration. Annual prices reflect 10% Premium and 15% Super discounts. Hive subscription access is activated only after server-side Paystack verification. Renewal uses user-approved checkout; recurring debits are not enabled.

Set `BIZ_HUB_SUBSCRIPTION_CRON_TOKEN` and schedule a `POST /tasks/subscription-reminders` request with the `X-BizHub-Cron-Token` header every 15 minutes. The job sends subscription reminders, checks Vendor and Fast Food listings 24 hours after registration, and sends an in-app, email, and phone-push warning if fewer than two items are published. Merchants then have seven days to publish two items; otherwise the account is temporarily suspended and automatically reactivated once two available listings exist. Push delivery requires the user's registered push subscription and configured push credentials.

Agora Go Live requires `AGORA_APP_ID` and `AGORA_APP_CERTIFICATE`; the browser obtains short-lived room tokens from Flask. Each room is limited to 20 minutes and supports audience comments. Agora's current free tier advertises 10,000 participant-minutes per month; viewers and the host each consume minutes, and the provider may suspend service after the free allowance. BizHub does not enable paid overage. Configure Cloudinary for Sparks uploads; they expire from the feed after 24 hours. Product image delivery requests automatic quality/format, resizing, and Cloudinary's image-improvement transformation.

License
-------

This project is licensed under the Apache License 2.0. See the LICENSE file for details.


Biz Hub Relationship Layer Update

Files included:
- app.py
- templates/index.html
- templates/settings.html
- templates/login.html
- templates/vendor_profile.html
- templates/favorites.html
- templates/promotions.html
- templates/orders.html

Implemented:
1. Vendor business profile with clickable vendor/company names.
2. Business location on vendor accounts.
3. Customer Favorites with unique customer/vendor pairs.
4. Vendor purchase notifications with unread badge and per-vendor order items.
5. Promotion creation/deactivation and active promo display.
6. Customer navigation: Market | Favorites | Orders | Account.
7. Vendor navigation: Market | Orders (unread badge) | My Store | Account.
8. Existing username/theme/settings behavior retained.
9. Settings product ranges are optional for unrelated settings changes; existing ranges are preserved when none are checked.
10. Database migrations are automatic through init_db() for existing marketplace.db files.

Important:
- Replace the project's app.py and the listed templates with these versions.
- Keep the existing static/ directory and marketplace.db.
- The database tables favorites, vendor_notifications and promotions are created automatically at startup.
- Flask was not installed in the isolated execution environment here, so runtime Flask integration testing could not be performed; app.py was syntax-checked with py_compile.
