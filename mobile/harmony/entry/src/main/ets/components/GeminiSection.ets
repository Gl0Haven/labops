import { common } from '@kit.AbilityKit';
import { GeminiEntry } from '../data/MobileV2Models';
import { GeminiLinkStore, isSafeGeminiUrl } from '../data/GeminiLinkStore';
import { friendlyTime } from '../data/Format';
import { ThemeMode, ThemePalette, themePalette } from '../theme/Theme';
import { Radius, Space, Touch, TypeScale } from '../theme/Tokens';

/**
 * Personal Gemini / Antigravity entry points, kept only in this phone's
 * secure storage.  Nothing here is sent to the paired computer.
 *
 * The section owns its form and list state; results are reported to the
 * page banner through `onMessage`.
 */
@Component
export struct GeminiSection {
  @Prop themeMode: ThemeMode = 'light';
  @State private alias: string = '';
  @State private url: string = '';
  @State private entries: Array<GeminiEntry> = [];
  @State private saving: boolean = false;
  @State private formOpen: boolean = false;
  onMessage: (text: string, isError: boolean) => void = (_text: string, _isError: boolean): void => {};
  private readonly store: GeminiLinkStore = new GeminiLinkStore();

  aboutToAppear(): void {
    this.load();
  }

  private colors(): ThemePalette {
    return themePalette(this.themeMode);
  }

  private async load(): Promise<void> {
    try {
      this.entries = await this.store.list();
    } catch (error) {
      this.onMessage('Gemini 入口安全存储读取失败', true);
    }
  }

  private canSave(): boolean {
    const alias: string = this.alias.trim();
    return !this.saving && alias.length > 0 && alias.length <= 80 && isSafeGeminiUrl(this.url.trim());
  }

  private async save(): Promise<void> {
    const alias: string = this.alias.trim();
    const url: string = this.url.trim();
    if (alias.length === 0 || alias.length > 80 || !isSafeGeminiUrl(url)) {
      this.onMessage('请输入名称和有效的 HTTPS Gemini / Antigravity 链接', true);
      return;
    }
    this.saving = true;
    try {
      this.entries = await this.store.save({ alias: alias, url: url, savedAt: new Date().toISOString() });
      this.alias = '';
      this.url = '';
      this.formOpen = false;
      this.onMessage('入口已保存在本机，不会发送给电脑', false);
    } catch (error) {
      this.onMessage('入口保存失败；链接未发送给电脑', true);
    } finally {
      this.saving = false;
    }
  }

  private async open(entry: GeminiEntry): Promise<void> {
    if (!isSafeGeminiUrl(entry.url)) {
      this.onMessage('已保存的链接未通过本机安全校验，未打开', true);
      return;
    }
    try {
      const hostContext = this.getUIContext().getHostContext();
      if (hostContext === undefined) {
        this.onMessage('系统上下文不可用，请稍后重试', true);
        return;
      }
      const context: common.UIAbilityContext = hostContext as common.UIAbilityContext;
      await context.openLink(entry.url);
    } catch (error) {
      this.onMessage('系统未能打开官方入口', true);
    }
  }

  private confirmRemove(entry: GeminiEntry): void {
    this.getUIContext().showAlertDialog({
      title: '删除入口',
      message: '从本机删除“' + entry.alias + '”？电脑上的数据不受影响。',
      autoCancel: true,
      alignment: DialogAlignment.Center,
      primaryButton: { value: '取消', action: (): void => {} },
      secondaryButton: {
        value: '删除', fontColor: this.colors().danger,
        action: (): void => {
          this.remove(entry);
        }
      }
    });
  }

  private async remove(entry: GeminiEntry): Promise<void> {
    try {
      this.entries = await this.store.remove(entry.alias);
      this.onMessage('已删除“' + entry.alias + '”', false);
    } catch (error) {
      this.onMessage('入口删除失败，请重试', true);
    }
  }

  @Builder
  private field(placeholder: string, value: string, onChange: (value: string) => void) {
    TextInput({ placeholder: placeholder, text: value })
      .height(Touch.field).fontSize(TypeScale.subhead).fontColor(this.colors().textPrimary)
      .placeholderColor(this.colors().textMuted)
      .onChange(onChange)
      .backgroundColor(this.colors().panelMuted).borderRadius(Radius.field)
  }

  build(): void {
    Column({ space: Space.md }) {
      Row({ space: Space.sm }) {
        SymbolGlyph($r('sys.symbol.link')).fontSize(18).fontColor([this.colors().accent])
        Text('Gemini / Antigravity').fontSize(TypeScale.headline).fontWeight(FontWeight.Bold)
          .fontColor(this.colors().textPrimary).layoutWeight(1)
        Button(this.formOpen ? '收起' : '添加', { type: ButtonType.Capsule })
          .height(32).fontSize(TypeScale.footnote).fontColor(this.colors().accent)
          .backgroundColor(this.colors().accentSoft).onClick(() => this.formOpen = !this.formOpen)
      }.width('100%')
      Text('个人入口只保存在本机，打开时跳转到官方站点。').fontSize(TypeScale.footnote)
        .fontColor(this.colors().textMuted).width('100%')
      if (this.formOpen) {
        this.field('入口名称', this.alias, (value: string) => this.alias = value)
        this.field('官方链接 https://', this.url, (value: string) => this.url = value)
        Button(this.saving ? '正在保存…' : '保存到本机', { type: ButtonType.Capsule }).width('100%')
          .height(Touch.target).fontSize(TypeScale.callout)
          .fontColor(this.canSave() ? this.colors().pageBackground : this.colors().textMuted)
          .backgroundColor(this.canSave() ? this.colors().accent : this.colors().panelRaised)
          .enabled(this.canSave()).onClick(() => this.save())
      }
      ForEach(this.entries, (entry: GeminiEntry) => {
        Row({ space: Space.sm }) {
          Column({ space: 2 }) {
            Text(entry.alias).fontSize(TypeScale.body).fontColor(this.colors().textPrimary).width('100%')
              .maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis })
            Text('保存于 ' + friendlyTime(entry.savedAt)).fontSize(TypeScale.caption)
              .fontColor(this.colors().textMuted).width('100%')
          }.layoutWeight(1)
          Button({ type: ButtonType.Circle }) {
            SymbolGlyph($r('sys.symbol.arrow_up_right')).fontSize(18).fontColor([this.colors().accent])
          }.width(Touch.target).height(Touch.target).backgroundColor(this.colors().accentSoft)
          .accessibilityText('打开' + entry.alias).onClick(() => this.open(entry))
          Button({ type: ButtonType.Circle }) {
            SymbolGlyph($r('sys.symbol.trash')).fontSize(18).fontColor([this.colors().danger])
          }.width(Touch.target).height(Touch.target).backgroundColor(this.colors().dangerSoft)
          .accessibilityText('删除' + entry.alias).onClick(() => this.confirmRemove(entry))
        }.width('100%').padding({ top: Space.xs, bottom: Space.xs })
      }, (entry: GeminiEntry) => entry.alias + entry.savedAt)
      if (this.entries.length === 0 && !this.formOpen) {
        Text('还没有保存入口').fontSize(TypeScale.footnote).fontColor(this.colors().textMuted).width('100%')
      }
    }.width('100%').padding(Space.lg).backgroundColor(this.colors().panelBackground).borderRadius(Radius.card)
  }
}
