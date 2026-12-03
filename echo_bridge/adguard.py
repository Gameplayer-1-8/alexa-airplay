"""Exact-host AdGuard rewrites. Never remove rules that predate this instance."""
import ipaddress
from urllib.parse import urlsplit

import httpx


class AdGuard:
    def __init__(self, url, username, password):
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username:
            raise ValueError("Invalid AdGuard URL")
        self.client = httpx.AsyncClient(base_url=url.rstrip('/') + '/control/',
                                       auth=(username, password), timeout=10, follow_redirects=False)

    async def request(self, method, path, payload=None):
        response = await self.client.request(method, path, json=payload)
        if response.status_code != 200:
            # Do not include cookies, Authorization or server response bodies.
            raise RuntimeError(f"AdGuard {path}: HTTP {response.status_code}")
        return response.json() if response.content else None

    async def rewrites(self):
        result = await self.request('GET', 'rewrite/list')
        if not isinstance(result, list):
            raise RuntimeError('Invalid AdGuard rewrite list')
        return result

    async def close(self):
        await self.client.aclose()


class RewriteLease:
    """Rollback only exact entries added by this operation, on every server."""
    def __init__(self, servers, domain, answer):
        if not domain or any(c not in 'abcdefghijklmnopqrstuvwxyz0123456789.-' for c in domain):
            raise ValueError('An exact lowercase hostname is required')
        ipaddress.IPv4Address(answer)
        self.servers = servers
        self.entry = {'domain': domain, 'answer': answer}
        self.owned = []

    async def acquire(self):
        # Preflight all servers before making any changes.
        needed = []
        for server in self.servers:
            existing = [r for r in await server.rewrites() if r.get('domain') == self.entry['domain']]
            if any(r.get('answer') != self.entry['answer'] or r.get('enabled') is False for r in existing):
                raise RuntimeError('Conflicting DNS rewrite; existing configuration was preserved')
            if not existing:
                needed.append(server)
        try:
            for server in needed:
                # Include uncertain outcomes in cleanup: a timed-out POST may have committed.
                self.owned.append(server)
                await server.request('POST', 'rewrite/add', self.entry)
                if not any(all(r.get(k) == v for k, v in self.entry.items()) for r in await server.rewrites()):
                    raise RuntimeError('DNS rewrite was not confirmed')
        except BaseException:
            await self.release()
            raise

    async def release(self):
        errors = []
        for server in list(reversed(self.owned)):
            try:
                if any(all(r.get(k) == v for k, v in self.entry.items()) for r in await server.rewrites()):
                    await server.request('POST', 'rewrite/delete', self.entry)
                if any(all(r.get(k) == v for k, v in self.entry.items()) for r in await server.rewrites()):
                    raise RuntimeError('DNS cleanup was not confirmed')
                self.owned.remove(server)
            except Exception as exc:
                errors.append(exc)
        if errors:
            raise RuntimeError(f'DNS cleanup failed on {len(errors)} server(s); retry required') from errors[0]
