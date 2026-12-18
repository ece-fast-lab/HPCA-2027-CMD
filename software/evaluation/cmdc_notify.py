"""Best-effort Pushover notifications at CMD-C and CMD-P sweep boundaries."""
import http.client
import json
import os
from pathlib import Path
import pwd
import shlex
import socket
import stat
from urllib.parse import urlencode


def credentials():
    # Read the invoking user's private file as data. Never source it in a root shell.
    uid = int(os.environ.get('SUDO_UID', '0')) if os.geteuid() == 0 else os.geteuid()
    path = Path(pwd.getpwuid(uid).pw_dir)/'.config/cmd-ae/notify.env'
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd) as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
            raise PermissionError('expected a private, user-owned file')
        text = stream.read(8193)
    if len(text) > 8192:
        raise ValueError('configuration too long')
    settings = {}
    for item in shlex.split(text, comments=True):
        key, eq, value = item.partition('=')
        if eq and key in ('WORKFLOW_PING_TRANSPORT','PUSHOVER_APP_TOKEN','PUSHOVER_USER_KEY'):
            settings[key] = value
    if settings.get('WORKFLOW_PING_TRANSPORT','pushover').lower() != 'pushover':
        return None
    token, user = settings['PUSHOVER_APP_TOKEN'], settings['PUSHOVER_USER_KEY']
    if not token or not user:
        raise ValueError('missing key')
    return token, user


def send(keys, event, message, project='CMD-C'):
    token, user = keys
    title = f"{socket.gethostname().split('.')[0]} {project} · {event}"
    body = urlencode(dict(token=token, user=user, title=title, message=message[:950]))
    conn = http.client.HTTPSConnection('api.pushover.net', timeout=5)
    try:
        conn.request('POST','/1/messages.json',body,{'Content-Type':'application/x-www-form-urlencoded'})
        response = conn.getresponse()
        if response.status != 200 or json.loads(response.read(4096)).get('status') != 1:
            raise RuntimeError('Pushover did not accept the message')
    finally:
        conn.close()


def notify(event, message, *, project='CMD-C'):
    # Do not include exception texts, response bodies, credentials or raw test logs.
    try:
        keys = credentials()
        if not keys:
            return 'not configured'
        send(keys, event, message, project)
        return 'accepted'
    except Exception as exc:
        return 'unavailable (' + type(exc).__name__ + ')'
