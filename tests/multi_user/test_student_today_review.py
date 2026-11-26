"""G10复现：按真实模块边界挂载，不改变生产身份/数据。"""
import csv
import hashlib
import json
from pathlib import Path
import sqlite3

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from tests.api.test_student_today import (
    env, auth_on, app, write_binding, seed_ledger, _write_registry,
    approved_fixture as setup_approved,
)
from deeptutor.student_today import ledger_core, service


def module_app(monkeypatch):
    from deeptutor.api import module_routes
    from deeptutor.api.router_loader import RouterLoader
    manifest = json.loads((Path(__file__).parents[2] / 'deeptutor/modules/manifests/mastery.json').read_text())
    references = {
        'deeptutor.api.routers.student_today:router',
        'deeptutor.api.routers.student_today_items:router',
    }
    routes = [row for row in manifest['routes'] if row['reference'] in references]
    assert len(routes) == 2 and all(row['auth'] == 'learning' for row in routes)
    monkeypatch.setattr(module_routes, 'manifests', lambda: {'mastery': {'routes': routes}})
    monkeypatch.setattr(module_routes, 'module_enabled', lambda _: True)
    application = FastAPI()
    module_routes.mount_module_routes(application, RouterLoader(application))
    return application


@pytest.fixture
def module_case(env, mu_isolated_root, auth_on, monkeypatch):
    from deeptutor.multi_user.grants import learner_grant, save_grant
    from deeptutor.multi_user.identity import save_user
    save_user('coach-test', 'fixture-unused-hash', role='admin')
    headers = {}
    pairs = []
    for name, student, surfaces in [('alice', 'stu_A', ['chat', 'reading']), ('bob', 'stu_B', ['reading'])]:
        user = save_user(name, 'fixture-unused-hash', preset='learner')
        grant = learner_grant(user['id']); grant['learning_policy']['allowed_surfaces'] = surfaces
        save_grant(user['id'], grant)
        headers[name] = {'Authorization': 'Bearer ' + auth_on(name, user['id'])}
        pairs.append((user['id'], student))
    write_binding(env, pairs); _write_registry(env, [])
    seed_ledger(env['db'], 'stu_A', ['asg_alice']); seed_ledger(env['db'], 'stu_B', ['asg_bob'])
    return TestClient(module_app(monkeypatch)), headers


def test_module_granted_learner_reaches_own_tasks(module_case):
    client, headers = module_case
    response = client.get('/api/student-today/tasks', headers=headers['alice'])
    assert response.status_code == 200, response.text
    assert [x['assignment_ref']['id'] for x in response.json()['tasks']] == ['asg_alice']


def test_module_auth_errors_have_private_headers(module_case):
    client, headers = module_case
    for supplied, status in [({}, 401), (headers['bob'], 403)]:
        response = client.get('/api/student-today/tasks', headers=supplied)
        assert response.status_code == status
        assert response.headers.get('cache-control') == 'no-store, private'
        assert response.headers.get('pragma') == 'no-cache'
        assert {'authorization', 'cookie'} <= set(v.strip().lower() for v in response.headers.get('vary', '').split(','))


@pytest.mark.parametrize('method,subpath,expected', [
    ('POST', 'items', 409), ('POST', 'submit', 409),
    ('POST', 'hint', 409), ('GET', 'review', 200),
])
def test_module_task_actions_require_chat_surface(module_case, method, subpath, expected):
    client, headers = module_case
    for learner, expected_status in [('alice', expected), ('bob', 403)]:
        ref = {'id': f'asg_{learner}', 'version': 1}
        values = {'params': {'assignment_id': ref['id']}} if method == 'GET' else {
            'json': {'assignment_ref': ref},
        }
        if subpath == 'submit':
            values['json'].update(item={'id': 'eng_item', 'version': 1}, answer='1',
                                  attempt_id='eng_attempt', content_manifest_sha256='0' * 64)
        if subpath == 'hint':
            values['json'].update(item={'id': 'eng_item', 'version': 1},
                                  content_manifest_sha256='0' * 64)
        response = client.request(method, f'/api/student-today/{subpath}', headers=headers[learner], **values)
        assert response.status_code == expected_status, response.text
        if learner == 'alice' and expected == 409:
            assert response.json()['detail']['code'] == 'pending_content'


def rehash(pkg):
    manifest = json.loads((pkg/'manifest.json').read_text())
    for name in manifest['files']: manifest['files'][name] = hashlib.sha256((pkg/name).read_bytes()).hexdigest()
    (pkg/'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False))


@pytest.mark.parametrize('before_check', [True, False])
def test_package_swap_or_withdrawal_never_uses_old_binding(env, app, auth_on, tmp_path, monkeypatch, before_check):
    setup_approved(env, app, auth_on, tmp_path)
    pkg = tmp_path/'fixture_pkg'
    entry = json.loads(env['registry'].read_text())['entries'][0]
    original = service.check_package
    def changed(root):
        if before_check:
            rows = list(csv.DictReader((pkg/'items.csv').open()))
            rows[0]['stem'] = '改变后的工程题面'
            from tests.api.test_student_today import _rewrite_csv
            _rewrite_csv(pkg/'items.csv', rows); rehash(pkg)
            return original(root)
        result = original(root)
        events = json.loads((pkg/'status_events.json').read_text())
        events.append({**events[0], 'event_id': 'withdrawn_fixture', 'event_type': 'withdrawn',
                       'at': '2026-11-21T20:00:00+08:00', 'supersedes_event_id': events[0]['event_id']})
        (pkg/'status_events.json').write_text(json.dumps(events)); rehash(pkg)
        return result
    monkeypatch.setattr(service, 'check_package', changed)
    assert service.resolve_content(entry, [{'id': 'pep_g5u_p8_ex2', 'version': 1}], {'id': 'obj_pep_g5u_p8_decimal_integer', 'version': 1})[0] == 'pending_content'


def test_ledger_identity_and_events_share_snapshot(env):
    seed_ledger(env['db'], 'stu_A', ['asg_snapshot'])
    with sqlite3.connect(env['db']) as writer: writer.execute('PRAGMA journal_mode=WAL')
    with ledger_core.connection(env['db']) as reader:
        with sqlite3.connect(env['db']) as writer: writer.execute('PRAGMA application_id=0')
        assert reader.execute('PRAGMA application_id').fetchone()[0] == ledger_core.APPLICATION_ID
        tasks, _ = ledger_core.replay(reader)
        assert ('stu_A', 'asg_snapshot', 1) in tasks
    with pytest.raises(ledger_core.LedgerError): ledger_core.read_tasks(env['db'])


def test_content_cannot_be_ready_for_different_objective(env, app, auth_on, tmp_path):
    setup_approved(env, app, auth_on, tmp_path, objective={"id": "different_objective", "version": 1})
    response = TestClient(app).get('/api/student-today/tasks', headers={'Authorization': 'Bearer ' + auth_on('a', 'u_a')})
    assert response.json()['tasks'][0]['content_state'] == 'pending_content'


@pytest.mark.parametrize('name', [
    '五上小数乘法_官方例题v1', '五上小数乘法_FineMATH候选v1',
    '五上小数乘法_官方例2v1', '五上小数乘小数_官方原页备审v1',
])
def test_external_prepared_packages_remain_blocked(env, app, auth_on, name):
    import os
    root = os.environ.get('AI_EDU_REVIEW_PACKAGES')
    if not root:
        pytest.skip('外部真实备审资料未配置；不计本项集成验收完成')
    pkg = Path(root)/name
    assert (pkg/'manifest.json').is_file(), f'显式配置的备审包缺失：{name}'
    with (pkg/'items.csv').open() as f: row = next(csv.DictReader(f))
    from tests.api.test_student_today import _task_created, _state, _digest_of
    event = _task_created('stu_A', 'asg_external', [{'id': row['id'], 'version': int(row['version'])}])
    event['payload']['objective_ref'] = json.loads(row['objective_refs'])[0]
    ledger_core.append_event(env['db'], event)
    digest = _digest_of(env['db'], 'stu_A', 'asg_external')
    ledger_core.append_event(env['db'], _state('stu_A', 'asg_external', 'draft', 'issued', digest))
    write_binding(env, [('u_a', 'stu_A')])
    _write_registry(env, [{'assignment_ref': 'asg_external', 'task_digest': digest,
                          'package_root': str(pkg), 'package_manifest_sha256': hashlib.sha256((pkg/'manifest.json').read_bytes()).hexdigest()}])
    response = TestClient(app).get('/api/student-today/tasks', headers={'Authorization': 'Bearer ' + auth_on('a', 'u_a')})
    assert response.status_code == 200
    task = response.json()['tasks'][0]
    assert task['content_state'] == 'pending_content'
    assert task['content_state_code'] == 'check_not_approved'
    assert task['release_ready'] is False


@pytest.mark.parametrize('config', ['bool_schema', 'invalid_utf8', 'unhashable_reference'])
def test_bad_server_config_is_a_503(env, app, auth_on, config):
    write_binding(env, [('u_a', 'stu_A')]); seed_ledger(env['db'], 'stu_A', ['asg_cfg'])
    _write_registry(env, [])
    if config == 'bool_schema': env['binding'].write_text('{"schema_version":true,"bindings":[]}')
    elif config == 'invalid_utf8': env['binding'].write_bytes(b'\xff')
    else:
        _write_registry(env, [{'assignment_ref': {}, 'task_digest': 'a'*64,
                              'package_root': '/fixture-only', 'package_manifest_sha256': 'a'*64}])
    response = TestClient(app).get('/api/student-today/tasks', headers={'Authorization': 'Bearer ' + auth_on('a', 'u_a')})
    assert response.status_code == 503
    assert response.headers['cache-control'] == 'no-store, private'


def test_authenticated_local_prefix_is_not_default_admin(env, app, auth_on):
    write_binding(env, [('local_account', 'stu_A')]); _write_registry(env, [])
    seed_ledger(env['db'], 'stu_A', ['asg_local'])
    response = TestClient(app).get('/api/student-today/tasks', headers={'Authorization': 'Bearer ' + auth_on('local-test', 'local_account')})
    assert response.status_code == 200
    assert response.json()['tasks'][0]['assignment_ref']['id'] == 'asg_local'


def test_approval_read_cannot_mix_an_aba_package_swap(env, app, auth_on, tmp_path, monkeypatch):
    pkg = setup_approved(env, app, auth_on, tmp_path)
    good_reviews = (pkg/'reviews.json').read_bytes()
    reviews = json.loads(good_reviews)
    reviews[0]['checks']['edition'] = 'pending'
    (pkg/'reviews.json').write_text(json.dumps(reviews)); rehash(pkg)
    original_files = {p.name: p.read_bytes() for p in pkg.iterdir() if p.is_file()}
    entry = json.loads(env['registry'].read_text())['entries'][0]
    entry['package_manifest_sha256'] = hashlib.sha256((pkg/'manifest.json').read_bytes()).hexdigest()
    checker = service.check_package
    def swap_and_restore(root):
        (pkg/'reviews.json').write_bytes(good_reviews); rehash(pkg)
        result = checker(root)
        for name, raw in original_files.items(): (pkg/name).write_bytes(raw)
        return result
    monkeypatch.setattr(service, 'check_package', swap_and_restore)
    assert service.resolve_content(entry, [{'id': 'pep_g5u_p8_ex2', 'version': 1}], {'id': 'obj_pep_g5u_p8_decimal_integer', 'version': 1})[0] == 'pending_content'
