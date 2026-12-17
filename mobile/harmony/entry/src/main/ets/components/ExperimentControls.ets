import {
  clampExperimentPriority,
  ExperimentActionAvailability,
  experimentActionAvailability,
  validExperimentCheckpoint
} from '../data/ExperimentActions';
import { ThemeMode, ThemePalette, themePalette } from '../theme/Theme';

interface ExperimentControlActions {
  onStop: () => void;
  onRetry: () => void;
  onResume: (checkpoint: string) => void;
  onPriority: (priority: number) => void;
  onQuery: (requestId: string) => void;
  onRefresh: () => void;
}

/**
 * Queue controls are deliberately small and state-driven.  The stop action
 * has an in-card confirmation step; no network request is made until the
 * user taps the second "确认停止" button.
 */
@Component
export struct ExperimentControls {
  @Prop state: string = '';
  @Prop requestId: string = '';
  @Prop priority: number = 0;
  @Prop authorised: boolean = false;
  @Prop resumeSupported: boolean = false;
  @Prop busy: boolean = false;
  @Prop themeMode: ThemeMode = 'dark';
  @Prop actions: ExperimentControlActions = {
    onStop: (): void => {},
    onRetry: (): void => {},
    onResume: (_checkpoint: string): void => {},
    onPriority: (_priority: number): void => {},
    onQuery: (_requestId: string): void => {},
    onRefresh: (): void => {}
  };

  @State checkpoint: string = '';
  @State confirmStop: boolean = false;
  @State inputError: string = '';

  private colors(): ThemePalette {
    return themePalette(this.themeMode);
  }

  private requestResume(): void {
    const value: string = this.checkpoint.trim();
    if (!validExperimentCheckpoint(value)) {
      this.inputError = 'checkpoint 只能使用字母、数字、点、下划线、冒号或短横线';
      return;
    }
    this.inputError = '';
    this.actions.onResume(value);
  }

  private requestPriority(delta: number): void {
    const next: number = clampExperimentPriority(this.priority + delta);
    if (next === this.priority) {
      return;
    }
    this.actions.onPriority(next);
  }

  private actionAvailability(): ExperimentActionAvailability {
    return experimentActionAvailability(this.state, this.authorised, this.resumeSupported);
  }

  build(): void {
    Column({ space: 6 }) {
      if (this.actionAvailability().unknown) {
        Row({ space: 6 }) {
          Text('状态未知，仅允许查询原请求').fontSize(12).fontColor(this.colors().warning).layoutWeight(1)
          Button('查询原请求', { type: ButtonType.Capsule }).fontSize(12).fontColor(this.colors().accent)
            .backgroundColor(this.colors().accentSoft).enabled(!this.busy).onClick(() => {
              if (this.requestId.trim().length > 0) {
                this.actions.onQuery(this.requestId.trim());
              } else {
                this.actions.onRefresh();
              }
            })
        }.width('100%')
      } else if (!this.authorised) {
        Text('当前设备未获 assistant 授权，实验控制项只读').fontSize(12).fontColor(this.colors().textMuted).width('100%')
      } else {
        if (this.actionAvailability().canStop) {
          Button('停止训练', { type: ButtonType.Capsule }).fontSize(12).fontColor(this.colors().danger)
            .backgroundColor(this.colors().dangerSoft).enabled(!this.busy).onClick(() => this.confirmStop = true).width('100%')
        }
        if (this.actionAvailability().canRetry) {
          Button('失败重试', { type: ButtonType.Capsule }).fontSize(12).fontColor(this.colors().warning)
            .backgroundColor(this.colors().warningSoft).enabled(!this.busy).onClick(() => this.actions.onRetry()).width('100%')
        }
        if (this.actionAvailability().canResume) {
          TextInput({ placeholder: '指定 checkpoint（恢复时必填）', text: this.checkpoint })
            .height(34).fontSize(12).fontColor(this.colors().textPrimary).onChange((value: string) => {
              this.checkpoint = value;
              this.inputError = '';
            }).backgroundColor(this.colors().panelMuted).border({ width: 1, color: this.colors().border }).borderRadius(7)
          Button('指定 checkpoint 恢复', { type: ButtonType.Capsule }).fontSize(12).fontColor(this.colors().purple)
            .backgroundColor(this.colors().purpleSoft).enabled(!this.busy && this.checkpoint.trim().length > 0)
            .onClick(() => this.requestResume()).width('100%')
        }
        if (this.actionAvailability().canPriority) {
          Row({ space: 6 }) {
            Text('队列优先级 ' + String(this.priority)).fontSize(12).fontColor(this.colors().textSecondary).layoutWeight(1)
            Button('−10', { type: ButtonType.Capsule }).fontSize(12).fontColor(this.colors().textSecondary)
              .backgroundColor(this.colors().panelMuted).enabled(!this.busy && this.priority > -100)
              .onClick(() => this.requestPriority(-10))
            Button('+10', { type: ButtonType.Capsule }).fontSize(12).fontColor(this.colors().accent)
              .backgroundColor(this.colors().accentSoft).enabled(!this.busy && this.priority < 100)
              .onClick(() => this.requestPriority(10))
          }.width('100%')
        }
        if (this.confirmStop) {
          Column({ space: 5 }) {
            Text('停止会先核对受管进程身份；服务端未确认时不会重复发送。')
              .fontSize(12).fontColor(this.colors().danger).width('100%').lineHeight(15)
            Row({ space: 6 }) {
              Button('确认停止', { type: ButtonType.Capsule }).fontSize(12).fontColor(this.colors().danger)
                .backgroundColor(this.colors().dangerSoft).enabled(!this.busy).onClick(() => {
                  this.confirmStop = false;
                  this.actions.onStop();
                }).layoutWeight(1)
              Button('取消', { type: ButtonType.Capsule }).fontSize(12).fontColor(this.colors().textSecondary)
                .backgroundColor(this.colors().panelMuted).enabled(!this.busy).onClick(() => this.confirmStop = false).layoutWeight(1)
            }.width('100%')
          }.width('100%').padding(7).backgroundColor(this.colors().dangerPanel).border({ width: 1, color: this.colors().dangerBorder }).borderRadius(7)
        }
        if (this.inputError.length > 0) {
          Text(this.inputError).fontSize(11).fontColor(this.colors().danger).width('100%')
        }
      }
    }.width('100%')
  }
}

