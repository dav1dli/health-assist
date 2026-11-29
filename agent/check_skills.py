"""Run inside the hermes container (mounted at /opt/health-assist/check_skills.py) as the
Hermes runtime user: checks that the reviewed skills are discoverable and enabled, that their
directories are read-only mounts and that the skills parent stays writable.

    docker compose exec -u 10000 hermes python3 /opt/health-assist/check_skills.py
"""

import errno
import json
import os
from pathlib import Path
import subprocess
import uuid


SKILLS = ('medical-evidence', 'clinician-visit-preparation', 'intake-drafting')


def check():
    if os.getuid() == 0:
        raise ValueError('run this check as the Hermes runtime user, not root')
    home = Path(os.environ.get('HERMES_HOME', '/opt/data'))
    root = home / 'skills'
    probe = root / ('.health-write-probe-' + uuid.uuid4().hex)
    try:
        probe.mkdir(mode=0o700)
        (probe / 'probe.txt').write_text('synthetic permission check\n')
    finally:
        (probe / 'probe.txt').unlink(missing_ok=True)
        if probe.exists():
            probe.rmdir()
    for name in SKILLS:
        directory = root / name
        text = (directory / 'SKILL.md').read_text()
        if not text.startswith('---\nname: ' + name + '\n'):
            raise ValueError('unexpected skill metadata')
        readonly_probe = directory / ('.health-readonly-probe-' + uuid.uuid4().hex)
        try:
            descriptor = os.open(readonly_probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except OSError as error:
            if error.errno != errno.EROFS:
                raise ValueError('expected a read-only mount, not a permission-only denial') from None
        else:
            os.close(descriptor)
            readonly_probe.unlink()
            raise ValueError('approved skill directory is writable')
    if not (root / 'clinician-visit-preparation/briefing-template.md').is_file():
        raise ValueError('briefing template is missing')
    environment = {**os.environ, 'COLUMNS': '240'}
    listed = subprocess.run(['hermes', 'skills', 'list'], check=True, capture_output=True, text=True, env=environment)
    for marker in ('medical-evidence', 'clinician-visit-prepar'):
        lines = [line for line in listed.stdout.splitlines() if marker in line]
        if not lines or not any('enabled' in line for line in lines):
            raise ValueError('reviewed skill is not enabled in the CLI catalog')
    return {'status': 'passed', 'skills': list(SKILLS), 'reviewed_mounts': 'read_only', 'skill_parent': 'writable', 'template': 'present', 'discovery': 'enabled'}


if __name__ == '__main__':
    try:
        result = check()
    except Exception:
        raise SystemExit('Skill check failed. Check runtime identity, read-only mounts, directory access and enabled-skill configuration; private output is not logged.') from None
    print(json.dumps(result, indent=2))