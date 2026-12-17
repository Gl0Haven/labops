/**
 * Layout and type tokens shared by every LabOps surface.
 *
 * Colours live in Theme.ets.  These numbers keep type size, spacing and
 * corner radius on one scale, so a card in Settings and a card in
 * Experiments read as the same component.  11 vp is the smallest text size.
 */
export class TypeScale {
  static readonly caption: number = 11;
  static readonly footnote: number = 12;
  static readonly callout: number = 13;
  static readonly subhead: number = 14;
  static readonly body: number = 15;
  static readonly bodyLarge: number = 16;
  static readonly headline: number = 17;
  static readonly title3: number = 19;
  static readonly title2: number = 22;
  static readonly title1: number = 26;
  static readonly display: number = 28;
}

export class Space {
  static readonly xxs: number = 4;
  static readonly xs: number = 6;
  static readonly sm: number = 8;
  static readonly md: number = 12;
  static readonly lg: number = 16;
  static readonly xl: number = 20;
  static readonly xxl: number = 24;
  /** Horizontal page gutter used by every tab. */
  static readonly page: number = 16;
}

export class Radius {
  static readonly chip: number = 8;
  static readonly field: number = 10;
  static readonly control: number = 12;
  static readonly card: number = 16;
  static readonly hero: number = 22;
}

export class Touch {
  /** Minimum touch target height for buttons and tappable rows. */
  static readonly target: number = 44;
  static readonly field: number = 46;
}
