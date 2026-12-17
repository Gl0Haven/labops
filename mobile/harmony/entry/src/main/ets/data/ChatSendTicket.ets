import { asset } from '@kit.AssetStoreKit';
import { cryptoFramework } from '@kit.CryptoArchitectureKit';
import { util } from '@kit.ArkTS';
import { BusinessError } from '@kit.BasicServicesKit';

/**
 * A durable, device-unlock protected idempotency ticket for one chat send.
 *
 * `scope` is supplied by the host integration and contains the host/device
 * isolation boundary.  It may also contain an ephemeral bearer token.  The
 * asset contains only a combined SHA-256 fingerprint, a request id, and a
 * creation timestamp; it never contains scope, conversation/model text, the
 * bearer token, or the message body.
 */
interface TicketRecord {
  version: number;
  fingerprint: string;
  requestId: string;
  createdAt: number;
}

interface StoredTicket {
  alias: string;
  record: TicketRecord;
}

/**
 * A safe, user-visible classification for failures before the HTTP request.
 * Never carry an AssetStore message or any request content in this error.
 */
export class ChatSendTicketError extends Error {
  public readonly stage: string;
  public readonly code: string;

  public constructor(stage: string, code: string) {
    super('chat ticket operation failed');
    this.stage = stage;
    this.code = code;
  }
}

const TICKET_VERSION: number = 1;
const TICKET_ALIAS_PREFIX: string = 'labops.mobile.chat.ticket.';
// A JSON-escaped host and bearer can be longer than the bearer alone.
const MAX_SCOPE_LENGTH: number = 8192;
const MAX_CONVERSATION_LENGTH: number = 256;
const MAX_MODEL_LENGTH: number = 256;
const MAX_CONTENT_LENGTH: number = 16000;
const MAX_REQUEST_ID_LENGTH: number = 256;
const TICKET_KIND: string = 'labops.mobile.chat.send-ticket.v1';

function encodeText(value: string): Uint8Array {
  return util.TextEncoder.create('utf-8').encodeInto(value);
}

function decodeText(value: Uint8Array): string {
  return util.TextDecoder.create('utf-8', { ignoreBOM: true }).decodeToString(value);
}

function sha256(value: string): string {
  const digest = cryptoFramework.createMd('SHA256');
  if (value.length > 0) {
    digest.updateSync({ data: encodeText(value) });
  }
  const result = digest.digestSync().data;
  let encoded: string = '';
  for (let index: number = 0; index < result.length; index += 1) {
    const part: string = result[index].toString(16);
    encoded += part.length === 1 ? '0' + part : part;
  }
  return encoded;
}

function aliasQuery(alias: string): asset.AssetMap {
  const query: asset.AssetMap = new Map();
  query.set(asset.Tag.ALIAS, encodeText(alias));
  return query;
}

function ticketAttributes(alias: string, record: TicketRecord): asset.AssetMap {
  const attributes: asset.AssetMap = aliasQuery(alias);
  // The plaintext slot contains only the id.  The rest is integrity-protected
  // custom metadata (not a secret) so attribute-only queries never read any
  // credential plaintext.
  attributes.set(asset.Tag.SECRET, encodeText(record.requestId));
  attributes.set(asset.Tag.DATA_LABEL_CRITICAL_1, encodeText(TICKET_KIND));
  attributes.set(asset.Tag.DATA_LABEL_CRITICAL_2, encodeText(JSON.stringify(record)));
  attributes.set(asset.Tag.ACCESSIBILITY, asset.Accessibility.DEVICE_UNLOCKED);
  attributes.set(asset.Tag.SYNC_TYPE, asset.SyncType.NEVER);
  // A duplicate alias must reject the second add so it can recover the first
  // request id; overwrite would break idempotency under a cross-process race.
  attributes.set(asset.Tag.CONFLICT_RESOLUTION, asset.ConflictResolution.THROW_ERROR);
  return attributes;
}

function withTicketAttributes(query: asset.AssetMap): asset.AssetMap {
  query.set(asset.Tag.RETURN_TYPE, asset.ReturnType.ATTRIBUTES);
  return query;
}

function ownTicketQuery(): asset.AssetMap {
  const query: asset.AssetMap = new Map();
  query.set(asset.Tag.DATA_LABEL_CRITICAL_1, encodeText(TICKET_KIND));
  return query;
}

function isNotFound(error: BusinessError): boolean {
  return error.code === asset.ErrorCode.NOT_FOUND;
}

function assetFailureCode(error: BusinessError): string {
  const code: number = typeof error.code === 'number' && Number.isInteger(error.code) &&
    error.code >= 0 && error.code <= 99999999 ? error.code : 0;
  return code === 0 ? 'asset_unknown' : 'asset_' + String(code);
}

function bounded(value: string, name: string, maximum: number, allowEmpty: boolean): string {
  const normalized: string = value.trim();
  if ((!allowEmpty && normalized.length === 0) || normalized.length > maximum || /[\r\n]/.test(normalized)) {
    throw new ChatSendTicketError('input', name + '_invalid');
  }
  return normalized;
}

function parseTicket(value: asset.Value | undefined): TicketRecord | undefined {
  if (!(value instanceof Uint8Array)) {
    return undefined;
  }
  try {
    const record: TicketRecord = JSON.parse(decodeText(value)) as TicketRecord;
    if (record.version !== TICKET_VERSION || typeof record.fingerprint !== 'string' ||
      typeof record.requestId !== 'string' || typeof record.createdAt !== 'number') {
      return undefined;
    }
    if (!/^[0-9a-f]{64}$/.test(record.fingerprint) || record.requestId.length === 0 ||
      record.requestId.length > MAX_REQUEST_ID_LENGTH || !Number.isFinite(record.createdAt)) {
      return undefined;
    }
    return record;
  } catch (error) {
    return undefined;
  }
}

async function queryByAlias(alias: string): Promise<StoredTicket | undefined> {
  try {
    const query: asset.AssetMap = aliasQuery(alias);
    query.set(asset.Tag.DATA_LABEL_CRITICAL_1, encodeText(TICKET_KIND));
    const result: Array<asset.AssetMap> = await asset.query(withTicketAttributes(query));
    for (let index: number = 0; index < result.length; index += 1) {
      const record: TicketRecord | undefined = parseTicket(result[index].get(asset.Tag.DATA_LABEL_CRITICAL_2));
      if (record !== undefined && alias === TICKET_ALIAS_PREFIX + record.fingerprint) {
        return { alias: alias, record: record };
      }
    }
    return undefined;
  } catch (error) {
    if (isNotFound(error as BusinessError)) {
      return undefined;
    }
    throw new ChatSendTicketError('query', assetFailureCode(error as BusinessError));
  }
}

async function queryAllTickets(): Promise<Array<StoredTicket>> {
  const query: asset.AssetMap = ownTicketQuery();
  query.set(asset.Tag.RETURN_TYPE, asset.ReturnType.ATTRIBUTES);
  try {
    const result: Array<asset.AssetMap> = await asset.query(query);
    const tickets: Array<StoredTicket> = [];
    for (let index: number = 0; index < result.length; index += 1) {
      const record: TicketRecord | undefined = parseTicket(result[index].get(asset.Tag.DATA_LABEL_CRITICAL_2));
      if (record !== undefined) {
        tickets.push({ alias: TICKET_ALIAS_PREFIX + record.fingerprint, record: record });
      }
    }
    return tickets;
  } catch (error) {
    if (isNotFound(error as BusinessError)) {
      return [];
    }
    throw new ChatSendTicketError('scan', assetFailureCode(error as BusinessError));
  }
}

async function removeTicket(ticket: StoredTicket): Promise<void> {
  try {
    const query: asset.AssetMap = aliasQuery(ticket.alias);
    query.set(asset.Tag.DATA_LABEL_CRITICAL_1, encodeText(TICKET_KIND));
    // A delayed acknowledgement must not delete a newer ticket with the same alias.
    query.set(asset.Tag.DATA_LABEL_CRITICAL_2, encodeText(JSON.stringify(ticket.record)));
    await asset.remove(query);
  } catch (error) {
    if (!isNotFound(error as BusinessError)) {
      throw new ChatSendTicketError('complete', assetFailureCode(error as BusinessError));
    }
  }
}

function ticketFingerprint(
  scope: string,
  conversationId: string,
  model: string,
  content: string
): string {
  return sha256(JSON.stringify({
    version: TICKET_VERSION,
    scopeDigest: sha256(scope),
    conversationDigest: sha256(conversationId),
    modelDigest: sha256(model),
    contentDigest: sha256(content)
  }));
}

export class ChatSendTicket {
  private static operationTail: Promise<void> = Promise.resolve();

  private static async serialized<T>(operation: () => Promise<T>): Promise<T> {
    const previous: Promise<void> = ChatSendTicket.operationTail;
    let release: () => void = () => {};
    ChatSendTicket.operationTail = new Promise<void>((resolve: () => void) => {
      release = resolve;
    });
    await previous;
    try {
      return await operation();
    } finally {
      release();
    }
  }

  /**
   * Reserve or recover the same request id for an unresolved send.
   * A ticket remains until the caller has received a positive server result.
   */
  public async reserve(
    scopeInput: string,
    conversationIdInput: string,
    modelInput: string,
    content: string
  ): Promise<string> {
    const scope: string = bounded(scopeInput, 'scope', MAX_SCOPE_LENGTH, false);
    const conversationId: string = bounded(
      conversationIdInput,
      'conversationId',
      MAX_CONVERSATION_LENGTH,
      true
    );
    const model: string = bounded(modelInput, 'model', MAX_MODEL_LENGTH, true);
    if (content.length === 0 || content.length > MAX_CONTENT_LENGTH || content.indexOf('\u0000') >= 0) {
      throw new ChatSendTicketError('input', 'content_invalid');
    }

    const fingerprint: string = ticketFingerprint(scope, conversationId, model, content);
    const alias: string = TICKET_ALIAS_PREFIX + fingerprint;

    return ChatSendTicket.serialized(async (): Promise<string> => {
      const existing: StoredTicket | undefined = await queryByAlias(alias);
      if (existing !== undefined) {
        return existing.record.requestId;
      }

      const requestId: string = util.generateRandomUUID(true);
      if (requestId.length === 0 || requestId.length > MAX_REQUEST_ID_LENGTH || /[\r\n]/.test(requestId)) {
        throw new ChatSendTicketError('generate', 'request_id_invalid');
      }
      const record: TicketRecord = {
        version: TICKET_VERSION,
        fingerprint: fingerprint,
        requestId: requestId,
        createdAt: Date.now()
      };
      try {
        await asset.add(ticketAttributes(alias, record));
        return requestId;
      } catch (error) {
        // Another app instance may have won the same alias between query and add.
        // Recover its id instead of generating a second billable request.
        const raced: StoredTicket | undefined = await queryByAlias(alias);
        if (raced !== undefined) {
          return raced.record.requestId;
        }
        throw new ChatSendTicketError('add', assetFailureCode(error as BusinessError));
      }
    });
  }

  /**
   * Remove a ticket only after the server has positively acknowledged the send.
   * Missing tickets are harmless, making a repeated success receipt idempotent.
   */
  public async completeChat(scope: string, conversationId: string, model: string, content: string,
    requestId: string): Promise<void> {
    const alias: string = TICKET_ALIAS_PREFIX + ticketFingerprint(scope.trim(), conversationId.trim(), model.trim(), content);
    await ChatSendTicket.serialized(async (): Promise<void> => {
      const saved: StoredTicket | undefined = await queryByAlias(alias);
      if (saved !== undefined && saved.record.requestId === requestId) {
        await removeTicket(saved);
      }
    });
  }

  public async complete(requestIdInput: string): Promise<void> {
    const requestId: string = bounded(requestIdInput, 'requestId', MAX_REQUEST_ID_LENGTH, false);
    await ChatSendTicket.serialized(async (): Promise<void> => {
      const tickets: Array<StoredTicket> = await queryAllTickets();
      for (let index: number = 0; index < tickets.length; index += 1) {
        if (tickets[index].record.requestId === requestId) {
          await removeTicket(tickets[index]);
        }
      }
    });
  }
}
