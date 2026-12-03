"""Verfolgt ausgehandelte AirPlay-Gruppen unabhängig von PCM- und Pause-Ereignissen."""
import ipaddress
from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True)
class Selection:
    connection: int
    sender: str
    group: str


class AirPlaySelections:
    def __init__(self):
        self.members = {}
        self.ended = {}
        self.seen = False

    def metadata(self, device, code, data):
        if code not in (b'bgid', b'bend') or len(data) > 256:
            return False
        try:
            parts = data.decode('ascii').split('\n')
            connection = int(parts[0])
            if connection < 0:
                return False
            if code == b'bend' and len(parts) == 1:
                ended = self.ended.setdefault(device, set())
                ended.add(connection)
                if len(ended) > 256:
                    ended.remove(min(ended))
                current = self.members.get(device)
                if current and current.connection == connection:
                    del self.members[device]
                    return True
                return False
            if code == b'bgid' and len(parts) == 3:
                if connection in self.ended.get(device, ()):
                    return False
                incoming = Selection(connection, str(ipaddress.ip_address(parts[1])), str(UUID(parts[2])))
                current = self.members.get(device)
                # Ein verspätetes Paket einer bereits abgelösten Verbindung darf keinen Besitz übernehmen.
                if current and current.connection > connection:
                    return False
                self.seen = True
                self.members[device] = incoming
                return current != incoming
        except (ValueError, UnicodeError):
            pass
        return False

    def forget(self, device):
        self.members.pop(device, None)
        self.ended.pop(device, None)

    def groups(self):
        grouped = {}
        for device, member in self.members.items():
            grouped.setdefault((member.sender, member.group), []).append(device)
        return [{'sender':sender, 'group':group, 'members':sorted(members)}
                for (sender,group),members in sorted(grouped.items())]
