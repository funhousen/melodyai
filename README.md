# Melody AI

AI music platform on free tiers: one Render web service (melodyai) serves the site and API, Supabase stores users, data and audio, and a Colab/Kaggle GPU worker runs the models.

## What works
- Accounts, private library, playback, download, delete (needs Supabase keys).
- Songs with vocals and instrumentals, 1 to 5 minutes, via ACE-Step 1.5 on a Colab/Kaggle GPU worker (written from its docs, not yet tested end to end).

## Not connected yet (the app says so)
AI covers, voice studio, lyrics page, album artwork.

See docs/DEPLOYMENT.md.
