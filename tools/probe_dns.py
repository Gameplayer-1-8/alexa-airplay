"""Reversible AdGuard API + UDP DNS test. Configuration and credentials only from environment."""
import asyncio
import os
import secrets
import socket
import struct

from echo_bridge.adguard import AdGuard, RewriteLease


def resolve(server, domain):
    transaction = secrets.randbelow(65536)
    name = b''.join(bytes([len(label)]) + label.encode() for label in domain.split('.')) + b'\0'
    packet = struct.pack('!6H', transaction, 256, 1, 0, 0, 0) + name + struct.pack('!2H', 1, 1)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(5)
        sock.connect((server, 53))
        sock.send(packet)
        response = sock.recv(4096)
    ident, flags, questions, answers, _, _ = struct.unpack('!6H', response[:12])
    if ident != transaction or flags & 15 or not answers:
        raise RuntimeError('DNS test failed')
    # Query has one exact A record; check the full RDATA of each answer.
    offset = 12

    def skip_name(pos):
        while response[pos]:
            if response[pos] & 192 == 192:
                return pos + 2
            pos += response[pos] + 1
        return pos + 1

    for _ in range(questions):
        offset = skip_name(offset) + 4
    ips = []
    for _ in range(answers):
        offset = skip_name(offset)
        kind, cls, ttl, length = struct.unpack('!HHIH', response[offset:offset+10])
        offset += 10
        if kind == 1 and cls == 1 and length == 4:
            ips.append(socket.inet_ntoa(response[offset:offset+4]))
        offset += length
    return ips


async def main():
    hosts = [h.strip() for h in os.environ['ADGUARD_HOSTS'].split(',') if h.strip()]
    bridge_ip = os.environ['BRIDGE_IP'].strip()
    servers = [AdGuard('http://' + h, os.environ['ADGUARD_USER'], os.environ['ADGUARD_PASSWORD']) for h in hosts]
    domain = 'echo-bridge-probe-' + secrets.token_hex(5) + '.test'
    lease = RewriteLease(servers, domain, bridge_ip)
    try:
        for host, server in zip(hosts, servers):
            status = await server.request('GET', 'status')
            print(host, 'API OK', status.get('version'), flush=True)
        await lease.acquire()
        for host in hosts:
            ips = await asyncio.to_thread(resolve, host, domain)
            assert ips == [bridge_ip], ips
            print(host, 'DNS rewrite verified', flush=True)
    finally:
        try:
            await lease.release()
            print('Test rewrites removed and cleanup verified', flush=True)
        finally:
            for server in servers:
                await server.close()


if __name__ == '__main__':
    asyncio.run(main())
