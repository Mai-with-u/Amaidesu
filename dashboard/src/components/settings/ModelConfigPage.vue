<template>
  <div class="model-config-page">
    <!-- ── 详情形态：单实体全宽编辑（设置壳目录/表格/搜索进入） ── -->
    <template v-if="detailKey">
      <div v-if="!detailTarget" class="detail-missing">该条目已不存在（可能已被删除或改名）</div>

      <!-- 用途详情：选择策略 + 模型名单 + 行为参数（该用途的唯一编辑面） -->
      <div
        v-else-if="detailTarget.kind === 'profile' && detailProfileEntry"
        class="entity-detail"
        :data-config-key="detailKey"
      >
        <div v-if="danglingRefs(detailProfileEntry).length > 0" class="warn">
          引用的 {{ danglingRefs(detailProfileEntry).join('、') }} 已不在注册表
        </div>
        <div class="detail-head">
          <h2 class="detail-name mono">{{ detailProfileEntry.name }}</h2>
          <p v-if="detailProfileEntry.description" class="detail-desc">
            {{ detailProfileEntry.description }}
          </p>
        </div>
        <div class="detail-block">
          <div class="block-title">选择策略</div>
          <el-radio-group
            class="strategy-group"
            :model-value="detailProfileEntry.strategyName"
            @update:model-value="setStrategyName(detailProfileEntry, $event as string)"
          >
            <div v-for="opt in SELECTION_STRATEGY_OPTIONS" :key="opt.value" class="strategy-option">
              <el-radio :value="opt.value">{{ opt.label }}</el-radio>
              <span class="strategy-desc">{{ opt.description }}</span>
            </div>
          </el-radio-group>
          <FieldRenderer
            v-if="detailProfileEntry.strategyName === 'random' && strategySeedField"
            :field="strategySeedField"
            :model-value="props.getValue(strategySeedField.key)"
            :original-value="props.getOriginal(strategySeedField.key)"
            :horizontal="true"
            @update:model-value="props.updateValue(strategySeedField, $event)"
          />
        </div>
        <div class="detail-block">
          <div class="block-title">模型名单</div>
          <div v-if="detailProfileEntry.modelList.length === 0" class="list-empty">
            名单为空，从下方下拉里选已注册的模型，或去模型注册表新建
          </div>
          <div
            v-for="(name, i) in detailProfileEntry.modelList"
            :key="`${detailProfileEntry.key}-item-${i}`"
            class="list-row"
          >
            <span class="list-order mono">{{ i + 1 }}</span>
            <span
              class="p-dot"
              :style="{ background: providerDotColor(modelProvider(name)) }"
            ></span>
            <button
              type="button"
              class="list-model mono"
              @click="emit('navigate', buildModelEntityKey('model', name))"
            >
              {{ name }}
            </button>
            <span v-if="i === 0 && detailProfileEntry.strategyName === 'sequential'" class="badge">
              首选
            </span>
            <span class="list-price mono">
              {{ formatPrice(modelByName(name)?.price_in) }} /
              {{ formatPrice(modelByName(name)?.price_out) }}
            </span>
            <span v-if="modelByName(name)?.visual === true" class="tag">视觉</span>
            <span class="list-ops">
              <el-button
                text
                size="small"
                :disabled="i === 0"
                @click="moveListItem(detailProfileEntry, i, -1)"
              >
                ↑
              </el-button>
              <el-button
                text
                size="small"
                :disabled="i === detailProfileEntry.modelList.length - 1"
                @click="moveListItem(detailProfileEntry, i, 1)"
              >
                ↓
              </el-button>
              <el-button
                text
                size="small"
                :icon="Close"
                @click="removeListItem(detailProfileEntry, i)"
              />
            </span>
          </div>
          <div class="list-add">
            <el-select
              :model-value="''"
              filterable
              placeholder="＋添加模型"
              class="list-add-select"
              @update:model-value="onListAddPick(detailProfileEntry, $event as string)"
            >
              <el-option
                v-for="name in addableModelNames(detailProfileEntry)"
                :key="name"
                :label="name"
                :value="name"
              />
              <el-option :value="CREATE_MODEL_OPTION_VALUE" label="去模型注册表新建" />
            </el-select>
          </div>
        </div>
        <div v-if="detailProfileEntry.otherChildren.length > 0" class="detail-block">
          <div class="block-title">行为参数</div>
          <SubFieldGroup
            :fields="detailProfileEntry.otherChildren"
            :get-value="getValue"
            :get-original="getOriginal"
            :update-value="updateValue"
            :get-change-count="getChangeCount"
            :show-advanced="showAdvanced"
          />
        </div>
      </div>

      <!-- 模型详情：身份 + 全宽字段 + 测试连通 + 反向引用 -->
      <div
        v-else-if="detailTarget.kind === 'model'"
        class="entity-detail"
        :data-config-key="buildModelEntityKey('model', modelDisplayName(detailTarget.index))"
      >
        <div class="name-row">
          <div class="name-field">
            <label class="name-field-label">模型名称<span class="required-mark">*</span></label>
            <CommitOnBlurInput
              :value="modelDisplayName(detailTarget.index)"
              placeholder="模型唯一名"
              @commit="commitModelName(detailTarget.index, $event)"
            />
          </div>
          <div class="name-field">
            <label class="name-field-label">所属提供商</label>
            <el-select
              :model-value="str(models[detailTarget.index]?.api_provider)"
              filterable
              allow-create
              default-first-option
              placeholder="选择提供商"
              @update:model-value="updateModelField(detailTarget.index, 'api_provider', $event)"
            >
              <el-option v-for="name in providerNames" :key="name" :label="name" :value="name" />
            </el-select>
          </div>
          <div class="detail-test">
            <el-button
              :icon="Connection"
              :loading="testStateFor(modelDisplayName(detailTarget.index))?.status === 'loading'"
              @click="testModelConnectivity(modelDisplayName(detailTarget.index))"
            >
              测试连通
            </el-button>
            <el-tooltip
              v-if="testStateFor(modelDisplayName(detailTarget.index))?.status === 'ok'"
              :content="`服务端模型：${testStateFor(modelDisplayName(detailTarget.index))?.model ?? '未知'}${
                testStateFor(modelDisplayName(detailTarget.index))?.finishReason
                  ? ' · finish_reason: ' +
                    testStateFor(modelDisplayName(detailTarget.index))?.finishReason
                  : ''
              }`"
              placement="top"
            >
              <span class="test-ok mono">
                连通 {{ testStateFor(modelDisplayName(detailTarget.index))?.latencyMs }}ms
              </span>
            </el-tooltip>
            <el-tooltip
              v-else-if="testStateFor(modelDisplayName(detailTarget.index))?.status === 'error'"
              :content="testStateFor(modelDisplayName(detailTarget.index))?.error ?? ''"
              placement="top"
            >
              <span class="test-fail">失败</span>
            </el-tooltip>
            <el-button type="danger" text :icon="Delete" @click="removeModel(detailTarget.index)">
              删除模型
            </el-button>
          </div>
        </div>
        <div class="field-grid">
          <FieldRenderer
            v-for="sub in modelEditorFields"
            :key="`${MODELS_KEY}.${detailTarget.index}.${sub.key}`"
            :field="makeItemField(sub, MODELS_KEY, detailTarget.index)"
            :model-value="itemValue(models[detailTarget.index], sub.key)"
            :original-value="originalItemValue(MODELS_KEY, detailTarget.index, sub.key)"
            @update:model-value="updateModelField(detailTarget.index, sub.key, $event)"
          />
        </div>
        <details v-if="showAdvanced && modelAdvancedFields.length > 0" class="advanced-block">
          <summary class="advanced-toggle">高级参数（{{ modelAdvancedFields.length }}）</summary>
          <div class="field-grid">
            <FieldRenderer
              v-for="sub in modelAdvancedFields"
              :key="`${MODELS_KEY}.${detailTarget.index}.${sub.key}`"
              :field="makeItemField(sub, MODELS_KEY, detailTarget.index)"
              :model-value="itemValue(models[detailTarget.index], sub.key)"
              :original-value="originalItemValue(MODELS_KEY, detailTarget.index, sub.key)"
              @update:model-value="updateModelField(detailTarget.index, sub.key, $event)"
            />
          </div>
        </details>
        <div class="detail-references">
          <span class="ref-label">被用途引用</span>
          <template v-if="detailModelUsages.length > 0">
            <button
              v-for="usage in detailModelUsages"
              :key="usage.key"
              type="button"
              class="usage-link"
              @click="emit('navigate', usage.key)"
            >
              {{ usage.label }}
            </button>
          </template>
          <span v-else class="unused">未投入使用</span>
          <el-select
            :model-value="''"
            class="usage-add"
            placeholder="＋加入用途"
            size="small"
            @update:model-value="addModelToProfile($event as string)"
          >
            <el-option
              v-for="profile in profileEntries"
              :key="profile.key"
              :label="profile.name"
              :value="profile.name"
            />
          </el-select>
        </div>
      </div>

      <!-- 提供商详情：身份 + 全宽字段 + 名下模型 -->
      <div
        v-else-if="detailTarget.kind === 'provider'"
        class="entity-detail"
        :data-config-key="buildModelEntityKey('provider', providerDisplayName(detailTarget.index))"
      >
        <div class="name-row">
          <div class="name-field">
            <label class="name-field-label">提供商名称<span class="required-mark">*</span></label>
            <CommitOnBlurInput
              :value="providerDisplayName(detailTarget.index)"
              placeholder="provider 唯一名称"
              @commit="commitProviderName(detailTarget.index, $event)"
            />
          </div>
          <div class="detail-test">
            <el-button
              type="danger"
              text
              :icon="Delete"
              @click="removeProvider(detailTarget.index)"
            >
              删除提供商
            </el-button>
          </div>
        </div>
        <div class="field-grid">
          <FieldRenderer
            v-for="sub in providerEditorFields"
            :key="`${PROVIDERS_KEY}.${detailTarget.index}.${sub.key}`"
            :field="makeItemField(sub, PROVIDERS_KEY, detailTarget.index)"
            :model-value="itemValue(providers[detailTarget.index], sub.key)"
            :original-value="originalItemValue(PROVIDERS_KEY, detailTarget.index, sub.key)"
            @update:model-value="updateProviderField(detailTarget.index, sub.key, $event)"
          />
        </div>
        <details v-if="showAdvanced && providerAdvancedFields.length > 0" class="advanced-block">
          <summary class="advanced-toggle">高级参数（{{ providerAdvancedFields.length }}）</summary>
          <div class="field-grid">
            <FieldRenderer
              v-for="sub in providerAdvancedFields"
              :key="`${PROVIDERS_KEY}.${detailTarget.index}.${sub.key}`"
              :field="makeItemField(sub, PROVIDERS_KEY, detailTarget.index)"
              :model-value="itemValue(providers[detailTarget.index], sub.key)"
              :original-value="originalItemValue(PROVIDERS_KEY, detailTarget.index, sub.key)"
              @update:model-value="updateProviderField(detailTarget.index, sub.key, $event)"
            />
          </div>
        </details>
        <div class="detail-references">
          <span class="ref-label">名下模型</span>
          <template v-if="detailProviderModels.length > 0">
            <button
              v-for="entry in detailProviderModels"
              :key="entry.index"
              type="button"
              class="usage-link"
              @click="emit('navigate', buildModelEntityKey('model', itemDisplayName(entry.model)))"
            >
              {{ itemDisplayName(entry.model) || '未命名' }}
            </button>
          </template>
          <span v-else class="unused">暂无模型挂在该提供商下</span>
        </div>
      </div>

      <!-- 语义检索详情：运行状态 + 字段组 -->
      <div
        v-else-if="detailTarget.kind === 'embedding' && embeddingField"
        class="entity-detail"
        :data-config-key="EMBEDDING_KEY"
      >
        <div class="detail-embed-status">
          <el-tag :type="embeddingState.ready ? 'success' : 'warning'" effect="plain">
            {{ embeddingState.text }}
          </el-tag>
        </div>
        <SubFieldGroup
          :fields="embeddingField.children ?? []"
          :get-value="getValue"
          :get-original="getOriginal"
          :update-value="updateValue"
          :get-change-count="getChangeCount"
          :show-advanced="showAdvanced"
        />
      </div>
    </template>

    <!-- ── 总览：用途分配 → 模型注册表 → 语义检索 → 提供商接入（只读关系视图） ── -->
    <template v-else>
      <!-- ── 用途分配：每行纯展示，点击进详情编辑 ── -->
      <section class="zone" :data-config-key="PROFILES_CONTAINER_KEY">
        <div class="zone-head">
          <h2>用途分配</h2>
          <span class="cnt">{{ profileEntries.length }} 个用途</span>
        </div>
        <div class="use-rows">
          <div
            v-for="profile in profileEntries"
            :key="profile.key"
            class="use-row"
            :data-config-key="profile.key"
            @click="emit('navigate', buildModelEntityKey('profile', profile.name))"
          >
            <div class="use-id">
              <span class="use-name mono">{{ profile.name }}</span>
              <span v-if="profile.description" class="use-desc">{{ profile.description }}</span>
              <el-tag
                v-if="diffModelList(profile.originalModelList, profile.modelList).changed"
                size="small"
                type="warning"
                effect="plain"
              >
                已修改
              </el-tag>
            </div>
            <div v-if="danglingRefs(profile).length > 0" class="warn">
              引用的 {{ danglingRefs(profile).join('、') }} 已不在注册表
            </div>
            <div class="use-chips">
              <span
                v-for="(name, i) in profile.modelList"
                :key="`${profile.key}-chip-${i}`"
                class="chip"
              >
                <span
                  class="p-dot"
                  :style="{ background: providerDotColor(modelProvider(name)) }"
                ></span>
                {{ name }}
                <span v-if="i === 0 && profile.strategyName === 'sequential'" class="badge">
                  首选
                </span>
              </span>
              <span v-if="profile.modelList.length === 0" class="unused">名单为空</span>
            </div>
            <div class="use-params mono">
              <span class="param">
                <span class="param-label">思考强度</span>
                <span :class="{ 'param-unset': str(profile.reasoningEffort) === '' }">
                  {{ str(profile.reasoningEffort) === '' ? '不控制' : profile.reasoningEffort }}
                </span>
              </span>
              <span class="param">
                <span class="param-label">温度</span>
                <span>{{ formatNumber(profile.temperature) }}</span>
              </span>
              <span class="param">
                <span class="param-label">放弃等待</span>
                <span>{{ formatWaitMs(profile.giveUpMs) }}</span>
              </span>
            </div>
            <el-icon class="use-arrow"><ArrowRight /></el-icon>
          </div>
        </div>
      </section>

      <!-- ── 模型注册表：价格/能力/引用列 + 测试连通 ── -->
      <section class="zone" :data-config-key="MODELS_KEY">
        <div class="zone-head">
          <h2>模型注册表</h2>
          <span class="cnt">{{ models.length }} 个模型 · {{ unusedCount }} 个未投入使用</span>
        </div>
        <div class="filters">
          <button
            type="button"
            class="fbtn"
            :class="{ on: providerFilter === 'all' }"
            @click="providerFilter = 'all'"
          >
            全部
          </button>
          <button
            v-for="name in providerNames"
            :key="name"
            type="button"
            class="fbtn"
            :class="{ on: providerFilter === name }"
            @click="providerFilter = name"
          >
            {{ name }}
          </button>
        </div>
        <table class="model-table">
          <thead>
            <tr>
              <th>模型</th>
              <th>提供商</th>
              <th>输入 ¥/M</th>
              <th>输出 ¥/M</th>
              <th>缓存输入 ¥/M</th>
              <th>能力</th>
              <th>被用途引用</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            <template v-for="idx in filteredModelIndices" :key="idx">
              <tr class="model-row" @click="emit('navigate', modelDetailKey(idx))">
                <td class="mono">
                  {{ modelDisplayName(idx) || '未命名' }}
                  <span
                    v-if="
                      str(models[idx]?.model_identifier) !== '' &&
                      str(models[idx]?.model_identifier) !== modelDisplayName(idx)
                    "
                    class="id-sub"
                  >
                    {{ models[idx]?.model_identifier }}
                  </span>
                </td>
                <td :class="{ 'dangling-cell': isProviderDangling(models[idx]) }">
                  {{ str(models[idx]?.api_provider) || '—' }}
                </td>
                <td class="mono">{{ formatPrice(models[idx]?.price_in) }}</td>
                <td class="mono">{{ formatPrice(models[idx]?.price_out) }}</td>
                <td class="mono">
                  {{
                    models[idx]?.cache === 'hit_discount'
                      ? formatPrice(models[idx]?.cache_price_in)
                      : '—'
                  }}
                </td>
                <td>
                  <span v-if="models[idx]?.visual === true" class="tag">视觉</span>
                  <span v-if="modelAbilityTags(models[idx]).length === 0" class="tag grey">—</span>
                </td>
                <td>
                  <span v-if="usageSummary(models[idx])" class="ref">{{
                    usageSummary(models[idx])
                  }}</span>
                  <span v-else class="unused">未投入使用</span>
                </td>
                <td @click.stop>
                  <div class="row-actions">
                    <el-button
                      size="small"
                      text
                      :icon="Connection"
                      :loading="testStateFor(modelDisplayName(idx))?.status === 'loading'"
                      @click="testModelConnectivity(modelDisplayName(idx))"
                      >测试</el-button
                    >
                    <el-tooltip
                      v-if="testStateFor(modelDisplayName(idx))?.status === 'ok'"
                      :content="`服务端模型：${testStateFor(modelDisplayName(idx))?.model ?? '未知'}${
                        testStateFor(modelDisplayName(idx))?.finishReason
                          ? ' · finish_reason: ' + testStateFor(modelDisplayName(idx))?.finishReason
                          : ''
                      }`"
                      placement="top"
                    >
                      <span class="test-ok mono"
                        >连通 {{ testStateFor(modelDisplayName(idx))?.latencyMs }}ms</span
                      >
                    </el-tooltip>
                    <el-tooltip
                      v-else-if="testStateFor(modelDisplayName(idx))?.status === 'error'"
                      :content="testStateFor(modelDisplayName(idx))?.error ?? ''"
                      placement="top"
                    >
                      <span class="test-fail">失败</span>
                    </el-tooltip>
                  </div>
                </td>
              </tr>
            </template>
          </tbody>
        </table>
        <div class="zone-foot">
          <el-button type="primary" :icon="Plus" @click="addModel">＋ 添加模型</el-button>
        </div>
      </section>

      <!-- ── 语义检索：引用一个提供商，状态标签以后端实际状态为准 ── -->
      <section v-if="embeddingField" class="zone" :data-config-key="EMBEDDING_KEY">
        <div class="zone-head">
          <h2>语义检索</h2>
          <span class="side">
            <el-tag :type="embeddingState.ready ? 'success' : 'warning'" effect="plain">
              {{ embeddingState.text }}
            </el-tag>
          </span>
        </div>
        <SubFieldGroup
          :fields="embeddingField.children ?? []"
          :get-value="getValue"
          :get-original="getOriginal"
          :update-value="updateValue"
          :get-change-count="getChangeCount"
          :show-advanced="showAdvanced"
        />
      </section>

      <!-- ── 提供商接入：默认折叠成一条汇总，展开后内容不变 ── -->
      <section class="zone" :data-config-key="PROVIDERS_KEY">
        <div class="zone-head">
          <h2>提供商接入</h2>
          <span class="cnt">
            {{ providers.length }} 个提供商 · {{ providerKeySetCount }} 个已设密钥 ·
            {{ providerWithoutModelsCount }} 个没挂模型
          </span>
          <span class="side">
            <el-button size="small" @click="providersCollapsed = !providersCollapsed">
              {{ providersCollapsed ? '展开' : '收起' }}
            </el-button>
            <el-button type="primary" :icon="Plus" @click="addProvider">＋ 添加提供商</el-button>
          </span>
        </div>
        <template v-if="!providersCollapsed">
          <div v-for="entry in providerEntries" :key="entry.index" class="prov">
            <div
              class="prov-head"
              @click="
                emit('navigate', buildModelEntityKey('provider', itemDisplayName(entry.item)))
              "
            >
              <span
                class="p-dot"
                :style="{ background: providerDotColor(itemDisplayName(entry.item)) }"
              ></span>
              <span class="name">{{ itemDisplayName(entry.item) || '未命名' }}</span>
              <span class="host mono">{{ str(entry.item.base_url) }}</span>
              <span class="key" :class="apiKeySet(entry.item.api_key) ? 'is-set' : 'is-unset'">
                {{ apiKeySet(entry.item.api_key) ? '● 密钥已设置' : '○ 未设置' }}
              </span>
              <span class="models-count"
                >{{ modelsOfProvider(itemDisplayName(entry.item)).length }} 个模型</span
              >
            </div>
          </div>
        </template>
      </section>
    </template>
  </div>
</template>

<script setup lang="ts">
/**
 * 模型域专用配置页
 *
 * model.toml 的三类数据是相互引用的关系结构（provider ← model.api_provider、
 * model ← profile.model_list）。两种形态：
 * - 总览（默认）：只读关系视图——用途分配行（名单 chips + 行为参数摘要）、
 *   模型注册表（价格/能力/引用列 + 测试连通）、语义检索区、
 *   默认折叠的提供商接入汇总；行点击即进入对应详情，添加条目后也直接跳进详情填写；
 * - 详情（detailKey 传入时）：单实体全宽编辑，用途详情是用途的唯一编辑面
 *   （选择策略单选 + 模型名单排序编辑 + 行为参数）。
 * 叶字段编辑一律复用 FieldRenderer（同一条 store 更新路径），不 fork 第二条
 * 保存/脏跟踪路径；数组整值写回（与 ArrayEditor 同机制），provider/model
 * 改名经引用守护确认后级联更新引用方。名单操作（按位移动/按位删除/按名追加）
 * 是 modelConfig.ts 里的纯函数，组件只接线。详情里的交叉引用（被用途引用 /
 * 名下模型）点击后经 navigate 事件交由设置壳切换详情目标。
 */
import { computed, onMounted, ref } from 'vue';
import { ElMessage } from 'element-plus';
import { ArrowRight, Close, Connection, Delete, Plus } from '@element-plus/icons-vue';
import FieldRenderer from './FieldRenderer.vue';
import SubFieldGroup from './SubFieldGroup.vue';
import CommitOnBlurInput from './CommitOnBlurInput.vue';
import { llmApi } from '@/api';
import { confirmAction } from '@/utils/confirmAction';
import { getApiErrorMessage } from '@/utils/apiError';
import { ConfigFieldType, type ConfigFieldSchema } from '@/types/settings';
import type { EmbeddingRuntimeStatus } from '@/types';
import {
  EMBEDDING_KEY,
  MODELS_KEY,
  PROVIDERS_KEY,
  PROFILES_CONTAINER_KEY,
  SELECTION_STRATEGY_OPTIONS,
  type ConfigItem,
  apiKeySet,
  appendToModelList,
  applyModelRenameToProfileLists,
  applyProviderRenameToModels,
  buildDefaultItem,
  buildModelEntityKey,
  diffModelList,
  danglingModelRefs,
  embeddingStatus,
  embeddingTag,
  formatPrice,
  formatWaitMs,
  groupModelsByProvider,
  makeItemField,
  modelUsageChips,
  modelUsageCounts,
  moveModelListItem,
  parseModelEntityKey,
  profileName,
  providerDotColor,
  providerNameReferences,
  removeModelListItem,
  uniqueName,
} from '@/utils/modelConfig';

const props = defineProps<{
  /** model 分组的顶层字段（含 llm_providers / llm_models 数组与 llm_profiles 容器） */
  fields: ConfigFieldSchema[];
  getValue: (key: string) => unknown;
  getOriginal: (key: string) => unknown;
  updateValue: (field: ConfigFieldSchema, value: unknown) => void;
  getChangeCount: (key: string) => number;
  showAdvanced: boolean;
  /**
   * 详情目标键：null/undefined = 总览形态。四种取值——
   * `model.llm_profiles.<name>`（用途，schema 真实键）、
   * `model.llm_models@<name>` 与 `model.llm_providers@<name>`（数组条目按名字
   * 寻址，schema 无对应实体，@ 避免与点分 schema 键混淆）、
   * `model.embedding`（语义检索）。
   */
  detailKey?: string | null;
}>();

const emit = defineEmits<{ navigate: [key: string] }>();

// ── Schema 定位 ──────────────────────────────────────────
const providersField = computed(() => props.fields.find(f => f.key === PROVIDERS_KEY));
const modelsField = computed(() => props.fields.find(f => f.key === MODELS_KEY));
const profilesContainer = computed(() => props.fields.find(f => f.key === PROFILES_CONTAINER_KEY));
const embeddingField = computed(() => props.fields.find(f => f.key === EMBEDDING_KEY));
const providerItemFields = computed(() => providersField.value?.items?.fields ?? []);
const modelItemFields = computed(() => modelsField.value?.items?.fields ?? []);

/** 模型/提供商编辑区字段：name 与 api_provider 走专用控件，从 FieldRenderer 名单排除 */
const modelEditorFields = computed(() =>
  modelItemFields.value.filter(f => f.key !== 'name' && f.key !== 'api_provider' && !f.advanced),
);
const modelAdvancedFields = computed(() =>
  modelItemFields.value.filter(
    f => f.key !== 'name' && f.key !== 'api_provider' && f.advanced === true,
  ),
);
const providerEditorFields = computed(() =>
  providerItemFields.value.filter(f => f.key !== 'name' && !f.advanced),
);
const providerAdvancedFields = computed(() =>
  providerItemFields.value.filter(f => f.key !== 'name' && f.advanced === true),
);

function str(v: unknown): string {
  return String(v ?? '');
}

/** 数值摘要显示：缺值显示 —，其余照原样（温度等行为参数的只读摘要） */
function formatNumber(v: unknown): string {
  if (v === undefined || v === null || v === '') return '—';
  return String(v);
}

function itemValue(item: ConfigItem | undefined, relKey: string): unknown {
  return item?.[relKey];
}

function itemDisplayName(item: ConfigItem | undefined): string {
  return str(itemValue(item, 'name'));
}

function modelDisplayName(index: number): string {
  return itemDisplayName(models.value[index]);
}

function providerDisplayName(index: number): string {
  return itemDisplayName(providers.value[index]);
}

/** 数组第 index 项的原始值（合成 key 可被 store 的点分遍历读取，数组下标按字符串寻址） */
function originalItemValue(arrayKey: string, index: number, relKey: string): unknown {
  return props.getOriginal(`${arrayKey}.${index}.${relKey}`);
}

/** 模型数组第 index 项的详情键（总览行点击跳详情用） */
function modelDetailKey(index: number): string {
  return buildModelEntityKey('model', modelDisplayName(index));
}

// ── 数组读写（整值写回，与 ArrayEditor 同机制） ──────────
function readArray(field: ConfigFieldSchema | undefined): ConfigItem[] {
  if (!field) return [];
  const v = props.getValue(field.key);
  return Array.isArray(v) ? (v as ConfigItem[]) : [];
}

function writeArray(field: ConfigFieldSchema | undefined, arr: ConfigItem[]) {
  if (field) props.updateValue(field, arr);
}

function setItemField(
  field: ConfigFieldSchema | undefined,
  index: number,
  relKey: string,
  value: unknown,
) {
  if (!field) return;
  const arr = [...readArray(field)];
  if (!arr[index] || typeof arr[index] !== 'object') return;
  arr[index] = { ...arr[index], [relKey]: value };
  writeArray(field, arr);
}

// ── 数据视图 ─────────────────────────────────────────────
const providers = computed(() => readArray(providersField.value));
const models = computed(() => readArray(modelsField.value));
const providerEntries = computed(() => providers.value.map((item, index) => ({ index, item })));
const providerNames = computed(() => [
  ...new Set(providers.value.map(p => itemDisplayName(p)).filter(n => n !== '')),
]);
const modelNames = computed(() => models.value.map(m => itemDisplayName(m)).filter(n => n !== ''));
const grouped = computed(() => groupModelsByProvider(models.value, providers.value));
function modelsOfProvider(providerName: string): { index: number; model: ConfigItem }[] {
  return grouped.value.byProvider.get(providerName) ?? [];
}

/** 按名字查注册表里的模型条目（名单行内联展示单价/视觉标用） */
function modelByName(name: string): ConfigItem | undefined {
  return models.value.find(m => itemDisplayName(m) === name);
}

/** 模型归属的提供商名（名单 chips 的色点取色用；未归属返回空串 → 灰点） */
function modelProvider(name: string): string {
  return str(modelByName(name)?.api_provider);
}

// ── 语义检索 ─────────────────────────────────────────────
// 开没开看后端实际状态（启动时嵌入客户端建没建起来）；页面配置只用来提示"改完要重启"。
// 进页面读一次：嵌入服务只在启动时读配置，页面开着期间不会自己变
const embeddingRuntime = ref<EmbeddingRuntimeStatus | null>(null);
onMounted(async () => {
  try {
    const { data } = await llmApi.getEmbeddingStatus();
    embeddingRuntime.value = data;
  } catch (error) {
    console.warn(getApiErrorMessage(error, '读语义检索运行状态失败'));
    embeddingRuntime.value = null;
  }
});
const embeddingState = computed(() =>
  embeddingTag(
    embeddingRuntime.value,
    embeddingStatus(
      {
        enabled: props.getValue(`${EMBEDDING_KEY}.enabled`),
        provider: props.getValue(`${EMBEDDING_KEY}.provider`),
        model: props.getValue(`${EMBEDDING_KEY}.model_identifier`),
      },
      providers.value,
    ),
  ),
);

// ── 用途分配数据视图 ─────────────────────────────────────
/** 用途条目：schema 子节点 + 待保存/原值名单 + 挑法字段定位 */
interface ProfileEntry {
  key: string;
  name: string;
  description: string;
  modelListField?: ConfigFieldSchema;
  modelList: string[];
  originalModelList: string[];
  /** 选择策略之外的子字段（模型名单、挑法单选、种子单独处理） */
  otherChildren: ConfigFieldSchema[];
  strategyName: string;
  /** 行为参数摘要（总览行只读展示；配置值原文，未配置为 undefined） */
  reasoningEffort: unknown;
  temperature: unknown;
  giveUpMs: unknown;
}

function readStringList(v: unknown): string[] {
  return Array.isArray(v) ? v.map(n => String(n)) : [];
}

/**
 * profile 子字段树里按完整 key 找字段；找不到时造一个最小描述符兜底——
 * 用途是固定键字典，写路径走点分 key 的 updateValue，只要 key 对得上就能写。
 */
function profileChildField(profileKey: string, relPath: string): ConfigFieldSchema {
  const fullKey = `${profileKey}.${relPath}`;
  const found = profilesContainer.value?.children
    ?.find(c => c.key === profileKey)
    ?.children?.find(c => c.key === fullKey);
  if (found) return found;
  return {
    key: fullKey,
    label: relPath,
    type: ConfigFieldType.STRING,
    required: false,
    sensitive: false,
  };
}

const profileEntries = computed<ProfileEntry[]>(() =>
  (profilesContainer.value?.children ?? []).map(profile => {
    const modelListField = profile.children?.find(c => c.key === `${profile.key}.model_list`);
    const strategyChildren = (profile.children ?? []).filter(c =>
      c.key.startsWith(`${profile.key}.selection_strategy.`),
    );
    return {
      key: profile.key,
      name: profileName(profile.key),
      description: profile.description ?? '',
      modelListField,
      modelList: readStringList(props.getValue(`${profile.key}.model_list`)),
      originalModelList: readStringList(props.getOriginal(`${profile.key}.model_list`)),
      // 行为参数区 = 名单与挑法之外的真实子字段（温度/思考强度/慢调用阈值/放弃等待等）
      // 排除名单字段、selection_strategy 容器节点（键无尾点）及其点分子字段，
      // 否则行为参数区会把选择策略再渲染一遍、与区块顶部的三选一形成双编辑面
      otherChildren: (profile.children ?? []).filter(
        c =>
          c !== modelListField &&
          c.key !== `${profile.key}.selection_strategy` &&
          !strategyChildren.includes(c),
      ),
      strategyName: str(props.getValue(`${profile.key}.selection_strategy.name`)) || 'sequential',
      reasoningEffort: props.getValue(`${profile.key}.reasoning_effort`),
      temperature: props.getValue(`${profile.key}.temperature`),
      giveUpMs: props.getValue(`${profile.key}.give_up_ms`),
    };
  }),
);

// ── 详情目标解析（detailKey → 实体） ──────────────────────
type DetailTarget =
  | { kind: 'profile'; name: string }
  | { kind: 'model'; index: number }
  | { kind: 'provider'; index: number }
  | { kind: 'embedding' };

const detailTarget = computed<DetailTarget | null>(() => {
  // 语义检索是固定键容器，不在三类实体键解析的覆盖范围内，单独收进来
  const key = props.detailKey;
  if (key && (key === EMBEDDING_KEY || key.startsWith(EMBEDDING_KEY + '.'))) {
    return { kind: 'embedding' };
  }
  const parsed = key ? parseModelEntityKey(key) : null;
  if (!parsed) return null;
  if (parsed.kind === 'profile') {
    // 带字段后缀的用途键指向字段而不是实体，不进详情
    if (parsed.fieldPath !== '') return null;
    return { kind: 'profile', name: parsed.name };
  }
  if (parsed.kind === 'model') {
    const index = models.value.findIndex(m => itemDisplayName(m) === parsed.name);
    return index >= 0 ? { kind: 'model', index } : null;
  }
  const index = providers.value.findIndex(p => itemDisplayName(p) === parsed.name);
  return index >= 0 ? { kind: 'provider', index } : null;
});

const detailProfileEntry = computed(() => {
  const target = detailTarget.value;
  if (!target || target.kind !== 'profile') return null;
  return profileEntries.value.find(p => p.name === target.name) ?? null;
});

/** 当前详情用途的策略种子字段（仅挑法为随机时显示） */
const strategySeedField = computed(() => {
  const entry = detailProfileEntry.value;
  if (!entry) return null;
  return profileChildField(entry.key, 'selection_strategy.seed');
});

/** 当前详情用途的选择策略（selection_strategy.name）的描述符（三选一写回用） */
function strategyNameField(profile: ProfileEntry): ConfigFieldSchema {
  return profileChildField(profile.key, 'selection_strategy.name');
}

/** 模型详情底部的反向引用：被哪些用途以什么位置引用（首选/备用按待保存名单判定） */
const detailModelUsages = computed(() => {
  const target = detailTarget.value;
  if (!target || target.kind !== 'model') return [];
  const name = modelDisplayName(target.index);
  return profileEntries.value
    .filter(p => p.modelList.includes(name))
    .map(p => ({
      key: buildModelEntityKey('profile', p.name),
      label: `${p.name}·${p.modelList[0] === name ? '首选' : '备用'}`,
    }));
});

/** 提供商详情底部的名下模型（点击跳到对应模型详情） */
const detailProviderModels = computed(() => {
  const target = detailTarget.value;
  if (!target || target.kind !== 'provider') return [];
  return modelsOfProvider(providerDisplayName(target.index));
});

// ── 用途名单编辑（写路径 = 整条 model_list 数组写回） ────
function danglingRefs(profile: ProfileEntry): string[] {
  return danglingModelRefs(profile.modelList, modelNames.value);
}

/** 整条 model_list 数组写回（所有用途名单编辑的唯一写路径） */
function updateModelList(profile: ProfileEntry, value: string[]) {
  if (profile.modelListField) props.updateValue(profile.modelListField, value);
}

function moveListItem(profile: ProfileEntry, index: number, offset: 1 | -1) {
  updateModelList(profile, moveModelListItem(profile.modelList, index, offset));
}

function removeListItem(profile: ProfileEntry, index: number) {
  updateModelList(profile, removeModelListItem(profile.modelList, index));
}

/** 名单添加下拉的专用值：选中即去模型注册表新建并跳进新模型详情 */
const CREATE_MODEL_OPTION_VALUE = '#create-new-model';

function addableModelNames(profile: ProfileEntry): string[] {
  return modelNames.value.filter(n => !profile.modelList.includes(n));
}

function onListAddPick(profile: ProfileEntry, value: string) {
  if (value === '' || value === CREATE_MODEL_OPTION_VALUE) {
    if (value === CREATE_MODEL_OPTION_VALUE) addModel();
    return;
  }
  if (profile.modelList.includes(value)) {
    ElMessage.warning(`「${value}」已在此用途的名单里，无需重复添加`);
    return;
  }
  updateModelList(profile, appendToModelList(profile.modelList, value));
}

/** 用途详情的选择策略单选写回 selection_strategy.name */
function setStrategyName(profile: ProfileEntry, name: string) {
  props.updateValue(strategyNameField(profile), name);
}

/** 模型详情「＋加入用途」：把当前模型追加到指定用途名单末尾 */
function addModelToProfile(profileNamePicked: string) {
  const profile = profileEntries.value.find(p => p.name === profileNamePicked);
  const target = detailTarget.value;
  if (!profile || !target || target.kind !== 'model') return;
  const name = modelDisplayName(target.index);
  if (name === '') return;
  if (profile.modelList.includes(name)) {
    ElMessage.warning(`「${name}」已在「${profile.name}」的名单里（首选或备用），无需重复添加`);
    return;
  }
  updateModelList(profile, appendToModelList(profile.modelList, name));
}

// ── 模型注册表 ───────────────────────────────────────────
const providerFilter = ref<string>('all');

const filteredModelIndices = computed(() =>
  models.value
    .map((_, index) => index)
    .filter(
      index =>
        providerFilter.value === 'all' ||
        str(models.value[index]?.api_provider) === providerFilter.value,
    ),
);

const profileListEntries = computed(() =>
  profileEntries.value.map(p => ({ key: p.key, modelList: p.modelList })),
);

/** 注册表"被用途引用"列：「N 首选 / M 备用」，无引用返回空串（由未投入使用灰字替代） */
function usageSummary(model: ConfigItem | undefined): string {
  const name = itemDisplayName(model);
  if (name === '') return '';
  const { first, backup } = modelUsageCounts(profileListEntries.value, name);
  if (first === 0 && backup === 0) return '';
  return `${first} 首选 / ${backup} 备用`;
}

const unusedCount = computed(() => models.value.filter(m => usageSummary(m) === '').length);

function modelAbilityTags(item: ConfigItem | undefined): string[] {
  const tags: string[] = [];
  if (item?.visual === true) tags.push('视觉');
  return tags;
}

function isProviderDangling(model: ConfigItem | undefined): boolean {
  const name = str(model?.api_provider);
  return name !== '' && !providerNames.value.includes(name);
}

// ── 提供商接入折叠汇总 ───────────────────────────────────
/** 折叠状态只在组件内记忆，不持久化：接入信息改动频率低，默认收起即可 */
const providersCollapsed = ref(true);
const providerKeySetCount = computed(
  () => providers.value.filter(p => apiKeySet(p.api_key)).length,
);
const providerWithoutModelsCount = computed(
  () => providerNames.value.filter(n => modelsOfProvider(n).length === 0).length,
);

// ── 连通性测试（按模型名记录，避免删行后下一行继承结果） ──
/** 单行测试态：loading → ok（往返时延 + 服务端模型名）/ error（失败原因） */
interface ModelTestState {
  status: 'loading' | 'ok' | 'error';
  latencyMs?: number;
  model?: string;
  finishReason?: string;
  error?: string;
}
const testStates = ref<Record<string, ModelTestState>>({});

function testStateFor(name: string): ModelTestState | undefined {
  return testStates.value[name];
}

/**
 * 测试该模型的连通性：前端只报提供商名 + 模型标识，连接参数与密钥由
 * 服务端按名从已保存配置解析（改完先保存再测试）；结果就地呈现在按钮旁。
 */
async function testModelConnectivity(modelName: string) {
  const model = modelByName(modelName);
  const identifier = str(model?.model_identifier) || modelName;
  if (identifier === '') {
    ElMessage.warning('该模型未填写模型标识，无法测试');
    return;
  }
  const providerName = str(model?.api_provider);
  if (providerName === '') {
    ElMessage.warning('该模型未设置所属提供商，无法测试');
    return;
  }
  if (!providers.value.find(p => itemDisplayName(p) === providerName)) {
    ElMessage.warning(`所属提供商「${providerName}」不存在，请先接入该提供商`);
    return;
  }
  testStates.value = { ...testStates.value, [modelName]: { status: 'loading' } };
  try {
    const { data } = await llmApi.testModel({ provider: providerName, model: identifier });
    testStates.value = {
      ...testStates.value,
      [modelName]: data.ok
        ? {
            status: 'ok',
            latencyMs: data.latency_ms ?? undefined,
            model: data.model ?? undefined,
            finishReason: data.finish_reason ?? undefined,
          }
        : { status: 'error', error: data.error ?? '测试失败' },
    };
  } catch (e) {
    testStates.value = {
      ...testStates.value,
      [modelName]: {
        status: 'error',
        error: getApiErrorMessage(e, '测试请求失败，请确认服务端可访问'),
      },
    };
  }
}

/** 清掉某个模型名的测试态（模型删除时调用） */
function clearTestState(name: string) {
  if (!(name in testStates.value)) return;
  const next = { ...testStates.value };
  delete next[name];
  testStates.value = next;
}

// ── 常规字段更新（FieldRenderer 出口统一走整值写回） ────
function updateProviderField(index: number, relKey: string, value: unknown) {
  setItemField(providersField.value, index, relKey, value);
}

function updateModelField(index: number, relKey: string, value: unknown) {
  setItemField(modelsField.value, index, relKey, value);
}

// ── 引用守护与改名级联 ──────────────────────────────────
/**
 * provider 改名提交（失焦/回车触发）：先写名字，再算引用方弹确认；
 * 确认级联后指向旧名的模型经 llm_models 数组整值条目更新（变更清单可见、可整体撤销）。
 */
async function commitProviderName(index: number, input: string) {
  const arr = [...providers.value];
  const current = arr[index];
  if (!current || typeof current !== 'object') return;
  const oldName = itemDisplayName(current);
  const newName = input.trim();
  if (newName === '') {
    ElMessage.warning('提供商名称不能为空');
    return;
  }
  if (newName === oldName) return;
  arr[index] = { ...current, name: newName };
  writeArray(providersField.value, arr);
  emit('navigate', buildModelEntityKey('provider', newName));
  if (oldName === '') return;
  const referencing = providerNameReferences(models.value, oldName);
  if (referencing.length === 0) return;
  const ok = await confirmAction(
    `提供商「${oldName}」改名为「${newName}」，有 ${referencing.length} 个模型通过 api_provider 引用它：\n${referencing.join('、')}\n\n是否同步更新这些引用？`,
    '检测到引用该提供商的模型',
    { confirmButtonText: '级联更新引用', cancelButtonText: '仅改提供商名' },
  );
  if (ok) {
    writeArray(modelsField.value, applyProviderRenameToModels(models.value, oldName, newName));
    ElMessage.success(`已级联更新 ${referencing.length} 个模型的 api_provider`);
  }
}

/**
 * model 改名提交：每个 model_list 含旧名的 profile 是独立的数组叶 key，
 * 级联更新各自走逐 key 更新路径——变更清单逐条可见、可逐条撤销。
 */
async function commitModelName(index: number, input: string) {
  const arr = [...models.value];
  const current = arr[index];
  if (!current || typeof current !== 'object') return;
  const oldName = itemDisplayName(current);
  const newName = input.trim();
  if (newName === '') {
    ElMessage.warning('模型名称不能为空');
    return;
  }
  if (newName === oldName) return;
  arr[index] = { ...current, name: newName };
  writeArray(modelsField.value, arr);
  // 测试态按模型名记录：改名后搬到新名下，避免丢结果或串行
  if (oldName in testStates.value) {
    const state = testStates.value[oldName]!;
    const next = { ...testStates.value };
    delete next[oldName];
    next[newName] = state;
    testStates.value = next;
  }
  // 详情键按名字寻址：改名后同步刷新详情目标，避免详情停留在旧名上变"条目不存在"
  emit('navigate', buildModelEntityKey('model', newName));
  if (oldName === '') return;
  const referencing = modelUsageChips(profileListEntries.value, oldName);
  if (referencing.length === 0) return;
  const ok = await confirmAction(
    `模型「${oldName}」改名为「${newName}」，有 ${referencing.length} 处用途引用它：\n${referencing.join('、')}\n\n是否同步更新这些引用？`,
    '检测到引用该模型的用途',
    { confirmButtonText: '级联更新引用', cancelButtonText: '仅改模型名' },
  );
  if (ok) {
    const changed = applyModelRenameToProfileLists(profileListEntries.value, oldName, newName);
    for (const entry of changed) {
      const field = profileEntries.value.find(p => p.key === entry.key)?.modelListField;
      if (field) props.updateValue(field, entry.modelList);
    }
    ElMessage.success(`已级联更新 ${changed.length} 处 model_list 引用`);
  }
}

// ── 增删条目（新增后跳进该条目详情；删除入口在详情头部，删完回总览） ──
function addProvider() {
  const arr = [...providers.value];
  const item = buildDefaultItem(providerItemFields.value);
  item.name = uniqueName(
    arr.map(p => itemDisplayName(p)),
    'new-provider',
  );
  arr.push(item);
  writeArray(providersField.value, arr);
  emit('navigate', buildModelEntityKey('provider', String(item.name)));
}

function addModel() {
  const arr = [...models.value];
  const item = buildDefaultItem(modelItemFields.value);
  item.name = uniqueName(modelNames.value, 'new-model');
  arr.push(item);
  writeArray(modelsField.value, arr);
  providerFilter.value = 'all';
  emit('navigate', buildModelEntityKey('model', String(item.name)));
}

async function removeProvider(index: number) {
  const name = providerDisplayName(index);
  const owned = providerNameReferences(models.value, name);
  const ok = await confirmAction(
    owned.length > 0
      ? `删除提供商「${name}」后，其名下 ${owned.length} 个模型将变为「未归属」（数据不丢失，可改挂其他提供商）。确定删除吗？`
      : `确定删除提供商「${name}」吗？`,
    '删除提供商',
    { confirmButtonText: '删除' },
  );
  if (!ok) return;
  const arr = [...providers.value];
  arr.splice(index, 1);
  writeArray(providersField.value, arr);
  // 详情键按名字寻址，条目已删：navigate 空键回总览（设置壳把空键当退出详情）
  emit('navigate', '');
}

async function removeModel(index: number) {
  const name = modelDisplayName(index);
  const referencing = name === '' ? [] : modelUsageChips(profileListEntries.value, name);
  const ok = await confirmAction(
    referencing.length > 0
      ? `模型「${name}」仍被 ${referencing.join('、')} 引用，删除后这些引用将悬空（schema 校验可能在保存时拒绝）。确定删除吗？`
      : `确定删除模型「${name || '未命名模型'}」吗？`,
    '删除模型',
    { confirmButtonText: '删除' },
  );
  if (!ok) return;
  const arr = [...models.value];
  arr.splice(index, 1);
  writeArray(modelsField.value, arr);
  clearTestState(name);
  // 详情键按名字寻址，条目已删：navigate 空键回总览（设置壳把空键当退出详情）
  emit('navigate', '');
}
</script>

<style scoped>
.model-config-page {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
}

.zone {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
}

.zone-head {
  display: flex;
  align-items: baseline;
  gap: var(--spacing-sm);
}

.zone-head h2 {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
}

.zone-head .cnt {
  font-size: 13px;
  color: var(--text-secondary);
}

.zone-head .side {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: var(--spacing-xs);
}

.zone-foot {
  display: flex;
  justify-content: flex-start;
  margin-top: var(--spacing-xs);
}

.mono {
  font-family: Consolas, 'Courier New', monospace;
}

.p-dot {
  display: inline-block;
  width: 8px;
  height: 8px;
  border-radius: 50%;
  flex: none;
}

/* 首选徽标：只表示名单位置，不是字段 */
.badge {
  display: inline-block;
  font-size: 12px;
  line-height: 1.5;
  border-radius: 4px;
  padding: 0 7px;
  background: var(--color-primary-bg, var(--el-color-primary-light-9));
  color: var(--color-primary);
}

.warn {
  font-size: 13px;
  line-height: 1.5;
  color: var(--color-warning);
  background: var(--color-warning-bg);
  border-radius: var(--radius-sm);
  padding: 4px 8px;
}

/* ── 用途分配总览行（纯展示，整行可点进详情） ──────────── */
.use-rows {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.use-row {
  display: grid;
  grid-template-columns: minmax(260px, 1fr) minmax(220px, 1fr) auto auto;
  align-items: center;
  gap: var(--spacing-md);
  background: var(--bg-elevated);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-lg);
  padding: 10px var(--spacing-md);
  cursor: pointer;
}

.use-row:hover {
  background: var(--color-primary-bg, var(--el-color-primary-light-9));
}

.use-id {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--spacing-xs);
  min-width: 0;
}

.use-name {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}

.use-desc {
  font-size: 13px;
  color: var(--text-secondary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.use-chips {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 5px;
}

.chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 13px;
  font-family: Consolas, 'Courier New', monospace;
  color: var(--text-regular);
  background: var(--bg-card);
  border: 1px solid var(--border-color-light);
  border-radius: 4px;
  padding: 2px 8px;
}

.use-params {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  font-size: 13px;
  color: var(--text-regular);
  white-space: nowrap;
}

.param {
  display: inline-flex;
  align-items: baseline;
  gap: 4px;
}

.param-label {
  font-size: 12px;
  color: var(--text-secondary);
}

.param-unset {
  color: var(--text-placeholder);
}

.use-arrow {
  color: var(--text-placeholder);
}

.unused {
  font-size: 12px;
  color: var(--text-placeholder);
}

.list-empty {
  font-size: 13px;
  color: var(--text-secondary);
}

/* ── 模型注册表 ───────────────────────────────────────── */
.filters {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.fbtn {
  font-size: 13px;
  border: 1px solid var(--border-color-light);
  background: var(--bg-elevated);
  color: var(--text-secondary);
  border-radius: 14px;
  padding: 4px 14px;
  cursor: pointer;
  transition: background var(--transition-fast);
}

.fbtn.on {
  background: var(--color-primary);
  border-color: var(--color-primary);
  color: #fff;
}

.model-table {
  width: 100%;
  border-collapse: collapse;
  background: var(--bg-elevated);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-lg);
  overflow: hidden;
}

.model-table th {
  font-size: 13px;
  font-weight: 500;
  color: var(--text-secondary);
  text-align: left;
  padding: 9px 12px;
  border-bottom: 1px solid var(--border-color-light);
  background: var(--bg-card);
}

.model-table td {
  font-size: 13px;
  color: var(--text-regular);
  padding: 9px 12px;
  border-bottom: 1px solid var(--border-color-light);
  vertical-align: middle;
}

.model-row {
  cursor: pointer;
}

/* 模型标识与名字不同的副行：名字是配置键，标识是传给 API 的真实模型名 */
.id-sub {
  display: block;
  font-size: 12px;
  color: var(--text-secondary);
}

.model-row:hover td {
  background: var(--color-primary-bg, var(--el-color-primary-light-9));
}

.dangling-cell {
  color: var(--color-warning);
}

.tag {
  display: inline-block;
  font-size: 12px;
  border-radius: 4px;
  padding: 1px 7px;
  margin-right: 4px;
  background: var(--color-primary-bg, var(--el-color-primary-light-9));
  color: var(--color-primary);
}

.tag.grey {
  background: var(--bg-card);
  color: var(--text-secondary);
}

.ref {
  font-size: 13px;
  color: var(--color-primary);
}

/* 连通性测试：按钮组右对齐，结果就地呈现，详情走悬停 */
.row-actions {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 4px;
  white-space: nowrap;
}

.test-ok {
  font-size: 13px;
  color: var(--color-success);
}

.test-fail {
  font-size: 13px;
  color: var(--color-danger);
}

/* ── 提供商接入行 ─────────────────────────────────────── */
.prov {
  background: var(--bg-elevated);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-lg);
}

.prov-head {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  padding: 10px var(--spacing-md);
  font-size: 13px;
  cursor: pointer;
  user-select: none;
}

.prov-head:hover {
  background: var(--bg-hover);
}

.prov-head .name {
  font-weight: 600;
  color: var(--text-primary);
}

.prov-head .host {
  font-size: 13px;
  color: var(--text-secondary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.prov-head .key {
  font-size: 12px;
  flex: none;
}

.prov-head .key.is-set {
  color: var(--color-success);
}

.prov-head .key.is-unset {
  color: var(--text-secondary);
}

.prov-head .models-count {
  margin-left: auto;
  font-size: 13px;
  color: var(--text-secondary);
  flex: none;
}

/* ── 详情形态（单实体全宽） ────────────────────────────── */
.entity-detail {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.detail-missing {
  font-size: 13px;
  color: var(--text-secondary);
  background: var(--bg-elevated);
  border: 1px dashed var(--border-color-light);
  border-radius: var(--radius-lg);
  padding: var(--spacing-lg);
  text-align: center;
}

.detail-head {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.detail-head .detail-name {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
  color: var(--text-primary);
}

.detail-head .detail-desc {
  margin: 0;
  font-size: 13px;
  color: var(--text-secondary);
}

.detail-block {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
  background: var(--bg-elevated);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-lg);
  padding: var(--spacing-md);
}

.block-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--color-primary);
}

/* 选择策略：单选 + 各选项一句运行时解释 */
.strategy-group {
  display: flex;
  flex-direction: column;
  align-items: stretch;
  gap: 6px;
}

.strategy-option {
  display: flex;
  align-items: baseline;
  gap: var(--spacing-sm);
}

.strategy-desc {
  font-size: 13px;
  color: var(--text-secondary);
}

/* 名单编辑行 */
.list-row {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  padding: 4px 0;
  border-bottom: 1px dashed var(--border-color-light);
}

.list-row:last-of-type {
  border-bottom: none;
}

.list-order {
  width: 20px;
  text-align: right;
  font-size: 13px;
  color: var(--text-secondary);
  flex: none;
}

.list-model {
  font-size: 13px;
  color: var(--text-primary);
  background: none;
  border: none;
  padding: 0;
  cursor: pointer;
}

.list-model:hover {
  color: var(--color-primary);
  text-decoration: underline;
}

.list-price {
  font-size: 13px;
  color: var(--text-secondary);
  white-space: nowrap;
}

.list-ops {
  margin-left: auto;
  display: flex;
  align-items: center;
}

.list-ops .el-button + .el-button {
  margin-left: 0;
}

.list-add {
  padding-top: var(--spacing-xs);
}

.list-add-select {
  width: 280px;
}

/* 身份行：名称 + 提供商 + 测试连通，横向铺开 */
.name-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  max-width: 420px;
}

.name-field-label {
  font-size: 13px;
  font-weight: 500;
  color: var(--text-primary);
}

.field-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
  gap: var(--spacing-sm);
  align-items: start;
}

.advanced-toggle {
  font-size: 13px;
  color: var(--text-secondary);
  cursor: pointer;
  user-select: none;
}

.advanced-toggle:hover {
  color: var(--color-primary);
}

.name-row {
  display: flex;
  align-items: flex-start;
  gap: var(--spacing-md);
  flex-wrap: wrap;
}

.name-row .name-field {
  flex: 1;
  min-width: 220px;
  max-width: 420px;
}

.name-row .name-field:last-of-type {
  max-width: 360px;
}

.detail-test {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  padding-top: 22px; /* 与左侧标签行对齐 */
}

.detail-references {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--spacing-xs);
  padding: var(--spacing-sm) var(--spacing-md);
  background: var(--bg-elevated);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-lg);
}

.ref-label {
  font-size: 13px;
  color: var(--text-secondary);
  margin-right: var(--spacing-xs);
}

.usage-link {
  font-size: 13px;
  color: var(--color-primary);
  background: var(--color-primary-bg, var(--el-color-primary-light-9));
  border: none;
  border-radius: 4px;
  padding: 2px 9px;
  cursor: pointer;
}

.usage-link:hover {
  text-decoration: underline;
}

.usage-add {
  width: 160px;
}

.detail-embed-status {
  font-size: 13px;
}
</style>
