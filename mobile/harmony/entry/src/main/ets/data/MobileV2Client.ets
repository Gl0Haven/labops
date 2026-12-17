import { asset } from '@kit.AssetStoreKit';
import { util } from '@kit.ArkTS';
import { cryptoFramework } from '@kit.CryptoArchitectureKit';
import { BusinessError } from '@kit.BasicServicesKit';
import { http } from '@kit.NetworkKit';
import { ChatSendTicket, ChatSendTicketError } from './ChatSendTicket';
import {
  CapabilityItem,
  CapabilitiesSnapshot,
  ChatMessage,
  ChatHandoffSummary,
  ChatSendResult,
  ChatStatus,
  ConversationPage,
  ConversationSummary,
  DeviceTelemetry,
  EtaEstimate,
  EtaSummary,
  GpuTelemetry,
  MetricPoint,
  MonitorAlert,
  MonitorCacheSummary,
  MonitorSnapshot,
  MonitoredQueueItem,
  RunTelemetry,
  RunMetricSeries,
  RunProgressSummary,
  RunFreshnessSummary,
  DeliverySummary,
  InboxItem,
  InboxSnapshot,
  InboxSubscription,
  PushStatus,
  ExperimentActionResult,
  ExperimentParameter,
  ExperimentQueueItem,
  ExperimentSnapshot,
  ExperimentTemplate,
  JobActionResult,
  TargetGrant,
  TargetSummary,
  clampPercent,
  numberValue,
  textValue
} from './MobileV2Models';

export type MobileV2ErrorKind =
  | 'unauthorized'
  | 'assistant_required'
  | 'network'
  | 'redirect'
  | 'http'
  | 'invalid_response'
  | 'invalid_request'
  | 'storage';

export class MobileV2ClientError extends Error {
  public readonly kind: MobileV2ErrorKind;
  public readonly statusCode: number;

  public constructor(kind: MobileV2ErrorKind, message: string, statusCode: number = 0) {
    super(message);
    this.kind = kind;
    this.statusCode = statusCode;
  }
}

interface SavedCredentials {
  host: string;
  token: string;
}

interface CredentialPayload {
  host: string | undefined;
  token: string | undefined;
}

interface ErrorPayload {
  error: string | undefined;
}

interface CapabilityPayload {
  id: string | undefined;
  name: string | undefined;
  label: string | undefined;
  state: string | undefined;
  status: string | undefined;
  detail: string | undefined;
  source: string | undefined;
}

interface CapabilitiesPayload {
  apiVersion: string | undefined;
  version: string | undefined;
  updatedAt: string | undefined;
  source: string | undefined;
  assistant: boolean | undefined;
  capabilities: Array<CapabilityPayload> | undefined;
  items: Array<CapabilityPayload> | undefined;
}

interface EtaRangePayload {
  low: number | undefined;
  high: number | undefined;
}

interface EtaRecordPayload {
  status: string | undefined;
  etaSeconds: number | undefined;
  rangeSeconds: EtaRangePayload | undefined;
  etaRangeSeconds: EtaRangePayload | undefined;
  confidence: number | undefined;
  sampleCount: number | undefined;
  coverage: number | undefined;
  reason: string | undefined;
  basis: Array<string> | undefined;
}

interface EtaPairPayload {
  stage: EtaRecordPayload | undefined;
  experiment: EtaRecordPayload | undefined;
}

interface EtaPayload {
  phaseEndAt: string | undefined;
  phaseEnd: string | undefined;
  experimentEndAt: string | undefined;
  experimentEnd: string | undefined;
  queueStartAt: string | undefined;
  queueStart: string | Record<string, EtaRecordPayload> | undefined;
  lowerBoundAt: string | undefined;
  lower: string | undefined;
  upperBoundAt: string | undefined;
  upper: string | undefined;
  confidence: string | number | undefined;
  sampleCount: number | undefined;
  samples: number | undefined;
  coverage: number | undefined;
  reason: string | undefined;
  stage: EtaRecordPayload | undefined;
  experiment: EtaRecordPayload | undefined;
  runs: Record<string, EtaPairPayload> | undefined;
}

interface PointPayload {
  timestamp: string | undefined;
  ts: string | undefined;
  value: number | undefined;
  metric: number | undefined;
  label: string | undefined;
}

interface GpuPayload {
  uuid: string | undefined;
  id: string | undefined;
  utilizationPct: number | undefined;
  utilization: number | undefined;
  memoryUsedMiB: number | undefined;
  memoryUsed: number | undefined;
  memoryTotalMiB: number | undefined;
  memoryTotal: number | undefined;
  temperatureC: number | undefined;
  temperature: number | undefined;
  powerW: number | undefined;
  power: number | undefined;
  occupancy: string | undefined;
}

interface HostScalarPayload {
  utilizationPct: number | undefined;
  usedMiB: number | undefined;
  totalMiB: number | undefined;
  freeMiB: number | undefined;
  receivedBytesPerSec: number | undefined;
  sentBytesPerSec: number | undefined;
}

interface HostNetworkPayload {
  receivedBytesPerSec: number | undefined;
  sentBytesPerSec: number | undefined;
}

interface DevicePayload {
  name: string | undefined;
  hostname: string | undefined;
  state: string | undefined;
  status: string | undefined;
  updatedAt: string | undefined;
  cpuPct: number | undefined;
  cpu: number | HostScalarPayload | undefined;
  memoryPct: number | undefined;
  memory: number | HostScalarPayload | undefined;
  diskPct: number | undefined;
  disk: number | HostScalarPayload | undefined;
  networkInBps: number | undefined;
  network?: HostNetworkPayload;
  networkIn: number | HostNetworkPayload | undefined;
  networkOutBps: number | undefined;
  networkOut: number | HostNetworkPayload | undefined;
  gpus: Array<GpuPayload> | undefined;
  gpu: Array<GpuPayload> | undefined;
  collectedAt: string | undefined;
  missing: Array<string> | undefined;
}

interface ProgressPayload {
  step: number | undefined;
  totalSteps: number | undefined;
  epoch: number | undefined;
  totalEpochs: number | undefined;
  phase: string | undefined;
  phaseCompleted: number | undefined;
  phaseTotal: number | undefined;
  observedAt: string | undefined;
}

interface FreshnessPayload {
  state: string | undefined;
  observedAt: string | undefined;
  reason: string | undefined;
}

interface MetricsPayload {
  throughput: number | undefined;
  throughputUnit: string | undefined;
  loss: number | undefined;
  quality: Record<string, number> | number | undefined;
  gpu: Array<GpuPayload> | undefined;
  source: string | undefined;
}

interface HistorySamplePayload {
  timestamp: string | undefined;
  step: number | undefined;
  totalSteps: number | undefined;
  epoch: number | undefined;
  totalEpochs: number | undefined;
  phase: string | undefined;
  throughput: number | undefined;
  throughputUnit: string | undefined;
  loss: number | undefined;
  quality: Record<string, number> | number | undefined;
  etaSeconds: number | undefined;
  status: string | undefined;
}

interface HistoryPayload {
  samples: Array<HistorySamplePayload> | undefined;
}

interface RunPayload {
  id: string | undefined;
  runId: string | undefined;
  title: string | undefined;
  name: string | undefined;
  project: string | undefined;
  experimentName: string | undefined;
  summary: string | undefined;
  updatedAt: string | undefined;
  source: string | undefined;
  privateFallback: boolean | undefined;
  state: string | undefined;
  status: string | undefined;
  phase: string | undefined;
  step: number | undefined;
  epoch: number | undefined;
  throughput: number | undefined;
  loss: number | undefined;
  quality: number | undefined;
  points: Array<PointPayload> | undefined;
  curve: Array<PointPayload> | undefined;
  eta: EtaPayload | undefined;
  progress: ProgressPayload | undefined;
  metrics: MetricsPayload | undefined;
  history: HistoryPayload | undefined;
  freshness: FreshnessPayload | undefined;
}

interface AlertPayload {
  id: string | undefined;
  title: string | undefined;
  state: string | undefined;
  status: string | undefined;
  detail: string | undefined;
  createdAt: string | undefined;
  source: string | undefined;
}

interface CachePayload {
  stale: boolean | undefined;
  lastSuccessAt: string | undefined;
  lastError: string | undefined;
}

interface MonitorPayload {
  generatedAt: string | undefined;
  updatedAt: string | undefined;
  source: string | SourcePayload | undefined;
  host: DevicePayload | undefined;
  device: DevicePayload | undefined;
  telemetry: DevicePayload | undefined;
  runs: Array<RunPayload> | undefined;
  run: RunPayload | undefined;
  eta: EtaPayload | undefined;
  alerts: Array<AlertPayload> | undefined;
  cache: CachePayload | undefined;
  queue?: MonitorQueuePayload;
}

interface MonitorQueuePayload {
  items: Array<MonitorQueueRow>;
}

interface MonitorQueueRow {
  queueId: string;
  title: string;
  status: string;
}

interface SourcePayload {
  name: string | undefined;
  version: string | undefined;
  host: string | undefined;
  readOnly: boolean | undefined;
}

interface ProviderKeyState {
  configured: boolean;
  verified: boolean;
  error?: string;
}

interface ChatStatusPayload {
  key?: ProviderKeyState;
  partialText: string | undefined;
  state: string | undefined;
  status: string | undefined;
  requestId: string | undefined;
  conversationId: string | undefined;
  cursor: string | undefined;
  model: string | undefined;
  detail: string | undefined;
  updatedAt: string | undefined;
}

interface ModelChoice {
  model: string;
}

interface ModelListPayload {
  items: Array<ModelChoice>;
  advertised: Array<string> | undefined;
}

interface ConversationPayload {
  id: string | undefined;
  conversationId: string | undefined;
  title: string | undefined;
  model: string | undefined;
  target: string | undefined;
  sessionId: string | undefined;
  state: string | undefined;
  status: string | undefined;
  updatedAt: string | undefined;
  unreadCount: number | undefined;
}

interface ConversationsPayload {
  items: Array<ConversationPayload> | undefined;
  conversations: Array<ConversationPayload> | undefined;
  updatedAt: string | undefined;
  source: string | undefined;
}

interface MessagePayload {
  id: string | undefined;
  messageId: string | undefined;
  conversationId: string | undefined;
  role: string | undefined;
  content: string | undefined;
  text: string | undefined;
  state: string | undefined;
  status: string | undefined;
  createdAt: string | undefined;
  source: string | undefined;
  cursor: string | undefined;
  requestId: string | undefined;
  targetId: string | undefined;
  toolCallId: string | undefined;
  parentRequestId: string | undefined;
  external: boolean | undefined;
  untrusted: boolean | undefined;
}

interface HandoffPayload {
  requestId: string | undefined;
  parentRequestId: string | undefined;
  state: string | undefined;
  targetKind: string | undefined;
  targetLabel: string | undefined;
  replyMessageId: string | undefined;
}

interface MessagesPayload {
  conversationId: string | undefined;
  afterMessageId?: string;
  items: Array<MessagePayload> | undefined;
  messages: Array<MessagePayload> | undefined;
  nextCursor: string | undefined;
  cursor: string | undefined;
  hasMore: boolean | undefined;
  updatedAt: string | undefined;
  source: string | undefined;
  handoffs: Array<HandoffPayload> | undefined;
}

interface DeepSeekKeyPayload {
  provider: string;
  key: string;
}

interface ChatSendPayload {
  conversationId: string | undefined;
  content: string;
  model: string | undefined;
  target: string | undefined;
  projectId: string | undefined;
  sessionId: string | undefined;
  requestId: string;
}

interface ChatStopPayload {
  requestId: string;
}

interface TargetPayload {
  targetId: string | undefined;
  id: string | undefined;
  kind: string | undefined;
  threadId: string | undefined;
  alias: string | undefined;
  state: string | undefined;
  status: string | undefined;
  updatedAt: string | undefined;
  granted: boolean | undefined;
  allowAuto: boolean | undefined;
}

interface TargetsPayload {
  items: Array<TargetPayload> | undefined;
  targets: Array<TargetPayload> | undefined;
}

interface TargetGrantPayload {
  targetId: string | undefined;
  peerToken: string | undefined;
  token: string | undefined;
  revoked: boolean | undefined;
}

interface DeliveryPayload {
  deliveryId: string | undefined;
  id: string | undefined;
  targetId: string | undefined;
  state: string | undefined;
  status: string | undefined;
  text: string | undefined;
  textPreview: string | undefined;
  reply: string | undefined;
  requestId: string | undefined;
  createdAt: string | undefined;
  updatedAt: string | undefined;
  source: string | undefined;
  sourceTargetId: string | undefined;
  parentRequestId: string | undefined;
}

interface DeliveriesPayload {
  items: Array<DeliveryPayload> | undefined;
  deliveries: Array<DeliveryPayload> | undefined;
}

interface TargetRevokeResponse {
  targetId: string | undefined;
  revoked: boolean | undefined;
}

interface TargetRegisterPayload {
  kind: string;
  threadId: string;
  alias: string;
}

interface TargetGrantRequestPayload {
  targetId: string;
  allowAuto: boolean;
}

interface TargetRevokePayload {
  targetId: string;
}

interface DeliverySendPayload {
  targetId: string;
  text: string;
  requestId: string;
}

interface ChatSendResponsePayload {
  requestId: string | undefined;
  conversationId: string | undefined;
  messageId: string | undefined;
  state: string | undefined;
  cursor: string | undefined;
  source: string | undefined;
}

interface AckPayload {
  accepted: boolean | undefined;
  read: boolean | undefined;
  runId: string | undefined;
  subscribed: boolean | undefined;
  state: string | undefined;
  updatedAt: string | undefined;
}

interface PushStatusPayload {
  enabled: boolean | undefined;
  configured: boolean | undefined;
  registered: boolean | undefined;
  cloudAccepted: boolean | undefined;
  deviceDelivered: boolean | undefined;
  source: string | undefined;
}

interface PushRegisterPayload {
  token: string;
}

interface InboxItemPayload {
  runId: string | undefined;
  kind: string | undefined;
  title: string | undefined;
  createdAt: string | undefined;
  readAt: string | undefined;
}

interface InboxSubscriptionPayload {
  runId: string | undefined;
  minutesBefore: number | undefined;
  deadline: string | undefined;
  enabled: boolean | undefined;
  diagnoseSlowdown: boolean | undefined;
  codexTargetId: string | undefined;
  claudeTargetId: string | undefined;
}

interface InboxPayload {
  pausedUntil: string | undefined;
  items: Array<InboxItemPayload> | undefined;
  subscriptions: Array<InboxSubscriptionPayload> | undefined;
  updatedAt: string | undefined;
  source: string | undefined;
}

interface InboxDeepLinkPayload {
  state: string | undefined;
  target: string | undefined;
  item: InboxItemPayload | undefined;
  fallback: string | undefined;
  reason: string | undefined;
}

export interface InboxDeepLinkResolution {
  fallback: boolean;
  item: InboxItem | undefined;
}

interface InboxPause {
  until: string | null;
}

interface InboxWatchPayload {
  runId: string;
  minutesBefore: number;
  deadline: string | undefined;
  enabled: boolean | undefined;
  diagnoseSlowdown: boolean | undefined;
  codexTargetId: string | undefined;
  claudeTargetId: string | undefined;
}

interface InboxReadPayload {
  runId: string;
  kind: string;
}

interface ExperimentParameterPayload {
  name: string | undefined;
  type: string | undefined;
  required: boolean | undefined;
  default: string | number | boolean | undefined;
  minimum: string | number | undefined;
  maximum: string | number | undefined;
  choices: Array<string | number | boolean> | undefined;
}

interface ExperimentTemplatePayload {
  templateId: string | undefined;
  repoId: string | undefined;
  title: string | undefined;
  parameters: Array<ExperimentParameterPayload> | undefined;
  supportsResume: boolean | undefined;
}

interface ExperimentQueueItemPayload {
  queueId: string | undefined;
  requestId: string | undefined;
  repoId: string | undefined;
  templateId: string | undefined;
  parameters: Object | undefined;
  priority: number | undefined;
  status: string | undefined;
  state: string | undefined;
  runId: string | undefined;
  createdAt: string | undefined;
  updatedAt: string | undefined;
}

interface ExperimentTemplatesPayload {
  apiVersion: string | undefined;
  templates: Array<ExperimentTemplatePayload> | undefined;
}

interface ExperimentQueuePayload {
  apiVersion: string | undefined;
  items: Array<ExperimentQueueItemPayload> | undefined;
}

interface ExperimentActionPayload {
  apiVersion: string | undefined;
  requestId: string | undefined;
  operation: string | undefined;
  status: string | undefined;
  state: string | undefined;
  queueId: string | undefined;
  runId: string | undefined;
  source: string | undefined;
  observed: string | undefined;
  error: string | undefined;
  errorStatus: number | undefined;
  createdAt: string | undefined;
  updatedAt: string | undefined;
}

interface ExperimentEnqueuePayload {
  requestId: string;
  templateId: string;
  parameters: Object;
  priority: number;
  fallback: boolean;
}

interface ExperimentQueueActionPayload {
  requestId: string;
  queueId: string;
  fallback: boolean;
}

interface ExperimentActionRequestPayload {
  requestId: string;
  queueId: string;
  checkpoint: string | undefined;
  priority: number | undefined;
  fallback: boolean;
}

interface JobRequestPayload {
  requestId: string;
  queueId: string;
  targetId: string | undefined;
  allowFallback: boolean;
}

interface JobDiagnosePayload {
  requestId: string;
  runId: string;
  targetId: string | undefined;
  planFirst: boolean;
  claudeTargetId: string | undefined;
}

interface JobActionPayload {
  requestId: string | undefined;
  queueId: string | undefined;
  runId: string | undefined;
  route: string | undefined;
  state: string | undefined;
  source: string | undefined;
}

type V2Body = DeepSeekKeyPayload | ChatSendPayload | ChatStopPayload | TargetRegisterPayload |
  TargetGrantRequestPayload | TargetRevokePayload | DeliverySendPayload | InboxWatchPayload | InboxReadPayload |
  ExperimentEnqueuePayload | ExperimentQueueActionPayload | ExperimentActionRequestPayload |
  JobRequestPayload | JobDiagnosePayload | PushRegisterPayload | InboxPause;
type V2Payload = CapabilitiesPayload | MonitorPayload | ChatStatusPayload |
  ConversationsPayload | MessagesPayload | ChatSendResponsePayload | AckPayload | TargetsPayload |
  TargetGrantPayload | TargetRevokeResponse | DeliveriesPayload | DeliveryPayload | InboxPayload |
  InboxDeepLinkPayload | ExperimentTemplatesPayload | ExperimentQueuePayload | ExperimentActionPayload | JobActionPayload |
  PushStatusPayload | ModelListPayload;

const CREDENTIALS_ALIAS: string = 'labops.mobile.credentials';
const V2_PREFIX: string = '/mobile/v2';
const HOST_PATTERN: RegExp = /^https:\/\/(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)*[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?::[0-9]{1,5})?$/;

function encodeText(value: string): Uint8Array {
  return util.TextEncoder.create('utf-8').encodeInto(value);
}

function credentialFingerprint(host: string, token: string): string {
  const digest = cryptoFramework.createMd('SHA256');
  digest.updateSync({ data: encodeText(host + '\u0000' + token) });
  const result: Uint8Array = digest.digestSync().data;
  let encoded: string = '';
  for (let index: number = 0; index < result.length; index += 1) {
    const part: string = result[index].toString(16);
    encoded += part.length === 1 ? '0' + part : part;
  }
  return encoded;
}

function decodeText(value: Uint8Array): string {
  return util.TextDecoder.create('utf-8', { ignoreBOM: true }).decodeToString(value);
}

function assetQuery(): asset.AssetMap {
  const query: asset.AssetMap = new Map();
  query.set(asset.Tag.ALIAS, encodeText(CREDENTIALS_ALIAS));
  return query;
}

function errorCode(error: BusinessError): number {
  return error.code;
}

function invalidResponse(): MobileV2ClientError {
  return new MobileV2ClientError('invalid_response', '服务端返回的数据格式不受支持');
}

function textField(value: string | undefined, fallback: string = ''): string {
  return typeof value === 'string' ? value.slice(0, 512) : fallback;
}

function messageText(value: string | undefined): string {
  return typeof value === 'string' ? value.slice(0, 65536) : '';
}

function validateToken(value: string): string {
  if (value.length === 0 || value.length > 1024 || /[\r\n]/.test(value)) {
    throw new MobileV2ClientError('invalid_response', '连接凭据无效');
  }
  return value;
}

function parseCredentials(secret: Uint8Array): SavedCredentials | undefined {
  try {
    const payload: CredentialPayload = JSON.parse(decodeText(secret)) as CredentialPayload;
    if (!payload || typeof payload.host !== 'string' || typeof payload.token !== 'string') {
      return undefined;
    }
    if (payload.host.length === 0 || payload.token.length === 0) {
      return undefined;
    }
    return { host: payload.host, token: payload.token };
  } catch (error) {
    return undefined;
  }
}

function statusMessage(status: number): string {
  if (status === 404) {
    return '服务端尚未提供 LabOps 2.0 能力';
  }
  if (status === 409) {
    return '服务端拒绝了当前操作，请确认授权范围';
  }
  if (status === 429) {
    return '请求过于频繁，请稍后重试';
  }
  if (status >= 500) {
    return '服务端暂不可用，请稍后重试';
  }
  return '服务端返回错误，请稍后重试';
}

function parseHttpError(status: number, body: string): MobileV2ClientError {
  let code: string = '';
  try {
    const payload: ErrorPayload = JSON.parse(body) as ErrorPayload;
    if (payload && typeof payload.error === 'string') {
      code = payload.error;
    }
  } catch (error) {
    code = '';
  }
  if (code === 'assistant_pairing_required') {
    return new MobileV2ClientError('assistant_required', '当前设备仍是只读配对；请用 assistant 配对码重新授权，原 v1 配对不会被清除', status);
  }
  if (status === 401 || status === 403 || code === 'unauthorized' || code === 'device_not_authorized') {
    return new MobileV2ClientError('unauthorized', '设备未获授权或连接已撤销，请重新配对', status);
  }
  if (code === 'capability_unavailable') {
    return new MobileV2ClientError('http', '该能力当前不可用，服务端未报告成功', status);
  }
  if (code === 'push_not_configured') {
    return new MobileV2ClientError(
      'http',
      '电脑端尚未启用华为推送。请在电脑配置推送服务账号，重启手机网关后再点登记。',
      status
    );
  }
  if (code === 'invalid_service_account' || code === 'project_mismatch') {
    return new MobileV2ClientError(
      'http',
      '电脑端的推送服务账号配置无效。请核对 Labops 项目的服务账号密钥文件，然后重启手机网关。',
      status
    );
  }
  return new MobileV2ClientError('http', statusMessage(status), status);
}

function emptyEtaEstimate(): EtaEstimate {
  return {
    status: 'unavailable',
    etaSeconds: -1,
    rangeLowSeconds: -1,
    rangeHighSeconds: -1,
    confidence: 0,
    sampleCount: 0,
    coverage: 0,
    reason: '',
    basis: ''
  };
}

function parseEtaEstimate(payload: EtaRecordPayload | undefined): EtaEstimate {
  if (payload == null) {
    return emptyEtaEstimate();
  }
  const range: EtaRangePayload | undefined = payload.rangeSeconds ?? payload.etaRangeSeconds;
  const low: number = range != null && typeof range.low === 'number' && Number.isFinite(range.low) ? Math.max(0, range.low) : -1;
  const high: number = range != null && typeof range.high === 'number' && Number.isFinite(range.high) ? Math.max(low, range.high) : -1;
  const seconds: number = payload.etaSeconds !== undefined && Number.isFinite(payload.etaSeconds) ? Math.max(0, payload.etaSeconds) : -1;
  const basis: string = payload.basis !== undefined && Array.isArray(payload.basis) ? payload.basis.join(', ') : '';
  return {
    status: textField(payload.status, 'unavailable'),
    etaSeconds: seconds,
    rangeLowSeconds: low,
    rangeHighSeconds: high,
    confidence: clampRatio(numberValue(payload.confidence)),
    sampleCount: numberValue(payload.sampleCount),
    coverage: clampRatio(numberValue(payload.coverage)),
    reason: textField(payload.reason),
    basis: basis
  };
}

function etaSummaryEmpty(): EtaSummary {
  return {
    phaseEndAt: '',
    experimentEndAt: '',
    queueStartAt: '',
    lowerBoundAt: '',
    upperBoundAt: '',
    confidence: '',
    sampleCount: 0,
    coverage: 0,
    reason: '',
    stage: emptyEtaEstimate(),
    experiment: emptyEtaEstimate(),
    queue: emptyEtaEstimate()
  };
}

function etaRecordFromLegacy(payload: EtaPayload): EtaRecordPayload | undefined {
  const hasLegacy: boolean = payload.phaseEndAt !== undefined || payload.experimentEndAt !== undefined ||
    payload.confidence !== undefined || payload.sampleCount !== undefined || payload.coverage !== undefined;
  if (!hasLegacy) {
    return undefined;
  }
  const confidence: number = typeof payload.confidence === 'number' ? payload.confidence : 0;
  return {
    status: 'reported',
    etaSeconds: undefined,
    rangeSeconds: undefined,
    etaRangeSeconds: undefined,
    confidence: confidence,
    sampleCount: payload.sampleCount !== undefined ? payload.sampleCount : payload.samples,
    coverage: payload.coverage,
    reason: payload.reason,
    basis: undefined
  };
}

function parseEta(payload: EtaPayload | undefined): EtaSummary {
  const result: EtaSummary = etaSummaryEmpty();
  if (payload == null) {
    return result;
  }
  const legacy: EtaRecordPayload | undefined = etaRecordFromLegacy(payload);
  result.stage = parseEtaEstimate(payload.stage !== undefined ? payload.stage : legacy);
  result.experiment = parseEtaEstimate(payload.experiment !== undefined ? payload.experiment : legacy);
  result.phaseEndAt = textField(payload.phaseEndAt !== undefined ? payload.phaseEndAt : payload.phaseEnd);
  result.experimentEndAt = textField(payload.experimentEndAt !== undefined ? payload.experimentEndAt : payload.experimentEnd);
  result.queueStartAt = typeof payload.queueStart === 'string'
    ? textField(payload.queueStart)
    : textField(payload.queueStartAt);
  result.lowerBoundAt = textField(payload.lowerBoundAt !== undefined ? payload.lowerBoundAt : payload.lower);
  result.upperBoundAt = textField(payload.upperBoundAt !== undefined ? payload.upperBoundAt : payload.upper);
  result.confidence = payload.confidence !== undefined ? String(payload.confidence) :
    (result.stage.confidence > 0 ? (result.stage.confidence * 100).toFixed(0) + '%' : '');
  result.sampleCount = payload.sampleCount !== undefined ? numberValue(payload.sampleCount) : result.stage.sampleCount;
  result.coverage = payload.coverage !== undefined ? clampPercent(numberValue(payload.coverage) * 100) : result.stage.coverage * 100;
  result.reason = textField(payload.reason !== undefined ? payload.reason : result.stage.reason);
  return result;
}

function parseEtaPair(payload: EtaPairPayload | undefined): EtaSummary {
  if (payload == null) {
    return etaSummaryEmpty();
  }
  return parseEta({
    phaseEndAt: undefined,
    phaseEnd: undefined,
    experimentEndAt: undefined,
    experimentEnd: undefined,
    queueStartAt: undefined,
    queueStart: undefined,
    lowerBoundAt: undefined,
    lower: undefined,
    upperBoundAt: undefined,
    upper: undefined,
    confidence: undefined,
    sampleCount: undefined,
    samples: undefined,
    coverage: undefined,
    reason: undefined,
    stage: payload.stage,
    experiment: payload.experiment,
    runs: undefined
  });
}

function parsePoint(payload: PointPayload): MetricPoint {
  return {
    timestamp: textField(payload.timestamp !== undefined ? payload.timestamp : payload.ts),
    value: numberValue(payload.value ?? payload.metric, NaN),
    label: textField(payload.label)
  };
}

function clampRatio(value: number): number {
  if (!Number.isFinite(value)) {
    return 0;
  }
  return Math.max(0, Math.min(1, value));
}

function nestedUtilization(value: number | HostScalarPayload | undefined): number {
  if (typeof value === 'number') {
    return value;
  }
  return value != null ? numberValue(value.utilizationPct, NaN) : NaN;
}

function nestedNetwork(value: number | HostNetworkPayload | undefined, field: 'received' | 'sent'): number {
  if (typeof value === 'number') {
    return value;
  }
  if (value == null) {
    return NaN;
  }
  return field === 'received' ? numberValue(value.receivedBytesPerSec, NaN) : numberValue(value.sentBytesPerSec, NaN);
}

function qualityScore(value: Record<string, number> | number | undefined): number {
  if (typeof value === 'number') {
    return numberValue(value, NaN);
  }
  if (value == null) {
    return NaN;
  }
  if (Number.isFinite(value.accuracy)) {
    return value.accuracy;
  }
  if (Number.isFinite(value.score)) {
    return value.score;
  }
  const keys: Array<string> = Object.keys(value);
  for (let index: number = 0; index < keys.length; index += 1) {
    const item: number = value[keys[index]];
    if (Number.isFinite(item)) {
      return item;
    }
  }
  return NaN;
}

function qualityText(value: Record<string, number> | number | undefined): string {
  if (typeof value === 'number' || value == null) {
    return '';
  }
  const parts: Array<string> = [];
  const keys: Array<string> = Object.keys(value);
  for (let index: number = 0; index < keys.length; index += 1) {
    const key: string = keys[index];
    const item: number = value[key];
    if (Number.isFinite(item)) {
      parts.push(key + '=' + item.toFixed(3));
    }
  }
  return parts.slice(0, 4).join(' · ');
}

function addMetricSample(groups: Map<string, RunMetricSeries>, id: string, name: string, unit: string,
  timestamp: string, label: string, value: number | undefined): void {
  if (typeof value !== 'number' || !Number.isFinite(value) || !Number.isFinite(Date.parse(timestamp))) {
    return;
  }
  let series = groups.get(id);
  if (series === undefined) {
    series = { id: id, label: name, unit: unit, points: [] };
    groups.set(id, series);
  }
  const point: MetricPoint = { timestamp: timestamp, value: value, label: label };
  series.points.push(point);
}

function runMetricSeries(payload: RunPayload): Array<RunMetricSeries> {
  const groups: Map<string, RunMetricSeries> = new Map();
  const samples = payload.history?.samples;
  if (Array.isArray(samples)) {
    samples.forEach((sample: HistorySamplePayload) => {
      const time: string = textField(sample.timestamp);
      const label: string = Number.isFinite(sample.step) ? 'Step ' + String(sample.step) : '';
      const unit: string = textField(sample.throughputUnit);
      addMetricSample(groups, 'throughput:' + unit, '吞吐', unit, time, label, sample.throughput);
      addMetricSample(groups, 'loss', 'Loss', '', time, label, sample.loss);
      const quality = sample.quality;
      if (typeof quality === 'number') {
        addMetricSample(groups, 'quality', '质量', '', time, label, quality);
      } else if (quality != null) {
        Object.keys(quality).forEach((name: string) => {
          addMetricSample(groups, 'quality:' + name, name, '', time, label, quality[name]);
        });
      }
      addMetricSample(groups, 'step', '训练步数', 'step', time, label, sample.step);
    });
  }
  const legacy = payload.points ?? payload.curve;
  if (Array.isArray(legacy)) {
    legacy.forEach((raw: PointPayload) => {
      const point = parsePoint(raw);
      addMetricSample(groups, 'reported', '历史指标', '', point.timestamp, point.label, point.value);
    });
  }
  const series: Array<RunMetricSeries> = [];
  groups.forEach((item: RunMetricSeries) => {
    item.points.sort((a: MetricPoint, b: MetricPoint): number => Date.parse(a.timestamp) - Date.parse(b.timestamp));
    series.push(item);
  });
  return series;
}

function parseGpu(payload: GpuPayload): GpuTelemetry {
  return {
    uuid: textField(payload.uuid !== undefined ? payload.uuid : payload.id, 'GPU'),
    utilizationPct: numberValue(payload.utilizationPct ?? payload.utilization, NaN),
    memoryUsedMiB: numberValue(payload.memoryUsedMiB ?? payload.memoryUsed, NaN),
    memoryTotalMiB: numberValue(payload.memoryTotalMiB ?? payload.memoryTotal, NaN),
    temperatureC: numberValue(payload.temperatureC ?? payload.temperature, NaN),
    powerW: numberValue(payload.powerW ?? payload.power, NaN)
  };
}

function parseDevice(payload: DevicePayload): DeviceTelemetry {
  const gpus: Array<GpuTelemetry> = [];
  const rawGpus: Array<GpuPayload> | undefined = payload.gpus !== undefined ? payload.gpus : payload.gpu;
  if (rawGpus !== undefined && Array.isArray(rawGpus)) {
    rawGpus.forEach((gpu: GpuPayload) => gpus.push(parseGpu(gpu)));
  }
  return {
    name: textField(payload.name !== undefined ? payload.name : payload.hostname, '受管设备'),
    state: textField(payload.state !== undefined ? payload.state : payload.status, 'UNKNOWN'),
    updatedAt: textField(payload.updatedAt !== undefined ? payload.updatedAt : payload.collectedAt),
    cpuPct: numberValue(payload.cpuPct, nestedUtilization(payload.cpu)),
    memoryPct: numberValue(payload.memoryPct, nestedUtilization(payload.memory)),
    diskPct: numberValue(payload.diskPct, nestedUtilization(payload.disk)),
    networkInBps: numberValue(payload.networkInBps, nestedNetwork(payload.network ?? payload.networkIn, 'received')),
    networkOutBps: numberValue(payload.networkOutBps, nestedNetwork(payload.network ?? payload.networkOut, 'sent')),
    gpus: gpus
  };
}

function parseRun(payload: RunPayload): RunTelemetry {
  const progress: ProgressPayload | undefined = payload.progress ?? undefined;
  const metrics: MetricsPayload | undefined = payload.metrics ?? undefined;
  const quality: Record<string, number> | number | undefined = metrics !== undefined ? metrics.quality : payload.quality;
  const progressSummary: RunProgressSummary | undefined = progress !== undefined ? {
    step: numberValue(progress.step, NaN),
    totalSteps: numberValue(progress.totalSteps, NaN),
    epoch: numberValue(progress.epoch, NaN),
    totalEpochs: numberValue(progress.totalEpochs, NaN),
    phaseCompleted: numberValue(progress.phaseCompleted, NaN),
    phaseTotal: numberValue(progress.phaseTotal, NaN),
    observedAt: textField(progress.observedAt)
  } : undefined;
  const freshnessPayload: FreshnessPayload | undefined = payload.freshness;
  const freshness: RunFreshnessSummary | undefined = freshnessPayload !== undefined ? {
    state: textField(freshnessPayload.state, 'unknown'),
    observedAt: textField(freshnessPayload.observedAt),
    reason: textField(freshnessPayload.reason)
  } : undefined;
  return {
    id: textField(payload.id !== undefined ? payload.id : payload.runId),
    title: textField(payload.title !== undefined ? payload.title : payload.name, '未命名运行'),
    project: textField(payload.project),
    experimentName: textField(payload.experimentName !== undefined ? payload.experimentName : payload.title !== undefined ? payload.title : payload.name, '未命名实验'),
    summary: textField(payload.summary !== undefined ? payload.summary : payload.title !== undefined ? payload.title : payload.name, '实验内容未报告'),
    updatedAt: textField(payload.updatedAt),
    source: textField(payload.source, 'server'),
    privateFallback: payload.privateFallback === true,
    state: textField(payload.state !== undefined ? payload.state : payload.status, 'UNKNOWN'),
    phase: textField(payload.phase !== undefined ? payload.phase : progress !== undefined ? progress.phase : undefined),
    step: numberValue(payload.step ?? progress?.step, NaN),
    totalSteps: numberValue(progress?.totalSteps, NaN),
    epoch: numberValue(payload.epoch ?? progress?.epoch, NaN),
    totalEpochs: numberValue(progress?.totalEpochs, NaN),
    throughput: numberValue(payload.throughput ?? metrics?.throughput, NaN),
    throughputUnit: textField(metrics !== undefined ? metrics.throughputUnit : undefined),
    loss: numberValue(payload.loss ?? metrics?.loss, NaN),
    quality: qualityScore(quality),
    qualityDetail: qualityText(quality),
    series: runMetricSeries(payload),
    progressSummary: progressSummary,
    freshness: freshness,
    eta: payload.eta !== undefined ? parseEta(payload.eta) : etaSummaryEmpty()
  };
}

function parseAlert(payload: AlertPayload): MonitorAlert {
  return {
    id: textField(payload.id),
    title: textField(payload.title, '未命名提醒'),
    state: textField(payload.state !== undefined ? payload.state : payload.status, 'UNKNOWN'),
    detail: textField(payload.detail),
    createdAt: textField(payload.createdAt),
    source: textField(payload.source, 'server')
  };
}

function parseMonitorCache(payload: CachePayload | undefined): MonitorCacheSummary {
  return {
    stale: payload !== undefined && payload.stale === true,
    lastSuccessAt: textField(payload !== undefined ? payload.lastSuccessAt : undefined),
    lastError: textField(payload !== undefined ? payload.lastError : undefined)
  };
}

function sourceText(value: string | SourcePayload | undefined): string {
  if (typeof value === 'string') {
    return textField(value, 'server');
  }
  if (value !== undefined) {
    const name: string = textField(value.name);
    const version: string = textField(value.version);
    if (name.length > 0 && version.length > 0) {
      return name + ' ' + version;
    }
    if (name.length > 0) {
      return name;
    }
    if (value.host !== undefined && value.host.length > 0) {
      return value.host;
    }
  }
  return 'server';
}

function parseTarget(payload: TargetPayload): TargetSummary {
  return {
    targetId: textField(payload.targetId !== undefined ? payload.targetId : payload.id),
    kind: textField(payload.kind, 'unknown'),
    threadId: textField(payload.threadId),
    alias: textField(payload.alias, '未命名目标'),
    state: textField(payload.state !== undefined ? payload.state : payload.status, 'UNKNOWN'),
    updatedAt: textField(payload.updatedAt),
    granted: payload.granted === true,
    allowAuto: payload.allowAuto === true
  };
}

function parseDelivery(payload: DeliveryPayload): DeliverySummary {
  return {
    deliveryId: textField(payload.deliveryId !== undefined ? payload.deliveryId :
      (payload.id !== undefined ? payload.id : payload.requestId)),
    targetId: textField(payload.targetId),
    state: textField(payload.state !== undefined ? payload.state : payload.status, 'UNKNOWN'),
    text: messageText(payload.text ?? payload.textPreview),
    reply: messageText(payload.reply),
    requestId: textField(payload.requestId),
    createdAt: textField(payload.createdAt),
    updatedAt: textField(payload.updatedAt),
    source: textField(payload.source, 'server'),
    sourceTargetId: textField(payload.sourceTargetId),
    parentRequestId: textField(payload.parentRequestId)
  };
}

function parseChatHandoff(payload: HandoffPayload): ChatHandoffSummary {
  const result: ChatHandoffSummary = {
    requestId: textField(payload.requestId),
    parentRequestId: textField(payload.parentRequestId),
    state: textField(payload.state, 'unknown')
  };
  const targetKind: string = textField(payload.targetKind);
  const targetLabel: string = textField(payload.targetLabel);
  const replyMessageId: string = textField(payload.replyMessageId);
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

function parseInboxItem(payload: InboxItemPayload): InboxItem {
  return {
    runId: textField(payload.runId),
    kind: textField(payload.kind, 'notice'),
    title: textField(payload.title, '训练提醒'),
    createdAt: textField(payload.createdAt),
    readAt: textField(payload.readAt)
  };
}

function parseInboxSubscription(payload: InboxSubscriptionPayload): InboxSubscription {
  return {
    runId: textField(payload.runId),
    minutesBefore: numberValue(payload.minutesBefore, 30),
    deadline: textField(payload.deadline),
    enabled: payload.enabled !== false,
    diagnoseSlowdown: payload.diagnoseSlowdown === true,
    codexTargetId: textField(payload.codexTargetId),
    claudeTargetId: textField(payload.claudeTargetId)
  };
}

function scalarText(value: string | number | boolean | undefined): string {
  if (value === undefined) {
    return '';
  }
  return typeof value === 'string' ? value : String(value);
}

function parseExperimentParameter(payload: ExperimentParameterPayload): ExperimentParameter {
  const choices: Array<string> = [];
  if (payload.choices !== undefined && Array.isArray(payload.choices)) {
    payload.choices.forEach((choice: string | number | boolean) => choices.push(scalarText(choice)));
  }
  return {
    name: textField(payload.name),
    type: textField(payload.type, 'string'),
    required: payload.required === true,
    defaultValue: scalarText(payload.default),
    minimum: scalarText(payload.minimum),
    maximum: scalarText(payload.maximum),
    choices: choices
  };
}

function parseExperimentTemplate(payload: ExperimentTemplatePayload): ExperimentTemplate {
  const parameters: Array<ExperimentParameter> = [];
  if (payload.parameters !== undefined && Array.isArray(payload.parameters)) {
    payload.parameters.forEach((item: ExperimentParameterPayload) => parameters.push(parseExperimentParameter(item)));
  }
  return {
    templateId: textField(payload.templateId),
    repoId: textField(payload.repoId),
    title: textField(payload.title, '未命名模板'),
    parameters: parameters,
    supportsResume: payload.supportsResume === true
  };
}

function parseExperimentQueueItem(payload: ExperimentQueueItemPayload): ExperimentQueueItem {
  let parameters: string = '{}';
  if (payload.parameters !== undefined) {
    try {
      parameters = JSON.stringify(payload.parameters);
    } catch (error) {
      parameters = '{}';
    }
  }
  return {
    queueId: textField(payload.queueId),
    requestId: textField(payload.requestId),
    repoId: textField(payload.repoId),
    templateId: textField(payload.templateId),
    parameters: parameters,
    priority: numberValue(payload.priority),
    state: textField(payload.state !== undefined ? payload.state : payload.status, 'UNKNOWN'),
    runId: textField(payload.runId),
    createdAt: textField(payload.createdAt),
    updatedAt: textField(payload.updatedAt)
  };
}

export class MobileV2Client {
  private host: string = '';
  private token: string = '';
  private credentialScope: string = '';
  private chatTicket: ChatSendTicket = new ChatSendTicket();

  public async reloadCredentials(): Promise<boolean> {
    try {
      const saved: SavedCredentials | undefined = await this.readCredentials();
      if (saved === undefined) {
        this.host = '';
        this.token = '';
        this.credentialScope = '';
        return false;
      }
      this.host = this.normalizeHost(saved.host);
      this.token = validateToken(saved.token);
      this.credentialScope = credentialFingerprint(this.host, this.token);
      return true;
    } catch (error) {
      this.host = '';
      this.token = '';
      this.credentialScope = '';
      if (error instanceof MobileV2ClientError) {
        throw error;
      }
      throw new MobileV2ClientError('storage', '安全凭据读取失败，请重新配对');
    }
  }

  public hasCredentials(): boolean {
    return this.host.length > 0 && this.token.length > 0;
  }

  /**
   * Returns only the device-local draft namespace. The bearer never leaves
   * this client and is not exposed to the page component.
   */
  public draftScopeFingerprint(): string {
    return this.credentialScope;
  }

  public clearCredentials(): void {
    this.host = '';
    this.token = '';
    this.credentialScope = '';
  }

  public async capabilities(): Promise<CapabilitiesSnapshot> {
    const payload: CapabilitiesPayload = await this.request('/capabilities', http.RequestMethod.GET) as CapabilitiesPayload;
    const raw: Array<CapabilityPayload> = payload.capabilities !== undefined ? payload.capabilities :
      (payload.items !== undefined ? payload.items : []);
    const capabilities: Array<CapabilityItem> = [];
    raw.forEach((item: CapabilityPayload) => {
      capabilities.push({
        id: textField(item.id !== undefined ? item.id : item.name),
        label: textField(item.label !== undefined ? item.label : item.name, '能力'),
        state: textField(item.state !== undefined ? item.state : item.status, 'UNKNOWN'),
        detail: textField(item.detail),
        source: textField(item.source, 'server')
      });
    });
    return {
      apiVersion: textField(payload.apiVersion !== undefined ? payload.apiVersion : payload.version, '2'),
      updatedAt: textField(payload.updatedAt),
      source: textField(payload.source, 'server'),
      assistant: payload.assistant === true,
      capabilities: capabilities
    };
  }

  public async monitor(): Promise<MonitorSnapshot> {
    const payload: MonitorPayload = await this.request('/monitor', http.RequestMethod.GET) as MonitorPayload;
    const devicePayload: DevicePayload | undefined = payload.host ?? payload.device ?? payload.telemetry;
    if (devicePayload == null) {
      throw invalidResponse();
    }
    const runs: Array<RunTelemetry> = [];
    if (payload.runs !== undefined && Array.isArray(payload.runs)) {
      payload.runs.forEach((run: RunPayload) => runs.push(parseRun(run)));
    } else if (payload.run !== undefined) {
      runs.push(parseRun(payload.run));
    }
    const cache: MonitorCacheSummary = parseMonitorCache(payload.cache);
    if (cache.stale) {
      runs.forEach((run: RunTelemetry) => {
        run.freshness = {
          state: 'stale',
          observedAt: cache.lastSuccessAt,
          reason: cache.lastError.length > 0 ? cache.lastError : 'telemetry_stale'
        };
      });
    }
    const etaRuns: Record<string, EtaPairPayload> | undefined = payload.eta !== undefined ? payload.eta.runs : undefined;
    if (etaRuns !== undefined) {
      runs.forEach((run: RunTelemetry) => {
        const pair: EtaPairPayload | undefined = etaRuns[run.id];
        if (pair !== undefined && run.eta.stage.status === 'unavailable') {
          run.eta = parseEtaPair(pair);
        }
      });
    }
    const alerts: Array<MonitorAlert> = [];
    const queue: Array<MonitoredQueueItem> = [];
    const estimates = payload.eta?.queueStart;
    if (payload.queue != null && Array.isArray(payload.queue.items)) {
      payload.queue.items.forEach((row: MonitorQueueRow) => {
        queue.push({ id: row.queueId, title: textField(row.title, '队列任务'), status: textField(row.status),
          estimate: parseEtaEstimate(estimates != null && typeof estimates !== 'string' ? estimates[row.queueId] : undefined) });
      });
    }
    if (payload.alerts !== undefined && Array.isArray(payload.alerts)) {
      payload.alerts.forEach((alert: AlertPayload) => alerts.push(parseAlert(alert)));
    }
    let etaPayload: EtaPayload | undefined = payload.eta;
    if (etaPayload === undefined && payload.run !== undefined) {
      etaPayload = payload.run.eta;
    }
    return {
      generatedAt: textField(payload.generatedAt !== undefined ? payload.generatedAt : payload.updatedAt),
      updatedAt: textField(payload.updatedAt !== undefined ? payload.updatedAt : payload.generatedAt),
      source: sourceText(payload.source),
      device: parseDevice(devicePayload),
      runs: runs,
      queue: queue,
      eta: parseEta(etaPayload),
      alerts: alerts,
      cache: cache
    };
  }

  public async chatModels(): Promise<Array<string>> {
    const payload: ModelListPayload = await this.request('/models', http.RequestMethod.GET) as ModelListPayload;
    if (payload.advertised !== undefined && payload.advertised.length > 0) {
      return payload.advertised;
    }
    return payload.items.map((item: ModelChoice) => item.model);
  }

  public async chatStatus(conversationId: string = ''): Promise<ChatStatus> {
    const query: string = conversationId.length > 0 ? '?conversationId=' + encodeURIComponent(conversationId) : '';
    const payload: ChatStatusPayload = await this.request('/chat/status' + query, http.RequestMethod.GET) as ChatStatusPayload;
    return {
      keyState: payload.key === undefined ? undefined : (payload.key.verified ? '已验证' :
        (payload.key.configured ? '已保存，尚待验证' : (payload.key.error ? '暂时无法读取' : '未配置'))),
      partialText: messageText(payload.partialText),
      state: textField(payload.state !== undefined ? payload.state : payload.status, 'UNKNOWN'),
      requestId: textField(payload.requestId),
      conversationId: textField(payload.conversationId),
      cursor: textField(payload.cursor),
      model: textField(payload.model),
      detail: textField(payload.detail),
      updatedAt: textField(payload.updatedAt)
    };
  }

  public async conversations(): Promise<Array<ConversationSummary>> {
    const payload: ConversationsPayload = await this.request('/chat/conversations', http.RequestMethod.GET) as ConversationsPayload;
    const raw: Array<ConversationPayload> = payload.items !== undefined ? payload.items :
      (payload.conversations !== undefined ? payload.conversations : []);
    const result: Array<ConversationSummary> = [];
    raw.forEach((item: ConversationPayload) => {
      result.push({
        id: textField(item.id !== undefined ? item.id : item.conversationId),
        title: textField(item.title, '未命名会话'),
        model: textField(item.model),
        target: textField(item.target),
        sessionId: textField(item.sessionId),
        state: textField(item.state !== undefined ? item.state : item.status, 'UNKNOWN'),
        updatedAt: textField(item.updatedAt),
        unreadCount: numberValue(item.unreadCount)
      });
    });
    return result;
  }

  public async messages(conversationId: string, cursor: string = '', afterMessageId: string = ''): Promise<ConversationPage> {
    const id: string = conversationId.trim();
    if (id.length === 0 || id.length > 256) {
      throw new MobileV2ClientError('invalid_request', '请先选择会话');
    }
    const query: string = '?conversationId=' + encodeURIComponent(id) +
      (cursor.length > 0 ? '&cursor=' + encodeURIComponent(cursor) : '') +
      (afterMessageId.length > 0 ? '&afterMessageId=' + encodeURIComponent(afterMessageId) : '');
    const payload: MessagesPayload = await this.request('/chat/messages' + query, http.RequestMethod.GET) as MessagesPayload;
    const raw: Array<MessagePayload> = payload.items !== undefined ? payload.items :
      (payload.messages !== undefined ? payload.messages : []);
    const result: Array<ChatMessage> = [];
    raw.forEach((item: MessagePayload) => {
      result.push({
        id: textField(item.id !== undefined ? item.id : item.messageId),
        conversationId: textField(item.conversationId, id),
        role: textField(item.role, 'assistant'),
        content: messageText(item.content ?? item.text),
        state: textField(item.state !== undefined ? item.state : item.status, 'UNKNOWN'),
        createdAt: textField(item.createdAt),
        source: textField(item.source, 'server'),
        cursor: textField(item.cursor)
      });
      const message: ChatMessage = result[result.length - 1];
      const requestId: string = textField(item.requestId);
      const targetId: string = textField(item.targetId);
      const toolCallId: string = textField(item.toolCallId);
      const parentRequestId: string = textField(item.parentRequestId);
      if (requestId.length > 0) { message.requestId = requestId; }
      if (targetId.length > 0) { message.targetId = targetId; }
      if (toolCallId.length > 0) { message.toolCallId = toolCallId; }
      if (parentRequestId.length > 0) { message.parentRequestId = parentRequestId; }
      if (item.external === true) { message.external = true; }
      if (item.untrusted === true) { message.untrusted = true; }
    });
    const handoffs: Array<ChatHandoffSummary> | undefined = payload.handoffs === undefined
      ? undefined : payload.handoffs.map((item: HandoffPayload) => parseChatHandoff(item));
    return {
      conversationId: textField(payload.conversationId, id),
      afterMessageId: textField(payload.afterMessageId),
      messages: result,
      handoffs: handoffs,
      nextCursor: textField(payload.nextCursor !== undefined ? payload.nextCursor : payload.cursor),
      hasMore: payload.hasMore === true,
      updatedAt: textField(payload.updatedAt),
      source: textField(payload.source, 'server')
    };
  }

  /**
   * Read only the messages after the visible tail.  Keeping this as a
   * separate call site prevents a foreground refresh from accidentally
   * mixing the older-page cursor with the delta cursor.
   */
  public async messagesAfter(conversationId: string, afterMessageId: string = ''): Promise<ConversationPage> {
    return this.messages(conversationId, '', afterMessageId.trim());
  }

  public async saveDeepSeekKey(keyInput: string): Promise<void> {
    const key: string = keyInput.trim();
    if (key.length === 0 || key.length > 8192 || /[\r\n]/.test(key)) {
      throw new MobileV2ClientError('invalid_request', '请输入有效的 DeepSeek Key');
    }
    const payload: AckPayload = await this.request('/chat/key', http.RequestMethod.POST, {
      provider: 'deepseek',
      key: key
    }) as AckPayload;
    if (payload.accepted !== true) {
      throw invalidResponse();
    }
  }

  public async sendChat(
    contentInput: string,
    conversationId: string,
    model: string
  ): Promise<ChatSendResult> {
    const content: string = contentInput.trim();
    if (content.length === 0 || content.length > 16000) {
      throw new MobileV2ClientError('invalid_request', '消息不能为空，且不能超过 16000 个字符');
    }
    const ticketScope: string = JSON.stringify([this.host, this.token, 'chat']);
    let requestId: string = '';
    try {
      requestId = await this.chatTicket.reserve(
        ticketScope,
        conversationId,
        model,
        content
      );
    } catch (error) {
      if (error instanceof ChatSendTicketError) {
        throw new MobileV2ClientError('storage',
          '发送前安全票据失败（ticket.' + error.stage + '.' + error.code + '）');
      }
      throw new MobileV2ClientError('storage', '发送前安全票据失败（ticket.unknown）');
    }
    const payload: ChatSendResponsePayload = await this.request('/chat/send', http.RequestMethod.POST, {
      conversationId: conversationId.trim().length > 0 ? conversationId.trim() : undefined,
      content: content,
      model: model.trim().length > 0 ? model.trim() : undefined,
      requestId: requestId
    }) as ChatSendResponsePayload;
    const responseRequestId: string = textField(payload.requestId);
    if (responseRequestId !== requestId) {
      throw invalidResponse();
    }
    let ticketCleanupPending: boolean = false;
    try {
      await this.chatTicket.completeChat(ticketScope, conversationId, model, content, requestId);
    } catch (error) {
      ticketCleanupPending = true;
    }
    return {
      requestId: responseRequestId,
      ticketCleanupPending: ticketCleanupPending,
      conversationId: textField(payload.conversationId, conversationId),
      messageId: textField(payload.messageId),
      state: textField(payload.state, 'UNKNOWN'),
      cursor: textField(payload.cursor),
      source: textField(payload.source, 'server')
    };
  }

  public async stopChat(requestIdInput: string): Promise<void> {
    const requestId: string = requestIdInput.trim();
    if (requestId.length === 0 || requestId.length > 256) {
      throw new MobileV2ClientError('invalid_request', '没有可停止的请求');
    }
    const payload: AckPayload = await this.request('/chat/stop', http.RequestMethod.POST, {
      requestId: requestId
    }) as AckPayload;
    if (payload.accepted !== true) {
      throw invalidResponse();
    }
  }

  public async inbox(): Promise<InboxSnapshot> {
    const payload: InboxPayload = await this.request('/inbox', http.RequestMethod.GET) as InboxPayload;
    const items: Array<InboxItem> = [];
    const rawItems: Array<InboxItemPayload> = payload.items !== undefined ? payload.items : [];
    rawItems.forEach((item: InboxItemPayload) => items.push(parseInboxItem(item)));
    const subscriptions: Array<InboxSubscription> = [];
    const rawSubscriptions: Array<InboxSubscriptionPayload> = payload.subscriptions !== undefined ? payload.subscriptions : [];
    rawSubscriptions.forEach((item: InboxSubscriptionPayload) => subscriptions.push(parseInboxSubscription(item)));
    return {
      items: items,
      subscriptions: subscriptions,
      pausedUntil: textField(payload.pausedUntil),
      updatedAt: textField(payload.updatedAt),
      source: textField(payload.source, 'server')
    };
  }

  public async resolveInboxDeepLink(opaqueInput: string): Promise<InboxDeepLinkResolution> {
    const opaque: string = opaqueInput.trim().toLowerCase();
    if (!/^[a-f0-9]{64}$/.test(opaque)) {
      throw new MobileV2ClientError('invalid_request', '收件箱链接无效');
    }
    const payload: InboxDeepLinkPayload = await this.request(
      '/inbox/deep-link?opaque=' + encodeURIComponent(opaque), http.RequestMethod.GET
    ) as InboxDeepLinkPayload;
    if (textField(payload.state) === 'fallback') {
      return { fallback: true, item: undefined };
    }
    if (textField(payload.state) !== 'resolved' || textField(payload.target) !== 'inbox' || payload.item === undefined) {
      throw invalidResponse();
    }
    const item: InboxItem = parseInboxItem(payload.item);
    if (item.runId.length === 0 || item.kind.length === 0) {
      throw invalidResponse();
    }
    return { fallback: false, item: item };
  }

  public async pauseInbox(hours: number): Promise<string> {
    const until: string | null = hours > 0 ? new Date(Date.now() + hours * 3600000).toISOString() : null;
    const payload: InboxPayload = await this.request('/inbox/pause', http.RequestMethod.POST, { until: until } as InboxPause) as InboxPayload;
    return textField(payload.pausedUntil);
  }

  public async watchInbox(
    runIdInput: string,
    minutesBefore: number = 30,
    deadlineInput: string = '',
    enabled: boolean = true,
    diagnoseSlowdown: boolean | undefined = undefined,
    codexTargetIdInput: string = '',
    claudeTargetIdInput: string = ''
  ): Promise<void> {
    const runId: string = runIdInput.trim();
    const deadline: string = deadlineInput.trim();
    const codexTargetId: string = codexTargetIdInput.trim();
    const claudeTargetId: string = claudeTargetIdInput.trim();
    if (!/^[A-Za-z0-9._:-]{1,128}$/.test(runId)) {
      throw new MobileV2ClientError('invalid_request', 'run ID 只能包含字母、数字、点、下划线、冒号或短横线');
    }
    if (!Number.isInteger(minutesBefore) || minutesBefore < 0 || minutesBefore > 10080) {
      throw new MobileV2ClientError('invalid_request', '提醒提前分钟数必须在 0 到 10080 之间');
    }
    if (deadline.length > 0 && !/[zZ]|[+-][0-9]{2}:[0-9]{2}$/.test(deadline)) {
      throw new MobileV2ClientError('invalid_request', '截止时间必须带时区');
    }
    if (codexTargetId.length > 128 || claudeTargetId.length > 128) {
      throw new MobileV2ClientError('invalid_request', '诊断会话 ID 无效');
    }
    const payload: AckPayload = await this.request('/inbox/watch', http.RequestMethod.POST, {
      runId: runId,
      minutesBefore: minutesBefore,
      deadline: deadline.length > 0 ? deadline : undefined,
      enabled: enabled,
      diagnoseSlowdown: diagnoseSlowdown,
      codexTargetId: codexTargetId.length > 0 ? codexTargetId : undefined,
      claudeTargetId: claudeTargetId.length > 0 ? claudeTargetId : undefined
    }) as AckPayload;
    if (textField(payload.runId) !== runId || payload.subscribed !== enabled) {
      throw invalidResponse();
    }
  }

  public async markInboxRead(runIdInput: string, kindInput: string): Promise<void> {
    const runId: string = runIdInput.trim();
    const kind: string = kindInput.trim();
    if (runId.length === 0 || kind.length === 0 || runId.length > 128 || kind.length > 80) {
      throw new MobileV2ClientError('invalid_request', '提醒标识无效');
    }
    const payload: AckPayload = await this.request('/inbox/read', http.RequestMethod.POST, {
      runId: runId,
      kind: kind
    }) as AckPayload;
    if (payload.read !== true) {
      throw invalidResponse();
    }
  }

  public async pushStatus(): Promise<PushStatus> {
    const payload: PushStatusPayload = await this.request('/push/status', http.RequestMethod.GET) as PushStatusPayload;
    if (typeof payload.configured !== 'boolean' || typeof payload.registered !== 'boolean') {
      throw invalidResponse();
    }
    return {
      enabled: payload.enabled === true,
      configured: payload.configured,
      registered: payload.registered,
      cloudAccepted: payload.cloudAccepted === true,
      deviceDelivered: payload.deviceDelivered === true,
      source: textField(payload.source, 'server')
    };
  }

  public async registerPushToken(tokenInput: string): Promise<PushStatus> {
    const token: string = tokenInput.trim();
    if (token.length === 0 || token.length > 4096 || /[\r\n]/.test(token)) {
      throw new MobileV2ClientError('invalid_request', 'Push token 无效');
    }
    const payload: PushStatusPayload = await this.request('/push/register', http.RequestMethod.POST, {
      token: token
    }) as PushStatusPayload;
    if (typeof payload.configured !== 'boolean' || payload.registered !== true) {
      throw invalidResponse();
    }
    return {
      enabled: payload.enabled === true,
      configured: payload.configured,
      registered: true,
      cloudAccepted: payload.cloudAccepted === true,
      deviceDelivered: payload.deviceDelivered === true,
      source: textField(payload.source, 'server')
    };
  }

  public async unregisterPush(): Promise<PushStatus> {
    const payload: PushStatusPayload = await this.request('/push/unregister', http.RequestMethod.POST) as PushStatusPayload;
    if (typeof payload.configured !== 'boolean' || payload.registered !== false) {
      throw invalidResponse();
    }
    return {
      enabled: payload.enabled === true,
      configured: payload.configured,
      registered: false,
      cloudAccepted: payload.cloudAccepted === true,
      deviceDelivered: payload.deviceDelivered === true,
      source: textField(payload.source, 'server')
    };
  }

  public async experiments(repoIdInput: string = ''): Promise<ExperimentSnapshot> {
    const repoId: string = repoIdInput.trim();
    const query: string = repoId.length > 0 ? '?repoId=' + encodeURIComponent(repoId) : '';
    const templatesPayload: ExperimentTemplatesPayload = await this.request('/experiments/templates' + query,
      http.RequestMethod.GET) as ExperimentTemplatesPayload;
    const queuePayload: ExperimentQueuePayload = await this.request('/experiments/queue' + query,
      http.RequestMethod.GET) as ExperimentQueuePayload;
    const templates: Array<ExperimentTemplate> = [];
    const rawTemplates: Array<ExperimentTemplatePayload> = templatesPayload.templates !== undefined ? templatesPayload.templates : [];
    rawTemplates.forEach((item: ExperimentTemplatePayload) => templates.push(parseExperimentTemplate(item)));
    const queue: Array<ExperimentQueueItem> = [];
    const rawQueue: Array<ExperimentQueueItemPayload> = queuePayload.items !== undefined ? queuePayload.items : [];
    rawQueue.forEach((item: ExperimentQueueItemPayload) => queue.push(parseExperimentQueueItem(item)));
    return {
      templates: templates,
      queue: queue,
      updatedAt: '',
      source: 'server'
    };
  }

  /** Reconcile one action from the host's durable operation ledger. */
  public async experimentOperation(requestIdInput: string): Promise<ExperimentActionResult> {
    const requestId: string = requestIdInput.trim();
    if (requestId.length < 8 || requestId.length > 96 || /[\r\n]/.test(requestId)) {
      throw new MobileV2ClientError('invalid_request', '实验请求 ID 无效');
    }
    const payload: ExperimentActionPayload = await this.request(
      '/experiments/operations?requestId=' + encodeURIComponent(requestId), http.RequestMethod.GET
    ) as ExperimentActionPayload;
    let state: string = textField(payload.state);
    if (state.length === 0 || state === 'UNKNOWN') {
      state = textField(payload.status, 'UNKNOWN');
    }
    const result: ExperimentActionResult = {
      requestId: textField(payload.requestId),
      operation: textField(payload.operation, 'unknown'),
      state: state,
      queueId: textField(payload.queueId),
      runId: textField(payload.runId),
      source: textField(payload.observed, 'server')
    };
    if (result.requestId !== requestId || result.operation === 'unknown' || result.state.length === 0) {
      throw invalidResponse();
    }
    if (textField(payload.status) === 'DONE') {
      await this.chatTicket.complete(requestId);
    }
    return result;
  }

  public async enqueueExperiment(
    templateIdInput: string,
    parametersInput: string,
    priority: number = 0,
    fallback: boolean = false
  ): Promise<ExperimentActionResult> {
    const templateId: string = templateIdInput.trim();
    const rawParameters: string = parametersInput.trim();
    if (templateId.length === 0 || templateId.length > 128) {
      throw new MobileV2ClientError('invalid_request', '请先选择服务端模板');
    }
    if (!Number.isInteger(priority) || priority < -100 || priority > 100) {
      throw new MobileV2ClientError('invalid_request', '优先级必须是 -100 到 100 的整数');
    }
    if (rawParameters.length === 0) {
      throw new MobileV2ClientError('invalid_request', '模板参数必须是 JSON 对象');
    }
    let parameters: Object;
    try {
      if (!rawParameters.startsWith('{') || !rawParameters.endsWith('}')) {
        throw new Error('not_object');
      }
      parameters = JSON.parse(rawParameters) as Object;
    } catch (error) {
      throw new MobileV2ClientError('invalid_request', '模板参数不是有效 JSON 对象');
    }
    const requestId: string = await this.reserveAction('enqueue', templateId, JSON.stringify([rawParameters, String(priority), String(fallback)]));
    const payload: ExperimentActionPayload = await this.request('/experiments/enqueue', http.RequestMethod.POST, {
      requestId: requestId,
      templateId: templateId,
      parameters: parameters,
      priority: priority,
      fallback: fallback
    }) as ExperimentActionPayload;
    const result: ExperimentActionResult = {
      requestId: textField(payload.requestId),
      operation: textField(payload.operation, 'enqueue'),
      state: textField(payload.state, 'UNKNOWN'),
      queueId: textField(payload.queueId),
      runId: textField(payload.runId),
      source: textField(payload.source, 'server')
    };
    if (result.requestId !== requestId || result.queueId.length === 0 || result.state === 'UNKNOWN') {
      throw invalidResponse();
    }
    await this.chatTicket.complete(requestId);
    return result;
  }

  public async cancelExperiment(queueIdInput: string, fallback: boolean = false): Promise<ExperimentActionResult> {
    const queueId: string = queueIdInput.trim();
    if (queueId.length === 0 || queueId.length > 128) {
      throw new MobileV2ClientError('invalid_request', '请先选择等待中的队列项');
    }
    const requestId: string = await this.reserveAction('cancel', queueId, String(fallback));
    const payload: ExperimentActionPayload = await this.request('/experiments/cancel', http.RequestMethod.POST, {
      requestId: requestId,
      queueId: queueId,
      fallback: fallback
    }) as ExperimentActionPayload;
    const result: ExperimentActionResult = {
      requestId: textField(payload.requestId),
      operation: textField(payload.operation, 'cancel'),
      state: textField(payload.state, 'UNKNOWN'),
      queueId: textField(payload.queueId, queueId),
      runId: textField(payload.runId),
      source: textField(payload.source, 'server')
    };
    if (result.requestId !== requestId || result.state === 'UNKNOWN') {
      throw invalidResponse();
    }
    await this.chatTicket.complete(requestId);
    return result;
  }

  public async requestJob(queueIdInput: string, targetIdInput: string = '', allowFallback: boolean = false): Promise<JobActionResult> {
    const queueId: string = queueIdInput.trim();
    const targetId: string = targetIdInput.trim();
    if (queueId.length === 0 || queueId.length > 128) {
      throw new MobileV2ClientError('invalid_request', '请先选择等待中的队列项');
    }
    if (targetId.length > 128) {
      throw new MobileV2ClientError('invalid_request', '目标 ID 无效');
    }
    const requestId: string = await this.reserveAction('start', queueId, JSON.stringify([targetId, String(allowFallback)]));
    const payload: JobActionPayload = await this.request('/jobs/request', http.RequestMethod.POST, {
      requestId: requestId,
      queueId: queueId,
      targetId: targetId.length > 0 ? targetId : undefined,
      allowFallback: allowFallback
    }) as JobActionPayload;
    const result: JobActionResult = {
      requestId: textField(payload.requestId),
      queueId: textField(payload.queueId, queueId),
      runId: textField(payload.runId),
      route: textField(payload.route, 'unknown'),
      state: textField(payload.state, 'UNKNOWN'),
      source: textField(payload.source, 'server')
    };
    // The host returns the stable launch ID shared by all requests for this queue entry.
    if (result.requestId.length === 0 || result.queueId !== queueId || result.state === 'UNKNOWN') {
      throw invalidResponse();
    }
    await this.chatTicket.complete(requestId);
    return result;
  }

  public async diagnoseJob(
    runIdInput: string,
    targetIdInput: string = '',
    planFirst: boolean = false,
    claudeTargetIdInput: string = ''
  ): Promise<JobActionResult> {
    const runId: string = runIdInput.trim();
    const targetId: string = targetIdInput.trim();
    const claudeTargetId: string = claudeTargetIdInput.trim();
    if (runId.length === 0 || runId.length > 128) {
      throw new MobileV2ClientError('invalid_request', 'Run ID 无效');
    }
    if (targetId.length > 128 || claudeTargetId.length > 128) {
      throw new MobileV2ClientError('invalid_request', '目标 ID 无效');
    }
    const requestId: string = await this.reserveAction('diagnose', runId, JSON.stringify([targetId, String(planFirst), claudeTargetId]));
    const payload: JobActionPayload = await this.request('/jobs/diagnose', http.RequestMethod.POST, {
      requestId: requestId,
      runId: runId,
      targetId: targetId.length > 0 ? targetId : undefined,
      planFirst: planFirst,
      claudeTargetId: claudeTargetId.length > 0 ? claudeTargetId : undefined
    }) as JobActionPayload;
    const result: JobActionResult = {
      requestId: textField(payload.requestId),
      queueId: textField(payload.queueId),
      runId: textField(payload.runId, runId),
      route: textField(payload.route, 'unknown'),
      state: textField(payload.state, 'UNKNOWN'),
      source: textField(payload.source, 'server')
    };
    if (result.requestId !== requestId || result.runId.length === 0 || result.state === 'UNKNOWN') {
      throw invalidResponse();
    }
    await this.chatTicket.complete(requestId);
    return result;
  }

  public async targets(): Promise<Array<TargetSummary>> {
    const payload: TargetsPayload = await this.request('/targets', http.RequestMethod.GET) as TargetsPayload;
    const raw: Array<TargetPayload> = payload.items !== undefined ? payload.items :
      (payload.targets !== undefined ? payload.targets : []);
    const result: Array<TargetSummary> = [];
    raw.forEach((item: TargetPayload) => result.push(parseTarget(item)));
    return result;
  }

  public async deliveries(requestId: string = ''): Promise<Array<DeliverySummary>> {
    const path: string = requestId.length > 0 ? '/deliveries?requestId=' + encodeURIComponent(requestId) : '/deliveries';
    const payload: DeliveriesPayload = await this.request(path, http.RequestMethod.GET) as DeliveriesPayload;
    const raw: Array<DeliveryPayload> = payload.items !== undefined ? payload.items :
      (payload.deliveries !== undefined ? payload.deliveries : []);
    const result: Array<DeliverySummary> = [];
    raw.forEach((item: DeliveryPayload) => result.push(parseDelivery(item)));
    return result;
  }

  public async registerTarget(kindInput: string, threadIdInput: string, aliasInput: string): Promise<string> {
    const kind: string = kindInput.trim().toLowerCase();
    const threadId: string = threadIdInput.trim();
    const alias: string = aliasInput.trim();
    if ((kind !== 'codex' && kind !== 'claude' && kind !== 'gemini' && kind !== 'muse') || threadId.length === 0 ||
      threadId.length > 160 || alias.length === 0 || alias.length > 80) {
      throw new MobileV2ClientError('invalid_request', '目标类型、稳定线程 ID 和别名不能为空');
    }
    const payload: TargetGrantPayload = await this.request('/targets/register', http.RequestMethod.POST, {
      kind: kind,
      threadId: threadId,
      alias: alias
    }) as TargetGrantPayload;
    const targetId: string = textField(payload.targetId);
    if (targetId.length === 0) {
      throw invalidResponse();
    }
    return targetId;
  }

  public async grantTarget(targetIdInput: string, allowAuto: boolean = false): Promise<TargetGrant> {
    const targetId: string = targetIdInput.trim();
    if (targetId.length === 0 || targetId.length > 256) {
      throw new MobileV2ClientError('invalid_request', '请先选择目标');
    }
    const payload: TargetGrantPayload = await this.request('/targets/grant', http.RequestMethod.POST, {
      targetId: targetId,
      allowAuto: allowAuto
    }) as TargetGrantPayload;
    const peerToken: string = validateToken(textField(payload.peerToken !== undefined ? payload.peerToken : payload.token));
    if (peerToken.length === 0) {
      throw invalidResponse();
    }
    return { targetId: textField(payload.targetId, targetId), peerToken: peerToken };
  }

  public async revokeTarget(targetIdInput: string): Promise<void> {
    const targetId: string = targetIdInput.trim();
    if (targetId.length === 0 || targetId.length > 256) {
      throw new MobileV2ClientError('invalid_request', '请先选择目标');
    }
    const payload: TargetGrantPayload = await this.request('/targets/revoke', http.RequestMethod.POST, {
      targetId: targetId
    }) as TargetGrantPayload;
    if (textField(payload.targetId) !== targetId || payload.revoked !== true) {
      throw invalidResponse();
    }
  }

  public async sendDelivery(targetIdInput: string, textInput: string): Promise<DeliverySummary> {
    const targetId: string = targetIdInput.trim();
    const text: string = textInput.trim();
    if (targetId.length === 0 || targetId.length > 256 || text.length === 0 || text.length > 16000) {
      throw new MobileV2ClientError('invalid_request', '目标和投递内容不能为空，且内容不能超过 16000 个字符');
    }
    const requestId: string = await this.reserveAction('delivery', targetId, text);
    const payload: DeliveryPayload = await this.request('/deliveries/send', http.RequestMethod.POST, {
      targetId: targetId,
      text: text,
      requestId: requestId
    }) as DeliveryPayload;
    const result: DeliverySummary = parseDelivery({
      deliveryId: payload.deliveryId,
      id: payload.id,
      targetId: payload.targetId !== undefined ? payload.targetId : targetId,
      state: payload.state,
      status: payload.status,
      text: payload.text !== undefined ? payload.text : text,
      textPreview: payload.textPreview,
      reply: payload.reply,
      requestId: payload.requestId,
      createdAt: payload.createdAt,
      updatedAt: payload.updatedAt,
      source: payload.source,
      sourceTargetId: payload.sourceTargetId,
      parentRequestId: payload.parentRequestId
    });
    if (result.requestId !== requestId || result.state === 'UNKNOWN') {
      throw invalidResponse();
    }
    await this.chatTicket.complete(requestId);
    return result;
  }

  public async decideDelivery(requestIdInput: string, approve: boolean): Promise<string> {
    const requestId: string = requestIdInput.trim();
    if (requestId.length === 0 || requestId.length > 96) {
      throw new MobileV2ClientError('invalid_request', '投递请求 ID 无效');
    }
    const path: string = approve ? '/deliveries/approve' : '/deliveries/cancel';
    const payload: DeliveryPayload = await this.request(path, http.RequestMethod.POST, {
      requestId: requestId
    } as ChatStopPayload) as DeliveryPayload;
    const returnedRequestId: string = textField(payload.requestId);
    const state: string = textField(payload.state !== undefined ? payload.state : payload.status);
    if (returnedRequestId !== requestId || state.length === 0) {
      throw invalidResponse();
    }
    return state;
  }

  /** Stop a verified, active experiment run.  The host performs the PID and
   * process-start-time check; the client only accepts a matching receipt. */
  public async stopExperiment(queueIdInput: string, fallback: boolean = false): Promise<ExperimentActionResult> {
    const queueId: string = this.experimentQueueId(queueIdInput);
    const requestId: string = await this.reserveAction('stop', queueId, String(fallback));
    const body: ExperimentActionRequestPayload = {
      requestId: requestId,
      queueId: queueId,
      checkpoint: undefined,
      priority: undefined,
      fallback: fallback
    };
    return this.submitExperimentAction('/experiments/stop', 'stop', body, queueId, true);
  }

  /** Retry the original queue item.  An omitted priority preserves the
   * server-side priority recorded for the source item. */
  public async retryExperiment(
    queueIdInput: string,
    priorityInput: number | undefined = undefined,
    fallback: boolean = false
  ): Promise<ExperimentActionResult> {
    const queueId: string = this.experimentQueueId(queueIdInput);
    const priority: number | undefined = this.experimentPriority(priorityInput);
    const requestId: string = await this.reserveAction(
      'retry', queueId, JSON.stringify([priority === undefined ? '' : String(priority), String(fallback)])
    );
    const body: ExperimentActionRequestPayload = {
      requestId: requestId,
      queueId: queueId,
      checkpoint: undefined,
      priority: priority,
      fallback: fallback
    };
    return this.submitExperimentAction('/experiments/retry', 'retry', body, queueId, false);
  }

  /** Resume a terminal/failed source queue item from an explicit checkpoint. */
  public async resumeExperiment(
    queueIdInput: string,
    checkpointInput: string,
    priorityInput: number | undefined = undefined,
    fallback: boolean = false
  ): Promise<ExperimentActionResult> {
    const queueId: string = this.experimentQueueId(queueIdInput);
    const checkpoint: string = checkpointInput.trim();
    if (checkpoint.length === 0 || checkpoint.length > 128 || !/^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/.test(checkpoint)) {
      throw new MobileV2ClientError('invalid_request', 'checkpoint 标识无效');
    }
    const priority: number | undefined = this.experimentPriority(priorityInput);
    const requestId: string = await this.reserveAction(
      'resume', queueId, JSON.stringify([checkpoint, priority === undefined ? '' : String(priority), String(fallback)])
    );
    const body: ExperimentActionRequestPayload = {
      requestId: requestId,
      queueId: queueId,
      checkpoint: checkpoint,
      priority: priority,
      fallback: fallback
    };
    return this.submitExperimentAction('/experiments/resume', 'resume', body, queueId, false);
  }

  /** Change priority of a waiting queue item; no launch is implied. */
  public async setExperimentPriority(
    queueIdInput: string,
    priorityInput: number,
    fallback: boolean = false
  ): Promise<ExperimentActionResult> {
    const queueId: string = this.experimentQueueId(queueIdInput);
    const priority: number | undefined = this.experimentPriority(priorityInput);
    if (priority === undefined) {
      throw new MobileV2ClientError('invalid_request', '优先级必须是 -100 到 100 的整数');
    }
    const requestId: string = await this.reserveAction('priority', queueId, JSON.stringify([String(priority), String(fallback)]));
    const body: ExperimentActionRequestPayload = {
      requestId: requestId,
      queueId: queueId,
      checkpoint: undefined,
      priority: priority,
      fallback: fallback
    };
    return this.submitExperimentAction('/experiments/priority', 'priority', body, queueId, true);
  }

  private experimentQueueId(input: string): string {
    const queueId: string = input.trim();
    if (queueId.length === 0 || queueId.length > 128) {
      throw new MobileV2ClientError('invalid_request', '请先选择有效的队列项');
    }
    return queueId;
  }

  private experimentPriority(input: number | undefined): number | undefined {
    if (input === undefined) {
      return undefined;
    }
    if (!Number.isInteger(input) || input < -100 || input > 100) {
      throw new MobileV2ClientError('invalid_request', '优先级必须是 -100 到 100 的整数');
    }
    return input;
  }

  private async submitExperimentAction(
    path: string,
    operation: string,
    body: ExperimentActionRequestPayload,
    sourceQueueId: string,
    requireSameQueue: boolean
  ): Promise<ExperimentActionResult> {
    const payload: ExperimentActionPayload = await this.request(path, http.RequestMethod.POST, body) as ExperimentActionPayload;
    const result: ExperimentActionResult = {
      requestId: textField(payload.requestId),
      operation: textField(payload.operation, operation),
      state: textField(payload.state, 'UNKNOWN'),
      queueId: textField(payload.queueId),
      runId: textField(payload.runId),
      source: textField(payload.source, 'server')
    };
    if (result.requestId !== body.requestId || result.queueId.length === 0 ||
      (requireSameQueue && result.queueId !== sourceQueueId) || result.state === 'UNKNOWN' || result.state.length === 0) {
      throw invalidResponse();
    }
    await this.chatTicket.complete(body.requestId);
    return result;
  }

  private async reserveAction(action: string, target: string, body: string): Promise<string> {
    return this.chatTicket.reserve(JSON.stringify([this.host, this.token, action]), target, '', body);
  }

  private normalizeHost(input: string): string {
    let normalized: string = input.trim();
    if (normalized.toLowerCase().startsWith('http://')) {
      throw new MobileV2ClientError('invalid_request', '仅支持严格校验证书的 HTTPS 地址');
    }
    if (!normalized.toLowerCase().startsWith('https://')) {
      normalized = 'https://' + normalized;
    }
    normalized = normalized.replace(/\/+$/, '');
    if (!HOST_PATTERN.test(normalized) || normalized.includes('?') || normalized.includes('#') || normalized.includes('@')) {
      throw new MobileV2ClientError('invalid_request', '连接地址必须是 HTTPS 主机地址');
    }
    const portMatch: RegExpMatchArray | null = normalized.match(/:([0-9]+)$/);
    if (portMatch !== null && (Number(portMatch[1]) < 1 || Number(portMatch[1]) > 65535)) {
      throw new MobileV2ClientError('invalid_request', '端口号无效');
    }
    return normalized;
  }

  private async request(path: string, method: http.RequestMethod, body?: V2Body): Promise<V2Payload> {
    if (!this.hasCredentials()) {
      throw new MobileV2ClientError('unauthorized', '尚未建立安全配对');
    }
    if (!path.startsWith('/') || path.includes('#')) {
      throw new MobileV2ClientError('invalid_request', '接口路径无效');
    }
    const request: http.HttpRequest = http.createHttp();
    try {
      const options: http.HttpRequestOptions = {
        method: method,
        header: {
          'Content-Type': 'application/json',
          Accept: 'application/json',
          'Cache-Control': 'no-store',
          Authorization: 'Bearer ' + this.token
        },
        expectDataType: http.HttpDataType.STRING,
        usingCache: false,
        connectTimeout: 10000,
        readTimeout: 30000,
        maxLimit: 2 * 1024 * 1024,
        remoteValidation: 'system',
        maxRedirects: 0
      };
      if (body !== undefined) {
        options.extraData = JSON.stringify(body);
      }
      const response: http.HttpResponse = await request.request(this.host + V2_PREFIX + path, options);
      const status: number = response.responseCode as number;
      if (status >= 300 && status < 400) {
        throw new MobileV2ClientError('redirect', '服务器要求重定向，已拒绝本次连接', status);
      }
      if (status < 200 || status >= 300) {
        const bodyText: string = typeof response.result === 'string' ? response.result : '';
        throw parseHttpError(status, bodyText);
      }
      if (typeof response.result !== 'string') {
        throw invalidResponse();
      }
      try {
        return JSON.parse(response.result) as V2Payload;
      } catch (error) {
        throw invalidResponse();
      }
    } catch (error) {
      if (error instanceof MobileV2ClientError) {
        throw error;
      }
      const code: number = errorCode(error as BusinessError);
      if (code === 2300047) {
        throw new MobileV2ClientError('redirect', '服务器要求重定向，已拒绝本次连接', code);
      }
      throw new MobileV2ClientError('network', '无法连接服务，请检查网络和证书');
    } finally {
      request.destroy();
    }
  }

  private async readCredentials(): Promise<SavedCredentials | undefined> {
    const query: asset.AssetMap = assetQuery();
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
      return parseCredentials(secret);
    } catch (error) {
      if (errorCode(error as BusinessError) === asset.ErrorCode.NOT_FOUND) {
        return undefined;
      }
      throw new MobileV2ClientError('storage', '安全凭据读取失败');
    }
  }
}
