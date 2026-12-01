# Deploying walmart-plu to Google Cloud Run (Free Tier)

End state: auto-scaling HTTPS service at `https://walmart-plu-<hash>-ue.a.run.app` (or your custom domain) with ~1–2s cold starts and \$0/mo compute inside Google Cloud's Always Free tier.

> **Important region note:** Pick **`us-east1` (South Carolina)** or **`us-central1` (Iowa)**. Do **not** pick `northamerica-northeast1` (Montreal) — Montreal is Tier 2 pricing and is **not** covered by the Always Free quota.

## Option A — Deploy from GitHub in the Cloud Console (No CLI needed)

This sets up automatic redeploys on every push to `main` (just like Render):

1. Open [Google Cloud Run](https://console.cloud.google.com/run) and create/select a project (billing must be enabled, though usage below stays in the Always Free tier).
2. Click **Deploy container → Service** → select **Continuously deploy from a repository (source or function)** → click **Set up with Cloud Build**.
3. Connect GitHub and select **`Abdullah-Mohammed-OTU/PLU-website`**:
   - **Branch:** `^main$`
   - **Build Type:** `Dockerfile`
   - **Source location:** `/Dockerfile`
4. Configure the service settings:
   - **Service name:** `walmart-plu`
   - **Region:** `us-east1` *(Tier 1 — Always Free eligible)*
   - **Authentication:** **Allow unauthenticated invocations**
   - **Billing:** **Request-based** *(CPU allocated only during requests)*
   - **Service scaling:** Min instances `0`, Max instances `2`
5. Expand **Container(s), Volumes, Networking, Security**:
   - **Container port:** `8080`
   - **Memory:** `512 MiB` · **CPU:** `1`
   - **Max concurrent requests per instance:** `80`
   - **Variables & Secrets → Add Variable:**
     - `GEMINI_API_KEY` = your Gemini API key from [Google AI Studio](https://aistudio.google.com/apikey)
     - `SCAN_ACCESS_PIN` *(optional, recommended on a public URL)* = a short PIN to prevent strangers from using your Gemini quota
6. Click **Create**. Cloud Build compiles TypeScript, builds the container, and gives you an HTTPS `*.run.app` URL (camera and mic work automatically on iPhone Safari and Android Chrome).

## Option B — One-command CLI deploy (`gcloud`)

If you install the [Google Cloud CLI](https://cloud.google.com/sdk/docs/install) (`brew install --cask google-cloud-sdk`):

```bash
gcloud auth login
gcloud config set project YOUR_PROJECT_ID

cd /Users/abdullah/Documents/Walmart_Project/walmart_plu
gcloud run deploy walmart-plu \
  --source . \
  --region us-east1 \
  --allow-unauthenticated \
  --memory 512Mi \
  --cpu 1 \
  --concurrency 80 \
  --min-instances 0 \
  --max-instances 2 \
  --cpu-throttling \
  --set-env-vars "GEMINI_API_KEY=YOUR_KEY_HERE,SCAN_ACCESS_PIN=YOUR_PIN"
```

## Verify after deploy

Open your service URL and check:
- `GET /healthz` → `{"status": "ok"}`
- `GET /api/scan/status` → `{"enabled": true, "model": "gemini-3.5-flash-lite", ...}`
- Tap **Scan camera** on your phone and point at produce or a PLU sticker.

## Keep it strictly \$0/mo (2 quick safeguards)

1. **Artifact Registry cleanup policy:** Cloud Run stores each built Docker image in Artifact Registry (0.5 GB free). In **Artifact Registry → `cloud-run-source-deploy` → Edit repository → Cleanup policies**, add a **Keep most recent versions** policy (`keepCount = 2`) and a **Delete** policy for images older than `1d` so old builds never accumulate storage charges.
2. **Billing budget alert:** In **Billing → Budgets & alerts**, create a \$5/mo alert so you're notified immediately if traffic or API usage ever spikes.
