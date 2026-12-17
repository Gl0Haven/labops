/**
 * Mobile v2 wire models.  The server is the source of truth; the UI never
 * synthesizes a successful state when a field is absent or an endpoint is
 * unavailable.
 */

import { RunForecasts } from './RunTiming';

export interface CapabilityItem {
  id: string;
  label: string;
  state: string;
  detail: string;
  source: string;
}

export interface CapabilitiesSnapshot {
  apiVersion: string;
  updatedAt: string;
  source: string;
  assistant: boolean;
  capabilities: Array<CapabilityItem>;
}

export interface EtaEstimate {
  status: string;
  etaSeconds: number;
  rangeLowSeconds: number;
  rangeHighSeconds: number;
  confidence: number;
  sampleCount: number;
  coverage: number;
  reason: string;
  basis: string;
}

export interface EtaSummary {
  phaseEndAt: string;
  experimentEndAt: string;
  queueStartAt: string;
  lowerBoundAt: string;
  upperBoundAt: string;
  confidence: string;
  sampleCount: number;
  coverage: number;
  reason: string;
  stage: EtaEstimate;
  experiment: EtaEstimate;
  queue: EtaEstimate;
}

export interface MetricPoint {
  timestamp: string;
  value: number;
  label: string;
}

export interface RunMetricSeries {
  id: string;
  label: string;
  unit: string;
  points: Array<MetricPoint>;
}

export interface RunProgressSummary {
  step: number;
  totalSteps: number;
  epoch: number;
  totalEpochs: number;
  phaseCompleted: number;
  phaseTotal: number;
  observedAt: string;
}

export interface RunEtaSummary {
  scope?: string;
  status: string;
  remainingSeconds: number;
  estimatedFinishAt: string;
  reason: string;
}

export interface RunFreshnessSummary {
  state: string;
  observedAt: string;
  reason: string;
}

export interface GpuTelemetry {
  uuid: string;
  utilizationPct: number;
  memoryUsedMiB: number;
  memoryTotalMiB: number;
  temperatureC: number;
  powerW: number;
}

export interface DeviceTelemetry {
  name: string;
  state: string;
  updatedAt: string;
  cpuPct: number;
  memoryPct: number;
  diskPct: number;
  networkInBps: number;
  networkOutBps: number;
  gpus: Array<GpuTelemetry>;
}

export interface RunTelemetry {
  id: string;
  title: string;
  project: string;
  experimentName: string;
  summary: string;
  updatedAt: string;
  source: string;
  privateFallback: boolean;
  state: string;
  phase: string;
  step: number;
  totalSteps: number;
  epoch: number;
  totalEpochs: number;
  throughput: number;
  throughputUnit: string;
  loss: number;
  quality: number;
  qualityDetail: string;
  series: Array<RunMetricSeries>;
  progressSummary?: RunProgressSummary;
  etaSummary?: RunEtaSummary;
  etaScopes?: RunForecasts;
  freshness?: RunFreshnessSummary;
  eta: EtaSummary;
}

export interface MonitorAlert {
  id: string;
  title: string;
  state: string;
  detail: string;
  createdAt: string;
  source: string;
}

export interface MonitorCacheSummary {
  stale: boolean;
  lastSuccessAt: string;
  lastError: string;
}

export interface MonitorSnapshot {
  generatedAt: string;
  updatedAt: string;
  source: string;
  device: DeviceTelemetry;
  runs: Array<RunTelemetry>;
  queue: Array<MonitoredQueueItem>;
  eta: EtaSummary;
  alerts: Array<MonitorAlert>;
  cache: MonitorCacheSummary;
}

export interface MonitoredQueueItem {
  id: string;
  title: string;
  status: string;
  estimate: EtaEstimate;
}

export interface ChatStatus {
  keyState?: string;
  partialText: string;
  state: string;
  requestId: string;
  conversationId: string;
  cursor: string;
  model: string;
  detail: string;
  updatedAt: string;
}

export interface ConversationSummary {
  id: string;
  title: string;
  model: string;
  target: string;
  sessionId: string;
  state: string;
  updatedAt: string;
  unreadCount: number;
}

export interface ChatMessage {
  id: string;
  conversationId: string;
  role: string;
  content: string;
  state: string;
  createdAt: string;
  source: string;
  cursor: string;
  // Optional provenance fields are absent on older gateways.  They let the
  // foreground chat distinguish a materialized desktop reply from DeepSeek's
  // own answer without changing the legacy message shape.
  requestId?: string;
  targetId?: string;
  toolCallId?: string;
  parentRequestId?: string;
  external?: boolean;
  untrusted?: boolean;
}

export interface ChatHandoffSummary {
  requestId: string;
  parentRequestId: string;
  state: string;
  targetKind?: string;
  targetLabel?: string;
  replyMessageId?: string;
}

export interface ConversationPage {
  conversationId: string;
  afterMessageId?: string;
  messages: Array<ChatMessage>;
  // Optional for compatibility with gateways predating the handoff page
  // contract.  When present it is a read-only status snapshot.
  handoffs?: Array<ChatHandoffSummary>;
  nextCursor: string;
  hasMore: boolean;
  updatedAt: string;
  source: string;
}

export interface ChatSendResult {
  requestId: string;
  ticketCleanupPending?: boolean;
  conversationId: string;
  messageId: string;
  state: string;
  cursor: string;
  source: string;
}

export interface TargetSummary {
  targetId: string;
  kind: string;
  threadId: string;
  alias: string;
  state: string;
  updatedAt: string;
  granted: boolean;
  allowAuto: boolean;
}

export interface TargetGrant {
  targetId: string;
  peerToken: string;
}

export interface DeliverySummary {
  deliveryId: string;
  targetId: string;
  state: string;
  text: string;
  reply: string;
  requestId: string;
  createdAt: string;
  updatedAt: string;
  source: string;
  sourceTargetId: string;
  parentRequestId: string;
}

export interface InboxItem {
  runId: string;
  kind: string;
  title: string;
  createdAt: string;
  readAt: string;
}

export interface InboxSubscription {
  runId: string;
  minutesBefore: number;
  deadline: string;
  enabled: boolean;
  diagnoseSlowdown: boolean;
  codexTargetId: string;
  claudeTargetId: string;
}

export interface InboxSnapshot {
  pausedUntil: string;
  items: Array<InboxItem>;
  subscriptions: Array<InboxSubscription>;
  updatedAt: string;
  source: string;
}

export interface PushStatus {
  enabled: boolean;
  configured: boolean;
  registered: boolean;
  cloudAccepted: boolean;
  deviceDelivered: boolean;
  source: string;
}

export interface ExperimentParameter {
  name: string;
  type: string;
  required: boolean;
  defaultValue: string;
  minimum: string;
  maximum: string;
  choices: Array<string>;
}

export interface ExperimentTemplate {
  templateId: string;
  repoId: string;
  title: string;
  parameters: Array<ExperimentParameter>;
  supportsResume: boolean;
}

export interface ExperimentQueueItem {
  queueId: string;
  requestId: string;
  repoId: string;
  templateId: string;
  parameters: string;
  priority: number;
  state: string;
  runId: string;
  createdAt: string;
  updatedAt: string;
}

export interface ExperimentSnapshot {
  templates: Array<ExperimentTemplate>;
  queue: Array<ExperimentQueueItem>;
  updatedAt: string;
  source: string;
}

export interface ExperimentActionResult {
  requestId: string;
  operation: string;
  state: string;
  queueId: string;
  runId: string;
  source: string;
}

export interface JobActionResult {
  requestId: string;
  queueId: string;
  runId: string;
  route: string;
  state: string;
  source: string;
}

export interface GeminiEntry {
  alias: string;
  url: string;
  savedAt: string;
}

export function textValue(value: string | undefined, fallback: string = ''): string {
  return typeof value === 'string' ? value : fallback;
}

export function numberValue(value: number | undefined, fallback: number = 0): number {
  return value !== undefined && Number.isFinite(value) ? value : fallback;
}

export function clampPercent(value: number): number {
  if (!Number.isFinite(value)) {
    return 0;
  }
  return Math.max(0, Math.min(100, value));
}
