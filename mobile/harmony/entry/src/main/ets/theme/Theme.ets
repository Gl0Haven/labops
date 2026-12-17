/**
 * LabOps 2.0 的冷色调色板。
 *
 * 调色板集中在这里，页面和独立组件共用同一套对比度与状态语义。
 */
export type ThemeMode = 'dark' | 'light';
export type ThemePreference = 'system' | 'light' | 'dark';

export function initialThemePreference(legacyMode: string | undefined): ThemePreference {
  // v2.0.2 automatically persisted dark, even when the user never opened Settings.
  return legacyMode === 'light' ? 'light' : 'system';
}

export function resolvedThemeMode(preference: ThemePreference, systemMode: ThemeMode): ThemeMode {
  return preference === 'system' ? systemMode : preference;
}

export interface ThemePalette {
  pageBackground: string;
  focusStart: string;
  focusEnd: string;
  focusText: string;
  focusMuted: string;
  focusAccent: string;
  focusTrack: string;
  panelBackground: string;
  panelRaised: string;
  panelMuted: string;
  border: string;
  textPrimary: string;
  textSecondary: string;
  textMuted: string;
  accent: string;
  accentSoft: string;
  teal: string;
  tealSoft: string;
  warning: string;
  warningSoft: string;
  danger: string;
  dangerSoft: string;
  purple: string;
  purpleSoft: string;
  dangerPanel: string;
  dangerBorder: string;
  chartBackground: string;
  chartGrid: string;
  chartAxis: string;
}

const DARK_PALETTE: ThemePalette = {
  pageBackground: '#0D111A',
  focusStart: '#163F49',
  focusEnd: '#15303C',
  focusText: '#F3FBFC',
  focusMuted: '#BDD5D8',
  focusAccent: '#81E8D3',
  focusTrack: '#33525B',
  panelBackground: '#171D2A',
  panelRaised: '#20293A',
  panelMuted: '#111823',
  border: '#303C50',
  textPrimary: '#F2F5FD',
  textSecondary: '#B7C3D7',
  textMuted: '#92A1BA',
  accent: '#A7BEFF',
  accentSoft: '#263755',
  teal: '#79E1D0',
  tealSoft: '#183D3B',
  warning: '#F2C589',
  warningSoft: '#413321',
  danger: '#FFA7B3',
  dangerSoft: '#482A35',
  purple: '#C1B4FF',
  purpleSoft: '#342E4E',
  dangerPanel: '#33222C',
  dangerBorder: '#643C4C',
  chartBackground: '#111823',
  chartGrid: '#303C50',
  chartAxis: '#92A1BA'
};

const LIGHT_PALETTE: ThemePalette = {
  pageBackground: '#F1F4FA',
  focusStart: '#0B4651',
  focusEnd: '#13323D',
  focusText: '#F5FCFD',
  focusMuted: '#C5DBDD',
  focusAccent: '#90EFDA',
  focusTrack: '#365A62',
  panelBackground: '#FFFFFF',
  panelRaised: '#EDF1FA',
  panelMuted: '#F5F7FB',
  border: '#D8DFEB',
  textPrimary: '#142138',
  textSecondary: '#45556E',
  textMuted: '#586981',
  accent: '#354E9B',
  accentSoft: '#E3EBFF',
  teal: '#096B62',
  tealSoft: '#DFF3ED',
  warning: '#84550F',
  warningSoft: '#FCF0DA',
  danger: '#A32D47',
  dangerSoft: '#FCE5E9',
  purple: '#624AA4',
  purpleSoft: '#EDE9FD',
  dangerPanel: '#FCEDF0',
  dangerBorder: '#E3BAC5',
  chartBackground: '#F5F7FB',
  chartGrid: '#D3DCEB',
  chartAxis: '#586981'
};

export function themePalette(mode: ThemeMode): ThemePalette {
  return mode === 'light' ? LIGHT_PALETTE : DARK_PALETTE;
}
