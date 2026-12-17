import { AbilityConstant, Configuration, ConfigurationConstant, UIAbility, Want } from '@kit.AbilityKit';
import { window } from '@kit.ArkUI';
import { BusinessError } from '@kit.BasicServicesKit';
import { pushService } from '@kit.PushKit';
import { inboxOpaqueFromWant, INBOX_OPEN_ACTION } from '../data/NotificationIntent';
import { pushKitErrorCode, pushKitErrorMessage } from '../data/PushKitManager';
import { initialThemePreference, ThemeMode, ThemePreference } from '../theme/Theme';
import { applySystemAppearance } from '../theme/SystemAppearance';

export default class EntryAbility extends UIAbility {
  onCreate(want: Want, launchParam: AbilityConstant.LaunchParam): void {
    super.onCreate(want, launchParam);
    PersistentStorage.persistProp('themeMode', '');
    PersistentStorage.persistProp('themePreference', initialThemePreference(AppStorage.get<string>('themeMode')));
    this.updateAppearance(this.context.config);
    AppStorage.setOrCreate<boolean>('appHidden', false);
    this.handleOpen(want);
    try {
      pushService.receiveMessage('DEFAULT', this, (_payload) => {
        AppStorage.setOrCreate<string>('pushBanner', '收到新的 LabOps 提醒，请打开收件箱查看');
      });
    } catch (error) {
      const code: number | undefined = pushKitErrorCode(error as BusinessError);
      // 只保留官方 OS 错误码及固定原因，不保存原始异常或 token。
      AppStorage.setOrCreate<string>('pushBanner', pushKitErrorMessage('Push Kit 消息接收注册', code));
    }
  }

  onNewWant(want: Want): void {
    this.handleOpen(want);
  }

  onConfigurationUpdate(config: Configuration): void {
    if (config.colorMode !== undefined) {
      this.updateAppearance(config);
    }
  }

  private updateAppearance(config: Configuration): void {
    const mode: ThemeMode = config.colorMode === ConfigurationConstant.ColorMode.COLOR_MODE_DARK ? 'dark' : 'light';
    AppStorage.setOrCreate<ThemeMode>('systemThemeMode', mode);
  }

  private handleOpen(want: Want): void {
    if (want.action === INBOX_OPEN_ACTION) {
      AppStorage.setOrCreate<number>('openInboxAt', Date.now());
      const opaque: string = inboxOpaqueFromWant(want);
      if (opaque.length > 0) {
        // Only the validated opaque id crosses into the UI; no notification
        // body, email, token, or raw Want is retained.
        AppStorage.setOrCreate<string>('pendingInboxOpaque', opaque);
        AppStorage.setOrCreate<number>('pendingInboxOpaqueAt', Date.now());
      }
    }
  }

  onWindowStageCreate(windowStage: window.WindowStage): void {
    AppStorage.setOrCreate<boolean>('appHidden', false);
    try {
      windowStage.loadContent('pages/V2App', (error: BusinessError) => {
        if (error.code) {
          // 不记录错误对象，避免把运行时上下文写入日志。
          AppStorage.setOrCreate<boolean>('appHidden', true);
          return;
        }
        const preference: ThemePreference = AppStorage.get<ThemePreference>('themePreference') ?? 'system';
        applySystemAppearance(this.context.getApplicationContext(), preference);
      });
    } catch (error) {
      AppStorage.setOrCreate<boolean>('appHidden', true);
    }
  }

  onForeground(): void {
    AppStorage.setOrCreate<boolean>('appHidden', false);
  }

  onBackground(): void {
    // 前后台切换时先清空隐私界面，避免任务标题和告警出现在系统预览中。
    AppStorage.setOrCreate<boolean>('appHidden', true);
  }
}
