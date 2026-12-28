# Instagram Reel Comment Moderator ($0/month)

24/7 automated Instagram Reel comment moderation service built with Python (Flask + SQLite + Gunicorn), Gemini free-tier JSON classification, and Render's free tier.

Supports **English**, **Hindi/Hinglish**, **Telugu/Tenglish**, **Tamil/Tanglish**, and **Malayalam/Manglish** (including mixed-language slang, misspellings, elongated vowels, and emoji-coded insults).

---

## 1. Instagram Account Preparation
1. Open Instagram -> **Settings and privacy** -> **Account type and tools** -> **Switch to professional account** (choose **Creator** or **Business**).
2. Enable Instagram's built-in **Hidden Words** (**Settings** -> **Hidden Words** -> turn on **Hide comments** and **Advanced comment filtering**) as a free first layer of defense.

---

## 2. Meta for Developers App Setup
1. Go to [Meta for Developers](https://developers.facebook.com/) and create a new app (select **Instagram** use case).
2. In **App Settings -> Basic**, copy your **App Secret** (`META_APP_SECRET`).
3. Under **Instagram -> API setup with Instagram login**:
   - Generate a token with permissions:
     - `instagram_business_basic`
     - `instagram_business_manage_comments`
   - Exchange it for a **60-day long-lived token** (`IG_ACCESS_TOKEN`).
4. Subscribe your Instagram account to webhook events by calling:
   ```bash
   curl -X POST "https://graph.instagram.com/v25.0/{ig-user-id}/subscribed_apps" \
     -H "Authorization: Bearer {IG_ACCESS_TOKEN}" \
     -d "subscribed_fields=comments"
   ```
5. In the Meta App Dashboard under **Webhooks**, set:
   - **Callback URL:** `https://<your-render-service>.onrender.com/webhook`
   - **Verify Token:** the exact value you set for `IG_VERIFY_TOKEN`
   - Subscribe to the `comments` field.

---

## 3. Local Testing (`test_classifier.py` & `DRY_RUN=true`)
1. Copy `.env.example` to `.env` and fill in your `GEMINI_API_KEY` (and other vars):
   ```powershell
   Copy-Item .env.example .env
   ```
2. Create a virtual environment and install dependencies:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```
3. Run the classifier & regex test suite:
   ```powershell
   python test_classifier.py
   ```
4. Run the webhook server locally with `DRY_RUN=true` in `.env` so no real Instagram comments are modified:
   ```powershell
   python app.py
   ```

---

## 4. Deploy to Render (Free Tier)
1. Push this repository to GitHub.
2. In [Render](https://render.com/), click **New + -> Blueprint** (or **Web Service**) and connect your GitHub repo. Render will detect `render.yaml` automatically.
3. Add the required secret environment variables in Render:
   - `IG_VERIFY_TOKEN`
   - `META_APP_SECRET`
   - `IG_ACCESS_TOKEN`
   - `GEMINI_API_KEY`
4. Set `DRY_RUN=true` initially to verify logs on Render, then switch to `DRY_RUN=false` when ready for live moderation.
5. Add `IG_ACCESS_TOKEN` as a **GitHub Repository Secret** so `.github/workflows/refresh-ig-token.yml` can refresh your 60-day token every 50 days.

---

## 5. Keep Render Awake 24/7 (`cron-job.org`)
Render's free tier spins down after 15 minutes of inactivity.
1. Create a free account at [cron-job.org](https://cron-job.org/).
2. Create a new cron job pointing to:
   `https://<your-render-service>.onrender.com/health`
3. Set the schedule to **every 14 minutes** (`*/14 * * * *`).

---

## 6. Testing End-to-End
> **Important:** Meta does **not** send `comments` webhooks for comments posted by your own Instagram account.

To test live moderation:
1. Post a Reel on your Business/Creator account.
2. Use a **second Instagram account** to leave a harmless comment and a spam/toxic comment (e.g., `check my bio for free followers`).
3. Watch your Render logs for `[ALLOW]`, `[HIDE]`, `[DELETE]`, or `[DRY_RUN]` entries.
