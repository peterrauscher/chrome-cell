"""A persistent pool keeps each cell's profile on its volume across sessions, and only callers
that ask for it by name get it."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable

import pytest
from playwright.sync_api import Playwright

from support.gateway import Gateway
from support.pages import read_state, store_state
from support.stack import K8sStack
from support.wait import until

pytestmark = pytest.mark.k8s

POOL = "persistent"  # one cell with a 1Gi profile volume
# The ephemeral pools and how many cells each can lease at most (elastic is autoscaled to 3).
EPHEMERAL = {"basic": 2, "elastic": 3}
SETTLE = 240


def test_profile_survives_recycling(
    k8s: K8sStack,
    gateway_for: Callable[[str], Gateway],
    playwright: Playwright,
    idle_timeout: float,
    measure,
) -> None:
    """A released persistent cell comes back under its name as a new pod, with its cookies and
    localStorage intact"""
    kube = k8s.kube
    gw = gateway_for(POOL)
    (pod,) = kube.settle(POOL, 1, timeout=idle_timeout)
    cell, first_uid = pod["metadata"]["name"], pod["metadata"]["uid"]
    claims = [v["persistentVolumeClaim"]["claimName"] for v in pod["spec"]["volumes"]
              if "persistentVolumeClaim" in v]  # fmt: skip
    assert claims == [f"config-{cell}"]

    value = uuid.uuid4().hex
    session = gw.acquire(cell=cell)
    browser = playwright.chromium.connect_over_cdp(session["cdpUrl"], headers=gw.auth)
    try:
        store_state(browser.contexts[0].new_page(), value)
    finally:
        browser.close()
    released = time.monotonic()
    gw.release(session["id"])

    # Release deletes the pod; the operator recreates it under the same ordinal and claim.
    until(
        lambda: (
            (p := kube.pod(cell)) is not None
            and p["metadata"]["uid"] != first_uid
            and gw.cell_state(cell) == "idle"
        ),
        timeout=idle_timeout,
        what=f"{cell} to come back as a new pod",
    )
    measure("persistent_recycle_seconds", time.monotonic() - released, "s",
            note="release until the same cell is idle again on its volume")  # fmt: skip
    again = gw.acquire(cell=cell)
    browser = playwright.chromium.connect_over_cdp(again["cdpUrl"], headers=gw.auth)
    try:
        assert read_state(browser.contexts[0].new_page()) == {"cookie": value, "storage": value}
    finally:
        browser.close()
    gw.release(again["id"])
    kube.settle(POOL, 1, timeout=idle_timeout)


def test_unscoped_acquires_skip_persistent_cells(
    k8s: K8sStack, gateway_for: Callable[[str], Gateway]
) -> None:
    """An acquire naming no pool or cell never gets a persistent cell, even when it is the only
    idle one; naming the pool does"""
    kube = k8s.kube
    persistent = gateway_for(POOL)
    (pod,) = kube.settle(POOL, 1, timeout=SETTLE)
    kube.settle("basic", EPHEMERAL["basic"], timeout=SETTLE)
    kube.settle("elastic", 1, timeout=SETTLE)
    (cell,) = persistent.cells()
    assert (cell["name"], cell["profile"], cell["state"]) == (
        pod["metadata"]["name"],
        "persistent",
        "idle",
    )

    # Lease every ephemeral cell there can be; the autoscaled pool grows while we wait.
    for pool, most in EPHEMERAL.items():
        client = gateway_for(pool)
        for _ in range(most):
            client.acquire(wait=SETTLE)
        assert all(c["profile"] == "ephemeral" for c in client.cells())

    refused = persistent.try_acquire(pool=None)
    assert refused.status_code == 503, refused.text
    error = refused.json()["error"]
    assert error["code"] == "no_capacity"
    assert error["message"].endswith("persistent pools must be requested by name"), error
    assert persistent.cell(cell["name"])["state"] == "idle"

    named = persistent.acquire()
    assert (named["cell"], named["pool"]) == (cell["name"], POOL)
