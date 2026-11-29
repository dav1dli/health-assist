"""Scheduled check for the intake-drafting cron job (mounted read-only into the Hermes home
as scripts/intake_pending.py). Prints the ids of open intake draft requests, one per line,
so Hermes runs the agent only when they change. Standard library only; prints nothing
secret or private. Exit 1 when the intake service cannot be asked (Hermes reports a failing
monitor).

The token comes from, in order: the environment (MEDICAL_INTAKE_TOKEN), the Hermes home's
.env where register_intake.py stored it (readable by the Hermes runtime user), or the
mounted secret file (readable only when its owner matches the runtime user)."""

import json
import os
import re
import sys
import urllib.request

URL = 'http://intake:8001/v1/pending'
TOKEN_NAME = 'MEDICAL_INTAKE_TOKEN'
TOKEN_FILE = '/run/secrets/medical_intake_token'
TOKEN = re.compile(r'[A-Za-z0-9_-]{43,256}')


def token() -> str:
    value = os.environ.get(TOKEN_NAME, '').strip()
    if TOKEN.fullmatch(value):
        return value
    home = os.environ.get('HERMES_HOME', '/opt/data')
    try:
        with open(os.path.join(home, '.env'), encoding='utf-8') as handle:
            for line in handle.read(1 << 20).splitlines():
                match = re.match(r'^\s*(?:export\s+)?' + TOKEN_NAME + r'\s*=\s*["\']?([A-Za-z0-9_-]+)["\']?\s*$', line)
                if match and TOKEN.fullmatch(match.group(1)):
                    return match.group(1)
    except OSError:
        pass
    with open(TOKEN_FILE, encoding='utf-8') as handle:
        value = handle.read(300).strip()
    if not TOKEN.fullmatch(value):
        raise ValueError('no valid intake token')
    return value


def main() -> int:
    try:
        token_value = token()
        request = urllib.request.Request(URL, data=b'{}', method='POST', headers={
            'Authorization': 'Bearer ' + token_value, 'Content-Type': 'application/json', 'Host': 'intake:8001'})
        with urllib.request.urlopen(request, timeout=15) as response:
            items = json.load(response)['data']['items']
    except Exception as exc:  # noqa: BLE001 - report the kind only
        print(f'intake service check failed ({type(exc).__name__})', file=sys.stderr)
        return 1
    for item in sorted(item['id'] for item in items):
        print(item)
    return 0


if __name__ == '__main__':
    sys.exit(main())
