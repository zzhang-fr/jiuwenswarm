import assert from 'node:assert/strict';
import test from 'node:test';

import { consumedCloseApplies } from '../node_modules/.cache/consumed-send-close/consumedSendClose.mjs';

const close = (requestId) => ({
  session_id: 's1', request_id: requestId, is_processing: false, is_complete: true, consumed: true,
});

test('a closing status that no plugin consumed applies as before', () => {
  const status = { session_id: 's1', request_id: 'r1', is_processing: false, is_complete: true };
  assert.equal(consumedCloseApplies(status, false, undefined), true);
  assert.equal(consumedCloseApplies(status, true, 'r2'), true);
});

test('a consumed close frees the chat while it waits on that very send', () => {
  // The chat sent r1 and no turn took it over.
  assert.equal(consumedCloseApplies(close('r1'), true, 'r1'), true);
});

test('a consumed close is ignored once a second send started, before its processing event', () => {
  // The chat sent r1, then r2; r2's turn was admitted but its processing_status(true) has not arrived.
  assert.equal(consumedCloseApplies(close('r1'), true, 'r2'), false);
});

test('a consumed close is ignored once a turn announced itself', () => {
  // A processing_status(true) took the local send over: the pending mark is gone, the turn's own close frees the chat.
  assert.equal(consumedCloseApplies(close('r1'), false, 'r1'), false);
});

test('a consumed close without a request id frees nothing', () => {
  assert.equal(consumedCloseApplies(close(undefined), true, 'r1'), false);
  assert.equal(consumedCloseApplies(close(''), true, ''), false);
});
