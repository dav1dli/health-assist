import { test } from 'node:test';
import assert from 'node:assert/strict';
import { MENU, hasRole, matchRoute, parentPath, visibleMenu } from '../src/app/menu.ts';

test('the menu is filtered by role', () => {
  const ids = role => visibleMenu(role).map(item => item.id);
  assert.deepEqual(ids('reader'), ids('user'));
  assert.ok(!ids('user').includes('access'));
  assert.deepEqual(ids('admin'), MENU.map(item => item.id));
  assert.deepEqual(ids(null), []);
  assert.ok(hasRole('admin', 'user') && !hasRole('reader', 'user'));
});

test('every menu path is a route and admin items need admin', () => {
  for (const item of MENU) {
    assert.equal(matchRoute(item.path)?.item.id, item.id, item.path);
    assert.equal(item.group === 'admin', item.minRole === 'admin');
  }
});

test('path routes with parameters', () => {
  assert.equal(matchRoute('/').page, 'overview');
  assert.deepEqual(matchRoute('/clinical/labs/lab.synthetic.glucose').params, { metric: 'lab.synthetic.glucose' });
  assert.equal(matchRoute('/clinical/documents/12/').page, 'document');
  assert.deepEqual(matchRoute('/wellbeing/body/blood-pressure').params, { tab: 'blood-pressure' });
  assert.equal(matchRoute('/admin/operations/jobs/abc').page, 'job');
  assert.equal(matchRoute('/nope'), null);
  assert.equal(matchRoute('/clinical/labs/%E0%A4%A'), null);
  assert.equal(parentPath('/clinical/documents/12'), '/clinical/documents');
  assert.equal(matchRoute('/clinical/intake/0b7c').page, 'intake-detail');
  assert.equal(matchRoute('/admin/intake').item.id, 'intake');  // former address
  assert.equal(parentPath('/clinical/intake/0b7c'), '/clinical/intake');
  assert.equal(parentPath('/wellbeing/body/weight'), '/wellbeing/body/weight');
});
