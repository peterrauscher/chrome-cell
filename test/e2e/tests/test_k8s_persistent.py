"""A persistent pool keeps each cell's profile on its volume across sessions."""

from __future__ import annotations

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


def test_profile_survives_recycling(
    k8s: K8sStack,
    gateway_for: Callable[[str], Gateway],
    playwright: Playwright,
    idle_timeout: float,
) -> None:
    """Cookies and localStorage survive release and re-acquire, though the pod is new"""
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
    gw.release(session["id"])

    # Release deletes the pod; the operator recreates it on the same claim.
    until(
        lambda: (
            (p := kube.pod(cell)) is not None
            and p["metadata"]["uid"] != first_uid
            and gw.cell_state(cell) == "idle"
        ),
        timeout=idle_timeout,
        what=f"{cell} to come back as a new pod",
    )
    again = gw.acquire(cell=cell)
    browser = playwright.chromium.connect_over_cdp(again["cdpUrl"], headers=gw.auth)
    try:
        assert read_state(browser.contexts[0].new_page()) == {"cookie": value, "storage": value}
    finally:
        browser.close()
    gw.release(again["id"])
    kube.settle(POOL, 1, timeout=idle_timeout)
