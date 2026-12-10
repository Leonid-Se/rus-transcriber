"""Read-only Linux process identity parsing; signalling is deliberately separate."""
from pathlib import Path


def parse_stat(text):
    """Extract PID, state, parent, process group, session and start ticks from proc stat."""
    try:
        left = text.index('(')
        right = text.rindex(')')
        pid = int(text[:left].strip())
        fields = text[right + 1:].split()
        if left <= 0 or right <= left or pid <= 0 or len(fields) < 20:
            raise ValueError
        state = fields[0]
        if len(state) != 1:
            raise ValueError
        parent, group, session, started = (int(fields[1]), int(fields[2]), int(fields[3]), int(fields[19]))
        if parent < 0 or group <= 0 or session <= 0 or started < 0:
            raise ValueError
        return {'pid': pid, 'state': state, 'parent': parent, 'group': group,
                'session': session, 'started': started}
    except (ValueError, IndexError) as exc:
        raise ValueError('invalid process stat') from exc


def read_stat(pid, proc=Path('/proc')):
    if type(pid) is not int or pid <= 0:
        raise ValueError('invalid process id')
    record = parse_stat((proc / str(pid) / 'stat').read_text(encoding='ascii', errors='replace'))
    if record['pid'] != pid:
        raise ValueError('process id mismatch')
    return record


def group_snapshot(group, session, proc=Path('/proc')):
    """List visible members of a session/group; a snapshot alone cannot prove completeness."""
    if type(group) is not int or group <= 0 or type(session) is not int or session <= 0:
        raise ValueError('invalid process group or session')
    found = []
    for entry in proc.iterdir():
        if not entry.name.isascii() or not entry.name.isdecimal():
            continue
        try:
            record = read_stat(int(entry.name), proc)
        except FileNotFoundError:
            continue  # process exited while the snapshot was read
        if record['group'] == group and record['session'] == session and record['state'] != 'Z':
            found.append(record)
    return sorted(found, key=lambda record: record['pid'])
