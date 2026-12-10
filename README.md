# QuickDispatch

A small Flask web app for drivers to send non-urgent dispatch requests and for Dispatch/Admin users to manage them.

## Local setup

Install Python 3.12 or newer, then run:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python app.py
```

Open `http://127.0.0.1:5000`.

On first run the app creates an admin account and demo driver/dispatch accounts. Ask the project owner for the starting logins, and change every default password straight away.

## Roles

- `driver`: enters shift details, submits requests, and receives live status updates.
- `dispatch`: views incoming requests, saves default dispatcher regions, comments, acknowledges, and completes requests.
- `admin`: manages users, request buttons, dispatcher groups, and depots.

## Baseline driver request options

- CIPs
- Milk Left Behind
- Already Started Milking
- Still Milking
- I'm Complete - Have Room
- Call Me Back
- Split has been cleared
- Free Text

## Installing on a phone

QuickDispatch is an installable web app. There is no app store download.

- **iPhone:** open the site in Safari, tap the Share button, then **Add to Home Screen**.
- **Android:** open the site in Chrome and tap **Install** on the banner, or use the menu > **Install app**.

It then opens from its home-screen icon like a normal app. Notifications on iPhone need iOS 16.4 or newer and only work in the home-screen app, not in Safari. Logins last 30 days (`LOGIN_DAYS` setting). Drivers confirm their truck and depot again after 14 hours (`SHIFT_HOURS` setting).

## Data

The app can store its data in two places:

- **Postgres (live use):** set the `DATABASE_URL` environment variable to a Postgres connection string, such as one from a free [Neon](https://neon.tech) database. Data then survives restarts and redeploys.
- **SQLite (local development):** when `DATABASE_URL` is not set, the app uses `data/driver_portal.sqlite3`.

`data/driver_portal.sqlite3` is the committed starter database. The first time the app starts against an **empty** Postgres database, it copies in the starter data (depots, regions, driver buttons and accounts). It never does this again once the database has users, so it cannot overwrite real data.

Without `DATABASE_URL`, Render's free plan has no permanent storage: anything the deployed app saves is lost when Render restarts or redeploys it.

Starting accounts are only created on a brand-new database. Default driver buttons are only added if missing, so admin edits to them are kept across restarts.

## Render deployment

Render settings for this app:

- Build command: `pip install -r requirements.txt`
- Start command: `gunicorn app:app`
- Environment variables:
  - `SECRET_KEY`: a long random value.
  - `DATABASE_URL`: the Postgres connection string. Leave it unset to fall back to the temporary SQLite starter database.
  - `VAPID_PUBLIC_KEY` and `VAPID_PRIVATE_KEY`: the key pair for push notifications. Without them, notifications are switched off. Keep the private key secret.
  - Optional: `DESK_HOURS` (how long a dispatcher's regions stay on, default 14), `SHIFT_HOURS` (driver shift length, default 14), `LOGIN_DAYS` (default 30).

After the first deploy with a new `DATABASE_URL`, log in and change the admin and demo passwords. With Postgres, those changes now stick.

## Tests

```powershell
python -m unittest test_smoke
```

To run the same tests against Postgres, point `TEST_DATABASE_URL` at a throwaway database. The tests wipe it.

Do not upload `.venv`, `__pycache__`, `.env`, or extra local database backups.

## Git upload checklist

Upload these files and folders:

- `app.py`
- `requirements.txt`
- `Procfile`
- `render.yaml`
- `README.md`
- `.gitignore`
- `test_smoke.py`
- `data/driver_portal.sqlite3`
- `static/` (icons, offline page and service worker)

Do not upload:

- `.venv/`
- `__pycache__/`
- `.env`
- Any extra `*.sqlite`, `*.sqlite3`, or `*.db` files other than `data/driver_portal.sqlite3`

If using Git from a terminal:

```powershell
git init
git add app.py requirements.txt Procfile render.yaml README.md .gitignore test_smoke.py data/driver_portal.sqlite3
git commit -m "Deploy QuickDispatch"
git branch -M main
git remote add origin https://github.com/YOUR-USERNAME/YOUR-REPO.git
git push -u origin main
```

## Refined driver flow editor

The current version includes a mobile guided driver flow and an improved admin editor for nested questions.

Administrators can now:

- Add choice, Yes/No, short-text, number, and longer-note questions.
- Reorder questions.
- Set a question to appear only when an earlier choice equals a specified answer.
- Rename questions without changing their stable internal key.
- Duplicate an existing driver option before editing it.

Existing request schemas remain compatible. See `CHANGELOG.md` for the implemented changes.

## Driver access onboarding

Drivers can select **Request access** on the login screen and enter their driver number, name, home depot, and password. The driver number becomes the username. The account remains inactive until approved.

Administrators create users with the **Depot** role and assign their permitted depots in Admin > Users. Depot users then use **Depot access** to approve or reject only the pending driver accounts for those depots.

## Keeping the app awake (free)

Render's free plan puts the app to sleep after 15 minutes with no visitors. A free [cron-job.org](https://cron-job.org) job visits `https://driver-portal.onrender.com/health` every 10 minutes to keep it awake. That page answers "ok" and doesn't touch the database, so Neon can still sleep and stay within its free limits. One always-on free service uses about 744 of Render's 750 free hours a month, so don't run a second free service on the same account.
