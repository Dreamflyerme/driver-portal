# Looking after QuickDispatch

A plain-English guide for the owner. Everything here is on free plans.

## The four free services

| Service | What it does | Where to look |
| --- | --- | --- |
| **GitHub** | Stores the app's code. Every change to the `main` branch is sent to Render automatically. | github.com/Dreamflyerme/driver-portal |
| **Render** | Runs the app at https://driver-portal.onrender.com. Holds the secret settings. | dashboard.render.com → the service → **Logs**, **Environment**, **Events** |
| **Neon** | The database: users, depots, buttons, requests. Survives restarts. | console.neon.tech → the project → **Tables** |
| **cron-job.org** | Visits `/health` every 10 minutes so Render doesn't put the app to sleep. | cron-job.org → the job → **History** (should be green, 200 OK) |

**Free limits to know**

- Render gives 750 free hours a month. One always-awake app uses about 744, so **don't create a second free Render service** on the same account.
- Neon sleeps when nobody is using the app, which keeps it inside its free allowance. The first request after a quiet spell can take an extra second while it wakes. That's normal.
- **Neon's free plan** includes about 100 compute-hours and 5 GB of data out a month. Reaching either switches the database off until the next month. Neon sleeps after 5 minutes with no database activity, and the app is built so that open dispatch boards and driver screens **don't** count: when nothing has changed, their check-ins are answered from the app's memory without touching the database. The database only wakes when something actually happens (a request, a reply, a login, an admin change). Check **console.neon.tech → Usage** now and then; if compute-hours climb steadily, tell whoever looks after the code.
- **If you edit data directly in Neon's Tables view**, the app may keep showing the old values until something changes in the app or it restarts (Render → **Manual Deploy → Restart service**). Changes made in the app itself show straight away.
- **Keep it to one copy of the app.** The memory trick relies on the live site running a single copy (Render's free plan does). Don't add a second instance or more gunicorn workers without turning it off (`DB_READ_CACHE=0` in Render's Environment).
- **Render's outbound data** counts what the app sends to browsers. Pages are compressed, and the dispatch board only downloads again when something has changed (an unchanged check is a few bytes), so this should stay small. Check **dashboard.render.com → Billing → Usage**. Without a card on file, Render suspends the app for the rest of the month if a free allowance runs out.

## Secret settings (Render → Environment → Environment Variables)

| Name | What it is |
| --- | --- |
| `SECRET_KEY` | Signs logins. Changing it logs everyone out. |
| `DATABASE_URL` | Neon connection string. Without it the app falls back to temporary storage that's wiped on every restart. |
| `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY` | Push notification keys. Changing them means everyone has to turn notifications on again. |

Optional: `DESK_HOURS` (dispatcher on-duty length, default 14), `SHIFT_HOURS` (driver shift, default 14), `LOGIN_DAYS` (default 30), `ALLOW_DEFAULT_PASSWORDS` (see below).

**Never** put these values on GitHub, in a message, or in a screenshot. The GitHub repository is public. If one leaks, make a new one: a new password in Neon (and update `DATABASE_URL`), a new `SECRET_KEY`, or new push keys.

## Making changes

1. Change the code (or ask Claude to).
2. Run the tests: `python -m unittest test_smoke`.
3. Put the change on GitHub's `main` branch. Render deploys it in a few minutes (Render → **Events** shows "Deploy live").

If a deploy breaks something, Render → **Events** → an earlier deploy → **Rollback** puts the previous version back straight away.

## When something goes wrong

| What you see | Likely cause | Fix |
| --- | --- | --- |
| Data disappears after a restart; Render's log says "SQLite ... TEMPORARY" | `DATABASE_URL` missing or misspelled (it must be in capitals, under Environment Variables, not Secret Files) | Re-add it, then redeploy. |
| Log says "password authentication failed" | Wrong Neon password in `DATABASE_URL` | Copy the connection string again from Neon (click the eye icon to show the real password). |
| App is slow to open after a quiet spell | cron-job.org job stopped | Check its History; re-enable the job. |
| Nobody gets notifications | Push keys missing or changed | Check both `VAPID_*` variables are set; search Render's log for "Push failed". |
| One person gets no notifications | Notifications blocked on their phone, or they're off duty / their 14 hours ran out | Allow notifications for the site in the phone's settings; dispatchers tap **Start** again. On iPhone the app must be opened from the home-screen icon. |
| PC pop-ups don't appear | The dispatch board isn't open in a tab, notifications are blocked for the site, or Windows Focus / Do not disturb is on | Keep the board open (minimised is fine); allow notifications via the icon left of the address bar; press **Test** on the board to check. |
| "This account still has its starting password" | The account uses a password that's written in the public code | An admin resets that account's password in Admin. |

## Starting passwords

On a brand-new database the app creates `admin`, `demo_driver` and `demo_dispatch` with starting passwords that are written in the code. Because the code is public, the live site refuses those passwords.

If the database ever has to be started from scratch:

1. In Render, add `ALLOW_DEFAULT_PASSWORDS` = `1` and redeploy.
2. Log in as `admin`, change its password, and deactivate (or change the passwords of) `demo_driver` and `demo_dispatch`.
3. Delete `ALLOW_DEFAULT_PASSWORDS` and redeploy.

## Adding people

- **Drivers** request access themselves (login screen → **Request access**). A depot user or admin approves them.
- **Dispatchers, depot users and admins** are created in **Admin → Users → Add user** with a temporary password; they must change it at first login.
- New drivers can be sent the install guide: https://driver-portal.onrender.com/install

## Audit log

- Dispatchers and admins open it from the top bar on a PC, or the account menu on a phone. It shows messages in and out, and who changed or deleted a request.
- Lines are kept for 30 days. To change that, log in as an admin, scroll to the bottom of the page and click **Change**. A shorter time deletes the older lines for good. A longer time uses more of Neon's free storage.

## Reading feedback

- Drivers and dispatchers tap **Feedback** in the top bar to send a note to the admins.
- Log in as an admin and click **Feedback** (the red number is how many are waiting). Each one shows who sent it, their truck and depot, their device, and the page they were on.
- **Mark reviewed** moves it out of the to-review list (it stays under **All**). **Delete** removes it for good.
