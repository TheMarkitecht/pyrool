"""Shared helpers for the live test classes (run with PYROOL_LIVE=1).

resolve_machine_id() implements the machine pin: PYROOL_TEST_MACHINE
wins, else the first machine in the account list. Machine ids are
case-sensitive, and the all-lowercase misreading of a mixed-case id has
cost operators whole test runs twice now - so when the pin matches no
id exactly but does match case-insensitively, resolve_machine_id prints
a "did you mean" warning before any test runs.
"""

import os


LIVE = os.environ.get("PYROOL_LIVE") == "1"

_warned = False


def rows_of(machines):
    """Normalize a list_machines payload to a list of machine dicts."""
    return (machines.get("machines", machines)
            if isinstance(machines, dict) else machines)


async def resolve_machine_id(client):
    """Return the pinned machine id, warning once on a case-insensitive
    near-miss; without a pin, return the first machine's id."""
    global _warned
    rows = rows_of(await client.list_machines())
    pin = os.environ.get("PYROOL_TEST_MACHINE")
    if pin:
        ids = [m.get("id") for m in rows if isinstance(m, dict)]
        if pin not in ids:
            ci = [i for i in ids if isinstance(i, str)
                  and i.lower() == pin.lower()]
            hint = (f"; did you mean '{ci[0]}'?" if ci
                    else "; no case-insensitive match either")
            if not _warned:
                print(f"\nWARNING: PYROOL_TEST_MACHINE={pin!r} does not "
                      f"match any machine id{hint}", flush=True)
                _warned = True
        return pin
    if not rows:
        raise RuntimeError("no machines visible to this account")
    return rows[0]["id"]


async def live_client(case, app_name="pyrool-tests"):
    """Sign in (browser on first use) and return an authenticated
    RoolClient with close() registered via case.addAsyncCleanup, so the
    session is closed even when a test errors out - closing in
    asyncTearDown leaks sockets on error paths instead."""
    from pyrool import NodeAuth, RoolClient
    auth = NodeAuth()
    if not auth.is_authenticated():
        print("\nNo Rool session; a browser window will open for "
              "sign-in...", flush=True)
        await auth.login("pyrool live tests")
    client = RoolClient(get_tokens=auth.get_tokens, app_name=app_name)
    case.addAsyncCleanup(client.close)
    return client
