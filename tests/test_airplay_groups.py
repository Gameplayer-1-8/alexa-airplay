from echo_bridge.airplay_groups import AirPlaySelections

GID = '12345678-1234-1234-1234-123456789abc'


def join(tracker, device, connection=1, ip='192.168.0.2', gid=GID):
    return tracker.metadata(device,b'bgid',f'{connection}\n{ip}\n{gid}'.encode())


def test_selection_changes_and_independent_sources():
    s = AirPlaySelections()
    join(s,'living')
    join(s,'bath')
    join(s,'office',ip='192.168.0.3')
    assert [g['members'] for g in s.groups()] == [['bath','living'],['office']]
    assert not s.metadata('living',b'paus',b'')
    assert s.metadata('living',b'bend',b'1')
    assert [g['members'] for g in s.groups()] == [['bath'],['office']]


def test_late_disconnect_and_setup_cannot_remove_new_session():
    s = AirPlaySelections()
    join(s,'living',1)
    join(s,'living',2)
    assert not s.metadata('living',b'bend',b'1')
    assert not join(s,'living',1,ip='192.168.0.3')
    assert s.members['living'].connection == 2
    assert s.metadata('living',b'bend',b'2')
    assert not join(s,'living',2)
    s.forget('living')  # Receiver restarted: connection counter may restart, too.
    assert join(s,'living',0)


def test_invalid_and_discovery_metadata_do_not_select_a_speaker():
    s = AirPlaySelections()
    for code,data in [(b'conn',b'192.168.0.2'),(b'bgid',b'1\nbad-ip\nbad-uuid'),(b'bgid',b'\xff')]:
        assert not s.metadata('living',code,data)
    assert not s.groups()
    assert not s.seen
