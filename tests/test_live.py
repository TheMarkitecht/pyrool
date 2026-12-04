"""Live API tests for pyrool.

Run only when PYROOL_LIVE=1; they sign in through the browser on first use
(same credential file as Node tools) and call the real Rool API.

    PYROOL_LIVE=1 python3 -m unittest discover -s tests -v

Optional: PYROOL_TEST_MACHINE=<machine id> pins the machine exercised;
otherwise the first machine in the account list is used.
"""

import os
import unittest

from pyrool import NodeAuth, RoolClient

LIVE = os.environ.get("PYROOL_LIVE") == "1"


def setUpModule():
    global auth, client
    if not LIVE:
        return
    auth = NodeAuth()
    if not auth.is_authenticated():
        print("\nNo Rool session; a browser window will open for sign-in...", flush=True)
        auth.login("pyrool live tests")
    client = RoolClient(get_tokens=auth.get_tokens, app_name="pyrool-tests")


@unittest.skipUnless(LIVE, "set PYROOL_LIVE=1 to run live API tests")
class TestLive(unittest.TestCase):
    def test_session(self):
        session = client.get_session()
        self.assertIn("user", session)
        self.assertIn("machines", session)
        self.assertTrue(session["user"].get("id"))

    def test_user(self):
        user = client.get_user()
        self.assertTrue(user.get("id"))
        self.assertIn("@", user.get("email") or "")

    def test_list_machines(self):
        machines = client.list_machines()
        rows = machines.get("machines", machines) if isinstance(machines, dict) else machines
        self.assertIsInstance(rows, list)
        self.assertTrue(rows, "no machines visible to this account")
        ids = [m["id"] for m in rows]
        self.assertEqual(len(ids), len(set(ids)))

    def test_machine_get(self):
        machines = client.list_machines()
        rows = machines.get("machines", machines) if isinstance(machines, dict) else machines
        machine_id = os.environ.get("PYROOL_TEST_MACHINE") or rows[0]["id"]
        summary = client.machine(machine_id).get()
        self.assertEqual(summary.get("id"), machine_id)
        self.assertIn("name", summary)

    def test_agents_list_includes_rool(self):
        machines = client.list_machines()
        rows = machines.get("machines", machines) if isinstance(machines, dict) else machines
        machine_id = os.environ.get("PYROOL_TEST_MACHINE") or rows[0]["id"]
        agents = client.machine(machine_id).agents.list()
        ids = [a["id"] for a in agents]
        self.assertIn("rool", ids)


if __name__ == "__main__":
    unittest.main()
