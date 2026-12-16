import test from 'node:test';
import assert from 'node:assert/strict';
import { campaignList, CAMPAIGN_FIELDS, CAMPAIGN_SCHEMA, CAMPAIGN_SQL } from './campaign.js';

const row = ['strategy18', '7', 'Acme Games', 'hi@acme.test', 'Company', '2', null, 'A game', null, 'TX',
  '3/2/2026', '2026-03-02', null, null, null, 'Confirmed game studio', null,
  'campaign/strategy18/0007-acme-games.md', 'https://pub.example/campaign/strategy18/0007-acme-games.md'];

test('campaign rows come back as named fields with numeric id and email count', async () => {
  const calls = [];
  const out = await campaignList({}, async (_env, statements) => { calls.push(statements); return [[row]]; });
  assert.deepEqual(calls, [[[CAMPAIGN_SQL]]]);
  assert.equal(out.leads.length, 1);
  assert.deepEqual(Object.keys(out.leads[0]), CAMPAIGN_FIELDS);
  assert.equal(out.leads[0].id, 7);
  assert.equal(out.leads[0].emails_found, 2);
  assert.equal(out.leads[0].website, null);
  assert.equal(out.leads[0].details_key, 'campaign/strategy18/0007-acme-games.md');
});

test('a missing table is created once, then the read is repeated', async () => {
  const calls = [];
  const out = await campaignList({}, async (_env, statements) => {
    calls.push(statements);
    if (calls.length === 1) throw new Error('SQLITE_ERROR: no such table: research_campaign');
    return calls.length === 2 ? [[]] : [[]];
  });
  assert.deepEqual(calls[1], [[CAMPAIGN_SCHEMA]]);
  assert.deepEqual(calls[2], [[CAMPAIGN_SQL]]);
  assert.deepEqual(out, { leads: [] });
});
