import { Overview, OverviewItem } from './MobileClient';
import { ThemePalette, themePalette } from '../theme/Theme';

export type OverviewCategory = 'tasks' | 'runs' | 'queue' | 'alerts';

export interface DashboardItem extends OverviewItem {
  category: OverviewCategory;
  categoryLabel: string;
  accent: string;
  key: string;
}

export interface OverviewCategoryPresentation {
  category: OverviewCategory;
  label: string;
  description: string;
  accent: string;
  items: Array<DashboardItem>;
}

export interface OverviewDetailField {
  label: string;
  value: string;
}

const CATEGORY_LABELS: Record<OverviewCategory, string> = {
  'tasks': '任务',
  'runs': '运行',
  'queue': '队列',
  'alerts': '提醒'
};

const CATEGORY_DESCRIPTIONS: Record<OverviewCategory, string> = {
  'tasks': '工作项与合入状态',
  'runs': '后台运行与终态',
  'queue': 'GPU 调度与启动状态',
  'alerts': '需要留意的服务消息'
};

const TASK_TERMINAL_STATES: Array<string> = [
  'INTEGRATED', 'MERGED', 'ABANDONED', 'REJECTED', 'CLOSED', 'COMPLETED', 'CANCELLED'
];

function copyItem(item: OverviewItem, category: OverviewCategory, index: number): DashboardItem {
  return {
    title: item.title,
    state: item.state,
    project: item.project,
    reference: item.reference,
    createdAt: item.createdAt,
    updatedAt: item.updatedAt,
    round: item.round,
    experimentName: item.experimentName,
    summary: item.summary,
    phase: item.phase,
    progress: item.progress,
    eta: item.eta,
    etaScopes: item.etaScopes,
    freshness: item.freshness,
    source: item.source,
    privateFallback: item.privateFallback,
    category: category,
    categoryLabel: CATEGORY_LABELS[category],
    accent: categoryAccent(category),
    key: category + '-' + String(index) + '-' + item.title + '-' + item.state
  };
}

function taskIsTerminal(item: DashboardItem): boolean {
  return TASK_TERMINAL_STATES.indexOf(item.state.trim().toUpperCase()) >= 0;
}

function categoryItems(items: Array<OverviewItem>, category: OverviewCategory): Array<DashboardItem> {
  const result: Array<DashboardItem> = [];
  for (let index: number = 0; index < items.length; index += 1) {
    result.push(copyItem(items[index], category, index));
  }
  if (category !== 'tasks') {
    return result;
  }
  const ordered: Array<DashboardItem> = [];
  for (let index: number = 0; index < result.length; index += 1) {
    if (!taskIsTerminal(result[index])) {
      ordered.push(result[index]);
    }
  }
  for (let index: number = 0; index < result.length; index += 1) {
    if (taskIsTerminal(result[index])) {
      ordered.push(result[index]);
    }
  }
  return ordered;
}

export function overviewCategories(overview: Overview): Array<OverviewCategoryPresentation> {
  return [
    {
      category: 'tasks',
      label: CATEGORY_LABELS.tasks,
      description: CATEGORY_DESCRIPTIONS.tasks,
      accent: categoryAccent('tasks'),
      items: categoryItems(overview.tasks, 'tasks')
    },
    {
      category: 'runs',
      label: CATEGORY_LABELS.runs,
      description: CATEGORY_DESCRIPTIONS.runs,
      accent: categoryAccent('runs'),
      items: categoryItems(overview.runs, 'runs')
    },
    {
      category: 'queue',
      label: CATEGORY_LABELS.queue,
      description: CATEGORY_DESCRIPTIONS.queue,
      accent: categoryAccent('queue'),
      items: categoryItems(overview.queue, 'queue')
    },
    {
      category: 'alerts',
      label: CATEGORY_LABELS.alerts,
      description: CATEGORY_DESCRIPTIONS.alerts,
      accent: categoryAccent('alerts'),
      items: categoryItems(overview.alerts, 'alerts')
    }
  ];
}

export function categoryLabel(category: OverviewCategory): string {
  return CATEGORY_LABELS[category];
}

export function categoryDescription(category: OverviewCategory): string {
  return CATEGORY_DESCRIPTIONS[category];
}

export function categoryAccent(category: OverviewCategory, palette: ThemePalette = themePalette('light')): string {
  if (category === 'runs') { return palette.purple; }
  if (category === 'queue') { return palette.teal; }
  if (category === 'alerts') { return palette.warning; }
  return palette.accent;
}

export function stateLabel(value: string): string {
  const labels: Record<string, string> = {
    'CREATED': '新建',
    'ACTIVE': '进行中',
    'READY_FOR_INTEGRATION': '待合入',
    'VERIFYING': '验证中',
    'CLAIMED': '已领取',
    'REPLIED': '已回复',
    'REVIEWING': '审查中',
    'INTEGRATED': '已合入',
    'ABANDONED': '已放弃',
    'BLOCKED': '已阻塞',
    'REJECTED': '已拒绝',
    'OPEN': '开放',
    'CLOSED': '已关闭',
    'RUNNING': '运行中',
    'COMPLETED': '已完成',
    'FAILED': '失败',
    'STOPPED': '已停止',
    'LAUNCH_INCOMPLETE': '启动未完成',
    'ORPHANED': '孤立',
    'UNKNOWN': '未知',
    'DRAFT': '草稿',
    'QUEUED': '排队中',
    'ASKED': '待选择',
    'WAIT_MANUAL': '等待手动',
    'WAIT_AUTO': '等待自动',
    'LAUNCHING': '启动中',
    'LAUNCHED': '已启动',
    'LAUNCH_FAILED': '启动失败',
    'CANCELLED': '已取消',
    'PENDING': '待处理',
    'REVIEW': '待审批',
    'ACCEPTED': '已接受',
    'SENT': '已发送',
    'STREAMING': '生成中',
    'WAITING': '等待中',
    'STALE': '采样已过期',
    'STALLED': '进度停滞',
    'UNAVAILABLE': '等待采样',
    'ESTIMATED': '已估算',
    'COMPLETE': '已完成',
    'INBOX': '收件箱',
    'MERGED': '已合并',
    '已暂停': '已暂停'
  };
  const raw: string = value.trim();
  const normalized: string = raw.toUpperCase();
  return labels[normalized] ?? labels[raw] ?? raw;
}

function fallbackStateLabel(value: string): string {
  const label: string = stateLabel(value);
  return label.length > 0 ? label : '未报告';
}

export function categoryStateLabel(category: OverviewCategory, value: string): string {
  const normalized: string = value.trim().toUpperCase();
  if (normalized === '已隐藏' || normalized === '状态未知') {
    return normalized === '已隐藏' ? '已隐藏' : '状态未知';
  }
  // Most categories use the canonical labels above.  Only the run fallback
  // needs a different wording: UNKNOWN means the run state is not confirmed.
  if (category === 'runs') {
    return normalized === 'UNKNOWN' ? '状态未知' : fallbackStateLabel(value);
  }
  return fallbackStateLabel(value);
}

export function categoryStateMeaning(category: OverviewCategory, value: string): string {
  const normalized: string = value.trim().toUpperCase();
  if (normalized.length === 0) {
    return '服务端未报告状态';
  }
  if (normalized === '已隐藏') {
    return '服务端已隐藏该行的业务信息';
  }
  if (normalized === '状态未知' || normalized === 'UNKNOWN') {
    return '服务端没有给出可确认的状态';
  }
  if (category === 'tasks') {
    const meanings: Record<string, string> = {
      'CREATED': '任务已创建，尚未开始处理',
      'ACTIVE': '任务正在处理',
      'READY_FOR_INTEGRATION': '任务结果等待合入',
      'VERIFYING': '任务结果正在验证',
      'CLAIMED': '任务已被执行方领取',
      'REVIEWING': '任务正在审查',
      'INTEGRATED': '任务已完成合入',
      'ABANDONED': '任务已放弃',
      'BLOCKED': '任务当前被阻塞',
      'REJECTED': '任务结果被拒绝',
      'OPEN': '任务仍开放处理',
      'CLOSED': '任务已关闭'
    };
    return meanings[normalized] ?? '任务状态由服务端报告';
  }
  if (category === 'runs') {
    const meanings: Record<string, string> = {
      'RUNNING': '后台运行仍在进行',
      'COMPLETED': '后台运行已正常完成',
      'FAILED': '后台运行失败',
      'STOPPED': '后台运行已停止',
      'LAUNCH_INCOMPLETE': '启动流程没有完整结束',
      'ORPHANED': '运行记录暂未关联到活动进程'
    };
    return meanings[normalized] ?? '运行状态由服务端报告';
  }
  if (category === 'queue') {
    const meanings: Record<string, string> = {
      'DRAFT': '队列项尚未登记到调度队列',
      'QUEUED': '队列项正在等待调度',
      'ASKED': '队列项等待选择执行方式',
      'WAIT_MANUAL': '队列项等待人工处理',
      'WAIT_AUTO': '队列项等待自动处理',
      'LAUNCHING': '队列项正在启动',
      'LAUNCHED': '队列项已启动对应运行',
      'LAUNCH_FAILED': '队列项启动失败',
      'CANCELLED': '队列项已取消'
    };
    return meanings[normalized] ?? '队列状态由服务端报告';
  }
  const meanings: Record<string, string> = {
    'PENDING': '提醒尚未处理',
    'ACCEPTED': '提醒已被接收',
    'FAILED': '提醒对应的操作失败',
    'SENT': '提醒已发送',
    'INBOX': '提醒已进入收件箱',
    'MERGED': '提醒已合并到摘要',
    '已暂停': '提醒发送暂时停用'
  };
  return meanings[normalized] ?? '提醒状态由服务端报告';
}

export function isConcealedOverviewItem(item: OverviewItem): boolean {
  const title: string = item.title.trim();
  const state: string = item.state.trim();
  return title === '机密内容' || title === '来源未知' || title === '内容已隐藏' ||
    state === '已隐藏';
}

export function overviewDetailFields(item: OverviewItem, category: OverviewCategory = 'tasks'): Array<OverviewDetailField> {
  if (isConcealedOverviewItem(item)) {
    return [];
  }
  const fields: Array<OverviewDetailField> = [];
  if (item.project !== undefined && item.project.trim().length > 0) {
    fields.push({ label: '项目', value: item.project.trim() });
  }
  if (item.reference !== undefined && item.reference.trim().length > 0) {
    fields.push({ label: '引用', value: item.reference.trim() });
  }
  if (item.round !== undefined && Number.isSafeInteger(item.round) && item.round > 0) {
    fields.push({ label: '轮次', value: '第 ' + String(item.round) + ' 轮' });
  }
  if (category !== 'runs' && item.summary !== undefined && item.summary.trim().length > 0) {
    fields.push({ label: '内容', value: item.summary.trim() });
  }
  if (category === 'runs') {
    if (item.experimentName !== undefined && item.experimentName.trim().length > 0) {
      fields.push({ label: '实验', value: item.experimentName.trim() });
    }
    if (item.summary !== undefined && item.summary.trim().length > 0) {
      fields.push({ label: '内容', value: item.summary.trim() });
    }
    if (item.phase !== undefined && item.phase.trim().length > 0) {
      fields.push({ label: '阶段', value: item.phase.trim() });
    }
    if (item.progress !== undefined) {
      const progress: Array<string> = [];
      if (Number.isFinite(item.progress.step) && Number.isFinite(item.progress.totalSteps) && item.progress.totalSteps > 0) {
        progress.push('Step ' + String(item.progress.step) + '/' + String(item.progress.totalSteps));
      }
      if (Number.isFinite(item.progress.epoch) && Number.isFinite(item.progress.totalEpochs) && item.progress.totalEpochs > 0) {
        progress.push('Epoch ' + String(item.progress.epoch) + '/' + String(item.progress.totalEpochs));
      }
      if (progress.length > 0) {
        fields.push({ label: '进度', value: progress.join(' · ') });
      }
    }
    if (item.eta !== undefined) {
      const etaText: string = Number.isFinite(item.eta.remainingSeconds) && item.eta.remainingSeconds >= 0
        ? '剩余 ' + String(Math.round(item.eta.remainingSeconds)) + ' 秒'
        : (item.eta.reason.length > 0 ? item.eta.reason : '未报告');
      fields.push({ label: 'ETA', value: etaText });
      if (item.eta.estimatedFinishAt.length > 0) {
        fields.push({ label: '预计结束', value: item.eta.estimatedFinishAt });
      }
    }
    if (item.freshness !== undefined && item.freshness.reason.length > 0) {
      fields.push({ label: '数据状态', value: item.freshness.reason });
    }
  }
  if (item.createdAt !== undefined && item.createdAt.trim().length > 0) {
    fields.push({ label: category === 'runs' ? '开始时间' : '创建时间', value: item.createdAt.trim() });
  }
  if (item.updatedAt !== undefined && item.updatedAt.trim().length > 0) {
    fields.push({ label: '更新时间', value: item.updatedAt.trim() });
  }
  return fields;
}

export function stateColor(value: string, palette: ThemePalette = themePalette('light')): string {
  const normalized: string = value.trim().toUpperCase();
  if (normalized === 'FAILED' || normalized === 'BLOCKED' || normalized === 'REJECTED' ||
    normalized === 'LAUNCH_FAILED' || normalized === 'UNKNOWN' || normalized === 'ORPHANED') {
    return palette.danger;
  }
  if (normalized === 'PENDING' || normalized === 'REVIEW' || normalized === 'WAIT_MANUAL' || normalized === 'WAIT_AUTO' ||
    normalized === 'LAUNCH_INCOMPLETE' || normalized === 'ASKED' || normalized === 'WARNING') {
    return palette.warning;
  }
  if (normalized === 'RUNNING' || normalized === 'ACTIVE' || normalized === 'VERIFYING' ||
    normalized === 'REVIEWING' || normalized === 'QUEUED' || normalized === 'LAUNCHING' ||
    normalized === 'LAUNCHED' || normalized === 'ACCEPTED' || normalized === 'CLAIMED') {
    return palette.accent;
  }
  if (normalized === 'COMPLETED' || normalized === 'INTEGRATED' || normalized === 'CLOSED' ||
    normalized === 'SENT' || normalized === 'MERGED' || normalized === 'REPLIED') {
    return palette.teal;
  }
  return palette.textSecondary;
}

export function stateBackground(value: string, palette: ThemePalette = themePalette('light')): string {
  const color: string = stateColor(value, palette);
  if (color === palette.danger) {
    return palette.dangerSoft;
  }
  if (color === palette.warning) {
    return palette.warningSoft;
  }
  if (color === palette.teal) {
    return palette.tealSoft;
  }
  if (color === palette.accent) {
    return palette.accentSoft;
  }
  return palette.panelRaised;
}
