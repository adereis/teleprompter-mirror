"""Tests for mirror-server.py's SDP candidate rewriting and its addresses.

Chrome hides local IPs behind mDNS .local hostnames that a tablet on the LAN
can't resolve. _fix_mdns swaps them for real IPs (one copy per IP) so ICE can
find a working path. Those IPs are read per signaling message, because the
laptop's addresses change while the server runs (docking, moving networks).
These tests pin both down, along with the log lines that record what each
side offered.
"""

import contextlib
import io
import json
import subprocess
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from loader import load_module

server = load_module("app/mirror-server.py", "mirror_server")

MDNS_HOST = "abcd1234-12ab-34cd-56ef-1234567890ab.local"


def make_sdp(*lines):
    return json.dumps({"type": "offer", "sdp": "\r\n".join(lines)})


def sdp_lines(result_json):
    return json.loads(result_json)["sdp"].split("\r\n")


class FixMdnsTest(unittest.TestCase):
    def test_passthrough_when_no_mdns(self):
        original = make_sdp("v=0", "a=candidate:1 1 udp 2122260223 10.0.0.1 5000 typ host")
        result = server._fix_mdns(original, ["192.168.1.5"])
        self.assertEqual(json.loads(result)["sdp"], json.loads(original)["sdp"])

    def test_single_ip_replaces_hostname(self):
        original = make_sdp(
            f"a=candidate:1 1 udp 2122260223 {MDNS_HOST} 54321 typ host")
        lines = sdp_lines(server._fix_mdns(original, ["192.168.1.5"]))
        self.assertEqual(len(lines), 1)
        self.assertIn("192.168.1.5", lines[0])
        self.assertNotIn(".local", lines[0])

    def test_multiple_ips_duplicate_candidate(self):
        original = make_sdp(
            f"a=candidate:1 1 udp 2122260223 {MDNS_HOST} 54321 typ host")
        lines = sdp_lines(server._fix_mdns(original, ["192.168.1.5", "10.42.0.1"]))
        # One candidate line per IP so ICE can try every local path.
        self.assertEqual(len(lines), 2)
        self.assertIn("192.168.1.5", lines[0])
        self.assertIn("10.42.0.1", lines[1])

    def test_duplicate_candidates_have_distinct_foundations(self):
        # ICE treats same-foundation candidates as one; the foundation must
        # vary across the duplicates or the extra paths are ignored.
        original = make_sdp(
            f"a=candidate:1 1 udp 2122260223 {MDNS_HOST} 54321 typ host")
        lines = sdp_lines(server._fix_mdns(original, ["192.168.1.5", "10.42.0.1"]))
        foundation0 = lines[0].split(" ", 1)[0]
        foundation1 = lines[1].split(" ", 1)[0]
        self.assertNotEqual(foundation0, foundation1)

    def test_non_candidate_lines_preserved(self):
        original = make_sdp(
            "v=0",
            f"a=candidate:1 1 udp 2122260223 {MDNS_HOST} 54321 typ host",
            "a=end-of-candidates",
        )
        lines = sdp_lines(server._fix_mdns(original, ["192.168.1.5"]))
        self.assertIn("v=0", lines)
        self.assertIn("a=end-of-candidates", lines)

    def test_result_is_valid_json_preserving_other_keys(self):
        original = make_sdp("v=0")
        result = json.loads(server._fix_mdns(original, ["192.168.1.5"]))
        self.assertEqual(result["type"], "offer")


class SummarizeCandidatesTest(unittest.TestCase):
    def test_names_each_candidate_with_its_type_and_transport(self):
        sdp = make_sdp(
            "a=candidate:1 1 udp 2122260223 10.0.0.1 5000 typ host generation 0",
            "a=candidate:2 1 udp 1686052607 203.0.113.9 6000 typ srflx "
            "raddr 10.0.0.1 rport 5000")
        self.assertEqual(server.summarize_candidates(sdp),
                         "host 10.0.0.1/udp, srflx 203.0.113.9/udp")

    def test_mdns_names_collapse_to_a_count(self):
        # One mDNS name per interface; the UUIDs mean nothing in a log.
        other = "ffff0000-12ab-34cd-56ef-1234567890ab.local"
        sdp = make_sdp(
            f"a=candidate:1 1 udp 2122260223 {MDNS_HOST} 5000 typ host",
            f"a=candidate:2 1 udp 2122194687 {other} 5001 typ host")
        self.assertEqual(server.summarize_candidates(sdp), "host mDNS/udp ×2")

    def test_rtcp_component_is_not_counted_twice(self):
        sdp = make_sdp(
            "a=candidate:1 1 udp 2122260223 10.0.0.1 5000 typ host",
            "a=candidate:1 2 udp 2122260222 10.0.0.1 5001 typ host")
        self.assertEqual(server.summarize_candidates(sdp), "host 10.0.0.1/udp")

    def test_says_so_when_there_are_none(self):
        # An offer posted before gathering finished would look like this.
        self.assertEqual(server.summarize_candidates(make_sdp("v=0")),
                         "no candidates")


IP_JSON = json.dumps([
    {"ifname": "wlan0", "addr_info": [
        {"family": "inet", "local": "192.168.1.5", "prefixlen": 24}]},
    {"ifname": "usb0", "addr_info": [
        {"family": "inet", "local": "10.42.0.2", "prefixlen": 24},
        {"family": "inet6", "local": "fe80::1", "prefixlen": 64}]},
    {"ifname": "tun0", "addr_info": []},
])


class AddressesTest(unittest.TestCase):
    def test_parses_ipv4_addresses_with_their_interface(self):
        self.assertEqual(server._parse_addresses(IP_JSON),
                         [("wlan0", "192.168.1.5"), ("usb0", "10.42.0.2")])

    def test_empty_output_means_no_addresses(self):
        self.assertEqual(server._parse_addresses(""), [])

    def test_describes_what_appeared_and_what_went(self):
        before = [("wlan0", "192.168.1.5"), ("usb0", "10.42.0.2")]
        after = [("wlan0", "192.168.1.5"), ("usb0", "10.43.0.2")]
        self.assertEqual(server.describe_change(before, after),
                         "+usb0 10.43.0.2, -usb0 10.42.0.2")
        self.assertEqual(server.describe_change(before, before), "")


class LocalAddressesTest(unittest.TestCase):
    def setUp(self):
        self.log = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.pairs = [("wlan0", "192.168.1.5")]

    def addresses(self, fixed=None):
        return server.LocalAddresses(fixed=fixed, reader=lambda: self.pairs)

    def test_rereads_on_every_call(self):
        # The whole point: an address gained after startup is offered.
        addresses = self.addresses()
        self.assertEqual(addresses.current(), ["192.168.1.5"])
        self.pairs = self.pairs + [("usb0", "10.42.0.2")]
        self.assertEqual(addresses.current(), ["192.168.1.5", "10.42.0.2"])

    def test_logs_the_first_list_and_then_only_changes(self):
        addresses = self.addresses()
        addresses.current()
        addresses.current()
        self.pairs = [("usb0", "10.42.0.2")]
        addresses.current()
        self.assertEqual(self.log.getvalue().splitlines(), [
            "  [signal] Local addresses: wlan0 192.168.1.5",
            "  [signal] Local addresses changed: +usb0 10.42.0.2, -wlan0 192.168.1.5",
        ])

    def test_fixed_ip_wins_and_is_not_flagged_while_present(self):
        self.assertEqual(self.addresses("192.168.1.5").current(), ["192.168.1.5"])
        self.assertNotIn("Warning", self.log.getvalue())

    def test_fixed_ip_is_flagged_when_no_interface_has_it(self):
        self.assertEqual(self.addresses("10.9.9.9").current(), ["10.9.9.9"])
        self.assertIn("Warning: --ip 10.9.9.9 is not on any interface",
                      self.log.getvalue())

    def test_read_failure_propagates(self):
        def broken():
            raise subprocess.CalledProcessError(1, ["ip"])
        with self.assertRaises(subprocess.CalledProcessError):
            server.LocalAddresses(reader=broken).current()


class SignalingAddressesTest(unittest.TestCase):
    """POST /offer over a real socket, with the address reader replaced."""

    def setUp(self):
        self.log = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.pairs = [("wlan0", "192.168.1.5")]
        self.failure = None
        for name in ("_offer", "_answer"):
            self.addCleanup(setattr, server.Handler, name, None)
            setattr(server.Handler, name, None)

        def reader():
            if self.failure:
                raise self.failure
            return self.pairs

        class QuietHandler(server.Handler):
            addresses = server.LocalAddresses(reader=reader)

            def log_message(self, fmt, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever,
                         kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def request(self, path, body=None):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            method="GET" if body is None else "POST",
            data=None if body is None else body.encode())
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as err:
            with err:
                return err.code, err.read().decode()

    def offer(self):
        return make_sdp(f"a=candidate:1 1 udp 2122260223 {MDNS_HOST} 5000 typ host")

    def test_offer_uses_an_address_gained_after_startup(self):
        self.request("/offer", self.offer())
        self.pairs = self.pairs + [("eth0", "10.42.0.2")]
        self.assertEqual(self.request("/offer", self.offer())[0], 200)
        _, stored = self.request("/offer")
        self.assertIn(" 10.42.0.2 ", json.loads(stored)["sdp"])

    def test_each_message_logs_what_it_carried(self):
        self.request("/offer", self.offer())
        self.request("/answer", make_sdp(
            "a=candidate:1 1 udp 2122260223 10.42.0.3 7000 typ host"))
        log = self.log.getvalue()
        self.assertIn("[signal] offer: host mDNS/udp", log)
        self.assertIn("[signal] answer: host 10.42.0.3/udp", log)

    def test_unreadable_addresses_refuse_the_offer(self):
        # Storing it with no addresses would hand the tablet nothing to dial.
        self.failure = subprocess.CalledProcessError(1, ["ip"])
        status, body = self.request("/offer", self.offer())
        self.assertEqual(status, 500)
        self.assertIn("cannot read local addresses", body)
        self.assertEqual(self.request("/offer")[0], 204)


if __name__ == "__main__":
    unittest.main()
