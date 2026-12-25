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

On first run the app creates an admin account and demo driver/dispatch accounts. Their starting passwords are in the public code, so the live site (on Render) refuses them: change them first, or see LOOKING_AFTER_IT.md for setting up a brand-new database.

## Roles

- `driver`: enters shift details, submits requests, and receives live status updates. Open requests sit at the top of the driver screen, above the request buttons. Finished ones stay there for 30 minutes, then move to a folded **Earlier requests** list (unanswered ones move after 4 hours). Messages from Dispatch appear at the very top until the driver taps **Got it**. A small chip shows **Dispatch online** when someone is watching their region.
- `dispatch`: sends a driver a message (**Message a driver** on the board, or **Message driver** in a request's ⋯ menu), views incoming requests, saves default dispatcher regions, comments, acknowledges, and completes requests. On a PC, the board's **PC notifications** switch shows pop-ups (with optional sound) for new requests in chosen regions while the board is open in a tab.
- `depot`: approves and manages drivers at their assigned depots, and can message those drivers (**Message a driver** on **Depot people**).
- `dispatch` can also approve or decline driver access requests from the board (they show for the regions on the board).
- `admin`: manages request buttons, people, regions, depots and desks, and reads **Feedback**.
- `dispatch` and `admin` can open the **Audit log**: messages in and out, and who changed or deleted a request.

Everyone else has a **Feedback** link in the top bar. What they send (with their name, truck and depot, device, and the page they were on) appears in **Feedback** for admins, with a red count of how many are waiting to be reviewed.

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

Starting accounts, regions, depots, driver buttons and desks are only created on a brand-new database. After that the app never adds them back, so anything an admin deletes or renames stays that way after a restart.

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

## Updating the app

Changes to the `main` branch on GitHub deploy to Render automatically. Run the tests before pushing. Never put passwords, the Neon connection string or `VAPID_PRIVATE_KEY` in the repository: they belong in Render's Environment Variables only. `.gitignore` keeps local files such as `.venv/`, `.env` and test databases out of Git.

## Guides

- **Drivers and dispatchers:** the install guide is built into the app at `/install` (for example `https://driver-portal.onrender.com/install`). Text that link to new drivers. The login page links to it too.
- **Owner:** [LOOKING_AFTER_IT.md](LOOKING_AFTER_IT.md) covers the free services, settings, and what to do when something goes wrong.

## Admin

Admin has three tabs:

- **Request buttons**: the buttons drivers tap, in the order they see them. Move them with the arrows, switch each one **Showing** / **Hidden**, or **Add button** (it opens straight in the editor).
- **People**: anyone waiting for access (with **Approve** / **Decline**), then everyone else, with a search box and filters. **Add a person** asks for role, name, login and a temporary password (**Make one** suggests one).
- **Regions & depots**: which region each depot belongs to, the regions dispatchers watch, and saved **Desks** (sets of regions).

Above the tabs, **Login screen message** sets a message everyone sees before logging in, with an on/off switch.

Messages for drivers once they're logged in are set by dispatchers: **Driver notices** on the Dispatch board. Each notice can be for whole regions, single depots or every driver, and stays at the top of their screens until it's taken down. It can also send a notification to the drivers on the current shift (day is 5am to 5pm, night is 5pm to 5am, set by `DAY_SHIFT_START` and `NIGHT_SHIFT_START` in `app.py`), to everyone, or to nobody.

### Editing a request button

One page with one **Save** button (Ctrl+S works too):

- Button text, colour, and whether drivers can see it.
- **Questions**, asked one at a time: pick from options, Yes/No, short text, number, or longer note. Each can be optional.
- **Follow-ups**: under any question with options, tap **+ an answer** to add a question that's only asked when that answer is picked. Follow-ups can have their own follow-ups. Deleting a question or option warns you and removes its follow-ups too.
- Mark one text or number question as **the supply number** to fill the board's Supply No column.
- What the driver sees after sending (**Sent**, **Sent → Acknowledged**, or **Sent → Acknowledged → Done**), and the note box heading.
- A **phone preview** you can tap through like a driver.

Questions keep their internal names when renamed, so requests already sent still read properly. **Make a copy** and **Delete for good** are at the bottom; hiding a button is usually better than deleting it.

## Driver access onboarding

Drivers can select **Request access** on the login screen and enter their driver number, name, home depot, and password. The driver number becomes the username. The account remains inactive until approved.

Administrators create users with the **Depot** role and assign their permitted depots in Admin > People. Depot users then use **Depot access** to approve or reject only the pending driver accounts for those depots.

## Keeping the app awake (free)

Render's free plan puts the app to sleep after 15 minutes with no visitors. A free [cron-job.org](https://cron-job.org) job visits `https://driver-portal.onrender.com/health` every 10 minutes to keep it awake. That page answers "ok" and doesn't touch the database, so Neon can still sleep and stay within its free limits. One always-on free service uses about 744 of Render's 750 free hours a month, so don't run a second free service on the same account.
