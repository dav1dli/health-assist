# NOT USED: kept for reference until intake is rebuilt (docs/backlog.md "Intake rework").
# It registers the legacy draft-only intake MCP service (intake-api:8001), which Health
# Assist does not run; agent/README.md explains why the intake plugin is not registered.
import argparse
from datetime import datetime, timezone
from pathlib import Path
import re

import yaml

from register_medical_mcp import read_secret, write_private


def register(home, token_file):
    home = Path(home)
    config_path, environment_path = home / 'config.yaml', home / '.env'
    if config_path.is_symlink() or environment_path.is_symlink() or not config_path.is_file():
        raise ValueError('existing regular configuration is required')
    original = config_path.read_text()
    config = yaml.safe_load(original)
    if not isinstance(config, dict):
        raise ValueError('configuration must be a mapping')
    servers = config.setdefault('mcp_servers', {})
    if not isinstance(servers, dict):
        raise ValueError('mcp_servers must be a mapping')
    token = read_secret(token_file, 'medical_intake_token')
    servers['medical_intake'] = {
        'url': 'http://intake-api:8001/mcp', 'headers': {'Authorization': 'Bearer ${MEDICAL_INTAKE_TOKEN}'},
        'enabled': True, 'timeout': 150, 'connect_timeout': 30,
        'tools': {'include': ['intake_find_document', 'intake_recent_uploads', 'intake_read_page', 'intake_propose'], 'prompts': False, 'resources': False},
        'sampling': {'enabled': False}, 'elicitation': {'enabled': False},
    }
    environment = environment_path.read_text() if environment_path.exists() else ''
    lines = [line for line in environment.splitlines() if not re.match(r'^\s*(?:export\s+)?(?:MEDICAL_INTAKE_TOKEN|HEALTH_INTAKE_ENABLED)\s*=', line)]
    lines.extend(['MEDICAL_INTAKE_TOKEN=' + token, 'HEALTH_INTAKE_ENABLED=1'])
    uid, gid = home.stat().st_uid, home.stat().st_gid
    timestamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    write_private(home / ('config.yaml.before-intake-' + timestamp), original, uid, gid)
    if environment_path.exists():
        write_private(home / ('.env.before-intake-' + timestamp), environment, uid, gid)
    write_private(environment_path, '\n'.join(lines) + '\n', uid, gid)
    write_private(config_path, yaml.safe_dump(config, sort_keys=False), uid, gid)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Opt-in draft-only intake registration; stop Hermes first.')
    parser.add_argument('--home', type=Path, default=Path('/opt/data'))
    parser.add_argument('--token-file', type=Path, default=Path('/run/secrets/medical_intake_token'))
    args = parser.parse_args()
    try:
        register(args.home, args.token_file)
    except Exception:
        parser.exit(1, 'Intake registration failed; private values are not logged.\n')
    print('Registered draft-only intake. Backups created; model and channel configuration preserved. No approval tools enabled.')