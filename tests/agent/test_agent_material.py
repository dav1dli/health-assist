"""Static checks of the Hermes material in agent/ (ported from the legacy skill and
registration tests). Synthetic values only."""

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
AGENT = ROOT / 'agent'
SKILLS = ('medical-evidence', 'clinician-visit-preparation', 'intake-drafting')


@pytest.fixture(scope='module')
def registration():
    path = AGENT / 'register_medical_mcp.py'
    spec = importlib.util.spec_from_file_location('register_medical_mcp', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_frontmatter_names_and_descriptions():
    for name in SKILLS:
        text = (AGENT / 'skills' / name / 'SKILL.md').read_text()
        assert text.startswith('---\n')
        metadata = yaml.safe_load(text.split('---', 2)[1])
        assert metadata['name'] == name
        assert isinstance(metadata['description'], str) and metadata['description'].startswith('Use when')


def test_visit_workflow_evidence_and_safety_contract():
    directory = AGENT / 'skills' / 'clinician-visit-preparation'
    text = (directory / 'SKILL.md').read_text()
    for tool in ('medical_coverage', 'medical_history', 'medical_summary', 'medical_search_documents',
                 'medical_read_document'):
        assert tool in text
    for requirement in ('briefing-template.md', 'not a clinician-reviewed report', 'patient-reported',
                        'unknown timezone', 'reporting limits', 'Do not repair', 'three to five', 'twelve tool calls',
                        'not approval for an external action'):
        assert requirement in text
    policy = (AGENT / 'instructions' / 'AGENTS.md').read_text()
    assert 'Reviewed skills mounted from the repository are read-only' in policy
    assert 'Do not call `skill_manage`' in policy
    assert 'wellbeing_coverage' in policy
    template = (directory / 'briefing-template.md').read_text()
    for heading in ('Purpose and Priorities', 'Relevant Recorded Evidence', 'Patient-Reported Context',
                    'Uncertainties and Missing Information', 'Questions for the Clinician', 'Review Before Sharing'):
        assert '## ' + heading in template


def test_skill_check_script_matches_the_mounted_skills():
    text = (AGENT / 'check_skills.py').read_text()
    assert "SKILLS = ('medical-evidence', 'clinician-visit-preparation', 'intake-drafting')" in text
    compose = (ROOT / 'containers' / 'compose.yaml').read_text()
    for name in SKILLS:
        assert f'../agent/skills/{name}:/opt/data/skills/{name}:ro' in compose
    assert '../agent/check_skills.py:/opt/health-assist/check_skills.py:ro' in compose
    assert '../agent/scripts/intake_pending.py:/opt/data/scripts/intake_pending.py:ro' in compose
    assert '../agent/plugins/medical-intake:/opt/data/plugins/medical-intake:ro' in compose
    assert 'document-intake' not in compose and not (AGENT / 'skills' / 'document-intake').exists()


def test_tools_match_the_agent_api(registration):
    server = (ROOT / 'src' / 'backend' / 'health_assist' / 'agent_api' / 'mcp_server.py').read_text()
    assert sorted(registration.TOOLS) == sorted(re.findall(r'@server\.tool\(name="([a-z_]+)"', server))
    assert registration.MCP_URL == 'http://agent-api:8000/mcp'


def test_preserves_configuration_and_keeps_token_out_of_yaml(registration, tmp_path):
    config = {'model': {'provider': 'synthetic', 'name': 'synthetic-model'},
              'telegram': {'allowed_users': ['synthetic']},
              'mcp_servers': {'existing': {'url': 'http://synthetic.invalid/mcp'}}}
    (tmp_path / 'config.yaml').write_text(yaml.safe_dump(config))
    (tmp_path / '.env').write_text('OTHER_SECRET=synthetic\nMEDICAL_API_TOKEN=outdated\n')
    token = 'synthetic-' + 't' * 48
    (tmp_path / 'token').write_text(token + '\n')
    registration.register(tmp_path, tmp_path / 'token')
    result = yaml.safe_load((tmp_path / 'config.yaml').read_text())
    assert result['model'] == config['model'] and result['telegram'] == config['telegram']
    assert 'existing' in result['mcp_servers']
    assert result['mcp_servers']['medical']['url'] == 'http://agent-api:8000/mcp'
    assert result['mcp_servers']['medical']['tools']['include'] == registration.TOOLS
    assert token not in (tmp_path / 'config.yaml').read_text()
    environment = (tmp_path / '.env').read_text()
    assert environment.count('MEDICAL_API_TOKEN=') == 1 and 'MEDICAL_API_TOKEN=' + token in environment
    assert 'OTHER_SECRET=synthetic' in environment
    assert (tmp_path / '.env').stat().st_mode & 0o777 == 0o600
    assert list(tmp_path.glob('config.yaml.before-medical-*'))


def test_accepts_the_legacy_json_token(registration, tmp_path):
    token = 'j' * 50
    (tmp_path / 'token.json').write_text(json.dumps({'medical_api_token': token}))
    assert registration.read_secret(tmp_path / 'token.json', 'medical_api_token') == token
    (tmp_path / 'other.json').write_text(json.dumps({'other': token}))
    with pytest.raises(ValueError):
        registration.read_secret(tmp_path / 'other.json', 'medical_api_token')


def test_invalid_token_leaves_config_unchanged(registration, tmp_path):
    (tmp_path / 'config.yaml').write_text('model: synthetic\n')
    (tmp_path / 'token').write_text('short')
    with pytest.raises(ValueError):
        registration.register(tmp_path, tmp_path / 'token')
    assert (tmp_path / 'config.yaml').read_text() == 'model: synthetic\n'


def test_no_operator_specific_content():
    pattern = re.compile(r'(t\.me/|https?://(?!agent-api|intake-api|intake:|synthetic\.invalid|github\.com/NousResearch/)'
                         r'[a-z0-9.-]+\.[a-z]{2,}|\b\d{9,}\b|azure|api[_-]?key\s*[:=])', re.I)
    for path in AGENT.rglob('*'):
        if path.is_file() and path.suffix in ('.md', '.py', '.yaml', '.yml'):
            assert not pattern.search(path.read_text()), path


@pytest.fixture(scope='module')
def intake_registration():
    sys.path.insert(0, str(AGENT))
    spec = importlib.util.spec_from_file_location('register_intake', AGENT / 'register_intake.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_intake_tools_match_the_intake_service(intake_registration):
    server = (ROOT / 'src' / 'backend' / 'health_assist' / 'intake_service' / 'mcp_server.py').read_text()
    assert sorted(intake_registration.TOOLS) == sorted(re.findall(r'@server\.tool\(name="([a-z_]+)"', server))
    assert intake_registration.MCP_URL == 'http://intake:8001/mcp'
    skill = (AGENT / 'skills' / 'intake-drafting' / 'SKILL.md').read_text()
    for tool in intake_registration.TOOLS:
        assert tool in skill
    for rule in ('verbatim', '[unreadable]', 'never guess a digit', 'quote_source', '[SILENT]', 'never decide, accept or file',
                 'untrusted'):
        assert rule in skill
    compose = (ROOT / 'containers' / 'compose.yaml').read_text()
    assert 'register_intake.py --home /opt/data --token-file /run/secrets/medical_intake_token' in compose


def test_intake_registration_keeps_token_out_of_yaml(intake_registration, tmp_path):
    config = {'model': {'provider': 'synthetic'}, 'mcp_servers': {'medical_intake': {'url': 'http://intake-api:8001/mcp'},
                                                                  'medical': {'url': 'http://agent-api:8000/mcp'}}}
    (tmp_path / 'config.yaml').write_text(yaml.safe_dump(config))
    (tmp_path / '.env').write_text('MEDICAL_API_TOKEN=synthetic\nHEALTH_INTAKE_ENABLED=1\n')
    token = 'intake-' + 'i' * 48
    (tmp_path / 'token').write_text(token + '\n')
    intake_registration.register(tmp_path, tmp_path / 'token')
    result = yaml.safe_load((tmp_path / 'config.yaml').read_text())
    assert 'medical_intake' not in result['mcp_servers'] and 'medical' in result['mcp_servers']
    assert result['mcp_servers']['intake']['tools']['include'] == intake_registration.TOOLS
    assert result['plugins']['enabled'] == ['medical-intake']
    assert result['plugins']['entries']['medical-intake'] == {'allow_gateway_injection': True}
    assert token not in (tmp_path / 'config.yaml').read_text()
    environment = (tmp_path / '.env').read_text()
    assert 'MEDICAL_INTAKE_TOKEN=' + token in environment and environment.count('HEALTH_INTAKE_ENABLED=1') == 1
    assert 'MEDICAL_API_TOKEN=synthetic' in environment
    intake_registration.register(tmp_path, tmp_path / 'token')  # again: nothing duplicated
    result = yaml.safe_load((tmp_path / 'config.yaml').read_text())
    assert result['plugins']['enabled'] == ['medical-intake']
    assert (tmp_path / '.env').read_text().count('MEDICAL_INTAKE_TOKEN=') == 1


def test_pending_check_script_prints_ids_only():
    text = (AGENT / 'scripts' / 'intake_pending.py').read_text()
    assert "URL = 'http://intake:8001/v1/pending'" in text and 'print(item)' in text
    assert 'import requests' not in text  # standard library only


def test_pending_check_reads_the_token_hermes_can_read(tmp_path, monkeypatch):
    # The Hermes runtime user cannot read the mounted secret file (owner and mode of the host);
    # the token comes from the environment or from the home's .env written by register_intake.py.
    spec = importlib.util.spec_from_file_location('intake_pending', AGENT / 'scripts' / 'intake_pending.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    token = 'p' * 48
    monkeypatch.delenv('MEDICAL_INTAKE_TOKEN', raising=False)
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(module, 'TOKEN_FILE', str(tmp_path / 'missing'))
    (tmp_path / '.env').write_text('OTHER=1\nMEDICAL_INTAKE_TOKEN=' + token + '\n')
    assert module.token() == token
    monkeypatch.setenv('MEDICAL_INTAKE_TOKEN', 'e' * 48)
    assert module.token() == 'e' * 48
    monkeypatch.delenv('MEDICAL_INTAKE_TOKEN')
    (tmp_path / '.env').write_text('MEDICAL_INTAKE_TOKEN=short\n')
    with pytest.raises(OSError):
        module.token()


@pytest.fixture(scope='module')
def plugin():
    spec = importlib.util.spec_from_file_location('medical_intake', AGENT / 'plugins' / 'medical-intake' / '__init__.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_plugin_captions_and_service(plugin):
    assert plugin.CAPTION_DRAFT.match('intake draft') and plugin.CAPTION_DRAFT.match(' Intake  Draft ')
    assert plugin.CAPTION_DRAFT.match('medical-intake consent-configured-model')
    assert plugin.CAPTION_STORE.match('intake') and not plugin.CAPTION_DRAFT.match('intake')
    assert not re.match(plugin.CAPTION_ANY, 'please file this') and re.match(plugin.CAPTION_ANY, 'INTAKE')
    assert plugin.SERVICE == 'http://intake:8001'
    text = (AGENT / 'plugins' / 'medical-intake' / '__init__.py').read_text()
    for path in ('/v1/chat/upload', '/v1/chat/review-card', '/v1/chat/review-intent', '/v1/pending'):
        assert path in text
    assert 'intake-api' not in text and 'file-unverified' not in text  # no filing from the chat
    assert 'group=-10' in text and 'ApplicationHandlerStop' in text and 'inject_message' in text


def test_plugin_authorization_and_card(plugin, monkeypatch):
    class Obj:
        def __init__(self, **kw):
            self.__dict__.update(kw)
    monkeypatch.setenv('TELEGRAM_ALLOWED_USERS', '111111111, 222222222')
    private = Obj(effective_user=Obj(id=111111111, is_bot=False), effective_chat=Obj(id=111111111, type='private'))
    group = Obj(effective_user=Obj(id=111111111, is_bot=False), effective_chat=Obj(id=-5, type='group'))
    stranger = Obj(effective_user=Obj(id=333333333, is_bot=False), effective_chat=Obj(id=333333333, type='private'))
    assert plugin.authorized(private) and not plugin.authorized(group) and not plugin.authorized(stranger)
    card = {'filename': 'synthetic.pdf', 'revision': 2, 'proposal': {
        'document_type': 'pharmacy_receipt', 'title': 'Synthetic receipt',
        'pharmacy': {'page': 1, 'source_text': 'TOTAL 383,80', 'quote_source': 'transcription', 'total_price': '383.80',
                     'currency': 'EUR', 'items': []},
        'clarifications': ['Is the date the sale date?']}}
    text = plugin.review_text(card)
    assert 'revision 2' in text and 'p.1 image: TOTAL 383,80' in text and 'Open question: Is the date' in text
    assert 'confirm it in Health Assist' in text and len(text) <= 3800


def test_plugin_token_from_the_environment(plugin, monkeypatch, tmp_path):
    monkeypatch.setenv('MEDICAL_INTAKE_TOKEN', 'k' * 48)
    assert plugin.service_token() == 'k' * 48
    monkeypatch.setenv('MEDICAL_INTAKE_TOKEN', 'short')
    monkeypatch.setenv('MEDICAL_INTAKE_TOKEN_FILE', str(tmp_path / 'missing'))
    with pytest.raises(ValueError):
        plugin.service_token()


def test_plugin_names_the_id_to_link(plugin):
    class Obj:
        def __init__(self, **kw):
            self.__dict__.update(kw)
    update = Obj(effective_user=Obj(id=111111111))
    hint = plugin.link_hint(plugin.IntakeRefused('this Telegram user is not linked to Health Assist'), update)
    assert 'access link-telegram 111111111' in hint
    assert plugin.link_hint(plugin.IntakeRefused('the file is empty'), update) == ''
