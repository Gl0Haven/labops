import test from 'node:test';
import assert from 'node:assert/strict';
import {
  canAutoFollowChatLatest,
  canRefreshChatDelta,
  chatHandoffStateLabel,
  chatHandoffTargetLabel,
  chatSourceLabel,
  hasChatHandoffReply,
  mergeChatHandoffs,
  replaceChatHandoffs,
  mergeChatDelta
} from '../main/ets/data/ChatDelta.ts';

function item(id) {
  return { id };
}

function page(messages, afterMessageId = undefined) {
  return { messages, afterMessageId };
}

function refreshState(overrides = {}) {
  return {
    activeTab: 'assistant',
    appHidden: false,
    loading: false,
    showConversationList: false,
    polling: false,
    chatSending: false,
    olderMessagesLoading: false,
    selectedConversationId: 'conversation-1',
    draft: '',
    ...overrides
  };
}

test('server delta appends each new message once and a tail delta is a no-op', () => {
  const current = [item('u1'), item('a1')];
  const appended = mergeChatDelta(current, page([item('a2'), item('a2')], 'a1'));
  assert.deepEqual(appended.messages.map((value) => value.id), ['u1', 'a1', 'a2']);
  assert.equal(appended.changed, true);
  assert.equal(appended.replaced, false);

  const tail = mergeChatDelta(appended.messages, page([], 'a2'));
  assert.deepEqual(tail.messages.map((value) => value.id), ['u1', 'a1', 'a2']);
  assert.equal(tail.changed, false);
});

test('legacy latest-page overlap appends only the unseen suffix', () => {
  const result = mergeChatDelta(
    [item('m1'), item('m2'), item('m3')],
    page([item('m2'), item('m3'), item('m4')])
  );
  assert.deepEqual(result.messages.map((value) => value.id), ['m1', 'm2', 'm3', 'm4']);
  assert.equal(result.replaced, false);
});

test('legacy page without overlap replaces the visible tail so older pagination remains reachable', () => {
  const result = mergeChatDelta(
    [item('old-1'), item('old-2')],
    page([item('new-1'), item('new-2')])
  );
  assert.deepEqual(result.messages.map((value) => value.id), ['new-1', 'new-2']);
  assert.equal(result.replaced, true);
});

test('a retained draft does not suppress a foreground read refresh', () => {
  assert.equal(canRefreshChatDelta(refreshState({ draft: '保留几天的草稿' })), true);
  assert.equal(canRefreshChatDelta(refreshState({ chatSending: true, draft: '草稿' })), false);
  assert.equal(canRefreshChatDelta(refreshState({ olderMessagesLoading: true, draft: '草稿' })), false);
});

test('focused input prevents automatic scrolling while the message list may still update', () => {
  const base = {
    followLatest: true,
    activeTab: 'assistant',
    paired: true,
    appHidden: false,
    inputFocused: false
  };
  assert.equal(canAutoFollowChatLatest(base), true);
  assert.equal(canAutoFollowChatLatest({ ...base, inputFocused: true }), false);
});

test('handoff snapshots update in place and repeated legacy pages do not duplicate cards', () => {
  const first = {
    requestId: 'delivery-1',
    parentRequestId: 'chat-1',
    state: 'awaiting_desktop',
    targetKind: 'codex',
    targetLabel: '训练实施'
  };
  const initial = mergeChatHandoffs([], [first, first]);
  assert.equal(initial.changed, true);
  assert.deepEqual(initial.handoffs, [first]);

  const updated = mergeChatHandoffs(initial.handoffs, [{
    requestId: 'delivery-1',
    parentRequestId: 'chat-1',
    state: 'replied'
  }]);
  assert.equal(updated.changed, true);
  assert.deepEqual(updated.handoffs, [{ ...first, state: 'replied' }]);

  const replay = mergeChatHandoffs(updated.handoffs, [{ ...first, state: 'replied' }]);
  assert.equal(replay.changed, false);
  assert.deepEqual(replay.handoffs, updated.handoffs);

  const cleaned = mergeChatHandoffs([first, first], []);
  assert.equal(cleaned.changed, true);
  assert.deepEqual(cleaned.handoffs, [first]);
});

test('a present handoff snapshot removes rows omitted by the latest conversation read', () => {
  const old = {
    requestId: 'delivery-old',
    parentRequestId: 'chat-1',
    state: 'queued',
    targetKind: 'codex'
  };
  const current = [old, {
    requestId: 'delivery-keep',
    parentRequestId: 'chat-2',
    state: 'running',
    targetKind: 'claude'
  }];
  const snapshot = replaceChatHandoffs(current, [current[1]]);
  assert.equal(snapshot.changed, true);
  assert.deepEqual(snapshot.handoffs, [current[1]]);
  const replay = replaceChatHandoffs(snapshot.handoffs, [current[1]]);
  assert.equal(replay.changed, false);
});

test('materialized external reply suppresses only its matching replied handoff', () => {
  const handoff = {
    requestId: 'delivery-1',
    parentRequestId: 'chat-1',
    state: 'replied',
    targetKind: 'codex',
    replyMessageId: 'handoff-1'
  };
  const external = {
    id: 'handoff-1',
    requestId: 'chat-1',
    parentRequestId: 'chat-1',
    source: 'codex',
    external: true
  };
  assert.equal(hasChatHandoffReply([external], handoff), true);
  assert.equal(hasChatHandoffReply([{ ...external, id: 'handoff-2' }], handoff), false);
  assert.equal(hasChatHandoffReply([external], { ...handoff, replyMessageId: 'other-reply' }), false);
  assert.equal(hasChatHandoffReply([external], { ...handoff, replyMessageId: undefined }), false);
});

test('handoff and message source labels distinguish progress from original-thread replies', () => {
  assert.equal(chatHandoffStateLabel('awaiting_desktop'), '等待桌面端领取');
  assert.equal(chatHandoffStateLabel('sent'), '桌面已接收');
  assert.equal(chatHandoffTargetLabel({ requestId: 'd1', parentRequestId: 'c1', state: 'queued', targetKind: 'claude' }), 'Claude');
  assert.equal(chatHandoffTargetLabel({ requestId: 'd1', parentRequestId: 'c1', state: 'queued', targetLabel: '训练实施' }), '训练实施');
  assert.equal(chatSourceLabel('server'), 'DeepSeek');
  assert.equal(chatSourceLabel('codex', true), 'Codex 原对话');
  assert.equal(chatSourceLabel('server', true), '原线程回复');
});
