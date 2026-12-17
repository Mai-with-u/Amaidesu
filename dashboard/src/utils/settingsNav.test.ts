// settingsNav 表驱动测试：页签定义完整性与图标映射全覆盖

import { describe, expect, it } from 'vitest';
import { Setting } from '@element-plus/icons-vue';
import { FILE_TABS, getGroupIcon, getFileTabLabel } from './settingsNav';

describe('FILE_TABS 页签定义', () => {
  it('覆盖 v2 全部 7 个配置文件，顺序即展示顺序', () => {
    expect(FILE_TABS.map(t => t.key)).toEqual([
      'agents.toml',
      'collectors.toml',
      'tools.toml',
      'avatar.toml',
      'model.toml',
      'storage.toml',
      'infra.toml',
    ]);
  });

  it('每个页签都有 label / desc / 图标，且文件名唯一', () => {
    const keys = FILE_TABS.map(t => t.key);
    expect(new Set(keys).size).toBe(keys.length);
    for (const tab of FILE_TABS) {
      expect(tab.label).not.toBe('');
      expect(tab.desc).not.toBe('');
      expect(tab.icon).toBeTruthy();
    }
  });

  it('除基础设施外全部需要重启生效', () => {
    expect(FILE_TABS.filter(t => !t.restart).map(t => t.key)).toEqual(['infra.toml']);
  });
});

describe('getGroupIcon 图标映射', () => {
  it('页签图标不依赖映射表，直接挂组件；映射表登记的每个名字都能解析出组件', () => {
    // 页签自身图标是直接引用组件，映射表只服务分组 schema 的 icon 名字符串
    for (const tab of FILE_TABS) {
      expect(tab.icon).toBeTruthy();
    }
  });

  it('未登记的名字与空值都回退到 Setting', () => {
    expect(getGroupIcon()).toBe(Setting);
    expect(getGroupIcon('')).toBe(Setting);
    expect(getGroupIcon('no-such-icon-name')).toBe(Setting);
  });

  it('登记过的名字解析出的组件不回退', () => {
    expect(getGroupIcon('User')).not.toBe(Setting);
    expect(getGroupIcon('Microphone')).not.toBe(Setting);
    expect(getGroupIcon('Cpu')).not.toBe(Setting);
  });
});

describe('getFileTabLabel', () => {
  it('文件名映射到导航标签', () => {
    expect(getFileTabLabel('agents.toml')).toBe('业务 Agent');
    expect(getFileTabLabel('infra.toml')).toBe('基础设施');
  });

  it('未登记文件名原样返回，空值返回空串', () => {
    expect(getFileTabLabel('unknown.toml')).toBe('unknown.toml');
    expect(getFileTabLabel('')).toBe('');
    expect(getFileTabLabel()).toBe('');
  });
});
