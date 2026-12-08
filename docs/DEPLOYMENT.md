# Deploy Melody AI (all free tiers)

## 1. Supabase
1. Create a project at supabase.com.
2. SQL Editor: paste `database/schema.sql`, Run.
3. Project Settings > API: copy the Project URL, `anon` key and `service_role` key.
4. Authentication > URL Configuration: set Site URL to `https://melodyai.onrender.com`.

## 2. GitHub and Render
1. Push this folder to a GitHub repo.
2. Render: New > Blueprint > pick the repo (it reads `render.yaml`). The service is named `melodyai`, so the URL is melodyai.onrender.com if that name is free; otherwise Render appends letters.
3. Set `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `SUPABASE_SERVICE_KEY`. Copy the generated `WORKER_TOKEN`.
4. Open the site, sign up, confirm the email, log in.

## 3. GPU worker
1. Colab: Runtime > Change runtime type > GPU. Add a secret `WORKER_TOKEN`.
2. Open `ai-engine/notebooks/melody_worker.ipynb`, set your GitHub username in the last cell, run all.
3. Create an instrumental song on the site. It appears in My Music Library when done.

## Limits
- Render free sleeps when idle: first load takes about a minute.
- Colab/Kaggle sessions end and GPU quota is limited. Jobs stuck "running" for 15 minutes are requeued.
- Only instrumentals (MusicGen) work today. MusicGen weights are non-commercial.
- Sung vocals, covers, lyrics and artwork are not connected and say so in the app.
- Never put the service_role key or WORKER_TOKEN in frontend code.
