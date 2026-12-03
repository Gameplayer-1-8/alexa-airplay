from echo_bridge.receiver import has_established_client


def test_detects_established_airplay_client_on_ipv4_and_ipv6(tmp_path):
    ipv4 = tmp_path / "tcp"
    ipv4.write_text("sl local_address rem_address st\n 0: 00000000:1B58 0100007F:C001 01 00\n")
    (tmp_path / "tcp6").write_text("sl local_address rem_address st\n")
    assert has_established_client(7000, tmp_path)
    assert not has_established_client(7001, tmp_path)

    ipv4.write_text("sl local_address rem_address st\n")
    (tmp_path / "tcp6").write_text("sl local_address rem_address st\n 0: 00000000000000000000000000000000:1B58 00000000000000000000000001000000:C001 01 00\n")
    assert has_established_client(7000, tmp_path)


def test_ignores_listeners_and_other_ports(tmp_path):
    (tmp_path / "tcp").write_text(
        "sl local_address rem_address st\n"
        " 0: 00000000:1B58 00000000:0000 0A 00\n"
        " 1: 00000000:1B59 0100007F:C001 01 00\n"
    )
    (tmp_path / "tcp6").write_text("sl local_address rem_address st\n")
    assert not has_established_client(7000, tmp_path)
