import { describe, expect, it } from 'vitest';

import {
  buildCountdownQueryParams,
  COUNTDOWN_STYLES,
  COUNTDOWN_THEMES,
  defaultCountdownDisplayOptions,
  parseCountdownQuery,
  parseStandaloneDurationMs,
  tokenizeCountdownSeconds,
} from './countdownPresets';

describe('countdownPresets', () => {
  it('内置 6 套外观样式与 6 套配色主题且键值唯一', () => {
    expect(COUNTDOWN_STYLES.map(s => s.key)).toEqual([
      'capsule',
      'console',
      'ticket',
      'cloud',
      'window',
      'minimal',
    ]);
    expect(COUNTDOWN_THEMES.map(t => t.key)).toEqual([
      'mikan',
      'berry',
      'soda',
      'matcha',
      'starry',
      'cyber',
    ]);
    for (const theme of COUNTDOWN_THEMES) {
      expect(theme.decoTr).toContain('<svg');
      expect(theme.decoBl).toContain('<svg');
      expect(theme.decoBr).toContain('<svg');
    }
  });

  it('parseCountdownQuery 正确解析合法参数并把非法值回退默认', () => {
    const parsed = parseCountdownQuery(
      '?style=console&theme=cyber&text=LOADING%20GAME&align=center&scale=1.25&minutes=5&mascot=/chibi.png&mascotPos=tr&bg=vibrant&demo=done',
    );
    expect(parsed.style).toBe('console');
    expect(parsed.theme).toBe('cyber');
    expect(parsed.text).toBe('LOADING GAME');
    expect(parsed.hasCustomText).toBe(true);
    expect(parsed.align).toBe('center');
    expect(parsed.scale).toBe(1.25);
    expect(parsed.minutes).toBe(5);
    expect(parsed.hasStandaloneTimer).toBe(true);
    expect(parsed.mascot).toBe('/chibi.png');
    expect(parsed.mascotPos).toBe('tr');
    expect(parsed.previewBg).toBe('vibrant');
    expect(parsed.demo).toBe('done');

    const fallback = parseCountdownQuery('?style=unknown&theme=nope&align=bad&scale=99&bg=foo');
    expect(fallback.style).toBe('capsule');
    expect(fallback.theme).toBe('mikan');
    expect(fallback.align).toBe('br');
    expect(fallback.scale).toBe(1);
    expect(fallback.previewBg).toBe('transparent');
    expect(fallback.hasStandaloneTimer).toBe(false);
  });

  it('parseCountdownQuery 兼容 title 别名并识别 ?seconds= 独立计时', () => {
    const parsed = parseCountdownQuery('?title=马上开播&s=90');
    expect(parsed.text).toBe('马上开播');
    expect(parsed.hasCustomText).toBe(true);
    expect(parsed.seconds).toBe(90);
    expect(parsed.hasStandaloneTimer).toBe(true);
  });

  it('buildCountdownQueryParams 默认项不污染正式网址，预览参数仅在传入时附加', () => {
    const defaults = defaultCountdownDisplayOptions();
    expect(buildCountdownQueryParams(defaults)).toEqual({});

    const custom = {
      ...defaults,
      style: 'ticket' as const,
      theme: 'berry' as const,
      text: 'LIVE CONCERT',
      scale: 1.2,
      minutes: 5,
    };
    const embedParams = buildCountdownQueryParams(custom);
    expect(embedParams).toEqual({
      style: 'ticket',
      theme: 'berry',
      text: 'LIVE CONCERT',
      scale: '1.2',
      minutes: '5',
    });
    expect(embedParams).not.toHaveProperty('bg');
    expect(embedParams).not.toHaveProperty('demo');

    const previewParams = buildCountdownQueryParams(custom, {
      bg: 'checker',
      demo: 'maintenance',
    });
    expect(previewParams.bg).toBe('checker');
    expect(previewParams.demo).toBe('maintenance');

    // minimal 样式省略 theme，避免给 URL 塞无意义的配色参数
    expect(buildCountdownQueryParams({ ...defaults, style: 'minimal', theme: 'cyber' })).toEqual({
      style: 'minimal',
    });
  });

  it('parseStandaloneDurationMs 支持分钟/秒数与目标时刻（已过时刻自动算次日）', () => {
    expect(parseStandaloneDurationMs({ minutes: 3, seconds: 20, to: '' })).toBe(200_000);
    expect(parseStandaloneDurationMs({ minutes: null, seconds: null, to: '' })).toBe(300_000);

    const fixedNow = new Date(2026, 11, 12, 20, 0, 0, 0).getTime();
    expect(parseStandaloneDurationMs({ minutes: null, seconds: null, to: '20:15' }, fixedNow)).toBe(
      15 * 60 * 1000,
    );
    expect(parseStandaloneDurationMs({ minutes: null, seconds: null, to: '19:00' }, fixedNow)).toBe(
      23 * 3600 * 1000,
    );
  });

  it('tokenizeCountdownSeconds 按 MM:SS 与 H:MM:SS 拆分错落位', () => {
    const mmss = tokenizeCountdownSeconds(5 * 60 + 17);
    expect(mmss.map(t => (t.kind === 'colon' ? ':' : `${t.role}:${t.value}`))).toEqual([
      'm:0',
      'm:5',
      ':',
      's:1',
      's:7',
    ]);

    const hmmss = tokenizeCountdownSeconds(3661);
    expect(hmmss.map(t => (t.kind === 'colon' ? ':' : `${t.role}:${t.value}`))).toEqual([
      'h:1',
      ':',
      'm:0',
      'm:1',
      ':',
      's:0',
      's:1',
    ]);
  });
});
