import json
import os
from datetime import datetime, timedelta, timezone
from unittest import mock
import sqlite3
import tempfile
import time
import unittest

import app as portal

# Set TEST_DATABASE_URL to a throwaway Postgres database to run every test
# against Postgres instead of SQLite. WARNING: the tests wipe that database.
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "").strip()


def reset_postgres(url):
    import psycopg

    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")


class PortalTestCase(unittest.TestCase):
    """Starts each test with a fresh, empty database (SQLite or Postgres)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        if TEST_DATABASE_URL:
            reset_postgres(TEST_DATABASE_URL)
        portal.app.config.update(
            TESTING=True,
            DATABASE_PATH=os.path.join(self.tmp.name, "test.sqlite3"),
            DATABASE_URL=TEST_DATABASE_URL,
            IMPORT_STARTER_DATA=False,
            SECRET_KEY="test-secret",
        )
        portal.app.config.pop("_DB_READY_FOR", None)
        portal.init_db()
        self.client = portal.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()


class DriverPortalSmokeTest(PortalTestCase):
    def login(self, username, password):
        return self.client.post(
            "/login",
            data={"username": username, "password": password},
            follow_redirects=True,
        )

    def first_login(self, username, temp_password, new_password="newpass456"):
        """Log in with an admin-assigned temporary password and set a new one."""
        response = self.login(username, temp_password)
        self.assertIn(b"Set a new password", response.data)
        return self.client.post(
            "/account/password",
            data={
                "current_password": temp_password,
                "new_password": new_password,
                "confirm_password": new_password,
            },
            follow_redirects=True,
        )

    def test_admin_seed_and_login(self):
        response = self.login("admin", "admin123")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Admin", response.data)
        self.assertIn(b"Request buttons", response.data)
        self.assertIn(b"Desks", response.data)
        split = portal.query_one(
            "SELECT form_schema FROM request_types WHERE label = 'Split has been cleared'"
        )
        self.assertIsNotNone(split)
        self.assertIn('"receipt_mode": "none"', split["form_schema"])
        cip = portal.query_one("SELECT id FROM request_types WHERE label = 'CIPs'")
        editor = self.client.get(f"/admin/request-types/{cip['id']}/edit")
        self.assertIn(b"Edit request button", editor.data)
        self.assertIn(b"Add CIP Start Of Day", editor.data)

        self.client.post(
            "/admin/groups/create",
            data={"name": "Temp Queue", "sort_order": "999"},
        )
        group = portal.query_one("SELECT id FROM dispatcher_groups WHERE name = 'Temp Queue'")
        self.client.post(f"/admin/groups/{group['id']}/delete")
        self.assertIsNone(portal.query_one("SELECT id FROM dispatcher_groups WHERE name = 'Temp Queue'"))

        self.client.post(
            "/admin/depots/create",
            data={"name": "Temp Depot", "dispatcher_group_id": "1", "sort_order": "999"},
        )
        depot = portal.query_one("SELECT id FROM depots WHERE name = 'Temp Depot'")
        self.client.post(f"/admin/depots/{depot['id']}/delete")
        self.assertIsNone(portal.query_one("SELECT id FROM depots WHERE name = 'Temp Depot'"))

    def test_driver_request_lifecycle(self):
        self.login("admin", "admin123")
        self.client.post(
            "/admin/users/create",
            data={
                "username": "driver1",
                "display_name": "Driver One",
                "password": "pass123",
                "role": "driver",
            },
        )
        self.client.post(
            "/admin/users/create",
            data={
                "username": "dispatch1",
                "display_name": "Dispatch One",
                "password": "pass123",
                "role": "dispatch",
            },
        )
        self.client.get("/logout")

        response = self.first_login("driver1", "pass123")
        self.assertIn(b"Shift details", response.data)
        self.assertRegex(response.data.decode(), r"<option[^>]*>\s*Kauri\s*</option>")
        self.assertNotIn(b"Kauri \xc2\xb7", response.data)

        depot = portal.query_one("SELECT id FROM depots WHERE name = 'Kauri'")
        driver_home = self.client.post(
            "/driver/profile",
            data={
                "driver_name": "Driver One",
                "truck_number": "T42",
                "depot_id": depot["id"],
            },
            follow_redirects=True,
        )
        self.assertIn(b"driver-answer", driver_home.data)
        self.assertIn(b"flow-back", driver_home.data)
        self.assertIn(b"flow-review", driver_home.data)
        self.assertIn(b'id="request-buttons"', driver_home.data)
        req_type = portal.query_one("SELECT id FROM request_types WHERE label = 'CIPs'")
        self.client.post(
            "/driver/request",
            data={
                "request_type_id": req_type["id"],
                "detail_cip_action": "Add CIP Start Of Day",
                "note": "Testing",
            },
            follow_redirects=True,
        )
        request_row = portal.query_one("SELECT id, status, details_json FROM driver_requests")
        self.assertEqual(request_row["status"], "new")
        self.assertIn("Add CIP Start Of Day", request_row["details_json"])
        milk_type = portal.query_one("SELECT id FROM request_types WHERE label = 'Milk Left Behind'")
        self.client.post(
            "/driver/request",
            data={
                "request_type_id": milk_type["id"],
                "detail_supply_number": "SUP-12345",
                "detail_milk_volume": "0-500L",
                "detail_milk_stirred": "Yes",
                "note": "Gate code is 1234",
            },
            follow_redirects=True,
        )
        milk_request = portal.query_one(
            """
            SELECT id, supply_number, details_json, note
            FROM driver_requests
            WHERE request_type_label = 'Milk Left Behind'
            """
        )
        self.assertEqual(milk_request["supply_number"], "SUP-12345")
        self.assertEqual(milk_request["note"], "Gate code is 1234")
        self.client.get("/logout")

        self.first_login("dispatch1", "pass123")
        dispatch_page = self.client.get("/dispatch?regions=all")
        dispatch_html = dispatch_page.data.decode()
        self.assertIn("<th>Supply No</th>", dispatch_html)
        self.assertIn("<strong>SUP-12345</strong>", dispatch_html)
        self.assertIn("<strong>Driver:</strong> Gate code is 1234", dispatch_html)
        self.assertIn("Milk left behind: 0-500L", dispatch_html)
        self.assertNotIn("Supply number: SUP-12345", dispatch_html)
        self.assertNotIn("Message: Milk left behind", dispatch_html)
        group = portal.query_one("SELECT id, name FROM dispatcher_groups WHERE name = 'Te Rapa'")
        self.client.post(
            f"/dispatch/request/{request_row['id']}/note",
            data={"note": "Internal dispatch note"},
            follow_redirects=True,
        )
        internal_note = portal.query_one(
            """
            SELECT body, visible_to_driver
            FROM request_comments
            WHERE request_id = ? AND body = 'Internal dispatch note'
            """,
            (request_row["id"],),
        )
        self.assertEqual(internal_note["visible_to_driver"], 0)
        self.client.post(
            f"/dispatch/request/{request_row['id']}/reassign",
            data={"dispatcher_group_id": group["id"]},
            follow_redirects=True,
        )
        moved = portal.query_one(
            "SELECT dispatcher_group_name FROM driver_requests WHERE id = ?",
            (request_row["id"],),
        )
        self.assertEqual(moved["dispatcher_group_name"], "Te Rapa")
        self.client.post(
            f"/dispatch/request/{request_row['id']}/acknowledge",
            data={"comment": "Received"},
            follow_redirects=True,
        )
        acknowledged = portal.query_one("SELECT status FROM driver_requests WHERE id = ?", (request_row["id"],))
        self.assertEqual(acknowledged["status"], "acknowledged")
        self.client.post(
            f"/dispatch/request/{request_row['id']}/complete",
            data={"comment": "Done"},
            follow_redirects=True,
        )
        completed = portal.query_one("SELECT status FROM driver_requests WHERE id = ?", (request_row["id"],))
        self.assertEqual(completed["status"], "done")
        # Done can go back to Acknowledged (not only to New).
        self.assertIn('title="Back to Acknowledged"', self.client.get("/dispatch?view=full&regions=all").get_data(as_text=True))
        self.client.post(f"/dispatch/request/{request_row['id']}/restore-acknowledged")
        restored = portal.query_one("SELECT status, completed_at FROM driver_requests WHERE id = ?", (request_row["id"],))
        self.assertEqual(restored["status"], "acknowledged")
        self.assertIsNone(restored["completed_at"])
        self.client.post(
            "/dispatch/requests/delete-done",
            data={"request_id": str(request_row["id"])},
            follow_redirects=True,
        )
        deleted = portal.query_one("SELECT id FROM driver_requests WHERE id = ?", (request_row["id"],))
        self.assertIsNone(deleted)


class PhoneAppTest(PortalTestCase):
    """Installable app pieces, staying logged in, and shift expiry."""

    def test_install_files_are_served(self):
        manifest = self.client.get("/manifest.webmanifest")
        self.assertEqual(manifest.status_code, 200)
        self.assertEqual(manifest.mimetype, "application/manifest+json")
        data = manifest.get_json()
        self.assertEqual(data["display"], "standalone")
        for icon in data["icons"]:
            with self.client.get(icon["src"]) as response:
                self.assertEqual(response.status_code, 200, icon["src"])
        for address in ("/quickdispatch-app.js", "/sw.js"):
            with self.client.get(address) as worker:
                self.assertEqual(worker.status_code, 200, address)
                self.assertIn("javascript", worker.headers["Content-Type"])
                self.assertIn(b'addEventListener("push"', worker.data)
        with self.client.get("/offline") as offline:
            self.assertIn(b"No connection", offline.data)
        login_page = self.client.get("/login").data
        self.assertIn(b'rel="manifest"', login_page)
        self.assertIn(b'rel="apple-touch-icon"', login_page)

    def test_login_lasts_and_shift_expires(self):
        login = self.client.post("/login", data={"username": "demo_driver", "password": "driver123"})
        self.assertIn("Expires=", login.headers.get("Set-Cookie", ""))  # survives closing the app
        self.client.post("/driver/profile", data={"driver_name": "D", "truck_number": "T1", "depot_id": "1"})
        self.assertEqual(self.client.get("/driver").status_code, 200)

        with self.client.session_transaction() as sess:
            profile = sess["shift_profile"]
            profile["saved_at"] = "2000-01-01T00:00:00Z"  # a shift from long ago
            sess["shift_profile"] = profile
        response = self.client.get("/driver")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/driver/profile", response.headers["Location"])

    def test_send_after_shift_expiry_redirects_instead_of_failing(self):
        self.client.post("/login", data={"username": "demo_driver", "password": "driver123"})
        req_type = portal.query_one("SELECT id FROM request_types WHERE label = 'Call Me Back'")
        response = self.client.post(
            "/driver/request",
            data={"request_type_id": req_type["id"]},
            headers={"X-Requested-With": "fetch"},
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn("/driver/profile", response.get_json()["redirect"])
        self.assertIsNone(portal.query_one("SELECT id FROM driver_requests"))

    def test_dispatch_board_has_phone_controls(self):
        self.client.post("/login", data={"username": "demo_driver", "password": "driver123"})
        self.client.post("/driver/profile", data={"driver_name": "D", "truck_number": "T1", "depot_id": "1"})
        req_type = portal.query_one("SELECT id FROM request_types WHERE label = 'Call Me Back'")
        self.client.post("/driver/request", data={"request_type_id": req_type["id"]}, headers={"X-Requested-With": "fetch"})
        self.client.get("/logout")
        self.client.post("/login", data={"username": "admin", "password": "admin123"})
        board = self.client.get("/dispatch?view=full&regions=all").data
        self.assertIn(b'class="row-more"', board)
        self.assertIn(b'id="queue-menu-note"', board)
        self.assertIn(b'id="dispatch-filters"', board)


class PushNotificationTest(PortalTestCase):
    """Who gets notified, and when."""

    def setUp(self):
        super().setUp()
        self.sent = []
        portal.app.config.update(
            PUSH_SYNC=True,
            PUSH_SENDER=lambda sub, payload: self.sent.append((sub["endpoint"], payload)),
        )
        self.group = {g["name"]: g["id"] for g in portal.group_options()}
        self.depot = {d["name"]: d["id"] for d in portal.query_all("SELECT id, name FROM depots")}

    def tearDown(self):
        portal.app.config.pop("PUSH_SENDER", None)
        portal.app.config.pop("PUSH_SYNC", None)
        super().tearDown()

    def device(self, client, endpoint, kind="phone"):
        response = client.post(
            "/push/subscribe",
            json={"subscription": {"endpoint": endpoint, "keys": {"p256dh": "p", "auth": "a"}}, "device_kind": kind},
        )
        self.assertEqual(response.status_code, 200)

    def logged_in(self, username, password):
        client = portal.app.test_client()
        client.post("/login", data={"username": username, "password": password})
        return client

    def new_dispatcher(self, username):
        admin = self.logged_in("admin", "admin123")
        admin.post("/admin/users/create", data={"username": username, "display_name": username, "password": "temp123", "role": "dispatch"})
        portal.execute("UPDATE users SET must_change_password = 0 WHERE username = ?", (username,))
        return self.logged_in(username, "temp123")

    def driver_sends(self, depot_name, label="Call Me Back"):
        driver = self.logged_in("demo_driver", "driver123")
        driver.post("/driver/profile", data={"driver_name": "Sam", "truck_number": "T42", "depot_id": self.depot[depot_name]})
        rt = portal.query_one("SELECT id FROM request_types WHERE label = ?", (label,))
        driver.post("/driver/request", data={"request_type_id": rt["id"]}, headers={"X-Requested-With": "fetch"})
        return driver

    def endpoints(self):
        return sorted(e for e, _ in self.sent)

    def test_only_on_duty_dispatchers_for_that_region(self):
        one = self.logged_in("demo_dispatch", "dispatch123")
        self.device(one, "https://push.example/one")
        one.post("/dispatch/start", data={"group_id": [self.group["Clandeboye"]]})
        two = self.new_dispatcher("dsp2")
        self.device(two, "https://push.example/two")
        two.post("/dispatch/start", data={"group_id": [self.group["Clandeboye"], self.group["Darfield"]]})
        other = self.new_dispatcher("dsp3")
        self.device(other, "https://push.example/other")
        other.post("/dispatch/start", data={"group_id": [self.group["Darfield"]]})
        idle = self.new_dispatcher("dsp4")
        self.device(idle, "https://push.example/idle")  # notifications allowed but never started duty

        self.driver_sends("Ashburton")  # Ashburton routes to the Clandeboye queue
        self.assertEqual(self.endpoints(), ["https://push.example/one", "https://push.example/two"])
        self.assertEqual(self.sent[0][1]["title"], "Call Me Back - Truck T42")

    def test_off_duty_and_expired_get_nothing(self):
        one = self.logged_in("demo_dispatch", "dispatch123")
        self.device(one, "https://push.example/one")
        one.post("/dispatch/start", data={"group_id": [self.group["Clandeboye"]]})
        one.post("/dispatch/off-duty")
        self.driver_sends("Clandeboye")
        self.assertEqual(self.sent, [])

        one.post("/dispatch/start", data={"group_id": [self.group["Clandeboye"]]})
        portal.execute("UPDATE push_subscriptions SET duty_started_at = ?", ("2000-01-01T00:00:00Z",))
        self.driver_sends("Clandeboye")
        self.assertEqual(self.sent, [])

    def test_pc_switch_on_and_off(self):
        pc = self.logged_in("demo_dispatch", "dispatch123")
        self.device(pc, "https://push.example/pc", kind="pc")
        pc.post("/push/duty", json={"endpoint": "https://push.example/pc", "group_ids": [self.group["Clandeboye"]]})
        status = pc.post("/push/status", json={"endpoint": "https://push.example/pc"}).get_json()
        self.assertTrue(status["on_duty"])
        self.assertEqual(status["groups"], ["Clandeboye"])
        self.driver_sends("Clandeboye")
        self.assertEqual(self.endpoints(), ["https://push.example/pc"])
        pc.post("/push/duty", json={"endpoint": "https://push.example/pc", "off": True})
        self.driver_sends("Clandeboye")
        self.assertEqual(len(self.sent), 1)

    def test_driver_notified_of_replies_not_internal_notes(self):
        driver = self.driver_sends("Clandeboye")
        self.device(driver, "https://push.example/driver")
        req = portal.query_one("SELECT id FROM driver_requests")
        dispatch = self.logged_in("demo_dispatch", "dispatch123")
        dispatch.post(f"/dispatch/request/{req['id']}/note", data={"note": "internal only"})
        self.assertEqual(self.sent, [])
        dispatch.post(f"/dispatch/request/{req['id']}/acknowledge", data={"comment": "On it"})
        self.assertEqual(self.sent, [("https://push.example/driver", self.sent[0][1])])
        self.assertEqual(self.sent[0][1]["body"], "On it")

    def add_driver(self, name, home):
        user_id = portal.execute(
            "INSERT INTO users (username, display_name, password_hash, role, active, created_at, home_depot_id) VALUES (?, ?, ?, 'driver', 1, ?, ?)",
            (name, name, portal.generate_password_hash("driver-pass"), portal.now_iso(), self.depot[home]),
        )
        client = self.logged_in(name, "driver-pass")
        self.device(client, f"https://push.example/{name}")
        return user_id, client

    def test_notices_go_to_the_drivers_they_are_for(self):
        portal.DRIVER_SEEN.clear()
        self.addCleanup(portal.DRIVER_SEEN.clear)
        self.add_driver("rapa", "Te Rapa")
        self.add_driver("waitoa", "Waitoa")
        self.add_driver("kauri", "Kauri")
        # Based at Kauri, but running from Te Rapa today.
        _, visitor = self.add_driver("visitor", "Kauri")
        visitor.post("/driver/profile", data={"driver_name": "V", "truck_number": "T1", "depot_id": self.depot["Te Rapa"]})
        visitor.get("/driver")
        dispatch = self.logged_in("demo_dispatch", "dispatch123")
        self.device(dispatch, "https://push.example/dispatch")

        def put_up(**form):
            self.sent.clear()
            return dispatch.post("/dispatch/notices?regions=all", data={"text": "Factory is full", **form}, follow_redirects=True).get_data(as_text=True)

        page = put_up(depot=self.depot["Te Rapa"], notify="everyone")
        self.assertEqual(self.endpoints(), ["https://push.example/rapa", "https://push.example/visitor"])
        self.assertIn("Notification sent to 2 drivers.", page)
        self.assertEqual((self.sent[0][1]["title"], self.sent[0][1]["body"], self.sent[0][1]["url"]), ("Notice from Dispatch", "Factory is full", "/driver"))
        put_up(depot=self.depot["Kauri"], notify="everyone")
        self.assertEqual(self.endpoints(), ["https://push.example/kauri"])  # the visitor isn't there today
        put_up(region=self.group["Te Rapa"], notify="everyone")
        self.assertEqual(self.endpoints(), ["https://push.example/" + name for name in ("rapa", "visitor", "waitoa")])
        put_up(everyone="1", notify="everyone")
        self.assertEqual(self.endpoints(), ["https://push.example/" + name for name in ("kauri", "rapa", "visitor", "waitoa")])
        self.assertIn("no drivers there have notifications on.", put_up(depot=self.depot["Darfield"], notify="everyone"))
        self.assertEqual(self.sent, [])
        # Once that shift is over, the visitor counts as Kauri again.
        for seen in portal.DRIVER_SEEN.values():
            seen["at"] -= portal.app.config["SHIFT_HOURS"] * 3600 + 60
        put_up(depot=self.depot["Te Rapa"], notify="everyone")
        self.assertEqual(self.endpoints(), ["https://push.example/rapa"])

    def test_when_a_notice_sends_a_notification(self):
        self.add_driver("rapa", "Te Rapa")
        dispatch = self.logged_in("demo_dispatch", "dispatch123")
        self.assertIn('name="notify" value="shift" checked', dispatch.get("/dispatch/notices").get_data(as_text=True))
        dispatch.post("/dispatch/notices?regions=all", data={"text": "Quiet one", "everyone": "1", "notify": "none"})
        self.assertEqual(self.sent, [])
        notice_id = portal.driver_notices()[0]["id"]
        # Changing one doesn't notify again unless asked.
        self.assertIn('name="notify" value="none" checked', dispatch.get(f"/dispatch/notices?edit={notice_id}").get_data(as_text=True))
        dispatch.post(f"/dispatch/notices/{notice_id}/down")
        self.assertEqual(self.sent, [])
        self.assertIn("Notification sent to 1 driver.", dispatch.post(f"/dispatch/notices/{notice_id}/up", data={"notify": "everyone"}, follow_redirects=True).get_data(as_text=True))
        self.assertEqual(self.endpoints(), ["https://push.example/rapa"])
        dispatch.post(f"/dispatch/notices/{notice_id}/down")
        dispatch.post(f"/dispatch/notices/{notice_id}/up", data={"notify": "none"})
        self.assertEqual(len(self.sent), 1)

    def at(self, clock, day=10):
        """Pretend it's this time in New Zealand."""
        hour, minute = map(int, clock.split(":"))
        now = datetime(2026, 6, day, hour, minute, tzinfo=portal.portal_timezone())
        return mock.patch.object(portal, "local_now", lambda: now)

    def started(self, name, clock, day=10):
        """A driver based at Te Rapa who confirmed their truck and depot at this time."""
        user_id, _ = self.add_driver(name, "Te Rapa")
        with self.at(clock, day):
            began = portal.utc_iso(portal.local_now())
        portal.DRIVER_SEEN[user_id] = {"at": time.time(), "truck": "T1", "depot": "Te Rapa", "started": began}
        return user_id

    def told(self, clock, day=10, **form):
        self.sent.clear()
        dispatch = self.logged_in("demo_dispatch", "dispatch123")
        with self.at(clock, day):
            page = dispatch.post(
                "/dispatch/notices?regions=all", data={"text": "Factory is full", "depot": self.depot["Te Rapa"], "notify": "shift", **form}, follow_redirects=True,
            ).get_data(as_text=True)
        return page, {e.rsplit("/", 1)[1] for e in self.endpoints()}

    def test_only_the_shift_that_is_on_gets_buzzed(self):
        portal.DRIVER_SEEN.clear()
        self.addCleanup(portal.DRIVER_SEEN.clear)
        self.started("lastnight", "17:00", day=9)
        self.started("lastnightlate", "23:00", day=9)
        self.started("early", "03:30")
        self.started("day", "05:10")
        self.started("tonight", "17:05")
        self.add_driver("notstarted", "Te Rapa")
        page, told = self.told("10:00")
        self.assertEqual(told & {"lastnight", "lastnightlate", "notstarted"}, set())
        self.assertLessEqual({"early", "day"}, told)
        self.assertIn("day shift drivers.", page)
        self.assertEqual(self.told("20:00")[1], {"tonight"})  # not the day shift
        self.assertEqual(self.told("02:00", day=11)[1], {"tonight"})  # still the same night
        self.assertEqual(self.told("10:00", day=11)[1], set())
        self.assertIn("no day shift drivers there have notifications on.", self.told("10:00", day=11)[0])
        self.assertEqual(len(self.told("20:00", notify="everyone")[1]), 6)

    def test_what_shift_it_is(self):
        for clock, name, began in [("05:00", "day", 10), ("16:59", "day", 10), ("17:00", "night", 10), ("23:30", "night", 10), ("00:10", "night", 9), ("04:59", "night", 9)]:
            with self.at(clock):
                shift = portal.current_shift()
            self.assertEqual((shift["name"], shift["start"].day, shift["start"].hour), (name, began, 5 if name == "day" else 17), clock)

    def test_after_a_restart_requests_show_who_is_on(self):
        portal.DRIVER_SEEN.clear()
        self.addCleanup(portal.DRIVER_SEEN.clear)
        ids = {name: self.add_driver(name, "Te Rapa")[0] for name in ("day", "night", "quiet")}
        portal.DRIVER_SEEN.clear()  # the app has restarted
        for name, clock, day in [("day", "07:00", 10), ("night", "23:00", 9), ("night", "05:20", 10), ("quiet", "09:00", 8)]:
            with self.at(clock, day):
                when = portal.utc_iso(portal.local_now())
            portal.execute(
                "INSERT INTO driver_requests (driver_user_id, driver_name, truck_number, depot_name, request_type_label, status, created_at) VALUES (?, ?, 'T1', 'Te Rapa', 'CIPs', 'done', ?)",
                (ids[name], name, when),
            )
        # The night driver's last request was after 5am, but they began last night.
        self.assertEqual(self.told("10:00")[1], {"day"})

    def test_swapping_trucks_does_not_start_a_new_shift(self):
        self.addCleanup(portal.DRIVER_SEEN.clear)
        user_id, driver = self.add_driver("swapper", "Te Rapa")
        details = {"driver_name": "S", "truck_number": "T1", "depot_id": self.depot["Te Rapa"]}
        driver.post("/driver/profile", data=details)
        nine_hours_ago = portal.utc_iso(datetime.now(timezone.utc) - timedelta(hours=9))
        with driver.session_transaction() as sess:
            sess["shift_profile"] = {**sess["shift_profile"], "saved_at": nine_hours_ago, "started_at": nine_hours_ago}
        driver.post("/driver/profile", data={**details, "truck_number": "T2"})
        driver.get("/driver")
        self.assertEqual(portal.DRIVER_SEEN[user_id]["truck"], "T2")
        self.assertEqual(portal.DRIVER_SEEN[user_id]["started"], nine_hours_ago)
        with driver.session_transaction() as sess:  # the next day
            sess["shift_profile"] = {**sess["shift_profile"], "started_at": portal.utc_iso(datetime.now(timezone.utc) - timedelta(hours=20))}
        self.assertIn("/driver/profile", driver.get("/driver").headers["Location"])
        driver.post("/driver/profile", data=details)
        driver.get("/driver")
        self.assertGreater(portal.DRIVER_SEEN[user_id]["started"], nine_hours_ago)

    def test_logout_stops_notifications_on_that_device(self):
        driver = self.driver_sends("Clandeboye")
        self.device(driver, "https://push.example/driver")
        driver.get("/logout")
        self.assertIsNone(portal.query_one("SELECT id FROM push_subscriptions"))

    def test_phone_board_shows_confirmed_regions(self):
        one = self.logged_in("demo_dispatch", "dispatch123")
        self.assertIn(b"Start dispatching", one.get("/dispatch/start").data)
        one.post("/dispatch/start", data={"group_id": [self.group["Darfield"]]})
        board = one.get("/dispatch?regions=all").data
        self.assertIn(b"On duty: Darfield", board)

    def test_start_remembers_last_regions_after_off_duty(self):
        one = self.logged_in("demo_dispatch", "dispatch123")
        one.post("/dispatch/start", data={"group_id": [self.group["Darfield"]]})
        one.post("/dispatch/off-duty")
        page = one.get("/dispatch/start").get_data(as_text=True)
        self.assertRegex(page, r'value="%d" checked' % self.group["Darfield"])

    def test_start_needs_a_region(self):
        one = self.logged_in("demo_dispatch", "dispatch123")
        response = one.post("/dispatch/start", data={}, follow_redirects=True)
        self.assertIn(b"Choose at least one region", response.data)



class DefaultPasswordGuardTest(PortalTestCase):
    def tearDown(self):
        portal.app.config.pop("BLOCK_DEFAULT_PASSWORDS", None)
        super().tearDown()

    def test_live_site_refuses_public_starting_passwords(self):
        portal.app.config["BLOCK_DEFAULT_PASSWORDS"] = True
        client = portal.app.test_client()
        for username, password in portal.DEFAULT_PASSWORDS.items():
            page = client.post("/login", data={"username": username, "password": password}, follow_redirects=True).data
            self.assertIn(b"still has its starting password", page, username)
        with client.session_transaction() as sess:
            self.assertNotIn("user_id", sess)

    def test_changed_password_still_works_on_live_site(self):
        portal.execute("UPDATE users SET password_hash = ?, must_change_password = 0 WHERE username = 'demo_dispatch'",
                       (portal.generate_password_hash("a-new-password"),))
        portal.app.config["BLOCK_DEFAULT_PASSWORDS"] = True
        client = portal.app.test_client()
        client.post("/login", data={"username": "demo_dispatch", "password": "a-new-password"})
        with client.session_transaction() as sess:
            self.assertIn("user_id", sess)



class PcPageAlertsTest(PortalTestCase):
    """The open PC board asks /dispatch/alerts for new requests to pop up."""

    def setUp(self):
        super().setUp()
        self.group = {g["name"]: g["id"] for g in portal.group_options()}
        self.depot = {d["name"]: d["id"] for d in portal.query_all("SELECT id, name FROM depots")}

    def send(self, depot_name, label="Call Me Back", note=""):
        driver = portal.app.test_client()
        driver.post("/login", data={"username": "demo_driver", "password": "driver123"})
        driver.post("/driver/profile", data={"driver_name": "Sam", "truck_number": "T42", "depot_id": self.depot[depot_name]})
        rt = portal.query_one("SELECT id FROM request_types WHERE label = ?", (label,))
        driver.post("/driver/request", data={"request_type_id": rt["id"], "note": note}, headers={"X-Requested-With": "fetch"})
        return portal.query_one("SELECT id FROM driver_requests ORDER BY id DESC")["id"]

    def alerts(self, client, *groups):
        response = client.get("/dispatch/alerts", query_string=[("group_id", self.group[g]) for g in groups])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        return response.get_json()["requests"]

    def test_checks_also_work_at_the_board_address(self):
        dispatch = portal.app.test_client()
        dispatch.post("/login", data={"username": "demo_dispatch", "password": "dispatch123"})
        self.send("Clandeboye")
        response = dispatch.get("/dispatch", query_string=[("group_id", self.group["Clandeboye"])], headers={"X-Requested-With": "dispatch-check"})
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertTrue(response.get_json()["requests"])
        self.assertIn("Clandeboye", response.get_json()["regions"])
        backup = dispatch.get("/dispatch", query_string=[("pc_check", "1"), ("group_id", self.group["Clandeboye"])], headers={"X-Requested-With": "dispatch-refresh"})
        self.assertTrue(backup.content_type.startswith("text/html"))
        self.assertTrue(__import__("json").loads(backup.get_data(as_text=True))["requests"])
        page = dispatch.get("/dispatch?regions=all").get_data(as_text=True)
        self.assertIn("qdPcAlertData", page)
        self.assertNotIn("/dispatch/alerts?", page)
        driver = portal.app.test_client()
        driver.post("/login", data={"username": "demo_driver", "password": "driver123"})
        self.assertNotEqual(driver.get("/dispatch", headers={"X-Requested-With": "dispatch-check"}).status_code, 200)

    def test_board_refresh_carries_popup_data_for_cookie_regions(self):
        dispatch = portal.app.test_client()
        dispatch.post("/login", data={"username": "demo_dispatch", "password": "dispatch123"})
        self.send("Clandeboye")
        page = dispatch.get("/dispatch?regions=all").get_data(as_text=True)
        self.assertNotIn('id="pc-alert-data"', page)  # nothing extra until PC pop-ups are on
        dispatch.set_cookie("qd_pc_regions", str(self.group["Clandeboye"]))
        refreshed = dispatch.get("/dispatch", headers={"X-Requested-With": "dispatch-refresh"}).get_data(as_text=True)
        self.assertIn('id="pc-alert-data"', refreshed)
        self.assertIn("Clandeboye", refreshed.split('id="pc-alert-data">', 1)[1].split("</script>", 1)[0])

    def test_any_request_can_be_deleted_and_top_bar_is_tidy(self):
        dispatch = portal.app.test_client()
        dispatch.post("/login", data={"username": "demo_dispatch", "password": "dispatch123"})
        page = dispatch.get("/dispatch?regions=all").get_data(as_text=True)
        self.assertIn('class="menu account-menu"', page)
        self.assertIn('id="theme-toggle"', page)
        self.assertIn('id="bell-menu"', page)
        self.assertNotIn('<span class="chip">Demo Dispatch', page)  # name/role chip is now the account menu
        self.send("Clandeboye")
        self.send("Clandeboye")
        first, second = [row["id"] for row in portal.query_all("SELECT id FROM driver_requests WHERE status = 'new' ORDER BY id DESC LIMIT 2")]
        dispatch.post(f"/dispatch/request/{first}/delete")  # still New: deleted straight away
        self.assertIsNone(portal.query_one("SELECT id FROM driver_requests WHERE id = ?", (first,)))
        dispatch.post("/dispatch/requests/delete-done", data={"request_id": str(second)})
        self.assertIsNone(portal.query_one("SELECT id FROM driver_requests WHERE id = ?", (second,)))

    def test_board_has_tab_badge_and_pause_warning(self):
        dispatch = portal.app.test_client()
        dispatch.post("/login", data={"username": "demo_dispatch", "password": "dispatch123"})
        page = dispatch.get("/dispatch?regions=all").get_data(as_text=True)
        self.assertIn('id="pc-push-warn"', page)
        self.assertIn("Always keep these sites active", page)
        self.assertIn("function setBadge", page)
        self.assertIn("setInterval(check, 4000);", page)  # plain timer runs even if the worker is blocked
        self.assertIn("requireInteraction: true", page)  # pop-ups stay up until clicked
        self.assertIn('id="pc-push-stay"', page)  # how long pop-ups stay
        self.assertNotIn('id="pc-push-log"', page)  # troubleshooting log removed
        # Scripts must not contain raw line breaks inside strings (a past bug broke the whole card).
        self.assertNotIn('join("\n")', page.replace('join("\\n")', ""))

    def test_only_new_requests_in_chosen_regions(self):
        dispatch = portal.app.test_client()
        dispatch.post("/login", data={"username": "demo_dispatch", "password": "dispatch123"})
        mine = self.send("Clandeboye", note="At the gate")
        other = self.send("Darfield")
        alerts = self.alerts(dispatch, "Clandeboye")
        self.assertEqual([a["id"] for a in alerts], [mine])
        self.assertEqual(alerts[0]["title"], "Call Me Back - Truck T42")
        self.assertIn("At the gate", alerts[0]["body"])
        self.assertEqual({a["id"] for a in self.alerts(dispatch, "Clandeboye", "Darfield")}, {mine, other})
        dispatch.post(f"/dispatch/request/{mine}/acknowledge", data={"comment": "On it"})
        self.assertEqual(self.alerts(dispatch, "Clandeboye"), [])

    def test_requests_without_a_region_go_to_everyone(self):
        dispatch = portal.app.test_client()
        dispatch.post("/login", data={"username": "demo_dispatch", "password": "dispatch123"})
        request_id = self.send("Clandeboye")
        portal.execute("UPDATE driver_requests SET dispatcher_group_name = NULL WHERE id = ?", (request_id,))
        self.assertEqual([a["id"] for a in self.alerts(dispatch, "Darfield")], [request_id])

    def test_drivers_cannot_see_alerts(self):
        driver = portal.app.test_client()
        driver.post("/login", data={"username": "demo_driver", "password": "driver123"})
        self.assertEqual(driver.get("/dispatch/alerts").status_code, 403)

    def test_pc_card_shows_without_push_keys(self):
        self.addCleanup(portal.app.config.__setitem__, "VAPID_PUBLIC_KEY", portal.app.config.get("VAPID_PUBLIC_KEY", ""))
        portal.app.config["VAPID_PUBLIC_KEY"] = ""
        dispatch = portal.app.test_client()
        dispatch.post("/login", data={"username": "demo_dispatch", "password": "dispatch123"})
        page = dispatch.get("/dispatch?regions=all").get_data(as_text=True)
        self.assertIn('id="pc-push"', page)
        self.assertIn("qdPcAlertData", page)

class DriverMessagesTest(PortalTestCase):
    """Dispatch can send a driver a message that stays up until they tap Got it."""

    def setUp(self):
        super().setUp()
        self.sent = []
        portal.app.config.update(
            PUSH_SYNC=True,
            PUSH_SENDER=lambda sub, payload: self.sent.append((sub["endpoint"], payload)),
        )
        self.driver_id = portal.query_one("SELECT id FROM users WHERE username = 'demo_driver'")["id"]

    def tearDown(self):
        portal.app.config.pop("PUSH_SENDER", None)
        portal.app.config.pop("PUSH_SYNC", None)
        super().tearDown()

    def client_for(self, username, password):
        client = portal.app.test_client()
        client.post("/login", data={"username": username, "password": password})
        return client

    def ready_driver(self):
        driver = self.client_for("demo_driver", "driver123")
        depot = portal.query_one("SELECT id FROM depots ORDER BY id")["id"]
        driver.post("/driver/profile", data={"driver_name": "Sam", "truck_number": "T42", "depot_id": depot})
        return driver

    def test_message_stays_until_driver_taps_got_it(self):
        driver = self.ready_driver()
        driver.post("/push/subscribe", json={"subscription": {"endpoint": "https://push.example/driver", "keys": {"p256dh": "p", "auth": "a"}}, "device_kind": "phone"})
        dispatch = self.client_for("demo_dispatch", "dispatch123")
        response = dispatch.post("/dispatch/messages", data={"driver_user_id": self.driver_id, "body": "Call the depot please", "return_to": "/dispatch"})
        self.assertTrue(response.headers["Location"].endswith("/dispatch"))
        self.assertEqual(self.sent[-1][0], "https://push.example/driver")
        self.assertEqual(self.sent[-1][1]["title"], "Message from Dispatch")

        page = driver.get("/driver").get_data(as_text=True)
        self.assertIn("Call the depot please", page)
        self.assertIn("Got it", page)
        self.assertIn("Call the depot please", driver.get("/api/driver/requests").get_json()["messages_html"])
        self.assertIn("Not seen yet", dispatch.get("/dispatch/messages").get_data(as_text=True))

        message_id = portal.query_one("SELECT id FROM driver_messages")["id"]
        driver.post(f"/driver/messages/{message_id}/ack", headers={"X-Requested-With": "fetch"})
        data = driver.get("/api/driver/requests").get_json()
        self.assertNotIn("Call the depot please", data["messages_html"])
        self.assertIn("Call the depot please", data["past_messages_html"])
        self.assertEqual(data["past_message_count"], 1)
        page = driver.get("/driver").get_data(as_text=True)
        self.assertNotIn('data-message-id="%d"' % message_id, page)
        self.assertIn("Call the depot please", page[page.index('id="driver-earlier"'):])
        self.assertIn("Got it ", dispatch.get("/dispatch/messages").get_data(as_text=True))
        portal.execute("UPDATE driver_messages SET created_at = '2020-01-01T00:00:00Z'")
        self.assertEqual(driver.get("/api/driver/requests").get_json()["past_message_count"], 0)

    def test_only_the_right_driver_can_clear_a_message(self):
        admin = self.client_for("admin", "admin123")
        admin.post("/admin/users/create", data={"username": "9001", "display_name": "Other Driver", "password": "temp123", "role": "driver"})
        portal.execute("UPDATE users SET must_change_password = 0 WHERE username = '9001'")
        self.client_for("demo_dispatch", "dispatch123").post("/dispatch/messages", data={"driver_user_id": self.driver_id, "body": "Hello"})
        message_id = portal.query_one("SELECT id FROM driver_messages")["id"]
        other = self.client_for("9001", "temp123")
        other.post(f"/driver/messages/{message_id}/ack", headers={"X-Requested-With": "fetch"})
        self.assertIsNone(portal.query_one("SELECT acknowledged_at FROM driver_messages")["acknowledged_at"])

    def test_bad_messages_are_refused(self):
        dispatch = self.client_for("demo_dispatch", "dispatch123")
        dispatch_id = portal.query_one("SELECT id FROM users WHERE username = 'demo_dispatch'")["id"]
        dispatch.post("/dispatch/messages", data={"driver_user_id": self.driver_id, "body": "   "})
        dispatch.post("/dispatch/messages", data={"driver_user_id": dispatch_id, "body": "Not a driver"})
        dispatch.post("/dispatch/messages", data={"driver_user_id": 99999, "body": "Nobody"})
        self.assertIsNone(portal.query_one("SELECT id FROM driver_messages"))
        driver = self.client_for("demo_driver", "driver123")
        self.assertEqual(driver.post("/dispatch/messages", data={"driver_user_id": self.driver_id, "body": "Hi"}).status_code, 403)

    def test_board_offers_message_driver(self):
        driver = self.ready_driver()
        rt = portal.query_one("SELECT id FROM request_types WHERE label = 'Call Me Back'")
        driver.post("/driver/request", data={"request_type_id": rt["id"]}, headers={"X-Requested-With": "fetch"})
        board = self.client_for("demo_dispatch", "dispatch123").get("/dispatch?regions=all").get_data(as_text=True)
        self.assertIn('id="queue-menu-message"', board)
        self.assertIn(f'data-driver-id="{self.driver_id}"', board)
        self.assertIn('href="/dispatch/messages"', board)


class DepotMessagesTest(PortalTestCase):
    """Depot users can message drivers based at their own depots, and only those."""

    def make_user(self, admin, username, role, depot_id=None):
        data = {"username": username, "display_name": username.title(), "password": "temp123", "role": role}
        admin.post("/admin/users/create", data=data)
        user_id = portal.query_one("SELECT id FROM users WHERE username = ?", (username,))["id"]
        portal.execute("UPDATE users SET must_change_password = 0 WHERE id = ?", (user_id,))
        if role == "driver":
            portal.execute("UPDATE users SET home_depot_id = ? WHERE id = ?", (depot_id, user_id))
        return user_id

    def test_depot_user_messages_own_drivers_only(self):
        depots = {d["name"]: d["id"] for d in portal.query_all("SELECT id, name FROM depots")}
        admin = portal.app.test_client()
        admin.post("/login", data={"username": "admin", "password": "admin123"})
        depot_user = self.make_user(admin, "kauri_office", "depot")
        admin.post(f"/admin/users/{depot_user}/depots", data={"depot_id": [depots["Kauri"]]})
        mine = self.make_user(admin, "7001", "driver", depots["Kauri"])
        other = self.make_user(admin, "7002", "driver", depots["Darfield"])

        office = portal.app.test_client()
        office.post("/login", data={"username": "kauri_office", "password": "temp123"})
        people = office.get("/depot-access").get_data(as_text=True)
        self.assertIn('href="/dispatch/messages"', people)
        self.assertIn(f'href="/dispatch/messages?driver={mine}"', people)

        page = office.get("/dispatch/messages").get_data(as_text=True)
        self.assertIn(f'name="driver_user_id" value="{mine}"', page)
        self.assertNotIn(f'name="driver_user_id" value="{other}"', page)
        roster = office.get("/dispatch/drivers").get_data(as_text=True)
        self.assertIn(f"/dispatch/messages?driver={mine}", roster)
        self.assertNotIn(f"/dispatch/messages?driver={other}", roster)
        self.assertIn("Back to depot people", page)

        office.post("/dispatch/messages", data={"driver_user_id": other, "body": "Not yours"})
        self.assertIsNone(portal.query_one("SELECT id FROM driver_messages"))
        office.post("/dispatch/messages", data={"driver_user_id": mine, "body": "Truck service at 3pm"})
        row = portal.query_one("SELECT driver_user_id, sender_name FROM driver_messages")
        self.assertEqual((row["driver_user_id"], row["sender_name"]), (mine, "Kauri_Office"))
        driver = portal.app.test_client()
        driver.post("/login", data={"username": "7001", "password": "temp123"})
        driver.post("/driver/profile", data={"driver_name": "Kim", "truck_number": "T9", "depot_id": depots["Kauri"]})
        self.assertIn("Message from your depot", driver.get("/api/driver/requests").get_json()["messages_html"])

        # Dispatch's message to the other depot's driver isn't listed for this depot user.
        dispatch = portal.app.test_client()
        dispatch.post("/login", data={"username": "demo_dispatch", "password": "dispatch123"})
        dispatch.post("/dispatch/messages", data={"driver_user_id": other, "body": "Darfield only"})
        listing = office.get("/dispatch/messages").get_data(as_text=True)
        self.assertIn("Truck service at 3pm", listing)
        self.assertNotIn("Darfield only", listing)

    def test_depot_user_without_depots_sees_nobody(self):
        admin = portal.app.test_client()
        admin.post("/login", data={"username": "admin", "password": "admin123"})
        self.make_user(admin, "no_depots", "depot")
        office = portal.app.test_client()
        office.post("/login", data={"username": "no_depots", "password": "temp123"})
        page = office.get("/dispatch/messages")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn('name="driver_user_id"', page.get_data(as_text=True))
        self.assertIn("No drivers to show", page.get_data(as_text=True))


class PresenceTest(PortalTestCase):
    """Drivers see if Dispatch is there for their region; Dispatch sees if a driver can be reached."""

    def setUp(self):
        super().setUp()
        portal.DISPATCH_PRESENCE.clear()
        portal.DRIVER_SEEN.clear()
        self.depots = {d["name"]: d["id"] for d in portal.query_all("SELECT id, name FROM depots")}
        self.groups = {g["name"]: g["id"] for g in portal.group_options()}
        self.driver = portal.app.test_client()
        self.driver.post("/login", data={"username": "demo_driver", "password": "driver123"})
        self.driver.post("/driver/profile", data={"driver_name": "Sam", "truck_number": "T42", "depot_id": self.depots["Clandeboye"]})
        self.dispatch = portal.app.test_client()
        self.dispatch.post("/login", data={"username": "demo_dispatch", "password": "dispatch123"})

    def online(self):
        return self.driver.get("/api/driver/requests").get_json()["dispatch_online"]

    def test_driver_sees_dispatch_for_their_region(self):
        self.assertFalse(self.online())
        self.assertIn("No dispatcher online", self.driver.get("/driver").get_data(as_text=True))
        self.dispatch.get(f"/dispatch?group_id={self.groups['Darfield']}")
        self.assertFalse(self.online())
        self.dispatch.get(f"/dispatch?group_id={self.groups['Clandeboye']}&group_id={self.groups['Darfield']}")
        self.assertTrue(self.online())
        self.assertIn("Dispatch online", self.driver.get("/driver").get_data(as_text=True))
        for key, (ids, _) in list(portal.DISPATCH_PRESENCE.items()):
            portal.DISPATCH_PRESENCE[key] = (ids, 0)
        self.assertFalse(self.online())

    def test_pc_notifications_count_as_watching(self):
        self.dispatch.get("/dispatch/alerts", query_string=[("group_id", self.groups["Clandeboye"])])
        self.assertTrue(self.online())

    def test_dispatch_sees_if_driver_can_be_reached(self):
        rt = portal.query_one("SELECT id FROM request_types WHERE label = 'Call Me Back'")
        self.driver.post("/driver/request", data={"request_type_id": rt["id"]}, headers={"X-Requested-With": "fetch"})
        portal.DRIVER_SEEN.clear()
        board = self.dispatch.get("/dispatch?regions=all").get_data(as_text=True)
        self.assertIn('class="reach-dot off"', board)
        self.driver.post("/push/subscribe", json={"subscription": {"endpoint": "https://push.example/d", "keys": {"p256dh": "p", "auth": "a"}}, "device_kind": "phone"})
        self.assertIn('class="reach-dot push"', self.dispatch.get("/dispatch?regions=all").get_data(as_text=True))
        self.driver.get("/api/driver/requests")
        board = self.dispatch.get("/dispatch?regions=all").get_data(as_text=True)
        self.assertIn('class="reach-dot app"', board)
        self.assertIn("App open now", board)
        page = self.dispatch.get("/dispatch/messages").get_data(as_text=True)
        self.assertIn('data-reach="app"', page)
        self.assertIn("Truck T42", page)
        self.assertIn("Drivers on now: 1", self.dispatch.get("/dispatch?regions=all").get_data(as_text=True))
        roster = self.dispatch.get("/dispatch/drivers").get_data(as_text=True)
        on_now = roster.split("On the app now")[1].split("Will get a notification")[0]
        self.assertIn("Demo Driver", on_now)
        self.assertIn("T42", on_now)
        self.assertIn("Clandeboye", on_now)
        portal.DRIVER_SEEN.clear()
        roster = self.dispatch.get("/dispatch/drivers").get_data(as_text=True)
        self.assertNotIn("T42", roster.split("On the app now")[1].split("Will get a notification")[0])


class QuietChecksTest(PortalTestCase):
    """Open boards and driver screens must not touch the database when nothing changes,
    so Neon can go to sleep and the free allowance lasts."""

    def test_quiet_checks_make_no_database_calls(self):
        depot = portal.query_one("SELECT id FROM depots ORDER BY id")["id"]
        driver = portal.app.test_client()
        driver.post("/login", data={"username": "demo_driver", "password": "driver123"})
        driver.post("/driver/profile", data={"driver_name": "Sam", "truck_number": "T42", "depot_id": depot})
        rt = portal.query_one("SELECT id FROM request_types WHERE label = 'Call Me Back'")
        driver.post("/driver/request", data={"request_type_id": rt["id"], "note": "hi"}, headers={"X-Requested-With": "fetch"})
        dispatch = portal.app.test_client()
        dispatch.post("/login", data={"username": "demo_dispatch", "password": "dispatch123"})
        admin = portal.app.test_client()
        admin.post("/login", data={"username": "admin", "password": "admin123"})
        refresh = {"X-Requested-With": "dispatch-refresh"}

        def checks():
            board = dispatch.get("/dispatch", headers=refresh)
            dispatch.get("/dispatch?view=full&group_id=1", headers=refresh)
            dispatch.get("/dispatch/alerts?group_id=1")
            driver.get("/api/driver/requests")
            admin.get("/dispatch", headers=refresh)
            return board

        checks()
        time.sleep(1.1)  # a new second, so anything built from "now" would differ
        before = portal.DB_STATS["connections"]
        board = checks()
        self.assertEqual(portal.DB_STATS["connections"], before, "a quiet check used the database")
        self.assertIn(b"Call Me Back", board.data)

        # A change is seen straight away.
        driver.post("/driver/request", data={"request_type_id": rt["id"], "note": "second one"}, headers={"X-Requested-With": "fetch"})
        self.assertIn(b"second one", dispatch.get("/dispatch", headers=refresh).data)
        req = portal.query_one("SELECT id FROM driver_requests ORDER BY id DESC")
        dispatch.post(f"/dispatch/request/{req['id']}/acknowledge")
        self.assertIn("Acknowledged", driver.get("/api/driver/requests").get_json()["open_html"])


class BoardAccessRequestTest(PortalTestCase):
    """Dispatchers see driver access requests for their regions on the board and can approve them."""

    def test_board_shows_and_approves_access_requests(self):
        depots = {d["name"]: d["id"] for d in portal.query_all("SELECT id, name FROM depots")}
        groups = {g["name"]: g["id"] for g in portal.group_options()}
        anon = portal.app.test_client()
        anon.post("/request-access", data={"driver_number": "88001", "display_name": "Amanda Gill", "depot_id": depots["Clandeboye"], "password": "secret1"})
        anon.post("/request-access", data={"driver_number": "88002", "display_name": "Bob North", "depot_id": depots["Te Rapa"], "password": "secret1"})
        dispatch = portal.app.test_client()
        dispatch.post("/login", data={"username": "demo_dispatch", "password": "dispatch123"})

        board = dispatch.get(f"/dispatch?group_id={groups['Clandeboye']}").get_data(as_text=True)
        self.assertIn("Drivers asking for access", board)
        self.assertIn("Amanda Gill", board)
        self.assertNotIn("Bob North", board)
        self.assertIn("Bob North", dispatch.get("/dispatch?regions=all").get_data(as_text=True))

        alerts = dispatch.get("/dispatch/alerts", query_string=[("group_id", groups["Clandeboye"])]).get_json()["requests"]
        self.assertIn("Access request: Amanda Gill", [a["title"] for a in alerts])
        self.assertNotIn("Access request: Bob North", [a["title"] for a in alerts])

        amanda = portal.query_one("SELECT id FROM users WHERE username = '88001'")["id"]
        back = f"/dispatch?group_id={groups['Clandeboye']}"
        response = dispatch.post(f"/dispatch/access/{amanda}/approve", data={"return_to": back})
        self.assertEqual(response.headers["Location"], back)
        row = portal.query_one("SELECT active, access_status FROM users WHERE id = ?", (amanda,))
        self.assertEqual((row["active"], row["access_status"]), (1, "approved"))
        self.assertNotIn("Amanda Gill", dispatch.get(back).get_data(as_text=True).split('id="dispatch-board"')[1].split("</table>")[0])
        bob = portal.query_one("SELECT id FROM users WHERE username = '88002'")["id"]
        dispatch.post(f"/dispatch/access/{bob}/reject", data={"return_to": back})
        self.assertEqual(portal.query_one("SELECT access_status FROM users WHERE id = ?", (bob,))["access_status"], "rejected")
        driver = portal.app.test_client()
        response = driver.post("/login", data={"username": "88001", "password": "secret1"}, follow_redirects=True)
        self.assertNotIn("must approve", response.get_data(as_text=True))

        depot_user = portal.app.test_client()
        anon.post("/request-access", data={"driver_number": "88003", "display_name": "Cara", "depot_id": depots["Clandeboye"], "password": "secret1"})
        cara = portal.query_one("SELECT id FROM users WHERE username = '88003'")["id"]
        self.assertEqual(depot_user.post(f"/dispatch/access/{cara}/approve").status_code, 302)
        self.assertEqual(portal.query_one("SELECT access_status FROM users WHERE id = ?", (cara,))["access_status"], "pending")


class BoardRefreshDataTest(PortalTestCase):
    def test_unchanged_board_sends_almost_nothing(self):
        dispatch = portal.app.test_client()
        dispatch.post("/login", data={"username": "demo_dispatch", "password": "dispatch123"})
        headers = {"X-Requested-With": "dispatch-refresh"}
        first = dispatch.get("/dispatch", headers=headers)
        etag = first.headers["ETag"]
        again = dispatch.get("/dispatch", headers={**headers, "If-None-Match": etag})
        self.assertEqual(again.status_code, 304)
        self.assertEqual(again.data, b"")
        driver = portal.app.test_client()
        driver.post("/login", data={"username": "demo_driver", "password": "driver123"})
        depot = portal.query_one("SELECT id FROM depots ORDER BY id")["id"]
        driver.post("/driver/profile", data={"driver_name": "Sam", "truck_number": "T42", "depot_id": depot})
        rt = portal.query_one("SELECT id FROM request_types WHERE label = 'Call Me Back'")
        driver.post("/driver/request", data={"request_type_id": rt["id"]}, headers={"X-Requested-With": "fetch"})
        changed = dispatch.get("/dispatch", headers={**headers, "If-None-Match": etag})
        self.assertEqual(changed.status_code, 200)
        self.assertIn(b"Call Me Back", changed.data)
        self.assertEqual(dispatch.get("/dispatch?regions=all").status_code, 200)


class DispatchBoardTidyTest(PortalTestCase):
    """The board stays compact: short toolbar, no routine banners, full text on hover."""

    def test_toolbar_banners_and_hover_text(self):
        driver = portal.app.test_client()
        driver.post("/login", data={"username": "demo_driver", "password": "driver123"})
        depots = {d["name"]: d["id"] for d in portal.query_all("SELECT id, name FROM depots")}
        driver.post("/driver/profile", data={"driver_name": "Sam", "truck_number": "T42", "depot_id": depots["Clandeboye"]})
        rt = portal.query_one("SELECT id FROM request_types WHERE label = 'Call Me Back'")
        long_note = "Running about forty minutes late because of the detour " * 3
        driver.post("/driver/request", data={"request_type_id": rt["id"], "note": long_note}, headers={"X-Requested-With": "fetch"})
        request_id = portal.query_one("SELECT id FROM driver_requests")["id"]

        dispatch = portal.app.test_client()
        dispatch.post("/login", data={"username": "demo_dispatch", "password": "dispatch123"})
        board = dispatch.get("/dispatch?regions=all").get_data(as_text=True)
        self.assertIn("Showing: <strong>everything</strong>", board)
        self.assertIn('class="cell-clip"', board)
        self.assertIn(long_note.strip(), board)
        group = portal.query_one("SELECT id FROM dispatcher_groups WHERE name = 'Clandeboye'")["id"]
        self.assertIn("Showing: <strong>Clandeboye · New</strong>", dispatch.get(f"/dispatch?group_id={group}&status=new").get_data(as_text=True))

        response = dispatch.post(f"/dispatch/request/{request_id}/acknowledge", data={"comment": "On it"}, follow_redirects=True)
        self.assertNotIn("acknowledged.</div>", response.get_data(as_text=True))
        self.assertNotIn('class="flash"', response.get_data(as_text=True))

        response = dispatch.post("/dispatch/messages", data={"driver_user_id": 99999, "body": "x", "return_to": "/dispatch"}, follow_redirects=True)
        self.assertIn('class="toast-stack"', response.get_data(as_text=True))


class DriverScreenTest(PortalTestCase):
    """Open requests sit at the top; finished ones move to Earlier after a while."""

    def setUp(self):
        super().setUp()
        self.driver = portal.app.test_client()
        self.driver.post("/login", data={"username": "demo_driver", "password": "driver123"})
        depot = portal.query_one("SELECT id FROM depots ORDER BY id")["id"]
        self.driver.post("/driver/profile", data={"driver_name": "Sam", "truck_number": "T42", "depot_id": depot})

    def send(self, label):
        rt = portal.query_one("SELECT id FROM request_types WHERE label = ?", (label,))
        self.driver.post("/driver/request", data={"request_type_id": rt["id"], "detail_free_text": "hi", "note": "hi"}, headers={"X-Requested-With": "fetch"})
        return portal.query_one("SELECT id FROM driver_requests ORDER BY id DESC")["id"]

    def lists(self):
        data = self.driver.get("/api/driver/requests").get_json()
        return data["open_count"], data["earlier_count"], data

    def minutes_ago(self, minutes):
        from datetime import datetime, timedelta, timezone
        value = datetime.now(timezone.utc) - timedelta(minutes=minutes)
        return value.replace(microsecond=0).isoformat().replace("+00:00", "Z")

    def test_open_request_stays_on_top_until_finished(self):
        request_id = self.send("Call Me Back")
        open_count, earlier_count, data = self.lists()
        self.assertEqual((open_count, earlier_count), (1, 0))
        self.assertIn("is-open", data["open_html"])
        page = self.driver.get("/driver").get_data(as_text=True)
        # The buttons come first; sent requests sit below them.
        self.assertLess(page.index("What do you need?"), page.index("Your requests"))
        self.assertNotIn("Send Dispatch a note", page)

        dispatch = portal.app.test_client()
        dispatch.post("/login", data={"username": "demo_dispatch", "password": "dispatch123"})
        dispatch.post(f"/dispatch/request/{request_id}/acknowledge", data={"comment": "Calling you now"})
        open_count, earlier_count, data = self.lists()
        self.assertEqual((open_count, earlier_count), (1, 0))
        self.assertIn("is-finished", data["open_html"])
        self.assertIn("Calling you now", data["open_html"])

        portal.execute("UPDATE driver_requests SET acknowledged_at = ? WHERE id = ?", (self.minutes_ago(31), request_id))
        open_count, earlier_count, data = self.lists()
        self.assertEqual((open_count, earlier_count), (0, 1))
        self.assertIn("Call Me Back", data["earlier_html"])

    def test_notes_without_replies_move_down_after_a_while(self):
        request_id = self.send("Free Text")
        self.assertEqual(self.lists()[:2], (1, 0))
        portal.execute("UPDATE driver_requests SET created_at = ? WHERE id = ?", (self.minutes_ago(31), request_id))
        self.assertEqual(self.lists()[:2], (0, 1))

    def test_unanswered_requests_move_down_after_hours(self):
        request_id = self.send("Call Me Back")
        portal.execute("UPDATE driver_requests SET created_at = ? WHERE id = ?", (self.minutes_ago(3 * 60), request_id))
        self.assertEqual(self.lists()[:2], (1, 0))
        portal.execute("UPDATE driver_requests SET created_at = ? WHERE id = ?", (self.minutes_ago(4 * 60 + 1), request_id))
        open_count, earlier_count, data = self.lists()
        self.assertEqual((open_count, earlier_count), (0, 1))
        self.assertIn("is-open", data["earlier_html"])


class AdminButtonEditorTest(PortalTestCase):
    """The request button editor: one save, nested follow-ups, ordering and hiding."""

    def setUp(self):
        super().setUp()
        self.client.post("/login", data={"username": "admin", "password": "admin123"})

    def tile(self, label):
        row = portal.query_one("SELECT * FROM request_types WHERE label = ?", (label,))
        return dict(row), portal.parse_form_schema(row["form_schema"])

    def save(self, type_id, payload):
        return self.client.post(f"/admin/request-types/{type_id}/save", json=payload).get_json()

    def test_admin_page_has_tabs_and_button_summaries(self):
        page = self.client.get("/admin").get_data(as_text=True)
        for text in ["Request buttons", "People", "Regions &amp; depots", "Milk Left Behind",
                     "1 question", "2 questions + 1 follow-up", "No questions, sends straight away",
                     "Sent → Acknowledged", "Showing"]:
            self.assertIn(text, page)

    def test_new_button_goes_last_and_opens_editor(self):
        response = self.client.post("/admin/request-types/create", data={"label": "Road closed"})
        self.assertIn("/edit", response.headers["Location"])
        new, schema = self.tile("Road closed")
        highest = max(r["sort_order"] for r in portal.query_all("SELECT sort_order FROM request_types"))
        self.assertEqual(new["sort_order"], highest)
        self.assertEqual(new["active"], 1)
        self.assertEqual(schema["fields"], [])
        self.assertIn(b"Edit request button", self.client.get(response.headers["Location"]).data)

    def test_save_builds_nested_follow_ups(self):
        item, _ = self.tile("Milk Left Behind")
        result = self.save(item["id"], {
            "label": "Milk left", "button_color": "#0f766e", "active": True, "receipt_mode": "ack_done",
            "note_label": "Anything else?", "note_required": False,
            "fields": [
                {"key": "supply_number", "label": "Supply number", "type": "text", "required": True, "supply": True, "parent": None},
                {"key": "milk_volume", "label": "How much?", "type": "choice", "required": True, "choices": ["Under 500L", "500L+"], "parent": None},
                {"key": "new_1", "label": "Is it stirring?", "type": "yes_no", "required": True, "parent": {"key": "milk_volume", "equals": "Under 500L"}},
                {"key": "new_2", "label": "Why not?", "type": "note", "required": False, "parent": {"key": "new_1", "equals": "No"}},
            ],
        })
        self.assertTrue(result["ok"], result)
        item, schema = self.tile("Milk left")
        self.assertEqual(item["button_color"], "#0f766e")
        self.assertEqual(schema["receipt_mode"], "ack_done")
        self.assertEqual(schema["note_label"], "Anything else?")
        names = [f["name"] for f in schema["fields"]]
        self.assertEqual(names[:2], ["supply_number", "milk_volume"])  # existing names kept so history still reads
        stirring, why = schema["fields"][2], schema["fields"][3]
        self.assertEqual(stirring["show_when"], {"field": "milk_volume", "equals": "Under 500L"})
        self.assertEqual(why["show_when"], {"field": stirring["name"], "equals": "No"})
        # The server's own check follows the chain: "Why not?" only counts when stirring was No.
        self.assertTrue(portal.field_is_visible(why, {stirring["name"]: "No"}))
        self.assertFalse(portal.field_is_visible(why, {stirring["name"]: "Yes"}))

    def test_follow_up_to_a_hidden_question_is_not_required(self):
        item, _ = self.tile("Milk Left Behind")
        self.save(item["id"], {
            "label": "Milk Left Behind", "button_color": "#b86b00", "active": True, "receipt_mode": "none",
            "fields": [
                {"key": "a", "label": "Big?", "type": "yes_no", "required": True, "parent": None},
                {"key": "b", "label": "Stirring?", "type": "yes_no", "required": True, "parent": {"key": "a", "equals": "Yes"}},
                {"key": "c", "label": "Why?", "type": "text", "required": True, "parent": {"key": "b", "equals": "No"}},
            ],
        })
        _, schema = self.tile("Milk Left Behind")
        with portal.app.test_request_context("/", method="POST", data={"detail_big": "No", "detail_why": "left over"}):
            details, errors = portal.collect_request_details(schema)
        self.assertEqual(errors, [])
        self.assertEqual(details, {"big": "No"})

    def test_save_rejects_bad_input(self):
        item, before = self.tile("CIPs")
        result = self.save(item["id"], {
            "label": "", "fields": [
                {"key": "x", "label": "", "type": "choice", "choices": ["", " "], "parent": None},
                {"key": "y", "label": "Orphan", "type": "text", "parent": {"key": "x", "equals": "Gone"}},
            ],
        })
        self.assertFalse(result["ok"])
        joined = " ".join(result["errors"])
        self.assertIn("Give the button some text", joined)
        self.assertIn("needs at least one option", joined)
        self.assertIn("no longer exists", joined)
        _, after = self.tile("CIPs")
        self.assertEqual(before, after)  # nothing half-saved

    def test_duplicate_name_is_refused(self):
        item, _ = self.tile("CIPs")
        result = self.save(item["id"], {"label": "Call Me Back", "fields": []})
        self.assertFalse(result["ok"])
        self.assertIn("already called", result["errors"][0])

    def test_move_and_hide(self):
        first = portal.query_all("SELECT id, label FROM request_types ORDER BY sort_order, label")
        second_id = first[1]["id"]
        self.client.post(f"/admin/request-types/{second_id}/move/up")
        order = [r["id"] for r in portal.query_all("SELECT id FROM request_types ORDER BY sort_order, label")]
        self.assertEqual(order[0], second_id)
        self.assertEqual(order[1], first[0]["id"])

        self.client.post(f"/admin/request-types/{second_id}/visibility")
        self.assertNotIn(second_id, [c["id"] for c in portal.request_type_cards()])
        page = self.client.get("/admin").get_data(as_text=True)
        self.assertIn("is-hidden", page)
        self.client.post(f"/admin/request-types/{second_id}/visibility")
        self.assertIn(second_id, [c["id"] for c in portal.request_type_cards()])

    def test_only_admins_can_edit_buttons(self):
        other = portal.app.test_client()
        other.post("/login", data={"username": "demo_driver", "password": "driver123"})
        item, _ = self.tile("CIPs")
        self.assertIn(other.post(f"/admin/request-types/{item['id']}/save", json={"label": "x"}).status_code, {302, 403})
        self.assertEqual(self.tile("CIPs")[0]["label"], "CIPs")


class LoginMessageTest(PortalTestCase):
    """Admins can put a message on the login screen."""

    TEXT = "Welcome to the testing team"

    def setUp(self):
        super().setUp()
        self.admin = portal.app.test_client()
        self.admin.post("/login", data={"username": "admin", "password": "admin123"})

    def save(self, client=None, **form):
        return (client or self.admin).post("/admin/notice", data=form, follow_redirects=True).get_data(as_text=True)

    def login_page(self):
        return portal.app.test_client().get("/login").get_data(as_text=True)

    def test_on_off_and_kept_for_next_time(self):
        self.assertNotIn('class="login-notice"', self.login_page())
        self.assertIn("Login screen message is on.", self.save(login_text=self.TEXT, login_on="on"))
        self.assertIn(self.TEXT, self.login_page())
        self.assertIn("Login screen message is off.", self.save(login_text=self.TEXT))
        self.assertNotIn('class="login-notice"', self.login_page())
        self.assertIn(self.TEXT, self.admin.get("/admin").get_data(as_text=True))

    def test_empty_message_stays_off(self):
        self.assertIn("An empty message stays off", self.save(login_text="  ", login_on="on"))
        self.assertNotIn('class="login-notice"', self.login_page())

    def test_only_admins_can_set_it(self):
        dispatch = portal.app.test_client()
        dispatch.post("/login", data={"username": "demo_dispatch", "password": "dispatch123"})
        self.save(dispatch, login_text=self.TEXT, login_on="on")
        self.assertNotIn('class="login-notice"', self.login_page())

    def test_admin_no_longer_sets_the_drivers_message(self):
        page = self.admin.get("/admin").get_data(as_text=True)
        self.assertNotIn("Who sees it", page)
        self.assertIn('href="/dispatch/notices"', page)


class DriverNoticesTest(PortalTestCase):
    """Dispatch can show different notices to different regions and depots."""

    FULL = "Factory is full, wait at the gate"
    ICE = "Ice on the yard, take care"

    def client_for(self, username, password):
        client = portal.app.test_client()
        client.post("/login", data={"username": username, "password": password})
        return client

    def setUp(self):
        super().setUp()
        portal._audit_cleared.clear()
        self.depots = {d["name"]: d["id"] for d in portal.depot_options()}
        self.groups = {g["name"]: g["id"] for g in portal.group_options()}
        self.dispatch = self.client_for("demo_dispatch", "dispatch123")
        self.driver = self.client_for("demo_driver", "driver123")

    def put_up(self, text, client=None, query="?regions=all", **where):
        response = (client or self.dispatch).post("/dispatch/notices" + query, data={"text": text, **where}, follow_redirects=True)
        return response.get_data(as_text=True)

    def seen_from(self, depot):
        """The notices a driver running from this depot sees, both on the page and when it checks again."""
        self.driver.post("/driver/profile", data={"driver_name": "Sam", "truck_number": "T42", "depot_id": self.depots[depot]})
        page = self.driver.get("/driver").get_data(as_text=True)
        checked = self.driver.get("/notice").get_json()["texts"]
        self.assertEqual(self.driver.get("/api/driver/requests").get_json()["notices"], checked)  # the 5-second refresh
        for text in (self.FULL, self.ICE):
            self.assertEqual(f"<p>{text}</p>" in page, text in checked)
        self.assertEqual('aria-live="polite" hidden' in page, not checked)
        return checked

    def act(self, action, text, client=None):
        notice = next(n for n in portal.driver_notices() if n["text"] == text)
        return (client or self.dispatch).post(f"/dispatch/notices/{notice['id']}/{action}", follow_redirects=True).get_data(as_text=True)

    def test_none_to_start_with(self):
        self.assertEqual(self.seen_from("Kauri"), [])
        self.assertIn("No notices showing", self.dispatch.get("/dispatch/notices").get_data(as_text=True))

    def test_different_depots_see_different_notices(self):
        self.assertIn("Showing to: Te Rapa. It stays up", self.put_up(self.FULL, depot=self.depots["Te Rapa"]))
        self.put_up(self.ICE, depot=[self.depots["Kauri"], self.depots["Dunedin"]])
        self.assertEqual(self.seen_from("Te Rapa"), [self.FULL])
        self.assertEqual(self.seen_from("Kauri"), [self.ICE])
        self.assertEqual(self.seen_from("Dunedin"), [self.ICE])
        self.assertEqual(self.seen_from("Waitoa"), [])  # same region as Te Rapa, but wasn't picked

    def test_a_whole_region_and_every_driver(self):
        self.assertIn("Showing to: All of Te Rapa.", self.put_up(self.FULL, region=self.groups["Te Rapa"], depot=self.depots["Waitoa"]))
        self.assertEqual(self.seen_from("Waitoa"), [self.FULL])
        self.assertEqual(self.seen_from("Kauri"), [])
        self.assertIn("Showing to: Every driver.", self.put_up(self.ICE, everyone="1"))
        self.assertEqual(self.seen_from("Kauri"), [self.ICE])
        self.assertEqual(self.seen_from("Te Rapa"), [self.ICE, self.FULL])  # both, newest first

    def test_a_driver_who_has_not_started_sees_their_home_depots(self):
        portal.execute("UPDATE users SET home_depot_id = ? WHERE username = 'demo_driver'", (self.depots["Te Rapa"],))
        self.put_up(self.FULL, depot=self.depots["Te Rapa"])
        fresh = self.client_for("demo_driver", "driver123")
        self.assertEqual(fresh.get("/notice").get_json()["texts"], [self.FULL])

    def test_depot_staff_see_their_depots_and_dispatch_gets_no_bar(self):
        staff = portal.execute(
            "INSERT INTO users (username, display_name, password_hash, role, access_role, active, created_at) VALUES ('gate', 'Gate', ?, 'driver', 'depot', 1, ?)",
            (portal.generate_password_hash("gate-pass-1"), portal.now_iso()),
        )
        portal.execute("INSERT INTO user_depots (user_id, depot_id) VALUES (?, ?)", (staff, self.depots["Te Rapa"]))
        self.put_up(self.FULL, depot=self.depots["Te Rapa"])
        self.put_up(self.ICE, depot=self.depots["Kauri"])
        gate = self.client_for("gate", "gate-pass-1")
        self.assertEqual(gate.get("/notice").get_json()["texts"], [self.FULL])
        self.assertEqual(self.dispatch.get("/notice").get_json()["texts"], [])
        self.assertNotIn('id="app-notice"', self.dispatch.get("/dispatch?regions=all").get_data(as_text=True))

    def test_only_dispatch_and_admins_can_use_it(self):
        self.put_up(self.FULL, client=self.driver, everyone="1")
        self.assertEqual(portal.driver_notices(), [])
        self.assertIn("Showing to", self.put_up(self.FULL, client=self.client_for("admin", "admin123"), everyone="1"))
        self.act("down", self.FULL, client=self.driver)
        self.assertEqual(self.seen_from("Kauri"), [self.FULL])

    def test_take_down_show_again_and_delete(self):
        self.put_up(self.FULL, depot=self.depots["Te Rapa"])
        self.assertIn("Notice taken down", self.act("down", self.FULL))
        self.assertEqual(self.seen_from("Te Rapa"), [])
        self.assertIn("Taken down (1)", self.dispatch.get("/dispatch/notices").get_data(as_text=True))
        self.act("up", self.FULL)
        self.assertEqual(self.seen_from("Te Rapa"), [self.FULL])
        self.act("delete", self.FULL)  # has to be taken down first
        self.assertEqual(self.seen_from("Te Rapa"), [self.FULL])
        self.act("down", self.FULL)
        self.act("delete", self.FULL)
        self.assertEqual(portal.driver_notices(), [])

    def test_changing_a_notice(self):
        self.put_up(self.FULL, depot=[self.depots["Te Rapa"], self.depots["Kauri"]])
        notice_id = portal.driver_notices()[0]["id"]
        # On a Te Rapa board the form still shows Kauri's region, so saving can't quietly drop it.
        form = self.dispatch.get(f"/dispatch/notices?group_id={self.groups['Te Rapa']}&edit={notice_id}").get_data(as_text=True)
        for depot in ("Te Rapa", "Kauri"):
            self.assertRegex(form, f'name="depot" value="{self.depots[depot]}" data-label="{depot}" checked')
        self.assertNotIn(f'name="region" value="{self.groups["Darfield"]}"', form)
        self.put_up(self.ICE, edit=notice_id, depot=self.depots["Kauri"])
        self.assertEqual([n["text"] for n in portal.driver_notices()], [self.ICE])
        self.assertEqual(self.seen_from("Te Rapa"), [])
        self.assertEqual(self.seen_from("Kauri"), [self.ICE])

    def test_mistakes_keep_what_was_typed(self):
        page = self.put_up(self.FULL)
        self.assertIn("Choose who sees it.", page)
        self.assertIn(f">{self.FULL}</textarea>", page)
        self.assertIn("Type the notice first.", self.put_up("  ", everyone="1"))
        self.assertIn("under 200 characters", self.put_up("x" * 201, everyone="1"))
        self.assertIn("Choose who sees it.", self.put_up(self.FULL, depot="99999", region="abc"))
        self.assertEqual(portal.driver_notices(), [])

    def test_the_page_follows_the_board(self):
        self.put_up(self.FULL, depot=self.depots["Te Rapa"])
        self.put_up(self.ICE, depot=self.depots["Kauri"])
        board = self.dispatch.get(f"/dispatch?group_id={self.groups['Te Rapa']}").get_data(as_text=True)
        self.assertIn(f'href="/dispatch/notices?group_id={self.groups["Te Rapa"]}"', board)
        self.assertIn("1 on</span>", board)
        page = self.dispatch.get("/dispatch/notices").get_data(as_text=True)
        self.assertIn("My board: Te Rapa", page)
        self.assertIn(self.FULL, page)
        self.assertNotIn(self.ICE, page)
        self.assertNotIn('name="everyone"', page)
        everything = self.dispatch.get("/dispatch/notices?regions=all").get_data(as_text=True)
        self.assertIn(self.ICE, everything)
        self.assertIn('name="everyone"', everything)

    def test_removed_depots_never_turn_into_everyone(self):
        depot = portal.execute("INSERT INTO depots (name, dispatcher_group_id, active) VALUES ('Pop-up depot', ?, 1)", (self.groups["Te Rapa"],))
        self.put_up(self.FULL, depot=depot)
        portal.execute("DELETE FROM depots WHERE id = ?", (depot,))
        self.assertEqual(portal.driver_notices()[0]["where"], "Nobody (its depot was removed)")
        self.assertEqual(self.seen_from("Te Rapa"), [])
        self.assertIn(self.FULL, self.dispatch.get("/dispatch/notices?regions=all").get_data(as_text=True))  # can still be cleared

    def test_the_admins_old_message_is_carried_over(self):
        old = {"login_text": "Hello", "login_on": True, "app_text": self.FULL, "app_on": True, "audience": "everyone", "regions": [self.groups["Te Rapa"]]}
        portal.execute("INSERT INTO app_settings (setting, value) VALUES ('notice', ?)", (json.dumps(old),))
        self.assertEqual(self.seen_from("Te Rapa"), [self.FULL])
        self.assertEqual(self.seen_from("Kauri"), [])
        # Saving the login screen message must not lose it.
        self.client_for("admin", "admin123").post("/admin/notice", data={"login_text": "Hi", "login_on": "on"})
        self.assertEqual(self.seen_from("Te Rapa"), [self.FULL])
        self.act("down", self.FULL)
        self.assertEqual(self.seen_from("Te Rapa"), [])
        self.assertIn("Hi", portal.app.test_client().get("/login").get_data(as_text=True))

    def test_only_the_latest_taken_down_ones_are_kept(self):
        for number in range(portal.DRIVER_NOTICES_KEPT + 2):
            self.put_up(f"Notice {number}", everyone="1")
            self.act("down", f"Notice {number}")
        self.put_up(self.ICE, everyone="1")
        texts = [n["text"] for n in portal.driver_notices()]
        self.assertEqual(texts, [self.ICE] + [f"Notice {n}" for n in range(portal.DRIVER_NOTICES_KEPT + 1, 1, -1)])

    def test_the_audit_log_has_it_for_each_region(self):
        self.put_up(self.FULL, depot=[self.depots["Te Rapa"], self.depots["Kauri"]])
        self.act("down", self.FULL)
        log = {name: self.dispatch.get(f"/audit-log?group_id={self.groups[name]}").get_data(as_text=True) for name in ("Te Rapa", "Lower South/Upper North", "Darfield")}
        self.assertIn("drivers: Te Rapa</strong>", log["Te Rapa"])
        self.assertIn("Took down a notice (Te Rapa)", log["Te Rapa"])
        self.assertIn("drivers: Kauri</strong>", log["Lower South/Upper North"])
        self.assertNotIn(self.FULL, log["Darfield"])

    def test_typed_code_is_only_text(self):
        bad = "<img src=x onerror=MARK>"
        self.put_up(bad, everyone="1")
        self.driver.post("/driver/profile", data={"driver_name": "Sam", "truck_number": "T42", "depot_id": self.depots["Kauri"]})
        for page in (self.driver.get("/driver"), self.dispatch.get("/dispatch/notices"), self.dispatch.get("/audit-log")):
            self.assertIn("&lt;img src=x onerror=MARK&gt;", page.get_data(as_text=True))
            self.assertNotIn(bad, page.get_data(as_text=True))


class FeedbackTest(PortalTestCase):
    """Anyone logged in can send feedback; only admins can read it."""

    def client_for(self, username, password):
        client = portal.app.test_client()
        client.post("/login", data={"username": username, "password": password})
        return client

    def test_driver_feedback_reaches_admin_inbox(self):
        driver = self.client_for("demo_driver", "driver123")
        depot = portal.query_one("SELECT id FROM depots ORDER BY id")["id"]
        driver.post("/driver/profile", data={"driver_name": "Sam", "truck_number": "T42", "depot_id": depot})
        self.assertIn(b"/feedback?from=/driver", driver.get("/driver").data)
        response = driver.post(
            "/feedback",
            data={"kind": "Confusing", "message": "Where is the <b>send</b> button?", "from": "/driver"},
            headers={"User-Agent": "Mozilla/5.0 (Linux; Android 14) Chrome/120.0 Mobile Safari/537.36"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith("/driver"))
        row = portal.query_one("SELECT * FROM feedback")
        self.assertEqual((row["kind"], row["author_role"], row["status"], row["page"]), ("Confusing", "driver", "new", "/driver"))
        self.assertIn("Truck T42", row["context"])
        self.assertIn("Android Chrome", row["context"])

        admin = self.client_for("admin", "admin123")
        self.assertIn(b'class="count-dot">1<', admin.get("/admin").data)
        inbox = admin.get("/admin/feedback").get_data(as_text=True)
        self.assertIn("Where is the &lt;b&gt;send&lt;/b&gt; button?", inbox)
        admin.post(f"/admin/feedback/{row['id']}/status", data={"status": "reviewed"})
        self.assertNotIn("Where is the", admin.get("/admin/feedback").get_data(as_text=True))
        self.assertIn("Where is the", admin.get("/admin/feedback?show=all").get_data(as_text=True))
        self.assertNotIn(b'class="count-dot"', admin.get("/admin").data)
        admin.post(f"/admin/feedback/{row['id']}/delete")
        self.assertIsNone(portal.query_one("SELECT id FROM feedback"))

    def test_only_admins_read_feedback(self):
        for username, password in [("demo_driver", "driver123"), ("demo_dispatch", "dispatch123")]:
            client = self.client_for(username, password)
            self.assertEqual(client.get("/admin/feedback").status_code, 403)
            self.assertEqual(client.post("/admin/feedback/1/delete").status_code, 403)
        self.assertEqual(portal.app.test_client().get("/feedback").status_code, 302)

    def test_empty_message_and_outside_links_are_refused(self):
        dispatch = self.client_for("demo_dispatch", "dispatch123")
        dispatch.post("/feedback", data={"kind": "Idea", "message": "   "})
        self.assertIsNone(portal.query_one("SELECT id FROM feedback"))
        response = dispatch.post("/feedback", data={"kind": "made-up", "message": "More colours", "from": "//evil.example"})
        self.assertFalse(response.headers["Location"].startswith("//evil"))
        row = portal.query_one("SELECT kind, page FROM feedback")
        self.assertEqual((row["kind"], row["page"]), ("Other", ""))


class AuditLogTest(PortalTestCase):
    """Every message in and out is kept in the log, along with who changed or deleted a request."""

    def setUp(self):
        super().setUp()
        portal._audit_cleared.clear()
        self.depots = {d["name"]: d["id"] for d in portal.query_all("SELECT id, name FROM depots")}
        self.driver = self.client_for("demo_driver", "driver123")
        self.driver.post("/driver/profile", data={"driver_name": "Sam", "truck_number": "T42", "depot_id": self.depots["Clandeboye"]})
        self.dispatch = self.client_for("demo_dispatch", "dispatch123")
        self.admin = self.client_for("admin", "admin123")

    def client_for(self, username, password):
        client = portal.app.test_client()
        client.post("/login", data={"username": username, "password": password})
        return client

    def send(self, label="Call Me Back", **data):
        rt = portal.query_one("SELECT id FROM request_types WHERE label = ?", (label,))
        response = self.driver.post("/driver/request", data={"request_type_id": rt["id"], **data}, headers={"X-Requested-With": "fetch"})
        self.assertEqual(response.status_code, 201, response.data)
        return portal.query_one("SELECT MAX(id) AS id FROM driver_requests")["id"]

    def log(self):
        return [dict(r) for r in portal.query_all("SELECT * FROM audit_log ORDER BY id")]

    def lines(self):
        return [(r["direction"], r["event"]) for r in self.log()]

    def page(self, query="", client=None):
        response = (client or self.dispatch).get("/audit-log" + query)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def old_line(self, days, body):
        when = portal.utc_iso(portal.datetime.now(portal.timezone.utc) - portal.timedelta(days=days))
        values = {name: "" for name in portal.AUDIT_COLUMNS}
        values.update(created_at=when, direction="in", event="Old", driver_name="Sam", actor_role="driver", request_id=None, body=body)
        portal.execute(
            f"INSERT INTO audit_log ({', '.join(values)}) VALUES ({', '.join('?' for _ in values)})", list(values.values())
        )

    def test_incoming_request_has_the_full_details(self):
        request_id = self.send("CIPs", detail_cip_action="Add CIP End Of Day", note="Bay <b>2</b>")
        row = self.log()[0]
        self.assertEqual((row["direction"], row["event"], row["request_id"]), ("in", "CIPs", request_id))
        self.assertEqual((row["driver_name"], row["truck_number"], row["depot_name"]), ("Sam", "T42", "Clandeboye"))
        self.assertEqual((row["actor_name"], row["actor_login"]), ("Demo Driver", "demo_driver"))
        self.assertIn("CIP action: Add CIP End Of Day", row["body"])
        self.assertIn("Bay <b>2</b>", row["body"])
        page = self.page()
        self.assertIn("Bay &lt;b&gt;2&lt;/b&gt;", page)
        self.assertIn("(account: Demo Driver)", page)  # the driver typed a different name for this shift
        self.assertIn(f"Request #{request_id}", page)

    def test_replies_and_messages_going_out(self):
        request_id = self.send("CIPs", detail_cip_action="Add CIP End Of Day")
        self.dispatch.post(f"/dispatch/request/{request_id}/acknowledge", data={"comment": "On to it"})
        self.dispatch.post(f"/dispatch/request/{request_id}/complete")
        driver_id = portal.query_one("SELECT id FROM users WHERE username = 'demo_driver'")["id"]
        self.dispatch.post("/dispatch/messages", data={"driver_user_id": driver_id, "body": "Call the depot"})
        message_id = portal.query_one("SELECT id FROM driver_messages")["id"]
        self.driver.post(f"/driver/messages/{message_id}/ack")
        self.driver.post(f"/driver/messages/{message_id}/ack")  # a second tap isn't logged again
        self.assertEqual(self.lines(), [
            ("in", "CIPs"),
            ("out", "Reply to CIPs (acknowledged)"),
            ("out", "Reply to CIPs (done)"),
            ("out", "Message"),
            ("action", "Tapped Got it"),
        ])
        rows = self.log()
        self.assertEqual([r["body"] for r in rows[1:4]], ["On to it", "Dispatch has completed this request.", "Call the depot"])
        self.assertEqual((rows[3]["actor_name"], rows[3]["driver_name"]), ("Demo Dispatch", "Demo Driver"))
        self.assertEqual((rows[4]["actor_login"], rows[4]["body"], rows[4]["truck_number"]), ("demo_driver", "Call the depot", "T42"))

    def test_a_refused_message_is_not_logged(self):
        self.dispatch.post("/dispatch/messages", data={"driver_user_id": 9999, "body": "Hello"})
        self.driver.post("/driver/request", data={"request_type_id": 9999})
        self.driver.post("/driver/messages/9999/ack")
        self.assertEqual(self.lines(), [])

    def test_actions_say_who_did_what(self):
        request_id = self.send("Split has been cleared", detail_supply_number="12345")  # a button that sends no reply
        self.dispatch.post(f"/dispatch/request/{request_id}/complete")
        self.dispatch.post(f"/dispatch/request/{request_id}/restore-acknowledged")
        self.admin.post(f"/dispatch/request/{request_id}/reset")
        self.admin.post(f"/dispatch/request/{request_id}/reset")  # already New: nothing happened
        group = portal.query_one("SELECT id FROM dispatcher_groups WHERE name = 'Darfield'")["id"]
        self.dispatch.post(f"/dispatch/request/{request_id}/reassign", data={"dispatcher_group_id": group})
        self.dispatch.post(f"/dispatch/request/{request_id}/reassign", data={"dispatcher_group_id": group})  # same place
        self.dispatch.post(f"/dispatch/request/{request_id}/note", data={"note": "Private thought"})
        self.assertEqual([line[1] for line in self.lines()][1:], [
            "Marked Done, no reply sent", "Back to Acknowledged", "Put back to New", "Moved to another region",
        ])
        rows = self.log()
        self.assertEqual([r["actor_login"] for r in rows[1:]], ["demo_dispatch", "demo_dispatch", "admin", "demo_dispatch"])
        self.assertEqual("Split has been cleared, from Clandeboye to Darfield", rows[-1]["body"])
        self.assertNotIn("Private thought", self.page())

    def test_an_empty_reply_is_logged_as_an_action(self):
        request_id = self.send("CIPs", detail_cip_action="Add CIP End Of Day")
        self.dispatch.post(f"/dispatch/request/{request_id}/acknowledge", data={"comment": " "})
        self.dispatch.post(f"/dispatch/request/{request_id}/complete", data={"comment": ""})
        self.assertEqual(self.lines()[1:], [("action", "Acknowledged, no reply sent"), ("action", "Marked Done, no reply sent")])
        self.assertIsNone(portal.query_one("SELECT id FROM request_comments"))

    def test_the_log_outlives_deleted_requests_and_people(self):
        first, second, third = self.send(note="first one"), self.send(note="second one"), self.send(note="third one")
        driver_id = portal.query_one("SELECT id FROM users WHERE username = 'demo_driver'")["id"]
        self.dispatch.post("/dispatch/messages", data={"driver_user_id": driver_id, "body": "Call the depot", "request_id": first})
        self.dispatch.post(f"/dispatch/request/{first}/delete")
        self.admin.post("/dispatch/requests/delete-done", data={"request_id": [second, third]})
        self.admin.post(f"/admin/users/{driver_id}/delete")
        self.assertIsNone(portal.query_one("SELECT id FROM driver_requests"))
        self.assertIsNone(portal.query_one("SELECT id FROM driver_messages"))
        deleted = [r for r in self.log() if r["event"] == "Deleted a request"]
        self.assertEqual([(r["actor_login"], r["request_id"]) for r in deleted], [("demo_dispatch", first), ("admin", second), ("admin", third)])
        self.assertIn("second one", deleted[1]["body"])
        page = self.page()
        for text in ("first one", "second one", "third one", "Call the depot", "Deleted a request", "Sam"):
            self.assertIn(text, page)

    def test_a_change_and_its_line_are_saved_together(self):
        original = portal.write_audit_entries

        def broken(*args):
            raise RuntimeError("log failed")

        portal.write_audit_entries = broken
        try:
            with self.assertRaises(RuntimeError):
                self.send(note="lost")
        finally:
            portal.write_audit_entries = original
        self.assertIsNone(portal.query_one("SELECT id FROM driver_requests"))
        self.send(note="kept")  # and the app carries on afterwards
        self.assertEqual(len(self.log()), 1)

    def test_only_dispatch_and_admins_can_open_it(self):
        self.admin.post("/admin/users/create", data={"username": "depot1", "display_name": "Dee", "password": "pass123", "role": "depot"})
        depot = self.client_for("depot1", "pass123")
        depot.post("/account/password", data={"current_password": "pass123", "new_password": "newpass456", "confirm_password": "newpass456"})
        for client in (self.driver, depot):
            self.assertEqual(client.get("/audit-log").status_code, 403)
            self.assertEqual(client.post("/audit-log/keep", data={"days": "7"}).status_code, 403)
        self.assertEqual(portal.app.test_client().get("/audit-log").status_code, 302)
        self.assertNotIn("/audit-log", self.driver.get("/driver").get_data(as_text=True))
        self.assertIn('href="/audit-log"', self.dispatch.get("/dispatch?regions=all").get_data(as_text=True))
        self.assertIn("/audit-log/keep", self.page(client=self.admin))
        self.assertNotIn("/audit-log/keep", self.page())  # dispatchers can look but not change it
        self.assertEqual(self.dispatch.post("/audit-log/keep", data={"days": "7"}).status_code, 403)

    def test_filters_and_search(self):
        request_id = self.send(note="Gate is 100% stuck")
        self.dispatch.post(f"/dispatch/request/{request_id}/acknowledge", data={"comment": "Ring the farm"})
        self.assertNotIn("Ring the farm", self.page("?show=in"))
        self.assertNotIn("Gate is", self.page("?show=out"))
        self.assertIn("Nothing found", self.page("?show=action"))
        for query in ("gate", "t42", "SAM", "clande", "100%25", f"%23{request_id}", "demo_driver"):
            self.assertIn("Gate is 100% stuck", self.page(f"?q={query}"), query)
        for query in ("100_", "zzz", "%25%25", "%00"):
            self.assertEqual("Gate is" in self.page(f"?q={query}"), query == "%00", query)  # an empty search shows all
        today = portal.datetime.now(portal.portal_timezone()).date()
        self.assertIn("Gate is", self.page(f"?day={today}"))
        self.assertIn("Nothing found", self.page(f"?day={today - portal.timedelta(days=1)}"))
        for junk in ("?day=nonsense", "?day=0001-01-01", "?before=abc", "?show=junk", "?before=99999999999999"):
            self.assertIn("Gate is", self.page(junk), junk)

    def test_long_logs_are_split_into_pages(self):
        original, portal.AUDIT_PAGE_SIZE = portal.AUDIT_PAGE_SIZE, 3
        try:
            for number in range(4):
                self.send(note=f"note-{number}")
            page = self.page()
            self.assertNotIn("note-0", page)
            self.assertIn("note-1", page)
            older = portal.query_all("SELECT id FROM audit_log ORDER BY id")[1]["id"]
            self.assertIn(f"before={older}", page)
            page = self.page(f"?before={older}")
            self.assertIn("note-0", page)
            self.assertNotIn("note-1", page)
            self.assertNotIn(">Older<", page)
            self.assertIn("Back to newest", page)
        finally:
            portal.AUDIT_PAGE_SIZE = original

    def test_old_lines_are_hidden_then_cleared(self):
        self.old_line(29, "still here")
        self.old_line(32, "too old")
        page = self.page()
        self.assertIn("still here", page)
        self.assertNotIn("too old", page)
        self.assertIn("Kept for <strong>30 days</strong>", page)
        self.send(note="new")  # clearing happens along with the next line written
        self.assertEqual([r["body"] for r in self.log()], ["still here", "new"])

    def test_admin_changes_how_long_it_is_kept(self):
        self.old_line(20, "three weeks")
        self.old_line(2, "this week")
        for bad in ("", "6", "731", "-7", "abc", "99999", "\u00b2"):
            self.assertIn("Choose between 7 and 730 days", self.admin.post("/audit-log/keep", data={"days": bad}, follow_redirects=True).get_data(as_text=True))
        self.assertEqual(portal.audit_days(), 30)
        self.admin.post("/audit-log/keep", data={"days": "365"})
        self.assertIn("three weeks", self.page())
        portal.app.config.pop("_DB_READY_FOR", None)
        portal.init_db()  # a restart keeps the choice and the log
        self.assertEqual(portal.audit_days(), 365)
        self.assertIn("three weeks", self.page())
        self.admin.post("/audit-log/keep", data={"days": "7"})
        self.assertNotIn("three weeks", [r["body"] for r in self.log()])
        page = self.page()
        self.assertIn("this week", page)
        self.assertIn("From 365 days to 7 days", page)  # changing it leaves a line too

    def test_reopening_an_unchanged_log_does_not_use_the_database(self):
        self.send(note="hello")
        self.page()
        time.sleep(1.1)  # a new second, so anything built from "now" would differ
        before = portal.DB_STATS["connections"]
        self.assertIn("hello", self.page())
        self.assertEqual(portal.DB_STATS["connections"], before)


class StarterListTest(PortalTestCase):
    """The built-in regions, depots, buttons and desks are for a brand-new database only."""

    def restart(self):
        portal.app.config.pop("_DB_READY_FOR", None)
        portal.init_db()

    def names(self, table, column="name"):
        return {row[column] for row in portal.query_all(f"SELECT {column} FROM {table}")}

    def test_new_database_gets_the_starter_lists(self):
        self.assertEqual(len(self.names("dispatcher_groups")), 7)
        self.assertIn("Kauri", self.names("depots"))
        self.assertIn("CIPs", self.names("request_types", "label"))
        self.assertIn("Central South", self.names("desk_profiles"))

    def test_deleted_and_renamed_items_stay_that_way_after_a_restart(self):
        admin = portal.app.test_client()
        admin.post("/login", data={"username": "admin", "password": "admin123"})
        ids = {name: portal.query_one(f"SELECT id FROM {table} WHERE {column} = ?", (name,))["id"] for table, column, name in [
            ("dispatcher_groups", "name", "Lower South/Upper North"), ("depots", "name", "Kauri"), ("depots", "name", "Winton"),
            ("request_types", "label", "Free Text"), ("desk_profiles", "name", "Upper North/Lower South"),
        ]}
        admin.post(f"/admin/groups/{ids['Lower South/Upper North']}/delete")
        admin.post(f"/admin/depots/{ids['Winton']}/delete")
        admin.post(f"/admin/request-types/{ids['Free Text']}/delete")
        admin.post(f"/admin/desk-profiles/{ids['Upper North/Lower South']}/delete")
        portal.execute("UPDATE request_types SET label = 'CIP changes' WHERE label = 'CIPs'")
        portal.execute("UPDATE depots SET name = 'Kauri North' WHERE name = 'Kauri'")
        portal.execute("DELETE FROM desk_profile_groups")
        before = {table: self.names(table, column) for table, column in [
            ("dispatcher_groups", "name"), ("depots", "name"), ("request_types", "label"), ("desk_profiles", "name"),
        ]}
        self.assertNotIn("Lower South/Upper North", before["dispatcher_groups"])
        self.restart()
        self.restart()
        for table, names in before.items():
            self.assertEqual(self.names(table, "label" if table == "request_types" else "name"), names, table)
        self.assertEqual(portal.query_all("SELECT * FROM desk_profile_groups"), [])
        admin.get("/admin")  # shows the "deleted" confirmations once
        self.assertNotIn("Lower South/Upper North", admin.get("/admin").get_data(as_text=True))


class BoardRegionsTest(PortalTestCase):
    """Message a driver, what's been sent, and the Audit log follow the regions on the board."""

    def setUp(self):
        super().setUp()
        portal.DRIVER_SEEN.clear()
        portal._audit_cleared.clear()
        self.depots = {d["name"]: d["id"] for d in portal.query_all("SELECT id, name FROM depots")}
        self.groups = {g["name"]: g["id"] for g in portal.group_options()}
        self.drivers = {name: self.add_driver(name, depot) for name, depot in [
            ("Clara Clandeboye", "Clandeboye"), ("Ash Burton", "Ashburton"), ("Kay Kauri", "Kauri"), ("Nora Nodepot", None),
        ]}
        self.dispatch = self.client_for("demo_dispatch", "dispatch123")

    def tearDown(self):
        portal.DRIVER_SEEN.clear()
        super().tearDown()

    def client_for(self, username, password):
        client = portal.app.test_client()
        client.post("/login", data={"username": username, "password": password})
        return client

    def add_driver(self, name, depot):
        return portal.execute(
            "INSERT INTO users (username, display_name, password_hash, role, active, created_at, home_depot_id) VALUES (?, ?, 'x', 'driver', 1, ?, ?)",
            (name.split()[0].lower(), name, portal.now_iso(), self.depots.get(depot)),
        )

    def board(self, *regions, client=None, **headers):
        return (client or self.dispatch).get("/dispatch", query_string=[("group_id", self.groups[r]) for r in regions], headers=headers)

    def messages(self, query="", client=None):
        page = (client or self.dispatch).get("/dispatch/messages" + query).get_data(as_text=True)
        listed = {name for name, i in self.drivers.items() if f'name="driver_user_id" value="{i}"' in page}
        return page, listed

    def test_picker_follows_the_board(self):
        self.board("Clandeboye")
        page, listed = self.messages()
        self.assertEqual(listed, {"Clara Clandeboye", "Ash Burton"})  # Ashburton is in the Clandeboye region
        self.assertIn("My board: Clandeboye", page)
        self.assertIn("Look in all regions", page)
        self.assertEqual(self.messages("?regions=all")[1], set(self.drivers))
        self.assertEqual(self.messages()[1], {"Clara Clandeboye", "Ash Burton"})  # back to the board next time
        self.board("Clandeboye", "Lower South/Upper North")
        self.assertEqual(self.messages()[1], {"Clara Clandeboye", "Ash Burton", "Kay Kauri"})

    def test_a_board_showing_everything_shows_everyone(self):
        self.board()
        page, listed = self.messages()
        self.assertEqual(listed, set(self.drivers))
        self.assertNotIn("My board:", page)

    def test_the_boards_link_names_its_regions(self):
        darfield = self.board("Darfield").get_data(as_text=True)
        self.board("Clandeboye")  # a second board, opened later in another tab
        self.assertIn(f'href="/dispatch/messages?group_id={self.groups["Darfield"]}"', darfield)
        page, listed = self.messages(f"?group_id={self.groups['Darfield']}")
        self.assertEqual(listed, set())
        self.assertIn("My board: Darfield", page)
        all_link = page.split('class="segmented region-switch"')[1].split("</nav>")[0].split('href="')[2].split('"')[0]
        self.assertIn("regions=all", all_link)
        self.assertIn(f"group_id={self.groups['Darfield']}", all_link)  # so switching back returns to Darfield

    def test_a_boards_own_refresh_does_not_change_the_regions(self):
        self.board("Clandeboye")
        self.board("Darfield", **{"X-Requested-With": "dispatch-refresh"})
        self.assertIn("My board: Clandeboye", self.messages()[0])

    def test_running_from_a_depot_here_counts(self):
        portal.DRIVER_SEEN[self.drivers["Kay Kauri"]] = {"at": time.time() - 3600, "truck": "T9", "depot": "Clandeboye"}
        portal.DRIVER_SEEN[self.drivers["Nora Nodepot"]] = {"at": time.time() - 20 * 3600, "truck": "T8", "depot": "Clandeboye"}  # an old shift
        self.board("Clandeboye")
        self.dispatch.post("/dispatch/messages", data={"driver_user_id": self.drivers["Kay Kauri"], "body": "Up from Kauri"})
        page, listed = self.messages()
        self.assertEqual(listed, {"Clara Clandeboye", "Ash Burton", "Kay Kauri"})
        self.assertIn("Up from Kauri", page)

    def test_a_driver_picked_elsewhere_is_still_listed(self):
        self.board("Clandeboye")
        page, listed = self.messages(f"?driver={self.drivers['Kay Kauri']}")
        self.assertIn("Kay Kauri", listed)
        self.assertNotIn("Nora Nodepot", listed)

    def test_sent_list_follows_the_board(self):
        self.board("Clandeboye")
        page = self.messages("?regions=all")[0]
        self.assertIn('name="return_to" value="/dispatch/messages?regions=all"', page)
        for name, body in [("Clara Clandeboye", "Hello Clara"), ("Kay Kauri", "Hello Kay"), ("Nora Nodepot", "Hello Nora")]:
            response = self.dispatch.post("/dispatch/messages", data={"driver_user_id": self.drivers[name], "body": body, "return_to": "/dispatch/messages?regions=all"})
            self.assertTrue(response.headers["Location"].endswith("/dispatch/messages?regions=all"))
        page = self.messages()[0]
        self.assertIn("Hello Clara", page)
        self.assertNotIn("Hello Kay", page)
        self.assertNotIn("Hello Nora", page)
        page = self.messages("?regions=all")[0]
        for body in ("Hello Clara", "Hello Kay", "Hello Nora"):
            self.assertIn(body, page)

    def test_default_regions_apply_before_the_board_is_opened(self):
        user_id = portal.query_one("SELECT id FROM users WHERE username = 'demo_dispatch'")["id"]
        portal.execute("INSERT INTO dispatch_preferences (user_id, dispatcher_group_id) VALUES (?, ?)", (user_id, self.groups["Darfield"]))
        self.assertIn("My board: Darfield", self.messages()[0])
        desk = portal.query_one("SELECT id FROM desk_profiles WHERE name = 'Central South'")["id"]
        portal.execute("UPDATE users SET default_desk_profile_id = ? WHERE id = ?", (desk, user_id))
        self.assertIn("My board: Darfield, Clandeboye", self.messages()[0])
        self.assertEqual(self.messages()[1], {"Clara Clandeboye", "Ash Burton"})

    def test_a_deleted_region_is_forgotten(self):
        self.board("Darfield")
        portal.execute("DELETE FROM dispatcher_groups WHERE name = 'Darfield'")
        page, listed = self.messages()
        self.assertEqual(listed, set(self.drivers))
        self.assertNotIn("My board:", page)

    def test_audit_log_follows_the_board(self):
        for name, depot, note in [("Sam", "Clandeboye", "from the south"), ("Tom", "Kauri", "from the north")]:
            driver = self.client_for("demo_driver", "driver123")
            driver.post("/driver/profile", data={"driver_name": name, "truck_number": "T1", "depot_id": self.depots[depot]})
            rt = portal.query_one("SELECT id FROM request_types WHERE label = 'Call Me Back'")["id"]
            driver.post("/driver/request", data={"request_type_id": rt, "note": note}, headers={"X-Requested-With": "fetch"})
        self.dispatch.post("/dispatch/messages", data={"driver_user_id": self.drivers["Kay Kauri"], "body": "Message for Kay"})
        self.client_for("admin", "admin123").post("/audit-log/keep", data={"days": "40"})

        def log(query=""):
            page = self.dispatch.get("/audit-log" + query).get_data(as_text=True)
            return page, [text for text in ("from the south", "from the north", "Message for Kay", "From 30 days") if text in page]

        self.board("Clandeboye")
        page, found = log()
        self.assertEqual(found, ["from the south", "From 30 days"])  # a line about no region always shows
        self.assertIn("My board: Clandeboye", page)
        self.assertIn("/audit-log?regions=all", page)
        self.assertEqual(len(log("?regions=all")[1]), 4)
        page, found = log("?regions=all&show=in&q=from")
        self.assertEqual(found, ["from the south", "from the north"])
        self.assertIn('<input type="hidden" name="regions" value="all">', page)  # Find keeps All regions
        self.assertIn("/audit-log?show=out&amp;q=from&amp;regions=all", page)
        page, found = log("?q=north")
        self.assertEqual(found, [])
        self.assertIn('Try <a href="/audit-log?regions=all">showing everything</a>', page)
        self.board("Lower South/Upper North")
        self.assertEqual(log()[1], ["from the north", "Message for Kay", "From 30 days"])
        # Older lines keep the old name when a region is renamed; the depot still places them.
        portal.execute("UPDATE dispatcher_groups SET name = 'The North' WHERE name = 'Lower South/Upper North'")
        self.assertEqual(log()[1], ["from the north", "Message for Kay", "From 30 days"])
        self.dispatch.get("/dispatch?regions=all")
        self.assertEqual(len(log()[1]), 4)

    def test_depot_users_have_no_board(self):
        admin = self.client_for("admin", "admin123")
        admin.post("/admin/users/create", data={"username": "depot1", "display_name": "Dee", "password": "pass123", "role": "depot"})
        user_id = portal.query_one("SELECT id FROM users WHERE username = 'depot1'")["id"]
        portal.execute("UPDATE users SET must_change_password = 0 WHERE id = ?", (user_id,))
        admin.post(f"/admin/users/{user_id}/depots", data={"depot_id": [self.depots["Kauri"]]})
        page, listed = self.messages("?regions=all", client=self.client_for("depot1", "pass123"))
        self.assertEqual(listed, {"Kay Kauri"})  # asking for all regions doesn't widen what a depot sees
        self.assertNotIn("region-switch\"", page)

    def test_long_lists_start_closed(self):
        page = self.client_for("admin", "admin123").get("/admin").get_data(as_text=True)
        lists = page.split('<details class="people-group" ')[1:]
        self.assertEqual(len(lists), 6)  # admins, dispatchers, three depots, no home depot
        for part in lists:
            self.assertNotIn("open", part.split(">")[0])
        self.assertIn("Drivers · Ashburton", page)
        page = self.dispatch.get("/dispatch/drivers").get_data(as_text=True)
        lists = page.split('<details class="roster-group" ')[1:]
        self.assertEqual(len(lists), 3)
        for part in lists:
            self.assertNotIn("open", part.split(">")[0])


class TypedTextIsSafeTest(PortalTestCase):
    """Whatever people type is shown as plain text and never runs as code."""

    def test_code_in_names_notes_and_messages_is_only_text(self):
        bad = "<img src=x onerror=MARK>"

        def client_for(username, password):
            client = portal.app.test_client()
            client.post("/login", data={"username": username, "password": password})
            return client

        driver, dispatch, admin = client_for("demo_driver", "driver123"), client_for("demo_dispatch", "dispatch123"), client_for("admin", "admin123")
        depot = portal.query_one("SELECT id FROM depots ORDER BY id")["id"]
        portal.execute("UPDATE dispatcher_groups SET name = ? WHERE id = (SELECT dispatcher_group_id FROM depots WHERE id = ?)", (bad + "region", depot))
        region = portal.query_one("SELECT id FROM dispatcher_groups WHERE name = ?", (bad + "region",))["id"]
        driver.post("/driver/profile", data={"driver_name": bad, "truck_number": bad, "depot_id": depot, "remember_defaults": "on"})
        call_me = portal.query_one("SELECT id FROM request_types WHERE label = 'Call Me Back'")["id"]
        driver.post("/driver/request", data={"request_type_id": call_me, "note": bad}, headers={"X-Requested-With": "fetch"})
        request_id = portal.query_one("SELECT id FROM driver_requests")["id"]
        driver_id = portal.query_one("SELECT id FROM users WHERE username = 'demo_driver'")["id"]
        dispatch.post(f"/dispatch/request/{request_id}/acknowledge", data={"comment": bad})
        for _ in range(2):
            dispatch.post("/dispatch/messages", data={"driver_user_id": driver_id, "body": bad})
        driver.post(f"/driver/messages/{portal.query_one('SELECT MIN(id) AS id FROM driver_messages')['id']}/ack")
        dispatch.get(f"/dispatch?group_id={region}")
        pages = {
            "messages": dispatch.get("/dispatch/messages").get_data(as_text=True),
            "drivers": dispatch.get("/dispatch/drivers").get_data(as_text=True),
            "board": dispatch.get("/dispatch?regions=all").get_data(as_text=True),
            "log": dispatch.get("/audit-log").get_data(as_text=True),
            "admin": admin.get("/admin").get_data(as_text=True),
            "driver": driver.get("/driver").get_data(as_text=True),
            "driver refresh": " ".join(v for k, v in driver.get("/api/driver/requests").get_json().items() if k.endswith("_html")),
        }
        for name, page in pages.items():
            self.assertIn("&lt;img src=x onerror=MARK&gt;", page, name)
            self.assertNotIn(bad, page, name)
            self.assertNotIn("&amp;lt;", page, name)  # and it isn't made safe twice, which would look wrong


class BoardKeepsRegionsTest(PortalTestCase):
    """Leaving the board and coming back shows the same regions."""

    def setUp(self):
        super().setUp()
        self.groups = {g["name"]: g["id"] for g in portal.group_options()}
        self.dispatch, self.admin = self.login("demo_dispatch", "dispatch123"), self.login("admin", "admin123")
        self.desk = portal.query_one("SELECT id FROM desk_profiles WHERE name = 'Central South'")["id"]
        self.admin_id = portal.query_one("SELECT id FROM users WHERE username = 'admin'")["id"]

    def login(self, username, password):
        client = portal.app.test_client()
        client.post("/login", data={"username": username, "password": password})
        return client

    def showing(self, client, path="/dispatch", **kwargs):
        """The regions a board shows (empty = everything), and its page."""
        response = client.get(path, follow_redirects=True, **kwargs)
        page, self.address = response.get_data(as_text=True), response.request.full_path
        by_id = {str(i): name for name, i in self.groups.items()}
        filters = page.split('id="desk-profile-select"')[1].split("Filter</button>")[0]
        return {by_id[part.split('value="')[1].split('"')[0]] for part in filters.split('name="group_id"')[1:] if "checked>" in part}, page

    def pick(self, client, *names):
        return self.showing(client, "/dispatch?" + "&".join(f"group_id={self.groups[n]}" for n in names))[0]

    def set_desk(self, desk):
        self.admin.post(f"/admin/users/{self.admin_id}/update", data={"username": "admin", "display_name": "Boss", "role": "admin", "default_desk_profile_id": desk})

    def test_coming_back_keeps_the_regions(self):
        for client in (self.dispatch, self.admin):
            self.assertEqual(self.showing(client)[0], set())
            self.pick(client, "Clandeboye", "Darfield")
            for page in ("/dispatch/messages", "/dispatch/notices", "/dispatch/drivers", "/audit-log"):
                self.assertEqual(client.get(page).status_code, 200)
                self.assertEqual(self.showing(client)[0], {"Clandeboye", "Darfield"}, page)
        self.admin.get("/admin")
        kept, page = self.showing(self.admin)
        self.assertEqual(kept, {"Clandeboye", "Darfield"})
        self.assertIn(f'<option value="{self.desk}" selected>Central South', page)

    def test_only_regions_are_kept(self):
        self.showing(self.dispatch, f"/dispatch?group_id={self.groups['Darfield']}&status=done&search=bob")
        kept, page = self.showing(self.dispatch)
        self.assertEqual(kept, {"Darfield"})
        self.assertIn("Showing: <strong>Darfield</strong>", page)  # a leftover search would hide requests

    def test_everything_is_kept_too(self):
        self.set_desk(self.desk)
        self.assertEqual(self.showing(self.admin)[0], {"Clandeboye", "Darfield"})
        self.assertEqual(self.showing(self.admin, "/dispatch?view=active&profile_id=&status=&depot_id=&search=")[0], set())  # unticked them all
        self.assertEqual(self.showing(self.admin)[0], set())
        self.pick(self.admin, "Te Rapa")
        kept, page = self.showing(self.admin, "/dispatch?regions=all")
        self.assertEqual(kept, set())
        self.assertIn("My usual regions", page)
        self.assertEqual(self.showing(self.admin)[0], set())

    def test_two_open_boards_do_not_change_each_other(self):
        self.pick(self.dispatch, "Clandeboye")
        self.showing(self.dispatch)
        first = self.address
        self.showing(self.dispatch, "/dispatch?regions=all&view=full")
        everything = self.address
        self.pick(self.dispatch, "Te Rapa")
        refresh = {"X-Requested-With": "dispatch-refresh"}
        self.assertEqual(self.showing(self.dispatch, first, headers=refresh)[0], {"Clandeboye"})
        self.assertEqual(self.showing(self.dispatch, everything, headers=refresh)[0], set())
        self.assertEqual(self.showing(self.dispatch)[0], {"Te Rapa"})
        messages = self.dispatch.get(f"/dispatch/messages?group_id={self.groups['Clandeboye']}").get_data(as_text=True)
        self.assertIn(f'href="/dispatch?group_id={self.groups["Clandeboye"]}">Back to board', messages)

    def test_the_board_opens_at_the_address_it_refreshes(self):
        """Some work PCs block page scripts from asking for any address but the one that was opened."""
        self.pick(self.dispatch, "Clandeboye")
        response = self.dispatch.get("/dispatch?view=full&status=new&search=a%26b&_external=1")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], f"/dispatch?view=full&status=new&search=a%26b&group_id={self.groups['Clandeboye']}")
        response = self.dispatch.get(response.headers["Location"])
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertIn("await fetch(window.location.href, options)", page)
        for changes_the_address in ("replaceState", "pushState"):
            self.assertNotIn(changes_the_address, page)
        refresh = {"X-Requested-With": "dispatch-refresh"}
        self.assertEqual(self.dispatch.get("/dispatch", headers=refresh).status_code, 200)  # boards opened before this
        self.dispatch.get("/logout")
        self.assertEqual(self.dispatch.get("/dispatch?regions=all", headers=refresh).headers["Location"], "/login")

    def test_an_admin_can_have_a_usual_desk(self):
        self.assertIn('data-for-role="dispatch admin"', self.admin.get("/admin").get_data(as_text=True))
        self.pick(self.admin, "Te Rapa")
        self.set_desk(self.desk)
        self.assertEqual(self.showing(self.admin)[0], {"Clandeboye", "Darfield"})  # straight away
        self.pick(self.admin, "Te Rapa")
        self.assertEqual(self.showing(self.admin)[0], {"Te Rapa"})  # and it doesn't get in the way
        fresh = self.login("admin", "admin123")
        self.assertIn("My board: Darfield, Clandeboye", fresh.get("/dispatch/messages").get_data(as_text=True))
        self.assertEqual(self.showing(fresh)[0], {"Clandeboye", "Darfield"})
        self.set_desk("")
        self.assertEqual(self.showing(self.login("admin", "admin123"))[0], set())

    def test_saving_usual_regions_on_the_board(self):
        self.set_desk(self.desk)
        response = self.admin.post("/dispatch/preferences", data={"group_id": [self.groups["Te Rapa"], 9999]})
        self.assertEqual(self.showing(self.admin, response.headers["Location"])[0], {"Te Rapa"})
        self.assertEqual(self.showing(self.login("admin", "admin123"))[0], {"Te Rapa"})  # the latest choice wins
        self.set_desk(self.desk)
        self.assertEqual(self.showing(self.login("admin", "admin123"))[0], {"Clandeboye", "Darfield"})
        driver = self.login("demo_driver", "driver123")
        driver.post("/dispatch/preferences", data={"group_id": self.groups["Te Rapa"]})
        self.assertEqual(len(portal.query_all("SELECT * FROM dispatch_preferences")), 1)

    def test_a_tapped_notification_shows_its_region(self):
        self.pick(self.dispatch, "Clandeboye")
        with portal.app.test_request_context():
            links = {name: portal.board_alert_url(name) for name in ("Clandeboye", "Te Rapa", None)}
        self.assertEqual(self.showing(self.dispatch, links["Clandeboye"])[0], {"Clandeboye"})
        self.assertEqual(self.showing(self.dispatch, links[None])[0], {"Clandeboye"})
        self.assertEqual(self.showing(self.dispatch, links["Te Rapa"])[0], {"Clandeboye", "Te Rapa"})
        self.showing(self.dispatch, "/dispatch?regions=all")
        self.assertEqual(self.showing(self.dispatch, links["Te Rapa"])[0], set())

    def test_a_phone_starts_its_shift_with_the_regions_confirmed(self):
        both = {"group_id": [self.groups["Clandeboye"], self.groups["Darfield"]]}
        self.dispatch.post("/dispatch/start", data=both)
        self.assertEqual(self.showing(self.dispatch)[0], {"Clandeboye", "Darfield"})
        self.pick(self.dispatch, "Darfield")
        self.assertEqual(self.showing(self.dispatch)[0], {"Darfield"})
        self.dispatch.post("/dispatch/start", data=both)
        self.assertEqual(self.showing(self.dispatch)[0], {"Clandeboye", "Darfield"})

    def test_a_deleted_region_is_dropped(self):
        self.pick(self.dispatch, "Te Rapa")
        portal.execute("UPDATE dispatcher_groups SET active = 0 WHERE name = 'Te Rapa'")
        self.assertEqual(self.showing(self.dispatch)[0], set())
        self.assertEqual(self.showing(self.dispatch, "/dispatch?group_id=abc&profile_id=x&also=y")[0], set())


class NotifyRegionsTest(PortalTestCase):
    """The PC notifications box starts with the regions on the board ticked."""

    def setUp(self):
        super().setUp()
        self.groups = {g["name"]: g["id"] for g in portal.group_options()}
        self.dispatch = portal.app.test_client()
        self.dispatch.post("/login", data={"username": "demo_dispatch", "password": "dispatch123"})

    def ticked(self, **query):
        page = self.dispatch.get("/dispatch", query_string=query, follow_redirects=True).get_data(as_text=True)
        box = page.split('id="pc-push-regions"')[1].split('id="pc-push-sound"')[0]
        names = {part.split('data-name="')[1].split('"')[0] for part in box.split("<label")[1:-1] if " checked>" in part}
        return page, names

    def test_ticks_the_boards_regions(self):
        self.assertEqual(self.ticked(group_id=self.groups["Clandeboye"])[1], {"Clandeboye"})
        page, names = self.ticked(group_id=[self.groups["Clandeboye"], self.groups["Darfield"]])
        self.assertEqual(names, {"Clandeboye", "Darfield"})
        self.assertIn("The regions on your board are ticked", page)

    def test_ticks_every_region_on_a_desk(self):
        desk = portal.execute("INSERT INTO desk_profiles (name, active) VALUES ('My desk', 1)")
        for name in ("Clandeboye", "Darfield"):
            portal.execute("INSERT INTO desk_profile_groups (desk_profile_id, dispatcher_group_id) VALUES (?, ?)", (desk, self.groups[name]))
        self.assertEqual(self.ticked(profile_id=desk)[1], {"Clandeboye", "Darfield"})

    def test_the_board_wins_over_what_was_ticked_last_time(self):
        self.dispatch.post("/dispatch/start", data={"group_id": self.groups["Darfield"]})
        self.dispatch.post("/dispatch/off-duty")
        self.assertEqual(self.ticked(group_id=self.groups["Clandeboye"])[1], {"Clandeboye"})

    def test_a_board_showing_everything_uses_the_usual_regions(self):
        admin = portal.app.test_client()
        admin.post("/login", data={"username": "admin", "password": "admin123"})
        self.dispatch = admin
        page, names = self.ticked()
        self.assertEqual(names, set())
        self.assertIn("Which regions should this computer notify you about?", page)
        self.assertIn("const BOARD = [];", page)


class InstallGuideTest(PortalTestCase):
    def test_install_guide_is_public_and_linked_from_login(self):
        client = portal.app.test_client()
        page = client.get("/install")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Add to Home Screen", page.data)
        self.assertIn(b"Install app", page.data)
        self.assertIn(b'href="/install"', client.get("/login").data)

class HealthCheckTest(unittest.TestCase):
    def test_health_page_is_quick_and_skips_the_database(self):
        calls = []
        original = portal.init_db
        portal.app.config.update(TESTING=True, _DB_READY_FOR=None)
        portal.init_db = lambda: calls.append("init")
        try:
            response = portal.app.test_client().get("/health")
        finally:
            portal.init_db = original
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"ok")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(calls, [], "the health check must not start the database")

class RestartPersistenceTest(PortalTestCase):
    """Data must survive an app restart now that the database is permanent."""

    def test_restart_keeps_admin_changes(self):
        portal.execute("DELETE FROM users WHERE username = ?", ("demo_driver",))
        portal.execute(
            "UPDATE request_types SET button_color = ?, active = 0 WHERE label = ?",
            ("#123456", "CIPs"),
        )
        portal.app.config.pop("_DB_READY_FOR", None)
        portal.init_db()  # what happens on every restart / redeploy

        self.assertIsNone(portal.query_one("SELECT id FROM users WHERE username = 'demo_driver'"))
        cip = portal.query_one("SELECT button_color, active FROM request_types WHERE label = 'CIPs'")
        self.assertEqual(cip["button_color"], "#123456")
        self.assertEqual(cip["active"], 0)

    def test_new_rows_get_ids(self):
        new_id = portal.execute(
            "INSERT INTO dispatcher_groups (name, sort_order) VALUES (?, ?)", ("Id Check", 5)
        )
        row = portal.query_one("SELECT name FROM dispatcher_groups WHERE id = ?", (new_id,))
        self.assertEqual(row["name"], "Id Check")


class PostgresTranslationTest(unittest.TestCase):
    def test_translates_sqlite_sql(self):
        sql = portal.to_postgres_sql(
            "INSERT OR IGNORE INTO user_depots (user_id, depot_id) VALUES (?, ?)"
        )
        self.assertEqual(
            sql, "INSERT INTO user_depots (user_id, depot_id) VALUES (%s, %s) ON CONFLICT DO NOTHING"
        )
        self.assertTrue(
            portal.to_postgres_sql("INSERT INTO users (username) VALUES (?)").endswith("RETURNING id")
        )
        self.assertIn("ILIKE", portal.to_postgres_sql("SELECT 1 WHERE note LIKE ?"))
        self.assertEqual(
            portal.to_postgres_sql("SELECT 1 WHERE body LIKE ? ESCAPE '!'"), "SELECT 1 WHERE body ILIKE %s ESCAPE '!'"
        )


@unittest.skipUnless(TEST_DATABASE_URL, "needs TEST_DATABASE_URL (Postgres)")
class StarterImportTest(unittest.TestCase):
    def test_fresh_postgres_gets_starter_data(self):
        reset_postgres(TEST_DATABASE_URL)
        portal.app.config.update(
            TESTING=True, DATABASE_URL=TEST_DATABASE_URL, IMPORT_STARTER_DATA=True
        )
        portal.app.config.pop("_DB_READY_FOR", None)
        portal.init_db()
        starter = sqlite3.connect(portal.LOCAL_DB)
        try:
            for table in ("users", "depots", "request_types", "driver_requests"):
                expected = starter.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                actual = portal.query_one(f"SELECT COUNT(*) AS count FROM {table}")["count"]
                self.assertEqual(actual, expected, table)
        finally:
            starter.close()
        # New rows must not collide with copied ids.
        portal.execute("INSERT INTO depots (name, sort_order) VALUES (?, ?)", ("After Import", 1))


if __name__ == "__main__":
    unittest.main()
