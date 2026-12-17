import { asset } from '@kit.AssetStoreKit';
import { util } from '@kit.ArkTS';
import { cryptoFramework } from '@kit.CryptoArchitectureKit';
import { BusinessError } from '@kit.BasicServicesKit';

interface DraftManifest {
  version: number;
  scopeDigest: string;
  conversationDigest: string;
  generation: string;
  chunkCount: number;
  byteLength: number;
  updatedAt: number;
  staleGeneration?: string;
  staleChunkCount?: number;
}

const STORE_VERSION: number = 2;
const ASSET_ALIAS_PREFIX: string = 'labops.mobile.chat.draft.';
const ASSET_KIND: string = 'labops.mobile.chat.draft.v2';
const MANIFEST_LABEL: string = 'labops.chat.draft.manifest.v2';
const CHUNK_LABEL: string = 'labops.chat.draft.chunk.v2';
// Huawei Asset SECRET is a Uint8Array of 1-1024 bytes. Keep every chunk at
// that documented upper bound; labels remain short, fixed, non-sensitive data.
const SECRET_CHUNK_BYTES: number = 1024;
const MAX_SCOPE_LENGTH: number = 64;
const MAX_CONVERSATION_LENGTH: number = 256;
const MAX_DRAFT_CHARS: number = 16000;
const MAX_DRAFT_BYTES: number = 64 * 1024;
const MAX_CHUNKS: number = 64;

function encodeText(value: string): Uint8Array {
  return util.TextEncoder.create('utf-8').encodeInto(value);
}

function decodeText(value: Uint8Array): string {
  return util.TextDecoder.create('utf-8', { ignoreBOM: true }).decodeToString(value);
}

function sha256(value: string): string {
  const digest = cryptoFramework.createMd('SHA256');
  digest.updateSync({ data: encodeText(value) });
  const result: Uint8Array = digest.digestSync().data;
  let encoded: string = '';
  for (let index: number = 0; index < result.length; index += 1) {
    const part: string = result[index].toString(16);
    encoded += part.length === 1 ? '0' + part : part;
  }
  return encoded;
}

function scopeValue(value: string): string {
  const normalized: string = value.trim();
  if (!/^[0-9a-f]{64}$/.test(normalized)) {
    throw new Error('scope is invalid');
  }
  return normalized;
}

function boundedConversation(value: string): string {
  const normalized: string = value.trim();
  if (normalized.length === 0 || normalized.length > MAX_CONVERSATION_LENGTH || /[\r\n]/.test(normalized)) {
    throw new Error('conversationId is invalid');
  }
  return normalized;
}

function aliasFor(scope: string, conversationId: string, suffix: string): string {
  return ASSET_ALIAS_PREFIX + sha256(scope + '\u0000' + conversationId + '\u0000' + suffix);
}

function manifestAlias(scope: string, conversationId: string): string {
  return aliasFor(scope, conversationId, 'manifest');
}

function chunkAlias(scope: string, conversationId: string, generation: string, index: number): string {
  return aliasFor(scope, conversationId, generation + '\u0000' + String(index));
}

function aliasQuery(alias: string): asset.AssetMap {
  const query: asset.AssetMap = new Map();
  query.set(asset.Tag.ALIAS, encodeText(alias));
  query.set(asset.Tag.DATA_LABEL_CRITICAL_1, encodeText(ASSET_KIND));
  return query;
}

function manifestAttributes(alias: string, record: DraftManifest): asset.AssetMap {
  const result: asset.AssetMap = aliasQuery(alias);
  result.set(asset.Tag.SECRET, encodeText(JSON.stringify(record)));
  result.set(asset.Tag.DATA_LABEL_CRITICAL_2, encodeText(MANIFEST_LABEL));
  result.set(asset.Tag.ACCESSIBILITY, asset.Accessibility.DEVICE_UNLOCKED);
  result.set(asset.Tag.SYNC_TYPE, asset.SyncType.NEVER);
  result.set(asset.Tag.CONFLICT_RESOLUTION, asset.ConflictResolution.THROW_ERROR);
  return result;
}

function manifestUpdateAttributes(record: DraftManifest): asset.AssetMap {
  const result: asset.AssetMap = new Map();
  result.set(asset.Tag.SECRET, encodeText(JSON.stringify(record)));
  return result;
}

function chunkAttributes(alias: string, value: Uint8Array): asset.AssetMap {
  const result: asset.AssetMap = aliasQuery(alias);
  result.set(asset.Tag.SECRET, value);
  result.set(asset.Tag.DATA_LABEL_CRITICAL_2, encodeText(CHUNK_LABEL));
  result.set(asset.Tag.ACCESSIBILITY, asset.Accessibility.DEVICE_UNLOCKED);
  result.set(asset.Tag.SYNC_TYPE, asset.SyncType.NEVER);
  result.set(asset.Tag.CONFLICT_RESOLUTION, asset.ConflictResolution.THROW_ERROR);
  return result;
}

function isNotFound(error: BusinessError): boolean {
  return error.code === asset.ErrorCode.NOT_FOUND;
}

function isDuplicated(error: BusinessError): boolean {
  return error.code === asset.ErrorCode.DUPLICATED;
}

function parseManifest(value: asset.Value | undefined): DraftManifest | undefined {
  if (!(value instanceof Uint8Array)) {
    return undefined;
  }
  try {
    const record: DraftManifest = JSON.parse(decodeText(value)) as DraftManifest;
    if (record.version !== STORE_VERSION || typeof record.scopeDigest !== 'string' ||
      typeof record.conversationDigest !== 'string' || typeof record.generation !== 'string' ||
      typeof record.chunkCount !== 'number' || typeof record.byteLength !== 'number' ||
      typeof record.updatedAt !== 'number') {
      return undefined;
    }
    if (!/^[0-9a-f]{64}$/.test(record.scopeDigest) || !/^[0-9a-f]{64}$/.test(record.conversationDigest) ||
      record.generation.length === 0 || record.generation.length > 128 || /[\r\n]/.test(record.generation) ||
      !Number.isInteger(record.chunkCount) || record.chunkCount < 1 || record.chunkCount > MAX_CHUNKS ||
      !Number.isInteger(record.byteLength) || record.byteLength < 1 || record.byteLength > MAX_DRAFT_BYTES ||
      !Number.isFinite(record.updatedAt)) {
      return undefined;
    }
    if (record.staleGeneration !== undefined &&
      (record.staleGeneration.length === 0 || record.staleGeneration.length > 128 || /[\r\n]/.test(record.staleGeneration))) {
      return undefined;
    }
    if (record.staleChunkCount !== undefined &&
      (!Number.isInteger(record.staleChunkCount) || record.staleChunkCount < 1 || record.staleChunkCount > MAX_CHUNKS)) {
      return undefined;
    }
    return record;
  } catch (error) {
    return undefined;
  }
}

async function queryManifest(alias: string): Promise<DraftManifest | undefined> {
  try {
    const query: asset.AssetMap = aliasQuery(alias);
    query.set(asset.Tag.RETURN_TYPE, asset.ReturnType.ALL);
    const result: Array<asset.AssetMap> = await asset.query(query);
    for (let index: number = 0; index < result.length; index += 1) {
      const record: DraftManifest | undefined = parseManifest(result[index].get(asset.Tag.SECRET));
      if (record !== undefined) {
        return record;
      }
    }
    return undefined;
  } catch (error) {
    if (isNotFound(error as BusinessError)) {
      return undefined;
    }
    throw new Error('聊天草稿读取失败');
  }
}

async function queryChunk(alias: string): Promise<Uint8Array | undefined> {
  try {
    const query: asset.AssetMap = aliasQuery(alias);
    query.set(asset.Tag.RETURN_TYPE, asset.ReturnType.ALL);
    const result: Array<asset.AssetMap> = await asset.query(query);
    for (let index: number = 0; index < result.length; index += 1) {
      const secret: asset.Value | undefined = result[index].get(asset.Tag.SECRET);
      if (secret instanceof Uint8Array && secret.length > 0 && secret.length <= SECRET_CHUNK_BYTES) {
        return secret;
      }
    }
    return undefined;
  } catch (error) {
    if (isNotFound(error as BusinessError)) {
      return undefined;
    }
    throw new Error('聊天草稿读取失败');
  }
}

async function removeAlias(alias: string): Promise<void> {
  try {
    await asset.remove(aliasQuery(alias));
  } catch (error) {
    if (!isNotFound(error as BusinessError)) {
      throw new Error('聊天草稿删除失败');
    }
  }
}

async function addGeneration(
  scope: string,
  conversationId: string,
  generation: string,
  chunks: Array<Uint8Array>
): Promise<Array<string>> {
  const added: Array<string> = [];
  try {
    for (let index: number = 0; index < chunks.length; index += 1) {
      const alias: string = chunkAlias(scope, conversationId, generation, index);
      await asset.add(chunkAttributes(alias, chunks[index]));
      added.push(alias);
    }
    return added;
  } catch (error) {
    for (let index: number = 0; index < added.length; index += 1) {
      await removeAlias(added[index]);
    }
    throw new Error('聊天草稿分块保存失败');
  }
}

async function removeGeneration(
  scope: string,
  conversationId: string,
  generation: string,
  chunkCount: number
): Promise<void> {
  for (let index: number = 0; index < chunkCount; index += 1) {
    await removeAlias(chunkAlias(scope, conversationId, generation, index));
  }
}

async function upsertManifest(scope: string, conversationId: string, record: DraftManifest): Promise<void> {
  const alias: string = manifestAlias(scope, conversationId);
  try {
    await asset.update(aliasQuery(alias), manifestUpdateAttributes(record));
  } catch (error) {
    if (!isNotFound(error as BusinessError)) {
      throw new Error('聊天草稿索引保存失败');
    }
    try {
      await asset.add(manifestAttributes(alias, record));
    } catch (addError) {
      if (!isDuplicated(addError as BusinessError)) {
        throw new Error('聊天草稿索引保存失败');
      }
      await asset.update(aliasQuery(alias), manifestUpdateAttributes(record));
    }
  }
}

async function removeManifest(scope: string, conversationId: string): Promise<void> {
  await removeAlias(manifestAlias(scope, conversationId));
}

function chunksOf(value: Uint8Array): Array<Uint8Array> {
  const chunks: Array<Uint8Array> = [];
  for (let offset: number = 0; offset < value.length; offset += SECRET_CHUNK_BYTES) {
    chunks.push(value.slice(offset, Math.min(offset + SECRET_CHUNK_BYTES, value.length)));
  }
  return chunks;
}

function mergeChunks(chunks: Array<Uint8Array>, byteLength: number): Uint8Array {
  const merged: Uint8Array = new Uint8Array(byteLength);
  let offset: number = 0;
  for (let index: number = 0; index < chunks.length; index += 1) {
    merged.set(chunks[index], offset);
    offset += chunks[index].length;
  }
  return merged;
}

export class ChatDraftStore {
  private static operationTail: Promise<void> = Promise.resolve();

  private static async serialized<T>(operation: () => Promise<T>): Promise<T> {
    const previous: Promise<void> = ChatDraftStore.operationTail;
    let release: () => void = (): void => {};
    ChatDraftStore.operationTail = new Promise<void>((resolve: () => void) => {
      release = resolve;
    });
    await previous;
    try {
      return await operation();
    } finally {
      release();
    }
  }

  private async loadManifest(scope: string, conversationId: string): Promise<DraftManifest | undefined> {
    return queryManifest(manifestAlias(scope, conversationId));
  }

  private async cleanupStale(scope: string, conversationId: string, manifest: DraftManifest): Promise<DraftManifest> {
    if (manifest.staleGeneration === undefined || manifest.staleChunkCount === undefined) {
      return manifest;
    }
    try {
      await removeGeneration(scope, conversationId, manifest.staleGeneration, manifest.staleChunkCount);
    } catch (error) {
      // A stale cleanup failure must not hide the committed current draft.
      // Keep the marker so a later read/save/remove retries it.
      return manifest;
    }
    const clean: DraftManifest = {
      version: manifest.version,
      scopeDigest: manifest.scopeDigest,
      conversationDigest: manifest.conversationDigest,
      generation: manifest.generation,
      chunkCount: manifest.chunkCount,
      byteLength: manifest.byteLength,
      updatedAt: manifest.updatedAt
    };
    try {
      await upsertManifest(scope, conversationId, clean);
      return clean;
    } catch (error) {
      // The current generation is already readable. Keep the stale marker so
      // the next save/load retries cleanup instead of losing the pointer.
      return manifest;
    }
  }

  public async load(scopeInput: string, conversationInput: string): Promise<string> {
    const scope: string = scopeValue(scopeInput);
    const conversationId: string = boundedConversation(conversationInput);
    return ChatDraftStore.serialized(async (): Promise<string> => {
      let manifest: DraftManifest | undefined = await this.loadManifest(scope, conversationId);
      if (manifest === undefined || manifest.scopeDigest !== scope ||
        manifest.conversationDigest !== sha256(conversationId)) {
        return '';
      }
      manifest = await this.cleanupStale(scope, conversationId, manifest);
      const chunks: Array<Uint8Array> = [];
      let totalBytes: number = 0;
      for (let index: number = 0; index < manifest.chunkCount; index += 1) {
        const chunk: Uint8Array | undefined = await queryChunk(
          chunkAlias(scope, conversationId, manifest.generation, index)
        );
        if (chunk === undefined) {
          return '';
        }
        chunks.push(chunk);
        totalBytes += chunk.length;
      }
      if (totalBytes !== manifest.byteLength) {
        return '';
      }
      return decodeText(mergeChunks(chunks, manifest.byteLength));
    });
  }

  public async save(scopeInput: string, conversationInput: string, draftInput: string): Promise<void> {
    const scope: string = scopeValue(scopeInput);
    const conversationId: string = boundedConversation(conversationInput);
    if (draftInput.length > MAX_DRAFT_CHARS || draftInput.indexOf('\u0000') >= 0) {
      throw new Error('draft is invalid');
    }
    const encoded: Uint8Array = encodeText(draftInput);
    if (encoded.length > MAX_DRAFT_BYTES) {
      throw new Error('draft is too long for local storage');
    }
    const chunks: Array<Uint8Array> = chunksOf(encoded);
    if (draftInput.trim().length > 0 && (chunks.length === 0 || chunks.length > MAX_CHUNKS)) {
      throw new Error('draft is too long for local storage');
    }
    await ChatDraftStore.serialized(async (): Promise<void> => {
      let previous: DraftManifest | undefined = await this.loadManifest(scope, conversationId);
      if (previous !== undefined) {
        previous = await this.cleanupStale(scope, conversationId, previous);
      }
      if (draftInput.trim().length === 0) {
        if (previous !== undefined) {
          await removeGeneration(scope, conversationId, previous.generation, previous.chunkCount);
          await removeManifest(scope, conversationId);
        }
        return;
      }
      const generation: string = util.generateRandomUUID(true);
      const added: Array<string> = await addGeneration(scope, conversationId, generation, chunks);
      const manifest: DraftManifest = {
        version: STORE_VERSION,
        scopeDigest: scope,
        conversationDigest: sha256(conversationId),
        generation: generation,
        chunkCount: chunks.length,
        byteLength: encoded.length,
        updatedAt: Date.now(),
        staleGeneration: previous !== undefined ? previous.generation : undefined,
        staleChunkCount: previous !== undefined ? previous.chunkCount : undefined
      };
      try {
        await upsertManifest(scope, conversationId, manifest);
      } catch (error) {
        for (let index: number = 0; index < added.length; index += 1) {
          await removeAlias(added[index]);
        }
        throw new Error('聊天草稿索引保存失败');
      }
      if (previous !== undefined) {
        try {
          await removeGeneration(scope, conversationId, previous.generation, previous.chunkCount);
          const clean: DraftManifest = {
            version: manifest.version,
            scopeDigest: manifest.scopeDigest,
            conversationDigest: manifest.conversationDigest,
            generation: manifest.generation,
            chunkCount: manifest.chunkCount,
            byteLength: manifest.byteLength,
            updatedAt: manifest.updatedAt
          };
          await upsertManifest(scope, conversationId, clean);
        } catch (error) {
          // The new generation is committed. The stale marker remains in the
          // manifest and will be retried by the next load/save/remove.
        }
      }
    });
  }

  public async remove(scopeInput: string, conversationInput: string): Promise<void> {
    const scope: string = scopeValue(scopeInput);
    const conversationId: string = boundedConversation(conversationInput);
    await ChatDraftStore.serialized(async (): Promise<void> => {
      const manifest: DraftManifest | undefined = await this.loadManifest(scope, conversationId);
      if (manifest === undefined || manifest.scopeDigest !== scope ||
        manifest.conversationDigest !== sha256(conversationId)) {
        return;
      }
      await removeGeneration(scope, conversationId, manifest.generation, manifest.chunkCount);
      if (manifest.staleGeneration !== undefined && manifest.staleChunkCount !== undefined) {
        await removeGeneration(scope, conversationId, manifest.staleGeneration, manifest.staleChunkCount);
      }
      await removeManifest(scope, conversationId);
    });
  }
}
