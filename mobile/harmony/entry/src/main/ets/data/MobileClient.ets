import { asset } from '@kit.AssetStoreKit';
import { util } from '@kit.ArkTS';
import { BusinessError } from '@kit.BasicServicesKit';
import { http } from '@kit.NetworkKit';
import { RunEtaSummary, RunFreshnessSummary, RunProgressSummary } from './MobileV2Models';
import { RunForecast, RunForecasts } from './RunTiming';

export interface OverviewItem {
  title: string;
  state: string;
  project?: string;
  reference?: string;
  createdAt?: string;
  updatedAt?: string;
  round?: number;
  experimentName?: string;
  summary?: string;
  phase?: string;
  progress?: RunProgressSummary;
  eta?: RunEtaSummary;
  etaScopes?: RunForecasts;
  freshness?: RunFreshnessSummary;
  source?: string;
  privateFallback?: boolean;
}

export interface Overview {
  updatedAt: string;
  tasks: Array<OverviewItem>;
  runs: Array<OverviewItem>;
  queue: Array<OverviewItem>;
  alerts: Array<OverviewItem>;
}

export interface SavedCredentials {
  host: string;
  token: string;
}

export type MobileErrorKind =
  | 'invalid_host'
  | 'invalid_code'
  | 'unauthorized'
  | 'redirect'
  | 'http'
  | 'network'
  | 'invalid_response'
  | 'storage';

export class MobileClientError extends Error {
  public readonly kind: MobileErrorKind;
  public readonly statusCode: number;

  public constructor(kind: MobileErrorKind, message: string, statusCode: number = 0) {
    super(message);
    this.kind = kind;
    this.statusCode = statusCode;
  }
}

interface PairRequest {
  code: string;
}

interface PairPayload {
  token: string | undefined;
}

interface OverviewPayload {
  updatedAt: string | undefined;
  tasks: Array<OverviewItem> | undefined;
  runs: Array<OverviewItem> | undefined;
  queue: Array<OverviewItem> | undefined;
  alerts: Array<OverviewItem> | undefined;
}

interface StoredCredentialsPayload {
  host: string | undefined;
  token: string | undefined;
}

interface ErrorPayload {
  error: string | undefined;
}

type JsonPayload = PairPayload | OverviewPayload;

const CREDENTIALS_ALIAS: string = 'labops.mobile.credentials';
const PAIR_PATH: string = '/mobile/v1/pair';
const OVERVIEW_PATH: string = '/mobile/v1/overview';

const HOST_PATTERN: RegExp = /^https:\/\/(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)*[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?::[0-9]{1,5})?$/;

function encodeText(value: string): Uint8Array {
  return util.TextEncoder.create('utf-8').encodeInto(value);
}

function decodeText(value: Uint8Array): string {
  return util.TextDecoder.create('utf-8', { ignoreBOM: true }).decodeToString(value);
}

function assetAlias(): asset.AssetMap {
  const query: asset.AssetMap = new Map();
  query.set(asset.Tag.ALIAS, encodeText(CREDENTIALS_ALIAS));
  return query;
}

function assetAttributes(secret: string): asset.AssetMap {
  const attributes: asset.AssetMap = assetAlias();
  attributes.set(asset.Tag.SECRET, encodeText(secret));
  attributes.set(asset.Tag.ACCESSIBILITY, asset.Accessibility.DEVICE_UNLOCKED);
  attributes.set(asset.Tag.SYNC_TYPE, asset.SyncType.NEVER);
  attributes.set(asset.Tag.CONFLICT_RESOLUTION, asset.ConflictResolution.OVERWRITE);
  return attributes;
}

function errorCode(error: BusinessError): number {
  return error.code;
}

function invalidResponse(): MobileClientError {
  return new MobileClientError('invalid_response', '服务端返回的数据格式不受支持');
}

function validateToken(value: string): string {
  if (value.length === 0 || value.length > 1024 || /[\r\n]/.test(value)) {
    throw new MobileClientError('invalid_response', '服务端返回的配对结果无效');
  }
  return value;
}

function parseToken(payload: PairPayload): string {
  try {
    if (typeof payload.token !== 'string') {
      throw invalidResponse();
    }
    return validateToken(payload.token);
  } catch (error) {
    if (error instanceof MobileClientError) {
      throw error;
    }
    throw invalidResponse();
  }
}

function optionalText(value: string | undefined, limit: number): string | undefined {
  return typeof value === 'string' && value.length > 0 ? value.slice(0, limit) : undefined;
}

function optionalNumber(value: number | undefined): number {
  return value !== undefined && Number.isFinite(value) ? value : NaN;
}

interface OverviewProgressPayload {
  step: number | undefined;
  totalSteps: number | undefined;
  epoch: number | undefined;
  totalEpochs: number | undefined;
  phaseCompleted: number | undefined;
  phaseTotal: number | undefined;
  observedAt: string | undefined;
}

interface OverviewEtaPayload {
  scope?: string;
  status: string | undefined;
  remainingSeconds: number | undefined;
  estimatedFinishAt: string | undefined;
  reason: string | undefined;
}

interface OverviewFreshnessPayload {
  state: string | undefined;
  observedAt: string | undefined;
  reason: string | undefined;
}

function optionalProgress(value: OverviewProgressPayload | undefined): RunProgressSummary | undefined {
  if (value === undefined || value === null) {
    return undefined;
  }
  return {
    step: optionalNumber(value.step),
    totalSteps: optionalNumber(value.totalSteps),
    epoch: optionalNumber(value.epoch),
    totalEpochs: optionalNumber(value.totalEpochs),
    phaseCompleted: optionalNumber(value.phaseCompleted),
    phaseTotal: optionalNumber(value.phaseTotal),
    observedAt: optionalText(value.observedAt, 40) ?? ''
  };
}

function optionalEta(value: OverviewEtaPayload | undefined): RunEtaSummary | undefined {
  if (value === undefined || value === null) {
    return undefined;
  }
  return {
    status: optionalText(value.status, 32) ?? 'unavailable',
    scope: value.scope === 'experiment' ? 'experiment' : 'stage',
    remainingSeconds: optionalNumber(value.remainingSeconds),
    estimatedFinishAt: optionalText(value.estimatedFinishAt, 40) ?? '',
    reason: optionalText(value.reason, 96) ?? ''
  };
}

function optionalFreshness(value: OverviewFreshnessPayload | undefined): RunFreshnessSummary | undefined {
  if (value === undefined || value === null) {
    return undefined;
  }
  return {
    state: optionalText(value.state, 24) ?? 'unknown',
    observedAt: optionalText(value.observedAt, 40) ?? '',
    reason: optionalText(value.reason, 96) ?? ''
  };
}

function readForecast(value: RunForecast | undefined, scope: string): RunForecast | undefined {
  if (!value || value.scope !== scope) {
    return undefined;
  }
  return {
    scope: scope,
    status: optionalText(value.status, 32) ?? 'unavailable',
    remainingSeconds: optionalNumber(value.remainingSeconds),
    estimatedFinishAt: optionalText(value.estimatedFinishAt, 40) ?? '',
    reason: optionalText(value.reason, 96) ?? '',
    basis: optionalText(value.basis, 96) ?? '',
    sampleCount: optionalNumber(value.sampleCount),
    confidence: optionalNumber(value.confidence),
    rangeLowSeconds: optionalNumber(value.rangeLowSeconds),
    rangeHighSeconds: optionalNumber(value.rangeHighSeconds),
    remainingStageCount: optionalNumber(value.remainingStageCount)
  };
}

function readForecasts(value: RunForecasts | undefined): RunForecasts | undefined {
  if (!value) return undefined;
  const trial = readForecast(value.trial, 'trial');
  const stage = readForecast(value.stage, 'stage');
  const experiment = readForecast(value.experiment, 'experiment');
  if (!trial && !stage && !experiment) return undefined;
  return { trial: trial, stage: stage, experiment: experiment };
}

function itemList(value: Array<OverviewItem> | undefined): Array<OverviewItem> {
  if (value === undefined || !Array.isArray(value)) {
    throw invalidResponse();
  }
  return value.map((entry: OverviewItem): OverviewItem => {
    if (!entry || typeof entry.title !== 'string' || typeof entry.state !== 'string') {
      throw invalidResponse();
    }
    return {
      title: entry.title.slice(0, 160),
      state: entry.state.slice(0, 80),
      project: optionalText(entry.project, 160),
      reference: optionalText(entry.reference, 160),
      createdAt: optionalText(entry.createdAt, 40),
      updatedAt: optionalText(entry.updatedAt, 40),
      round: typeof entry.round === 'number' && Number.isSafeInteger(entry.round) && entry.round > 0
        ? entry.round : undefined,
      experimentName: optionalText(entry.experimentName, 120),
      summary: optionalText(entry.summary, 240),
      phase: optionalText(entry.phase, 80),
      progress: optionalProgress(entry.progress as OverviewProgressPayload | undefined),
      eta: optionalEta(entry.eta as OverviewEtaPayload | undefined),
      etaScopes: readForecasts(entry.etaScopes),
      freshness: optionalFreshness(entry.freshness as OverviewFreshnessPayload | undefined),
      source: optionalText(entry.source, 48),
      privateFallback: entry.privateFallback === true
    };
  });
}

function parseOverview(payload: OverviewPayload): Overview {
  try {
    if (!payload || typeof payload.updatedAt !== 'string') {
      throw invalidResponse();
    }
    return {
      updatedAt: payload.updatedAt.slice(0, 80),
      tasks: itemList(payload.tasks),
      runs: itemList(payload.runs),
      queue: itemList(payload.queue),
      alerts: itemList(payload.alerts)
    };
  } catch (error) {
    if (error instanceof MobileClientError) {
      throw error;
    }
    throw invalidResponse();
  }
}

function serverError(status: number, body: string): MobileClientError | undefined {
  let payload: ErrorPayload | undefined = undefined;
  try {
    payload = JSON.parse(body) as ErrorPayload;
  } catch (error) {
    payload = undefined;
  }
  const code: string = payload !== undefined && payload !== null && typeof payload.error === 'string' ? payload.error : '';
  if (code === 'pairing_invalid') {
    return new MobileClientError('invalid_code', '配对码无效或已过期，请在电脑重新生成', status);
  }
  if (code === 'invalid_request') {
    return new MobileClientError('invalid_code', '配对请求无效，请检查地址和一次性码', status);
  }
  if (code === 'unauthorized') {
    return new MobileClientError('unauthorized', '连接凭据无效或已过期，请重新配对', status);
  }
  if (code === 'not_found') {
    return new MobileClientError('http', '没有找到移动端接口，请确认使用的是服务入口地址', status);
  }
  if (code === 'service_unavailable') {
    return new MobileClientError('network', '电脑端服务暂不可用，请确认 mobile serve 正在运行', status);
  }
  if (status === 400) {
    return new MobileClientError('http', '请求无效，请稍后重试', status);
  }
  return undefined;
}

function parseStoredCredentials(secret: Uint8Array): SavedCredentials | undefined {
  try {
    const payload: StoredCredentialsPayload = JSON.parse(decodeText(secret)) as StoredCredentialsPayload;
    if (!payload || typeof payload.host !== 'string' || typeof payload.token !== 'string') {
      return undefined;
    }
    if (payload.host.length === 0 || payload.token.length === 0) {
      return undefined;
    }
    return {
      host: payload.host,
      token: payload.token
    };
  } catch (error) {
    return undefined;
  }
}

export class MobileClient {
  private host: string = '';
  private token: string = '';

  public async loadCredentials(): Promise<SavedCredentials | undefined> {
    try {
      const saved: SavedCredentials | undefined = await this.readCredentials();
      if (saved === undefined) {
        return undefined;
      }
      const normalizedHost: string = this.normalizeHost(saved.host);
      const validatedToken: string = validateToken(saved.token);
      this.host = normalizedHost;
      this.token = validatedToken;
      return { host: normalizedHost, token: validatedToken };
    } catch (error) {
      if (error instanceof MobileClientError &&
        (error.kind === 'invalid_host' || error.kind === 'invalid_response')) {
        await this.clearCredentials();
        return undefined;
      }
      throw new MobileClientError('storage', '安全凭据读取失败，请重新配对');
    }
  }

  public hasCredentials(): boolean {
    return this.host.length > 0 && this.token.length > 0;
  }

  public async pair(hostInput: string, codeInput: string): Promise<SavedCredentials> {
    const host: string = this.normalizeHost(hostInput);
    const code: string = codeInput.trim();
    if (code.length === 0 || code.length > 256) {
      throw new MobileClientError('invalid_code', '请输入有效的一次性码');
    }

    const pairBody: PairRequest = { code: code };
    const result: PairPayload = await this.request(
      host + PAIR_PATH,
      http.RequestMethod.POST,
      pairBody
    ) as PairPayload;
    const token: string = parseToken(result);
    const credentials: SavedCredentials = { host: host, token: token };
    try {
      await asset.add(assetAttributes(JSON.stringify(credentials)));
    } catch (error) {
      this.host = '';
      this.token = '';
      throw new MobileClientError('storage', '安全凭据存储失败，未建立连接');
    }
    this.host = credentials.host;
    this.token = credentials.token;
    return credentials;
  }

  public async overview(): Promise<Overview> {
    if (!this.hasCredentials()) {
      throw new MobileClientError('unauthorized', '尚未配对');
    }
    const result: OverviewPayload = await this.request(
      this.host + OVERVIEW_PATH,
      http.RequestMethod.GET,
      undefined,
      this.token
    ) as OverviewPayload;
    return parseOverview(result);
  }

  public async clearCredentials(): Promise<void> {
    this.host = '';
    this.token = '';
    try {
      await this.removeCredentialsAsset();
    } catch (error) {
      throw new MobileClientError('storage', '安全凭据清理失败，请稍后重试');
    }
  }

  private normalizeHost(input: string): string {
    let normalized: string = input.trim();
    if (normalized.toLowerCase().startsWith('http://')) {
      throw new MobileClientError('invalid_host', '仅支持严格校验证书的 HTTPS 地址');
    }
    if (normalized.toLowerCase().startsWith('https://')) {
      normalized = 'https://' + normalized.slice('https://'.length);
    } else {
      normalized = 'https://' + normalized;
    }
    normalized = normalized.replace(/\/+$/, '');
    if (!HOST_PATTERN.test(normalized) || normalized.includes('?') || normalized.includes('#') || normalized.includes('@')) {
      throw new MobileClientError('invalid_host', '请输入 HTTPS 主机地址，不含路径和参数');
    }
    const portMatch: RegExpMatchArray | null = normalized.match(/:([0-9]+)$/);
    if (portMatch !== null && (Number(portMatch[1]) < 1 || Number(portMatch[1]) > 65535)) {
      throw new MobileClientError('invalid_host', '端口号无效');
    }
    return normalized;
  }

  private async request(
    url: string,
    method: http.RequestMethod,
    body?: PairRequest,
    bearer?: string
  ): Promise<JsonPayload> {
    if (!url.startsWith('https://') || url.includes('?') || url.includes('#')) {
      throw new MobileClientError('invalid_host', '仅支持不带参数的 HTTPS 地址');
    }

    const headers: Record<string, string> = {
      'Content-Type': 'application/json',
      'Accept': 'application/json',
      'Cache-Control': 'no-store'
    };
    if (bearer !== undefined) {
      headers['Authorization'] = 'Bearer ' + bearer;
      if (method === http.RequestMethod.GET && url === this.host + OVERVIEW_PATH) {
        headers['X-LabOps-Overview'] = 'details-v1';
      }
    }

    const request: http.HttpRequest = http.createHttp();
    try {
      const options: http.HttpRequestOptions = {
        method: method,
        header: headers,
        expectDataType: http.HttpDataType.STRING,
        usingCache: false,
        connectTimeout: 10000,
        readTimeout: 15000,
        maxLimit: 512 * 1024,
        remoteValidation: 'system',
        maxRedirects: 0
      };
      if (body !== undefined) {
        options.extraData = JSON.stringify(body);
      }
      const response: http.HttpResponse = await request.request(url, options);
      const status: number = response.responseCode as number;
      if (status >= 300 && status < 400) {
        throw new MobileClientError('redirect', '服务器要求重定向，已拒绝本次连接', status);
      }
      if (status < 200 || status >= 300) {
        const responseBody: string = typeof response.result === 'string' ? response.result : '';
        const parsed: MobileClientError | undefined = serverError(status, responseBody);
        if (parsed !== undefined) {
          throw parsed;
        }
        if (status === 401 || status === 403) {
          throw new MobileClientError('unauthorized', '连接凭据无效或已过期，请重新配对', status);
        }
        throw new MobileClientError('http', this.httpMessage(status), status);
      }
      if (typeof response.result !== 'string') {
        throw invalidResponse();
      }
      try {
        return JSON.parse(response.result) as JsonPayload;
      } catch (error) {
        throw invalidResponse();
      }
    } catch (error) {
      if (error instanceof MobileClientError) {
        throw error;
      }
      const code: number = errorCode(error as BusinessError);
      if (code === 2300047) {
        throw new MobileClientError('redirect', '服务器要求重定向，已拒绝本次连接', code);
      }
      throw new MobileClientError('network', '无法连接服务器，请检查网络和证书');
    } finally {
      request.destroy();
    }
  }

  private httpMessage(status: number): string {
    if (status === 400) {
      return '请求无效，请检查输入后重试';
    }
    if (status === 404) {
      return '服务端未提供移动端接口';
    }
    if (status === 429) {
      return '尝试过于频繁，请稍后再试';
    }
    if (status >= 500) {
      return '服务暂不可用，请稍后刷新';
    }
    return '服务器返回错误，请稍后重试';
  }

  private async readCredentials(): Promise<SavedCredentials | undefined> {
    const query: asset.AssetMap = assetAlias();
    query.set(asset.Tag.RETURN_TYPE, asset.ReturnType.ALL);
    try {
      const result: Array<asset.AssetMap> = await asset.query(query);
      if (result.length === 0) {
        return undefined;
      }
      const secret: asset.Value | undefined = result[0].get(asset.Tag.SECRET);
      if (!(secret instanceof Uint8Array)) {
        return undefined;
      }
      return parseStoredCredentials(secret);
    } catch (error) {
      if (errorCode(error as BusinessError) === asset.ErrorCode.NOT_FOUND) {
        return undefined;
      }
      throw new MobileClientError('storage', '安全凭据读取失败');
    }
  }

  private async removeCredentialsAsset(): Promise<void> {
    try {
      await asset.remove(assetAlias());
    } catch (error) {
      if (errorCode(error as BusinessError) !== asset.ErrorCode.NOT_FOUND) {
        throw new MobileClientError('storage', '安全凭据清理失败');
      }
    }
  }
}
