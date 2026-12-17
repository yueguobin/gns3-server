#
# Copyright (C) 2026 GNS3 Technologies Inc.
#
# This program is free software and is redistributed under the same terms as gns3-server.
# See the LICENSE file for licensing information.
#

"""
Live end-to-end test for the IOL runner container's kernel datapath (pytest
marker ``e2e``): two real iol-xe containers (Cisco CML's iol-runner images,
the real IOS-XE CLI on PID 1 stdio), driven through the controller REST API
and their telnet consoles. The topology is the shared dumbbell spec
(``topologies/iol-docker-dumbbell.yml``) materialized by ``tests/e2e/lab.py``
— the iol-docker kind owns the image pick, the base-config staging, the boot
criterion and the address baseline, so this file is only the scenario: the
API steps under test and their assertions. The guest leg stays the runner's
unix-socket pair — the kernel datapath buys the *link segment*: anchor TAPs,
a per-link Linux bridge, kernel filters, suspend and capture.

* two containers on one compute report ``kernel_datapath`` when the compute's
  uBridge has both the tap module and the swappable bridge TAP leg
  (``ubridge_bridge_tap``); the anchors (``gx`` TAPs) exist from node start,
  before any link — and the per-link bridge enslaves exactly the two of them;
* real ICMP crosses the [unix ↔ TAP] port bridge relay;
* the L2-anchor spec §E.2 silence window with the guests shut — the
  behavioral half of the hardening on an anchor created by uBridge's
  bridge TAP module;
* a ``delay 100`` filter lands as netem on both anchors, RTT grows ~200 ms;
* the classifier spot check on a TAP anchor: ``bpf`` match-drop and the
  eBPF ``frequency_drop`` every-nth mode (the Docker suite runs the full
  matrix on veth host ends);
* suspend admin-downs the anchor and kills the traffic; resume restores;
* link delete releases the port bridge's TAP leg (stop → delete_nio_tap) and
  the anchor survives — re-creating the link swaps the leg back in (the
  c-socket binding never re-binds) and the traffic returns;
* node stop tears the anchors down (uBridge holds their fds — port bridges
  first, then tap delete); a restart recreates the whole wiring from the NIO;
* deleting the project leaves no anchors and no bridges behind.

``test_iol_docker_relay_control`` is the negative control on an isolated
relay-configured instance: the same topology rides unix ↔ UDP through the
uBridge relay (no anchors ever exist) and still pings.

Every checkpoint runs dual-stack: the IOS-XE guests carry a ULA v6 address
next to their v4 one and each checkpoint pings both families — including
the TAP-anchor bpf spot check (the libpcap expression is family-specific:
each drop filter is asserted to kill its own family and leave the other
alive) and the eBPF nth classifier (family-blind, asserted on both).
"""

import re
import time

import pytest

from tests.e2e import harness, lab

pytestmark = pytest.mark.e2e

# Ethernet0/0 of the spec's link — (bay 0, unit 0) of the container's
# 4-port adapter unit
ETH = (0, 0)


def _eth_shutdown(console, shut):
    """Shut/unshut the guest's Ethernet0/0 — the only legitimate speaker on
    the link segment (the IOL instance's own chatter) — for §E.2's silence
    window; the address stays configured and answers once it is back."""
    console.run("conf t")
    console.run("interface Ethernet0/0")
    console.run("shutdown" if shut else "no shutdown")
    console.run("end")


def test_iol_docker_kernel_datapath():
    server = harness.live_server(kernel=True)
    compute = server.compute

    labi = lab.deploy("iol-docker-dumbbell", server, project_name="iol-e2e")
    pid = labi.project_id
    a1 = a2 = None
    try:
        n1_id, n2_id = labi["r1"].node_id, labi["r2"].node_id
        a1 = harness.iol_anchor_name(n1_id, *ETH)
        a2 = harness.iol_anchor_name(n2_id, *ETH)
        r1_v6 = labi["r1"].address(family=6)
        r2_v4 = labi["r2"].address()
        r2_v6 = labi["r2"].address(family=6)

        # The link is created while both containers are stopped: the kernel
        # NIO is bound with no anchors in existence yet and wired by node
        # start (the deferred-wiring path).
        link = labi.link("r1", "r2")
        lid = link["link_id"]
        bridge = harness.link_bridge_name(lid)
        assert link["kernel_datapath"] is True, link
        assert not harness.tap_exists(a1), "anchors must not exist before start"

        print(".. starting containers and waiting for IOS-XE boots")
        labi.start()
        labi.boot()
        c1, c2 = labi["r1"].channel, labi["r2"].channel

        # Kernel objects: anchors exist (born with the node, before the link
        # was ever wired) and the per-link bridge has exactly the two of them.
        assert harness.tap_exists(a1) and harness.tap_exists(a2), (a1, a2)
        assert harness.bridge_members(bridge) == sorted([a1, a2]), harness.bridge_members(bridge)

        # L2-anchor spec §E.1: anchors and the per-link bridge carry no L3
        # identity (skipped on a uBridge without `link l2only`), and both
        # ports are FORWARDING — the silent-failure guard.
        if harness.l2only_supported():
            harness.assert_pure_l2(a1)
            harness.assert_pure_l2(a2)
            harness.assert_pure_l2(bridge)
        else:
            print(".. uBridge without link l2only: skipping the §E.1 assertions")
        harness.assert_forwarding(a1)
        harness.assert_forwarding(a2)

        labi.configure()
        out = c1.run("show ip int brief")
        assert re.search(r"Ethernet0/0\s+10\.1\.1\.1\s+\S+\s+\S+\s+up\s+up", out), out
        out = c1.run("show ipv6 interface brief")
        assert r1_v6.upper() in out.upper(), out  # IOS prints v6 upper-case
        print(".. both routers configured, pinging through the port-bridge swap")
        baseline = labi["r1"].wait_ping(r2_v4)
        assert baseline["success"] == 100, baseline["raw"]
        baseline6 = labi["r1"].wait_ping(r2_v6)
        assert baseline6["success"] == 100, baseline6["raw"]

        # L2-anchor spec §E.2: with the guests shut the anchors and the
        # per-link bridge stay silent for 5 s. These anchors come from
        # uBridge's bridge TAP module (`bridge add_nio_tap`) — the creator
        # whose missing hardening the spec caught live; this is the
        # behavioral half of that guarantee.
        if harness.l2only_supported():
            for console in (c1, c2):
                _eth_shutdown(console, shut=True)
            harness.assert_idle_silence(a1, a2, bridge)
            for console in (c1, c2):
                _eth_shutdown(console, shut=False)
            assert labi["r1"].wait_ping(r2_v4, attempts=5)["success"] == 100
            assert labi["r1"].wait_ping(r2_v6, attempts=5)["success"] == 100

        # delay 100: netem on both anchors (each impairs one direction),
        # one-way ~100 ms => RTT grows by ~200 ms
        compute.call("PUT", f"/projects/{pid}/links/{lid}", {"filters": {"delay": [100]}})
        assert "netem" in harness.qdiscs(a1) and "netem" in harness.qdiscs(a2), (
            harness.qdiscs(a1),
            harness.qdiscs(a2),
        )
        delayed = labi["r1"].wait_ping(r2_v4)
        assert delayed["success"] == 100, delayed["raw"]
        assert delayed["avg"] >= 150, (baseline, delayed)
        delayed6 = labi["r1"].wait_ping(r2_v6)
        assert delayed6["success"] == 100, delayed6["raw"]
        assert delayed6["avg"] >= 150, (baseline6, delayed6)
        compute.call("PUT", f"/projects/{pid}/links/{lid}", {"filters": {}})
        assert "netem" not in harness.qdiscs(a1), harness.qdiscs(a1)
        fast = labi["r1"].wait_ping(r2_v4)
        assert fast["success"] == 100 and fast["avg"] < harness.FAST_RTT_MS, fast
        fast6 = labi["r1"].wait_ping(r2_v6)
        assert fast6["success"] == 100 and fast6["avg"] < harness.FAST_RTT_MS, fast6

        # Classifier spot check on the container's TAP anchor (the Docker
        # suite runs the full matrix on veth host ends): cls_bpf match-drop
        # and the eBPF stateful classifier attach to a tun/tap anchor the
        # same way.
        caps = compute.capabilities()
        tc_caps = (caps or {}).get("ubridge_tc") or {}
        if tc_caps.get("cbpf"):
            print(".. bpf 'icmp' drops v4 ICMP only on the TAP anchor")
            compute.call("PUT", f"/projects/{pid}/links/{lid}", {"filters": {"bpf": ["icmp"]}})
            assert "clsact" in harness.qdiscs(a1) and "clsact" in harness.qdiscs(a2), (
                harness.qdiscs(a1),
                harness.qdiscs(a2),
            )
            blocked = labi["r1"].ping(r2_v4, repeat=4)
            assert blocked["success"] == 0, blocked["raw"]
            v6_alive = labi["r1"].wait_ping(r2_v6)
            assert v6_alive["success"] == 100, v6_alive["raw"]
            print(".. bpf 'icmp6' drops v6 ICMP only on the TAP anchor")
            compute.call("PUT", f"/projects/{pid}/links/{lid}", {"filters": {"bpf": ["icmp6"]}})
            v4_alive = labi["r1"].wait_ping(r2_v4)
            assert v4_alive["success"] == 100, v4_alive["raw"]
            blocked6 = labi["r1"].ping(r2_v6, repeat=4)
            assert blocked6["success"] == 0, blocked6["raw"]
            compute.call("PUT", f"/projects/{pid}/links/{lid}", {"filters": {}})
            assert "clsact" not in harness.qdiscs(a1), harness.qdiscs(a1)
            assert labi["r1"].wait_ping(r2_v4)["success"] == 100
            assert labi["r1"].wait_ping(r2_v6)["success"] == 100
        else:
            print(".. uBridge reports no cbpf: skipping the bpf check")

        modes = tc_caps.get("ebpf_modes") or []
        if "nth" in modes:
            print(".. frequency_drop 3 (eBPF nth) on the TAP anchor")
            compute.call("PUT", f"/projects/{pid}/links/{lid}", {"filters": {"frequency_drop": [3]}})
            nth = labi["r1"].ping(r2_v4, repeat=9)
            loss = 100 - nth["success"]
            print(f"..   {loss} % round-trip loss")
            # the kernel counts per direction: 1 - (2/3)^2 = 55.6 % round trip
            assert 20 <= loss <= 90, nth["raw"]
            nth6 = labi["r1"].ping(r2_v6, repeat=9)
            loss6 = 100 - nth6["success"]
            print(f"..   {loss6} % round-trip loss (v6)")
            assert 20 <= loss6 <= 90, nth6["raw"]
            compute.call("PUT", f"/projects/{pid}/links/{lid}", {"filters": {}})
            assert labi["r1"].wait_ping(r2_v4)["success"] == 100
            assert labi["r1"].wait_ping(r2_v6)["success"] == 100
        else:
            print(".. uBridge reports no eBPF nth: skipping the frequency_drop check")

        # suspend: anchor admin-down (the port bridge's TAP writes fail EIO,
        # nothing comes back); resume restores
        compute.call("PUT", f"/projects/{pid}/links/{lid}", {"suspend": True})
        assert not harness.tap_up(a1)
        dead = labi["r1"].ping(r2_v4, repeat=3)
        assert dead["success"] == 0, dead["raw"]
        dead6 = labi["r1"].ping(r2_v6, repeat=3)
        assert dead6["success"] == 0, dead6["raw"]
        compute.call("PUT", f"/projects/{pid}/links/{lid}", {"suspend": False})
        assert harness.tap_up(a1)
        assert labi["r1"].wait_ping(r2_v4)["success"] == 100
        assert labi["r1"].wait_ping(r2_v6)["success"] == 100

        # capture: AF_PACKET on the anchor writes a real pcap — both
        # families inside the window
        capture = compute.call("POST", f"/projects/{pid}/links/{lid}/capture/start", {"data_link_type": "DLT_EN10MB"})
        labi["r1"].ping(r2_v4)
        labi["r1"].ping(r2_v6)
        time.sleep(1)
        compute.call("POST", f"/projects/{pid}/links/{lid}/capture/stop")
        path = capture["capture_file_path"]
        count, ethertypes = harness.pcap_records(path)
        assert count >= 8, f"{path}: {count} records"
        assert "0800" in ethertypes, (path, ethertypes)
        assert "86dd" in ethertypes, (path, ethertypes)

        # delete / re-create the kernel link: the port bridge's TAP leg is
        # released (stop -> delete_nio_tap), the anchor survives (the node
        # owns it), and re-creating swaps the leg back in — the unix binding
        # never re-binds across the churn.
        compute.call("DELETE", f"/projects/{pid}/links/{lid}")
        assert harness.bridge_members(bridge) is None
        assert harness.tap_exists(a1) and harness.tap_exists(a2)
        link = compute.create_link(pid, (n1_id, *ETH), (n2_id, *ETH))
        lid = link["link_id"]
        bridge = harness.link_bridge_name(lid)
        assert link["kernel_datapath"] is True, link
        assert labi["r1"].wait_ping(r2_v4, attempts=5)["success"] == 100
        assert labi["r1"].wait_ping(r2_v6, attempts=5)["success"] == 100

        # node stop: uBridge holds the anchor fds, so the port bridges go
        # first and the taps with them (a stopped container must not litter
        # the host with gx devices); a restart recreates the whole wiring
        # from the NIO that outlived it.
        print(".. stopping and restarting container 1")
        compute.call("POST", f"/projects/{pid}/nodes/{n1_id}/stop")
        assert harness.wait_until(lambda: not harness.tap_exists(a1), timeout=15), a1
        # the per-link bridge lost this end's port; it may be gone entirely
        # (both endpoints delete it, last one wins)
        assert harness.bridge_members(bridge) in (None, [a2]), harness.bridge_members(bridge)
        compute.call("POST", f"/projects/{pid}/nodes/{n1_id}/start")
        c1 = labi["r1"].boot_wait()
        assert harness.tap_exists(a1)
        assert harness.bridge_members(bridge) == sorted([a1, a2]), harness.bridge_members(bridge)
        labi["r1"].reconfigure()
        assert labi["r1"].wait_ping(r2_v4, attempts=5)["success"] == 100
        assert labi["r1"].wait_ping(r2_v6, attempts=5)["success"] == 100

        labi.close_channels()
    except BaseException:
        harness.release(server, pid, failed=True)
        raise
    harness.release(server, pid, failed=False)

    # deleting the project closed the nodes: anchors and bridges go with them
    assert harness.wait_until(lambda: not harness.tap_exists(a1) and not harness.tap_exists(a2), timeout=15), (
        a1,
        a2,
    )


def test_iol_docker_relay_control():
    """
    Negative control: the same topology with ``enable_kernel_datapath =
    false`` (an isolated instance) wires nothing into the kernel — no
    per-link bridge, no enslavement — and still pings over the unix ↔ UDP
    relay.

    Anchors DO exist here (an IOL container creates its port TAPs at start
    whenever the uBridge tap module and the swappable leg are available);
    the server configuration only decides whether links are attached to
    them (the same semantics as QEMU's and Dynamips' anchors).
    """

    server = harness.live_server(kernel=False)

    labi = lab.deploy("iol-docker-dumbbell", server, project_name="iol-relay-e2e", gate_caps=False)
    pid = labi.project_id
    a1 = None
    try:
        n1_id, _n2_id = labi["r1"].node_id, labi["r2"].node_id
        a1 = harness.iol_anchor_name(n1_id, *ETH)
        r2_v4 = labi["r2"].address()
        r2_v6 = labi["r2"].address(family=6)

        link = labi.link("r1", "r2")
        lid = link["link_id"]
        assert link["kernel_datapath"] is False, link

        print(".. starting containers and waiting for IOS-XE boots (relay)")
        labi.start()
        labi.boot()

        # no kernel wiring: the anchor (if born) is nobody's bridge port
        assert harness.bridge_members(harness.link_bridge_name(lid)) is None
        if harness.tap_exists(a1):
            assert not harness.tap_up(a1), a1
            if harness.l2only_supported():
                # the L2 hardening is a creation-time property, not a
                # datapath one: relay anchors are pure L2 too
                harness.assert_pure_l2(a1)

        labi.configure()
        relay_ping = labi["r1"].wait_ping(r2_v4)
        assert relay_ping["success"] == 100, relay_ping["raw"]
        relay_ping6 = labi["r1"].wait_ping(r2_v6)
        assert relay_ping6["success"] == 100, relay_ping6["raw"]

        labi.close_channels()
    except BaseException:
        harness.release(server, pid, failed=True)
        raise
    harness.release(server, pid, failed=False)
