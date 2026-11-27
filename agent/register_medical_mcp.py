"""Register the Health Assist agent API as the `medical` MCP server in a Hermes home.

Run with the gateway stopped (Compose: `docker compose run --rm hermes-register`). Reads the
agent token from the mounted secret (plain token, or the legacy JSON
`{"medical_api_token": "..."}`), adds `mcp_servers.medical` pointing at
http://agent-api:8000/mcp with the nine read-only tools, and stores the token only in the
home's private `.env` as MEDICAL_API_TOKEN (never in config.yaml). Existing provider,
channel and MCP settings are preserved; private backups of the previous files are written
next to them. Nothing secret is printed.
"""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import tempfile

import yaml


MCP_URL = 'http://agent-api:8000/mcp'
TOOLS = [
    'medical_coverage', 'medical_history', 'medical_summary',
    'wellbeing_coverage', 'wellbeing_history', 'wellbeing_summary',
    'medical_search_documents', 'medical_read_document',
    'medical_assay_history',
]
TOKEN_PATTERN = re.compile(r'[A-Za-z0-9_-]{43,256}', re.ASCII)


def read_secret(path, name):
    """The token in ``path``: the plain value, or the legacy JSON object ``{name: value}``."""
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError('secret file is unavailable')
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError('secret file is unavailable')
        data = handle.read(16385)
    if len(data) > 16384:
        raise ValueError('secret file is too large')
    try:
        text = data.decode('utf-8').strip()
    except UnicodeDecodeError:
        raise ValueError('invalid secret file') from None
    if text.startswith('{'):
        try:
            values = json.loads(text)
        except json.JSONDecodeError:
            raise ValueError('invalid secret JSON') from None
        if not isinstance(values, dict) or set(values) != {name}:
            raise ValueError('unexpected secret JSON keys')
        text = values[name]
    if not isinstance(text, str) or not TOKEN_PATTERN.fullmatch(text):
        raise ValueError('invalid secret value')
    return text


def write_private(path, content, uid, gid):
    descriptor, temporary = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'w') as handle:
            os.fchmod(handle.fileno(), 0o600)
            if os.getuid() == 0:
                os.fchown(handle.fileno(), uid, gid)
            handle.write(content)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def register(home, token_file):
    home = Path(home).resolve()
    config_path = home / 'config.yaml'
    environment_path = home / '.env'
    if not config_path.is_file() or config_path.is_symlink() or environment_path.is_symlink():
        raise ValueError('existing regular Hermes configuration is required')
    original = config_path.read_text()
    config = yaml.safe_load(original)
    if not isinstance(config, dict):
        raise ValueError('Hermes configuration must be a mapping')
    servers = config.setdefault('mcp_servers', {})
    if not isinstance(servers, dict):
        raise ValueError('mcp_servers must be a mapping')
    token = read_secret(token_file, 'medical_api_token')
    servers['medical'] = {
        'url': MCP_URL,
        'headers': {'Authorization': 'Bearer ${MEDICAL_API_TOKEN}'},
        'enabled': True, 'timeout': 30, 'connect_timeout': 30,
        'tools': {'include': TOOLS, 'prompts': False, 'resources': False},
        'sampling': {'enabled': False}, 'elicitation': {'enabled': False},
    }
    environment = environment_path.read_text() if environment_path.exists() else ''
    lines = [line for line in environment.splitlines() if not re.match(r'^\s*(?:export\s+)?MEDICAL_API_TOKEN\s*=', line)]
    lines.append('MEDICAL_API_TOKEN=' + token)
    new_environment = '\n'.join(lines) + '\n'
    uid, gid = home.stat().st_uid, home.stat().st_gid
    timestamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    write_private(home / ('config.yaml.before-medical-' + timestamp), original, uid, gid)
    if environment_path.exists():
        write_private(home / ('.env.before-medical-' + timestamp), environment, uid, gid)
    write_private(environment_path, new_environment, uid, gid)
    write_private(config_path, yaml.safe_dump(config, sort_keys=False), uid, gid)
    return {'status': 'registered', 'server': 'medical', 'tools': TOOLS, 'backup_created': True}


def main():
    parser = argparse.ArgumentParser(description='Register the agent API MCP server in a Hermes home; stop the gateway first.')
    parser.add_argument('--home', type=Path, default=Path('/opt/data'))
    parser.add_argument('--token-file', type=Path, default=Path('/run/secrets/medical_api_token'))
    args = parser.parse_args()
    try:
        register(args.home, args.token_file)
    except Exception:
        parser.exit(1, 'Registration failed. Check that the gateway is stopped, the Hermes home has a config.yaml '
                       '(run setup first), the token is mounted and permissions; private content is not logged.\n')
    print('Registered the medical MCP server (agent-api) with nine read-only tools. Private backups created; '
          'provider/channel values preserved. Restart the gateway. Token not printed.')


if __name__ == '__main__':
    main()
