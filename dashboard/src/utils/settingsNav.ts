// Settings 页文件导航定义与图标映射（纯数据 + 纯函数，不依赖组件状态）
//
// 文件列表为前端硬编码（数组顺序即展示顺序）；后端 /config/schema 的 groups
// 自带 file_name/file_label，仅用于把分组归位到对应文件，文件列表本身不从
// schema 动态推断。
import type { Component } from 'vue';
import {
  Setting,
  User,
  Monitor,
  Document,
  ChatDotRound,
  Microphone,
  Headset,
  VideoCamera,
  Picture,
  Film,
  Notification,
  Cpu,
  DataAnalysis,
  Tools,
  Key,
  Connection,
  Management,
} from '@element-plus/icons-vue';

export interface FileTab {
  /** 配置文件名（后端 groups 的 file_name 取值） */
  key: string;
  label: string;
  icon: Component;
  desc: string;
  /** 该文件的配置更改是否需要重启服务生效 */
  restart: boolean;
}

export const FILE_TABS: FileTab[] = [
  {
    key: 'agents.toml',
    label: '业务 Agent',
    icon: Monitor,
    desc: '主播 Agent / 游戏 Agent / 文本_adv',
    restart: true,
  },
  {
    key: 'collectors.toml',
    label: '采集器',
    icon: Microphone,
    desc: '弹幕 / 语音 / 屏幕采集',
    restart: true,
  },
  { key: 'tools.toml', label: '工具包', icon: Tools, desc: '工具域开关与提供者', restart: true },
  {
    key: 'avatar.toml',
    label: '虚拟形象',
    icon: Picture,
    desc: '虚拟形象平台 / 口型同步',
    restart: true,
  },
  {
    key: 'model.toml',
    label: '模型',
    icon: Cpu,
    desc: 'Provider / 模型 / 用途 Profile',
    restart: true,
  },
  { key: 'storage.toml', label: '存储', icon: Document, desc: 'SQLite / 记忆后端', restart: true },
  {
    key: 'infra.toml',
    label: '基础设施',
    icon: Setting,
    desc: 'TTS / 字幕 / Dashboard / 日志',
    restart: false,
  },
];

/** 简化图标映射（按使用频率排序，只保留用到的）：分组 schema 的 icon 名 → 图标组件 */
const ICON_MAP: Record<string, Component> = {
  Setting,
  User,
  Monitor,
  Document,
  ChatDotRound,
  Microphone,
  Headset,
  VideoCamera,
  Picture,
  Film,
  Notification,
  Cpu,
  DataAnalysis,
  Tools,
  Key,
  Connection,
  Management,
};

/** 分组图标名 → 图标组件；未登记的名字回退到 Setting */
export function getGroupIcon(iconName?: string): Component {
  if (!iconName) return Setting;
  return ICON_MAP[iconName] ?? Setting;
}

/** 文件名 → 导航标签：用于搜索结果行展示命中所属的真实文件 */
export function getFileTabLabel(fileName?: string): string {
  if (!fileName) return '';
  const tab = FILE_TABS.find(t => t.key === fileName);
  return tab?.label ?? fileName;
}
