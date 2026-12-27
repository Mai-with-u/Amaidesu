<template>
  <div
    class="field-renderer"
    :class="{ 'is-modified': isModified, 'has-error': error, 'field-renderer--h': isHorizontal }"
    :data-config-key="field.key"
  >
    <!-- 左列：标签 + 描述（水平行布局时控件靠右同行；宽字段/纵向模式为上下堆叠） -->
    <div class="field-left">
      <!-- 字段标签 -->
      <div class="field-header">
        <label class="field-label">
          {{ field.label }}
          <span v-if="field.required" class="required-mark">*</span>
          <el-tag v-if="field.readonly" size="small" type="info" effect="plain" class="readonly-tag"
            >只读</el-tag
          >
          <!-- 描述图标模式：ⓘ 悬浮展示，替代内联段落（密集字段列表节省纵向空间） -->
          <el-tooltip
            v-if="field.description && showDescriptionIcon"
            :content="field.description"
            placement="top"
          >
            <el-icon class="description-icon"><InfoFilled /></el-icon>
          </el-tooltip>
        </label>
        <el-tag v-if="isModified" size="small" type="warning" effect="plain">已修改</el-tag>
      </div>

      <!-- 字段描述（icon 模式改走上方 ⓘ 悬浮，不重复渲染内联段落） -->
      <p v-if="field.description && !showDescriptionIcon" class="field-description">
        {{ field.description }}
      </p>
    </div>

    <!-- 字段输入 -->
    <div class="field-input">
      <!-- 滑条控件：slider 拖拽 + 数字框精调绑同一值。置于链头：slider 字段的 type 多为
           integer/float，若排在 type 分支之后会被整数/浮点分支先拦截，滑条永不渲染 -->
      <template v-if="field.widget === 'slider'">
        <div class="slider-control">
          <el-slider
            v-model="sliderModel"
            :min="field.validation?.min"
            :max="field.validation?.max"
            :disabled="field.readonly"
          />
          <el-input-number
            v-model="sliderModel"
            :min="field.validation?.min"
            :max="field.validation?.max"
            :disabled="field.readonly"
            controls-position="right"
          />
        </div>
      </template>

      <!-- 字符串类型 -->
      <template v-else-if="field.type === 'string'">
        <el-input
          v-if="field.sensitive"
          v-model="textModel"
          type="password"
          show-password
          :placeholder="defaultPlaceholder"
          :disabled="field.readonly"
          @input="handleChange"
        />
        <el-input
          v-else-if="isLongText"
          v-model="textModel"
          type="textarea"
          :rows="3"
          :placeholder="defaultPlaceholder"
          :disabled="field.readonly"
          @input="handleChange"
        />
        <el-input
          v-else
          v-model="textModel"
          :placeholder="defaultPlaceholder"
          :disabled="field.readonly"
          @input="handleChange"
        />
      </template>

      <!-- 整数类型 -->
      <template v-else-if="field.type === 'integer'">
        <el-input-number
          v-model="numberModel"
          :min="field.validation?.min"
          :max="field.validation?.max"
          :step="1"
          :placeholder="defaultPlaceholder"
          controls-position="right"
          :disabled="field.readonly"
          @change="handleChange"
        />
      </template>

      <!-- 定长数值元组：一行并排数字输入（如截图区域 [x, y, w, h]），替代逐项添加的通用数组编辑器。
           widget 优先于 type（挂在同一条 v-if 链上）——脱链的 v-if 会让元组字段同时渲染
           type 控件与元组控件两套输入，且都绑 localValue，一处编辑另一处同步 -->
      <template v-else-if="field.widget === 'fixed-tuple'">
        <div class="fixed-tuple" :disabled="field.readonly">
          <el-input-number
            v-for="(_, i) in tupleLength"
            :key="i"
            :model-value="tupleValues[i]"
            size="small"
            controls-position="right"
            :disabled="field.readonly"
            @update:model-value="setTupleValue(i, $event)"
          />
        </div>
      </template>

      <!-- 浮点数类型 -->
      <template v-else-if="field.type === 'float'">
        <el-input-number
          v-model="numberModel"
          :min="field.validation?.min"
          :max="field.validation?.max"
          :step="0.1"
          :precision="field.precision"
          :placeholder="defaultPlaceholder"
          controls-position="right"
          :disabled="field.readonly"
          @change="handleChange"
        />
      </template>

      <!-- 布尔类型 -->
      <template v-else-if="field.type === 'boolean'">
        <el-switch v-model="boolModel" :disabled="field.readonly" @change="handleChange" />
      </template>

      <!-- 选择类型 -->
      <template v-else-if="field.type === 'select'">
        <el-select
          v-model="selectModel"
          :placeholder="'请选择'"
          :disabled="field.readonly"
          @change="handleChange"
        >
          <el-option
            v-for="option in selectOptions"
            :key="option"
            :label="option"
            :value="option"
          />
        </el-select>
      </template>

      <!-- 数组类型 -->
      <template v-else-if="field.type === 'array'">
        <ArrayEditor v-model="localValue" :field="field" @change="handleChange" />
      </template>

      <!-- 对象类型：有 properties 时递归渲染子字段 -->
      <template
        v-else-if="
          field.type === 'object' && field.properties && Object.keys(field.properties).length > 0
        "
      >
        <div class="nested-object">
          <FieldRenderer
            v-for="(propField, propKey) in field.properties"
            :key="propKey"
            :field="propField"
            :model-value="getObjectValue(propKey)"
            :pending-key="`${field.key}.${propKey}`"
            @update:model-value="setObjectValue(propKey, $event)"
          />
        </div>
      </template>

      <!-- 对象类型：无 properties（自由 dict），键值对编辑 -->
      <template v-else-if="field.type === 'object'">
        <DictEditor
          :model-value="localValue"
          @update:model-value="setDictValue"
          @change="handleChange"
        />
      </template>

      <!-- 未知类型 -->
      <template v-else>
        <el-input
          v-model="textModel"
          :placeholder="`未知类型: ${field.type}`"
          @input="handleChange"
        />
      </template>
    </div>

    <!-- 错误提示 -->
    <p v-if="error" class="field-error">{{ error }}</p>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, watch } from 'vue';
import { InfoFilled } from '@element-plus/icons-vue';
import type { ConfigFieldSchema } from '@/types/settings';
import {
  defaultPlaceholder as defaultPlaceholderOf,
  isLongTextOf,
  tupleJoin,
  tupleSplit,
  validateValue as validateField,
} from '@/utils/configField';
import ArrayEditor from './ArrayEditor.vue';
import DictEditor from './DictEditor.vue';
import { useConfigEditContext } from './configEditContext';

const props = defineProps<{
  field: ConfigFieldSchema;
  modelValue: unknown;
  /**
   * 「已修改」判定的待保存清单寻址键，缺省用 field.key。数组元素槽位等
   * field.key 不在清单键空间里的嵌套渲染由宿主下发合成键（如 `<数组key>.<下标>.<子字段>`）。
   */
  pendingKey?: string;
  /** 水平行布局：标签+描述居左、控件居右；宽字段（数组/对象/长文本）自动回退上下堆叠 */
  horizontal?: boolean;
  /** 描述强制走 ⓘ 悬浮（行分组成员用：内联段落会让同行各列高度参差） */
  descriptionAsIcon?: boolean;
}>();

const emit = defineEmits<{
  'update:modelValue': [value: unknown];
}>();

// 修改态判定的单一入口：查 store 的待保存清单（配置编辑上下文）
const { isModified: isModifiedInStore } = useConfigEditContext();

// 本地值
const localValue = ref<unknown>(props.modelValue ?? props.field.default);

// 监听外部值变化
watch(
  () => props.modelValue,
  newVal => {
    localValue.value = newVal ?? props.field.default;
  },
);

// 是否为长文本（判定规则见 utils/configField.ts 的 isLongTextOf）
const isLongText = computed(() => isLongTextOf(props.field, props.modelValue));

/** 宽字段判定：数组/对象编辑器与长文本需要横向空间，走上下堆叠布局 */
const isWideField = computed(
  () =>
    props.field.width === 'full' ||
    props.field.type === 'array' ||
    props.field.type === 'object' ||
    isLongText.value,
);

/** 水平行布局生效判定（宽字段回退纵向） */
const isHorizontal = computed(() => props.horizontal === true && !isWideField.value);

// 描述展示形态：icon = 标签旁 ⓘ 悬浮（行分组成员强制 icon），inline = 内联段落；缺省 inline
const showDescriptionIcon = computed(
  () => props.descriptionAsIcon === true || (props.field.descriptionDisplay ?? 'inline') === 'icon',
);

// 各控件分支的取值视图：模板按 field.type 分支渲染，分支守卫 TS 推导不了，
// 视图 get/set 只对 localValue 做类型收窄与原样透传，不做任何值转换。
// 断言成立依据：每个视图只挂在对应 field.type 的分支控件上，值形态由该分支保证。
const textModel = computed<string>({
  get: () => localValue.value as string,
  set: v => {
    localValue.value = v;
  },
});
const numberModel = computed<number | undefined>({
  get: () => localValue.value as number | undefined,
  set: v => {
    localValue.value = v;
  },
});
const boolModel = computed<boolean>({
  get: () => localValue.value as boolean,
  set: v => {
    localValue.value = v;
  },
});
const selectModel = computed<string | number | boolean>({
  get: () => localValue.value as string | number | boolean,
  set: v => {
    localValue.value = v;
  },
});

// 滑条 + 数字框共用的数值视图：localValue 缺失时回退字段默认值，非数值输入不驱动控件
const sliderModel = computed<number>({
  get: () => {
    if (typeof localValue.value === 'number') return localValue.value;
    const d = props.field.default;
    return typeof d === 'number' ? d : (props.field.validation?.min ?? 0);
  },
  set: val => {
    localValue.value = val;
    handleChange();
  },
});

// 占位提示（规则见 utils/configField.ts 的 defaultPlaceholder）
const defaultPlaceholder = computed(() => defaultPlaceholderOf(props.field));

// 选择选项
const selectOptions = computed(() => {
  return props.field.validation?.options || [];
});

// 定长数值元组：按标记长度拆成并排数字输入（拆合规则见 utils/configField.ts）
const tupleLength = computed(() =>
  props.field.widget === 'fixed-tuple' ? (props.field.tupleLength ?? 4) : 0,
);

const tupleValues = computed<(number | undefined)[]>(() =>
  tupleSplit(localValue.value, tupleLength.value),
);

function setTupleValue(index: number, value: number | undefined) {
  const next = [...tupleValues.value];
  next[index] = value;
  localValue.value = tupleJoin(next);
  handleChange();
}

// 是否已修改：查 store 待保存清单（pendingChanges 是唯一事实源，与页头徽标/变更清单同源）
const isModified = computed(() =>
  isModifiedInStore(props.pendingKey ?? props.field.key, localValue.value),
);

// 错误信息
const error = ref<string | null>(null);

// 自由 dict 字段的值更新
function setDictValue(val: unknown) {
  localValue.value = val;
  handleChange();
}

// 处理变更：无论校验是否通过都上抛——非法值也要进待保存清单（store 侧标记并
// 阻止保存），控件保留非法值显示与错误提示；校验通过则错误提示清除
function handleChange() {
  error.value = validateField(props.field, localValue.value);
  emit('update:modelValue', localValue.value);
}

// 对象类型辅助方法
function getObjectValue(key: string): unknown {
  const obj = (localValue.value as Record<string, unknown>) || {};
  return obj[key];
}

function setObjectValue(key: string, value: unknown) {
  const obj = (localValue.value as Record<string, unknown>) || {};
  obj[key] = value;
  localValue.value = { ...obj };
  handleChange();
}
</script>

<style scoped>
.field-renderer {
  padding: var(--spacing-md);
  background: var(--bg-card);
  border-radius: var(--radius-md);
  border: 1px solid var(--border-color-light);
  transition:
    border-color var(--transition-fast),
    background-color var(--transition-fast);
}

.field-renderer.is-modified {
  border-color: var(--color-warning);
  background: rgba(230, 162, 60, 0.05);
}

.field-renderer.has-error {
  border-color: var(--color-danger);
}

.field-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: var(--spacing-xs);
}

/* ── 水平行布局：标签列固定宽居左，控件列占满剩余宽度；错误提示独占一行 ── */
.field-renderer--h {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
  gap: 0 var(--spacing-lg);
}

.field-renderer--h .field-left {
  width: 260px;
  flex-shrink: 0;
}

.field-renderer--h .field-header {
  margin-bottom: 0;
}

.field-renderer--h .field-description {
  margin-bottom: 0;
  margin-top: 2px;
}

.field-renderer--h .field-input {
  flex: 1;
  min-width: 0;
  /* 控件占满标签右侧全部宽度：行右侧不留空带 */
}

.field-renderer--h .field-error {
  flex-basis: 100%;
  margin: var(--spacing-xs) 0 0 calc(260px + var(--spacing-lg));
}

.field-label {
  font-size: 14px;
  font-weight: 500;
  color: var(--text-primary);
}

.readonly-tag {
  margin-left: 6px;
  vertical-align: middle;
}

.description-icon {
  margin-left: 4px;
  font-size: 13px;
  color: var(--text-secondary);
  vertical-align: middle;
  cursor: help;
}

.field-description {
  font-size: 12px;
  color: var(--text-secondary);
  margin: 0 0 var(--spacing-sm);
  line-height: 1.5;
}

.field-input {
  width: 100%;
}

.field-input :deep(.el-input),
.field-input :deep(.el-select),
.field-input :deep(.el-input-number) {
  width: 100%;
}

.field-input :deep(.el-textarea__inner) {
  font-family: var(--font-mono);
}

/* 定长数值元组：一行并排的数字输入 */
.fixed-tuple {
  display: flex;
  gap: var(--spacing-xs);
}

.fixed-tuple :deep(.el-input-number) {
  flex: 1;
  min-width: 0;
}

/* 滑条 + 数字框：并排布局，数字框固定宽精调 */
.slider-control {
  display: flex;
  align-items: center;
  gap: var(--spacing-md);
}

.slider-control :deep(.el-slider) {
  flex: 1;
}

.slider-control :deep(.el-input-number) {
  width: 130px;
  flex-shrink: 0;
}

.field-error {
  margin: var(--spacing-xs) 0 0;
  font-size: 12px;
  color: var(--color-danger);
}

.nested-object {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
  padding: var(--spacing-sm);
  background: var(--bg-hover);
  border-radius: var(--radius-sm);
}
</style>
