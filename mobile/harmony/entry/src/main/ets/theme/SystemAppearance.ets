import { common, ConfigurationConstant } from '@kit.AbilityKit';
import { ThemePreference } from './Theme';

export function applySystemAppearance(context: common.ApplicationContext, preference: ThemePreference): void {
  const mode: ConfigurationConstant.ColorMode = preference === 'dark'
    ? ConfigurationConstant.ColorMode.COLOR_MODE_DARK : (preference === 'light'
      ? ConfigurationConstant.ColorMode.COLOR_MODE_LIGHT : ConfigurationConstant.ColorMode.COLOR_MODE_NOT_SET);
  context.setColorMode(mode);
}
