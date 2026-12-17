import { asset } from '@kit.AssetStoreKit';
import { util } from '@kit.ArkTS';
import { BusinessError } from '@kit.BasicServicesKit';
import { GeminiEntry } from './MobileV2Models';

interface LinkParts {
  scheme: string;
  host: string;
  port: string;
  path: string;
  query: string;
  fragment: string;
}

interface QueryPair {
  key: string;
  value: string;
}

interface StoredGeminiRecord {
  version: number;
  assetAlias: string;
  entry: GeminiEntry;
  storageFormat: string;
  chunkAliases: Array<string>;
  replacedAliases: Array<string>;
}

interface GeminiSecretRecord {
  version: number;
  assetAlias: string;
  entry: GeminiEntry;
}

interface GeminiManifest {
  version: number;
  role: string;
  generation: string;
  chunks: Array<string>;
  replaces: Array<string>;
}

interface AssetMetadata {
  assetAlias: string;
  role: string;
}

const STORE_VERSION: number = 1;
const MANIFEST_VERSION: number = 2;
const ASSET_ALIAS_PREFIX: string = 'labops.mobile.gemini.entry.';
const ASSET_KIND: string = 'labops.mobile.gemini.entry.v1';
const MANIFEST_KIND: string = 'labops.mobile.gemini.entry.v2';
const MANIFEST_ROLE: string = 'manifest';
const CHUNK_ROLE: string = 'chunk';
const MAX_SECRET_BYTES: number = 1024;
const MAX_CHUNKS: number = 16;
const MAX_REPLACEMENTS: number = 8;

function encodeText(value: string): Uint8Array {
  return util.TextEncoder.create('utf-8').encodeInto(value);
}

function decodeText(value: Uint8Array): string {
  return util.TextDecoder.create('utf-8', { ignoreBOM: true }).decodeToString(value);
}

function aliasQuery(alias: string): asset.AssetMap {
  const query: asset.AssetMap = new Map();
  query.set(asset.Tag.ALIAS, encodeText(alias));
  return query;
}

function kindAliasQuery(assetAlias: string, kind: string): asset.AssetMap {
  const query: asset.AssetMap = aliasQuery(assetAlias);
  query.set(asset.Tag.DATA_LABEL_CRITICAL_1, encodeText(kind));
  return query;
}

function metadataQuery(kind: string): asset.AssetMap {
  const query: asset.AssetMap = new Map();
  query.set(asset.Tag.DATA_LABEL_CRITICAL_1, encodeText(kind));
  // Batch scans must never return SECRET. Read a selected alias with ALL only
  // after this attributes-only pass has found its generated alias.
  query.set(asset.Tag.RETURN_TYPE, asset.ReturnType.ATTRIBUTES);
  return query;
}

function recordBytes(assetAlias: string, entry: GeminiEntry): Uint8Array {
  const record: GeminiSecretRecord = { version: STORE_VERSION, assetAlias: assetAlias, entry: entry };
  return encodeText(JSON.stringify(record));
}

function legacyAttributes(assetAlias: string, secret: Uint8Array): asset.AssetMap {
  const result: asset.AssetMap = kindAliasQuery(assetAlias, ASSET_KIND);
  result.set(asset.Tag.SECRET, secret);
  result.set(asset.Tag.ACCESSIBILITY, asset.Accessibility.DEVICE_UNLOCKED);
  result.set(asset.Tag.SYNC_TYPE, asset.SyncType.NEVER);
  result.set(asset.Tag.CONFLICT_RESOLUTION, asset.ConflictResolution.THROW_ERROR);
  return result;
}

function manifestAttributes(assetAlias: string, secret: Uint8Array): asset.AssetMap {
  const result: asset.AssetMap = kindAliasQuery(assetAlias, MANIFEST_KIND);
  result.set(asset.Tag.SECRET, secret);
  result.set(asset.Tag.DATA_LABEL_CRITICAL_2, encodeText(MANIFEST_ROLE));
  result.set(asset.Tag.ACCESSIBILITY, asset.Accessibility.DEVICE_UNLOCKED);
  result.set(asset.Tag.SYNC_TYPE, asset.SyncType.NEVER);
  result.set(asset.Tag.CONFLICT_RESOLUTION, asset.ConflictResolution.THROW_ERROR);
  return result;
}

function chunkAttributes(assetAlias: string, secret: Uint8Array): asset.AssetMap {
  const result: asset.AssetMap = kindAliasQuery(assetAlias, MANIFEST_KIND);
  result.set(asset.Tag.SECRET, secret);
  result.set(asset.Tag.DATA_LABEL_CRITICAL_2, encodeText(CHUNK_ROLE));
  result.set(asset.Tag.ACCESSIBILITY, asset.Accessibility.DEVICE_UNLOCKED);
  result.set(asset.Tag.SYNC_TYPE, asset.SyncType.NEVER);
  result.set(asset.Tag.CONFLICT_RESOLUTION, asset.ConflictResolution.THROW_ERROR);
  return result;
}

function updateSecret(secret: Uint8Array): asset.AssetMap {
  const result: asset.AssetMap = new Map();
  result.set(asset.Tag.SECRET, secret);
  return result;
}

function generatedAlias(marker: string): string {
  return ASSET_ALIAS_PREFIX + marker + util.generateRandomUUID(true);
}

function validGeneratedAlias(value: string): boolean {
  return value.startsWith(ASSET_ALIAS_PREFIX) && value.length <= 256 && !/[\r\n]/.test(value);
}

function containsString(values: Array<string>, value: string): boolean {
  for (let index: number = 0; index < values.length; index += 1) {
    if (values[index] === value) {
      return true;
    }
  }
  return false;
}

function appendUnique(values: Array<string>, value: string): void {
  if (!containsString(values, value)) {
    values.push(value);
  }
}

function splitBytes(value: Uint8Array): Array<Uint8Array> {
  const pieces: Array<Uint8Array> = [];
  for (let offset: number = 0; offset < value.length; offset += MAX_SECRET_BYTES) {
    const length: number = Math.min(MAX_SECRET_BYTES, value.length - offset);
    const piece: Uint8Array = new Uint8Array(length);
    for (let index: number = 0; index < length; index += 1) {
      piece[index] = value[offset + index];
    }
    pieces.push(piece);
  }
  return pieces;
}

function joinBytes(parts: Array<Uint8Array>): Uint8Array {
  let total: number = 0;
  for (let index: number = 0; index < parts.length; index += 1) {
    total += parts[index].length;
  }
  const result: Uint8Array = new Uint8Array(total);
  let offset: number = 0;
  for (let index: number = 0; index < parts.length; index += 1) {
    const part: Uint8Array = parts[index];
    for (let partIndex: number = 0; partIndex < part.length; partIndex += 1) {
      result[offset + partIndex] = part[partIndex];
    }
    offset += part.length;
  }
  return result;
}

function isNotFound(error: BusinessError): boolean {
  return error.code === asset.ErrorCode.NOT_FOUND;
}

function decodeAssetString(value: asset.Value | undefined): string | undefined {
  return value instanceof Uint8Array ? decodeText(value) : undefined;
}

function parseLink(value: string): LinkParts | undefined {
  const match: RegExpMatchArray | null = value.match(/^([A-Za-z][A-Za-z0-9+.-]*):\/\/([^/?#]+)(\/[^?#]*)?(?:\?([^#]*))?(?:#(.*))?$/);
  if (match === null) {
    return undefined;
  }
  const authority: string = match[2];
  const hostMatch: RegExpMatchArray | null = authority.match(/^([A-Za-z0-9.-]+)(?::([0-9]{1,5}))?$/);
  if (hostMatch === null || hostMatch[1].length === 0 || hostMatch[1].startsWith('.') || hostMatch[1].endsWith('.')) {
    return undefined;
  }
  if (hostMatch[2] !== undefined && (Number(hostMatch[2]) < 1 || Number(hostMatch[2]) > 65535)) {
    return undefined;
  }
  return {
    scheme: match[1].toLowerCase(),
    host: hostMatch[1].toLowerCase(),
    port: hostMatch[2] !== undefined ? hostMatch[2] : '',
    path: match[3] !== undefined ? match[3] : '/',
    query: match[4] !== undefined ? match[4] : '',
    fragment: match[5] !== undefined ? match[5] : ''
  };
}

function decodeLinkPart(value: string): string | undefined {
  try {
    const decoded: string = decodeURIComponent(value);
    if (decoded.includes('\u0000') || decoded.includes('\n') || decoded.includes('\r')) {
      return undefined;
    }
    return decoded;
  } catch (error) {
    return undefined;
  }
}

function parseQuery(value: string): Array<QueryPair> | undefined {
  if (value.length === 0) {
    return [];
  }
  const pairs: Array<QueryPair> = [];
  const fields: Array<string> = value.split('&');
  for (let index: number = 0; index < fields.length; index += 1) {
    const field: string = fields[index];
    const equals: number = field.indexOf('=');
    if (equals <= 0) {
      return undefined;
    }
    const key: string | undefined = decodeLinkPart(field.slice(0, equals));
    const item: string | undefined = decodeLinkPart(field.slice(equals + 1));
    if (key === undefined || item === undefined || key.length === 0) {
      return undefined;
    }
    pairs.push({ key: key, value: item });
  }
  return pairs;
}

function isOfficialAntigravity(value: string): boolean {
  const parts: LinkParts | undefined = parseLink(value);
  if (parts === undefined || parts.scheme !== 'https' || parts.host !== 'antigravity.google.com' ||
    parts.port.length > 0 || parts.fragment.length > 0 || parts.query.length > 0) {
    return false;
  }
  return /^\/r\/[A-Za-z0-9_-]+$/.test(parts.path);
}

/** The user-provided link is checked locally and is never sent to LabOps. */
export function isSafeGeminiUrl(valueInput: string): boolean {
  const value: string = valueInput.trim();
  if (value.length === 0 || value.length > 4096 || value.includes('\n') || value.includes('\r')) {
    return false;
  }
  if (isOfficialAntigravity(value)) {
    return true;
  }
  const chooser: LinkParts | undefined = parseLink(value);
  if (chooser === undefined || chooser.scheme !== 'https' || chooser.host !== 'accounts.google.com' ||
    chooser.port.length > 0 || chooser.path !== '/AccountChooser' || chooser.fragment.length > 0) {
    return false;
  }
  const pairs: Array<QueryPair> | undefined = parseQuery(chooser.query);
  if (pairs === undefined || pairs.length !== 2) {
    return false;
  }
  let email: string | undefined;
  let continuation: string | undefined;
  for (let index: number = 0; index < pairs.length; index += 1) {
    const pair: QueryPair = pairs[index];
    if (pair.key === 'Email' && email === undefined) {
      email = pair.value;
    } else if (pair.key === 'continue' && continuation === undefined) {
      continuation = pair.value;
    } else {
      return false;
    }
  }
  if (email === undefined || continuation === undefined || !/^[^@\s]+@[^@\s]+$/.test(email)) {
    return false;
  }
  return isOfficialAntigravity(continuation);
}

function parseRecordText(secret: string | undefined, assetAlias: string): StoredGeminiRecord | undefined {
  if (secret === undefined || secret.length === 0 || !validGeneratedAlias(assetAlias)) {
    return undefined;
  }
  try {
    const record: GeminiSecretRecord = JSON.parse(secret) as GeminiSecretRecord;
    if (record.version !== STORE_VERSION || record.assetAlias !== assetAlias ||
      !record.entry || typeof record.entry.alias !== 'string' || typeof record.entry.url !== 'string' ||
      typeof record.entry.savedAt !== 'string') {
      return undefined;
    }
    const alias: string = record.entry.alias.trim();
    const url: string = record.entry.url.trim();
    const savedAt: string = record.entry.savedAt.trim();
    if (alias.length === 0 || alias.length > 80 || /[\r\n]/.test(alias) || !isSafeGeminiUrl(url) ||
      savedAt.length === 0 || savedAt.length > 64 || /[\r\n]/.test(savedAt)) {
      return undefined;
    }
    return {
      version: STORE_VERSION,
      assetAlias: assetAlias,
      entry: { alias: alias, url: url, savedAt: savedAt },
      storageFormat: 'legacy',
      chunkAliases: [],
      replacedAliases: []
    };
  } catch (error) {
    return undefined;
  }
}

function parseRecord(value: asset.Value | undefined, assetAlias: string): StoredGeminiRecord | undefined {
  return parseRecordText(decodeAssetString(value), assetAlias);
}

function parseRecordBytes(value: Uint8Array, assetAlias: string): StoredGeminiRecord | undefined {
  return parseRecordText(decodeText(value), assetAlias);
}

function parseManifest(value: asset.Value | undefined, manifestAlias: string): GeminiManifest | undefined {
  const secret: string | undefined = decodeAssetString(value);
  if (secret === undefined || secret.length === 0 || !validGeneratedAlias(manifestAlias)) {
    return undefined;
  }
  try {
    const parsed: GeminiManifest = JSON.parse(secret) as GeminiManifest;
    if (parsed.version !== MANIFEST_VERSION || parsed.role !== MANIFEST_ROLE ||
      typeof parsed.generation !== 'string' || parsed.generation.length === 0 || parsed.generation.length > 128 ||
      !Array.isArray(parsed.chunks) || parsed.chunks.length === 0 || parsed.chunks.length > MAX_CHUNKS) {
      return undefined;
    }
    const replaces: Array<string> = parsed.replaces === undefined ? [] : parsed.replaces;
    if (!Array.isArray(replaces) || replaces.length > MAX_REPLACEMENTS || containsString(replaces, manifestAlias)) {
      return undefined;
    }
    const chunks: Array<string> = [];
    for (let index: number = 0; index < parsed.chunks.length; index += 1) {
      const chunkAlias: string = parsed.chunks[index];
      if (typeof chunkAlias !== 'string' || !validGeneratedAlias(chunkAlias) ||
        chunkAlias === manifestAlias || containsString(chunks, chunkAlias)) {
        return undefined;
      }
      chunks.push(chunkAlias);
    }
    const validReplacements: Array<string> = [];
    for (let index: number = 0; index < replaces.length; index += 1) {
      const replacedAlias: string = replaces[index];
      if (typeof replacedAlias !== 'string' || !validGeneratedAlias(replacedAlias) ||
        containsString(validReplacements, replacedAlias)) {
        return undefined;
      }
      validReplacements.push(replacedAlias);
    }
    return {
      version: MANIFEST_VERSION,
      role: MANIFEST_ROLE,
      generation: parsed.generation,
      chunks: chunks,
      replaces: validReplacements
    };
  } catch (error) {
    return undefined;
  }
}

async function queryAllByAlias(assetAlias: string, kind: string): Promise<Array<asset.AssetMap>> {
  try {
    const query: asset.AssetMap = kindAliasQuery(assetAlias, kind);
    query.set(asset.Tag.RETURN_TYPE, asset.ReturnType.ALL);
    return await asset.query(query);
  } catch (error) {
    if (isNotFound(error as BusinessError)) {
      return [];
    }
    throw new Error('Gemini 入口安全存储读取失败');
  }
}

async function queryMetadata(kind: string): Promise<Array<AssetMetadata>> {
  try {
    const result: Array<asset.AssetMap> = await asset.query(metadataQuery(kind));
    const metadata: Array<AssetMetadata> = [];
    for (let index: number = 0; index < result.length; index += 1) {
      const assetAlias: string | undefined = decodeAssetString(result[index].get(asset.Tag.ALIAS));
      if (assetAlias === undefined || !validGeneratedAlias(assetAlias)) {
        continue;
      }
      const role: string = decodeAssetString(result[index].get(asset.Tag.DATA_LABEL_CRITICAL_2)) ?? '';
      metadata.push({ assetAlias: assetAlias, role: role });
    }
    return metadata;
  } catch (error) {
    if (isNotFound(error as BusinessError)) {
      return [];
    }
    throw new Error('Gemini 入口安全存储读取失败');
  }
}

async function readLegacyRecord(assetAlias: string): Promise<StoredGeminiRecord | undefined> {
  const result: Array<asset.AssetMap> = await queryAllByAlias(assetAlias, ASSET_KIND);
  for (let index: number = 0; index < result.length; index += 1) {
    const record: StoredGeminiRecord | undefined = parseRecord(result[index].get(asset.Tag.SECRET), assetAlias);
    if (record !== undefined) {
      return record;
    }
  }
  return undefined;
}

async function readManifestRecord(manifestAlias: string): Promise<StoredGeminiRecord | undefined> {
  const result: Array<asset.AssetMap> = await queryAllByAlias(manifestAlias, MANIFEST_KIND);
  for (let index: number = 0; index < result.length; index += 1) {
    const manifest: GeminiManifest | undefined = parseManifest(result[index].get(asset.Tag.SECRET), manifestAlias);
    if (manifest === undefined) {
      continue;
    }
    const parts: Array<Uint8Array> = [];
    let complete: boolean = true;
    for (let chunkIndex: number = 0; chunkIndex < manifest.chunks.length; chunkIndex += 1) {
      const chunkResult: Array<asset.AssetMap> = await queryAllByAlias(manifest.chunks[chunkIndex], MANIFEST_KIND);
      let chunkSecret: Uint8Array | undefined;
      for (let resultIndex: number = 0; resultIndex < chunkResult.length; resultIndex += 1) {
        const role: string = decodeAssetString(chunkResult[resultIndex].get(asset.Tag.DATA_LABEL_CRITICAL_2)) ?? '';
        const value: asset.Value | undefined = chunkResult[resultIndex].get(asset.Tag.SECRET);
        if (role === CHUNK_ROLE && value instanceof Uint8Array && value.length <= MAX_SECRET_BYTES) {
          chunkSecret = value;
          break;
        }
      }
      if (chunkSecret === undefined) {
        complete = false;
        break;
      }
      parts.push(chunkSecret);
    }
    if (!complete) {
      continue;
    }
    const record: StoredGeminiRecord | undefined = parseRecordBytes(joinBytes(parts), manifestAlias);
    if (record !== undefined) {
      record.storageFormat = 'manifest';
      record.chunkAliases = manifest.chunks;
      record.replacedAliases = manifest.replaces;
      return record;
    }
  }
  return undefined;
}

async function queryRecords(): Promise<Array<StoredGeminiRecord>> {
  const manifests: Array<StoredGeminiRecord> = [];
  const manifestMetadata: Array<AssetMetadata> = await queryMetadata(MANIFEST_KIND);
  for (let index: number = 0; index < manifestMetadata.length; index += 1) {
    if (manifestMetadata[index].role !== MANIFEST_ROLE) {
      continue;
    }
    const record: StoredGeminiRecord | undefined = await readManifestRecord(manifestMetadata[index].assetAlias);
    if (record !== undefined) {
      manifests.push(record);
    }
  }

  const replacedAliases: Array<string> = [];
  for (let index: number = 0; index < manifests.length; index += 1) {
    for (let replacedIndex: number = 0; replacedIndex < manifests[index].replacedAliases.length; replacedIndex += 1) {
      appendUnique(replacedAliases, manifests[index].replacedAliases[replacedIndex]);
    }
  }

  const records: Array<StoredGeminiRecord> = [];
  for (let index: number = 0; index < manifests.length; index += 1) {
    if (!containsString(replacedAliases, manifests[index].assetAlias)) {
      records.push(manifests[index]);
    }
  }

  const legacyMetadata: Array<AssetMetadata> = await queryMetadata(ASSET_KIND);
  for (let index: number = 0; index < legacyMetadata.length; index += 1) {
    const assetAlias: string = legacyMetadata[index].assetAlias;
    if (containsString(replacedAliases, assetAlias)) {
      continue;
    }
    const record: StoredGeminiRecord | undefined = await readLegacyRecord(assetAlias);
    if (record !== undefined) {
      records.push(record);
    }
  }
  return records;
}

async function removeAsset(assetAlias: string, kind: string): Promise<void> {
  try {
    await asset.remove(kindAliasQuery(assetAlias, kind));
  } catch (error) {
    if (!isNotFound(error as BusinessError)) {
      throw new Error('Gemini 入口安全存储删除失败');
    }
  }
}

async function removeStoredRecord(record: StoredGeminiRecord): Promise<void> {
  if (record.storageFormat === 'manifest') {
    await removeAsset(record.assetAlias, MANIFEST_KIND);
    for (let index: number = 0; index < record.chunkAliases.length; index += 1) {
      await removeAsset(record.chunkAliases[index], MANIFEST_KIND);
    }
    return;
  }
  await removeAsset(record.assetAlias, ASSET_KIND);
}

async function removeUnreferencedChunks(records: Array<StoredGeminiRecord>): Promise<void> {
  const referencedChunks: Array<string> = [];
  for (let index: number = 0; index < records.length; index += 1) {
    if (records[index].storageFormat !== 'manifest') {
      continue;
    }
    for (let chunkIndex: number = 0; chunkIndex < records[index].chunkAliases.length; chunkIndex += 1) {
      appendUnique(referencedChunks, records[index].chunkAliases[chunkIndex]);
    }
  }
  const metadata: Array<AssetMetadata> = await queryMetadata(MANIFEST_KIND);
  for (let index: number = 0; index < metadata.length; index += 1) {
    if (metadata[index].role === CHUNK_ROLE && !containsString(referencedChunks, metadata[index].assetAlias)) {
      await removeAsset(metadata[index].assetAlias, MANIFEST_KIND);
    }
  }
}

async function writeManifest(
  manifestAliasInput: string | undefined,
  entry: GeminiEntry,
  oldRecords: Array<StoredGeminiRecord>
): Promise<void> {
  const manifestAlias: string = manifestAliasInput === undefined ? generatedAlias('manifest.') : manifestAliasInput;
  const payload: Uint8Array = recordBytes(manifestAlias, entry);
  const pieces: Array<Uint8Array> = splitBytes(payload);
  if (pieces.length === 0 || pieces.length > MAX_CHUNKS) {
    throw new Error('Gemini 入口链接过长');
  }

  const replacements: Array<string> = [];
  const oldChunkAliases: Array<string> = [];
  for (let index: number = 0; index < oldRecords.length; index += 1) {
    const oldRecord: StoredGeminiRecord = oldRecords[index];
    if (oldRecord.assetAlias !== manifestAlias) {
      appendUnique(replacements, oldRecord.assetAlias);
    }
    for (let replacedIndex: number = 0; replacedIndex < oldRecord.replacedAliases.length; replacedIndex += 1) {
      appendUnique(replacements, oldRecord.replacedAliases[replacedIndex]);
    }
    for (let chunkIndex: number = 0; chunkIndex < oldRecord.chunkAliases.length; chunkIndex += 1) {
      appendUnique(oldChunkAliases, oldRecord.chunkAliases[chunkIndex]);
    }
  }
  if (replacements.length > MAX_REPLACEMENTS) {
    throw new Error('Gemini 入口旧记录过多，无法安全替换');
  }

  const chunkAliases: Array<string> = [];
  for (let index: number = 0; index < pieces.length; index += 1) {
    chunkAliases.push(generatedAlias('chunk.'));
  }
  const manifest: GeminiManifest = {
    version: MANIFEST_VERSION,
    role: MANIFEST_ROLE,
    generation: util.generateRandomUUID(true),
    chunks: chunkAliases,
    replaces: replacements
  };
  const manifestSecret: Uint8Array = encodeText(JSON.stringify(manifest));
  if (manifestSecret.length > MAX_SECRET_BYTES) {
    throw new Error('Gemini 入口记录元数据过长');
  }

  // Chunks are not visible until the manifest is committed. A failed add or
  // update therefore leaves only unreachable protected assets, never a second
  // logical entry.
  for (let index: number = 0; index < pieces.length; index += 1) {
    await asset.add(chunkAttributes(chunkAliases[index], pieces[index]));
  }
  if (manifestAliasInput === undefined) {
    await asset.add(manifestAttributes(manifestAlias, manifestSecret));
  } else {
    await asset.update(kindAliasQuery(manifestAlias, MANIFEST_KIND), updateSecret(manifestSecret));
  }

  // The commit above is the linearization point. Cleanup is safe afterwards:
  // the new manifest either references the new chunks or the old manifest is
  // still the only visible record.
  for (let index: number = 0; index < oldRecords.length; index += 1) {
    const oldRecord: StoredGeminiRecord = oldRecords[index];
    if (oldRecord.assetAlias !== manifestAlias) {
      await removeStoredRecord(oldRecord);
    }
  }
  for (let index: number = 0; index < oldChunkAliases.length; index += 1) {
    if (!containsString(chunkAliases, oldChunkAliases[index])) {
      await removeAsset(oldChunkAliases[index], MANIFEST_KIND);
    }
  }
}

function entriesOf(records: Array<StoredGeminiRecord>): Array<GeminiEntry> {
  const entries: Array<GeminiEntry> = [];
  for (let index: number = 0; index < records.length; index += 1) {
    entries.push(records[index].entry);
  }
  entries.sort((left: GeminiEntry, right: GeminiEntry): number => right.savedAt.localeCompare(left.savedAt));
  return entries;
}

export class GeminiLinkStore {
  private static operationTail: Promise<void> = Promise.resolve();

  private static async serialized<T>(operation: () => Promise<T>): Promise<T> {
    const previous: Promise<void> = GeminiLinkStore.operationTail;
    let release: () => void = (): void => {};
    GeminiLinkStore.operationTail = new Promise<void>((resolve: () => void) => {
      release = resolve;
    });
    await previous;
    try {
      return await operation();
    } finally {
      release();
    }
  }

  public async list(): Promise<Array<GeminiEntry>> {
    return GeminiLinkStore.serialized(async (): Promise<Array<GeminiEntry>> => entriesOf(await queryRecords()));
  }

  public async save(entryInput: GeminiEntry): Promise<Array<GeminiEntry>> {
    const alias: string = entryInput.alias.trim();
    const url: string = entryInput.url.trim();
    const savedAt: string = entryInput.savedAt.trim();
    if (alias.length === 0 || alias.length > 80 || /[\r\n]/.test(alias) || !isSafeGeminiUrl(url) ||
      savedAt.length === 0 || savedAt.length > 64 || /[\r\n]/.test(savedAt)) {
      throw new Error('Gemini 入口链接或别名无效');
    }
    const entry: GeminiEntry = { alias: alias, url: url, savedAt: savedAt };
    return GeminiLinkStore.serialized(async (): Promise<Array<GeminiEntry>> => {
      const records: Array<StoredGeminiRecord> = await queryRecords();
      const matching: Array<StoredGeminiRecord> = [];
      for (let index: number = 0; index < records.length; index += 1) {
        if (records[index].entry.alias === alias) {
          matching.push(records[index]);
        }
      }

      const shortSecret: Uint8Array = recordBytes(
        matching.length === 1 ? matching[0].assetAlias : generatedAlias(''),
        entry
      );
      const existingManifest: StoredGeminiRecord | undefined = matching.find(
        (record: StoredGeminiRecord): boolean => record.storageFormat === 'manifest'
      );
      if (matching.length === 0 && shortSecret.length <= MAX_SECRET_BYTES) {
        const assetAlias: string = generatedAlias('');
        await asset.add(legacyAttributes(assetAlias, recordBytes(assetAlias, entry)));
      } else if (existingManifest === undefined && matching.length === 1 &&
        matching[0].storageFormat === 'legacy' && shortSecret.length <= MAX_SECRET_BYTES) {
        try {
          await asset.update(
            kindAliasQuery(matching[0].assetAlias, ASSET_KIND),
            updateSecret(recordBytes(matching[0].assetAlias, entry))
          );
        } catch (error) {
          if (!isNotFound(error as BusinessError)) {
            throw new Error('Gemini 入口安全存储保存失败');
          }
          // A concurrent device-local cleanup can remove the old row. A new
          // generated alias is safe to add because it cannot collide with it.
          const assetAlias: string = generatedAlias('');
          await asset.add(legacyAttributes(assetAlias, recordBytes(assetAlias, entry)));
        }
      } else {
        await writeManifest(existingManifest === undefined ? undefined : existingManifest.assetAlias, entry, matching);
      }
      const visibleRecords: Array<StoredGeminiRecord> = await queryRecords();
      await removeUnreferencedChunks(visibleRecords);
      return entriesOf(visibleRecords);
    });
  }

  public async remove(aliasInput: string): Promise<Array<GeminiEntry>> {
    const alias: string = aliasInput.trim();
    return GeminiLinkStore.serialized(async (): Promise<Array<GeminiEntry>> => {
      const records: Array<StoredGeminiRecord> = await queryRecords();
      for (let index: number = 0; index < records.length; index += 1) {
        if (records[index].entry.alias === alias) {
          await removeStoredRecord(records[index]);
        }
      }
      const visibleRecords: Array<StoredGeminiRecord> = await queryRecords();
      await removeUnreferencedChunks(visibleRecords);
      return entriesOf(visibleRecords);
    });
  }
}

