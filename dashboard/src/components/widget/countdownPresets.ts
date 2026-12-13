/**
 * 开播倒计时小部件的外观样式、配色主题与 URL 参数纯函数集。
 *
 * 样式（style）与配色（theme）完全解耦，可任意组合；全部展示定制参数
 * 均通过 URL 查询参数传递，免改配置文件且无需重启服务即可在 OBS 中生效。
 */

export type CountdownStyleKey = 'capsule' | 'console' | 'ticket' | 'cloud' | 'window' | 'minimal';
export type CountdownThemeKey = 'mikan' | 'berry' | 'soda' | 'matcha' | 'starry' | 'cyber';
export type CountdownAlignKey = 'br' | 'bl' | 'tr' | 'tl' | 'center';
export type CountdownMascotPos = 'tl' | 'tr';
export type CountdownPreviewBg = 'transparent' | 'checker' | 'vibrant' | 'light';
export type CountdownDemoMode = 'auto' | 'countdown' | 'maintenance' | 'done';

export interface CountdownStyleMeta {
  key: CountdownStyleKey;
  label: string;
  description: string;
}

export interface CountdownThemeMeta {
  key: CountdownThemeKey;
  label: string;
  swatch: string;
  shadowColor: string;
  decoTr: string;
  decoBl: string;
  decoBr: string;
}

export interface CountdownAlignMeta {
  key: CountdownAlignKey;
  label: string;
}

export const COUNTDOWN_STYLES: readonly CountdownStyleMeta[] = [
  { key: 'capsule', label: '波普胶囊（默认）', description: '双层错位糖果胶囊 + 底部燕尾飘带' },
  { key: 'console', label: '复古小掌机', description: '双天线迷你掌机 + 扫描线护目屏 + 十字键' },
  { key: 'ticket', label: '演出入场券', description: '真镂空半圆打孔票根 + 虚线撕裂条形码副券' },
  { key: 'cloud', label: '蓬松大云朵', description: '全曲线双层波浪云朵底座 + 圆润糖果吊牌' },
  { key: 'window', label: '千禧可爱弹窗', description: '复古彩色标题栏 + 方格画布 + 动态进度条' },
  {
    key: 'minimal',
    label: '极简纯字',
    description: '仅保留居中纯文字（使用下方字号与文字颜色配置）',
  },
];

export const COUNTDOWN_ALIGNS: readonly CountdownAlignMeta[] = [
  { key: 'br', label: '右下角（默认）' },
  { key: 'bl', label: '左下角' },
  { key: 'tr', label: '右上角' },
  { key: 'tl', label: '左上角' },
  { key: 'center', label: '画面正中' },
];

export const COUNTDOWN_THEMES: readonly CountdownThemeMeta[] = [
  {
    key: 'mikan',
    label: '麦麦蜜橘（默认）',
    swatch: '#ff8c2e',
    shadowColor: '#43242E',
    decoTr: `<svg viewBox="0 0 110 110">
      <path d="M52 36 C36 22 25 9 36 6 C48 4 56 17 55 34 Z" fill="#88D143" stroke="#43242E" stroke-width="5.2" stroke-linejoin="round"/>
      <path d="M41 16 C44 21 48 26 51 31" fill="none" stroke="#D9F7A3" stroke-width="3" stroke-linecap="round"/>
      <path d="M57 36 C73 21 89 12 85 24 C81 36 68 41 56 38 Z" fill="#78C236" stroke="#43242E" stroke-width="5.2" stroke-linejoin="round"/>
      <path d="M77 24 C72 28 66 32 61 34" fill="none" stroke="#D9F7A3" stroke-width="3" stroke-linecap="round"/>
      <ellipse cx="55" cy="68" rx="36" ry="31" fill="#FF8E2B" stroke="#43242E" stroke-width="5.6"/>
      <path d="M25 76 C34 94 74 96 85 75 C77 86 35 88 25 76 Z" fill="#EA5E10" opacity="0.55"/>
      <path d="M32 58 C35 49 44 44 54 44" fill="none" stroke="#FFE7A8" stroke-width="5.5" stroke-linecap="round"/>
      <circle cx="64" cy="45" r="3.2" fill="#FFE7A8"/>
      <circle cx="74" cy="64" r="2.2" fill="#D9520B" opacity="0.55"/>
      <circle cx="70" cy="74" r="2" fill="#D9520B" opacity="0.55"/>
      <circle cx="80" cy="70" r="1.8" fill="#D9520B" opacity="0.55"/>
      <ellipse cx="55" cy="40" rx="8" ry="4" fill="#63AA29" stroke="#43242E" stroke-width="4"/>
    </svg>`,
    decoBl: `<svg viewBox="0 0 76 76">
      <circle cx="38" cy="38" r="32" fill="#FF8924" stroke="#43242E" stroke-width="5.5"/>
      <circle cx="38" cy="38" r="25" fill="#FFF8E8"/>
      <g fill="#FFA838">
        <path d="M38 35 L27 18 A20 20 0 0 1 49 18 Z"/>
        <path d="M41 37 L53 20 A20 20 0 0 1 58 38 Z"/>
        <path d="M41 40 L57 42 A20 20 0 0 1 48 56 Z"/>
        <path d="M38 41 L46 58 A20 20 0 0 1 28 57 Z"/>
        <path d="M35 39 L25 55 A20 20 0 0 1 18 40 Z"/>
        <path d="M35 36 L19 35 A20 20 0 0 1 26 20 Z"/>
      </g>
      <circle cx="38" cy="38" r="3.6" fill="#FFFDF7"/>
    </svg>`,
    decoBr: `<svg viewBox="0 0 44 44">
      <path d="M17 6 H27 A3 3 0 0 1 30 9 V14 H35 A3 3 0 0 1 38 17 V27 A3 3 0 0 1 35 30 H30 V35 A3 3 0 0 1 27 38 H17 A3 3 0 0 1 14 35 V30 H9 A3 3 0 0 1 6 27 V17 A3 3 0 0 1 9 14 H14 V9 A3 3 0 0 1 17 6 Z" fill="#80C93F" stroke="#43242E" stroke-width="4.5" stroke-linejoin="round"/>
      <circle cx="22" cy="14" r="2.2" fill="#DDF7A8"/>
    </svg>`,
  },
  {
    key: 'berry',
    label: '莓果甜心',
    swatch: '#ff73ac',
    shadowColor: '#3C203D',
    decoTr: `<svg viewBox="0 0 112 94">
      <path d="M48 52 C40 66 32 76 22 83 L36 78 L42 88 C48 78 53 67 56 54 Z" fill="#F25293" stroke="#3C203D" stroke-width="5.4" stroke-linejoin="round"/>
      <path d="M64 52 C72 66 80 76 90 83 L76 78 L70 88 C64 78 59 67 56 54 Z" fill="#F25293" stroke="#3C203D" stroke-width="5.4" stroke-linejoin="round"/>
      <path d="M52 44 C36 18 10 20 10 42 C10 60 33 65 51 50 Z" fill="#FF89BA" stroke="#3C203D" stroke-width="5.6" stroke-linejoin="round"/>
      <path d="M21 36 C25 29 33 28 40 34" fill="none" stroke="#FFE0EE" stroke-width="4.2" stroke-linecap="round"/>
      <path d="M45 46 C38 46 32 48 26 51" fill="none" stroke="#3C203D" stroke-width="3.6" stroke-linecap="round"/>
      <path d="M60 44 C76 18 102 20 102 42 C102 60 79 65 61 50 Z" fill="#FF89BA" stroke="#3C203D" stroke-width="5.6" stroke-linejoin="round"/>
      <path d="M91 36 C87 29 79 28 72 34" fill="none" stroke="#FFE0EE" stroke-width="4.2" stroke-linecap="round"/>
      <path d="M67 46 C74 46 80 48 86 51" fill="none" stroke="#3C203D" stroke-width="3.6" stroke-linecap="round"/>
      <rect x="45" y="34" width="22" height="24" rx="10" fill="#FFE26A" stroke="#3C203D" stroke-width="5.5"/>
      <circle cx="53" cy="41" r="3" fill="#FFFDF4"/>
    </svg>`,
    decoBl: `<svg viewBox="0 0 76 80">
      <path d="M38 72 C20 68 10 48 13 31 C16 17 28 14 38 17 C48 14 60 17 63 31 C66 48 56 68 38 72 Z" fill="#FF5D96" stroke="#3C203D" stroke-width="5.4" stroke-linejoin="round"/>
      <path d="M16 25 C22 14 31 12 38 19 C45 12 54 14 60 25 C52 24 45 27 38 22 C31 27 24 24 16 25 Z" fill="#67DC9E" stroke="#3C203D" stroke-width="4.6" stroke-linejoin="round"/>
      <path d="M38 16 C39 10 43 7 47 7" fill="none" stroke="#3C203D" stroke-width="4.5" stroke-linecap="round"/>
      <circle cx="27" cy="36" r="2.4" fill="#FFF5C4"/>
      <circle cx="38" cy="42" r="2.4" fill="#FFF5C4"/>
      <circle cx="49" cy="36" r="2.4" fill="#FFF5C4"/>
      <circle cx="31" cy="54" r="2.4" fill="#FFF5C4"/>
      <circle cx="45" cy="54" r="2.4" fill="#FFF5C4"/>
    </svg>`,
    decoBr: `<svg viewBox="0 0 48 46">
      <path d="M24 40 C12 31 5 24 5 16 C5 9.8 10 5.5 15.5 5.5 C19.3 5.5 22.3 7.5 24 10.6 C25.7 7.5 28.7 5.5 32.5 5.5 C38 5.5 43 9.8 43 16 C43 24 36 31 24 40 Z" fill="#FF73AC" stroke="#3C203D" stroke-width="4.8" stroke-linejoin="round"/>
      <path d="M12.5 15.5 C13.2 12.2 15.6 10.5 18.2 11" fill="none" stroke="#FFF2F8" stroke-width="3.4" stroke-linecap="round"/>
    </svg>`,
  },
  {
    key: 'soda',
    label: '海盐汽水',
    swatch: '#3fc0fa',
    shadowColor: '#1E3354',
    decoTr: `<svg viewBox="0 0 112 112">
      <path d="M62 28 C76 11 94 12 88 26 C83 37 70 40 59 35 Z" fill="#7DE072" stroke="#1E3354" stroke-width="5" stroke-linejoin="round"/>
      <circle cx="54" cy="64" r="34" fill="#FFE64D" stroke="#1E3354" stroke-width="5.6"/>
      <circle cx="54" cy="64" r="27" fill="#FFFDE8"/>
      <g fill="#FFEC6B">
        <path d="M54 61 L42 42 A22 22 0 0 1 66 42 Z"/>
        <path d="M57 63 L70 45 A22 22 0 0 1 76 64 Z"/>
        <path d="M57 66 L75 69 A22 22 0 0 1 65 84 Z"/>
        <path d="M54 67 L62 86 A22 22 0 0 1 44 85 Z"/>
        <path d="M51 65 L40 83 A22 22 0 0 1 32 67 Z"/>
        <path d="M51 62 L33 61 A22 22 0 0 1 41 44 Z"/>
      </g>
      <circle cx="54" cy="64" r="4" fill="#FFFFFF"/>
      <path d="M31 54 C34 44 43 38 54 37" fill="none" stroke="#FFFFFF" stroke-width="4.5" stroke-linecap="round" opacity="0.88"/>
    </svg>`,
    decoBl: `<svg viewBox="0 0 80 80">
      <circle cx="32" cy="48" r="22" fill="#82E6FF" stroke="#1E3354" stroke-width="5.4"/>
      <path d="M21 44 C22 37 28 33 35 33" fill="none" stroke="#FFFFFF" stroke-width="4.5" stroke-linecap="round"/>
      <circle cx="57" cy="26" r="14" fill="#C4F6FF" stroke="#1E3354" stroke-width="5"/>
      <circle cx="53" cy="21" r="3" fill="#FFFFFF"/>
      <circle cx="59" cy="58" r="9.5" fill="#FFEB61" stroke="#1E3354" stroke-width="4.5"/>
      <circle cx="56.5" cy="55.5" r="2.2" fill="#FFFFFF"/>
    </svg>`,
    decoBr: `<svg viewBox="0 0 48 48">
      <path d="M24 5 L29.4 16.6 L42 18.2 L32.6 26.8 L35 39.4 L24 33.2 L13 39.4 L15.4 26.8 L6 18.2 L18.6 16.6 Z" fill="#FF9770" stroke="#1E3354" stroke-width="4.5" stroke-linejoin="round"/>
      <circle cx="24" cy="23" r="3" fill="#FFF3E0"/>
    </svg>`,
  },
  {
    key: 'matcha',
    label: '抹茶茶会',
    swatch: '#76c466',
    shadowColor: '#313B29',
    decoTr: `<svg viewBox="0 0 112 112">
      <line x1="20" y1="96" x2="92" y2="18" stroke="#313B29" stroke-width="11.5" stroke-linecap="round"/>
      <line x1="20" y1="96" x2="92" y2="18" stroke="#E5B982" stroke-width="4.8" stroke-linecap="round"/>
      <circle cx="38" cy="76" r="19" fill="#77C968" stroke="#313B29" stroke-width="5.5"/>
      <circle cx="57" cy="55" r="19" fill="#FFFBF0" stroke="#313B29" stroke-width="5.5"/>
      <circle cx="76" cy="34" r="19" fill="#FFA6C4" stroke="#313B29" stroke-width="5.5"/>
      <path d="M68 27 C71 23 76 22 81 24" fill="none" stroke="#FFE5EE" stroke-width="3.8" stroke-linecap="round"/>
      <path d="M49 48 C52 44 57 43 62 45" fill="none" stroke="#FFFFFF" stroke-width="3.8" stroke-linecap="round"/>
      <path d="M30 69 C33 65 38 64 43 66" fill="none" stroke="#D2F5BE" stroke-width="3.8" stroke-linecap="round"/>
    </svg>`,
    decoBl: `<svg viewBox="0 0 84 84">
      <g fill="#FFAECC" stroke="#313B29" stroke-width="4.8" stroke-linejoin="round">
        <path d="M42 40 C28 32 27 10 38 11 L42 17 L46 11 C57 10 56 32 42 40 Z"/>
        <path d="M44 41 C54 27 76 29 73 40 L67 43 L72 48 C72 59 50 55 44 41 Z"/>
        <path d="M43 44 C58 51 64 72 53 74 L48 69 L45 75 C35 77 35 55 43 44 Z"/>
        <path d="M40 44 C32 55 32 77 22 74 L24 68 L17 70 C8 66 24 47 40 44 Z"/>
        <path d="M40 41 C24 45 8 36 12 26 L18 27 L16 20 C22 12 39 27 40 41 Z"/>
      </g>
      <circle cx="42" cy="42" r="9.5" fill="#FFE678" stroke="#313B29" stroke-width="4.4"/>
      <circle cx="39.5" cy="39.5" r="2.4" fill="#FFFDF2"/>
    </svg>`,
    decoBr: `<svg viewBox="0 0 48 48">
      <path d="M24 23 C18 9 30 5 30 14 C30 18 27 21 24 23 Z" fill="#8CD67A" stroke="#313B29" stroke-width="4.4" stroke-linejoin="round"/>
      <path d="M24 23 C11 18 8 30 16 31 C20 31 22 27 24 23 Z" fill="#77C466" stroke="#313B29" stroke-width="4.4" stroke-linejoin="round"/>
      <path d="M24 23 C37 18 40 30 32 31 C28 31 26 27 24 23 Z" fill="#9CE088" stroke="#313B29" stroke-width="4.4" stroke-linejoin="round"/>
      <path d="M24 24 C24 31 22 36 18 41" fill="none" stroke="#313B29" stroke-width="4.6" stroke-linecap="round"/>
    </svg>`,
  },
  {
    key: 'starry',
    label: '星夜梦境',
    swatch: '#5b72eb',
    shadowColor: '#22234B',
    decoTr: `<svg viewBox="0 0 112 112">
      <path d="M68 18 C43 18 24 38 24 62 C24 85 44 102 68 99 C79 97.5 88 92 94 84 C77 88 57 77 54 58 C51 41 61 26 76 20 C73 19 71 18 68 18 Z" fill="#FFE67A" stroke="#22234B" stroke-width="5.6" stroke-linejoin="round"/>
      <path d="M35 55 C36 42 44 32 54 28" fill="none" stroke="#FFFBE0" stroke-width="4.6" stroke-linecap="round"/>
      <line x1="77" y1="30" x2="77" y2="54" stroke="#22234B" stroke-width="4" stroke-linecap="round"/>
      <path d="M77 45 L81 55 L91 59 L81 63 L77 73 L73 63 L63 59 L73 55 Z" fill="#BFA3FF" stroke="#22234B" stroke-width="4.2" stroke-linejoin="round"/>
    </svg>`,
    decoBl: `<svg viewBox="0 0 86 66">
      <path d="M22 54 H64 C73 54 79 47.5 79 39.5 C79 32.5 74 27 67 26 C65 15.5 56 9 45 9 C35.5 9 27.5 14.8 25 23.2 C15 23.5 8 30.5 8 39.5 C8 47.8 14.2 54 22 54 Z" fill="#FFFDF8" stroke="#22234B" stroke-width="5.4" stroke-linejoin="round"/>
      <path d="M18 46 H65 C70 46 73 43 74 39 C72 48 67 51 62 51 H22 C16 51 12 47 12 42 C13 44.5 15 46 18 46 Z" fill="#D4DEFF"/>
      <circle cx="33" cy="24" r="3" fill="#FFF4C2"/>
    </svg>`,
    decoBr: `<svg viewBox="0 0 48 48">
      <circle cx="24" cy="24" r="15" fill="#9EE8FF" stroke="#22234B" stroke-width="4.6"/>
      <path d="M24 13 L27 21 L35 24 L27 27 L24 35 L21 27 L13 24 L21 21 Z" fill="#FFFDF2"/>
    </svg>`,
  },
  {
    key: 'cyber',
    label: '电波游戏厅',
    swatch: '#4b31b8',
    shadowColor: '#1B1236',
    decoTr: `<svg viewBox="0 0 116 92">
      <path d="M28 24 H88 C100 24 108 35 106 50 L103 68 C101.5 77 93 82 85 78 L73 70 H43 L31 78 C23 82 14.5 77 13 68 L10 50 C8 35 16 24 28 24 Z" fill="#5EECE2" stroke="#1B1236" stroke-width="5.6" stroke-linejoin="round"/>
      <path d="M24 32 H90" fill="none" stroke="#C4FFF9" stroke-width="4.2" stroke-linecap="round"/>
      <path d="M35 39 V59 M25 49 H45" stroke="#1B1236" stroke-width="7.5" stroke-linecap="round"/>
      <path d="M35 39 V59 M25 49 H45" stroke="#FFE94D" stroke-width="3.2" stroke-linecap="round"/>
      <circle cx="78" cy="43" r="6" fill="#FF5CA8" stroke="#1B1236" stroke-width="3.6"/>
      <circle cx="90" cy="52" r="6" fill="#FFE94D" stroke="#1B1236" stroke-width="3.6"/>
      <circle cx="67" cy="53" r="4.8" fill="#B58CFF" stroke="#1B1236" stroke-width="3.2"/>
    </svg>`,
    decoBl: `<svg viewBox="0 0 76 82">
      <path d="M46 6 L11 46 H36 L25 76 L64 35 H40 Z" fill="#FFE94D" stroke="#1B1236" stroke-width="5.6" stroke-linejoin="round"/>
      <path d="M41 18 L24 38" fill="none" stroke="#FFFDF0" stroke-width="4.4" stroke-linecap="round"/>
    </svg>`,
    decoBr: `<svg viewBox="0 0 46 46">
      <polygon points="23,5 41,23 23,41 5,23" fill="#FF5CA8" stroke="#1B1236" stroke-width="4.6" stroke-linejoin="round"/>
      <rect x="18" y="18" width="10" height="10" rx="2" fill="#5EECE2"/>
    </svg>`,
  },
];

const STYLE_SET = new Set<string>(COUNTDOWN_STYLES.map(s => s.key));
const THEME_MAP = new Map<string, CountdownThemeMeta>(COUNTDOWN_THEMES.map(t => [t.key, t]));
const ALIGN_SET = new Set<string>(COUNTDOWN_ALIGNS.map(a => a.key));
const BG_SET = new Set<string>(['transparent', 'checker', 'vibrant', 'light']);
const DEMO_SET = new Set<string>(['auto', 'countdown', 'maintenance', 'done']);

export function getCountdownTheme(key: CountdownThemeKey): CountdownThemeMeta {
  return THEME_MAP.get(key) ?? COUNTDOWN_THEMES[0]!;
}

/** 定制面板与 URL 共享的展示参数 */
export interface CountdownDisplayOptions {
  style: CountdownStyleKey;
  theme: CountdownThemeKey;
  text: string;
  done: string;
  align: CountdownAlignKey;
  scale: number;
  mascot: string;
  mascotPos: CountdownMascotPos;
  /** 独立定时分钟数（null/空串 = 跟随 Amaidesu 实时候场） */
  minutes: number | null;
  seconds: number | null;
  to: string;
  hideOnDone: boolean;
}

export interface CountdownQueryResult extends CountdownDisplayOptions {
  hasCustomText: boolean;
  hasStandaloneTimer: boolean;
  previewBg: CountdownPreviewBg;
  demo: CountdownDemoMode;
}

export function defaultCountdownDisplayOptions(): CountdownDisplayOptions {
  return {
    style: 'capsule',
    theme: 'mikan',
    text: '',
    done: '',
    align: 'br',
    scale: 1,
    mascot: '',
    mascotPos: 'tl',
    minutes: null,
    seconds: null,
    to: '',
    hideOnDone: false,
  };
}

/** 从 URL query 解析倒计时展示参数，无效值优雅回退默认值 */
export function parseCountdownQuery(search: string): CountdownQueryResult {
  const params = new URLSearchParams(search);
  const rawStyle = (params.get('style') ?? 'capsule').trim().toLowerCase();
  const rawTheme = (params.get('theme') ?? 'mikan').trim().toLowerCase();
  const rawAlign = (params.get('align') ?? 'br').trim().toLowerCase();
  const rawBg = (params.get('bg') ?? 'transparent').trim().toLowerCase();
  const rawDemo = (params.get('demo') ?? 'auto').trim().toLowerCase();

  const rawScale = Number.parseFloat(params.get('scale') ?? '1');
  const scale = Number.isFinite(rawScale) && rawScale >= 0.25 && rawScale <= 3 ? rawScale : 1;

  const hasMin = params.has('minutes') || params.has('m');
  const hasSec = params.has('seconds') || params.has('s');
  const rawMin = Number.parseFloat(params.get('minutes') ?? params.get('m') ?? '');
  const rawSec = Number.parseFloat(params.get('seconds') ?? params.get('s') ?? '');
  const minutes = hasMin && Number.isFinite(rawMin) && rawMin >= 0 ? rawMin : null;
  const seconds = hasSec && Number.isFinite(rawSec) && rawSec >= 0 ? rawSec : null;
  const to = (params.get('to') ?? '').trim();

  const hasCustomText = params.has('text') || params.has('title');
  const text = (params.get('text') ?? params.get('title') ?? '').trim();
  const done = (params.get('done') ?? '').trim();
  const mascot = (params.get('mascot') ?? '').trim();
  const mascotPos: CountdownMascotPos =
    (params.get('mascotPos') ?? 'tl').trim().toLowerCase() === 'tr' ? 'tr' : 'tl';
  const hideOnDone = params.get('hideOnDone') === '1' || params.get('hideOnDone') === 'true';

  return {
    style: (STYLE_SET.has(rawStyle) ? rawStyle : 'capsule') as CountdownStyleKey,
    theme: (THEME_MAP.has(rawTheme) ? rawTheme : 'mikan') as CountdownThemeKey,
    text,
    done,
    align: (ALIGN_SET.has(rawAlign) ? rawAlign : 'br') as CountdownAlignKey,
    scale,
    mascot,
    mascotPos,
    minutes,
    seconds,
    to,
    hideOnDone,
    hasCustomText,
    hasStandaloneTimer: minutes !== null || seconds !== null || to !== '',
    previewBg: (BG_SET.has(rawBg) ? rawBg : 'transparent') as CountdownPreviewBg,
    demo: (DEMO_SET.has(rawDemo) ? rawDemo : 'auto') as CountdownDemoMode,
  };
}

/**
 * 把定制面板选项转换为精简的 URL 查询参数表（省略默认值，保持 OBS 网址干净）。
 * 仅在传入 previewOptions 时附加预览专用的 bg/demo 参数，绝不污染正式 OBS 链接。
 */
export function buildCountdownQueryParams(
  opts: CountdownDisplayOptions,
  previewOptions?: { bg?: CountdownPreviewBg; demo?: CountdownDemoMode },
): Record<string, string> {
  const out: Record<string, string> = {};
  if (opts.style !== 'capsule') out.style = opts.style;
  if (opts.style !== 'minimal' && opts.theme !== 'mikan') out.theme = opts.theme;
  if (opts.text.trim()) out.text = opts.text.trim();
  if (opts.done.trim() && opts.done.trim() !== 'LIVE NOW!') out.done = opts.done.trim();
  if (opts.align !== 'br') out.align = opts.align;
  if (Number.isFinite(opts.scale) && Math.abs(opts.scale - 1) > 0.001) {
    out.scale = String(Number(opts.scale.toFixed(2)));
  }
  if (opts.mascot.trim()) {
    out.mascot = opts.mascot.trim();
    if (opts.mascotPos === 'tr') out.mascotPos = 'tr';
  }
  if (opts.minutes !== null && Number.isFinite(opts.minutes) && opts.minutes >= 0) {
    out.minutes = String(opts.minutes);
  }
  if (opts.seconds !== null && Number.isFinite(opts.seconds) && opts.seconds > 0) {
    out.seconds = String(opts.seconds);
  }
  if (opts.to.trim()) out.to = opts.to.trim();
  if (opts.hideOnDone) out.hideOnDone = '1';

  if (previewOptions) {
    if (previewOptions.bg && previewOptions.bg !== 'transparent') out.bg = previewOptions.bg;
    if (previewOptions.demo && previewOptions.demo !== 'auto') out.demo = previewOptions.demo;
  }
  return out;
}

/** 计算独立倒计时初始毫秒数（?to= 优先，其次 minutes/seconds，默认 5 分钟） */
export function parseStandaloneDurationMs(
  opts: Pick<CountdownDisplayOptions, 'minutes' | 'seconds' | 'to'>,
  nowMs: number = Date.now(),
): number {
  const toParam = opts.to.trim();
  if (toParam) {
    const hmMatch = /^(\d{1,2}):(\d{2})(?::(\d{2}))?$/.exec(toParam);
    if (hmMatch) {
      const now = new Date(nowMs);
      const target = new Date(nowMs);
      target.setHours(Number(hmMatch[1]), Number(hmMatch[2]), Number(hmMatch[3] ?? 0), 0);
      if (target.getTime() <= now.getTime()) {
        target.setDate(target.getDate() + 1);
      }
      return Math.max(0, target.getTime() - now.getTime());
    }
    const parsedDate = Date.parse(toParam);
    if (Number.isFinite(parsedDate)) {
      return Math.max(0, parsedDate - nowMs);
    }
  }

  if (opts.minutes !== null || opts.seconds !== null) {
    const m =
      opts.minutes !== null && Number.isFinite(opts.minutes) ? Math.max(0, opts.minutes) : 0;
    const s =
      opts.seconds !== null && Number.isFinite(opts.seconds) ? Math.max(0, opts.seconds) : 0;
    return Math.round((m * 60 + s) * 1000);
  }

  return 5 * 60 * 1000;
}

export interface CountdownDigitToken {
  kind: 'digit';
  role: 'h' | 'm' | 's';
  pos: number;
  value: string;
}

export interface CountdownColonToken {
  kind: 'colon';
  key: string;
}

export type CountdownTimeToken = CountdownDigitToken | CountdownColonToken;

/** 把剩余秒数拆分为错落数字槽与冒号列表，超 1 小时自动扩展小时位 */
export function tokenizeCountdownSeconds(totalSeconds: number): CountdownTimeToken[] {
  const safeSec = Math.max(0, Math.floor(totalSeconds));
  const hours = Math.floor(safeSec / 3600);
  const minutes = Math.floor((safeSec % 3600) / 60);
  const seconds = safeSec % 60;
  const pad = (n: number): string => String(n).padStart(2, '0');

  const tokens: CountdownTimeToken[] = [];
  let pos = 0;

  if (hours > 0) {
    const hStr = String(hours);
    for (let i = 0; i < hStr.length; i += 1) {
      tokens.push({ kind: 'digit', role: 'h', pos: pos % 6, value: hStr[i]! });
      pos += 1;
    }
    tokens.push({ kind: 'colon', key: 'colon-hm' });
  }

  const mStr = pad(minutes);
  const sStr = pad(seconds);
  tokens.push({ kind: 'digit', role: 'm', pos: pos % 6, value: mStr[0]! });
  pos += 1;
  tokens.push({ kind: 'digit', role: 'm', pos: pos % 6, value: mStr[1]! });
  pos += 1;
  tokens.push({ kind: 'colon', key: 'colon-ms' });
  tokens.push({ kind: 'digit', role: 's', pos: pos % 6, value: sStr[0]! });
  pos += 1;
  tokens.push({ kind: 'digit', role: 's', pos: pos % 6, value: sStr[1]! });

  return tokens;
}
