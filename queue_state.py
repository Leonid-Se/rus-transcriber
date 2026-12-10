"""Pure queue transition rules; no files, processes or application integration."""


def apply_event(state, event):
    """Return the next synthetic state or reject an invalid transition."""
    if not isinstance(event, dict):
        raise ValueError('invalid queue event')
    kind = event.get('kind')
    current = None if state is None else state.get('state')
    if kind == 'enqueue' and state is None:
        request = event.get('request', {})
        if not isinstance(request, dict):
            raise ValueError('invalid queue request')
        return {'state': 'queued', 'request': request}
    if state is None:
        raise ValueError('queue event before enqueue')
    out = dict(state)
    if kind == 'claim' and current == 'queued':
        token = event.get('token')
        if not isinstance(token, str) or not token or len(token) > 128:
            raise ValueError('invalid claim token')
        out.update(state='starting', token=token)
    elif kind == 'cancel' and current == 'queued':
        out['state'] = 'cancelled'
    elif kind == 'cancel' and current in ('starting', 'running'):
        out['state'] = 'cancelling'
    elif kind == 'start' and current == 'starting':
        pid, started = event.get('pid'), event.get('started')
        if (event.get('token') != state.get('token') or type(pid) is not int or pid <= 0
                or type(started) is not int or started < 0):
            raise ValueError('invalid process identity or claim token')
        out.update(state='running', pid=pid, started=started)
    elif kind == 'finish' and current in ('running', 'cancelling'):
        result = event.get('result')
        if event.get('token') != state.get('token') or result not in ('done', 'error', 'cancelled'):
            raise ValueError('invalid completion')
        out['state'] = result
    elif kind == 'cancel_ack' and current == 'cancelling' and 'pid' not in state:
        if event.get('token') != state.get('token'):
            raise ValueError('invalid claim token')
        out['state'] = 'cancelled'
    elif kind == 'interrupt' and current in ('starting', 'cancelling'):
        if 'pid' in state:
            raise ValueError('running process needs verified termination')
        if event.get('token') != state.get('token'):
            raise ValueError('invalid claim token')
        out['state'] = 'interrupted'
    else:
        raise ValueError('invalid queue transition')
    return out
