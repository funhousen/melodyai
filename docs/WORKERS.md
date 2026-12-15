# Running workers on Kaggle and Colab

Any number of workers can run at the same time. The server hands each job to exactly one of them.

- Kaggle: open `ai-engine/notebooks/kaggle_worker.ipynb` (secret `WORKER_TOKEN` under Add-ons > Secrets).
- Colab: open `ai-engine/notebooks/colab_worker.ipynb` on GPU (secret `WORKER_TOKEN` under the key icon, notebook access on).
- Whichever has a free GPU, start it. Starting both doubles capacity and uses both quotas.
- The site shows a notice when no worker has checked in for 15 minutes, and Admin > Overview lists each worker ("kaggle", "colab") with when it was last seen.
- A server cannot start Colab or Kaggle by itself: a person has to press run.
