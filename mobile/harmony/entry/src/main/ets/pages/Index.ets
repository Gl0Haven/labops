import { MobileClient, MobileClientError, Overview, OverviewItem } from '../data/MobileClient';
import { OverviewDetailsPanel } from '../components/OverviewDetails';
import { resolvedThemeMode, ThemeMode, ThemePalette, ThemePreference, themePalette } from '../theme/Theme';
import {
  DashboardItem,
  OverviewCategory,
  categoryAccent,
  categoryStateLabel,
  stateBackground,
  stateColor
} from '../data/OverviewPresentation';

interface OverviewRoute {
  demo?: boolean;
}

@Entry
@Component
struct Index {
  @StorageProp('themePreference') themePreference: ThemePreference = 'system';
  @StorageProp('systemThemeMode') systemThemeMode: ThemeMode = 'light';
  @StorageLink('appHidden') @Watch('onAppHiddenChanged') appHidden: boolean = false;
  @State host: string = '';
  @State code: string = '';
  @State connected: boolean = false;
  @State demoMode: boolean = false;
  @State loading: boolean = false;
  @State bootstrapping: boolean = true;
  @State message: string = '';
  @State messageIsError: boolean = false;
  @State dataStale: boolean = false;
  @State overview: Overview | undefined = undefined;
  @State searchQuery: string = '';
  @State selectedCategory: string = 'all';
  @State selectedStatus: string = 'all';
  @State detailItem: DashboardItem | undefined = undefined;

  private readonly client: MobileClient = new MobileClient();
  private visibilityEpoch: number = 0;
  private requestEpoch: number = 0;
  private demoFromPairing: boolean = false;

  private colors(): ThemePalette {
    return themePalette(resolvedThemeMode(this.themePreference, this.systemThemeMode));
  }

  aboutToAppear(): void {
    const params = this.getUIContext().getRouter().getParams() as OverviewRoute;
    this.demoFromPairing = params?.demo === true;
    if (this.demoFromPairing) {
      this.bootstrapping = false;
      this.enterDemo();
      return;
    }
    this.bootstrap();
  }

  onPageShow(): void {
    this.visibilityEpoch += 1;
    if (!this.appHidden && this.connected && !this.loading) {
      this.refresh();
    }
  }

  onPageHide(): void {
    this.visibilityEpoch += 1;
    this.requestEpoch += 1;
    this.loading = false;
    this.closeDetails();
  }

  private onAppHiddenChanged(): void {
    if (this.appHidden) {
      this.closeDetails();
    }
  }

  private async bootstrap(): Promise<void> {
    this.bootstrapping = true;
    try {
      const credentials = await this.client.loadCredentials();
      if (credentials !== undefined) {
        this.host = credentials.host;
        this.connected = true;
        if (!this.appHidden) {
          await this.refresh();
        }
      }
    } catch (error) {
      this.setError(error instanceof MobileClientError ? error : undefined, '安全凭据不可用，请重新配对');
    } finally {
      this.bootstrapping = false;
    }
  }

  private async pair(): Promise<void> {
    if (this.loading || this.bootstrapping || this.demoMode || this.appHidden) {
      return;
    }
    // 换服务前先失效旧请求并清掉旧概览，避免新连接期间短暂显示旧数据。
    this.requestEpoch += 1;
    this.overview = undefined;
    this.dataStale = false;
    this.loading = true;
    this.message = '';
    try {
      const credentials = await this.client.pair(this.host, this.code);
      this.host = credentials.host;
      this.code = '';
      this.connected = true;
      this.dataStale = false;
      this.message = '已安全连接，正在读取最新概览';
      this.messageIsError = false;
      this.loading = false;
      if (!this.appHidden) {
        await this.refresh();
      }
    } catch (error) {
      this.setError(error instanceof MobileClientError ? error : undefined, '配对失败，请检查输入');
    } finally {
      this.loading = false;
    }
  }

  private async refresh(): Promise<void> {
    if (!this.connected || this.appHidden || this.loading) {
      return;
    }
    const visibilityEpoch: number = this.visibilityEpoch;
    const requestEpoch: number = this.requestEpoch + 1;
    this.requestEpoch = requestEpoch;
    this.loading = true;
    try {
      const nextOverview: Overview = await this.client.overview();
      if (requestEpoch !== this.requestEpoch || visibilityEpoch !== this.visibilityEpoch || this.appHidden || !this.connected) {
        return;
      }
      this.overview = nextOverview;
      this.dataStale = false;
      this.message = '';
      this.messageIsError = false;
    } catch (error) {
      if (requestEpoch !== this.requestEpoch || visibilityEpoch !== this.visibilityEpoch || this.appHidden) {
        return;
      }
      if (error instanceof MobileClientError && error.kind === 'unauthorized') {
        this.connected = false;
        this.overview = undefined;
        this.dataStale = false;
        try {
          await this.client.clearCredentials();
        } catch (clearError) {
          // 连接已失效，仍然不在界面保留业务数据。
        }
      } else {
        // 网络短暂中断时保留上次成功数据，并明确标注它不是实时结果。
        this.dataStale = this.overview !== undefined;
      }
      this.setError(error instanceof MobileClientError ? error : undefined, '刷新失败，请稍后重试');
    } finally {
      if (requestEpoch === this.requestEpoch) {
        this.loading = false;
      }
    }
  }

  private async disconnect(): Promise<void> {
    this.requestEpoch += 1;
    this.loading = true;
    this.closeDetails();
    this.overview = undefined;
    this.connected = false;
    this.host = '';
    this.code = '';
    this.dataStale = false;
    this.searchQuery = '';
    this.selectedCategory = 'all';
    this.selectedStatus = 'all';
    try {
      await this.client.clearCredentials();
      this.message = '已断开连接，可重新配对其他服务';
      this.messageIsError = false;
    } catch (error) {
      this.setError(error instanceof MobileClientError ? error : undefined, '凭据清理失败，请稍后重试');
    } finally {
      this.loading = false;
    }
  }

  private setError(error: MobileClientError | undefined, fallback: string): void {
    this.message = error !== undefined ? error.message : fallback;
    this.messageIsError = true;
  }

  private enterDemo(): void {
    if (this.bootstrapping || this.loading || this.connected || this.appHidden || this.demoMode) {
      return;
    }
    // 演示模式完全使用本地固定数据，不读取凭据，也不发起网络请求。
    this.demoMode = true;
    this.connected = false;
    this.loading = false;
    this.message = '';
    this.messageIsError = false;
    this.dataStale = false;
    this.searchQuery = '';
    this.selectedCategory = 'all';
    this.selectedStatus = 'all';
    this.overview = {
      updatedAt: '演示数据',
      tasks: [
        { title: '演示任务：整理实验记录', state: 'ACTIVE' },
        { title: '演示任务：准备审查材料', state: 'READY_FOR_INTEGRATION' }
      ],
      runs: [
        { title: '演示运行：nightly-check', state: 'running' }
      ],
      queue: [
        { title: '演示队列：GPU 任务', state: 'QUEUED' }
      ],
      alerts: [
        { title: '演示提醒：等待处理', state: 'PENDING' }
      ]
    };
  }

  private exitDemo(): void {
    if (this.demoFromPairing) {
      this.closeDetails();
      this.getUIContext().getRouter().back();
      return;
    }
    this.demoMode = false;
    this.connected = false;
    this.loading = false;
    this.overview = undefined;
    this.searchQuery = '';
    this.selectedCategory = 'all';
    this.selectedStatus = 'all';
    this.message = '';
    this.messageIsError = false;
    this.closeDetails();
  }

  private openDetails(item: DashboardItem): void {
    if (this.appHidden) {
      return;
    }
    this.detailItem = item;
  }

  private closeDetails(): void {
    this.detailItem = undefined;
  }

  @Builder
  private overviewDetailsCover(): void {
    if (this.detailItem !== undefined) {
      OverviewDetailsPanel({
        item: this.detailItem,
        category: this.detailItem.category,
        palette: this.colors(),
        onClose: (): void => this.closeDetails()
      });
    }
  }

  private appendItems(
    target: Array<DashboardItem>,
    source: Array<OverviewItem>,
    category: OverviewCategory,
    categoryLabel: string,
    accent: string
  ): void {
    for (let index: number = 0; index < source.length; index += 1) {
      const item: OverviewItem = source[index];
      target.push({
        title: item.title,
        state: item.state,
        project: item.project,
        reference: item.reference,
        createdAt: item.createdAt,
        updatedAt: item.updatedAt,
        round: item.round,
        category: category,
        categoryLabel: categoryLabel,
        accent: accent,
        key: category + '-' + String(index) + '-' + item.title
      });
    }
  }

  private allItems(): Array<DashboardItem> {
    const items: Array<DashboardItem> = [];
    if (this.overview === undefined) {
      return items;
    }
    this.appendItems(items, this.overview.tasks, 'tasks', '任务', this.colors().accent);
    this.appendItems(items, this.overview.runs, 'runs', '运行', this.colors().purple);
    this.appendItems(items, this.overview.queue, 'queue', '队列', this.colors().teal);
    this.appendItems(items, this.overview.alerts, 'alerts', '提醒', this.colors().warning);
    return items;
  }

  private matchesStatus(value: string): boolean {
    if (this.selectedStatus === 'all') {
      return true;
    }
    const normalized: string = value.trim().toUpperCase();
    if (this.selectedStatus === 'active') {
      return ['ACTIVE', 'RUNNING', 'VERIFYING', 'REVIEWING', 'QUEUED', 'LAUNCHING', 'LAUNCHED', 'ACCEPTED'].indexOf(normalized) >= 0;
    }
    if (this.selectedStatus === 'attention') {
      return ['FAILED', 'BLOCKED', 'REJECTED', 'LAUNCH_FAILED', 'UNKNOWN', 'ORPHANED', 'PENDING', 'WAIT_MANUAL', 'WAIT_AUTO', 'LAUNCH_INCOMPLETE'].indexOf(normalized) >= 0;
    }
    return ['COMPLETED', 'INTEGRATED', 'CLOSED', 'SENT', 'MERGED', 'CANCELLED', 'STOPPED', 'ABANDONED'].indexOf(normalized) >= 0;
  }

  private filteredItems(): Array<DashboardItem> {
    const query: string = this.searchQuery.trim().toLowerCase();
    const result: Array<DashboardItem> = [];
    const items: Array<DashboardItem> = this.allItems();
    for (let index: number = 0; index < items.length; index += 1) {
      const item: DashboardItem = items[index];
      if (this.selectedCategory !== 'all' && item.category !== this.selectedCategory) {
        continue;
      }
      if (!this.matchesStatus(item.state)) {
        continue;
      }
      if (query.length > 0 && item.title.toLowerCase().indexOf(query) < 0 &&
        categoryStateLabel(item.category, item.state).toLowerCase().indexOf(query) < 0 &&
        item.categoryLabel.toLowerCase().indexOf(query) < 0) {
        continue;
      }
      result.push(item);
    }
    return result;
  }

  private hasFilters(): boolean {
    return this.searchQuery.trim().length > 0 || this.selectedCategory !== 'all' || this.selectedStatus !== 'all';
  }

  @Builder
  statusBanner(): void {
    if (this.message.length > 0) {
      Row({ space: 10 }) {
        Circle({ width: 8, height: 8 })
          .fill(this.messageIsError ? this.colors().danger : this.colors().teal)
        Text(this.message)
          .fontSize(13)
          .fontColor(this.messageIsError ? this.colors().danger : this.colors().teal)
          .maxLines(2)
          .textOverflow({ overflow: TextOverflow.Ellipsis })
          .layoutWeight(1)
        if (this.messageIsError && this.connected && !this.loading) {
          Button('重试', { type: ButtonType.Capsule })
            .fontSize(13)
            .fontColor(this.colors().accent)
            .backgroundColor(this.colors().accentSoft)
            .onClick(() => this.refresh())
        }
      }
      .width('100%')
      .padding({ left: 14, right: 14, top: 11, bottom: 11 })
      .backgroundColor(this.messageIsError ? this.colors().dangerSoft : this.colors().tealSoft)
      .borderRadius(12)
    }
  }

  @Builder
  loadingView(label: string): void {
    Column({ space: 12 }) {
      LoadingProgress()
        .color(this.colors().accent)
        .width(36)
        .height(36)
      Text(label)
        .fontSize(14)
        .fontColor(this.colors().textSecondary)
    }
    .width('100%')
    .padding({ top: 42, bottom: 42 })
  }

  @Builder
  brandHeader(subtitle: string): void {
    Row({ space: 10 }) {
      Image($r('app.media.labops_icon'))
        .width(38)
        .height(38)
        .borderRadius(10)
      Column({ space: 2 }) {
        Text('Labops')
          .fontSize(19)
          .fontWeight(FontWeight.Bold)
          .fontColor(this.colors().accent)
        Text(subtitle)
          .fontSize(12)
          .fontColor(this.colors().textSecondary)
      }
      .alignItems(HorizontalAlign.Start)
      .layoutWeight(1)
    }
    .width('100%')
  }

  @Builder
  pairingView(): void {
    Column({ space: 12 }) {
      this.brandHeader('只读连接 · 任务与运行概览')

      Text('连接你的 Labops 服务')
        .fontSize(24)
        .fontWeight(FontWeight.Bold)
        .fontColor(this.colors().textPrimary)
        .width('100%')

      Column({ space: 9 }) {
        Text('电脑地址')
          .fontSize(13)
          .fontColor(this.colors().textSecondary)
          .width('100%')
        TextInput({ placeholder: '例如: monitor.example.ts.net', text: this.host })
          .height(48)
          .fontSize(16)
          .fontColor(this.colors().textPrimary)
          .placeholderColor(this.colors().textMuted)
          .type(InputType.Normal)
          .onChange((value: string) => this.host = value)
          .padding({ left: 14, right: 14 })
          .backgroundColor(this.colors().panelBackground)
          .border({ width: 1, color: this.colors().border })
          .borderRadius(12)
        Text('一次性配对码')
          .fontSize(13)
          .fontColor(this.colors().textSecondary)
          .width('100%')
          .margin({ top: 2 })
        TextInput({ placeholder: '在电脑执行 .\\labops.cmd mobile pair 获取', text: this.code })
          .height(48)
          .fontSize(16)
          .fontColor(this.colors().textPrimary)
          .placeholderColor(this.colors().textMuted)
          .type(InputType.Password)
          .onChange((value: string) => this.code = value)
          .padding({ left: 14, right: 14 })
          .backgroundColor(this.colors().panelBackground)
          .border({ width: 1, color: this.colors().border })
          .borderRadius(12)
        Button(this.loading ? '正在建立安全连接…' : '连接服务', { type: ButtonType.Capsule })
          .width('100%')
          .height(48)
          .fontSize(16)
          .fontColor(this.colors().pageBackground)
          .backgroundColor(this.colors().accent)
          .enabled(!this.loading && !this.bootstrapping && !this.demoMode && !this.appHidden)
          .onClick(() => this.pair())
      }
      .width('100%')
      .padding(14)
      .backgroundColor(this.colors().panelBackground)
      .borderRadius(16)
      .border({ width: 1, color: this.colors().border })

      this.statusBanner()

      Button('先体验演示（不连接服务器）', { type: ButtonType.Normal })
        .width('100%')
        .height(44)
        .fontSize(14)
        .fontColor(this.colors().accent)
        .backgroundColor(this.colors().accentSoft)
        .borderRadius(12)
        .enabled(!this.loading && !this.bootstrapping && !this.connected && !this.appHidden && !this.demoMode)
        .onClick(() => this.enterDemo())

      Text('仅接受有效 HTTPS 证书；配对码十分钟内有效且只能使用一次。')
        .fontSize(12)
        .fontColor(this.colors().textSecondary)
        .width('100%')
        .lineHeight(18)
    }
    .width('100%')
    .padding({ left: 16, right: 16, top: 18, bottom: 24 })
  }

  @Builder
  summaryCard(title: string, count: number, accent: string): void {
    Column({ space: 4 }) {
      Text(String(count))
        .fontSize(24)
        .fontWeight(FontWeight.Bold)
        .fontColor(this.colors().textPrimary)
      Text(title)
        .fontSize(12)
        .fontColor(accent)
    }
    .alignItems(HorizontalAlign.Start)
    .layoutWeight(1)
    .padding({ left: 13, right: 13, top: 12, bottom: 12 })
    .backgroundColor(this.colors().panelBackground)
    .borderRadius(14)
    .border({ width: 1, color: this.colors().border })
  }

  @Builder
  summaryCards(): void {
    if (this.overview !== undefined) {
      Row({ space: 8 }) {
        this.summaryCard('任务', this.overview.tasks.length, this.colors().accent)
        this.summaryCard('运行', this.overview.runs.length, this.colors().purple)
      }
      .width('100%')
      Row({ space: 8 }) {
        this.summaryCard('队列', this.overview.queue.length, this.colors().teal)
        this.summaryCard('提醒', this.overview.alerts.length, this.colors().warning)
      }
      .width('100%')
    }
  }

  @Builder
  syncMeta(): void {
    if (this.overview !== undefined) {
      Row({ space: 8 }) {
        Text(this.dataStale ? '显示上次成功读取的数据' : '数据已同步')
          .fontSize(12)
          .fontColor(this.dataStale ? this.colors().warning : this.colors().textSecondary)
        Text(this.dataStale ? '' : this.overview.updatedAt)
          .fontSize(12)
          .fontColor(this.colors().textSecondary)
          .layoutWeight(1)
          .textAlign(TextAlign.End)
      }
      .width('100%')
    }
  }

  @Builder
  overviewErrorView(): void {
    Column({ space: 10 }) {
      Text('暂时无法获取概览')
        .fontSize(16)
        .fontWeight(FontWeight.Medium)
        .fontColor(this.colors().textPrimary)
      Text('请确认电脑端 mobile serve 正在运行，然后重试。')
        .fontSize(13)
        .fontColor(this.colors().textSecondary)
        .width('100%')
        .textAlign(TextAlign.Center)
      Button('重新读取', { type: ButtonType.Capsule })
        .fontSize(14)
        .fontColor(this.colors().accent)
        .backgroundColor(this.colors().accentSoft)
        .onClick(() => this.refresh())
    }
    .width('100%')
    .padding({ top: 30, bottom: 30, left: 18, right: 18 })
    .backgroundColor(this.colors().panelBackground)
    .borderRadius(16)
    .alignItems(HorizontalAlign.Center)
  }

  @Builder
  overviewContent(showSyncMeta: boolean): void {
    if (this.overview !== undefined) {
      this.summaryCards()
      if (showSyncMeta) {
        this.syncMeta()
      }
      this.searchAndFilters()
      this.dashboardList()
    } else if (this.loading) {
      this.loadingView('正在读取概览…')
    } else {
      this.overviewErrorView()
    }
  }

  @Builder
  filterChip(label: string, value: string, selected: boolean): void {
    Button(label, { type: ButtonType.Capsule })
      .fontSize(13)
      .fontColor(selected ? this.colors().accent : this.colors().textSecondary)
      .backgroundColor(selected ? this.colors().accentSoft : this.colors().panelBackground)
      .border({ width: 1, color: selected ? this.colors().accent : this.colors().border })
      .onClick(() => {
        if (value === 'all' || value === 'tasks' || value === 'runs' || value === 'queue' || value === 'alerts') {
          this.selectedCategory = value;
        } else {
          this.selectedStatus = value;
        }
      })
  }

  @Builder
  searchAndFilters(): void {
    Column({ space: 10 }) {
      Row({ space: 8 }) {
        TextInput({ placeholder: '搜索名称、类型或状态', text: this.searchQuery })
          .height(44)
          .fontSize(15)
          .fontColor(this.colors().textPrimary)
          .placeholderColor(this.colors().textMuted)
          .type(InputType.Normal)
          .onChange((value: string) => this.searchQuery = value)
          .padding({ left: 13, right: 13 })
          .backgroundColor(this.colors().panelMuted)
          .border({ width: 1, color: this.colors().border })
          .borderRadius(11)
          .layoutWeight(1)
        if (this.searchQuery.length > 0) {
          Button('清除', { type: ButtonType.Capsule })
            .fontSize(13)
            .fontColor(this.colors().textSecondary)
            .backgroundColor(this.colors().border)
            .onClick(() => this.searchQuery = '')
        }
      }
      .width('100%')

      Text('分类')
        .fontSize(12)
        .fontColor(this.colors().textSecondary)
        .width('100%')
      Scroll() {
        Row({ space: 8 }) {
          this.filterChip('全部', 'all', this.selectedCategory === 'all')
          this.filterChip('任务', 'tasks', this.selectedCategory === 'tasks')
          this.filterChip('运行', 'runs', this.selectedCategory === 'runs')
          this.filterChip('队列', 'queue', this.selectedCategory === 'queue')
          this.filterChip('提醒', 'alerts', this.selectedCategory === 'alerts')
        }
      }
      .scrollable(ScrollDirection.Horizontal)
      .scrollBar(BarState.Off)
      .width('100%')

      Text('状态')
        .fontSize(12)
        .fontColor(this.colors().textSecondary)
        .width('100%')
      Scroll() {
        Row({ space: 8 }) {
          this.filterChip('全部', 'all', this.selectedStatus === 'all')
          this.filterChip('进行中', 'active', this.selectedStatus === 'active')
          this.filterChip('需关注', 'attention', this.selectedStatus === 'attention')
          this.filterChip('已完成', 'done', this.selectedStatus === 'done')
        }
      }
      .scrollable(ScrollDirection.Horizontal)
      .scrollBar(BarState.Off)
      .width('100%')
    }
    .width('100%')
    .padding(14)
    .backgroundColor(this.colors().panelBackground)
    .borderRadius(16)
  }

  @Builder
  dashboardItem(item: DashboardItem): void {
    Row({ space: 11 }) {
      Circle({ width: 8, height: 8 })
        .fill(categoryAccent(item.category, this.colors()))
        .margin({ top: 5 })
      Column({ space: 7 }) {
        Row({ space: 8 }) {
          Text(item.categoryLabel)
            .fontSize(12)
            .fontColor(categoryAccent(item.category, this.colors()))
            .padding({ left: 7, right: 7, top: 3, bottom: 3 })
            .backgroundColor(this.colors().panelRaised)
            .borderRadius(5)
          Text(categoryStateLabel(item.category, item.state))
            .fontSize(12)
            .fontColor(stateColor(item.state, this.colors()))
            .padding({ left: 7, right: 7, top: 3, bottom: 3 })
            .backgroundColor(stateBackground(item.state, this.colors()))
            .borderRadius(5)
        }
        Text(item.title)
          .fontSize(15)
          .fontColor(this.colors().textPrimary)
          .maxLines(2)
          .textOverflow({ overflow: TextOverflow.Ellipsis })
          .width('100%')
      }
      .alignItems(HorizontalAlign.Start)
      .layoutWeight(1)
      Text('详情 ›')
        .fontSize(11)
        .fontColor(this.colors().accent)
        .margin({ left: 4 })
    }
    .width('100%')
    .padding({ left: 12, right: 12, top: 12, bottom: 12 })
    .backgroundColor(this.colors().panelMuted)
    .borderRadius(12)
    .border({ width: 1, color: this.colors().border })
    .onClick(() => this.openDetails(item))
  }

  @Builder
  emptyContent(): void {
    Column({ space: 8 }) {
      Text(this.hasFilters() ? '没有匹配内容' : '当前还没有可展示内容')
        .fontSize(16)
        .fontWeight(FontWeight.Medium)
        .fontColor(this.colors().textPrimary)
      Text(this.hasFilters() ? '试试清除搜索词或切换筛选条件。' : '服务端会在有任务、运行、队列或提醒时显示在这里。')
        .fontSize(13)
        .fontColor(this.colors().textSecondary)
        .width('100%')
        .textAlign(TextAlign.Center)
      if (this.hasFilters()) {
        Button('清除筛选', { type: ButtonType.Capsule })
          .fontSize(13)
          .fontColor(this.colors().accent)
          .backgroundColor(this.colors().accentSoft)
          .onClick(() => {
            this.searchQuery = '';
            this.selectedCategory = 'all';
            this.selectedStatus = 'all';
          })
      }
    }
    .width('100%')
    .padding({ top: 28, bottom: 28, left: 16, right: 16 })
    .alignItems(HorizontalAlign.Center)
  }

  @Builder
  dashboardList(): void {
    Column({ space: 10 }) {
      Row() {
        Text('可浏览内容')
          .fontSize(17)
          .fontWeight(FontWeight.Medium)
          .fontColor(this.colors().textPrimary)
        Text(String(this.filteredItems().length) + ' 条')
          .fontSize(13)
          .fontColor(this.colors().textSecondary)
          .margin({ left: 7 })
      }
      .width('100%')
      .justifyContent(FlexAlign.Start)
      if (this.filteredItems().length === 0) {
        this.emptyContent()
      } else {
        ForEach(this.filteredItems(), (item: DashboardItem) => {
          this.dashboardItem(item)
        }, (item: DashboardItem) => item.key)
      }
    }
    .width('100%')
    .padding(14)
    .backgroundColor(this.colors().panelBackground)
    .borderRadius(16)
  }

  @Builder
  demoView(): void {
    Column({ space: 14 }) {
      Row({ space: 10 }) {
        Column() {
          Row({ space: 8 }) {
            Text('演示预览')
              .fontSize(28)
              .fontWeight(FontWeight.Bold)
              .fontColor(this.colors().textPrimary)
            Text('演示数据')
              .fontSize(12)
              .fontColor(this.colors().warning)
              .padding({ left: 8, right: 8, top: 4, bottom: 4 })
              .backgroundColor(this.colors().warningSoft)
              .borderRadius(8)
          }
          Text('不连接服务器 · 不使用真实凭据')
            .fontSize(12)
            .fontColor(this.colors().textSecondary)
            .margin({ top: 5 })
        }
        .alignItems(HorizontalAlign.Start)
        .layoutWeight(1)
      }
      .width('100%')

      Column({ space: 7 }) {
        Text('这是本地固定的虚构数据，用来熟悉浏览、搜索和筛选。')
          .fontSize(13)
          .fontColor(this.colors().textPrimary)
          .width('100%')
        Text('返回配对后，演示内容会立即清除。')
          .fontSize(12)
          .fontColor(this.colors().textSecondary)
          .width('100%')
      }
      .width('100%')
      .padding(14)
      .backgroundColor(this.colors().warningSoft)
      .borderRadius(14)

      this.overviewContent(false)

      Button('返回配对', { type: ButtonType.Normal })
        .width('100%')
        .height(44)
        .fontSize(14)
        .fontColor(this.colors().accent)
        .backgroundColor(this.colors().accentSoft)
        .borderRadius(12)
        .onClick(() => this.exitDemo())
    }
    .width('100%')
    .padding({ left: 16, right: 16, top: 22, bottom: 30 })
  }

  @Builder
  connectedView(): void {
    Column({ space: 14 }) {
      Row({ space: 10 }) {
        Image($r('app.media.labops_icon'))
          .width(38)
          .height(38)
          .borderRadius(10)
        Column() {
          Row({ space: 8 }) {
            Text('概览')
              .fontSize(28)
              .fontWeight(FontWeight.Bold)
              .fontColor(this.colors().textPrimary)
            Row({ space: 5 }) {
              Circle({ width: 7, height: 7 })
                .fill(this.colors().teal)
              Text('已连接')
                .fontSize(12)
                .fontColor(this.colors().teal)
            }
            .padding({ left: 8, right: 8, top: 4, bottom: 4 })
            .backgroundColor(this.colors().tealSoft)
            .borderRadius(8)
          }
          Text(this.host)
            .fontSize(12)
            .fontColor(this.colors().textSecondary)
            .margin({ top: 5 })
            .maxLines(1)
            .textOverflow({ overflow: TextOverflow.Ellipsis })
            .width('100%')
        }
        .alignItems(HorizontalAlign.Start)
        .layoutWeight(1)
        Button(this.loading ? '刷新中…' : '刷新', { type: ButtonType.Capsule })
          .fontSize(14)
          .fontColor(this.colors().accent)
          .backgroundColor(this.colors().accentSoft)
          .enabled(!this.loading)
          .onClick(() => this.refresh())
      }
      .width('100%')

      this.statusBanner()

      this.overviewContent(true)

      Button('断开并更换服务', { type: ButtonType.Normal })
        .width('100%')
        .height(44)
        .fontSize(14)
        .fontColor(this.colors().danger)
        .backgroundColor(this.colors().dangerSoft)
        .borderRadius(12)
        .enabled(!this.loading)
        .onClick(() => this.disconnect())
    }
    .width('100%')
    .padding({ left: 16, right: 16, top: 22, bottom: 30 })
  }

  @Builder
  hiddenView(): void {
    Column({ space: 12 }) {
      this.brandHeader('隐私保护')
      Text('内容已隐藏')
        .fontSize(17)
        .fontColor(this.colors().textPrimary)
      Text('应用进入后台后不会在系统预览中显示任务标题和提醒。返回应用后可继续查看。')
        .fontSize(13)
        .fontColor(this.colors().textSecondary)
        .width('100%')
        .lineHeight(20)
    }
    .width('100%')
    .padding({ left: 24, right: 24, top: 86 })
  }

  build(): void {
    Column() {
      if (this.appHidden) {
        this.hiddenView()
      } else {
        Scroll() {
          if (this.bootstrapping) {
            this.loadingView('正在恢复上次连接…')
          } else if (this.demoMode) {
            this.demoView()
          } else if (this.connected) {
            this.connectedView()
          } else {
            this.pairingView()
          }
        }
        .scrollBar(BarState.Off)
        .layoutWeight(1)
      }
    }
    .width('100%')
    .height('100%')
    .backgroundColor(this.colors().pageBackground)
    .bindContentCover(this.detailItem !== undefined && !this.appHidden, this.overviewDetailsCover(), {
      backgroundColor: this.colors().pageBackground,
      onWillDismiss: (action: DismissContentCoverAction): void => {
        action.dismiss();
        this.closeDetails();
      }
    })
  }
}
