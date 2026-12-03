import copy

import pytest

from echo_bridge.adguard import RewriteLease


class Server:
    def __init__(self, entries=(), fail=False):
        self.entries = list(copy.deepcopy(entries))
        self.fail = fail

    async def rewrites(self):
        return copy.deepcopy(self.entries)

    async def request(self, method, path, entry):
        if path == 'rewrite/add':
            self.entries.append(dict(entry))
            if self.fail:
                raise TimeoutError('Committed but response lost')
        elif path == 'rewrite/delete':
            self.entries.remove(entry)


ENTRY = {'domain':'radio.example.test','answer':'192.0.2.10'}


async def test_release_preserves_preexisting_matching_rule():
    a, b = Server([ENTRY]), Server()
    lease = RewriteLease([a,b], **ENTRY)
    await lease.acquire()
    assert a.entries == b.entries == [ENTRY]
    await lease.release()
    assert a.entries == [ENTRY]
    assert b.entries == []


async def test_partial_timeout_rolls_back_both_servers():
    a, b = Server(), Server(fail=True)
    lease = RewriteLease([a,b], **ENTRY)
    with pytest.raises(TimeoutError):
        await lease.acquire()
    assert a.entries == b.entries == []


async def test_conflict_changes_neither_server():
    a, b = Server(), Server([dict(ENTRY,answer='192.0.2.20')])
    lease = RewriteLease([a,b], **ENTRY)
    with pytest.raises(RuntimeError,match='Conflicting'):
        await lease.acquire()
    assert a.entries == []
    assert b.entries == [dict(ENTRY,answer='192.0.2.20')]


async def test_disabled_existing_rule_is_not_success():
    a = Server([dict(ENTRY,enabled=False)])
    with pytest.raises(RuntimeError):
        await RewriteLease([a],**ENTRY).acquire()
    assert a.entries == [dict(ENTRY,enabled=False)]


def test_probe_does_not_store_auth_or_unrelated_values():
    from tools.capture_alexa_groups import sanitize
    raw = {'members':[{'dsn':'echo1'}], 'accessToken':'secret', 'nested':{'cookie':'secret'},'email':'private'}
    assert sanitize(raw,True)['members'] == [{'dsn':'echo1'}]
    assert 'secret' not in str(sanitize(raw,True))
    assert 'private' not in str(sanitize(raw,True))
    assert sanitize({'message':'private message'}) == {'message':'str'}
