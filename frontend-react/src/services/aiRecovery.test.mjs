import { test } from 'node:test';
import assert from 'node:assert/strict';
import { webcrypto } from 'node:crypto';
import { aiRequestKey, finishAiRequest } from './aiRequest.js';
import { readApiResponse } from './apiResponse.js';
import { designStep, publicationNote } from './aiDesignState.js';
globalThis.crypto ??= webcrypto;
const entries = new Map();
globalThis.sessionStorage = { getItem: k => entries.get(k) ?? null, setItem: (k,v) => entries.set(k,v), removeItem: k => entries.delete(k) };

test('lost response after commit and proxy timeout preserve operation across module reload', async () => {
  for (const status of [200, 502, 504]) {
    const scope = `proxy:${status}`;
    const key = aiRequestKey(scope, { prompt: 'paid result' });
    let failure;
    try { await readApiResponse(new Response('<html>gateway interrupted</html>', {status})); }
    catch (e) { failure = e; }
    assert.equal(failure.outcomeUnknown, true);
    assert.match(failure.message, /Повторите запрос/);
    finishAiRequest(scope, failure);
    const restored = await import(`./aiRequest.js?reload=${status}`);
    assert.equal(restored.aiRequestKey(scope, { prompt: 'paid result' }), key);
    assert.deepEqual(await readApiResponse(Response.json({ success:true, result_text:'saved' })), { success:true, result_text:'saved' });
    finishAiRequest(scope);
    assert.notEqual(aiRequestKey(scope, { prompt: 'paid result' }), key);
  }
});

test('confirmed API failure displays its reason and permits a new attempt', async () => {
  const key = aiRequestKey('failed', {});
  let failure;
  try { await readApiResponse(Response.json({ detail:'Токены возвращены' }, { status:503 })); }
  catch (e) { failure = e; }
  assert.equal(failure.status, 503);
  assert.equal(failure.message, 'Токены возвращены');
  finishAiRequest('failed', failure);
  assert.notEqual(aiRequestKey('failed', {}), key);
});

test('HTTP error never succeeds merely because payload says success', async () => {
  await assert.rejects(readApiResponse(Response.json({ success:true }, {status:500})), {status:500});
});

test('reload recovers each paid design/lead magnet phase to an existing screen', () => {
  for (const [session, expected] of [
    [{status:'survey'},'survey'],
    [{status:'generating', descriptions:['saved half']},'choose'],
    [{status:'applied'},'lm_survey'],
    [{status:'choose_lm'},'lm_survey'],
    [{status:'lm_uploaded'},'lm_survey'],
    [{status:'lm_idea_chosen',lm_ideas:[{}]},'lm_choose_idea'],
    [{status:'lm_generated',lm_content:'paid content'},'lm_preview'],
    [{status:'completed',lm_content:'paid content'},'done'],
    [{status:'failed',descriptions:['saved half']},'done'],
  ]) assert.equal(designStep(session), expected);
});

test('unconfirmed publication stays visible after reload; confirmed one clears warning', () => {
  assert.match(publicationNote('draft'), /сохранён.*не подтверждена/);
  assert.match(publicationNote('unknown'), /проверьте канал/);
  assert.equal(publicationNote('published'), '');
  assert.equal(publicationNote(null), '');
});
