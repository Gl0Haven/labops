export function forecastReason(code: string): string {
  const labels: Record<string, string> = {
    'no_progress': '暂未观测到进度变化',
    'remaining_stage_durations_unknown': '后续阶段缺少用时记录',
    'insufficient_epoch_timing': '等待更多已完成的训练轮次',
    'trial_boundary': '等待下一组训练上报',
    'no_comparable_stage_history': '还没有可比较的阶段记录',
    'checkpoint_update_due': '已到上次预测时间，等待新进度',
    'insufficient_progress': '正在积累进度样本',
    'experiment_plan_missing': '尚无完整实验阶段计划',
    'phase_not_in_plan': '当前阶段未列入计划',
    'stage_plan_missing': '缺少当前阶段的工作量',
    'future_phase_unknown': '后续阶段耗时待估算',
    'manual_wait': '等待人工继续',
    'preceding_queue_eta_unavailable': '前一项的完成时间待估算',
    'external_gpu_busy': '显卡正由其他任务使用',
    'active_run_eta_unavailable': '运行中任务的结束时间待估算',
    'manual_approval_required': '等待人工确认',
    'queue_action_pending': '等待电脑调度',
    'queue_registration_pending': '等待登记',
    'queue_state_not_actionable': '当前状态无法估算',
    'insufficient_queue_history': '队列历史样本不足',
    'run_ended_early': '任务已提前停止',
    'exit_status_unknown': '任务终态尚未确认',
    'telemetry_stale': '采样数据已过期',
    'sampling_delayed': '采样延迟，当前摘要可能过期',
    'monitor_unavailable': '监测服务暂不可用',
    'v1_fallback_eta_not_reported': '尚无速度或剩余时间记录',
    'v1_fallback_timestamp_missing': '私密运行没有可用更新时间',
    'v1_fallback_timestamp_stale': '近期没有新的进度记录'
  };
  return labels[code] ?? '等待新的进度记录';
}

export interface RunForecast {
  scope: string;
  status: string;
  remainingSeconds: number;
  estimatedFinishAt: string;
  reason: string;
  basis: string;
  sampleCount: number;
  confidence: number;
  rangeLowSeconds: number;
  rangeHighSeconds: number;
  remainingStageCount?: number;
}

export interface RunForecasts {
  trial?: RunForecast;
  stage?: RunForecast;
  experiment?: RunForecast;
}

export function remainingLabel(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) return '待估算';
  if (seconds === 0) return '即将更新';
  if (seconds < 60) return '不到 1 分钟';
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return String(minutes) + ' 分钟';
  const hours = Math.floor(minutes / 60);
  if (hours >= 48) return String(Math.floor(hours / 24)) + ' 天' + (hours % 24 ? ' ' + String(hours % 24) + ' 小时' : '');
  // Long-range forecasts do not have minute precision.
  if (hours >= 6) return String(Math.round(minutes / 60)) + ' 小时';
  return String(hours) + ' 小时' + (minutes % 60 ? ' ' + String(minutes % 60) + ' 分钟' : '');
}

export function finishLabel(value: string, snapshot: string): string {
  const date = new Date(value);
  if (!Number.isFinite(date.getTime())) return '';
  const base = new Date(snapshot);
  const clock = date.getHours().toString().padStart(2, '0') + ':' + date.getMinutes().toString().padStart(2, '0');
  const tomorrow = new Date(base.getFullYear(), base.getMonth(), base.getDate() + 1);
  if (date.toDateString() === base.toDateString()) return '今天 ' + clock;
  if (date.toDateString() === tomorrow.toDateString()) return '明天 ' + clock;
  return String(date.getMonth() + 1) + '月' + String(date.getDate()) + '日 ' + clock;
}

export function measuredPercent(done: number, total: number): number {
  if (!Number.isFinite(done) || !Number.isFinite(total) || total <= 0 || done < 0 || done > total) return -1;
  return done === total ? 100 : Math.floor(done / total * 100);
}
