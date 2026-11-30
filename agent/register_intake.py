"""Register the Health Assist intake service as the `intake` MCP server in a Hermes home.

Run with the gateway stopped (Compose: `docker compose run --rm hermes-register`, which runs
this after register_medical_mcp.py). It
- adds `mcp_servers.intake` pointing at http://intake:8001/mcp with the nine drafting tools
  and removes the legacy `medical_intake` entry (the retired intake-api);
- enables the Telegram intake plugin (`plugins.enabled` += `medical-intake`, mounted read-only
  at /opt/data/plugins/medical-intake) and lets it start an agent turn in the chat after an
  upload (`plugins.entries.medical-intake.allow_gateway_injection: true`);
- stores the token only in the home's private `.env` as MEDICAL_INTAKE_TOKEN (never in
  config.yaml) and sets HEALTH_INTAKE_ENABLED=1 there.
Existing settings are preserved; private backups of the previous files are written next to
them. Nothing secret is printed.

The scheduled run is created by the operator, who knows the Telegram chat id (never stored
in this repository):

    hermes cron create "every 10m" "Work through pending intake draft requests." \
        --name intake-drafting --skill intake-drafting --monitor-script intake_pending.py \
        --deliver telegram:<chat id>
"""

import argparse
from datetime import datetime, timezone
from pathlib import Path
import re

import yaml

from register_medical_mcp import read_secret, write_private

MCP_URL = 'http://intake:8001/mcp'
PLUGIN = 'medical-intake'
TOOLS = [
    'intake_pending_drafts', 'intake_claim_draft', 'intake_read_page', 'intake_page_image',
    'intake_transcribe', 'intake_propose', 'intake_fail_draft', 'intake_recent_uploads',
    'intake_request_revision',
]


def register(home, token_file):
    home = Path(home).resolve()
    config_path, environment_path = home / 'config.yaml', home / '.env'
    if config_path.is_symlink() or environment_path.is_symlink() or not config_path.is_file():
        raise ValueError('existing regular Hermes configuration is required')
    original = config_path.read_text()
    config = yaml.safe_load(original)
    if not isinstance(config, dict):
        raise ValueError('Hermes configuration must be a mapping')
    servers = config.setdefault('mcp_servers', {})
    if not isinstance(servers, dict):
        raise ValueError('mcp_servers must be a mapping')
    token = read_secret(token_file, 'medical_intake_token')
    servers.pop('medical_intake', None)
    plugins = config.setdefault('plugins', {})
    if not isinstance(plugins, dict):
        raise ValueError('plugins must be a mapping')
    enabled = plugins.setdefault('enabled', [])
    if not isinstance(enabled, list):
        raise ValueError('plugins.enabled must be a list')
    if PLUGIN not in enabled:
        enabled.append(PLUGIN)
    entries = plugins.setdefault('entries', {})
    if not isinstance(entries, dict):
        raise ValueError('plugins.entries must be a mapping')
    entry = entries.setdefault(PLUGIN, {})
    if not isinstance(entry, dict):
        raise ValueError('plugins.entries.medical-intake must be a mapping')
    entry['allow_gateway_injection'] = True
    servers['intake'] = {
        'url': MCP_URL,
        'headers': {'Authorization': 'Bearer ${MEDICAL_INTAKE_TOKEN}'},
        'enabled': True, 'timeout': 120, 'connect_timeout': 30,
        'tools': {'include': TOOLS, 'prompts': False, 'resources': False},
        'sampling': {'enabled': False}, 'elicitation': {'enabled': False},
    }
    environment = environment_path.read_text() if environment_path.exists() else ''
    lines = [line for line in environment.splitlines()
             if not re.match(r'^\s*(?:export\s+)?(?:MEDICAL_INTAKE_TOKEN|HEALTH_INTAKE_ENABLED)\s*=', line)]
    lines.extend(['MEDICAL_INTAKE_TOKEN=' + token, 'HEALTH_INTAKE_ENABLED=1'])
    uid, gid = home.stat().st_uid, home.stat().st_gid
    timestamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    write_private(home / ('config.yaml.before-intake-' + timestamp), original, uid, gid)
    if environment_path.exists():
        write_private(home / ('.env.before-intake-' + timestamp), environment, uid, gid)
    write_private(environment_path, '\n'.join(lines) + '\n', uid, gid)
    write_private(config_path, yaml.safe_dump(config, sort_keys=False), uid, gid)
    return {'status': 'registered', 'server': 'intake', 'tools': TOOLS, 'plugin': PLUGIN, 'backup_created': True}


def main():
    parser = argparse.ArgumentParser(description='Register the intake service MCP server in a Hermes home; stop the gateway first.')
    parser.add_argument('--home', type=Path, default=Path('/opt/data'))
    parser.add_argument('--token-file', type=Path, default=Path('/run/secrets/medical_intake_token'))
    args = parser.parse_args()
    try:
        register(args.home, args.token_file)
    except Exception:
        parser.exit(1, 'Intake registration failed. Check that the gateway is stopped, the Hermes home has a '
                       'config.yaml and the token is mounted; private content is not logged.\n')
    print('Registered the intake MCP server (nine drafting tools) and enabled the Telegram intake plugin. Private '
          'backups created; provider/channel values preserved. Restart the gateway, then create the scheduled run '
          '(agent/register_intake.py docstring). Token not printed.')


if __name__ == '__main__':
    main()
