"""Temporary mitmproxy addon: API shapes, no auth headers or full flow dumps."""
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

LOG = Path('/var/lib/echo-bridge-api-probe/requests.jsonl')
SENSITIVE = re.compile(r'password|cookie|token|secret|authorization|credential|csrf|email', re.I)
GROUP = re.compile(r'lemur|multi.?room|cluster|speaker.?group|whacs|audio.?group', re.I)


def write_record(record):
    if LOG.exists() and LOG.stat().st_size > 1024 * 1024:
        return
    fd = os.open(LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, 'a') as stream:
        stream.write(json.dumps(record) + '\n')


def tls_clienthello(data):
    host = data.client_hello.sni or ''
    if any(part in host.lower() for part in ('amazon', 'alexa', 'a2z')):
        write_record({'time':time.time(), 'event':'tls', 'host':host})


def tls_failed_client(data):
    host = data.context.client.sni or ''
    if any(part in host.lower() for part in ('amazon', 'alexa', 'a2z')):
        write_record({'time':time.time(), 'event':'tls_failed', 'host':host,
                      'error':str(data.context.client.error)[:200]})


def error(flow):
    host = flow.request.pretty_host if flow.request else ''
    if any(part in host.lower() for part in ('amazon', 'alexa', 'a2z')):
        write_record({'time':time.time(), 'event':'proxy_error', 'host':host,
                      'error':str(flow.error)[:200]})


def sanitize(value, values=False, depth=0):
    if depth > 10:
        return '<nested>'
    if isinstance(value, dict):
        return {str(k): '<redacted>' if SENSITIVE.search(str(k)) else sanitize(v, values, depth+1)
                for k,v in list(value.items())[:80]}
    if isinstance(value, list):
        return [sanitize(v, values, depth+1) for v in value[:30]]
    if values and isinstance(value, (bool, int, float, type(None))):
        return value
    if values and isinstance(value, str):
        return value[:300]
    return type(value).__name__


def response(flow):
    request = flow.request
    host = request.pretty_host.lower()
    if not any(host.endswith(suffix) for suffix in ('.amazon.de','.amazon.com','.amazonalexa.com','.a2z.com')):
        return
    path = urlsplit(request.url).path
    if SENSITIVE.search(path):
        return
    if LOG.exists() and LOG.stat().st_size > 1024 * 1024:
        return
    # Never save HTTP headers, authentication material, full URLs or media bodies.
    record = {'time':time.time(), 'method':request.method, 'host':host, 'path':path,
              'query_keys':list(request.query.keys()), 'status':flow.response.status_code}
    if request.method in ('POST','PUT','PATCH','DELETE'):
        try:
            record['body'] = sanitize(json.loads(request.get_text(strict=False)), bool(GROUP.search(path)))
        except (ValueError, TypeError):
            record['body'] = '<not JSON>'
    try:
        write_record(record)
    except OSError:
        pass
