"""IPAM provider for tipam, https://github.com/hasiotis/tipam

tipam keys a subnet by its network address (`192.168.33.0`) and keeps the
prefix length in a dotted mask, while zbuilder names subnets in prefix
notation (`192.168.33.0/24`). The prefix is dropped on the way in.

Finding the address of a host needs `GET /api/subnet/{cidr}/addresses`, which
first shipped after tipam's initial release.
"""

import ipaddress

import click
import requests

from zbuilder.base import IPAMProvider

# How many times reserve() asks for the next free address again when another
# client recorded it between the lookup and the insert
RESERVE_ATTEMPTS = 5


class ipamProvider(IPAMProvider):
    def __init__(self, cfg):
        super().__init__(cfg)
        if cfg:
            self.url = cfg["url"].rstrip("/")
            self.verify = cfg.get("verify", True)
            self.timeout = cfg.get("timeout", 10)

    def _request(self, method, path, **kwargs):
        try:
            return requests.request(method, f"{self.url}{path}", verify=self.verify, timeout=self.timeout, **kwargs)
        except requests.exceptions.RequestException as e:
            raise click.ClickException(f"tipam [{self.url}]: {e}") from e

    @staticmethod
    def _error(r):
        try:
            return r.json().get("msg", r.text)
        except ValueError:
            return r.text

    @staticmethod
    def _network(subnet):
        return str(ipaddress.ip_network(subnet, strict=False).network_address)

    def _gateway(self, subnet):
        r = self._request("GET", f"/api/subnet/{self._network(subnet)}")
        if r.status_code == 404:
            raise click.ClickException(f"Subnet [{subnet}] is not defined in tipam [{self.url}]")
        if r.status_code != 200:
            raise click.ClickException(f"tipam: reading subnet [{subnet}] failed: {self._error(r)}")
        return r.json().get("gateway") or None

    def _locate(self, host, subnet):
        r = self._request("GET", f"/api/subnet/{self._network(subnet)}/addresses", params={"hostname": host})
        if r.status_code != 200:
            raise click.ClickException(f"tipam: listing addresses of [{subnet}] failed: {self._error(r)}")
        addresses = r.json()
        return addresses[0]["address"] if addresses else None

    def reserve(self, host, subnet):
        gw = self._gateway(subnet)
        ip = self._locate(host, subnet)
        if ip:
            return ip, gw

        network = self._network(subnet)
        for _ in range(RESERVE_ATTEMPTS):
            r = self._request("GET", f"/api/subnet/{network}/next")
            if r.status_code != 200:
                click.secho(f"      tipam: no free address in [{subnet}]: {self._error(r)}", fg="red")
                return None
            ip = r.json()["address"]

            r = self._request("POST", "/api/address", json={"address": ip, "hostname": host, "subnet": network})
            if r.status_code == 200:
                click.echo(f"      Reserving ip [{ip}] for host [{host}]")
                return ip, gw
            # A 400 here is most likely another client recording the same
            # address since the lookup, so ask again.

        click.secho(f"      tipam: could not reserve an address in [{subnet}]: {self._error(r)}", fg="red")
        return None

    def locate(self, host, subnet):
        return self._locate(host, subnet), self._gateway(subnet)

    def release(self, host, ip, subnet):
        r = self._request("GET", f"/api/address/{ip}")
        if r.status_code == 404:
            return
        if r.status_code != 200:
            raise click.ClickException(f"tipam: reading address [{ip}] failed: {self._error(r)}")

        address = r.json()
        if address.get("hostname") != host:
            return
        if address.get("reserved"):
            click.echo(f"      Not removing ip [{ip}] due to reservation")
            return

        click.echo(f"      Releasing ip [{ip}] for host [{host}]")
        r = self._request("DELETE", f"/api/address/{ip}")
        if r.status_code != 200:
            raise click.ClickException(f"tipam: releasing address [{ip}] failed: {self._error(r)}")

    def config(self):
        return f"url: {self.cfg['url']}"

    def status(self):
        r = self._request("GET", "/ready")
        if r.status_code != 200:
            return f"tipam not ready: {self._error(r)}"
        return "PASS"
