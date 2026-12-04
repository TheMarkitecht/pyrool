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


@unittest.skipUnless(LIVE, "set PYROOL_LIVE=1 to run live API tests")
class TestLive(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        auth = NodeAuth()
        if not auth.is_authenticated():
            print("\nNo Rool session; a browser window will open for sign-in...",
                  flush=True)
            await auth.login("pyrool live tests")
        self.client = RoolClient(get_tokens=auth.get_tokens,
                                 app_name="pyrool-tests")

    async def asyncTearDown(self):
        await self.client.close()

    async def _machine_rows(self):
        machines = await self.client.list_machines()
        return (machines.get("machines", machines)
                if isinstance(machines, dict) else machines)

    async def test_session(self):
        session = await self.client.get_session()
        self.assertIn("user", session)
        self.assertIn("machines", session)
        self.assertTrue(session["user"].get("id"))

    async def test_user(self):
        user = await self.client.get_user()
        self.assertTrue(user.get("id"))
        self.assertIn("@", user.get("email") or "")

    async def test_list_machines(self):
        rows = await self._machine_rows()
        self.assertIsInstance(rows, list)
        self.assertTrue(rows, "no machines visible to this account")
        ids = [m["id"] for m in rows]
        self.assertEqual(len(ids), len(set(ids)))

    async def test_machine_get(self):
        rows = await self._machine_rows()
        machine_id = os.environ.get("PYROOL_TEST_MACHINE") or rows[0]["id"]
        summary = await self.client.machine(machine_id).get()
        self.assertEqual(summary.get("id"), machine_id)
        self.assertIn("name", summary)

    async def test_agents_list_includes_rool(self):
        rows = await self._machine_rows()
        machine_id = os.environ.get("PYROOL_TEST_MACHINE") or rows[0]["id"]
        agents = await self.client.machine(machine_id).agents.list()
        ids = [a["id"] for a in agents]
        self.assertIn("rool", ids)


if __name__ == "__main__":
    unittest.main()
