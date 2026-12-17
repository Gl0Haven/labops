import { MobileClient, MobileClientError, Overview, OverviewItem } from '../data/MobileClient';
import { InboxDeepLinkResolution, MobileV2Client, MobileV2ClientError } from '../data/MobileV2Client';
import { ExperimentControls } from '../components/ExperimentControls';
import { ChatMarkdown } from '../components/ChatMarkdown';
import { OverviewDetailsPanel } from '../components/OverviewDetails';
import { RunMetricChart } from '../components/RunMetricChart';
import { RunTimingPanel, runForecastRows, forecastAvailable, scopeTitle, forecastNote, forecastValueLabel } from '../components/RunTimingPanel';
import { RunForecast, finishLabel, measuredPercent, forecastReason as etaDescription } from '../data/RunTiming';
import { PushKitManager, PushKitManagerError } from '../data/PushKitManager';
import { ChatDraftStore } from '../data/ChatDraftStore';
import {
  canAutoFollowChatLatest,
  canRefreshChatDelta,
  chatHandoffStateLabel,
  chatHandoffTargetLabel,
  chatSourceLabel,
  hasChatHandoffReply,
  mergeChatDelta,
  replaceChatHandoffs
} from '../data/ChatDelta';
import { LocalTtsController, LocalTtsListener } from '../data/LocalTtsController';
import { bundleManager, common } from '@kit.AbilityKit';
import { notificationManager } from '@kit.NotificationKit';
import {
  CapabilitiesSnapshot,
  ChatHandoffSummary,
  ChatMessage,
  ChatSendResult,
  ChatStatus,
  ConversationSummary,
  DeliverySummary,
  DeviceTelemetry,
  EtaEstimate,
  EtaSummary,
  ExperimentActionResult,
  ExperimentParameter,
  ExperimentQueueItem,
  ExperimentSnapshot,
  ExperimentTemplate,
  GpuTelemetry,
  InboxItem,
  InboxSnapshot,
  InboxSubscription,
  MetricPoint,
  MonitorAlert,
  MonitorSnapshot,
  MonitoredQueueItem,
  PushStatus,
  RunTelemetry,
  RunMetricSeries,
  RunEtaSummary,
  RunFreshnessSummary,
  TargetGrant,
  TargetSummary,
  clampPercent,
  numberValue
} from '../data/MobileV2Models';
import {
  DashboardItem,
  OverviewCategoryPresentation,
  categoryStateLabel,
  isConcealedOverviewItem,
  overviewCategories,
  stateLabel
} from '../data/OverviewPresentation';
import { resolvedThemeMode, ThemeMode, ThemePalette, ThemePreference, themePalette } from '../theme/Theme';
import { applySystemAppearance } from '../theme/SystemAppearance';
import { Radius, Space, Touch, TypeScale } from '../theme/Tokens';
import { durationText, friendlyTime, isoWithOffset, localDateTime, nextLocalHour, reading, shortNumber } from '../data/Format';
import { statusTone as toneOf, toneBackground, toneForeground } from '../data/StatusTone';
import { EmptyState, SegmentOption, SegmentedChoice, StatusChip } from '../components/Common';
import { DevicePanel, EMPTY_DEVICE } from '../components/DevicePanel';
import { GeminiSection } from '../components/GeminiSection';

type V2Tab = 'overview' | 'assistant' | 'experiment' | 'device' | 'inbox' | 'settings';
type ChatLoadOutcome = 'loaded' | 'stale' | 'transient-failed' | 'failed';

const NEW_DRAFT_CONVERSATION_ID: string = '__new__';
const CHAT_RECONNECT_NOTICE: string = '连接暂时中断，正在重连。';
// The host's HTTP handler re-authenticates each request, while a long-held
// request could outlive a device revoke.  Keep the foreground delta request
// short and bounded instead of holding a gateway request open.
const CHAT_DELTA_REFRESH_MS: number = 2000;
const CHAT_DELTA_RETRY_START_MS: number = 5000;
const CHAT_DELTA_RETRY_MAX_MS: number = 15000;
/** Success notices fade after this long; errors stay until dismissed or replaced. */
const NOTICE_DISMISS_MS: number = 4000;

const TARGET_KIND_OPTIONS: Array<SegmentOption> = [
  { value: 'codex', label: 'Codex' },
  { value: 'claude', label: 'Claude' },
  { value: 'gemini', label: 'Gemini' },
  { value: 'muse', label: 'Muse' }
];

/** JSON literal for one template parameter's default, or '' when it has none. */
function parameterDefault(parameter: ExperimentParameter): string {
  const raw: string = parameter.defaultValue.trim();
  const kind: string = parameter.type.trim().toLowerCase();
  if (kind === 'int' || kind === 'integer' || kind === 'float' || kind === 'number') {
    const value: number = Number(raw);
    return raw.length > 0 && Number.isFinite(value) ? String(value) : (parameter.required ? '0' : '');
  }
  if (kind === 'bool' || kind === 'boolean') {
    return raw.length > 0 ? (raw.toLowerCase() === 'true' ? 'true' : 'false') : (parameter.required ? 'false' : '');
  }
  if (raw.length > 0 || parameter.required) {
    return JSON.stringify(raw.length > 0 ? raw : (parameter.choices.length > 0 ? parameter.choices[0] : ''));
  }
  return '';
}

/** Pretty JSON skeleton of a template's declared parameters with their defaults. */
function parameterSkeleton(template: ExperimentTemplate): string {
  const lines: Array<string> = [];
  template.parameters.forEach((parameter: ExperimentParameter) => {
    const value: string = parameterDefault(parameter);
    if (value.length > 0) {
      lines.push('  ' + JSON.stringify(parameter.name) + ': ' + value);
    }
  });
  return lines.length > 0 ? '{\n' + lines.join(',\n') + '\n}' : '{}';
}

interface DeadlinePreset {
  label: string;
  hour: number;
}

const DEADLINE_PRESETS: Array<DeadlinePreset> = [
  { label: '今晚 23:00', hour: 23 },
  { label: '明早 08:00', hour: 8 },
  { label: '明天 12:00', hour: 12 }
];

function tabTitle(tab: V2Tab): string {
  if (tab === 'overview') {
    return '概览';
  }
  if (tab === 'assistant') {
    return '助理';
  }
  if (tab === 'experiment') {
    return '实验';
  }
  if (tab === 'device') {
    return '设备';
  }
  if (tab === 'inbox') {
    return '收件箱';
  }
  return '设置';
}


function etaRemainingText(estimate: EtaEstimate): string {
  if (estimate.etaSeconds < 0) {
    return estimate.reason.length > 0 ? etaDescription(estimate.reason) : stateLabel(estimate.status || 'unavailable');
  }
  if (estimate.etaSeconds === 0) {
    return estimate.status === 'ready' ? '可以开始' : '已结束';
  }
  const interval: string = estimate.rangeLowSeconds >= 0 && estimate.rangeHighSeconds >= 0
    ? ' · 区间 ' + durationText(estimate.rangeLowSeconds) + '–' + durationText(estimate.rangeHighSeconds)
    : '';
  return '剩余约 ' + durationText(estimate.etaSeconds) + interval;
}


function etaEndText(generatedAt: string, estimate: EtaEstimate): string {
  if (estimate.etaSeconds < 0 || generatedAt.length === 0) {
    return '';
  }
  const base: number = Date.parse(generatedAt);
  if (!Number.isFinite(base)) {
    return '';
  }
  return localDateTime(new Date(base + estimate.etaSeconds * 1000).toISOString());
}

function fallbackEtaEstimate(item: OverviewItem): EtaEstimate {
  const legacy: RunEtaSummary | undefined = item.eta;
  const remaining: number = legacy !== undefined && Number.isFinite(legacy.remainingSeconds)
    ? Math.max(-1, legacy.remainingSeconds) : -1;
  return {
    status: legacy !== undefined && legacy.status.length > 0 ? legacy.status : 'unavailable',
    etaSeconds: remaining,
    rangeLowSeconds: -1,
    rangeHighSeconds: -1,
    confidence: 0,
    sampleCount: 0,
    coverage: 0,
    reason: legacy !== undefined && legacy.reason.length > 0 ? legacy.reason : 'v1_fallback_eta_not_reported',
    basis: 'v1_private_fallback'
  };
}

function fallbackEtaSummary(item: OverviewItem): EtaSummary {
  const estimate: EtaEstimate = fallbackEtaEstimate(item);
  const finish: string = item.eta !== undefined ? item.eta.estimatedFinishAt : '';
  const completeExperiment: boolean = item.eta?.scope === 'experiment' || estimate.status === 'complete';
  const unavailable: EtaEstimate = {
    status: 'unavailable', etaSeconds: -1, rangeLowSeconds: -1, rangeHighSeconds: -1,
    confidence: 0, sampleCount: 0, coverage: 0, reason: 'v1_fallback_eta_not_reported', basis: ''
  };
  return {
    phaseEndAt: completeExperiment ? '' : finish,
    experimentEndAt: completeExperiment ? finish : '',
    queueStartAt: '',
    lowerBoundAt: '',
    upperBoundAt: '',
    confidence: '',
    sampleCount: 0,
    coverage: 0,
    reason: estimate.reason,
    stage: completeExperiment ? unavailable : estimate,
    experiment: completeExperiment ? estimate : unavailable,
    queue: unavailable
  };
}


function fallbackRun(item: OverviewItem): RunTelemetry | undefined {
  if (item.privateFallback !== true) {
    return undefined;
  }
  const progress = item.progress;
  const freshness: RunFreshnessSummary | undefined = item.freshness;
  return {
    id: item.reference !== undefined ? item.reference : '',
    title: item.experimentName !== undefined && item.experimentName.length > 0 ? item.experimentName : item.title,
    project: item.project !== undefined ? item.project : '',
    experimentName: item.experimentName !== undefined ? item.experimentName : item.title,
    summary: item.summary !== undefined ? item.summary : '运行内容未报告',
    updatedAt: item.updatedAt !== undefined ? item.updatedAt : '',
    source: item.source !== undefined ? item.source : 'v1_private_fallback',
    privateFallback: true,
    state: item.state,
    phase: item.phase !== undefined ? item.phase : '',
    step: progress !== undefined ? progress.step : NaN,
    totalSteps: progress !== undefined ? progress.totalSteps : NaN,
    epoch: progress !== undefined ? progress.epoch : NaN,
    totalEpochs: progress !== undefined ? progress.totalEpochs : NaN,
    throughput: NaN,
    throughputUnit: '',
    loss: NaN,
    quality: NaN,
    qualityDetail: '',
    series: [],
    progressSummary: item.progress,
    etaSummary: item.eta,
    etaScopes: item.etaScopes,
    freshness: freshness,
    eta: fallbackEtaSummary(item)
  };
}

@Entry
@Component
struct V2App {
  @StorageLink('themePreference') themePreference: ThemePreference = 'system';
  @StorageProp('systemThemeMode') systemThemeMode: ThemeMode = 'light';
  @StorageLink('appHidden') @Watch('onAppHiddenChanged') appHidden: boolean = false;
  @StorageLink('pushBanner') pushBanner: string = '';
  @StorageLink('openInboxAt') @Watch('openNotificationInbox') openInboxAt: number = 0;
  @StorageLink('pendingInboxOpaque') @Watch('openPendingNotification') pendingInboxOpaque: string = '';
  @StorageLink('pendingInboxOpaqueAt') pendingInboxOpaqueAt: number = 0;
  @State host: string = '';
  @State code: string = '';
  @State paired: boolean = false;
  @State bootstrapping: boolean = true;
  @State loading: boolean = false;
  @State @Watch('onActiveTabChanged') activeTab: V2Tab = 'overview';
  @State message: string = '';
  @State messageIsError: boolean = false;
  @State overview: Overview | undefined = undefined;
  @State overviewDetailItem: DashboardItem | undefined = undefined;
  @State overviewExpandedCategories: Array<string> = [];
  @State overviewCategory: string = '';
  private settingsReturnTab: V2Tab = 'overview';
  @State capabilities: CapabilitiesSnapshot | undefined = undefined;
  @State monitor: MonitorSnapshot | undefined = undefined;
  @State chatStatus: ChatStatus | undefined = undefined;
  @State conversations: Array<ConversationSummary> = [];
  @State targets: Array<TargetSummary> = [];
  @State focusedDelivery: DeliverySummary | undefined = undefined;
  @State showTargetSettings: boolean = false;
  @State inboxItems: Array<InboxItem> = [];
  @State inboxSubscriptions: Array<InboxSubscription> = [];
  @State inboxUpdatedAt: string = '';
  @State inboxPausedUntil: string = '';
  @State selectedRunId: string = '';
  @State compareRunId: string = '';
  @State historyLimit: number = 5;
  @State experimentHistoryOpen: boolean = false;
  @State expandedHistoryRunId: string = '';
  @State experimentMetricsOpen: boolean = false;
  @State experimentControlsOpen: boolean = false;
  @State comparingRuns: boolean = false;
  @State selectedWatchRunId: string = '';
  @State watchMinutesBefore: string = '30';
  @State watchDeadline: string = '';
  @State watchDiagnoseSlowdown: boolean = false;
  @State watchCodexTargetId: string = '';
  @State watchClaudeTargetId: string = '';
  @State experimentTemplates: Array<ExperimentTemplate> = [];
  @State experimentQueue: Array<ExperimentQueueItem> = [];
  @State selectedTemplateId: string = '';
  @State experimentParameters: string = '{}';
  @State experimentPriority: string = '0';
  @State experimentFallback: boolean = false;
  @State pushStatusKnown: boolean = false;
  @State pushEnabled: boolean = false;
  @State pushConfigured: boolean = false;
  @State pushRegistered: boolean = false;
  @State pushCloudAccepted: boolean = false;
  @State pushDeviceDelivered: boolean = false;
  @State pushSystemAuthorized: boolean = false;
  @State selectedConversationId: string = '';
  @State messages: Array<ChatMessage> = [];
  @State chatHandoffs: Array<ChatHandoffSummary> = [];
  @State messageCursor: string = '';
  @State hasMoreMessages: boolean = false;
  @State olderMessagesLoading: boolean = false;
  @State draft: string = '';
  @State chatSending: boolean = false;
  @State chatFollowLatest: boolean = true;
  @State chatInputFocused: boolean = false;
  @State showConversationList: boolean = false;
  @State chatRetryDraft: string = '';
  @State expandedMessageId: string = '';
  @State speakingMessageId: string = '';
  @State ttsAvailable: boolean = true;
  @State dsKey: string = '';
  @State keyState: string = '';
  @State model: string = '';
  @State modelChoices: Array<string> = [];
  private composingNewChat: boolean = false;
  @State targetKind: string = 'codex';
  @State targetThreadId: string = '';
  @State targetAlias: string = '';
  @State peerToken: string = '';
  @State revealPeerToken: boolean = false;
  @State lastSyncedAt: string = '';
  @State pullRefreshing: boolean = false;
  @State appVersion: string = '';

  private readonly v1: MobileClient = new MobileClient();
  private readonly v2: MobileV2Client = new MobileV2Client();
  private readonly pushKit: PushKitManager = new PushKitManager();
  private readonly draftStore: ChatDraftStore = new ChatDraftStore();
  private readonly tts: LocalTtsController = new LocalTtsController();
  private readonly chatScroller: Scroller = new Scroller();
  private pageEpoch: number = 0;
  private refreshingPage: number = -1;
  private polling: boolean = false;
  private pollTimer: number = 0;
  private pollGeneration: number = 0;
  private pollConversationId: string = '';
  private pollPageEpoch: number = -1;
  private pollFollowUpSequence: number = -1;
  private pollRetryCount: number = 0;
  private chatFollowUpSequence: number = 0;
  private liveTimer: number = 0;
  private chatDeltaRetryMs: number = CHAT_DELTA_REFRESH_MS;
  private draftSaveTimer: number = 0;
  private draftRevision: number = 0;
  private loadedDraftIdentity: string = '';
  private pendingInboxResolveInFlight: boolean = false;
  private noticeTimer: number = 0;

  private colors(): ThemePalette {
    return themePalette(resolvedThemeMode(this.themePreference, this.systemThemeMode));
  }

  aboutToAppear(): void {
    this.refreshPushSystemState();
    this.loadAppVersion();
    this.openNotificationInbox();
    this.bootstrap();
  }

  aboutToDisappear(): void {
    clearTimeout(this.noticeTimer);
    clearTimeout(this.liveTimer);
    this.stopPolling();
    this.clearDraftSaveTimer();
  }

  private async loadAppVersion(): Promise<void> {
    try {
      const info: bundleManager.BundleInfo =
        await bundleManager.getBundleInfoForSelf(bundleManager.BundleFlag.GET_BUNDLE_INFO_DEFAULT);
      this.appVersion = info.versionName;
    } catch (error) {
      this.appVersion = '';
    }
  }

  onPageShow(): void {
    this.pageEpoch += 1;
    this.chatDeltaRetryMs = CHAT_DELTA_REFRESH_MS;
    this.openNotificationInbox();
    const firstRefreshDelay: number = this.activeTab === 'assistant' && this.selectedConversationId.length > 0
      ? CHAT_DELTA_REFRESH_MS : 5000;
    this.scheduleLiveRefresh(this.pageEpoch, firstRefreshDelay);
    this.refreshPushSystemState();
    if (this.paired && !this.bootstrapping && !this.appHidden) {
      this.refreshAll();
    }
  }

  private openNotificationInbox(): void {
    if (this.openInboxAt > 0) {
      this.activeTab = 'inbox';
      this.openInboxAt = 0;
    }
    this.openPendingNotification();
  }

  private openPendingNotification(): void {
    if (this.pendingInboxOpaque.length === 0) {
      return;
    }
    this.activeTab = 'inbox';
    if (this.paired && !this.bootstrapping && !this.appHidden && !this.loading) {
      this.focusPendingInboxItem();
    }
  }

  private async focusPendingInboxItem(): Promise<void> {
    const opaque: string = this.pendingInboxOpaque.trim();
    if (opaque.length === 0 || this.loading || this.pendingInboxResolveInFlight || !this.assistantAuthorized() || this.appHidden) {
      return;
    }
    if (this.pendingInboxOpaqueAt > 0 && Date.now() - this.pendingInboxOpaqueAt > 24 * 60 * 60 * 1000) {
      this.pendingInboxOpaque = '';
      this.pendingInboxOpaqueAt = 0;
      return;
    }
    const epoch: number = this.pageEpoch;
    const credentialScope: string = this.v2.draftScopeFingerprint();
    this.pendingInboxResolveInFlight = true;
    try {
      const result: InboxDeepLinkResolution = await this.v2.resolveInboxDeepLink(opaque);
      if (this.pendingInboxOpaque !== opaque || this.pageEpoch !== epoch ||
          this.v2.draftScopeFingerprint() !== credentialScope || !this.paired || !this.assistantAuthorized()) {
        return;
      }
      if (result.fallback) {
        this.pendingInboxOpaque = '';
        this.pendingInboxOpaqueAt = 0;
        return;
      }
      if (result.item === undefined) {
        return;
      }
      this.pendingInboxOpaque = '';
      this.pendingInboxOpaqueAt = 0;
      await this.openInboxItem(result.item);
    } catch (error) {
      if (this.pendingInboxOpaque !== opaque || this.pageEpoch !== epoch ||
          this.v2.draftScopeFingerprint() !== credentialScope || !this.paired) {
        return;
      }
      // A legacy gateway may not expose deep-link resolution. A transient
      // network/timeout error keeps the handle for the next normal refresh.
      if (error instanceof MobileV2ClientError && (error.statusCode === 404 || error.statusCode === 405)) {
        this.pendingInboxOpaque = '';
        this.pendingInboxOpaqueAt = 0;
      }
    } finally {
      this.pendingInboxResolveInFlight = false;
      if (this.pendingInboxOpaque.length > 0 && this.pendingInboxOpaque !== opaque && this.paired) {
        setTimeout(() => this.focusPendingInboxItem(), 0);
      }
    }
  }

  onPageHide(): void {
    this.pageEpoch += 1;
    this.chatFollowUpSequence += 1;
    if (this.refreshingPage >= 0) {
      this.refreshingPage = -1;
      this.loading = false;
    }
    clearTimeout(this.liveTimer);
    this.stopPolling();
    this.flushDraft();
    this.chatInputFocused = false;
    this.releaseReadAloud();
    this.peerToken = '';
    this.closeOverviewDetails();
  }

  private onAppHiddenChanged(): void {
    if (this.appHidden) {
      this.chatFollowUpSequence += 1;
      this.stopPolling();
      this.closeOverviewDetails();
    }
  }

  private onActiveTabChanged(): void {
    if (this.activeTab !== 'assistant') {
      this.chatInputFocused = false;
    }
    if (this.activeTab !== 'settings') {
      this.dsKey = '';
      this.peerToken = '';
      this.revealPeerToken = false;
    }
    if (this.activeTab === 'assistant') {
      this.chatDeltaRetryMs = CHAT_DELTA_REFRESH_MS;
      this.followChatLatest();
    }
  }

  private scheduleLiveRefresh(epoch: number, delay: number): void {
    clearTimeout(this.liveTimer);
    this.liveTimer = setTimeout(() => this.refreshVisiblePanel(epoch), delay);
  }

  private async refreshVisiblePanel(epoch: number): Promise<void> {
    if (epoch !== this.pageEpoch) {
      return;
    }
    let delay: number = 5000;
    const tab: V2Tab = this.activeTab;
    try {
      if (this.paired && !this.appHidden && !this.loading) {
        if (this.capabilities === undefined) {
          await this.refreshAll();
        } else if (!this.assistantAuthorized()) {
          if (tab === 'overview') {
            const overview: Overview = await this.v1.overview();
            if (this.currentSession(epoch)) {
              this.overview = overview;
            }
          }
        } else if (tab === 'overview' || tab === 'experiment' || tab === 'device') {
          if (tab === 'overview' || tab === 'experiment') {
            try {
              const overview: Overview = await this.v1.overview();
              if (epoch === this.pageEpoch && this.paired) {
                this.overview = overview;
              }
            } catch (error) {
              // Keep the last authorized v1 fallback visible while the v2
              // monitor reconnects; the card carries its freshness reason.
            }
          }
          const monitor: MonitorSnapshot = await this.v2.monitor();
          if (epoch !== this.pageEpoch || !this.paired) {
            return;
          }
          this.monitor = monitor;
          this.syncSelectedRun();
          this.lastSyncedAt = monitor.updatedAt;
          if (tab === 'experiment') {
            const experiments: ExperimentSnapshot = await this.v2.experiments();
            if (epoch === this.pageEpoch && this.paired) {
              this.experimentQueue = experiments.queue;
              this.experimentTemplates = experiments.templates;
            }
          }
        } else if (canRefreshChatDelta({
          activeTab: tab,
          appHidden: this.appHidden,
          loading: this.loading,
          showConversationList: this.showConversationList,
          polling: this.polling,
          chatSending: this.chatSending,
          olderMessagesLoading: this.olderMessagesLoading,
          selectedConversationId: this.selectedConversationId,
          draft: this.draft
        })) {
          // A timer-based delta request is deliberately used here instead of
          // a server long-poll: the legacy HTTP gateway may ignore
          // afterMessageId, and the gateway authenticates before dispatch but
          // has no response-time revocation hook. This GET stays on the
          // paired host's chat-history endpoint; it never calls a provider,
          // chat/send, or delivery operation. The two-second cadence is
          // foreground-only and never runs while send/pagination is active;
          // a retained draft does not block read-only message updates.
          delay = this.chatDeltaRetryMs;
          await this.refreshIncomingMessages(epoch);
          this.chatDeltaRetryMs = CHAT_DELTA_REFRESH_MS;
          delay = this.chatDeltaRetryMs;
        } else if (tab === 'inbox') {
          const inbox: InboxSnapshot = await this.v2.inbox();
          if (epoch === this.pageEpoch && this.paired) {
            this.inboxItems = inbox.items;
            this.inboxSubscriptions = inbox.subscriptions;
            this.inboxUpdatedAt = inbox.updatedAt;
            this.inboxPausedUntil = inbox.pausedUntil;
            await this.focusPendingInboxItem();
          }
        }
        if (this.currentSession(epoch) && this.message === '连接暂时中断，正在重试。当前显示上次采样。') {
          this.message = '';
          this.messageIsError = false;
        }
      }
    } catch (error) {
      if (tab === 'assistant') {
        this.chatDeltaRetryMs = Math.min(
          Math.max(this.chatDeltaRetryMs * 2, CHAT_DELTA_RETRY_START_MS),
          CHAT_DELTA_RETRY_MAX_MS
        );
        delay = this.chatDeltaRetryMs;
      } else {
        delay = 15000;
      }
      if (epoch === this.pageEpoch && this.paired && !this.appHidden) {
        this.setError('连接暂时中断，正在重试。当前显示上次采样。');
      }
    } finally {
      if (epoch === this.pageEpoch) {
        this.scheduleLiveRefresh(epoch, delay);
      }
    }
  }

  private async bootstrap(): Promise<void> {
    this.bootstrapping = true;
    try {
      const credentials = await this.v1.loadCredentials();
      if (credentials !== undefined) {
        this.host = credentials.host;
        this.paired = true;
        await this.v2.reloadCredentials();
        await this.refreshAll();
      }
    } catch (error) {
      this.setError(error instanceof MobileClientError || error instanceof MobileV2ClientError ? error.message : '安全凭据不可用，请重新配对');
    } finally {
      this.bootstrapping = false;
    }
  }

  private async pair(): Promise<void> {
    if (this.loading || this.appHidden) {
      return;
    }
    this.loading = true;
    this.message = '';
    this.overview = undefined;
    this.capabilities = undefined;
    this.monitor = undefined;
    this.inboxItems = [];
    this.inboxSubscriptions = [];
    this.inboxUpdatedAt = '';
    this.experimentTemplates = [];
    this.experimentQueue = [];
    try {
      const credentials = await this.v1.pair(this.host, this.code);
      this.host = credentials.host;
      this.code = '';
      this.paired = true;
      await this.v2.reloadCredentials();
      this.setNotice('已连接电脑');
      this.loading = false;
      await this.refreshAll();
    } catch (error) {
      this.setError(error instanceof MobileClientError || error instanceof MobileV2ClientError ? error.message : '配对失败，请检查地址和一次性码');
      this.paired = false;
    } finally {
      this.loading = false;
    }
  }

  private currentSession(epoch: number): boolean {
    return this.paired && !this.appHidden && this.pageEpoch === epoch;
  }

  private chatSessionCurrent(epoch: number, conversationId: string, followUpSequence: number = -1): boolean {
    return this.currentSession(epoch) && this.selectedConversationId === conversationId &&
      (followUpSequence < 0 || this.chatFollowUpSequence === followUpSequence);
  }

  private sendSessionCurrent(epoch: number, followUpSequence: number): boolean {
    return this.currentSession(epoch) && this.chatFollowUpSequence === followUpSequence;
  }

  private chatErrorState(state: string): boolean {
    const normalized: string = state.trim().toUpperCase();
    return normalized === 'ERROR' || normalized === 'FAILED';
  }

  private chatTerminalError(status: ChatStatus): string {
    const detail: string = status.detail.trim();
    if (detail.length > 0) {
      return '消息处理失败：' + detail;
    }
    return '消息处理失败（服务端状态 ' + status.state + '）';
  }

  private chatConversationLabel(): string {
    if (this.selectedConversationId.length === 0) {
      return this.composingNewChat ? '新会话' : '开始新会话';
    }
    for (let index: number = 0; index < this.conversations.length; index += 1) {
      if (this.conversations[index].id === this.selectedConversationId) {
        return this.conversations[index].title;
      }
    }
    return '当前会话';
  }

  private followChatLatest(): void {
    if (!canAutoFollowChatLatest({
      followLatest: this.chatFollowLatest,
      activeTab: this.activeTab,
      paired: this.paired,
      appHidden: this.appHidden,
      inputFocused: this.chatInputFocused
    })) {
      return;
    }
    setTimeout(() => {
      if (canAutoFollowChatLatest({
        followLatest: this.chatFollowLatest,
        activeTab: this.activeTab,
        paired: this.paired,
        appHidden: this.appHidden,
        inputFocused: this.chatInputFocused
      })) {
        this.chatScroller.scrollEdge(Edge.Bottom);
      }
    }, 0);
  }

  private jumpToChatLatest(): void {
    this.chatFollowLatest = true;
    this.chatInputFocused = false;
    this.followChatLatest();
  }

  private transientChatError(error: Error): boolean {
    if (!(error instanceof MobileV2ClientError)) {
      return false;
    }
    return error.kind === 'network' || error.statusCode === 408 || error.statusCode === 429 ||
      error.statusCode >= 500;
  }

  private pollRetryDelay(retryCount: number): number {
    const exponent: number = Math.max(0, Math.min(retryCount - 1, 3));
    return Math.min(10000, 1500 * Math.pow(2, exponent));
  }

  private async refreshAll(): Promise<void> {
    if (!this.paired || this.appHidden || this.loading) {
      return;
    }
    const epoch: number = this.pageEpoch;
    this.refreshingPage = epoch;
    this.loading = true;
    if (this.messageIsError) {
      this.message = '';
      this.messageIsError = false;
    }
    try {
      try {
        const overview: Overview = await this.v1.overview();
        if (!this.currentSession(epoch)) { return; }
        this.overview = overview;
      } catch (error) {
        this.recordError(error, '旧版概览暂时无法读取');
      }
      try {
        await this.v2.reloadCredentials();
        const caps: CapabilitiesSnapshot = await this.v2.capabilities();
        if (!this.currentSession(epoch)) { return; }
        this.capabilities = caps;
      } catch (error) {
        if (this.currentSession(epoch)) {
          // v1-only gateways intentionally do not expose /mobile/v2;
          // preserve the successfully loaded read-only overview instead of
          // turning the expected 404 into a connection error banner.
          if (error instanceof MobileV2ClientError && error.statusCode === 404) {
            this.capabilities = undefined;
          } else {
            this.recordError(error, '电脑暂未提供助理能力');
          }
        }
        return;
      }
      if (!this.assistantAuthorized()) { return; }
      try {
        const push: PushStatus = await this.v2.pushStatus();
        if (!this.currentSession(epoch)) { return; }
        this.applyPushStatus(push);
      } catch (error) {
        this.pushStatusKnown = false;
      }
      try {
        const monitor: MonitorSnapshot = await this.v2.monitor();
        if (!this.currentSession(epoch)) { return; }
        this.monitor = monitor;
        this.syncSelectedRun();
        if (this.selectedWatchRunId.length === 0 && this.monitor.runs.length > 0) {
          this.selectedWatchRunId = this.monitor.runs[0].id;
        }
      } catch (error) {
        this.recordError(error, '实验监测暂时无法读取');
      }
      try {
        const conversations: Array<ConversationSummary> = await this.v2.conversations();
        if (!this.currentSession(epoch)) { return; }
        this.conversations = conversations;
        if (!this.composingNewChat && this.selectedConversationId.length === 0 && this.conversations.length > 0) {
          this.selectedConversationId = this.conversations[0].id;
        }
        await this.restoreDraft(this.draftConversationKey());
        if (this.selectedConversationId.length > 0) {
          await this.refreshConversation();
        } else if (this.keyState.length === 0) {
          const status: ChatStatus = await this.v2.chatStatus();
          if (!this.currentSession(epoch)) { return; }
          this.keyState = status.keyState ?? '';
        }
        if (this.modelChoices.length === 0) {
          await this.refreshModelChoices();
        }
      } catch (error) {
        this.recordError(error, '助理暂时无法使用');
      }
      try {
        const targets: Array<TargetSummary> = await this.v2.targets();
        if (!this.currentSession(epoch)) { return; }
        this.targets = targets;
      } catch (error) {
        this.recordError(error, '桌面目标暂时无法管理');
      }
      try {
        const inbox: InboxSnapshot = await this.v2.inbox();
        if (!this.currentSession(epoch)) { return; }
        this.inboxItems = inbox.items;
        this.inboxSubscriptions = inbox.subscriptions;
        this.inboxUpdatedAt = inbox.updatedAt;
        this.inboxPausedUntil = inbox.pausedUntil;
        this.syncWatchSettings(inbox.subscriptions);
      } catch (error) {
        this.recordError(error, '收件箱暂时无法读取');
      }
      try {
        const experiments: ExperimentSnapshot = await this.v2.experiments();
        if (!this.currentSession(epoch)) { return; }
        this.experimentTemplates = experiments.templates;
        this.experimentQueue = experiments.queue;
        if (this.selectedTemplateId.length === 0 && this.experimentTemplates.length > 0) {
          this.selectedTemplateId = this.experimentTemplates[0].templateId;
        }
      } catch (error) {
        this.recordError(error, '实验列表暂时无法读取');
      }
      this.lastSyncedAt = this.monitor !== undefined ? this.monitor.updatedAt : '';
    } finally {
      if (this.refreshingPage === epoch) {
        this.refreshingPage = -1;
        this.loading = false;
      }
      if (this.pendingInboxOpaque.length > 0 && this.paired) {
        setTimeout(() => this.focusPendingInboxItem(), 0);
      }
    }
  }

  private async refreshMonitor(): Promise<void> {
    if (!this.paired || this.loading || this.appHidden) {
      return;
    }
    try {
      try {
        this.overview = await this.v1.overview();
      } catch (error) {
        // v1 is the scoped private-run fallback; keep the last snapshot if it
        // is temporarily unavailable while v2 remains readable.
      }
      this.monitor = await this.v2.monitor();
      this.syncSelectedRun();
      if (this.selectedWatchRunId.length === 0 && this.monitor.runs.length > 0) {
        this.selectedWatchRunId = this.monitor.runs[0].id;
      }
      this.lastSyncedAt = this.monitor.updatedAt;
      this.setNotice('监测数据已更新');
    } catch (error) {
      this.recordError(error, '监测数据暂不可用');
    }
  }

  private syncSelectedRun(): void {
    if (this.monitor === undefined || this.monitor.runs.length === 0) {
      this.selectedRunId = '';
      this.compareRunId = '';
      return;
    }
    for (let index: number = 0; index < this.monitor.runs.length; index += 1) {
      if (this.monitor.runs[index].id === this.selectedRunId) {
        return;
      }
    }
    const active: Array<RunTelemetry> = this.activeRuns();
    this.selectedRunId = active.length > 0 ? active[0].id : this.monitor.runs[0].id;
  }

  private selectedRun(): RunTelemetry | undefined {
    if (this.monitor === undefined) {
      return undefined;
    }
    for (let index: number = 0; index < this.monitor.runs.length; index += 1) {
      if (this.monitor.runs[index].id === this.selectedRunId) {
        return this.monitor.runs[index];
      }
    }
    return this.monitor.runs.length > 0 ? this.monitor.runs[0] : undefined;
  }


  private async refreshInbox(): Promise<void> {
    if (!this.paired || this.appHidden || this.loading) {
      return;
    }
    try {
      const inbox: InboxSnapshot = await this.v2.inbox();
      this.inboxItems = inbox.items;
      this.inboxSubscriptions = inbox.subscriptions;
      this.inboxUpdatedAt = inbox.updatedAt;
      this.inboxPausedUntil = inbox.pausedUntil;
      this.syncWatchSettings(inbox.subscriptions);
      await this.focusPendingInboxItem();
      this.setNotice('收件箱已更新');
    } catch (error) {
      this.recordError(error, '收件箱服务暂不可用');
    }
  }

  private async watchSelectedRun(enabled: boolean): Promise<void> {
    if (this.loading || !this.assistantAuthorized()) {
      this.setError('当前设备未获 assistant 授权，不能修改实验订阅');
      return;
    }
    const runId: string = this.selectedWatchRunId.trim();
    const minutes: number = Number(this.watchMinutesBefore.trim());
    this.loading = true;
    try {
      await this.v2.watchInbox(
        runId,
        minutes,
        this.watchDeadline,
        enabled,
        this.watchDiagnoseSlowdown,
        this.watchCodexTargetId,
        this.watchClaudeTargetId
      );
      const inbox: InboxSnapshot = await this.v2.inbox();
      this.inboxItems = inbox.items;
      this.inboxSubscriptions = inbox.subscriptions;
      this.inboxUpdatedAt = inbox.updatedAt;
      this.syncWatchSettings(inbox.subscriptions);
      this.setNotice(enabled ? '提醒已开启' : '提醒已关闭');
    } catch (error) {
      this.setError(error instanceof MobileV2ClientError ? error.message : '实验订阅未更新');
    } finally {
      this.loading = false;
    }
  }

  private syncWatchSettings(subscriptions: Array<InboxSubscription>): void {
    let selected: InboxSubscription | undefined = undefined;
    for (let index: number = 0; index < subscriptions.length; index += 1) {
      const item: InboxSubscription = subscriptions[index];
      if (item.runId === this.selectedWatchRunId) {
        selected = item;
        break;
      }
    }
    if (selected === undefined && subscriptions.length > 0) {
      selected = subscriptions[0];
      this.selectedWatchRunId = selected.runId;
    }
    if (selected !== undefined) {
      this.watchMinutesBefore = String(selected.minutesBefore);
      this.watchDeadline = selected.deadline;
      this.watchDiagnoseSlowdown = selected.diagnoseSlowdown;
      this.watchCodexTargetId = selected.codexTargetId;
      this.watchClaudeTargetId = selected.claudeTargetId;
    }
  }

  private async markInboxRead(item: InboxItem): Promise<void> {
    if (this.loading || !this.assistantAuthorized()) {
      this.setError('当前设备未获 assistant 授权，不能标记收件箱');
      return;
    }
    this.loading = true;
    try {
      await this.v2.markInboxRead(item.runId, item.kind);
      const inbox: InboxSnapshot = await this.v2.inbox();
      this.inboxItems = inbox.items;
      this.inboxSubscriptions = inbox.subscriptions;
      this.inboxUpdatedAt = inbox.updatedAt;
      this.setNotice('提醒已标记为已读');
    } catch (error) {
      this.setError(error instanceof MobileV2ClientError ? error.message : '标已读未完成');
    } finally {
      this.loading = false;
    }
  }

  private async openInboxItem(item: InboxItem): Promise<void> {
    if (item.kind !== 'handoff_review' && item.kind !== 'agent_reply') {
      await this.markInboxRead(item);
      if (item.kind === 'disk_low') {
        this.activeTab = 'device';
      } else if (this.monitor !== undefined && this.monitor.runs.some((run: RunTelemetry) => run.id === item.runId)) {
        this.selectedRunId = item.runId;
        this.activeTab = 'experiment';
      }
      return;
    }
    if (this.loading || !this.assistantAuthorized()) {
      this.setError('当前设备未获 assistant 授权，不能定位转交');
      return;
    }
    this.loading = true;
    try {
      const epoch: number = this.pageEpoch;
      const rows: Array<DeliverySummary> = await this.v2.deliveries(item.runId);
      if (!this.currentSession(epoch)) { return; }
      const found: DeliverySummary | undefined = rows.find((row: DeliverySummary) => row.requestId === item.runId);
      if (found === undefined) {
        throw new MobileV2ClientError('invalid_response', '找不到这条协作记录');
      }
      this.focusedDelivery = found;
      this.activeTab = 'inbox';
      if (item.readAt.length === 0) {
        await this.v2.markInboxRead(item.runId, item.kind);
        const inbox: InboxSnapshot = await this.v2.inbox();
        this.inboxItems = inbox.items;
        this.inboxSubscriptions = inbox.subscriptions;
        this.inboxUpdatedAt = inbox.updatedAt;
        this.syncWatchSettings(inbox.subscriptions);
      }
    } catch (error) {
      this.setError(error instanceof MobileV2ClientError ? error.message : '转交定位未完成');
    } finally {
      this.loading = false;
    }
  }

  private applyPushStatus(status: PushStatus): void {
    this.pushStatusKnown = true;
    this.pushEnabled = status.enabled;
    this.pushConfigured = status.configured;
    this.pushRegistered = status.registered;
    this.pushCloudAccepted = status.cloudAccepted;
    this.pushDeviceDelivered = status.deviceDelivered;
  }

  private async refreshPushSystemState(): Promise<void> {
    try {
      this.pushSystemAuthorized = await notificationManager.isNotificationEnabled();
    } catch (error) {
      this.pushSystemAuthorized = false;
    }
  }

  private async enablePush(): Promise<void> {
    if (this.loading || !this.assistantAuthorized()) {
      this.setError('当前设备仍是只读配对，不能登记系统推送');
      return;
    }
    this.loading = true;
    try {
      await this.refreshPushSystemState();
      if (!this.pushSystemAuthorized) {
        const hostContext = this.getUIContext().getHostContext();
        if (hostContext === undefined) {
          throw new PushKitManagerError('系统上下文不可用，无法请求通知授权');
        }
        await notificationManager.requestEnableNotification(hostContext as common.UIAbilityContext);
        await this.refreshPushSystemState();
      }
      if (!this.pushSystemAuthorized) {
        throw new PushKitManagerError('系统通知授权未开启，未登记 Push token');
      }
      const token: string = await this.pushKit.getToken();
      const status: PushStatus = await this.v2.registerPushToken(token);
      this.applyPushStatus(status);
      this.setNotice('系统通知已授权，Push token 已由服务端确认登记');
    } catch (error) {
      this.setError(error instanceof PushKitManagerError || error instanceof MobileV2ClientError
        ? error.message : '系统推送未开启；未登记任何 token');
    } finally {
      this.loading = false;
    }
  }

  private async disablePush(): Promise<void> {
    if (this.loading || !this.assistantAuthorized()) {
      this.setError('当前设备仍是只读配对，不能撤销系统推送');
      return;
    }
    this.loading = true;
    try {
      const status: PushStatus = await this.v2.unregisterPush();
      this.applyPushStatus(status);
      this.setNotice('服务端已确认撤销 Push 登记；持久收件箱仍保留');
    } catch (error) {
      this.setError(error instanceof MobileV2ClientError ? error.message : 'Push 登记撤销未完成');
    } finally {
      this.loading = false;
    }
  }

  private async refreshExperiments(): Promise<void> {
    if (!this.paired || this.appHidden || this.loading) {
      return;
    }
    try {
      const experiments: ExperimentSnapshot = await this.v2.experiments();
      this.experimentTemplates = experiments.templates;
      this.experimentQueue = experiments.queue;
      if (this.selectedTemplateId.length === 0 && this.experimentTemplates.length > 0) {
        this.selectedTemplateId = this.experimentTemplates[0].templateId;
      }
      this.setNotice('实验模板和队列已按服务端响应更新');
    } catch (error) {
      this.recordError(error, '实验管理服务暂不可用');
    }
  }

  private async enqueueSelectedExperiment(): Promise<void> {
    if (this.loading || !this.assistantAuthorized()) {
      this.setError('当前设备未获 assistant 授权，不能提交实验');
      return;
    }
    const priority: number = Number(this.experimentPriority.trim());
    if (!Number.isInteger(priority)) {
      this.setError('优先级需要是整数');
      return;
    }
    try {
      const parsed: Object = JSON.parse(this.experimentParameters.trim().length > 0 ? this.experimentParameters : '{}') as Object;
      if (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed)) {
        this.setError('参数需要是 JSON 对象，例如 {"steps": 100}');
        return;
      }
    } catch (error) {
      this.setError('参数不是有效的 JSON，请检查引号和逗号');
      return;
    }
    this.loading = true;
    try {
      const result: ExperimentActionResult = await this.v2.enqueueExperiment(
        this.selectedTemplateId,
        this.experimentParameters,
        priority,
        this.experimentFallback
      );
      const experiments: ExperimentSnapshot = await this.v2.experiments();
      this.experimentTemplates = experiments.templates;
      this.experimentQueue = experiments.queue;
      this.setNotice('实验已提交，服务端状态：' + this.statusText(result.state));
    } catch (error) {
      this.setError(error instanceof MobileV2ClientError ? error.message : '实验提交未完成');
    } finally {
      this.loading = false;
    }
  }

  private async cancelExperiment(item: ExperimentQueueItem): Promise<void> {
    if (this.loading || !this.assistantAuthorized()) {
      this.setError('当前设备未获 assistant 授权，不能取消实验');
      return;
    }
    this.loading = true;
    try {
      const result: ExperimentActionResult = await this.v2.cancelExperiment(item.queueId, this.experimentFallback);
      const experiments: ExperimentSnapshot = await this.v2.experiments();
      this.experimentTemplates = experiments.templates;
      this.experimentQueue = experiments.queue;
      this.setNotice('实验取消结果：' + this.statusText(result.state));
    } catch (error) {
      this.setError(error instanceof MobileV2ClientError ? error.message : '实验取消未完成');
    } finally {
      this.loading = false;
    }
  }

  private async reloadExperimentSnapshot(): Promise<void> {
    const experiments: ExperimentSnapshot = await this.v2.experiments();
    this.experimentTemplates = experiments.templates;
    this.experimentQueue = experiments.queue;
    if (this.selectedTemplateId.length === 0 && this.experimentTemplates.length > 0) {
      this.selectedTemplateId = this.experimentTemplates[0].templateId;
    }
  }

  private templateSupportsResume(templateId: string): boolean {
    for (let index: number = 0; index < this.experimentTemplates.length; index += 1) {
      if (this.experimentTemplates[index].templateId === templateId) {
        return this.experimentTemplates[index].supportsResume;
      }
    }
    return false;
  }

  private async stopExperiment(item: ExperimentQueueItem): Promise<void> {
    if (this.loading || !this.assistantAuthorized()) {
      this.setError('当前设备未获 assistant 授权，不能停止实验');
      return;
    }
    this.loading = true;
    try {
      const result: ExperimentActionResult = await this.v2.stopExperiment(item.queueId, this.experimentFallback);
      await this.reloadExperimentSnapshot();
      this.setNotice('停止请求已提交，服务端状态：' + this.statusText(result.state));
    } catch (error) {
      this.setError(error instanceof MobileV2ClientError ? error.message : '停止实验未完成；请刷新原队列状态');
    } finally {
      this.loading = false;
    }
  }

  private async retryExperiment(item: ExperimentQueueItem): Promise<void> {
    if (this.loading || !this.assistantAuthorized()) {
      this.setError('当前设备未获 assistant 授权，不能重试实验');
      return;
    }
    this.loading = true;
    try {
      // No new priority is supplied: the host keeps the original recorded
      // priority and the durable request ticket prevents duplicate retries.
      const result: ExperimentActionResult = await this.v2.retryExperiment(item.queueId, undefined, this.experimentFallback);
      await this.reloadExperimentSnapshot();
      this.setNotice('失败重试已入队，服务端状态：' + this.statusText(result.state));
    } catch (error) {
      this.setError(error instanceof MobileV2ClientError ? error.message : '失败重试未完成；请刷新原队列状态');
    } finally {
      this.loading = false;
    }
  }

  private async resumeExperiment(item: ExperimentQueueItem, checkpoint: string): Promise<void> {
    if (this.loading || !this.assistantAuthorized()) {
      this.setError('当前设备未获 assistant 授权，不能恢复实验');
      return;
    }
    this.loading = true;
    try {
      const result: ExperimentActionResult = await this.v2.resumeExperiment(
        item.queueId, checkpoint, undefined, this.experimentFallback
      );
      await this.reloadExperimentSnapshot();
      this.setNotice('checkpoint 恢复已入队，服务端状态：' + this.statusText(result.state));
    } catch (error) {
      this.setError(error instanceof MobileV2ClientError ? error.message : 'checkpoint 恢复未完成；请刷新原队列状态');
    } finally {
      this.loading = false;
    }
  }

  private async changeExperimentPriority(item: ExperimentQueueItem, priority: number): Promise<void> {
    if (this.loading || !this.assistantAuthorized()) {
      this.setError('当前设备未获 assistant 授权，不能调整队列优先级');
      return;
    }
    this.loading = true;
    try {
      const result: ExperimentActionResult = await this.v2.setExperimentPriority(
        item.queueId, priority, this.experimentFallback
      );
      await this.reloadExperimentSnapshot();
      this.setNotice('队列优先级已更新，服务端状态：' + this.statusText(result.state));
    } catch (error) {
      this.setError(error instanceof MobileV2ClientError ? error.message : '队列优先级未更新；请刷新原队列状态');
    } finally {
      this.loading = false;
    }
  }

  private async queryOriginalExperiment(requestIdInput: string): Promise<void> {
    const requestId: string = requestIdInput.trim();
    if (requestId.length === 0) {
      await this.refreshExperiments();
      return;
    }
    if (this.loading) {
      return;
    }
    this.loading = true;
    try {
      const result: ExperimentActionResult = await this.v2.experimentOperation(requestId);
      await this.reloadExperimentSnapshot();
      this.setNotice('原请求持久状态：' + this.statusText(result.state));
    } catch (error) {
      this.setError(error instanceof MobileV2ClientError ? error.message : '原请求状态暂不可查');
    } finally {
      this.loading = false;
    }
  }

  private async loadMessages(
    replace: boolean,
    quiet: boolean = false,
    expectedConversationId: string = this.selectedConversationId,
    expectedEpoch: number = this.pageEpoch,
    followUpSequence: number = -1
  ): Promise<ChatLoadOutcome> {
    const conversationId: string = expectedConversationId;
    if (!this.chatSessionCurrent(expectedEpoch, conversationId, followUpSequence) || conversationId.length === 0) {
      return 'stale';
    }
    const loadingOlder: boolean = !replace;
    if (loadingOlder) {
      if (this.olderMessagesLoading) {
        return 'stale';
      }
      this.olderMessagesLoading = true;
    }
    try {
      const page = await this.v2.messages(conversationId, replace ? '' : this.messageCursor);
      if (!this.chatSessionCurrent(expectedEpoch, conversationId, followUpSequence)) {
        return 'stale';
      }
      if (replace) {
        this.messages = page.messages;
        // A full page is authoritative for the selected conversation.  An
        // absent handoff field is the legacy gateway shape, so it simply
        // clears the modern-only status projection without affecting chat.
        this.chatHandoffs = replaceChatHandoffs([], page.handoffs ?? []).handoffs;
      } else {
        const merged: Array<ChatMessage> = [];
        page.messages.forEach((item: ChatMessage) => {
          if (!this.hasMessage(this.messages, item.id)) {
            merged.push(item);
          }
        });
        this.messages.forEach((item: ChatMessage) => merged.push(item));
        this.messages = merged;
        if (page.handoffs !== undefined) {
          // Even an older-message read carries the complete recent-50
          // handoff snapshot; omitted rows must disappear from the UI.
          this.chatHandoffs = replaceChatHandoffs(this.chatHandoffs, page.handoffs).handoffs;
        }
      }
      this.messageCursor = page.nextCursor;
      this.hasMoreMessages = page.hasMore;
      this.followChatLatest();
      return 'loaded';
    } catch (error) {
      if (this.chatSessionCurrent(expectedEpoch, conversationId, followUpSequence) && !quiet) {
        this.recordError(error, '消息暂不可用');
      }
      if (this.transientChatError(error as Error)) {
        return 'transient-failed';
      }
      return 'failed';
    } finally {
      if (loadingOlder) {
        this.olderMessagesLoading = false;
      }
    }
  }

  private hasMessage(items: Array<ChatMessage>, id: string): boolean {
    if (id.length === 0) {
      return false;
    }
    for (let index: number = 0; index < items.length; index += 1) {
      if (items[index].id === id) {
        return true;
      }
    }
    return false;
  }

  private async refreshIncomingMessages(epoch: number): Promise<void> {
    const id: string = this.selectedConversationId;
    if (id.length === 0 || this.olderMessagesLoading) { return; }
    const sequence: number = this.chatFollowUpSequence;
    const last: string = this.messages.length > 0 ? this.messages[this.messages.length - 1].id : '';
    const page = await this.v2.messagesAfter(id, last);
    if (!this.chatSessionCurrent(epoch, id, sequence) || this.activeTab !== 'assistant' ||
      this.showConversationList || this.polling || this.chatSending || this.olderMessagesLoading ||
      (page.messages.length === 0 && page.handoffs === undefined)) {
      return;
    }
    const currentLast: string = this.messages.length > 0 ? this.messages[this.messages.length - 1].id : '';
    let changed: boolean = false;
    if (page.messages.length > 0 && currentLast === last) {
      const merged = mergeChatDelta(this.messages, page);
      if (merged.changed) {
        this.messages = merged.messages;
        changed = true;
        if (merged.replaced) {
          this.messageCursor = page.nextCursor;
          this.hasMoreMessages = page.hasMore;
        }
      }
    }
    if (page.handoffs !== undefined) {
      const handoffs = replaceChatHandoffs(this.chatHandoffs, page.handoffs);
      if (handoffs.changed) {
        this.chatHandoffs = handoffs.handoffs;
        changed = true;
      }
    }
    if (!changed) {
      return;
    }
    this.followChatLatest();
  }

  private draftScope(): string {
    return this.v2.draftScopeFingerprint();
  }

  private draftConversationKey(conversationId: string = this.selectedConversationId): string {
    return conversationId.length > 0 ? conversationId : NEW_DRAFT_CONVERSATION_ID;
  }

  private draftIdentity(scope: string = this.draftScope(), conversationId: string = this.draftConversationKey()): string {
    return scope + '\u0000' + conversationId;
  }

  private clearDraftSaveTimer(): void {
    if (this.draftSaveTimer !== 0) {
      clearTimeout(this.draftSaveTimer);
      this.draftSaveTimer = 0;
    }
  }

  private setDraft(value: string): void {
    this.draftRevision += 1;
    this.draft = value;
    this.scheduleDraftSave();
  }

  private scheduleDraftSave(): void {
    this.clearDraftSaveTimer();
    const scope: string = this.draftScope();
    if (scope.length === 0) {
      return;
    }
    const conversationId: string = this.draftConversationKey();
    const identity: string = this.draftIdentity(scope, conversationId);
    const value: string = this.draft;
    this.draftSaveTimer = setTimeout(() => {
      this.draftSaveTimer = 0;
      if (identity === this.draftIdentity()) {
        this.persistDraft(scope, conversationId, value);
      }
    }, 350);
  }

  private async persistDraft(scope: string, conversationId: string, value: string): Promise<void> {
    try {
      await this.draftStore.save(scope, conversationId, value);
    } catch (error) {
      if (this.draftIdentity(scope, conversationId) === this.draftIdentity()) {
        this.setError('本机草稿暂时无法保存');
      }
    }
  }

  private async flushDraft(): Promise<void> {
    this.clearDraftSaveTimer();
    const scope: string = this.draftScope();
    if (scope.length === 0) {
      return;
    }
    await this.draftStore.save(scope, this.draftConversationKey(), this.draft);
  }

  private async restoreDraft(conversationId: string): Promise<void> {
    const scope: string = this.draftScope();
    if (scope.length === 0) {
      this.draftRevision += 1;
      this.draft = '';
      this.loadedDraftIdentity = '';
      return;
    }
    const key: string = this.draftConversationKey(conversationId);
    const identity: string = this.draftIdentity(scope, key);
    if (identity === this.loadedDraftIdentity) {
      return;
    }
    this.loadedDraftIdentity = identity;
    try {
      const value: string = await this.draftStore.load(scope, key);
      if (identity === this.draftIdentity()) {
        this.draftRevision += 1;
        this.draft = value;
      }
    } catch (error) {
      if (identity === this.draftIdentity()) {
        this.setError('本机草稿暂时无法读取');
      }
    }
  }

  private async clearDraftAfterSend(
    scope: string,
    sourceConversationId: string,
    resultConversationId: string,
    expectedDraftRevision: number
  ): Promise<boolean> {
    if (this.draftRevision !== expectedDraftRevision) {
      return false;
    }
    await this.draftStore.remove(scope, sourceConversationId);
    if (this.draftRevision !== expectedDraftRevision) {
      return false;
    }
    if (resultConversationId.length > 0 && resultConversationId !== sourceConversationId) {
      await this.draftStore.remove(scope, resultConversationId);
    }
    return this.draftRevision === expectedDraftRevision;
  }

  private async chooseConversation(item: ConversationSummary): Promise<void> {
    this.chatFollowUpSequence += 1;
    this.stopPolling();
    try {
      await this.flushDraft();
    } catch (error) {
      this.setError('当前草稿未保存，暂不切换会话');
      return;
    }
    this.stopReadAloud();
    this.composingNewChat = false;
    this.showConversationList = false;
    this.chatInputFocused = false;
    this.chatFollowLatest = true;
    this.selectedConversationId = item.id;
    this.draftRevision += 1;
    this.draft = '';
    this.loadedDraftIdentity = '';
    this.chatStatus = undefined;
    this.messages = [];
    this.chatHandoffs = [];
    this.messageCursor = '';
    this.hasMoreMessages = false;
    this.followChatLatest();
    await this.restoreDraft(item.id);
    await this.refreshConversation();
  }

  private async refreshModelChoices(): Promise<void> {
    this.modelChoices = await this.v2.chatModels();
    if (this.modelChoices.length > 0 && this.modelChoices.indexOf(this.model) < 0) {
      this.model = this.modelChoices[0];
    }
  }

  private async refreshConversation(
    quiet: boolean = false,
    expectedConversationId: string = this.selectedConversationId,
    expectedEpoch: number = this.pageEpoch,
    followUpSequence: number = -1
  ): Promise<void> {
    const id: string = expectedConversationId;
    if (id.length === 0 || !this.chatSessionCurrent(expectedEpoch, id, followUpSequence)) {
      return;
    }
    try {
      const status: ChatStatus = await this.v2.chatStatus(id);
      if (!this.chatSessionCurrent(expectedEpoch, id, followUpSequence)) {
        return;
      }
      this.chatStatus = status;
      if (status.keyState !== undefined) { this.keyState = status.keyState; }
      this.followChatLatest();
      const outcome: ChatLoadOutcome = await this.loadMessages(true, quiet, id, expectedEpoch, followUpSequence);
      if (!this.chatSessionCurrent(expectedEpoch, id, followUpSequence)) {
        return;
      }
      const sequence: number = followUpSequence >= 0 ? followUpSequence : this.chatFollowUpSequence;
      if (this.chatErrorState(status.state)) {
        this.stopPolling();
        this.setError(this.chatTerminalError(status));
      } else if (status.state.trim().toUpperCase() === 'STREAMING') {
        this.startPolling(id, sequence);
      } else if (outcome === 'transient-failed') {
        // The request is terminal, but the history read is not. Keep the
        // bounded status/history follow-up alive for a one-off network loss.
        this.startPolling(id, sequence);
      } else {
        this.stopPolling();
      }
    } catch (error) {
      if (this.chatSessionCurrent(expectedEpoch, id, followUpSequence) && !quiet) {
        this.recordError(error, '消息状态暂不可用');
      }
    }
  }

  private async newConversation(): Promise<void> {
    this.chatFollowUpSequence += 1;
    this.stopPolling();
    try {
      await this.flushDraft();
    } catch (error) {
      this.setError('当前草稿未保存，暂不新建会话');
      return;
    }
    this.stopReadAloud();
    this.composingNewChat = true;
    this.showConversationList = false;
    this.chatInputFocused = false;
    this.chatFollowLatest = true;
    this.selectedConversationId = '';
    this.draftRevision += 1;
    this.draft = '';
    this.loadedDraftIdentity = '';
    this.chatStatus = undefined;
    this.messages = [];
    this.chatHandoffs = [];
    this.messageCursor = '';
    this.followChatLatest();
    await this.restoreDraft(NEW_DRAFT_CONVERSATION_ID);
  }

  private async pauseAlerts(hours: number): Promise<void> {
    try {
      this.inboxPausedUntil = await this.v2.pauseInbox(hours);
      this.setNotice(hours > 0 ? '推送已静音，提醒仍保存在收件箱' : '推送已恢复');
    } catch (error) {
      this.recordError(error, '提醒设置未保存');
    }
  }

  private async saveKey(): Promise<void> {
    if (this.dsKey.trim().length === 0 || this.loading || !this.assistantAuthorized()) {
      if (!this.assistantAuthorized()) {
        this.setError('当前设备是只读配对，请先使用 assistant 配对码；原 v1 配对仍保留');
      }
      return;
    }
    this.loading = true;
    try {
      await this.v2.saveDeepSeekKey(this.dsKey);
      this.dsKey = '';
      this.keyState = '已验证';
      this.setNotice('DeepSeek Key 已验证并保存');
      try {
        await this.refreshModelChoices();
      } catch (error) {
        this.recordError(error, 'Key 已保存，模型列表暂时无法刷新');
      }
    } catch (error) {
      this.setError(error instanceof MobileV2ClientError ? error.message : 'Key 设置失败');
    } finally {
      this.loading = false;
    }
  }

  private async sendMessage(): Promise<void> {
    if (this.draft.trim().length === 0 || this.loading || this.chatSending || !this.assistantAuthorized()) {
      if (!this.assistantAuthorized()) {
        this.setError('当前设备未获助理授权，不能发送消息');
      }
      return;
    }
    const draftToSend: string = this.draft;
    const scope: string = this.draftScope();
    const sourceConversationId: string = this.draftConversationKey();
    const sendEpoch: number = this.pageEpoch;
    const followUpSequence: number = this.chatFollowUpSequence + 1;
    this.chatFollowUpSequence = followUpSequence;
    this.chatRetryDraft = draftToSend;
    this.chatSending = true;
    this.loading = true;
    let result: ChatSendResult | undefined = undefined;
    try {
      result = await this.v2.sendChat(
        draftToSend,
        this.selectedConversationId,
        this.model
      );
    } catch (error) {
      this.setError(error instanceof MobileV2ClientError ? error.message : '消息发送失败');
      this.chatSending = false;
      this.loading = false;
      return;
    }
    this.chatSending = false;
    this.loading = false;

    // The server has accepted the request. Everything below is best-effort
    // follow-up and must not turn a successful POST into "send failed".
    if (result === undefined || !this.sendSessionCurrent(sendEpoch, followUpSequence)) {
      return;
    }
    const conversationId: string = result.conversationId.trim();
    this.clearDraftSaveTimer();
    this.draftRevision += 1;
    this.draft = '';
    const cleanupDraftRevision: number = this.draftRevision;
    if (conversationId.length > 0) {
      this.selectedConversationId = conversationId;
    }
    this.loadedDraftIdentity = this.draftIdentity(scope, this.draftConversationKey());
    this.composingNewChat = false;
    this.chatStatus = {
      partialText: '',
      state: result.state.length > 0 ? result.state : 'ACCEPTED',
      requestId: result.requestId,
      conversationId: conversationId,
      cursor: result.cursor,
      model: this.model,
      detail: '',
      updatedAt: ''
    };
    this.followChatLatest();
    if (conversationId.length > 0) {
      this.startPolling(conversationId, followUpSequence);
    }
    this.setNotice(result.ticketCleanupPending === true
      ? '消息已受理，回复跟进中（发送票据待清理）'
      : '消息已受理，回复跟进中');

    try {
      const cleared: boolean = await this.clearDraftAfterSend(
        scope,
        sourceConversationId,
        conversationId,
        cleanupDraftRevision
      );
      if (!cleared && this.sendSessionCurrent(sendEpoch, followUpSequence)) {
        // A new draft arrived while the accepted send was being cleaned up.
        this.setNotice('消息已受理，回复跟进中');
      }
    } catch (error) {
      if (this.sendSessionCurrent(sendEpoch, followUpSequence) && this.draftRevision === cleanupDraftRevision) {
        this.setNotice('消息已受理，回复跟进中（本机草稿清理待重试）');
      }
    }
    if (!this.sendSessionCurrent(sendEpoch, followUpSequence)) {
      return;
    }
    await this.refreshConversation(true, conversationId, sendEpoch, followUpSequence);
    if (!this.sendSessionCurrent(sendEpoch, followUpSequence)) {
      return;
    }
    try {
      const conversations: Array<ConversationSummary> = await this.v2.conversations();
      if (this.sendSessionCurrent(sendEpoch, followUpSequence)) {
        this.conversations = conversations;
      }
    } catch (error) {
      // The accepted send and its polling are independent of list refresh.
    }
  }

  private async retryChat(): Promise<void> {
    if (this.chatRetryDraft.trim().length === 0 || this.draft.trim().length > 0 ||
        this.loading || this.chatSending || !this.assistantAuthorized()) {
      return;
    }
    this.setDraft(this.chatRetryDraft);
    await this.sendMessage();
  }

  private async stopMessage(): Promise<void> {
    if (this.chatStatus === undefined || this.chatStatus.state !== 'STREAMING' ||
        this.chatStatus.conversationId !== this.selectedConversationId || this.loading) {
      return;
    }
    this.loading = true;
    try {
      await this.v2.stopChat(this.chatStatus.requestId);
      this.setNotice('已向服务端提交停止请求，状态以回读结果为准');
      await this.refreshConversation();
    } catch (error) {
      this.setError(error instanceof MobileV2ClientError ? error.message : '停止请求失败');
    } finally {
      this.loading = false;
    }
  }

  private async registerTarget(): Promise<void> {
    if (this.loading || !this.assistantAuthorized()) {
      this.setError('当前设备未获 assistant 授权，不能注册桌面目标');
      return;
    }
    this.loading = true;
    try {
      await this.v2.registerTarget(this.targetKind, this.targetThreadId, this.targetAlias);
      this.targetThreadId = '';
      this.targetAlias = '';
      this.setNotice('对话已添加，请选择 DeepSeek 可以怎样使用它');
      this.targets = await this.v2.targets();
    } catch (error) {
      this.setError(error instanceof MobileV2ClientError ? error.message : '目标注册失败');
    } finally {
      this.loading = false;
    }
  }

  private async grantTarget(target: TargetSummary, allowAuto: boolean): Promise<void> {
    if (this.loading || !this.assistantAuthorized()) {
      this.setError('当前设备未获 assistant 授权，不能授权桌面目标');
      return;
    }
    this.loading = true;
    try {
      const grant: TargetGrant = await this.v2.grantTarget(target.targetId, allowAuto);
      this.peerToken = grant.peerToken;
      this.revealPeerToken = false;
      this.setNotice(allowAuto ? 'DeepSeek 可直接联系这个对话' : '联系这个对话前将提醒你确认');
      this.targets = await this.v2.targets();
    } catch (error) {
      this.setError(error instanceof MobileV2ClientError ? error.message : '目标授权失败');
    } finally {
      this.loading = false;
    }
  }

  private async revokeTarget(target: TargetSummary): Promise<void> {
    if (this.loading || !this.assistantAuthorized()) {
      this.setError('当前设备未获 assistant 授权，不能撤销桌面目标');
      return;
    }
    this.loading = true;
    try {
      await this.v2.revokeTarget(target.targetId);
      this.peerToken = '';
      this.setNotice('目标授权已撤销');
      this.targets = await this.v2.targets();
    } catch (error) {
      this.setError(error instanceof MobileV2ClientError ? error.message : '目标撤销失败');
    } finally {
      this.loading = false;
    }
  }

  private targetLabel(targetId: string): string {
    for (let index: number = 0; index < this.targets.length; index += 1) {
      if (this.targets[index].targetId === targetId) {
        return this.targets[index].alias;
      }
    }
    return targetId.length > 0 ? targetId : '未声明目标';
  }

  private targetsForKind(kind: string): Array<TargetSummary> {
    const result: Array<TargetSummary> = [];
    this.targets.forEach((item: TargetSummary) => {
      if (item.kind === kind) {
        result.push(item);
      }
    });
    return result;
  }

  private async decideDelivery(item: DeliverySummary, approve: boolean): Promise<void> {
    if (this.loading || !this.assistantAuthorized()) {
      this.setError('当前设备未获 assistant 授权，不能审批投递');
      return;
    }
    this.loading = true;
    try {
      await this.v2.decideDelivery(item.requestId, approve);
      this.focusedDelivery = undefined;
      this.setNotice(approve ? '已同意，DeepSeek 可以继续协作' : '已取消这次协作');
    } catch (error) {
      this.setError(error instanceof MobileV2ClientError ? error.message : '投递审批未完成');
    } finally {
      this.loading = false;
    }
  }

  private pollingCurrent(generation: number, conversationId: string, epoch: number, followUpSequence: number): boolean {
    return this.polling && this.pollGeneration === generation && this.pollConversationId === conversationId &&
      this.pollPageEpoch === epoch && this.chatSessionCurrent(epoch, conversationId, followUpSequence);
  }

  private schedulePoll(generation: number, conversationId: string, epoch: number, followUpSequence: number,
    delay: number): void {
    if (!this.pollingCurrent(generation, conversationId, epoch, followUpSequence)) {
      return;
    }
    if (this.pollTimer !== 0) {
      clearTimeout(this.pollTimer);
    }
    this.pollTimer = setTimeout(() => this.pollChat(generation, conversationId, epoch, followUpSequence), delay);
  }

  private startPolling(
    conversationId: string = this.selectedConversationId,
    followUpSequence: number = this.chatFollowUpSequence
  ): void {
    this.stopPolling();
    const id: string = conversationId.trim();
    const epoch: number = this.pageEpoch;
    if (id.length === 0 || !this.chatSessionCurrent(epoch, id, followUpSequence)) {
      return;
    }
    this.polling = true;
    this.pollConversationId = id;
    this.pollPageEpoch = epoch;
    this.pollFollowUpSequence = followUpSequence;
    this.pollRetryCount = 0;
    const generation: number = this.pollGeneration;
    this.pollTimer = setTimeout(() => this.pollChat(generation, id, epoch, followUpSequence), 1200);
  }

  private stopPolling(): void {
    this.pollGeneration += 1;
    this.polling = false;
    if (this.pollTimer !== 0) {
      clearTimeout(this.pollTimer);
      this.pollTimer = 0;
    }
    this.pollConversationId = '';
    this.pollPageEpoch = -1;
    this.pollFollowUpSequence = -1;
    this.pollRetryCount = 0;
  }

  private async pollChat(
    generation: number,
    conversationId: string,
    epoch: number,
    followUpSequence: number
  ): Promise<void> {
    if (!this.pollingCurrent(generation, conversationId, epoch, followUpSequence)) {
      return;
    }
    this.pollTimer = 0;
    try {
      const status: ChatStatus = await this.v2.chatStatus(conversationId);
      if (!this.pollingCurrent(generation, conversationId, epoch, followUpSequence)) {
        return;
      }
      this.chatStatus = status;
      if (status.keyState !== undefined) { this.keyState = status.keyState; }
      this.followChatLatest();
      const normalizedState: string = status.state.trim().toUpperCase();
      if (this.chatErrorState(normalizedState)) {
        // Keep the service-side terminal error visible even if the first
        // history read is interrupted; retry the history read without ever
        // treating this accepted request as a send failure.
        this.setError(this.chatTerminalError(status));
        const outcome: ChatLoadOutcome = await this.loadMessages(true, true, conversationId, epoch, followUpSequence);
        if (!this.pollingCurrent(generation, conversationId, epoch, followUpSequence)) {
          return;
        }
        if (outcome === 'loaded') {
          this.stopPolling();
          this.setError(this.chatTerminalError(status));
          return;
        }
        if (outcome === 'failed') {
          this.stopPolling();
          return;
        }
        this.pollRetryCount = Math.min(4, this.pollRetryCount + 1);
        this.schedulePoll(
          generation,
          conversationId,
          epoch,
          followUpSequence,
          this.pollRetryDelay(this.pollRetryCount)
        );
        return;
      }
      if (normalizedState !== 'STREAMING') {
        // A completed status is not enough: the assistant message still has
        // to be read back successfully before polling can stop.
        const outcome: ChatLoadOutcome = await this.loadMessages(true, true, conversationId, epoch, followUpSequence);
        if (!this.pollingCurrent(generation, conversationId, epoch, followUpSequence)) {
          return;
        }
        if (outcome === 'loaded') {
          this.stopPolling();
          return;
        }
        if (outcome === 'failed') {
          this.stopPolling();
          return;
        }
        this.pollRetryCount = Math.min(4, this.pollRetryCount + 1);
        this.setNotice(CHAT_RECONNECT_NOTICE);
        this.schedulePoll(
          generation,
          conversationId,
          epoch,
          followUpSequence,
          this.pollRetryDelay(this.pollRetryCount)
        );
        return;
      }
      // Only reset the retry budget after a successful status read that still
      // leaves the request streamable. A terminal status may still need a
      // retried history read, so its backoff is intentionally preserved.
      this.pollRetryCount = 0;
      if (this.message === CHAT_RECONNECT_NOTICE) {
        this.setNotice('正在跟进回复');
      }
      this.schedulePoll(generation, conversationId, epoch, followUpSequence, 1500);
    } catch (error) {
      if (!this.pollingCurrent(generation, conversationId, epoch, followUpSequence)) {
        return;
      }
      if (this.transientChatError(error as Error)) {
        this.pollRetryCount = Math.min(4, this.pollRetryCount + 1);
        this.setNotice(CHAT_RECONNECT_NOTICE);
        this.schedulePoll(
          generation,
          conversationId,
          epoch,
          followUpSequence,
          this.pollRetryDelay(this.pollRetryCount)
        );
        return;
      }
      this.stopPolling();
      if (this.chatSessionCurrent(epoch, conversationId, followUpSequence)) {
        this.recordError(error, '消息状态暂不可用');
      }
    }
  }

  private async disconnect(): Promise<void> {
    // Invalidate in-flight send/status work before awaiting local cleanup.
    this.pageEpoch += 1;
    this.chatFollowUpSequence += 1;
    this.stopPolling();
    this.stopReadAloud();
    this.closeOverviewDetails();
    try {
      await this.flushDraft();
    } catch (error) {
      this.setError('本机草稿未能保存，仍将断开连接');
    }
    try {
      await this.v1.clearCredentials();
      this.v2.clearCredentials();
      this.pageEpoch += 1;
      this.refreshingPage = -1;
      this.loading = false;
      this.paired = false;
      this.host = '';
      this.code = '';
      this.overview = undefined;
      this.capabilities = undefined;
      this.dsKey = '';
      this.keyState = '';
      this.monitor = undefined;
      this.inboxItems = [];
      this.inboxSubscriptions = [];
      this.inboxUpdatedAt = '';
      this.inboxPausedUntil = '';
      this.experimentTemplates = [];
      this.experimentQueue = [];
      this.chatStatus = undefined;
      this.conversations = [];
      this.chatSending = false;
      this.chatFollowLatest = true;
      this.showConversationList = false;
      this.chatRetryDraft = '';
      this.modelChoices = [];
      this.model = '';
      this.draftRevision += 1;
      this.draft = '';
      this.clearDraftSaveTimer();
      this.loadedDraftIdentity = '';
      this.speakingMessageId = '';
      this.targets = [];
      this.focusedDelivery = undefined;
      this.showTargetSettings = false;
      this.messages = [];
      this.chatHandoffs = [];
      this.selectedConversationId = '';
      this.peerToken = '';
      this.setNotice('已断开连接');
      this.scheduleLiveRefresh(this.pageEpoch, 5000);
    } catch (error) {
      this.setError(error instanceof MobileClientError ? error.message : '凭据清理失败');
    }
  }

  private recordError(error: Error, fallback: string): void {
    if (error instanceof MobileClientError || error instanceof MobileV2ClientError) {
      this.setError(error.message);
    } else {
      this.setError(fallback);
    }
  }

  private setError(value: string): void {
    clearTimeout(this.noticeTimer);
    this.message = value;
    this.messageIsError = true;
  }

  private setNotice(value: string): void {
    clearTimeout(this.noticeTimer);
    this.message = value;
    this.messageIsError = false;
    if (value.length > 0) {
      this.noticeTimer = setTimeout(() => {
        if (this.message === value && !this.messageIsError) {
          this.message = '';
        }
      }, NOTICE_DISMISS_MS);
    }
  }

  private dismissMessage(): void {
    clearTimeout(this.noticeTimer);
    this.message = '';
    this.messageIsError = false;
  }

  /**
   * Ask before an action that revokes access, deletes data or cancels work.
   * Nothing is sent until the user taps the destructive button.
   */
  private confirmThen(title: string, message: string, confirmLabel: string, action: () => void): void {
    this.getUIContext().showAlertDialog({
      title: title,
      message: message,
      autoCancel: true,
      alignment: DialogAlignment.Center,
      primaryButton: { value: '取消', action: (): void => {} },
      secondaryButton: { value: confirmLabel, fontColor: this.colors().danger, action: (): void => action() }
    });
  }

  private themeMode(): ThemeMode {
    return resolvedThemeMode(this.themePreference, this.systemThemeMode);
  }

  private unreadInboxCount(): number {
    return this.inboxItems.filter((item: InboxItem) => item.readAt.length === 0).length;
  }

  private async pullToRefresh(): Promise<void> {
    try {
      if (this.activeTab === 'inbox') {
        await this.refreshInbox();
      } else if (this.activeTab === 'device') {
        await this.refreshMonitor();
      } else if (this.activeTab === 'experiment') {
        await this.refreshMonitor();
        if (this.experimentControlsOpen) {
          await this.refreshExperiments();
        }
      } else {
        await this.refreshAll();
      }
    } finally {
      this.pullRefreshing = false;
    }
  }

  private toggleMessageDetails(messageId: string): void {
    this.expandedMessageId = this.expandedMessageId === messageId ? '' : messageId;
  }

  private messageDetailsVisible(item: ChatMessage): boolean {
    return this.expandedMessageId === item.id || this.speakingMessageId === item.id;
  }

  private async toggleReadAloud(item: ChatMessage): Promise<void> {
    if (!this.ttsAvailable || item.content.trim().length === 0) {
      return;
    }
    if (this.speakingMessageId === item.id) {
      this.stopReadAloud();
      return;
    }
    this.stopReadAloud();
    this.speakingMessageId = item.id;
    const listener: LocalTtsListener = {
      onFinished: (): void => {
        if (this.speakingMessageId === item.id) {
          this.speakingMessageId = '';
        }
      },
      onError: (reason: string): void => {
        if (this.speakingMessageId === item.id) {
          this.speakingMessageId = '';
          this.ttsAvailable = false;
          this.setError(reason.length > 0 ? '本机暂不支持离线朗读' : '本机离线朗读失败');
        }
      }
    };
    try {
      await this.tts.speak(item.content, listener);
    } catch (error) {
      if (this.speakingMessageId === item.id) {
        this.speakingMessageId = '';
        this.ttsAvailable = false;
        this.setError('本机暂不支持离线朗读');
      }
    }
  }

  private stopReadAloud(): void {
    this.tts.stop();
    this.speakingMessageId = '';
  }

  private releaseReadAloud(): void {
    this.tts.release();
    this.speakingMessageId = '';
  }

  private async openAssistantPrompt(prompt: string = '结合电脑的最新采样，告诉我训练预计几点结束，以及现在有什么需要处理。'): Promise<void> {
    this.activeTab = 'assistant';
    await this.newConversation();
    if (this.draft.length === 0) {
      this.setDraft(prompt);
    }
  }

  private assistantAuthorized(): boolean {
    return this.capabilities !== undefined && this.capabilities.assistant;
  }

  private async openDesktopSearch(): Promise<void> {
    this.showConversationList = false;
    this.activeTab = 'assistant';
    if (this.draft.length > 0) return;
    const scope: string = this.draftScope();
    const key: string = this.draftConversationKey();
    const revision: number = this.draftRevision;
    if (!scope) return;
    try {
      const saved: string = await this.draftStore.load(scope, key);
      if (!this.appHidden && this.activeTab === 'assistant' && this.draftIdentity() === this.draftIdentity(scope, key) &&
        this.draftRevision === revision && this.draft.length === 0 && saved.length === 0) {
        this.setDraft('请查找电脑已共享的 Claude 和 Codex 对话中提到「验证集划分」的记录。');
      }
    } catch (error) {
      if (this.activeTab === 'assistant' && this.draftIdentity() === this.draftIdentity(scope, key)) {
        this.setError('暂时无法读取本机草稿，可手动输入检索问题。');
      }
    }
  }

  private openOverviewDetails(item: DashboardItem): void {
    if (this.appHidden || isConcealedOverviewItem(item)) {
      return;
    }
    this.overviewDetailItem = item;
  }

  private closeOverviewDetails(): void {
    this.overviewDetailItem = undefined;
  }

  @Builder
  private overviewDetailsCover(): void {
    if (this.overviewDetailItem !== undefined) {
      OverviewDetailsPanel({
        item: this.overviewDetailItem,
        category: this.overviewDetailItem.category,
        palette: this.colors(),
        onClose: (): void => this.closeOverviewDetails()
      });
    }
  }

  private statusText(value: string): string {
    return value.length > 0 ? stateLabel(value) : '未报告';
  }

  private statusTone(value: string): string {
    return toneForeground(toneOf(value), this.colors());
  }

  @Builder
  private pushBannerView(): void {
    if (this.pushBanner.length > 0) {
      Row({ space: 8 }) {
        Circle({ width: 7, height: 7 }).fill(this.colors().accent)
        Text(this.pushBanner).fontSize(11).fontColor(this.colors().textPrimary).layoutWeight(1)
        Button('查看收件箱', { type: ButtonType.Capsule })
          .fontSize(TypeScale.caption).fontColor(this.colors().pageBackground).backgroundColor(this.colors().accent)
          .onClick(() => {
            this.activeTab = 'inbox';
            this.pushBanner = '';
          })
      }
      .width('100%').padding(9).backgroundColor(this.colors().accentSoft).borderRadius(9)
    }
  }

  @Builder
  private statusBanner(): void {
    if (this.message.length > 0) {
      Row({ space: 8 }) {
        SymbolGlyph(this.messageIsError ? $r('sys.symbol.exclamationmark_circle') : $r('sys.symbol.checkmark_circle_fill'))
          .fontSize(16).fontColor([this.messageIsError ? this.colors().danger : this.colors().teal])
        Text(this.message)
          .fontSize(TypeScale.callout)
          .fontColor(this.messageIsError ? this.colors().danger : this.colors().teal)
          .maxLines(3)
          .textOverflow({ overflow: TextOverflow.Ellipsis })
          .layoutWeight(1)
        Button({ type: ButtonType.Circle }) {
          SymbolGlyph($r('sys.symbol.xmark')).fontSize(14)
            .fontColor([this.messageIsError ? this.colors().danger : this.colors().teal])
        }.width(32).height(32).backgroundColor(Color.Transparent).accessibilityText('关闭提示')
        .onClick(() => this.dismissMessage())
      }
      .width('100%')
      .padding({ left: Space.md, right: Space.xxs, top: Space.xxs, bottom: Space.xxs })
      .constraintSize({ minHeight: 40 })
      .backgroundColor(this.messageIsError ? this.colors().dangerSoft : this.colors().tealSoft)
      .borderRadius(Radius.control)
      .transition(TransitionEffect.OPACITY.animation({ duration: 180 }))
    }
  }

  @Builder
  private toolbarAction(icon: Resource, label: string, action: () => void, enabled: boolean = true): void {
    Button({ type: ButtonType.Circle }) {
      SymbolGlyph(icon).fontSize(20).fontColor([this.colors().textSecondary])
    }
    .width(44).height(44).padding(0).backgroundColor(this.colors().panelRaised)
    .enabled(enabled).accessibilityText(label).onClick(action)
  }

  private connectionHealthy(): boolean {
    return !(this.messageIsError && this.message.length > 0) && (this.monitor === undefined || !this.monitor.cache.stale);
  }

  private connectionLine(): string {
    if (this.loading) {
      return '正在同步…';
    }
    const synced: string = friendlyTime(this.lastSyncedAt || (this.overview?.updatedAt ?? ''));
    const access: string = this.assistantAuthorized() ? '助理权限' : '只读连接';
    return synced.length > 0 ? access + ' · ' + synced + ' 同步' : access;
  }

  @Builder
  private header(): void {
    Column({ space: 8 }) {
      Row({ space: 10 }) {
        if (this.activeTab === 'settings') {
          this.toolbarAction($r('sys.symbol.chevron_left'), '返回', () => { this.activeTab = this.settingsReturnTab; })
        } else {
          Image($r('app.media.labops_icon')).width(36).height(36).borderRadius(10)
        }
        Column({ space: 1 }) {
          Text(tabTitle(this.activeTab))
            .fontSize(TypeScale.title2).fontWeight(FontWeight.Bold).fontColor(this.colors().textPrimary)
          Row({ space: 5 }) {
            if (this.loading) {
              LoadingProgress().width(12).height(12).color(this.colors().textMuted)
            } else {
              Circle({ width: 6, height: 6 }).fill(this.connectionHealthy() ? this.colors().teal : this.colors().warning)
            }
            Text(this.connectionLine()).fontSize(TypeScale.footnote).fontColor(this.colors().textMuted)
              .maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis })
          }
        }.alignItems(HorizontalAlign.Start).layoutWeight(1)
        this.toolbarAction($r('sys.symbol.arrow_clockwise'), this.loading ? '正在刷新' : '刷新', () => {
          if (this.activeTab === 'inbox') {
            this.refreshInbox();
          } else {
            this.refreshAll();
          }
        }, !this.loading)
        if (this.activeTab !== 'settings') {
          this.toolbarAction($r('sys.symbol.gearshape'), '设置', () => {
            this.settingsReturnTab = this.activeTab;
            this.activeTab = 'settings';
          })
        }
      }.width('100%')
      this.pushBannerView()
      this.statusBanner()
    }
    .width('100%').padding({ left: 18, right: 18, top: 10, bottom: 10 })
  }

  @Builder
  private pairingView(): void {
    Scroll() {
      Column({ space: 14 }) {
        Row({ space: 10 }) {
          Image($r('app.media.labops_icon')).width(42).height(42).borderRadius(12)
          Column({ space: 3 }) {
            Text('Labops')
              .fontSize(22)
              .fontWeight(FontWeight.Bold)
              .fontColor(this.colors().textPrimary)
            Text('个人实验助理')
              .fontSize(12)
              .fontColor(this.colors().textSecondary)
          }
          .alignItems(HorizontalAlign.Start)
        }
        .width('100%')

        Text('连接你的电脑')
          .fontSize(28)
          .fontWeight(FontWeight.Bold)
          .fontColor(this.colors().textPrimary)
          .width('100%')
        Text('使用电脑上生成的一次性配对码，查看实验进度、预计结束时间，或把工作交给助理。')
          .fontSize(13)
          .fontColor(this.colors().textSecondary)
          .lineHeight(20)
          .width('100%')

        Column({ space: 10 }) {
          Text('电脑服务地址').fontSize(12).fontColor(this.colors().textSecondary).width('100%')
          TextInput({ placeholder: 'https://你的私网主机:8443', text: this.host })
            .height(48)
            .fontSize(15)
            .fontColor(this.colors().textPrimary)
            .type(InputType.Normal)
            .onChange((value: string) => this.host = value)
            .backgroundColor(this.colors().panelBackground)
            .border({ width: 1, color: this.colors().border })
            .borderRadius(10)
          Text('一次性配对码').fontSize(12).fontColor(this.colors().textSecondary).width('100%')
          TextInput({ placeholder: '输入电脑上显示的配对码', text: this.code })
            .height(48)
            .fontSize(15)
            .fontColor(this.colors().textPrimary)
            .type(InputType.Password)
            .onChange((value: string) => this.code = value)
            .backgroundColor(this.colors().panelBackground)
            .border({ width: 1, color: this.colors().border })
            .borderRadius(10)
          Button(this.loading ? '正在连接…' : '连接电脑', { type: ButtonType.Capsule })
            .width('100%')
            .height(48)
            .fontSize(15)
            .fontColor(this.colors().pageBackground)
            .backgroundColor(this.colors().accent)
            .enabled(!this.loading && !this.bootstrapping && !this.appHidden)
            .onClick(() => this.pair())
        }
        .width('100%')
        .padding(15)
        .backgroundColor(this.colors().panelBackground)
        .border({ width: 1, color: this.colors().border })
        .borderRadius(14)
        this.statusBanner()
        Button('预览离线概览', { type: ButtonType.Capsule })
          .fontSize(13).fontColor(this.colors().accent).backgroundColor(this.colors().accentSoft)
          .enabled(!this.loading && !this.bootstrapping)
          .onClick(() => {
            this.getUIContext().getRouter().pushUrl({ url: 'pages/Index', params: { demo: true } })
              .catch(() => this.setError('离线概览打开失败，请返回重试'));
          })
      }
      .width('100%')
      .padding({ left: 16, right: 16, top: 34, bottom: 30 })
    }
    .scrollBar(BarState.Off)
    .layoutWeight(1)
  }

  @Builder
  private navButton(tab: V2Tab, icon: Resource, label: string, badge: number = 0): void {
    Button({ type: ButtonType.Normal }) {
      Column({ space: 3 }) {
        Badge({
          count: badge,
          maxCount: 99,
          position: BadgePosition.RightTop,
          style: { badgeSize: 15, fontSize: 9, badgeColor: this.colors().danger, color: Color.White }
        }) {
          Row() {
            SymbolGlyph(icon).fontSize(20)
              .fontColor([this.activeTab === tab ? this.colors().teal : this.colors().textSecondary])
          }.width(49).height(26).justifyContent(FlexAlign.Center)
            .backgroundColor(this.activeTab === tab ? this.colors().tealSoft : Color.Transparent).borderRadius(13)
        }
        Text(label).fontSize(11).fontWeight(this.activeTab === tab ? FontWeight.Bold : FontWeight.Regular)
          .fontColor(this.activeTab === tab ? this.colors().teal : this.colors().textSecondary)
      }.justifyContent(FlexAlign.Center)
    }
    .layoutWeight(1).height(52).padding(0).borderRadius(12).backgroundColor(Color.Transparent)
    .accessibilityText(label + (badge > 0 ? '，' + String(badge) + ' 条未读' : '') + (this.activeTab === tab ? '，已选中' : ''))
    .onClick(() => this.activeTab = tab)
  }

  @Builder
  private navigationBar(): void {
    Row() {
      this.navButton('overview', $r('sys.symbol.square_grid_2x2'), '概览')
      this.navButton('assistant', $r('sys.symbol.ellipsis_bubble'), '助理')
      this.navButton('experiment', $r('sys.symbol.waveform'), '实验')
      this.navButton('device', $r('sys.symbol.desktop'), '设备')
      this.navButton('inbox', $r('sys.symbol.envelope'), '收件箱', this.unreadInboxCount())
    }
    .width('100%').padding({ left: 8, right: 8, top: 3, bottom: 4 })
    .backgroundColor(this.colors().panelBackground).border({ width: { top: 1 }, color: this.colors().border })
  }

  @Builder
  private sectionTitle(title: string, detail: string): void {
    Row({ space: 8 }) {
      Text(title).fontSize(19).fontWeight(FontWeight.Bold).fontColor(this.colors().textPrimary).layoutWeight(1)
      if (detail.length > 0) {
        Text(detail).fontSize(12).fontColor(this.colors().textMuted)
          .constraintSize({ maxWidth: '60%' }).maxLines(2).textOverflow({ overflow: TextOverflow.Ellipsis })
      }
    }.width('100%')
  }

  @Builder
  private stateChip(value: string): void {
    StatusChip({ value: value, themeMode: this.themeMode() })
  }


  private activeRuns(): Array<RunTelemetry> {
    if (this.monitor === undefined) {
      return [];
    }
    return this.monitor.runs.filter((run: RunTelemetry) => ['RUNNING','ACTIVE','STARTING'].includes(run.state.toUpperCase()));
  }

  private privateFallbackRuns(): Array<RunTelemetry> {
    if (this.overview === undefined) {
      return [];
    }
    const result: Array<RunTelemetry> = [];
    for (let index: number = 0; index < this.overview.runs.length && result.length < 100; index += 1) {
      const item: OverviewItem = this.overview.runs[index];
      const run: RunTelemetry | undefined = fallbackRun(item);
      if (run !== undefined) {
        result.push(run);
      }
    }
    return result;
  }

  private observationRuns(): Array<RunTelemetry> {
    const result: Array<RunTelemetry> = [];
    if (this.monitor !== undefined) {
      this.monitor.runs.forEach((run: RunTelemetry) => result.push(run));
    }
    this.privateFallbackRuns().forEach((run: RunTelemetry) => result.push(run));
    return result.filter((run: RunTelemetry) => !this.isConcealedOverviewRun(run));
  }

  private currentObservationRuns(): Array<RunTelemetry> {
    return this.observationRuns().filter((run: RunTelemetry) =>
      ['RUNNING', 'ACTIVE', 'STARTING'].indexOf(run.state.trim().toUpperCase()) >= 0);
  }

  private historyObservationRuns(): Array<RunTelemetry> {
    return this.observationRuns().filter((run: RunTelemetry) =>
      ['RUNNING', 'ACTIVE', 'STARTING'].indexOf(run.state.trim().toUpperCase()) < 0);
  }

  private runProgressPercent(run: RunTelemetry): number {
    const steps: number = measuredPercent(run.step, run.totalSteps);
    if (steps >= 0) return steps;
    const epochs: number = measuredPercent(run.epoch, run.totalEpochs);
    if (epochs >= 0) return epochs;
    return run.progressSummary ? measuredPercent(run.progressSummary.phaseCompleted, run.progressSummary.phaseTotal) : -1;
  }

  private runProgressText(run: RunTelemetry): string {
    if (measuredPercent(run.step, run.totalSteps) >= 0) {
      return 'Step ' + String(run.step) + ' / ' + String(run.totalSteps);
    }
    if (measuredPercent(run.epoch, run.totalEpochs) >= 0) {
      return 'Epoch ' + String(run.epoch) + ' / ' + String(run.totalEpochs);
    }
    if (run.progressSummary && measuredPercent(run.progressSummary.phaseCompleted, run.progressSummary.phaseTotal) >= 0) {
      return String(run.progressSummary.phaseCompleted) + ' / ' + String(run.progressSummary.phaseTotal);
    }
    if (Number.isFinite(run.epoch) && run.epoch >= 0) return 'Epoch ' + String(run.epoch);
    if (Number.isFinite(run.step) && run.step >= 0) return 'Step ' + String(run.step);
    return '尚未上报';
  }

  private forecastSnapshot(run: RunTelemetry, generatedAt: string): string {
    return run.privateFallback ? (this.overview?.updatedAt || generatedAt) : generatedAt;
  }

  private runCardKey(run: RunTelemetry, generatedAt: string): string {
    const snapshot: string = this.forecastSnapshot(run, generatedAt);
    return run.source + '|' + run.id + '|' + run.updatedAt + '|' + run.state + '|' + run.phase + '|' +
      this.runProgressText(run) + '|' + (run.freshness?.state ?? '') + '|' + snapshot.slice(0, 10) +
      '|' + JSON.stringify(runForecastRows(run, snapshot));
  }

  private runEtaText(run: RunTelemetry, generatedAt: string): string {
    const snapshot: string = this.forecastSnapshot(run, generatedAt);
    const rows: RunForecast[] = runForecastRows(run, snapshot);
    if (run.freshness?.state.toLowerCase() === 'stale') {
      return etaDescription(run.freshness.reason || 'telemetry_stale');
    }
    const complete: RunForecast | undefined = rows.find((row: RunForecast) =>
      row.scope === 'experiment' && row.status.toLowerCase() === 'complete');
    if (complete) {
      const finish: string = finishLabel(complete.estimatedFinishAt, snapshot);
      return finish ? '实验完成于' + finish : '实验已完成';
    }
    const labels: string[] = [];
    rows.forEach((row: RunForecast) => {
      if (forecastAvailable(row)) {
        const finish: string = finishLabel(row.estimatedFinishAt, snapshot);
        labels.push(scopeTitle(row.scope) + ' · ' + forecastValueLabel(row) +
          (finish ? ' · ' + finish : ''));
      }
    });
    if (labels.length > 0) return labels.join('\n');
    const pending: RunForecast | undefined = rows.find((row: RunForecast) => row.scope === 'stage' && row.status !== 'complete') ??
      rows.find((row: RunForecast) => row.scope === 'experiment');
    if (!pending) return '实验用时待估算';
    const note: string = forecastNote(pending, snapshot);
    return scopeTitle(pending.scope) + '待估算' + (note ? ' · ' + note : '');
  }

  private runFreshnessText(run: RunTelemetry): string {
    const at: string = run.freshness?.observedAt || run.updatedAt;
    return at ? '更新于 ' + localDateTime(at) : '';
  }

  @Builder
  private observationRunCard(run: RunTelemetry, snapshot: string): void {
    Column({ space: 15 }) {
      Row({ space: 10 }) {
        Column({ space: 4 }) {
          if (run.project) {
            Text(run.project).fontSize(12).fontWeight(FontWeight.Medium).fontColor(this.colors().teal)
          }
          Text(run.experimentName || run.title).fontSize(22).fontWeight(FontWeight.Bold)
            .fontColor(this.colors().textPrimary).width('100%')
        }.alignItems(HorizontalAlign.Start).layoutWeight(1)
        this.stateChip(run.state)
      }.width('100%').alignItems(VerticalAlign.Top)
      if (run.summary && run.summary !== run.title && run.summary !== run.experimentName &&
        run.summary !== '实验内容未报告' && run.summary !== '运行内容未报告') {
        Text(run.summary).fontSize(13).fontColor(this.colors().textSecondary).width('100%').lineHeight(19)
      }
      Column({ space: 8 }) {
        Row({ space: 10 }) {
          Column({ space: 3 }) {
            Text(run.phase && run.phase !== 'unknown' ? run.phase : '当前进度')
              .fontSize(13).fontWeight(FontWeight.Medium).fontColor(this.colors().textPrimary)
            Text(this.runProgressText(run)).fontSize(12).fontColor(this.colors().textSecondary)
          }.alignItems(HorizontalAlign.Start).layoutWeight(1)
          if (this.runProgressPercent(run) >= 0) {
            Text(String(this.runProgressPercent(run)) + '%').fontSize(26).fontWeight(FontWeight.Bold).fontColor(this.colors().teal)
          }
        }.width('100%')
        if (this.runProgressPercent(run) >= 0) {
          Progress({ value: this.runProgressPercent(run), total: 100, type: ProgressType.Linear })
            .width('100%').color(this.colors().teal).backgroundColor(this.colors().border).style({ strokeWidth: 5 })
        }
      }.width('100%').padding(12).backgroundColor(this.colors().panelMuted).borderRadius(12)
      RunTimingPanel({ rows: runForecastRows(run, snapshot), snapshot: snapshot,
        themeMode: resolvedThemeMode(this.themePreference, this.systemThemeMode) })
    }.width('100%').alignItems(HorizontalAlign.Start).padding(17)
      .backgroundColor(this.colors().panelBackground).borderRadius(19)
  }

  @Builder
  private historyRunRow(run: RunTelemetry, generatedAt: string): void {
    Column({ space: 5 }) {
      Row({ space: 10 }) {
        Column({ space: 3 }) {
          Text(run.experimentName || run.title).fontSize(15).fontWeight(FontWeight.Medium)
            .fontColor(this.colors().textPrimary).maxLines(2).textOverflow({ overflow: TextOverflow.Ellipsis })
          Text([run.project, localDateTime(run.updatedAt).slice(0, 16)].filter((value: string) => value.length > 0).join(' · '))
            .fontSize(12).fontColor(this.colors().textSecondary)
        }.alignItems(HorizontalAlign.Start).layoutWeight(1)
        this.stateChip(run.state)
        SymbolGlyph(this.expandedHistoryRunId === run.id ? $r('sys.symbol.chevron_down') : $r('sys.symbol.chevron_right'))
          .fontSize(13).fontColor([this.colors().textSecondary])
      }.width('100%').constraintSize({ minHeight: 44 })
        .onClick(() => this.expandedHistoryRunId = this.expandedHistoryRunId === run.id ? '' : run.id)
      if (this.expandedHistoryRunId === run.id) {
        Text([run.phase === 'unknown' ? '' : run.phase, this.runProgressText(run)].filter((value: string) => value.length > 0).join(' · '))
          .fontSize(13).fontColor(this.colors().textSecondary).width('100%')
        Text(this.runEtaText(run, generatedAt)).fontSize(13).fontColor(this.colors().textSecondary).width('100%')
      }
    }.width('100%').padding({ top: 4, bottom: 4 })
  }

  private overviewVisibleActiveRunCount(): number {
    if (this.overview === undefined) {
      return 0;
    }
    let count: number = 0;
    for (let index: number = 0; index < this.overview.runs.length; index += 1) {
      const item: OverviewItem = this.overview.runs[index];
      if (item.privateFallback === true) {
        continue;
      }
      if (!isConcealedOverviewItem(item) && ['RUNNING', 'ACTIVE', 'STARTING'].indexOf(item.state.trim().toUpperCase()) >= 0) {
        count += 1;
      }
    }
    return count;
  }

  private overviewConcealedRunCount(): number {
    if (this.overview === undefined) {
      return 0;
    }
    let count: number = 0;
    for (let index: number = 0; index < this.overview.runs.length; index += 1) {
      if (isConcealedOverviewItem(this.overview.runs[index])) {
        count += 1;
      }
    }
    return count;
  }

  private briefText(): string {
    if (this.monitor !== undefined) return '当前采样中没有正在运行的训练。';
    if (this.overview !== undefined) {
      const count: number = this.overviewVisibleActiveRunCount();
      if (count > 0) return '只读概览显示 ' + String(count) + ' 个正在运行的实验。';
      return this.overviewConcealedRunCount() > 0 ? '其余实验的运行状态未公开。' : '当前没有正在运行的训练。';
    }
    return this.assistantAuthorized() ? '等待电脑返回第一份采样。' : '配对助理设备后即可查看训练进度与预计结束时间。';
  }

  private overviewPresentations(): Array<OverviewCategoryPresentation> {
    if (this.overview === undefined) {
      return [];
    }
    const source: Array<OverviewCategoryPresentation> = overviewCategories(this.overview);
    const result: Array<OverviewCategoryPresentation> = [];
    for (let index: number = 0; index < source.length; index += 1) {
      const category: OverviewCategoryPresentation = source[index];
      result.push({
        category: category.category,
        label: category.label,
        description: category.description,
        accent: category.accent,
        items: category.items.filter((item: DashboardItem) => !isConcealedOverviewItem(item))
      });
    }
    return result;
  }

  private overviewCategoryItems(category: OverviewCategoryPresentation): Array<DashboardItem> {
    if (!this.overviewCategoryExpanded(category.category) && category.items.length > 3) {
      return category.items.slice(0, 3);
    }
    return category.items;
  }

  private overviewCategoryExpanded(category: string): boolean {
    return this.overviewExpandedCategories.indexOf(category) >= 0;
  }

  private toggleOverviewCategory(category: string): void {
    const index: number = this.overviewExpandedCategories.indexOf(category);
    if (index >= 0) {
      this.overviewExpandedCategories = this.overviewExpandedCategories.filter((item: string) => item !== category);
      return;
    }
    this.overviewExpandedCategories = this.overviewExpandedCategories.concat([category]);
  }

  private concealedOverviewRunText(value: string): boolean {
    const normalized: string = value.trim();
    return normalized === '来源未知' || normalized === '机密内容' || normalized === '内容已隐藏';
  }

  private isConcealedOverviewRun(run: RunTelemetry): boolean {
    return this.concealedOverviewRunText(run.title) ||
      this.concealedOverviewRunText(run.experimentName) ||
      this.concealedOverviewRunText(run.summary) ||
      run.state.trim() === '已隐藏';
  }

  @Builder
  private overviewItemRow(item: DashboardItem): void {
    Row({ space: 10 }) {
      Column({ space: 3 }) {
        Text(item.title).fontSize(14).fontWeight(FontWeight.Medium).fontColor(this.colors().textPrimary)
          .width('100%').maxLines(2).textOverflow({ overflow: TextOverflow.Ellipsis })
        if (item.project) {
          Text(item.project).fontSize(11).fontColor(this.colors().textMuted).width('100%')
            .maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis })
        }
      }.alignItems(HorizontalAlign.Start).layoutWeight(1)
      Text(categoryStateLabel(item.category, item.state)).fontSize(11).fontColor(this.statusTone(item.state))
        .maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis })
      SymbolGlyph($r('sys.symbol.chevron_right')).fontSize(12).fontColor([this.colors().textMuted])
    }
    .width('100%').constraintSize({ minHeight: 48 }).padding({ top: 8, bottom: 8 })
    .onClick(() => this.openOverviewDetails(item))
  }

  private openExperimentFocus(run?: RunTelemetry): void {
    this.experimentHistoryOpen = false;
    if (run && !run.privateFallback) {
      this.selectedRunId = run.id;
    }
    this.activeTab = 'experiment';
  }

  @Builder
  private focusAction(label: string, icon: Resource, action: () => void): void {
    Button({ type: ButtonType.Normal }) {
      Row({ space: 6 }) {
        SymbolGlyph(icon).fontSize(15).fontColor([this.colors().focusAccent])
        Text(label).fontSize(13).fontWeight(FontWeight.Medium).fontColor(this.colors().focusText)
      }
    }.height(44).padding({ left: 2, right: 8 }).backgroundColor(Color.Transparent)
      .accessibilityText(label).onClick(action)
  }

  @Builder
  private focusForecast(row: RunForecast, snapshot: string): void {
    Column({ space: 3 }) {
      Text(scopeTitle(row.scope)).fontSize(11).fontColor(this.colors().focusMuted)
      Text(forecastValueLabel(row))
        .width('100%').height(22).maxLines(1).minFontSize(11).maxFontSize(16)
        .fontWeight(FontWeight.Bold).fontColor(this.colors().focusText)
      if (forecastAvailable(row) && finishLabel(row.estimatedFinishAt, snapshot)) {
        Text(finishLabel(row.estimatedFinishAt, snapshot)).fontSize(11).fontColor(this.colors().focusMuted)
      }
    }.alignItems(HorizontalAlign.Start).layoutWeight(1)
  }

  @Builder
  private runFocus(run: RunTelemetry, snapshot: string): void {
    Row({ space: 12 }) {
      Column({ space: 5 }) {
        if (run.project) {
          Text(run.project).fontSize(12).fontWeight(FontWeight.Medium).fontColor(this.colors().focusAccent)
            .maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis })
        }
        Text(run.experimentName || run.title).fontSize(24).fontWeight(FontWeight.Bold)
          .fontColor(this.colors().focusText).width('100%').maxLines(3).textOverflow({ overflow: TextOverflow.Ellipsis })
        Text([run.phase === 'unknown' ? '' : run.phase, this.runProgressText(run)]
          .filter((part: string) => part.length > 0).join(' · '))
          .fontSize(12).fontColor(this.colors().focusMuted)
      }.alignItems(HorizontalAlign.Start).layoutWeight(1)
      if (this.runProgressPercent(run) >= 0) {
        Stack({ alignContent: Alignment.Center }) {
          Progress({ value: this.runProgressPercent(run), total: 100, type: ProgressType.Ring })
            .width(62).height(62).color(this.colors().focusAccent).backgroundColor(this.colors().focusTrack)
            .style({ strokeWidth: 4 })
          Text(String(this.runProgressPercent(run)) + '%').fontSize(17).fontWeight(FontWeight.Bold)
            .fontColor(this.colors().focusText)
        }.accessibilityGroup(true).accessibilityText('进度 ' + String(this.runProgressPercent(run)) + '%')
      }
    }.width('100%')
    if (run.freshness?.state.toLowerCase() === 'stale') {
      Text([etaDescription(run.freshness.reason || 'telemetry_stale'), this.runFreshnessText(run)]
        .filter((part: string) => part.length > 0).join(' · '))
        .fontSize(12).fontColor(this.colors().focusMuted).width('100%')
    } else {
      Row({ space: 8 }) {
        ForEach(runForecastRows(run, snapshot), (row: RunForecast) => this.focusForecast(row, snapshot),
          (row: RunForecast) => JSON.stringify(row) + snapshot)
      }.width('100%').alignItems(VerticalAlign.Top)
    }
  }

  @Builder
  private overviewFocus(current: Array<RunTelemetry>, generatedAt: string): void {
    Column({ space: 14 }) {
      Row({ space: 7 }) {
        SymbolGlyph($r('sys.symbol.waveform')).fontSize(16).fontColor([this.colors().focusAccent])
        Text('实验动态').fontSize(13).fontWeight(FontWeight.Medium).fontColor(this.colors().focusText)
        Blank().layoutWeight(1)
        if (this.lastSyncedAt.length > 0) {
          Text(localDateTime(this.lastSyncedAt).slice(5, 16) + ' 同步').fontSize(11).fontColor(this.colors().focusMuted)
        }
      }.width('100%')
      if (current.length > 0) {
        this.runFocus(current[0], this.forecastSnapshot(current[0], generatedAt))
      } else {
        Text(this.briefText()).fontSize(19).fontWeight(FontWeight.Medium).lineHeight(28)
          .fontColor(this.colors().focusText).width('100%')
      }
      Divider().strokeWidth(0.7).color(this.colors().focusTrack)
      Row({ space: 12 }) {
        if (current.length === 0 && this.monitor === undefined && this.overviewVisibleActiveRunCount() > 0) {
          this.focusAction('查看运行记录', $r('sys.symbol.chevron_right'), () => this.overviewCategory = 'runs')
        } else {
          this.focusAction(current.length > 1 ? '查看 ' + String(current.length) + ' 项运行' : '查看实验',
            $r('sys.symbol.chevron_right'), () => this.openExperimentFocus(current[0]))
        }
        Blank().layoutWeight(1)
        if (this.assistantAuthorized()) {
          this.focusAction('问助理', $r('sys.symbol.ellipsis_bubble'), () => this.openAssistantPrompt())
        }
      }.width('100%').margin({ top: -9, bottom: -9 })
    }.width('100%').alignItems(HorizontalAlign.Start)
      .padding({ left: 18, right: 18, top: 17, bottom: 13 })
      .linearGradient({ angle: 115, colors: [[this.colors().focusStart, 0], [this.colors().focusEnd, 1]] })
      .borderRadius(22)
  }

  private visibleCategory(categories: Array<OverviewCategoryPresentation>): string {
    if (categories.some((item: OverviewCategoryPresentation) => item.category === this.overviewCategory && item.items.length > 0)) {
      return this.overviewCategory;
    }
    const first = categories.find((item: OverviewCategoryPresentation) => item.category !== 'runs' && item.items.length > 0);
    if (first) return first.category;
    // When telemetry is already featured, keep the raw run records one tap away.
    return this.currentObservationRuns().length > 0 ? '' : 'runs';
  }

  @Builder
  private recordIndex(categories: Array<OverviewCategoryPresentation>, selected: string): void {
    Column({ space: 2 }) {
      Row({ space: 4 }) {
        ForEach(categories, (item: OverviewCategoryPresentation) => {
          Button({ type: ButtonType.Normal }) {
            Column({ space: 2 }) {
              Text(String(item.items.length)).fontSize(21).fontWeight(FontWeight.Bold)
                .fontColor(selected === item.category ? this.colors().accent : this.colors().textSecondary)
              Text(item.label).fontSize(12).fontColor(this.colors().textSecondary)
            }.width('100%')
          }.layoutWeight(1).height(58).padding(0).borderRadius(11)
            .backgroundColor(selected === item.category && item.items.length > 0 ? this.colors().accentSoft : Color.Transparent)
            .enabled(item.items.length > 0)
            .accessibilityText(item.label + '，' + String(item.items.length) + ' 条' + (selected === item.category ? '，已选中' : ''))
            .onClick(() => this.overviewCategory = item.category)
        }, (item: OverviewCategoryPresentation) => item.category + String(item.items.length) + selected)
      }.width('100%')
      ForEach(categories.filter((item: OverviewCategoryPresentation) => item.category === selected && item.items.length > 0),
        (category: OverviewCategoryPresentation) => {
          Column() {
            ForEach(this.overviewCategoryItems(category), (item: DashboardItem) => {
              Divider().strokeWidth(0.7).color(this.colors().border)
              this.overviewItemRow(item)
            }, (item: DashboardItem) => item.key + JSON.stringify(item))
            if (category.items.length > 3) {
              Button(this.overviewCategoryExpanded(category.category) ? '收起' : '全部 ' + String(category.items.length) + ' 条记录',
                { type: ButtonType.Normal })
                .width('100%').height(44).fontSize(13).fontColor(this.colors().accent).backgroundColor(Color.Transparent)
                .onClick(() => this.toggleOverviewCategory(category.category))
            }
          }.width('100%').padding({ left: 9, right: 9 })
        }, (category: OverviewCategoryPresentation) => category.category + JSON.stringify(category.items))
    }.width('100%').padding(6).backgroundColor(this.colors().panelBackground).borderRadius(17)
  }

  @Builder
  private overviewRecords(categories: Array<OverviewCategoryPresentation>): void {
    if (categories.some((item: OverviewCategoryPresentation) => item.items.length > 0)) {
      ForEach([this.visibleCategory(categories)], (selected: string) => {
        this.recordIndex(categories, selected)
      }, (selected: string) => selected + (this.overview?.updatedAt ?? ''))
    } else {
      Text('暂无可展示的工作记录').fontSize(13).fontColor(this.colors().textMuted).width('100%')
    }
  }

  @Builder
  private overviewTab(): void {
    Column({ space: 14 }) {
      this.overviewFocus(this.currentObservationRuns(), this.monitor?.generatedAt ?? this.overview?.updatedAt ?? '')
      if (this.monitor !== undefined && this.monitor.alerts.length > 0) {
        Row({ space: 9 }) {
          SymbolGlyph($r('sys.symbol.bell')).fontSize(17).fontColor([this.colors().warning])
          Text(this.monitor.alerts[0].title || '监测提醒').fontSize(14).fontWeight(FontWeight.Medium)
            .fontColor(this.colors().textPrimary).layoutWeight(1).maxLines(2).textOverflow({ overflow: TextOverflow.Ellipsis })
          Text(String(this.monitor.alerts.length) + ' 条提醒').fontSize(12).fontColor(this.colors().warning)
          SymbolGlyph($r('sys.symbol.chevron_right')).fontSize(12).fontColor([this.colors().warning])
        }.width('100%').constraintSize({ minHeight: 48 }).padding({ left: 14, right: 14, top: 6, bottom: 6 })
          .backgroundColor(this.colors().warningSoft).borderRadius(13).onClick(() => this.activeTab = 'inbox')
      }
      this.sectionTitle('工作记录', this.overview ? localDateTime(this.overview.updatedAt).slice(5, 16) : '')
      if (this.overview !== undefined) {
        this.overviewRecords(this.overviewPresentations())
      } else {
        Text('暂时无法从电脑读取工作记录。').fontSize(13).fontColor(this.colors().textSecondary).width('100%')
      }
    }.width('100%').padding({ left: 16, right: 16, top: 4, bottom: 24 })
  }

  @Builder
  private assistantMark(size: number): void {
    Stack() {
      SymbolGlyph($r('sys.symbol.waveform'))
        .fontSize(size * 0.62)
        .fontColor([this.colors().teal])
    }
    .width(size).height(size).borderRadius(size * 0.33)
    .backgroundColor(this.colors().tealSoft)
    .accessibilityLevel('no')
  }

  @Builder
  private chatIconButton(icon: Resource, label: string, action: () => void): void {
    Button({ type: ButtonType.Circle }) {
      SymbolGlyph(icon).fontSize(21).fontColor([this.colors().textSecondary])
    }
    .width(44).height(44)
    .backgroundColor(Color.Transparent)
    .accessibilityText(label)
    .onClick(action)
  }

  @Builder
  private assistantByline(source: string, external: boolean = false): void {
    Row({ space: 8 }) {
      this.assistantMark(26)
      Text(chatSourceLabel(source, external))
        .fontSize(14).fontWeight(FontWeight.Medium).fontColor(this.colors().textSecondary)
    }
  }

  private chatHandoffsForMessage(item: ChatMessage): Array<ChatHandoffSummary> {
    const parentRequestId: string = item.requestId?.trim() || '';
    if (parentRequestId.length === 0) {
      return [];
    }
    return this.chatHandoffs.filter((handoff: ChatHandoffSummary) => {
      if (handoff.parentRequestId.trim() !== parentRequestId) {
        return false;
      }
      return handoff.state.trim().toLowerCase() !== 'replied' || !hasChatHandoffReply(this.messages, handoff);
    });
  }

  private chatHandoffsWithoutVisibleMessage(): Array<ChatHandoffSummary> {
    return this.chatHandoffs.filter((handoff: ChatHandoffSummary) => {
      if (handoff.state.trim().toLowerCase() === 'replied' && hasChatHandoffReply(this.messages, handoff)) {
        return false;
      }
      const parentRequestId: string = handoff.parentRequestId.trim();
      if (parentRequestId.length === 0) {
        return true;
      }
      return !this.messages.some((message: ChatMessage) => message.requestId === parentRequestId);
    });
  }

  @Builder
  private chatHandoffCard(item: ChatHandoffSummary): void {
    Column({ space: 4 }) {
      Row({ space: 7 }) {
        Text('投递进度 · ' + chatHandoffTargetLabel(item))
          .fontSize(12).fontWeight(FontWeight.Medium).fontColor(this.colors().textSecondary)
          .layoutWeight(1)
        Text(chatHandoffStateLabel(item.state))
          .fontSize(11).fontColor(this.statusTone(item.state))
      }.width('100%')
      if (item.state.trim().toLowerCase() === 'awaiting_desktop') {
        Text('等待桌面端领取；宿主需有可用发送端。当前不表示已发送或必然自动送达。')
          .fontSize(11).fontColor(this.colors().textMuted).width('100%')
      } else if (item.state.trim().toLowerCase() === 'sent') {
        Text('桌面已接收；目前没有运行或回复证明。')
          .fontSize(11).fontColor(this.colors().textMuted).width('100%')
      } else if (item.state.trim().toLowerCase() === 'replied') {
        Text('桌面端已回复，正在同步原线程内容。')
          .fontSize(11).fontColor(this.colors().textMuted).width('100%')
      }
    }.width('85%').alignItems(HorizontalAlign.Start).padding(9)
      .backgroundColor(this.colors().panelMuted).borderRadius(9)
  }

  @Builder
  private messageHandoffStatus(item: ChatMessage): void {
    if (this.chatHandoffsForMessage(item).length > 0) {
      Column({ space: 5 }) {
        ForEach(this.chatHandoffsForMessage(item), (handoff: ChatHandoffSummary) => this.chatHandoffCard(handoff),
          (handoff: ChatHandoffSummary) => handoff.requestId + handoff.state)
      }.width('100%').alignItems(HorizontalAlign.End)
    }
  }

  @Builder
  private orphanChatHandoffStatus(): void {
    if (this.chatHandoffsWithoutVisibleMessage().length > 0) {
      Column({ space: 6 }) {
        Text('本对话投递状态').fontSize(13).fontWeight(FontWeight.Medium)
          .fontColor(this.colors().textSecondary).width('100%')
        ForEach(this.chatHandoffsWithoutVisibleMessage(), (handoff: ChatHandoffSummary) => this.chatHandoffCard(handoff),
          (handoff: ChatHandoffSummary) => handoff.requestId + handoff.state)
      }.width('100%').alignItems(HorizontalAlign.Start)
    }
  }

  @Builder
  private messageBubble(item: ChatMessage): void {
    Row() {
      if (item.role.toLowerCase() === 'user') {
        Column({ space: 5 }) {
          Text(item.content.length > 0 ? item.content : '服务端返回空内容')
            .fontSize(16)
            .fontColor(this.colors().textPrimary)
            .lineHeight(25)
            .padding({ left: 16, right: 16, top: 11, bottom: 11 })
            .backgroundColor(this.colors().accentSoft)
            .borderRadius({ topLeft: 19, topRight: 19, bottomLeft: 19, bottomRight: 5 })
            .copyOption(CopyOptions.LocalDevice)
          Row({ space: 8 }) {
            if (item.state.length > 0 && ['SENT', 'COMPLETE', 'COMPLETED'].indexOf(item.state.toUpperCase()) < 0) {
              this.stateChip(item.state)
            }
            Text(localDateTime(item.createdAt)).fontSize(11).fontColor(this.colors().textMuted)
          }
          this.messageHandoffStatus(item)
        }
        .alignItems(HorizontalAlign.End)
        .constraintSize({ maxWidth: '85%' })
      } else {
        Column({ space: 6 }) {
          Row() {
            this.assistantByline(item.source, item.external === true || item.untrusted === true)
            Blank().layoutWeight(1)
            this.chatIconButton($r('sys.symbol.more'), this.messageDetailsVisible(item) ? '收起消息详情' : '消息详情',
              () => this.toggleMessageDetails(item.id))
          }
          .width('100%')
          if (item.content.length > 0) {
            ChatMarkdown({
              content: item.content, foreground: this.colors().textPrimary, muted: this.colors().textSecondary,
              accent: this.colors().accent, rule: this.colors().border, codeBackground: this.colors().panelRaised
            })
          } else {
            Text('服务端返回空内容').fontSize(14).fontColor(this.colors().textMuted)
          }
          if (item.state.length > 0 && ['SENT', 'COMPLETE', 'COMPLETED'].indexOf(item.state.toUpperCase()) < 0) {
            this.stateChip(item.state)
          }
          if (this.messageDetailsVisible(item)) {
            Row({ space: 10 }) {
              Text(localDateTime(item.createdAt)).fontSize(12).fontColor(this.colors().textMuted).layoutWeight(1)
              if (item.role.toLowerCase() === 'assistant' && item.content.length > 0 &&
                  (this.ttsAvailable || this.speakingMessageId === item.id)) {
                Button(this.speakingMessageId === item.id ? '停止朗读' : '朗读', { type: ButtonType.Capsule })
                  .fontSize(13).height(44)
                  .fontColor(this.speakingMessageId === item.id ? this.colors().danger : this.colors().accent)
                  .backgroundColor(this.speakingMessageId === item.id ? this.colors().dangerSoft : this.colors().accentSoft)
                  .onClick(() => this.toggleReadAloud(item))
              }
            }.width('100%')
          }
        }
        .alignItems(HorizontalAlign.Start)
        .width('100%')
      }
    }
    .width('100%')
    .justifyContent(item.role.toLowerCase() === 'user' ? FlexAlign.End : FlexAlign.Start)
  }

  @Builder
  private targetCard(item: TargetSummary): void {
    Column({ space: 6 }) {
      Row({ space: 8 }) {
        Text(item.alias).fontSize(14).fontColor(this.colors().textPrimary).layoutWeight(1)
        Text(item.kind).fontSize(11).fontColor(this.colors().textMuted)
      }.width('100%')
      if (item.granted) {
        Text(item.allowAuto ? 'DeepSeek 可直接联系' : '每次联系前请我确认').fontSize(12).fontColor(this.colors().teal)
        Button('撤销授权', { type: ButtonType.Capsule }).fontSize(11).fontColor(this.colors().danger)
          .backgroundColor(this.colors().dangerSoft).enabled(!this.loading)
          .onClick(() => this.confirmThen('撤销授权', '撤销后，助理不能再联系「' + item.alias + '」，已发出的协作不受影响。', '撤销',
            (): void => {
              this.revokeTarget(item);
            }))
      } else {
        Row({ space: 8 }) {
          Button('允许直接联系', { type: ButtonType.Capsule }).fontSize(11).fontColor(this.colors().teal)
            .backgroundColor(this.colors().tealSoft).enabled(!this.loading).onClick(() => this.grantTarget(item, true))
          Button('每次确认', { type: ButtonType.Capsule }).fontSize(11).fontColor(this.colors().accent)
            .backgroundColor(this.colors().accentSoft).enabled(!this.loading).onClick(() => this.grantTarget(item, false))
        }
      }
    }.width('100%').alignItems(HorizontalAlign.Start).padding(10).backgroundColor(this.colors().panelRaised).borderRadius(9)
  }

  @Builder
  private assistantTargetSettings(): void {
    Column({ space: 9 }) {
      Row({ space: 8 }) {
        Text('桌面协作').fontSize(15).fontColor(this.colors().textPrimary).layoutWeight(1)
        Button(this.showTargetSettings ? '收起' : '管理会话', { type: ButtonType.Capsule })
          .fontSize(11).fontColor(this.colors().accent).backgroundColor(this.colors().accentSoft)
          .onClick(() => {
            this.showTargetSettings = !this.showTargetSettings;
            this.peerToken = '';
          })
      }.width('100%')
      if (this.showTargetSettings) {
        Text('给桌面对话起个名字，以后在聊天里告诉 DeepSeek 找谁就行。')
          .fontSize(12).fontColor(this.colors().textSecondary).width('100%')
        SegmentedChoice({
          options: TARGET_KIND_OPTIONS,
          selected: this.targetKind,
          themeMode: this.themeMode(),
          onSelect: (value: string): void => {
            this.targetKind = value;
          }
        })
        TextInput({ placeholder: '原会话 ID', text: this.targetThreadId }).height(Touch.field).fontSize(TypeScale.subhead)
          .fontColor(this.colors().textPrimary).placeholderColor(this.colors().textMuted)
          .backgroundColor(this.colors().panelMuted).borderRadius(Radius.field)
          .onChange((value: string) => this.targetThreadId = value)
        Row({ space: Space.sm }) {
          TextInput({ placeholder: '会话名称，如「训练实施」', text: this.targetAlias }).height(Touch.field)
            .fontSize(TypeScale.subhead).fontColor(this.colors().textPrimary).placeholderColor(this.colors().textMuted)
            .backgroundColor(this.colors().panelMuted).borderRadius(Radius.field)
            .onChange((value: string) => this.targetAlias = value).layoutWeight(1)
          Button('添加', { type: ButtonType.Capsule }).height(Touch.target).fontSize(TypeScale.callout)
            .padding({ left: Space.lg, right: Space.lg }).fontColor(this.colors().pageBackground)
            .backgroundColor(this.colors().accent).enabled(!this.loading && this.targetThreadId.trim().length > 0 && this.targetAlias.trim().length > 0)
            .onClick(() => this.registerTarget())
        }.width('100%')
        ForEach(this.targets, (item: TargetSummary) => this.targetCard(item), (item: TargetSummary) => item.targetId)
        if (this.peerToken.length > 0) {
          Button(this.revealPeerToken ? '隐藏代理配对凭据' : '查看代理配对凭据').fontSize(11)
            .fontColor(this.colors().textSecondary).backgroundColor(this.colors().panelMuted)
            .onClick(() => this.revealPeerToken = !this.revealPeerToken)
          if (this.revealPeerToken) {
            Text(this.peerToken).fontSize(11).fontColor(this.colors().textSecondary).copyOption(CopyOptions.LocalDevice)
          }
        }
      }
    }.width('100%').padding(Space.lg).backgroundColor(this.colors().panelBackground).borderRadius(Radius.card)
  }

  @Builder
  private collaborationNotice(item: DeliverySummary): void {
    Column({ space: 8 }) {
      Text(this.targetLabel(item.targetId) + ' · ' + this.statusText(item.state))
        .fontSize(12).fontColor(this.colors().accent)
      Text(item.reply.length > 0 ? item.reply : item.text)
        .fontSize(14).fontColor(this.colors().textPrimary).width('100%').copyOption(CopyOptions.LocalDevice)
      if (item.state.toLowerCase() === 'review') {
        Row({ space: 8 }) {
          Button('同意发送', { type: ButtonType.Capsule }).fontSize(12).fontColor(this.colors().teal)
            .backgroundColor(this.colors().tealSoft).enabled(!this.loading).onClick(() => this.decideDelivery(item, true))
          Button('取消这次协作', { type: ButtonType.Capsule }).fontSize(12).fontColor(this.colors().danger)
            .backgroundColor(this.colors().dangerSoft).enabled(!this.loading)
            .onClick(() => this.confirmThen('取消这次协作', '这条消息不会发送给「' + this.targetLabel(item.targetId) + '」。', '取消协作',
              (): void => {
                this.decideDelivery(item, false);
              }))
        }
      }
    }.width('100%').alignItems(HorizontalAlign.Start).padding(10).backgroundColor(this.colors().panelMuted).borderRadius(9)
  }

  private leaveAssistant(): void {
    this.showConversationList = false;
    this.activeTab = 'overview';
  }

  onBackPress(): boolean {
    if (this.overviewDetailItem !== undefined) {
      this.closeOverviewDetails();
      return true;
    }
    if (this.activeTab === 'settings') {
      this.activeTab = this.settingsReturnTab;
      return true;
    }
    if (!this.paired || this.activeTab !== 'assistant') {
      return false;
    }
    if (this.showConversationList) {
      this.showConversationList = false;
    } else {
      this.leaveAssistant();
    }
    return true;
  }

  @Builder
  private conversationSheet(): void {
    Column({ space: 12 }) {
      Row({ space: 6 }) {
        Text('会话历史').fontSize(23).fontWeight(FontWeight.Bold)
          .fontColor(this.colors().textPrimary).layoutWeight(1)
        Button('新建会话', { type: ButtonType.Capsule })
          .height(44).fontSize(14).fontColor(this.colors().pageBackground).backgroundColor(this.colors().accent)
          .onClick(() => {
            this.showConversationList = false;
            this.newConversation();
          })
        this.chatIconButton($r('sys.symbol.xmark'), '关闭会话历史', () => this.showConversationList = false)
      }
      .width('100%')

      if (this.modelChoices.length > 1 || this.model.length > 0) {
        Row({ space: 8 }) {
          Text('对话模型').fontSize(14).fontColor(this.colors().textSecondary).layoutWeight(1)
          if (this.modelChoices.length > 1) {
            Select(this.modelChoices.map((name: string): SelectOption => { return { value: name }; }))
              .value(this.model.length > 0 ? this.model : '选择模型')
              .selected(this.modelChoices.indexOf(this.model)).font({ size: 14 })
              .fontColor(this.colors().accent).backgroundColor(this.colors().panelRaised)
              .onSelect((index: number) => this.model = this.modelChoices[index])
          } else {
            Text(this.model).fontSize(14).fontColor(this.colors().textPrimary)
          }
        }
        .width('100%').padding({ left: 12, right: 8, top: 5, bottom: 5 }).constraintSize({ minHeight: 46 })
        .backgroundColor(this.colors().panelMuted).borderRadius(12)
      }

      Scroll() {
        Column({ space: 2 }) {
          if (this.conversations.length > 0) {
            ForEach(this.conversations, (item: ConversationSummary) => {
              Row({ space: 12 }) {
                SymbolGlyph($r('sys.symbol.ellipsis_message')).fontSize(20)
                  .fontColor([this.selectedConversationId === item.id ? this.colors().accent : this.colors().textMuted])
                Column({ space: 4 }) {
                  Text(item.title.length > 0 ? item.title : '未命名会话').fontSize(16).fontColor(this.colors().textPrimary)
                    .maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis })
                  if (item.updatedAt.length > 0) {
                    Text(localDateTime(item.updatedAt)).fontSize(12).fontColor(this.colors().textSecondary)
                  }
                }
                .alignItems(HorizontalAlign.Start)
                .layoutWeight(1)
                if (item.unreadCount > 0) {
                  Text(String(item.unreadCount)).fontSize(12).fontColor(this.colors().pageBackground)
                    .backgroundColor(this.colors().accent).borderRadius(8)
                    .padding({ left: 6, right: 6, top: 3, bottom: 3 })
                    .accessibilityText(String(item.unreadCount) + ' 条未读')
                }
                if (item.state.length > 0 && ['READY', 'IDLE', 'COMPLETE', 'COMPLETED'].indexOf(item.state.toUpperCase()) < 0) {
                  this.stateChip(item.state)
                } else if (this.selectedConversationId === item.id) {
                  SymbolGlyph($r('sys.symbol.checkmark')).fontSize(16).fontColor([this.colors().accent])
                }
              }
              .width('100%')
              .constraintSize({ minHeight: 60 }).padding({ left: 13, right: 13, top: 9, bottom: 9 })
              .backgroundColor(this.selectedConversationId === item.id ? this.colors().accentSoft : Color.Transparent)
              .borderRadius(13)
              .onClick(() => {
                this.showConversationList = false;
                this.chooseConversation(item);
              })
            }, (item: ConversationSummary) => item.id)
          } else {
            Text('还没有历史会话')
              .fontSize(15).fontColor(this.colors().textSecondary).width('100%').textAlign(TextAlign.Center)
              .padding({ top: 26, bottom: 26 })
          }
        }
        .width('100%')
      }
      .layoutWeight(1)
      .scrollBar(BarState.Auto)
    }
    .width('100%')
    .height('100%')
    .padding({ left: 18, right: 18, top: 8, bottom: 18 })
    .backgroundColor(this.colors().panelBackground)
  }

  @Builder
  private chatErrorBanner(): void {
    if (this.messageIsError && this.message.length > 0 &&
        (this.chatStatus === undefined || !this.chatErrorState(this.chatStatus.state))) {
      this.statusBanner()
    }
  }

  @Builder
  private assistantHeader(): void {
    Column({ space: 4 }) {
      Row({ space: 8 }) {
        this.chatIconButton($r('sys.symbol.chevron_left'), '返回概览', () => this.leaveAssistant())
        Column({ space: 2 }) {
          Text(this.chatConversationLabel())
            .fontSize(19).fontWeight(FontWeight.Bold).fontColor(this.colors().textPrimary)
            .maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis })
          Text(this.assistantAuthorized() ? 'DeepSeek 助理' : '只读连接')
            .fontSize(12).fontColor(this.colors().textSecondary)
        }
        .alignItems(HorizontalAlign.Start)
        .layoutWeight(1)
        this.chatIconButton($r('sys.symbol.clock'), '会话历史', () => this.showConversationList = true)
      }
      .width('100%')
      this.chatErrorBanner()
    }
    .width('100%')
    .padding({ left: 6, right: 10, top: 7, bottom: 7 })
    .backgroundColor(this.colors().panelBackground)
    .border({ width: { bottom: 1 }, color: this.colors().border })
  }

  @Builder
  private assistantTab(): void {
    Column() {
      this.assistantHeader()

      Scroll(this.chatScroller) {
        Column({ space: 22 }) {
          if (this.hasMoreMessages) {
            Button('查看更早的消息', { type: ButtonType.Capsule }).fontSize(13).height(44)
              .fontColor(this.colors().accent).backgroundColor(this.colors().accentSoft)
              .enabled(!this.olderMessagesLoading && !this.loading && !this.chatSending && this.draft.trim().length === 0)
              .onClick(() => {
                this.chatFollowLatest = false;
                this.loadMessages(false);
              })
          }

          if (this.chatStatus !== undefined && this.chatErrorState(this.chatStatus.state)) {
            Row({ space: 8 }) {
              Column({ space: 3 }) {
                Text('这条消息没有完成').fontSize(15).fontColor(this.colors().danger)
                Text(this.chatTerminalError(this.chatStatus)).fontSize(13).fontColor(this.colors().textSecondary)
                  .width('100%').copyOption(CopyOptions.LocalDevice)
              }
              .alignItems(HorizontalAlign.Start)
              .layoutWeight(1)
              if (this.chatRetryDraft.trim().length > 0) {
                Button('重试发送', { type: ButtonType.Capsule }).fontSize(13).height(44)
                  .fontColor(this.colors().danger).backgroundColor(this.colors().dangerSoft)
                  .enabled(!this.loading && !this.chatSending && this.draft.trim().length === 0 && this.assistantAuthorized())
                  .onClick(() => this.retryChat())
              }
            }
            .width('100%').padding(10).backgroundColor(this.colors().dangerSoft).borderRadius(10)
          }
          if (!this.assistantAuthorized()) {
            Text('当前连接为只读。使用 assistant 权限配对后即可发送消息。')
              .fontSize(13).fontColor(this.colors().warning).width('100%').lineHeight(20)
          }
          if (this.chatStatus !== undefined && this.chatStatus.detail.length > 0 &&
              !this.chatErrorState(this.chatStatus.state)) {
            Text(this.chatStatus.detail).fontSize(13).fontColor(this.colors().textSecondary).width('100%')
          }
          if (this.focusedDelivery !== undefined) {
            this.collaborationNotice(this.focusedDelivery)
          }
          this.orphanChatHandoffStatus()
          if (this.messages.length > 0) {
            ForEach(this.messages, (item: ChatMessage) => this.messageBubble(item),
              (item: ChatMessage) => item.id + item.createdAt)
          } else if (!this.chatSending && (this.selectedConversationId.length === 0 ||
              this.chatStatus?.state.toUpperCase() === 'READY')) {
            Column({ space: 16 }) {
              this.assistantMark(52)
              Text('想聊些什么？').fontSize(25).fontWeight(FontWeight.Bold).fontColor(this.colors().textPrimary)
            }
            .width('100%').padding({ top: 54, bottom: 28 })
          } else if (this.selectedConversationId.length > 0 && this.chatStatus === undefined) {
            Text('正在读取消息…').fontSize(14).fontColor(this.colors().textSecondary).width('100%')
          }
          if (this.chatSending) {
            Row({ space: 8 }) {
              LoadingProgress().width(17).height(17).color(this.colors().accent)
              Text('正在发送…').fontSize(12).fontColor(this.colors().textSecondary)
            }
            .width('100%').justifyContent(FlexAlign.End)
          }
          if (this.chatStatus !== undefined && this.chatStatus.conversationId === this.selectedConversationId &&
              ['ACCEPTED', 'QUEUED', 'PENDING', 'STREAMING'].indexOf(this.chatStatus.state.trim().toUpperCase()) >= 0) {
            Column({ space: 10 }) {
              this.assistantByline('server')
              if (this.chatStatus.partialText.length > 0) {
                ChatMarkdown({
                  content: this.chatStatus.partialText,
                  foreground: this.colors().textPrimary,
                  muted: this.colors().textSecondary,
                  accent: this.colors().accent,
                  rule: this.colors().border,
                  codeBackground: this.colors().panelRaised
                })
              } else {
                Row({ space: 8 }) {
                  LoadingProgress().width(16).height(16).color(this.colors().teal)
                  Text(this.chatStatus.state.trim().toUpperCase() === 'STREAMING' ? '正在回复…' : '正在准备回复…')
                    .fontSize(14).fontColor(this.colors().textSecondary)
                }
              }
            }
            .width('100%').alignItems(HorizontalAlign.Start)
          }
        }
        .width('100%').justifyContent(FlexAlign.Start)
        .padding({ left: 20, right: 20, top: 22, bottom: 20 })
      }
      .width('100%').layoutWeight(1).align(Alignment.Top).scrollBar(BarState.Auto)
      .onDidScroll((_xOffset: number, yOffset: number, _scrollState: ScrollState): void => {
        if (yOffset < -0.5) {
          this.chatFollowLatest = false;
        }
      })
      .onScrollEdge((side: Edge): void => {
        if (side === Edge.Bottom) {
          this.chatFollowLatest = true;
        }
      })

      Column({ space: 5 }) {
        if (!this.chatFollowLatest) {
          Button('回到最新消息', { type: ButtonType.Capsule }).fontSize(13).height(44)
            .fontColor(this.colors().accent).backgroundColor(this.colors().accentSoft)
            .onClick(() => this.jumpToChatLatest())
        }
        Row({ space: 8 }) {
          TextArea({ placeholder: '发消息给 DeepSeek', text: this.draft })
            .maxLines(4)
            .constraintSize({ minHeight: 46, maxHeight: 112 })
            .fontSize(16)
            .padding({ left: 7, right: 0, top: 11, bottom: 9 })
            .placeholderColor(this.colors().textSecondary)
            .fontColor(this.colors().textPrimary)
            .onFocus(() => this.chatInputFocused = true)
            .onBlur(() => this.chatInputFocused = false)
            .onChange((value: string) => this.setDraft(value))
            .backgroundColor(Color.Transparent)
            .layoutWeight(1)
          if (this.chatStatus !== undefined && this.chatStatus.state === 'STREAMING' &&
              this.chatStatus.conversationId === this.selectedConversationId) {
            Button({ type: ButtonType.Circle }) {
              SymbolGlyph($r('sys.symbol.normal_square_fill')).fontSize(16).fontColor([this.colors().danger])
            }
            .accessibilityText('停止回复').width(44).height(44).backgroundColor(this.colors().dangerSoft)
            .enabled(!this.loading).onClick(() => this.stopMessage())
          } else {
            Button({ type: ButtonType.Circle }) {
              if (this.chatSending) {
                LoadingProgress().width(19).height(19).color(this.colors().textSecondary)
              } else {
                SymbolGlyph($r('sys.symbol.arrow_up')).fontSize(21)
                  .fontColor([this.draft.trim().length > 0 ? this.colors().pageBackground : this.colors().textMuted])
              }
            }
              .width(44).height(44).accessibilityText('发送消息')
              .backgroundColor(this.draft.trim().length > 0 ? this.colors().accent : this.colors().panelMuted)
              .enabled(!this.loading && !this.chatSending && this.assistantAuthorized() && this.draft.trim().length > 0)
              .onClick(() => this.sendMessage())
          }
        }
        .width('100%').alignItems(VerticalAlign.Bottom).padding(6)
        .backgroundColor(this.colors().panelBackground).border({ width: 1, color: this.colors().border }).borderRadius(24)
      }
      .width('100%').padding({ left: 12, right: 12, top: 4, bottom: 10 })
    }
    .width('100%').layoutWeight(1)
    .bindSheet(this.showConversationList, this.conversationSheet(), {
      detents: [SheetSize.MEDIUM, SheetSize.LARGE],
      dragBar: true,
      showClose: false,
      backgroundColor: this.colors().panelBackground,
      onWillDismiss: (action: DismissSheetAction): void => {
        action.dismiss();
        this.showConversationList = false;
      }
    })
  }

  private hasCurve(run: RunTelemetry): boolean {
    return run.series.some((series: RunMetricSeries) => series.points.some((point: MetricPoint) => Number.isFinite(point.value)));
  }

  @Builder
  private curveCard(run: RunTelemetry): void {
    Column({ space: 10 }) {
      if (this.hasCurve(run)) {
        RunMetricChart({ series: run.series, runId: run.id, themeMode: resolvedThemeMode(this.themePreference, this.systemThemeMode) })
      }
      if (Number.isFinite(run.throughput)) {
        this.measuredMetric('吞吐', shortNumber(run.throughput) + (run.throughputUnit ? ' ' + run.throughputUnit : ''))
      }
      if (Number.isFinite(run.loss)) {
        this.measuredMetric('Loss', run.loss.toFixed(4))
      }
      if (Number.isFinite(run.quality)) {
        this.measuredMetric(run.qualityDetail || '质量', shortNumber(run.quality))
      }
      if (!this.hasCurve(run) && !Number.isFinite(run.throughput) && !Number.isFinite(run.loss) && !Number.isFinite(run.quality)) {
        Text('该实验暂未回传曲线或指标。').fontSize(13).fontColor(this.colors().textSecondary).width('100%')
      }
    }.width('100%').alignItems(HorizontalAlign.Start)
  }

  @Builder
  private measuredMetric(label: string, value: string): void {
    Row({ space: 12 }) {
      Text(label).fontSize(13).fontColor(this.colors().textSecondary).layoutWeight(1)
      Text(value).fontSize(15).fontWeight(FontWeight.Medium).fontColor(this.colors().textPrimary)
    }.width('100%')
  }

  @Builder
  private subscriptionCard(item: InboxSubscription): void {
    Row({ space: 8 }) {
      Column({ space: 3 }) {
        Text(item.runId).fontSize(11).fontColor(this.colors().textPrimary).maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis })
        Text('提前 ' + String(item.minutesBefore) + ' 分钟' + (item.deadline.length > 0 ? ' · 截止 ' + item.deadline : ''))
          .fontSize(TypeScale.caption).fontColor(this.colors().textMuted).maxLines(2).textOverflow({ overflow: TextOverflow.Ellipsis })
        Text(item.diagnoseSlowdown
          ? '持续减速诊断已开 · Codex ' + (item.codexTargetId.length > 0 ? this.targetLabel(item.codexTargetId) : '未选')
            + (item.claudeTargetId.length > 0 ? ' · Claude ' + this.targetLabel(item.claudeTargetId) : '')
          : '持续减速诊断关闭')
          .fontSize(TypeScale.caption).fontColor(item.diagnoseSlowdown ? this.colors().warning : this.colors().textMuted)
          .maxLines(2).textOverflow({ overflow: TextOverflow.Ellipsis })
      }.alignItems(HorizontalAlign.Start).layoutWeight(1)
      Text(item.enabled ? '已订阅' : '已停用').fontSize(TypeScale.caption).fontColor(item.enabled ? this.colors().teal : this.colors().textMuted)
    }
    .width('100%').padding(9).backgroundColor(this.colors().panelRaised).border({ width: 1, color: this.colors().border }).borderRadius(9)
  }

  @Builder
  private subscriptionPanel(): void {
    Column({ space: 8 }) {
      this.sectionTitle('实验提醒订阅', this.inboxSubscriptions.length > 0 ? String(this.inboxSubscriptions.length) + ' 个订阅' : '还没有订阅')
      Text('提醒只关注电脑上已经存在的实验；手机不会替你启动或暂停实验。截止时间请带时区。')
        .fontSize(11).fontColor(this.colors().textMuted).width('100%').lineHeight(17)
      Text('持续减速诊断为可选委派：服务端确认持续异常后才触发；GPU 瞬时低利用率不会触发。Codex 为执行会话，Claude 可先出方案。')
        .fontSize(11).fontColor(this.colors().warning).width('100%').lineHeight(17)
      if (this.monitor !== undefined && this.monitor.runs.length > 0) {
        Text('选择 run').fontSize(11).fontColor(this.colors().textSecondary).width('100%')
        Row({ space: 6 }) {
          ForEach(this.monitor.runs, (run: RunTelemetry) => {
            Button(run.experimentName || run.title, { type: ButtonType.Capsule })
              .fontSize(TypeScale.caption)
              .fontColor(this.selectedWatchRunId === run.id ? this.colors().pageBackground : this.colors().accent)
              .backgroundColor(this.selectedWatchRunId === run.id ? this.colors().accent : this.colors().accentSoft)
              .onClick(() => this.selectedWatchRunId = run.id)
              .layoutWeight(1)
          }, (run: RunTelemetry) => run.id + '-watch')
        }.width('100%')
      } else {
        Text('电脑还没有可订阅的实验。').fontSize(11).fontColor(this.colors().textMuted).width('100%')
      }
      Row({ space: 7 }) {
        TextInput({ placeholder: '提前分钟数', text: this.watchMinutesBefore })
          .height(38).fontSize(12).fontColor(this.colors().textPrimary).type(InputType.Number)
          .onChange((value: string) => this.watchMinutesBefore = value)
          .backgroundColor(this.colors().panelMuted).border({ width: 1, color: this.colors().border }).borderRadius(8).layoutWeight(1)
        TextInput({ placeholder: '截止时间（可空）', text: this.watchDeadline })
          .height(38).fontSize(12).fontColor(this.colors().textPrimary).onChange((value: string) => this.watchDeadline = value)
          .backgroundColor(this.colors().panelMuted).border({ width: 1, color: this.colors().border }).borderRadius(8).layoutWeight(2)
      }.width('100%')
      Scroll() {
        Row({ space: Space.xs }) {
          ForEach(DEADLINE_PRESETS, (preset: DeadlinePreset) => {
            Button(preset.label, { type: ButtonType.Capsule }).height(32).fontSize(TypeScale.footnote)
              .fontColor(this.colors().accent).backgroundColor(this.colors().accentSoft)
              .onClick(() => this.watchDeadline = isoWithOffset(nextLocalHour(preset.hour)))
          }, (preset: DeadlinePreset) => preset.label)
          if (this.watchDeadline.length > 0) {
            Button('不设截止', { type: ButtonType.Capsule }).height(32).fontSize(TypeScale.footnote)
              .fontColor(this.colors().textSecondary).backgroundColor(this.colors().panelRaised)
              .onClick(() => this.watchDeadline = '')
          }
        }
      }.scrollable(ScrollDirection.Horizontal).scrollBar(BarState.Off).width('100%')
      if (this.watchDeadline.length > 0 && friendlyTime(this.watchDeadline).length > 0) {
        Text('截止于 ' + friendlyTime(this.watchDeadline) + '（本机时区）').fontSize(TypeScale.footnote)
          .fontColor(this.colors().textSecondary).width('100%')
      }
      Button(this.watchDiagnoseSlowdown ? '持续减速诊断：开' : '持续减速诊断：关', { type: ButtonType.Capsule })
        .fontSize(11)
        .fontColor(this.watchDiagnoseSlowdown ? this.colors().warning : this.colors().textSecondary)
        .backgroundColor(this.watchDiagnoseSlowdown ? this.colors().warningSoft : this.colors().panelMuted)
        .enabled(this.assistantAuthorized())
        .onClick(() => this.watchDiagnoseSlowdown = !this.watchDiagnoseSlowdown)
        .width('100%')
      if (this.watchDiagnoseSlowdown) {
        Text('Codex 诊断会话：' + (this.watchCodexTargetId.length > 0 ? this.targetLabel(this.watchCodexTargetId) : '未选'))
          .fontSize(TypeScale.caption).fontColor(this.colors().textSecondary).width('100%')
        Row({ space: 6 }) {
          ForEach(this.targetsForKind('codex'), (item: TargetSummary) => {
            Button(this.watchCodexTargetId === item.targetId ? 'Codex · ' + item.alias + ' ✓' : 'Codex · ' + item.alias, { type: ButtonType.Capsule })
              .fontSize(TypeScale.caption).fontColor(this.watchCodexTargetId === item.targetId ? this.colors().pageBackground : this.colors().accent)
              .backgroundColor(this.watchCodexTargetId === item.targetId ? this.colors().accent : this.colors().accentSoft)
              .enabled(this.assistantAuthorized() && item.granted)
              .onClick(() => this.watchCodexTargetId = item.targetId)
              .layoutWeight(1)
          }, (item: TargetSummary) => item.targetId + '-watch-codex')
          if (this.targetsForKind('codex').length === 0) {
            Text('暂无已注册 Codex').fontSize(TypeScale.caption).fontColor(this.colors().textMuted)
          }
        }.width('100%')
        Text('Claude 方案会话（可选）：' + (this.watchClaudeTargetId.length > 0 ? this.targetLabel(this.watchClaudeTargetId) : '未选'))
          .fontSize(TypeScale.caption).fontColor(this.colors().textSecondary).width('100%')
        Row({ space: 6 }) {
          ForEach(this.targetsForKind('claude'), (item: TargetSummary) => {
            Button(this.watchClaudeTargetId === item.targetId ? 'Claude · ' + item.alias + ' ✓' : 'Claude · ' + item.alias, { type: ButtonType.Capsule })
              .fontSize(TypeScale.caption).fontColor(this.watchClaudeTargetId === item.targetId ? this.colors().pageBackground : this.colors().purple)
              .backgroundColor(this.watchClaudeTargetId === item.targetId ? this.colors().purple : this.colors().purpleSoft)
              .enabled(this.assistantAuthorized() && item.granted)
              .onClick(() => this.watchClaudeTargetId = item.targetId)
              .layoutWeight(1)
          }, (item: TargetSummary) => item.targetId + '-watch-claude')
          if (this.targetsForKind('claude').length === 0) {
            Text('暂无已注册 Claude').fontSize(TypeScale.caption).fontColor(this.colors().textMuted)
          }
        }.width('100%')
      }
      Row({ space: 7 }) {
        Button('订阅 / 更新', { type: ButtonType.Capsule }).fontSize(11).fontColor(this.colors().pageBackground).backgroundColor(this.colors().accent)
          .enabled(!this.loading && this.assistantAuthorized() && this.selectedWatchRunId.length > 0)
          .onClick(() => this.watchSelectedRun(true)).layoutWeight(1)
        Button('取消订阅', { type: ButtonType.Capsule }).fontSize(11).fontColor(this.colors().danger).backgroundColor(this.colors().dangerSoft)
          .enabled(!this.loading && this.assistantAuthorized() && this.selectedWatchRunId.length > 0)
          .onClick(() => this.confirmThen('取消订阅', '这项实验之后的结束和减速提醒将不再推送。', '取消订阅', (): void => {
            this.watchSelectedRun(false);
          })).layoutWeight(1)
      }.width('100%')
      if (this.inboxSubscriptions.length > 0) {
        ForEach(this.inboxSubscriptions, (item: InboxSubscription) => this.subscriptionCard(item),
          (item: InboxSubscription) => item.runId)
      }
    }
    .width('100%').padding(Space.lg).backgroundColor(this.colors().panelBackground).borderRadius(Radius.card)
  }

  private selectTemplate(item: ExperimentTemplate): void {
    const previous: ExperimentTemplate | undefined =
      this.experimentTemplates.find((template: ExperimentTemplate) => template.templateId === this.selectedTemplateId);
    const untouched: boolean = this.experimentParameters.trim().length === 0 || this.experimentParameters.trim() === '{}' ||
      (previous !== undefined && this.experimentParameters === parameterSkeleton(previous));
    this.selectedTemplateId = item.templateId;
    if (untouched) {
      this.experimentParameters = parameterSkeleton(item);
    }
  }

  @Builder
  private templateCard(item: ExperimentTemplate): void {
    Column({ space: 4 }) {
      Row({ space: 6 }) {
        Text(item.title).fontSize(12).fontColor(this.colors().textPrimary).layoutWeight(1).maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis })
        Button(this.selectedTemplateId === item.templateId ? '已选' : '选择', { type: ButtonType.Capsule })
          .fontSize(TypeScale.caption).fontColor(this.selectedTemplateId === item.templateId ? this.colors().pageBackground : this.colors().accent)
          .backgroundColor(this.selectedTemplateId === item.templateId ? this.colors().accent : this.colors().accentSoft)
          .onClick(() => this.selectTemplate(item))
      }.width('100%')
      Text(item.templateId + ' · ' + item.repoId).fontSize(TypeScale.caption).fontColor(this.colors().textMuted).width('100%').maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis })
      if (item.parameters.length > 0) {
        Text('参数：' + item.parameters.map((parameter: ExperimentParameter) => parameter.name + (parameter.required ? '*' : '')).join(', '))
          .fontSize(TypeScale.caption).fontColor(this.colors().textSecondary).width('100%').maxLines(2).textOverflow({ overflow: TextOverflow.Ellipsis })
      } else {
        Text('无参数声明').fontSize(TypeScale.caption).fontColor(this.colors().textMuted).width('100%')
      }
    }.width('100%').padding(Space.md).backgroundColor(this.selectedTemplateId === item.templateId ? this.colors().accentSoft : this.colors().panelRaised)
      .border({ width: 1, color: this.selectedTemplateId === item.templateId ? this.colors().accent : Color.Transparent })
      .borderRadius(Radius.control).onClick(() => this.selectTemplate(item))
  }

  @Builder
  private queueCard(item: ExperimentQueueItem): void {
    Column({ space: 5 }) {
      Row({ space: 6 }) {
        Text(item.queueId.length > 0 ? item.queueId : '队列 ID 未回传').fontSize(11).fontColor(this.colors().textPrimary).layoutWeight(1)
        this.stateChip(item.state)
      }.width('100%')
      Text(item.templateId + ' · 优先级 ' + String(item.priority)).fontSize(TypeScale.caption).fontColor(this.colors().textSecondary).width('100%')
      Text(item.parameters).fontSize(TypeScale.caption).fontColor(this.colors().textMuted).width('100%').maxLines(2).textOverflow({ overflow: TextOverflow.Ellipsis })
      if (item.runId.length > 0) {
        Text('Run：' + item.runId).fontSize(TypeScale.caption).fontColor(this.colors().textMuted).width('100%')
      }
      if (item.state.toUpperCase() === 'DRAFT' || item.state.toUpperCase() === 'QUEUED' ||
        item.state.toUpperCase() === 'ASKED' || item.state.toUpperCase() === 'WAIT_MANUAL' ||
        item.state.toUpperCase() === 'WAIT_AUTO') {
        Row({ space: 7 }) {
          Button('让助理安排启动', { type: ButtonType.Capsule }).fontSize(TypeScale.caption).fontColor(this.colors().accent).backgroundColor(this.colors().accentSoft)
            .enabled(!this.loading && this.assistantAuthorized()).onClick(() => this.openAssistantPrompt('请安排启动队列项 ' + item.queueId + '，优先联系已授权的 Codex 会话。')).layoutWeight(1)
          Button('取消等待', { type: ButtonType.Capsule }).fontSize(TypeScale.caption).fontColor(this.colors().danger).backgroundColor(this.colors().dangerSoft)
            .enabled(!this.loading && this.assistantAuthorized())
            .onClick(() => this.confirmThen('取消等待', '将从电脑队列中取消「' + (item.queueId || item.templateId) + '」。', '取消等待',
              (): void => {
                this.cancelExperiment(item);
              })).layoutWeight(1)
        }.width('100%')
      }
      if (item.runId.length > 0 && item.state.length > 0 && item.state.toUpperCase() !== 'UNKNOWN') {
        Button('问助理为什么变慢', { type: ButtonType.Capsule }).fontSize(TypeScale.caption).fontColor(this.colors().warning).backgroundColor(this.colors().warningSoft)
          .enabled(!this.loading && this.assistantAuthorized()).onClick(() => this.openAssistantPrompt('请检查运行 ' + item.runId + ' 是否变慢，结合阶段、显卡利用率和 ETA 给我建议。')).width('100%')
      }
      ExperimentControls({
        state: item.state,
        requestId: item.requestId,
        priority: item.priority,
        authorised: this.assistantAuthorized(),
        resumeSupported: this.templateSupportsResume(item.templateId),
        busy: this.loading,
        themeMode: resolvedThemeMode(this.themePreference, this.systemThemeMode),
        actions: {
          onStop: () => { this.stopExperiment(item); },
          onRetry: () => { this.retryExperiment(item); },
          onResume: (checkpoint: string) => { this.resumeExperiment(item, checkpoint); },
          onPriority: (priority: number) => { this.changeExperimentPriority(item, priority); },
          onQuery: (requestId: string) => { this.queryOriginalExperiment(requestId); },
          onRefresh: () => { this.refreshExperiments(); }
        }
      })
    }.width('100%').padding(10).backgroundColor(this.colors().panelRaised).border({ width: 1, color: this.colors().border }).borderRadius(9)
  }

  @Builder
  private experimentManagementPanel(): void {
    Column({ space: 9 }) {
      Row({ space: 8 }) {
        this.sectionTitle('模板与队列', this.experimentTemplates.length > 0 ? String(this.experimentTemplates.length) + ' 个模板' : '服务端未返回')
        Button('刷新', { type: ButtonType.Capsule }).fontSize(TypeScale.caption).fontColor(this.colors().accent).backgroundColor(this.colors().accentSoft)
          .enabled(!this.loading).onClick(() => this.refreshExperiments())
      }.width('100%')
      Text('模板、参数和排队状态由电脑提供；手机不会接受路径或启动脚本。')
        .fontSize(11).fontColor(this.colors().textMuted).width('100%').lineHeight(17)
      if (this.experimentTemplates.length > 0) {
        ForEach(this.experimentTemplates, (item: ExperimentTemplate) => this.templateCard(item),
          (item: ExperimentTemplate) => item.templateId)
      } else {
        Text('电脑还没有可用模板。').fontSize(11).fontColor(this.colors().textMuted).width('100%')
      }
      Text('参数（JSON）').fontSize(TypeScale.footnote).fontColor(this.colors().textSecondary).width('100%')
      TextArea({ placeholder: '选择模板后会自动填入默认参数，例如 {"steps": 100}', text: this.experimentParameters })
        .constraintSize({ minHeight: 76, maxHeight: 180 }).fontSize(TypeScale.callout).fontFamily('monospace')
        .fontColor(this.colors().textPrimary).placeholderColor(this.colors().textMuted)
        .onChange((value: string) => this.experimentParameters = value)
        .backgroundColor(this.colors().panelMuted).borderRadius(Radius.field)
      Row({ space: 7 }) {
        TextInput({ placeholder: '优先级', text: this.experimentPriority }).height(38).fontSize(12).fontColor(this.colors().textPrimary)
          .type(InputType.Number).onChange((value: string) => this.experimentPriority = value)
          .backgroundColor(this.colors().panelMuted).border({ width: 1, color: this.colors().border }).borderRadius(8).layoutWeight(1)
        Button(this.experimentFallback ? '允许后备启动' : '仅委派 Codex', { type: ButtonType.Capsule }).fontSize(TypeScale.caption)
          .fontColor(this.experimentFallback ? this.colors().warning : this.colors().textSecondary).backgroundColor(this.experimentFallback ? this.colors().warningSoft : this.colors().panelMuted)
          .onClick(() => this.experimentFallback = !this.experimentFallback).layoutWeight(1)
        Button('提交实验', { type: ButtonType.Capsule }).fontSize(11).fontColor(this.colors().pageBackground).backgroundColor(this.colors().accent)
          .enabled(!this.loading && this.assistantAuthorized() && this.selectedTemplateId.length > 0)
          .onClick(() => this.enqueueSelectedExperiment()).layoutWeight(1)
      }.width('100%')
      if (this.experimentQueue.length > 0) {
        Text('等待中的队列').fontSize(12).fontColor(this.colors().textSecondary).width('100%')
        ForEach(this.experimentQueue, (item: ExperimentQueueItem) => this.queueCard(item),
          (item: ExperimentQueueItem) => item.queueId + item.updatedAt)
      } else {
        Text('当前没有等待中的实验。').fontSize(11).fontColor(this.colors().textMuted).width('100%')
      }
    }
    .width('100%').padding(Space.lg).backgroundColor(this.colors().panelBackground).borderRadius(Radius.card)
  }

  @Builder
  private runSelector(runs: Array<RunTelemetry>, comparison: boolean): void {
    Scroll() {
      Row({ space: 6 }) {
        ForEach(runs, (run: RunTelemetry) => {
          if (!comparison || run.id !== this.selectedRunId) {
            Button(run.experimentName || run.title, { type: ButtonType.Capsule })
              .fontSize(12)
              .fontColor(run.id === (comparison ? this.compareRunId : this.selectedRunId) ? this.colors().pageBackground : this.colors().accent)
              .backgroundColor(run.id === (comparison ? this.compareRunId : this.selectedRunId) ? this.colors().accent : this.colors().accentSoft)
              .onClick(() => {
                if (comparison) {
                  this.compareRunId = run.id;
                } else {
                  if (this.compareRunId === run.id) {
                    this.compareRunId = this.selectedRunId;
                  }
                  this.selectedRunId = run.id;
                }
              })
          }
        }, (run: RunTelemetry) => run.id)
      }
    }.scrollable(ScrollDirection.Horizontal).scrollBar(BarState.Off).width('100%')
  }

  @Builder
  private compareRow(label: string, first: string, second: string): void {
    Row({ space: 6 }) {
      Text(label).width(62).fontSize(11).fontColor(this.colors().textMuted)
      Text(first).layoutWeight(1).fontSize(12).fontColor(this.colors().accent)
      Text(second).layoutWeight(1).fontSize(12).fontColor(this.colors().teal)
    }.width('100%').alignItems(VerticalAlign.Top)
  }

  @Builder
  private compareRuns(first: RunTelemetry, second: RunTelemetry, updatedAt: string): void {
    Column({ space: 9 }) {
      this.compareRow('运行', first.title, second.title)
      this.compareRow('阶段', first.phase || '—', second.phase || '—')
      this.compareRow('进度', this.runProgressText(first), this.runProgressText(second))
      this.compareRow('吞吐',
        Number.isFinite(first.throughput) ? shortNumber(first.throughput) + ' ' + first.throughputUnit : '—',
        Number.isFinite(second.throughput) ? shortNumber(second.throughput) + ' ' + second.throughputUnit : '—')
      this.compareRow('Loss', reading(first.loss, 4, ''), reading(second.loss, 4, ''))
      this.compareRow('预计用时', this.runEtaText(first, updatedAt), this.runEtaText(second, updatedAt))
    }.width('100%').padding(12).backgroundColor(this.colors().panelRaised).borderRadius(10)
  }

  @Builder
  private experimentScope(label: string, count: number, history: boolean): void {
    Button({ type: ButtonType.Normal }) {
      Row({ space: 7 }) {
        Text(label).fontSize(14).fontWeight(this.experimentHistoryOpen === history ? FontWeight.Bold : FontWeight.Regular)
          .fontColor(this.experimentHistoryOpen === history ? this.colors().textPrimary : this.colors().textSecondary)
        Text(String(count)).fontSize(12).fontWeight(FontWeight.Medium).fontColor(this.colors().teal)
      }.justifyContent(FlexAlign.Center)
    }.layoutWeight(1).height(44).borderRadius(11).padding(0)
      .backgroundColor(this.experimentHistoryOpen === history ? this.colors().panelBackground : Color.Transparent)
      .accessibilityText(label + '，' + String(count) + ' 项' + (this.experimentHistoryOpen === history ? '，已选中' : ''))
      .onClick(() => this.experimentHistoryOpen = history)
  }

  @Builder
  private experimentTab(current: Array<RunTelemetry>, history: Array<RunTelemetry>, generatedAt: string): void {
    Column({ space: 12 }) {
      if (current.length > 0 && history.length > 0) {
        Row({ space: 4 }) {
          this.experimentScope('进行中', current.length, false)
          this.experimentScope('实验历史', history.length, true)
        }.width('100%').padding(4).backgroundColor(this.colors().panelRaised).borderRadius(14)
      } else if (current.length + history.length > 0) {
        this.sectionTitle(current.length > 0 ? '进行中的实验' : '实验历史', String(current.length || history.length) + ' 项')
      }
      if (history.length > 0 && (this.experimentHistoryOpen || current.length === 0)) {
        Column({ space: 3 }) {
          ForEach(history.slice(0, this.historyLimit), (run: RunTelemetry, index: number) => {
            if (index > 0) {
              Divider().strokeWidth(0.7).color(this.colors().border)
            }
            this.historyRunRow(run, generatedAt)
          }, (run: RunTelemetry) => this.runCardKey(run, generatedAt))
          if (history.length > this.historyLimit) {
            Button('查看更多历史').height(44).width('100%').fontSize(13).fontColor(this.colors().accent)
              .backgroundColor(this.colors().panelMuted).onClick(() => this.historyLimit += 10)
          }
        }.width('100%').padding({ left: 16, right: 16, top: 5, bottom: 5 })
          .backgroundColor(this.colors().panelBackground).borderRadius(16)
      } else if (current.length > 0) {
        ForEach(current, (run: RunTelemetry) => this.observationRunCard(run, this.forecastSnapshot(run, generatedAt)),
          (run: RunTelemetry) => this.runCardKey(run, generatedAt))
      } else if (this.monitor !== undefined) {
        EmptyState({
          icon: $r('sys.symbol.waveform'), title: '没有正在运行的实验', hint: '电脑上的训练启动后，进度和预计结束时间会显示在这里。',
          themeMode: this.themeMode()
        })
      }
      if (this.monitor !== undefined) {
        if (this.monitor.queue.length > 0) {
          Column({ space: 9 }) {
            this.sectionTitle('电脑排队顺序', String(this.monitor.queue.length) + ' 项')
            ForEach(this.monitor.queue, (item: MonitoredQueueItem, index: number) => {
              Row({ space: 8 }) {
                Text(String(index + 1)).fontSize(12).fontColor(this.colors().accent)
                Column({ space: 3 }) {
                  Text(item.title).fontSize(13).fontColor(this.colors().textPrimary)
                  Text(item.estimate.etaSeconds > 0 ?
                    '预计开始 ' + etaEndText(this.monitor!.generatedAt, item.estimate) : etaRemainingText(item.estimate))
                    .fontSize(11).fontColor(this.colors().textSecondary)
                }.layoutWeight(1).alignItems(HorizontalAlign.Start)
                this.stateChip(item.status)
              }.width('100%')
            }, (item: MonitoredQueueItem) => item.id + this.monitor?.generatedAt)
          }.width('100%').padding(12).backgroundColor(this.colors().panelBackground).borderRadius(12)
        }
        if (this.monitor.runs.length > 0) {
          Column({ space: 8 }) {
            Row({ space: 10 }) {
              Text('实验指标').fontSize(16).fontWeight(FontWeight.Medium).fontColor(this.colors().textPrimary)
              Text(this.selectedRun()?.experimentName || this.selectedRun()?.title || '')
                .fontSize(13).fontColor(this.colors().textSecondary).maxLines(1)
                .textOverflow({ overflow: TextOverflow.Ellipsis }).layoutWeight(1)
              SymbolGlyph(this.experimentMetricsOpen ? $r('sys.symbol.chevron_down') : $r('sys.symbol.chevron_right'))
                .fontSize(15).fontColor([this.colors().textSecondary])
            }.width('100%').height(44).onClick(() => this.experimentMetricsOpen = !this.experimentMetricsOpen)
            if (this.experimentMetricsOpen || this.comparingRuns) {
              if (this.monitor.runs.length > 1) {
                this.runSelector(this.monitor.runs, false)
              }
              if (this.experimentMetricsOpen && this.selectedRun() !== undefined) {
                this.curveCard(this.selectedRun()!)
              }
            }
          }.width('100%').padding({ left: 16, right: 16, top: 4, bottom: 8 })
            .backgroundColor(this.colors().panelBackground).borderRadius(15)
          if (this.monitor.runs.length > 1) {
            Button(this.comparingRuns ? '收起对比' : '与另一项实验对比', { type: ButtonType.Capsule })
              .fontColor(this.colors().teal).backgroundColor(this.colors().tealSoft).fontSize(12)
              .onClick(() => {
                this.comparingRuns = !this.comparingRuns;
                if (this.comparingRuns && this.monitor !== undefined &&
                  !this.monitor.runs.some((run: RunTelemetry) => run.id === this.compareRunId && run.id !== this.selectedRunId)) {
                  const other: RunTelemetry | undefined = this.monitor.runs.find((run: RunTelemetry) => run.id !== this.selectedRunId);
                  this.compareRunId = other !== undefined ? other.id : '';
                }
              })
            if (this.comparingRuns) {
              this.runSelector(this.monitor.runs, true)
              ForEach(this.monitor.runs.filter((run: RunTelemetry) => run.id === this.compareRunId && run.id !== this.selectedRunId),
                (run: RunTelemetry) => {
                  if (this.selectedRun() !== undefined && this.monitor !== undefined) {
                    this.compareRuns(this.selectedRun()!, run, this.monitor.generatedAt)
                  }
                }, (run: RunTelemetry) => run.id + this.selectedRunId + this.monitor?.generatedAt)
            }
          }
        }
      } else if (current.length === 0 && history.length === 0) {
        EmptyState({
          icon: $r('sys.symbol.waveform'), title: '暂时没有实验监测', hint: '请确认电脑已连接并开启实验监测。',
          actionLabel: '重新读取', busy: this.loading, themeMode: this.themeMode(),
          onAction: (): void => {
            this.refreshMonitor();
          }
        })
      }
      Row({ space: 8 }) {
        if (this.monitor !== undefined) {
          Button('刷新监测', { type: ButtonType.Capsule }).height(44).fontSize(13)
            .padding({ left: 16, right: 16 }).fontColor(this.colors().textSecondary)
            .backgroundColor(this.colors().panelBackground).enabled(!this.loading).onClick(() => this.refreshMonitor())
        }
        Button(this.experimentControlsOpen ? '收起管理与订阅' : '实验管理与订阅', { type: ButtonType.Capsule })
          .layoutWeight(1).height(44).fontSize(13).fontColor(this.colors().accent).backgroundColor(this.colors().accentSoft)
          .onClick(() => this.experimentControlsOpen = !this.experimentControlsOpen)
      }.width('100%')
      if (this.experimentControlsOpen) {
        this.experimentManagementPanel()
        this.subscriptionPanel()
      }
    }
    .width('100%').padding({ left: 16, right: 16, top: 8, bottom: 24 })
  }

  @Builder
  private deviceTab(): void {
    DevicePanel({
      device: this.monitor !== undefined ? this.monitor.device : EMPTY_DEVICE,
      available: this.monitor !== undefined,
      source: this.monitor !== undefined ? this.monitor.source : '',
      busy: this.loading,
      themeMode: this.themeMode(),
      onRefresh: (): void => {
        this.refreshMonitor();
      }
    })
  }

  @Builder
  private alertCard(item: MonitorAlert): void {
    Column({ space: 5 }) {
      Row({ space: 8 }) {
        Circle({ width: 7, height: 7 }).fill(this.statusTone(item.state))
        Text(item.title).fontSize(14).fontWeight(FontWeight.Medium).fontColor(this.colors().textPrimary)
          .layoutWeight(1).maxLines(2).textOverflow({ overflow: TextOverflow.Ellipsis })
        this.stateChip(item.state)
      }.width('100%')
      if (item.detail.length > 0) {
        Text(item.detail).fontSize(13).fontColor(this.colors().textSecondary).width('100%')
      }
      Text([localDateTime(item.createdAt), item.source].filter((part: string) => part.length > 0).join(' · '))
        .fontSize(11).fontColor(this.colors().textMuted).width('100%')
    }.width('100%').padding(15).backgroundColor(this.colors().panelBackground).borderRadius(14)
  }

  private inboxItemAction(item: InboxItem): string {
    if (item.kind === 'handoff_review') { return '查看并确认'; }
    if (item.kind === 'agent_reply') { return '查看协作回复'; }
    return item.kind === 'disk_low' ? '查看设备' : '查看实验';
  }

  @Builder
  private inboxCard(item: InboxItem): void {
    Column({ space: 6 }) {
      Button({ type: ButtonType.Normal }) {
        Row({ space: 10 }) {
          Circle({ width: 7, height: 7 }).fill(item.readAt.length > 0 ? this.colors().border : this.colors().accent)
          Column({ space: 5 }) {
            Text(item.title).fontSize(15).fontWeight(item.readAt.length > 0 ? FontWeight.Regular : FontWeight.Bold)
              .fontColor(this.colors().textPrimary).maxLines(2).textOverflow({ overflow: TextOverflow.Ellipsis }).width('100%')
            Text((item.readAt.length > 0 ? '已读' : '未读') + ' · ' + (localDateTime(item.createdAt) || '时间未报告'))
              .fontSize(11).fontColor(this.colors().textMuted).width('100%')
          }.alignItems(HorizontalAlign.Start).layoutWeight(1)
          SymbolGlyph($r('sys.symbol.chevron_right')).fontSize(13).fontColor([this.colors().textMuted])
        }.width('100%')
      }
      .width('100%').constraintSize({ minHeight: 60 }).padding({ top: 12, bottom: 12 }).backgroundColor(Color.Transparent)
      .enabled(!this.loading).onClick(() => this.openInboxItem(item))
      .accessibilityText(item.title + '，' + (item.readAt.length > 0 ? '已读，' : '未读，') + this.inboxItemAction(item))
      if ((item.kind === 'handoff_review' || item.kind === 'agent_reply') &&
        this.focusedDelivery !== undefined && this.focusedDelivery.requestId === item.runId) {
        this.collaborationNotice(this.focusedDelivery)
      }
    }.width('100%')
  }

  @Builder
  private inboxTab(): void {
    Column({ space: 12 }) {
      Row({ space: 8 }) {
        Column({ space: 2 }) {
          Text('通知').fontSize(19).fontWeight(FontWeight.Bold).fontColor(this.colors().textPrimary)
          Text(String(this.inboxItems.filter((item: InboxItem) => item.readAt.length === 0).length) + ' 条未读')
            .fontSize(12).fontColor(this.colors().textMuted)
        }.alignItems(HorizontalAlign.Start).layoutWeight(1)
        if (this.inboxPausedUntil.length > 0) {
          Button('恢复推送', { type: ButtonType.Capsule }).height(44).fontSize(12)
            .fontColor(this.colors().accent).backgroundColor(this.colors().accentSoft).onClick(() => this.pauseAlerts(0))
        } else {
          Button('静音 1 小时', { type: ButtonType.Capsule }).height(44).fontSize(12)
            .fontColor(this.colors().accent).backgroundColor(this.colors().panelRaised).onClick(() => this.pauseAlerts(1))
          Button('静音 8 小时', { type: ButtonType.Capsule }).height(44).fontSize(12)
            .fontColor(this.colors().accent).backgroundColor(this.colors().panelRaised).onClick(() => this.pauseAlerts(8))
        }
      }.width('100%')
      if (this.inboxPausedUntil.length > 0) {
        Text('静音至 ' + localDateTime(this.inboxPausedUntil)).fontSize(12).fontColor(this.colors().warning).width('100%')
      }
      if (this.inboxItems.length > 0) {
        Column() {
          ForEach(this.inboxItems, (item: InboxItem, index: number) => {
            if (index > 0) {
              Divider().strokeWidth(0.7).color(this.colors().border)
            }
            this.inboxCard(item)
          }, (item: InboxItem) => item.runId + item.kind + item.createdAt)
        }.width('100%').padding({ left: 14, right: 14 }).backgroundColor(this.colors().panelBackground).borderRadius(16)
      } else {
        EmptyState({
          icon: $r('sys.symbol.envelope'), title: '还没有提醒',
          hint: '订阅实验后，结束、失败和减速提醒会出现在这里。', themeMode: this.themeMode()
        })
      }
      if (this.monitor !== undefined && this.monitor.alerts.length > 0) {
        this.sectionTitle('监测提醒', String(this.monitor.alerts.length) + ' 条')
        ForEach(this.monitor.alerts, (item: MonitorAlert) => this.alertCard(item), (item: MonitorAlert) => item.id + item.createdAt)
      }
      if (this.inboxUpdatedAt.length > 0) {
        Text('更新于 ' + localDateTime(this.inboxUpdatedAt)).fontSize(11).fontColor(this.colors().textMuted).width('100%')
      }
    }.width('100%').padding({ left: 16, right: 16, top: 8, bottom: 24 })
  }

  @Builder
  private settingHeading(icon: Resource, title: string): void {
    Row({ space: 9 }) {
      SymbolGlyph(icon).fontSize(18).fontColor([this.colors().accent])
      Text(title).fontSize(17).fontWeight(FontWeight.Bold).fontColor(this.colors().textPrimary).layoutWeight(1)
    }.width('100%')
  }

  @Builder
  private themeChoice(mode: ThemePreference, label: string): void {
    Button({ type: ButtonType.Normal }) {
      Row({ space: 4 }) {
        if (this.themePreference === mode) {
          SymbolGlyph($r('sys.symbol.checkmark')).fontSize(12).fontColor([this.colors().accent])
        }
        Text(label).fontSize(13).fontWeight(FontWeight.Medium)
          .fontColor(this.themePreference === mode ? this.colors().accent : this.colors().textSecondary)
      }.justifyContent(FlexAlign.Center)
    }.height(46).borderRadius(11).padding(2).layoutWeight(1)
      .backgroundColor(this.themePreference === mode ? this.colors().accentSoft : this.colors().panelMuted)
      .accessibilityText(label + (this.themePreference === mode ? '，已选中' : ''))
      .onClick(() => {
        if (this.themePreference !== mode) {
          const context = this.getUIContext().getHostContext();
          if (context !== undefined) {
            applySystemAppearance(context.getApplicationContext(), mode);
          }
          this.themePreference = mode;
          this.setNotice(mode === 'system' ? '外观已跟随系统' : '已切换为' + label + '主题');
        }
      })
  }

  @Builder
  private settingValue(label: string, value: string, tone: string): void {
    Row({ space: 10 }) {
      Text(label).fontSize(13).fontColor(this.colors().textSecondary).layoutWeight(1)
      Text(value).fontSize(13).fontWeight(FontWeight.Medium).fontColor(tone)
    }.width('100%')
  }

  @Builder
  private settingsTab(): void {
    Column({ space: 12 }) {
      Column({ space: 12 }) {
        this.settingHeading($r('sys.symbol.paintpalette'), '外观')
        Row({ space: 8 }) {
          this.themeChoice('system', '跟随系统')
          this.themeChoice('light', '浅色')
          this.themeChoice('dark', '深色')
        }.width('100%')
      }.width('100%').padding(16).backgroundColor(this.colors().panelBackground).borderRadius(16)
      Column({ space: 12 }) {
        this.settingHeading($r('sys.symbol.bell'), '系统通知')
        this.settingValue('系统授权', this.pushSystemAuthorized ? '已开启' : '未开启或未检查', this.colors().textPrimary)
        this.settingValue('电脑端登记', this.pushStatusKnown ?
          (this.pushConfigured ? (this.pushRegistered ? '已登记' : '尚未登记') : '未配置') : '尚未读取', this.colors().textPrimary)
        if (this.pushStatusKnown) {
          Divider().color(this.colors().border)
          this.settingValue('推送服务', this.pushEnabled ? '开启' : '关闭', this.colors().textSecondary)
          this.settingValue('云端接收', this.pushCloudAccepted ? '已确认' : '尚未确认', this.colors().textSecondary)
          this.settingValue('设备送达', this.pushDeviceDelivered ? '已确认' : '尚未确认', this.colors().textSecondary)
        }
        Row({ space: 8 }) {
          Button(this.pushRegistered ? '撤销推送登记' : '开启系统通知', { type: ButtonType.Capsule })
            .height(44).fontSize(13)
            .fontColor(this.pushRegistered ? this.colors().danger : this.colors().pageBackground)
            .backgroundColor(this.pushRegistered ? this.colors().dangerSoft : this.colors().accent)
            .enabled(!this.loading && this.assistantAuthorized())
            .onClick(() => {
              if (this.pushRegistered) {
                this.confirmThen('关闭系统通知', '电脑将不再向这台手机推送提醒；收件箱内容仍会保留。', '关闭',
                  (): void => {
                    this.disablePush();
                  });
              } else {
                this.enablePush();
              }
            }).layoutWeight(1)
          Button('打开收件箱', { type: ButtonType.Capsule }).height(44).fontSize(13)
            .fontColor(this.colors().accent).backgroundColor(this.colors().panelRaised)
            .onClick(() => this.activeTab = 'inbox').layoutWeight(1)
        }.width('100%')
      }.width('100%').padding(16).backgroundColor(this.colors().panelBackground).borderRadius(16)
      Column({ space: 12 }) {
        this.settingHeading($r('sys.symbol.lock'), 'DeepSeek 助理')
        this.settingValue('电脑端密钥', this.keyState || '尚未读取', this.colors().textSecondary)
        Text(this.assistantAuthorized() ? '密钥保存在配对电脑上。' : '这台设备只有查看权限，需要以助理权限重新配对才能保存密钥。')
          .fontSize(12).fontColor(this.assistantAuthorized() ? this.colors().textMuted : this.colors().warning).width('100%')
        TextInput({ placeholder: 'DeepSeek API Key', text: this.dsKey })
          .height(46).fontSize(14).fontColor(this.colors().textPrimary).type(InputType.Password)
          .enabled(!this.loading && this.assistantAuthorized()).onChange((value: string) => this.dsKey = value)
          .backgroundColor(this.colors().panelMuted).border({ width: 1, color: this.colors().border }).borderRadius(10)
        Button(this.loading ? '验证中' : '验证并保存', { type: ButtonType.Capsule }).height(44).width('100%')
          .fontSize(13).fontColor(this.colors().accent).backgroundColor(this.colors().accentSoft)
          .enabled(!this.loading && this.assistantAuthorized() && this.dsKey.trim().length > 0)
          .onClick(() => this.saveKey())
        Divider().strokeWidth(0.7).color(this.colors().border)
        Row({ space: 10 }) {
          Text('桌面对话检索').fontSize(15).fontWeight(FontWeight.Medium)
            .fontColor(this.colors().textPrimary).layoutWeight(1)
          Button('去助理询问', { type: ButtonType.Capsule }).height(44).fontSize(13)
            .fontColor(this.colors().accent).backgroundColor(this.colors().accentSoft)
            .enabled(!this.loading && !this.chatSending && this.assistantAuthorized())
            .onClick(() => this.openDesktopSearch())
        }.width('100%')
        Text('在助理中可按关键词查找电脑已共享的 Claude 和 Codex 对话。').fontSize(12).lineHeight(18)
          .fontColor(this.colors().textSecondary).width('100%')
      }.width('100%').padding(16).backgroundColor(this.colors().panelBackground).borderRadius(16)
      if (this.assistantAuthorized()) {
        this.assistantTargetSettings()
      }
      GeminiSection({
        themeMode: this.themeMode(),
        onMessage: (text: string, isError: boolean): void => {
          if (isError) {
            this.setError(text);
          } else {
            this.setNotice(text);
          }
        }
      })
      Column({ space: 10 }) {
        this.settingHeading($r('sys.symbol.desktop'), '配对电脑')
        Text(this.host).fontSize(TypeScale.subhead).fontColor(this.colors().textPrimary).width('100%')
          .maxLines(2).textOverflow({ overflow: TextOverflow.Ellipsis }).copyOption(CopyOptions.LocalDevice)
        Text(this.assistantAuthorized() ? '这台手机已获助理权限。' : '这台手机仅可查看概览。')
          .fontSize(12).fontColor(this.colors().textMuted).width('100%')
        Button('断开并清除设备凭据', { type: ButtonType.Capsule }).width('100%').height(44).fontSize(13)
          .fontColor(this.colors().danger).backgroundColor(this.colors().dangerSoft)
          .onClick(() => this.confirmThen('断开这台手机', '将清除本机保存的设备凭据。之后需要在电脑上生成新的配对码才能重新连接。',
            '断开', (): void => {
              this.disconnect();
            }))
      }.width('100%').padding(16).backgroundColor(this.colors().panelBackground).borderRadius(16)

      Text('LabOps' + (this.appVersion.length > 0 ? ' ' + this.appVersion : '')).fontSize(TypeScale.caption)
        .fontColor(this.colors().textMuted).width('100%').textAlign(TextAlign.Center).padding({ top: Space.xs })
    }
    .width('100%').padding({ left: 16, right: 16, top: 8, bottom: 24 })
  }

  @Builder
  private currentTab(): void {
    if (this.activeTab === 'overview') {
      this.overviewTab();
    } else if (this.activeTab === 'assistant') {
      this.assistantTab();
    } else if (this.activeTab === 'experiment') {
      this.experimentTab(this.currentObservationRuns(), this.historyObservationRuns(), this.monitor?.generatedAt ?? this.overview?.updatedAt ?? '');
    } else if (this.activeTab === 'device') {
      this.deviceTab();
    } else if (this.activeTab === 'inbox') {
      this.inboxTab();
    } else {
      this.settingsTab();
    }
  }

  @Builder
  private hiddenView(): void {
    Column({ space: 10 }) {
      Text('LABOPS / 2.0').fontSize(19).fontWeight(FontWeight.Bold).fontColor(this.colors().textPrimary)
      Text('内容已隐藏').fontSize(17).fontColor(this.colors().textPrimary)
      Text('应用进入后台后不会在系统预览中显示任务标题、消息或提醒。').fontSize(13).fontColor(this.colors().textSecondary).lineHeight(20).width('100%')
    }
    .width('100%').padding({ left: 24, right: 24, top: 90 }).alignItems(HorizontalAlign.Start)
  }

  build(): void {
    Column() {
      if (this.appHidden) {
        this.hiddenView();
      } else if (this.bootstrapping) {
        Column({ space: 12 }) {
          LoadingProgress().color(this.colors().accent).width(34).height(34)
          Text('正在恢复安全配对…').fontSize(13).fontColor(this.colors().textSecondary)
        }.width('100%').layoutWeight(1).justifyContent(FlexAlign.Center)
      } else if (!this.paired) {
        this.pairingView();
      } else {
        if (this.activeTab === 'assistant') {
          this.assistantTab();
        } else {
          this.header();
          Refresh({ refreshing: $$this.pullRefreshing }) {
            Scroll() {
              this.currentTab();
            }
            .align(Alignment.Top)
            .scrollBar(BarState.Off)
            .edgeEffect(EdgeEffect.Spring, { alwaysEnabled: true })
            .width('100%').height('100%')
          }
          .onRefreshing(() => {
            this.pullToRefresh();
          })
          .layoutWeight(1)
          this.navigationBar();
        }
      }
    }
    .width('100%')
    .height('100%')
    .backgroundColor(this.colors().pageBackground)
    .bindContentCover(this.overviewDetailItem !== undefined && !this.appHidden, this.overviewDetailsCover(), {
      backgroundColor: this.colors().pageBackground,
      onWillDismiss: (action: DismissContentCoverAction): void => {
        action.dismiss();
        this.closeOverviewDetails();
      }
    })
  }
}
