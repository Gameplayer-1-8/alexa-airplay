"""Patcht Shairport Sync 5.6 (rtsp.c) idempotent für AirPlay-2-Gruppen-Metadaten (bgid/bend)."""
import sys
from pathlib import Path


def patch(text):
    """Fügt Sendern von SETUP-Gruppen-IDs (bgid) und Verbindungsabbau (bend) in rtsp.c ein."""
    start_marker = '// Echo Bridge: negotiated group identity'
    end_marker = '// Echo Bridge: connection-specific departure'
    if start_marker in text and end_marker in text:
        return text
    if start_marker in text or end_marker in text:
        raise ValueError('Unvollständiger Gruppen-Metadaten-Patch in rtsp.c')
    anchor = '          resp->respcode = 200;\n        } else if (conn->airplay_stream_category == ntp_stream) {'
    assert text.count(anchor) == 1, 'Unerwarteter Shairport-SETUP-Quelltext'
    replacement = '''          // Echo Bridge: negotiated group identity
#ifdef CONFIG_METADATA
          if (conn->airplay_gid && conn->client_ip_string) {
            char bridge_group[256];
            int n = snprintf(bridge_group, sizeof(bridge_group), "%d\\n%s\\n%s",
                             conn->connection_number, conn->client_ip_string, conn->airplay_gid);
            if (n > 0 && n < (int)sizeof(bridge_group))
              send_ssnc_metadata('bgid', bridge_group, n, 0);
          }
#endif
''' + anchor
    text = text.replace(anchor, replacement)
    anchor = '''    debug(3, "Connection %d: %s rtsp_conversation_thread_func_cleanup_function called.",
          conn->connection_number, get_category_string(conn->airplay_stream_category));'''
    assert text.count(anchor) == 1, 'Unerwarteter Shairport-Cleanup-Quelltext'
    replacement = anchor + '''
    // Echo Bridge: connection-specific departure
#ifdef CONFIG_METADATA
    char bridge_connection[32];
    int bridge_n = snprintf(bridge_connection, sizeof(bridge_connection), "%d", conn->connection_number);
    if (bridge_n > 0 && bridge_n < (int)sizeof(bridge_connection))
      send_ssnc_metadata('bend', bridge_connection, bridge_n, 0);
#endif
'''
    return text.replace(anchor, replacement)


if __name__ == '__main__':
    source = Path(sys.argv[1])
    before = source.read_text()
    after = patch(before)
    if before != after:
        source.write_text(after, newline='\n')
