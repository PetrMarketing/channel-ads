import { test } from 'node:test';
import assert from 'node:assert/strict';
import { webcrypto } from 'node:crypto';
import { aiRequestKey, finishAiRequest } from './aiRequest.js';
globalThis.crypto ??= webcrypto;
const entries = new Map();
globalThis.sessionStorage = {
  getItem: (key) => entries.get(key) ?? null,
  setItem: (key, value) => entries.set(key, value),
  removeItem: (key) => entries.delete(key),
};

test('network interruption and in-progress response keep key; completed request gets new key', () => {
  const key = aiRequestKey('post', { prompt: 'hello' });
  assert.equal(aiRequestKey('post', { prompt: 'hello' }), key);
  finishAiRequest('post', new Error('network disconnected'));
  assert.equal(aiRequestKey('post', { prompt: 'hello' }), key);
  finishAiRequest('post', { status: 409 });
  assert.equal(aiRequestKey('post', { prompt: 'hello' }), key);
  finishAiRequest('post');
  assert.notEqual(aiRequestKey('post', { prompt: 'hello' }), key);
});

test('changed payload, scope, and confirmed failure start separate operations', () => {
  const key = aiRequestKey('design:1', {});
  assert.notEqual(aiRequestKey('design:2', {}), key);
  const changed = aiRequestKey('design:1', { changed: true });
  assert.notEqual(changed, key);
  finishAiRequest('design:1', { status: 503 });
  assert.notEqual(aiRequestKey('design:1', { changed: true }), changed);
});
