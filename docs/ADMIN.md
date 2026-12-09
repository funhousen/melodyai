# Admin panel

1. Supabase SQL Editor: run `database/admin.sql`.
2. Find your user id: log in to the site, Account Settings shows "User ID". (Or Supabase > Authentication > Users.)
3. Render > Environment: add `ADMIN_USER_IDS` = your id (several ids separated by commas). Redeploy.
4. Reload the site: an **Admin** link appears for admin accounts only.

Admins have unlimited songs and covers without a subscription. Admin rights live in Render settings, not in the database, so nobody can promote themselves.
Use a strong password on admin accounts and sign up the admin account yourself before anyone else could register that email.
