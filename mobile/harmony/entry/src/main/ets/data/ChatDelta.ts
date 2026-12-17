/**
 * Small, ArkUI-free helpers for the foreground chat delta path.
 *
 * The legacy gateway can return a latest-page snapshot instead of honoring
 * afterMessageId.  Keeping the merge here makes that compatibility rule
 * executable in the Node regression tests as well as in the page.
 */

export interface ChatDeltaItem {
  id: string;
}

export interface ChatDeltaPage<T extends ChatDeltaItem> {
  afterMessageId?: string;
  messages: Array<T>;
}

export interface ChatDeltaMerge<T extends ChatDeltaItem> {
  messages: Array<T>;
  changed: boolean;
  replaced: boolean;
}

/**
 * Read-only delivery progress attached to a chat history page.  The gateway
 * may omit the optional target labels, so the UI must retain the stable IDs
 * and state without inventing a target.
 */
export interface ChatHandoffItem {
  requestId: string;
  parentRequestId: string;
  state: string;
  targetKind?: string;
  targetLabel?: string;
  replyMessageId?: string;
}

export interface ChatHandoffMerge {
  handoffs: Array<ChatHandoffItem>;
  changed: boolean;
}

/** Only the provenance fields needed to decide whether a reply is already visible. */
export interface ChatMessageProvenance {
  id: string;
  requestId?: string;
  parentRequestId?: string;
  source?: string;
  external?: boolean;
  untrusted?: boolean;
}

export interface ChatDeltaEligibility {
  activeTab: string;
  appHidden: boolean;
  loading: boolean;
  showConversationList: boolean;
  polling: boolean;
  chatSending: boolean;
  olderMessagesLoading: boolean;
  selectedConversationId: string;
  // Kept in the input contract to make it explicit that a retained draft
  // does not suppress a read-only message refresh.
  draft?: string;
}

export interface ChatFollowState {
  followLatest: boolean;
  activeTab: string;
  paired: boolean;
  appHidden: boolean;
  inputFocused: boolean;
}

function hasId<T extends ChatDeltaItem>(items: Array<T>, id: string): boolean {
  for (let index: number = 0; index < items.length; index += 1) {
    if (items[index].id === id) {
      return true;
    }
  }
  return false;
}

function appendUnique<T extends ChatDeltaItem>(target: Array<T>, items: Array<T>): boolean {
  let changed: boolean = false;
  items.forEach((item: T) => {
    if (item.id.length > 0 && !hasId(target, item.id)) {
      target.push(item);
      changed = true;
    }
  });
  return changed;
}

function handoffIdentity(item: ChatHandoffItem): string {
  const requestId: string = item.requestId.trim();
  if (requestId.length > 0) {
    return 'request:' + requestId;
  }
  const parentRequestId: string = item.parentRequestId.trim();
  if (parentRequestId.length > 0) {
    return 'parent:' + parentRequestId + '\u0000' + item.targetKind?.trim();
  }
  return '';
}

function handoffEqual(left: ChatHandoffItem, right: ChatHandoffItem): boolean {
  return left.requestId === right.requestId && left.parentRequestId === right.parentRequestId &&
    left.state === right.state && left.targetKind === right.targetKind && left.targetLabel === right.targetLabel &&
    left.replyMessageId === right.replyMessageId;
}

function mergedHandoff(previous: ChatHandoffItem | undefined, incoming: ChatHandoffItem): ChatHandoffItem {
  const result: ChatHandoffItem = {
    requestId: incoming.requestId.trim(),
    parentRequestId: incoming.parentRequestId.trim(),
    state: incoming.state.trim()
  };
  const targetKind: string = incoming.targetKind?.trim() || previous?.targetKind?.trim() || '';
  const targetLabel: string = incoming.targetLabel?.trim() || previous?.targetLabel?.trim() || '';
  const replyMessageId: string = incoming.replyMessageId?.trim() || previous?.replyMessageId?.trim() || '';
  if (targetKind.length > 0) {
    result.targetKind = targetKind;
  }
  if (targetLabel.length > 0) {
    result.targetLabel = targetLabel;
  }
  if (replyMessageId.length > 0) {
    result.replyMessageId = replyMessageId;
  }
  return result;
}

/**
 * Merge status snapshots by delivery request ID while retaining the first
 * visible order.  This makes repeated legacy latest-page responses harmless
 * and lets a later read-only page update pending -> replied in place.
 */
export function mergeChatHandoffs(
  current: Array<ChatHandoffItem>,
  incoming: Array<ChatHandoffItem>
): ChatHandoffMerge {
  const handoffs: Array<ChatHandoffItem> = [];
  let changed: boolean = false;
  current.forEach((item: ChatHandoffItem) => {
    const normalized: ChatHandoffItem = mergedHandoff(undefined, item);
    const identity: string = handoffIdentity(normalized);
    if (identity.length === 0) {
      changed = true;
      return;
    }
    let found: number = -1;
    for (let index: number = 0; index < handoffs.length; index += 1) {
      if (handoffIdentity(handoffs[index]) === identity) {
        found = index;
        break;
      }
    }
    if (found >= 0) {
      const merged: ChatHandoffItem = mergedHandoff(handoffs[found], normalized);
      if (!handoffEqual(handoffs[found], merged)) {
        handoffs[found] = merged;
      }
      changed = true;
      return;
    }
    handoffs.push(normalized);
    if (!handoffEqual(item, normalized)) {
      changed = true;
    }
  });
  incoming.forEach((item: ChatHandoffItem) => {
    const normalized: ChatHandoffItem = mergedHandoff(undefined, item);
    const identity: string = handoffIdentity(normalized);
    if (identity.length === 0) {
      return;
    }
    let found: number = -1;
    for (let index: number = 0; index < handoffs.length; index += 1) {
      if (handoffIdentity(handoffs[index]) === identity) {
        found = index;
        break;
      }
    }
    if (found < 0) {
      handoffs.push(normalized);
      changed = true;
      return;
    }
    const merged: ChatHandoffItem = mergedHandoff(handoffs[found], normalized);
    if (!handoffEqual(handoffs[found], merged)) {
      handoffs[found] = merged;
      changed = true;
    }
  });
  return { handoffs: handoffs, changed: changed };
}

/**
 * A present ``handoffs`` field is a complete recent-50 snapshot, not a
 * delta.  Replace omitted rows so revoked or expired requests cannot remain
 * visible, while still normalising duplicate rows in the snapshot.
 */
export function replaceChatHandoffs(
  current: Array<ChatHandoffItem>,
  snapshot: Array<ChatHandoffItem>
): ChatHandoffMerge {
  const next: Array<ChatHandoffItem> = mergeChatHandoffs([], snapshot).handoffs;
  let changed: boolean = current.length !== next.length;
  if (!changed) {
    for (let index: number = 0; index < current.length; index += 1) {
      if (!handoffEqual(current[index], next[index])) {
        changed = true;
        break;
      }
    }
  }
  return { handoffs: next, changed: changed };
}

/**
 * A materialized external reply is already rendered in the original chat.
 * Modern gateways provide the exact ChatMessage ID.  Without that field the
 * shared parent request is ambiguous when one question fans out to targets.
 */
export function hasChatHandoffReply(
  messages: Array<ChatMessageProvenance>,
  handoff: ChatHandoffItem
): boolean {
  const replyMessageId: string = handoff.replyMessageId?.trim() || '';
  if (replyMessageId.length === 0) {
    // Old gateways do not identify the exact materialized reply.  A shared
    // parent request can fan out to multiple targets, so parent-only matching
    // is not safe and must not hide any card.
    return false;
  }
  return messages.some((message: ChatMessageProvenance) => message.id === replyMessageId);
}

export function chatHandoffStateLabel(state: string): string {
  const normalized: string = state.trim().toLowerCase();
  if (normalized === 'awaiting_desktop') {
    return '等待桌面端领取';
  }
  if (normalized === 'queued') {
    return '排队中';
  }
  if (normalized === 'running') {
    return '桌面端处理中';
  }
  if (normalized === 'sent') {
    return '桌面已接收';
  }
  if (normalized === 'replied') {
    return '已收到原线程回复';
  }
  if (normalized === 'review') {
    return '等待审批';
  }
  if (normalized === 'failed') {
    return '桌面端处理失败';
  }
  if (normalized === 'cancelled') {
    return '已取消';
  }
  if (normalized === 'unknown' || normalized.length === 0) {
    return '状态未知';
  }
  return normalized.length > 0 ? state.trim() : '状态未知';
}

export function chatHandoffTargetLabel(item: ChatHandoffItem): string {
  if (item.targetLabel !== undefined && item.targetLabel.trim().length > 0) {
    return item.targetLabel.trim();
  }
  const kind: string = item.targetKind?.trim().toLowerCase() || '';
  if (kind === 'codex') {
    return 'Codex';
  }
  if (kind === 'claude') {
    return 'Claude';
  }
  return '桌面端';
}

export function chatSourceLabel(source: string, external: boolean = false): string {
  const normalized: string = source.trim().toLowerCase();
  if (normalized === 'codex') {
    return external ? 'Codex 原对话' : 'Codex';
  }
  if (normalized === 'claude') {
    return external ? 'Claude 原对话' : 'Claude';
  }
  if (normalized.length === 0 || normalized === 'server' || normalized === 'deepseek' || normalized === 'assistant') {
    return external ? '原线程回复' : 'DeepSeek';
  }
  if (external) {
    return '原线程回复 · ' + source.trim();
  }
  return source.trim();
}

/**
 * Merge a delta or a legacy latest-page response into the visible tail.
 * ``replaced`` tells the caller to refresh pagination metadata only when the
 * response was a full/latest-page replacement; normal delta appends must not
 * disturb the older-page cursor.
 */
export function mergeChatDelta<T extends ChatDeltaItem>(
  current: Array<T>,
  page: ChatDeltaPage<T>
): ChatDeltaMerge<T> {
  if (page.messages.length === 0) {
    return { messages: current, changed: false, replaced: false };
  }

  if (current.length === 0) {
    const messages: Array<T> = [];
    const changed: boolean = appendUnique(messages, page.messages);
    return { messages, changed, replaced: changed };
  }

  const last: string = current[current.length - 1].id;
  const messages: Array<T> = current.slice();
  if (page.afterMessageId === last) {
    return { messages, changed: appendUnique(messages, page.messages), replaced: false };
  }

  // Older gateways return their latest page even when afterMessageId is
  // ignored.  Append only the portion after the visible tail.
  let overlap: number = -1;
  for (let index: number = 0; index < page.messages.length; index += 1) {
    if (page.messages[index].id === last) {
      overlap = index;
      break;
    }
  }
  if (overlap >= 0) {
    return {
      messages,
      changed: appendUnique(messages, page.messages.slice(overlap + 1)),
      replaced: false
    };
  }

  // The visible tail fell out of the legacy latest page.  Replacing with the
  // latest page keeps the page cursor usable for reaching older messages.
  const replacement: Array<T> = [];
  const changed: boolean = appendUnique(replacement, page.messages);
  return { messages: replacement, changed, replaced: changed };
}

/** Foreground-only idle chat refresh; draft text is intentionally irrelevant. */
export function canRefreshChatDelta(state: ChatDeltaEligibility): boolean {
  return state.activeTab === 'assistant' && !state.appHidden && !state.loading &&
    !state.showConversationList && !state.polling && !state.chatSending &&
    !state.olderMessagesLoading && state.selectedConversationId.length > 0;
}

/** Do not move the viewport while the user has the message editor focused. */
export function canAutoFollowChatLatest(state: ChatFollowState): boolean {
  return state.followLatest && state.activeTab === 'assistant' && state.paired &&
    !state.appHidden && !state.inputFocused;
}
