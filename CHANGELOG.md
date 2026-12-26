# Change log

## The board can't get stuck any more

- **Fixed "Refresh paused" on work PCs.** Those PCs only let the board check the exact address it was opened with. Yesterday's update changed the address after opening, so every check could be blocked. The board now opens at its full address and never changes it. It still keeps your regions.
- **A check that gets no answer is given up after 15 seconds.** Before, it blocked every later check and pop-up until someone reloaded the page.
- **If checks keep failing, the board reloads itself**, after 30 seconds and then once a minute. It waits while you're typing, choosing filters or selecting requests, and when there's no connection at all.
- **It says so clearly when it isn't updating:** a red bar with the time of the last update, and a pop-up if PC notifications are on. Before, it could still say "Live" when the server had a problem or you'd been logged out.
- Fixed: if the connection dropped part-way through an update, that request could be missed until something else changed.
- Pop-ups now arrive while a note, a message or **Select** is open. The board itself waits while you're selecting, so rows don't move as you tick them.
- The "No connection" page tries again by itself every 20 seconds.

## The board keeps your regions

- Going to Messages, Notices, Admin or anywhere else and then back to **Dispatch** now shows **the regions you had selected**, instead of going back to everything. That lasts until you change them or log out. Status, depot and search still clear, so a forgotten search can't hide requests.
- **Admins can have usual regions too.** Set a **Usual desk** in Admin > People, or tick regions under "Showing" on the board and press **Save as my usual**. Whichever you did last counts. The board starts with them when you log in.
- If you have usual regions, "Showing" has **My usual regions** and **Show everything** buttons in place of Clear.
- Two boards open side by side keep their own regions.
- Tapping a notification for a region your board isn't showing adds that region, so you always see the request.

## Notice notifications go to the shift that's on

- A **Driver notice** now notifies only drivers on **the shift that's on now**, so a 10am notice doesn't wake last night's drivers, and an 8pm one doesn't buzz the day shift at home.
- Day shift is 5am to 5pm and night shift is 5pm to 5am. A driver counts from when they **confirmed their truck and depot**, not when they last used the app, so someone finishing a night shift at 5:30am isn't day shift. Starting up to 2 hours early still counts.
- Dispatchers can choose **Day/Night shift only**, **Everyone** or **Nobody** for each notice. **Show again** asks too. **Change** starts on Nobody.
- Everyone the notice is for still sees it when they open the app, whoever was notified.
- Swapping trucks part-way through no longer restarts a driver's 14 hours: they confirm their details again 14 hours after they first started.

## Notices arrive live, with a notification

- Putting up a **Driver notice** now also sends a **notification** to the phones of the drivers it's for, if they've turned notifications on. The page says how many drivers it went to. Untick **Send a notification too** to put one up quietly.
- **Show again** sends one as well. Changing a notice doesn't, unless you tick the box, so fixing a typo won't buzz every phone twice. Taking one down never does.
- An open driver screen now shows a new, changed or taken-down notice **within about 5 seconds** (it was up to 30), without reloading, so nothing a driver is typing is lost. With notifications on, it's straight away. It uses the refresh the driver screen already makes, so there's no extra traffic.
- When any notification arrives (a reply, message or notice), an open driver screen updates immediately.
- The app notes when a phone was last sent a notification once a day at most, to go easy on the database.

## Driver notices, by region or depot

- New **Driver notices** button on the Dispatch board. Dispatchers can put a message at the top of drivers' screens for **a whole region, single depots, or every driver**, so Te Rapa can see "Factory is full" while Kauri sees something else, or nothing.
- Several notices can be up at once. A driver sees the ones for the depot they're running from today (or their home depot if they haven't started), and depot staff see the ones for their depots. Open screens pick up changes within 30 seconds.
- **Take down** removes a notice from drivers' screens. The last 10 taken down are kept under **Taken down**, so a regular one can be put up again with **Show again**.
- The page follows your board's regions, with an **All regions** button. The board's button shows how many are on.
- The **Audit log** now records each notice: who put it up, changed it or took it down, and who it was for.
- **Admin** now only has the **Login screen message**. The old "Once logged in" message and its "Who sees it" setting are gone. If one was on, it carries over as a driver notice. Dispatchers and admins no longer see the blue bar themselves.
- Notices are saved as a new entry in the existing settings table. There are no new tables or columns.

## PC notifications start with your board's regions

- **Turn on** in the bell menu now opens with the regions **on your board** already ticked, including every region on a desk. You can still change them before turning notifications on.
- If notifications are on and you move the board to other regions, the bell menu says so and offers **Notify me about that instead**. They never switch by themselves, so a quick look at another board can't make you miss requests from your own.

## Deleted regions stay deleted, shorter lists, messages for your board

- **Fixed: deleted regions came back** (for example "Lower South/Upper North"). Each time the app restarted or was updated, it re-added anything missing from its built-in starter list. That list is now only used for a brand-new database. The same fix covers deleted or renamed **depots, request buttons and desks**, and regions taken off a desk.
- **Admin > People:** every list (Admins, Dispatchers, Depot staff, and Drivers for each depot) starts **closed**, showing just its name and count. Click to open it. Searching opens the lists with a match, and after saving someone their list is still open.
- **Drivers** page: **On the app now**, **Will get a notification** and **Not reachable** all start closed. The page still updates every 30 seconds, and keeps open any list you've opened.
- **Message a driver** shows only drivers for the regions **on your board**: those based there, or running from a depot there this shift. **Sent in the last 7 days** and the **Audit log** follow your board too.
- An **All regions** button on those pages shows everyone. If your board shows everything, so do they.
- The Admin page asks the database for much less when there are lots of people.
- **Security fix:** web code typed into a name, note or message could run on the Message a driver page and the driver screen. It's now always shown as plain text.

## Audit log

- New **Audit log** page for dispatchers and admins: every message **in** (driver requests) and **out** (replies, and messages from Dispatch or a depot), with the time, who sent it, who it went to and the full wording. On a PC it's in the top bar. On a phone it's in the account menu.
- It also lists **actions**: when a driver tapped **Got it**, and who marked a request Done, put it back, moved it to another region or deleted it.
- The log is kept separately, so **deleting a request or a driver no longer loses what was said**. Nothing in it can be edited or deleted from the app.
- Show **All / Incoming / Outgoing / Actions**, search by name, truck, words or request number, or pick a day.
- Lines are kept for **30 days**, then cleared automatically. An admin can change that (7 to 730 days) at the bottom of the page, and the change is logged too.
- Dispatchers' private notes, notices to users and feedback aren't included. The log starts empty: it doesn't include anything from before this update.
- New `audit_log` table, created automatically. Old lines are cleared along with the next line written, so the log never wakes the database by itself.
- Fixed: on phones, the account button was off the edge of the screen for admins. They now see just the logo, without the word "QuickDispatch".

## Driver screen: buttons first

- The request buttons are now **at the top**, with no scrolling needed. On phones they're two per row.
- The big "Send Dispatch a note" heading is gone. Name, truck and depot sit on one small line with a **Change** link (to Shift details), next to the dispatcher online/offline dot.
- The notifications box **only shows when there's something to do** (e.g. turn them on). Once they're on, it's hidden.
- **Your requests** and **Earlier** moved below the buttons (beside them on a PC).
- **Main menu** moved into the question steps (from the second question on; on the first one, "All options" does the same).

## Cleaner top bar, dark theme, simpler delete

- **Top bar:** just the page links (Dispatch, Admin, Feedback), a **bell** for PC notifications, and an **account menu** (your initial and name) holding your name and role, Send feedback, Change password, Dark theme and Log out.
- **PC notifications** settings moved from the big card on the board into the bell drop-down. The bell's dot is green when they're on, and red when a new request has arrived.
- **Board toolbar** (Active only / Full list / Showing / Select / Message a driver / Drivers on now) is smaller and less bold.
- **Dark theme:** account menu > Dark theme. It's saved on each device, so a PC and a phone can differ.
- **Delete any request**, whatever its status: from the ⋯ menu, or tick several with **Select**. It no longer has to be Done first.
- **Done can go back to Acknowledged:** on a Done request, the **A** button now means "Back to Acknowledged" (no message is sent to the driver). **N** still puts it back to New.

## PC pop-ups: more reliable, and a badge on the tab

- **Choose how long pop-ups stay on screen:** 5, 10 (the default), 30 seconds, 1 minute, or until clicked. The setting is in the PC notifications drop-down (the bell) and saved on that computer.
- The tab title now shows **⚠** with the count when a new request arrives, e.g. "(2) ⚠ New request".
- The troubleshooting log has been removed from the card (its notes now go to the browser console, F12, for whoever is fixing things).
- **Pop-ups now ride inside the board's own refresh.** Some work PCs block every other request from the page, even at the same address, so the separate checks never got through. The regions you chose travel in a small cookie. The log shows "notifications version 6".
- Each check now **gives up after 8 seconds** (one stuck request used to stop every later check, silently), and if the normal route fails it tries a **backup route** that looks exactly like the board's own refresh. The log says when it switches, and shows "notifications version 5" when the board opens.
- The troubleshooting log now says what each check found ("Checks OK: 2 waiting in your regions") and **which new requests it isn't notifying because their region isn't ticked**.
- **Fixed the main cause:** the board's checks went to an address ending `/dispatch/alerts`, which some work web filters block (every check failed with "Failed to fetch"). The board now checks at its own address, `/dispatch`, which those filters already allow.
- Each pop-up now has its own label and **stays on screen until it's clicked**. Before, a repeat (like pressing Test twice) was merged silently into the first, with no banner.
- The sound plays even if the pop-up itself fails.
- The board **keeps refreshing in a background tab** (every 15 seconds, and straight away when a new request arrives or you come back), instead of waiting until you click on it.
- **Troubleshooting log** on the PC notifications card: when it checked, whether it was in the background, each pop-up shown or refused, and any errors. **Copy** puts it on the clipboard to send to your admin.
- The board's tab icon shows a **red count** of new requests, and the tab title says **"(1) New request"**, until you click back into the board. **Test** shows the badge too.
- The board now catches up straight away when you come back to it, and keeps a plain timer going alongside the background one, in case the background one is blocked.
- The PC notifications card shows **Last checked** with the time. If Chrome **paused the board in the background** (it does this to save memory or power, and a paused page can't check for anything), the card says when, and how to stop it: add the site under **Always keep these sites active** in `chrome://settings/performance`.

## Notices to users

- **Admin > Notices to users** has two separate messages, each with its own **Show it** switch: one on the **login screen** (everyone sees it) and one **once logged in** (a blue bar at the top of every page). Handy for things like "We're testing: the app only works when Nick is dispatching."
- The logged-in message can go to everyone or drivers only, and to chosen **regions** only. Drivers get it when they're running from a depot in that region today, depot staff when they look after one there. Dispatch and admins always see it.
- The bar stays on every page while it's switched on (it can't be closed). Switching a message off keeps the text for next time.
- Pages that are already open pick up a new, changed or switched-off message within 30 seconds, without a reload.
- New `app_settings` table, created automatically.

## Admin made simpler

- Admin is now three tabs: **Request buttons**, **People** and **Regions & depots**, instead of one long page of folding sections. The page remembers the last tab you used.
- **Request buttons** lists the buttons in the order drivers see them, with a summary of each (how many questions and follow-ups, whether it asks for a supply number, what the driver sees after sending). Move with ↑ ↓ (no more sort numbers), and a **Showing / Hidden** switch on each.
- New **button editor**: everything on one page with one **Save**. Questions show as a tree, with follow-ups indented under the answer that triggers them, and follow-ups can have their own follow-ups. Options are edited one per box instead of a text area, and renaming an option keeps its follow-ups attached. A tap-through **phone preview** shows exactly what drivers get. Warns before leaving with unsaved changes.
- Mistakes are caught before saving (blank questions, options with no text or listed twice, two buttons with the same name), and nothing is half-saved.
- Fixed: on the driver screen, a follow-up of a follow-up could still be asked after the driver went back and changed an earlier answer.
- **People**: access requests at the top with **Approve** / **Decline**; search plus filters (Drivers, Dispatch, Depot, Admins, Switched off); only the fields that matter for the person's role are shown. "Make inactive" is now **Switch off**, with a reminder that it's better than deleting.
- **Regions & depots**: depots, regions and desks side by side, with plain explanations of what each one does.

## Tidier driver list, Drivers page, and access requests on the board

- **Message a driver** has a proper driver list instead of a cramped dropdown. Drivers are grouped as **On the app now**, **Will get a notification** and **Not reachable in the app**, with a search box and **On now** / **Reachable** filters. Each row shows the name, the depot, and the truck they're in when they're on the app. Driver numbers are no longer shown, but you can still search by them.
- Picking a driver who can't be reached in the app shows a warning: they won't see it until they open the app, so phone them if it matters now.
- New **Drivers** page (**Who's on now**, and **Drivers on now: N** on the board's toolbar): who's on the app right now with their truck and the depot they're running from, who will get a notification, and everyone else. Depot users see only their own depots' drivers.
- **Driver access requests show on the dispatch board** for the regions being watched, with **Approve** and **Decline** buttons. PC notifications and on-duty phones also get an "Access request" alert.

## Open boards let the database sleep

- Reads are remembered in the app's memory and wiped whenever anything is written, so an open dispatch board or driver screen that checks in with nothing new makes **no database calls**. Neon can go to sleep overnight even with boards left open, keeping within its free hours and 5 GB data allowance.
- "Who's online" is now kept in memory instead of the database (the `dispatch_presence` table and `users.last_seen_at` column are no longer used).
- Driver lists drop items older than 24 hours when building the page, instead of writing to the database on every check.
- The database connection pool no longer keeps an idle connection open.
- Turn it off with `DB_READ_CACHE=0` if the app is ever run as more than one copy.

## Who's online, and less data

- Drivers see a small **Dispatch online** chip under their name when a dispatcher has the board open showing their region (or all regions), has PC notifications on for it, or is on duty on a phone for it. Otherwise it says **No dispatcher online - phone if urgent**. It updates every few seconds.
- On the dispatch board, each driver's name has a dot: **green** = app open now, **blue** = app closed but gets notifications, **grey** = can't be reached in the app (phone them). Hover for the meaning. The **Message a driver** list shows the same.
- Check-ins are written to the database at most every 30-60 seconds per person. New `dispatch_presence` table and `users.last_seen_at` column, created automatically.
- The dispatch board now checks every 3 seconds instead of every second, and gets "no change" (a few bytes) instead of the whole page when nothing has changed.

## Depot users can message drivers

- Depot users can message the drivers based at their own depots: **Message a driver** at the top of **Depot people**, or **Message** on a driver's record. The driver list and the "sent" list only show their own depots' drivers.
- The driver sees **Message from your depot** (or **Message from Dispatch** when Dispatch sent it). Drivers still can't reply in the app.

## Drivers can see past messages

- Messages from Dispatch no longer vanish after **Got it**. They move to the driver's folded **Earlier** section (renamed from "Earlier requests") under **Messages from Dispatch**, with when it was sent and when they tapped Got it. They clear after 24 hours, like requests.

## Tidier dispatch board

- Long driver notes and details are cut to two lines on a PC. Hover over one to see the full text in a pop-up.
- The filter area is now one slim row: Active only / Full list, a **Showing: …** button that says which regions, status, depot or search are in view (click it for the filters and default regions), **Select done**, **Message a driver**, and the live indicator.
- No more "Request #35 acknowledged / completed / deleted" banners after routine actions. Other messages (like "Message sent" or an error) appear briefly in the bottom corner and fade away.
- The board only redraws when something has changed, instead of every second.

## Messages to drivers and a tidier driver screen

- Dispatch can send a driver a free-text message: **Message a driver** on the board (pick any driver), or **Message driver** in a request's ⋯ menu. It sits at the very top of the driver's screen in yellow until they tap **Got it**, and their phone gets a notification if notifications are on. **Messages to drivers** shows the last 7 days, with "Not seen yet" or the time they tapped Got it.
- The driver's open requests now sit at the top, above the request buttons, as short cards: request, status, how long ago, and Dispatch's latest reply. Tap a card to see the full details.
- Finished requests stay at the top for 30 minutes, then move to a folded **Earlier requests** list. Requests Dispatch never answered move there after 4 hours. Notes with no driver receipt count as finished once sent. Everything still clears after 24 hours.
- Stored in a new `driver_messages` table, created automatically on the next start.

## Feedback from drivers and dispatchers

- New **Feedback** link in the top bar for drivers, dispatchers and depot users. They pick what kind it is (Something's broken, Confusing, Idea, Other) and write a short note.
- Admins see it under **Feedback**, with a red count of new items, the sender's name, role, truck and depot, device, and the page they were on. Mark items reviewed or delete them.
- Stored in a new `feedback` table, created automatically on the next start.

## PC notifications that work on work networks

- The PC dispatch board's notifications now come from the open board itself instead of the background helper, which some work networks block. It checks for new requests in the chosen regions every few seconds, even in a background or minimised tab, and shows a normal Windows pop-up. Clicking it brings the board to the front.
- Optional alert sound, a **Test** button, and a count in the tab title (for example "(2) Dispatch") while the board is in the background.
- Same rules as phones: chosen regions plus requests with no region, switching off by itself after `DESK_HOURS`. Requests already waiting when it's turned on don't pop up.
- The board must stay open in a tab. Phones are unchanged and still get notifications with the app closed.

## Tidy-up and handover

- New install guide inside the app at `/install`, linked from the login page, for texting to new drivers.
- New `LOOKING_AFTER_IT.md` owner guide: the free services, secret settings, making changes, and fixes for common problems.
- The live site refuses the starting passwords for `admin`, `demo_driver` and `demo_dispatch`, because they're written in the public code. `ALLOW_DEFAULT_PASSWORDS=1` lifts this briefly when setting up a brand-new database.
- Removed unused leftovers: `config.json` and the old one-off hotfix test notes. Added `.gitignore`. README brought up to date.

## Keep-awake ping

- New `/health` page answers "ok" without touching the database. cron-job.org visits it every 10 minutes so Render's free plan doesn't put the app to sleep (it sleeps after 15 minutes with no visitors, and the first visit after that is slow and can miss notifications).
- The database is left alone on purpose: Neon's free plan sleeps when idle and has a monthly limit on awake time.

## Notification fixes

- Errors when turning on notifications now say which step failed and why, and retry while the server wakes up.
- The app helper (service worker) is now served as `/quickdispatch-app.js`, because ad blockers block files named `sw.js`. The old address still works for devices that installed it earlier.
- Known issue: some work networks block the app helper, so PC notifications can't be turned on there. Phones on mobile data are unaffected.

## Push notifications

- Drivers can turn on notifications and get one when dispatch replies (acknowledge, complete, or a reply comment). Internal dispatcher notes stay silent.
- Dispatchers on a phone confirm the regions they're covering on a new "Start dispatching" screen, which remembers last time's choice. They're notified about new requests (and requests moved into) those regions until they tap Off duty or the time runs out (`DESK_HOURS`, default 14).
- Dispatch board on a PC has a "PC notifications" on/off switch with its own region choice, which also switches itself off after `DESK_HOURS`.
- If several dispatchers cover a region, all of them are notified. If nobody is on duty, nobody is notified; requests still appear on the board.
- Logging out stops notifications on that device. Phones and browsers that are reset are removed automatically.
- Needs `VAPID_PUBLIC_KEY` and `VAPID_PRIVATE_KEY` environment variables. Without them the app works as before, with no notifications.

## Phone app (installable web app)

- QuickDispatch can be installed to the home screen on iPhone and Android and opens full screen with its own icon.
- Added an install tip: an Install button on Android, and Share > Add to Home Screen instructions on iPhone.
- Added a "No connection" screen when there is no signal. Pages and requests are never served from an old copy.
- Logins now last 30 days (`LOGIN_DAYS`), so the app doesn't ask for a password every time it is opened. Drivers confirm truck and depot again after 14 hours (`SHIFT_HOURS`).
- If a shift or login expires while the driver page is open, pressing a button now goes to the right screen instead of showing "Could not send".
- Dispatch board on phones: one card per request, large New / Acknowledge / Done buttons, filters folded away, and a "..." button for note, move and delete (also on PC).
- Admin lists fit phone screens; the top menu no longer stays pinned on phones.

## Permanent data with Postgres

- Added Postgres support. Set `DATABASE_URL` to store data permanently; without it the app uses SQLite as before.
- A new, empty Postgres database is filled from the committed starter database on first start.
- Demo accounts are no longer re-created on every restart, and default driver buttons and desk profiles no longer overwrite admin edits on restart.
- Tests can run against Postgres via `TEST_DATABASE_URL`, and cover restart behaviour.
- The server log now says at startup which database is in use, warns when Render is using temporary storage or `DATABASE_URL` is misspelled, and explains a badly pasted `DATABASE_URL`.

## QuickDispatch rename

- Renamed the app to QuickDispatch and replaced the company logo with a neutral icon.
- Removed default login passwords from the README.
- Updated the driver lifecycle smoke test for the required password change on first login.

## Refined driver and admin flow editor

### Driver experience

- Replaced the multi-field form with a guided, one-question-at-a-time flow.
- Added large mobile answer buttons and automatic advance for choice questions.
- Added back navigation, progress, review, sending, success, and retry states.
- Added duplicate-submit protection while a request is sending.
- Retained the existing recent-request list and live refresh.
- Added support for Yes/No, short text, number, longer note, and choice questions.

### Admin flow editor

- Hid editable technical field keys; question IDs now remain stable when labels change.
- Added creation and editing of conditional nested questions.
- Added question ordering controls.
- Added option duplication.
- Added expanded question types and a compact driver-flow preview.
- Preserved compatibility with existing JSON schemas and saved requests.

### Unchanged by design

- Dispatcher dashboard layout and workflow.
- Existing SQLite data and deployment configuration.
- Existing driver receipt modes.

## Testing

- Python syntax compilation passed.
- Updated smoke test suite passed: 2 tests.

## Driver navigation and depot-managed access

### Driver experience

- Added a persistent Main Menu button on the driver screen.
- Renamed the post-send action to Main Menu.
- Added a visible five-second countdown and automatic return to the main menu.

### Driver access requests

- Added Request access to the login screen.
- Drivers request access using driver number, name, home depot, and password.
- New requests are created inactive and remain pending until approved.
- Added approved, pending, and rejected access states.

### Depot role

- Added a Depot role managed by administrators.
- Administrators assign one or more depots to each Depot user.
- Depot users can only view, approve, or reject pending drivers for assigned depots.
- Administrators can review requests across all depots.

## Depot people management

- Expanded the Depot role from access approval to full driver-account management for assigned depots.
- Depot users can view active, inactive, rejected, and pending drivers in their depots.
- Added depot-scoped editing of driver name, driver number, and home depot.
- Added depot-scoped password resets, activation/deactivation, and deletion.
- Depot users cannot manage drivers outside their assigned depots or manage Admin, Dispatch, or Depot-role accounts.

## Admin page tidy-up

- Replaced fully expanded user forms with compact summary rows and per-user Manage panels.
- Moved password reset, status changes, deletion and depot assignment behind each user's expanded panel.
- Collapsed long depot lists by default and only show them for Depot-role users.
- Converted desk profiles, dashboard queues and depot routing into compact expandable records.
- Moved all create forms behind simple Add controls.
- Added visible record counts and clearer active, inactive and pending status badges.
- Kept all existing routes, permissions and stored data unchanged.

## Self-service password changes

- Added a Change password link for every signed-in role.
- Users must verify their current password before setting a new one.
- Added matching confirmation, minimum-length validation, and prevention of reusing the current password.
- Existing Admin and Depot password-reset controls remain available for account recovery.

## Admin user grouping
- Split the Admin user directory into collapsible Admin, Dispatch, Depot user, and Driver sections.
- Grouped drivers into collapsible home-depot sections, with a separate Unassigned depot group.
- Retained the existing per-user Manage controls inside each grouped section.

## Depot people tidy-up

- Reworked the Depot people page into collapsible depot groups.
- Driver management controls are hidden inside compact per-driver Manage panels.
- Added depot-level pending approval totals and quick links.
- Added an Admin pending-approvals summary showing counts by depot.
- Pending counts also appear beside the relevant driver depot group and depot routing row.

## 2026-07 consolidated bench build
- Added Fonterra branding to login and navigation.
- Added clearer inactive, pending and rejected login messages plus forgot-password guidance.
- Added forced password change after Admin/Depot temporary password resets.
- Added remembered driver shift defaults.
- Added numeric mobile keyboard and digit-only handling for supply numbers.
- Added driver search for Admin and Depot users.
- Added Admin controls for driver home depot and dispatcher default desk profile.
- Removed the global "Standard Default" desk-profile concept.
- Corrected pending approval summaries to count only inactive pending accounts.
- Preserved page scroll position after form saves and improved dispatch filter wording.

## Hotfix - Driver request submission and status tracking

- Fixed driver requests displaying “Could not send” after the request had already reached Dispatch.
- Driver fetch submissions now receive an explicit JSON success response instead of following a page redirect.
- Restored the success screen and automatic return to the main request menu.
- Added no-cache responses for the driver's live request history/status feed.
- Added response validation so HTML redirects or server errors cannot be mistaken for successful API responses.
- Driver request history now refreshes immediately after sending and continues polling for acknowledgement/completion changes.

## Driver approval hotfix

- Fixed Admin **Make active** leaving a driver in `pending` approval state.
- Activating a driver from Admin now also records the account as approved.
- Records the reviewing Admin and review time when activation grants approval.

## Driver Recent Notes hotfix

- Converted driver-visible request and comment timestamps from UTC to configurable local time.
- Standardised displayed dates as `dd/mm/yyyy HH:mm`.
- Added driver-controlled removal of requests from Recent Notes.
- Automatically hides Recent Notes items after 24 hours.
- Preserves Dispatch records when a driver removes or ages out an item.
