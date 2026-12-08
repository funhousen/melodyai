# Melody AI

AI music platform on free tiers: one Render web service (melodyai) serves the site and API, Supabase stores users, data and audio, and a Colab/Kaggle GPU worker runs the models.

## What works
- Accounts, private library, playback, download, delete (needs Supabase keys).
- Instrumental songs from text via MusicGen (needs the GPU worker running; non-commercial weights).

## Not connected yet (the app says so)
Sung vocals, AI covers, voice studio, lyrics, album artwork.

See docs/DEPLOYMENT.md.
