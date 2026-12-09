# Billing setup (Paystack, KES)

1. Supabase SQL Editor: run `database/billing.sql` (after `schema.sql`). Do this BEFORE deploying the new backend.
2. Paystack dashboard: get the secret key (test key first, live key after activation).
3. Render > Environment: set `PAYSTACK_SECRET_KEY`. Defaults: `RATE_KES_PER_USD=130`, `SITE_URL=https://melodyai-mxql.onrender.com`.
4. Paystack > Settings > API Keys & Webhooks: set the webhook URL to `https://melodyai-mxql.onrender.com/api/paystack/webhook`.
5. Prices, limits and plan rules: top of `backend/app/main.py` (PRICES_USD, LIMITS).

In Paystack Dashboard > Preferences, tick Mobile Money so M-Pesa is enabled. Kenyans pay with an M-Pesa STK push on our own page (Paystack Charge API); card and bank open Paystack Checkout.

How it works: each payment buys 7 or 30 days (M-Pesa cannot auto-debit). Prices are USD x 130, sent to Paystack in KES.
Country detection uses the request IP (cf-ipcountry header, else GEO_URL) and can be overridden by the user.
