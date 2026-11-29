"""tipam provider tests, against an in-memory stand-in for the tipam API"""

import ipaddress
import re

import click
import pytest

from zbuilder.ipam import tipam

URL = "http://tipam:8000"


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self):
        return self._payload


class FakeTipam:
    """Just enough of the tipam API for the provider"""

    def __init__(self):
        self.subnets = {"192.168.33.0": {"cidr": "192.168.33.0", "mask": "255.255.255.0", "gateway": "192.168.33.1"}}
        self.addresses = {}
        # Addresses another client records right after /next hands them out
        self.stolen = []

    def __call__(self, method, url, params=None, json=None, **kwargs):
        assert url.startswith(URL)
        path = url[len(URL) :]

        if method == "GET" and path == "/ready":
            return FakeResponse(200, {"status": "OK"})

        if m := re.fullmatch(r"/api/subnet/([^/]+)", path):
            subnet = self.subnets.get(m.group(1))
            return FakeResponse(200, subnet) if subnet else FakeResponse(404, {"msg": "no rows"})

        if m := re.fullmatch(r"/api/subnet/([^/]+)/addresses", path):
            if m.group(1) not in self.subnets:
                return FakeResponse(404, {"msg": "no rows"})
            hostname = (params or {}).get("hostname", "")
            found = [
                a for a in self.addresses.values() if a["subnet"] == m.group(1) and hostname in ("", a["hostname"])
            ]
            return FakeResponse(200, found)

        if m := re.fullmatch(r"/api/subnet/([^/]+)/next", path):
            sn = self.subnets[m.group(1)]
            net = ipaddress.ip_network(f"{sn['cidr']}/{sn['mask']}")
            for a in net.hosts():
                if str(a) != sn["gateway"] and str(a) not in self.addresses:
                    if self.stolen:
                        self.stolen.pop()
                        self.addresses[str(a)] = {"address": str(a), "hostname": "other", "subnet": sn["cidr"]}
                    return FakeResponse(200, {"address": str(a)})
            return FakeResponse(409, {"msg": "no free address"})

        if method == "POST" and path == "/api/address":
            if json["address"] in self.addresses:
                return FakeResponse(400, {"msg": "UNIQUE constraint failed"})
            self.addresses[json["address"]] = {"reserved": False, **json}
            return FakeResponse(200, self.addresses[json["address"]])

        if m := re.fullmatch(r"/api/address/([^/]+)", path):
            if method == "GET":
                a = self.addresses.get(m.group(1))
                return FakeResponse(200, a) if a else FakeResponse(404, {"msg": "no rows"})
            if method == "DELETE":
                self.addresses.pop(m.group(1), None)
                return FakeResponse(200, {"msg": "Deleted"})

        raise AssertionError(f"unexpected request {method} {path}")


@pytest.fixture
def server(monkeypatch):
    fake = FakeTipam()
    monkeypatch.setattr(tipam.requests, "request", fake)
    return fake


@pytest.fixture
def provider(server):
    return tipam.ipamProvider({"url": URL + "/"})


def test_reserve_hands_out_the_next_free_address(provider, server):
    assert provider.reserve("web01", "192.168.33.0/24") == ("192.168.33.2", "192.168.33.1")
    assert provider.reserve("web02", "192.168.33.0/24") == ("192.168.33.3", "192.168.33.1")
    assert server.addresses["192.168.33.2"]["hostname"] == "web01"
    assert server.addresses["192.168.33.2"]["subnet"] == "192.168.33.0"


def test_reserve_is_idempotent(provider, server):
    first = provider.reserve("web01", "192.168.33.0/24")

    assert provider.reserve("web01", "192.168.33.0/24") == first
    assert len(server.addresses) == 1


def test_reserve_retries_when_the_address_is_taken_meanwhile(provider, server):
    server.stolen = [True, True]

    assert provider.reserve("web01", "192.168.33.0/24") == ("192.168.33.4", "192.168.33.1")


def test_reserve_reports_a_full_subnet(provider, server):
    server.subnets["192.168.33.0"]["mask"] = "255.255.255.252"
    assert provider.reserve("web01", "192.168.33.0/24") == ("192.168.33.2", "192.168.33.1")

    assert provider.reserve("web02", "192.168.33.0/24") is None


def test_unknown_subnet_is_an_error(provider):
    with pytest.raises(click.ClickException) as excinfo:
        provider.reserve("web01", "10.0.0.0/24")

    assert "10.0.0.0/24" in str(excinfo.value)


def test_locate(provider):
    assert provider.locate("web01", "192.168.33.0/24") == (None, "192.168.33.1")

    provider.reserve("web01", "192.168.33.0/24")

    assert provider.locate("web01", "192.168.33.0/24") == ("192.168.33.2", "192.168.33.1")


def test_release(provider, server):
    ip, _ = provider.reserve("web01", "192.168.33.0/24")

    provider.release("web01", ip, "192.168.33.0/24")

    assert server.addresses == {}
    # Releasing what is already gone is fine
    provider.release("web01", ip, "192.168.33.0/24")


def test_release_keeps_addresses_of_other_hosts_and_reservations(provider, server):
    ip, _ = provider.reserve("web01", "192.168.33.0/24")

    provider.release("web02", ip, "192.168.33.0/24")
    assert ip in server.addresses

    server.addresses[ip]["reserved"] = True
    provider.release("web01", ip, "192.168.33.0/24")
    assert ip in server.addresses


def test_status_and_config(provider):
    assert provider.status() == "PASS"
    assert provider.config() == f"url: {URL}/"


def test_unreachable_server_is_reported(monkeypatch):
    def refuse(*args, **kwargs):
        raise tipam.requests.exceptions.ConnectionError("refused")

    monkeypatch.setattr(tipam.requests, "request", refuse)

    with pytest.raises(click.ClickException) as excinfo:
        tipam.ipamProvider({"url": URL}).status()

    assert URL in str(excinfo.value)
