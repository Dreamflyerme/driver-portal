import os
import sqlite3
import tempfile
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
        self.assertIn(b"Driver flows", response.data)
        self.assertIn(b"Dispatcher desk profiles", response.data)
        split = portal.query_one(
            "SELECT form_schema FROM request_types WHERE label = 'Split has been cleared'"
        )
        self.assertIsNotNone(split)
        self.assertIn('"receipt_mode": "none"', split["form_schema"])
        cip = portal.query_one("SELECT id FROM request_types WHERE label = 'CIPs'")
        editor = self.client.get(f"/admin/request-types/{cip['id']}/edit")
        self.assertIn(b"Edit driver option", editor.data)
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
        dispatch_page = self.client.get("/dispatch")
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
            f"/dispatch/request/{request_row['id']}/delete",
            follow_redirects=True,
        )
        still_there = portal.query_one("SELECT id FROM driver_requests WHERE id = ?", (request_row["id"],))
        self.assertIsNotNone(still_there)
        self.client.post(
            f"/dispatch/request/{request_row['id']}/complete",
            data={"comment": "Done"},
            follow_redirects=True,
        )
        completed = portal.query_one("SELECT status FROM driver_requests WHERE id = ?", (request_row["id"],))
        self.assertEqual(completed["status"], "done")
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
            self.assertEqual(self.client.get(icon["src"]).status_code, 200, icon["src"])
        worker = self.client.get("/sw.js")
        self.assertEqual(worker.status_code, 200)
        self.assertIn("javascript", worker.headers["Content-Type"])
        self.assertIn(b"No connection", self.client.get("/offline").data)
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
        board = self.client.get("/dispatch?view=full").data
        self.assertIn(b'class="row-more"', board)
        self.assertIn(b'id="queue-menu-note"', board)
        self.assertIn(b'id="dispatch-filters"', board)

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
