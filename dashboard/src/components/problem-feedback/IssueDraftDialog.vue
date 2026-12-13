<template>
  <el-dialog
    :model-value="modelValue"
    title="起草 GitHub issue"
    width="720px"
    append-to-body
    @update:model-value="(value: boolean) => emit('update:modelValue', value)"
    @open="loadDraft"
  >
    <p class="draft-hint">
      草稿由服务端按这条记录生成（玩家名已换成「某位玩家」）；截图不随草稿走， 开完 issue 后在
      GitHub 网页编辑时再上传。
    </p>
    <div v-loading="draftLoading" class="draft-body">
      <el-form label-width="48px" @submit.prevent>
        <el-form-item label="仓库">
          <el-input v-model="repo" placeholder="owner/repo" />
        </el-form-item>
        <el-form-item label="标题">
          <div class="draft-copy-row">
            <span class="draft-title-text">{{ title }}</span>
            <el-button size="small" @click="copyText(title, '标题')">复制标题</el-button>
          </div>
        </el-form-item>
        <el-form-item label="正文">
          <div class="draft-copy-row draft-body-row">
            <el-input v-model="body" type="textarea" :rows="10" readonly class="draft-body-text" />
            <el-button size="small" @click="copyText(body, '正文')">复制正文</el-button>
          </div>
        </el-form-item>
      </el-form>

      <el-alert v-if="createError" :title="createError" type="error" show-icon :closable="false" />
      <el-alert v-if="draftError" :title="draftError" type="error" show-icon :closable="false" />

      <!-- 服务端直接创建成功后就地显示链接，不关窗（人可能还要去网页补截图） -->
      <p v-if="createdIssueUrl" class="draft-created">
        已创建：
        <a :href="createdIssueUrl" target="_blank" rel="noopener noreferrer">{{
          createdIssueUrl
        }}</a>
      </p>

      <el-divider />
      <p class="draft-hint">
        也可以自己开：复制标题与正文，到 GitHub 网页上建 issue，再把地址贴回来。
      </p>
      <div class="draft-manual-row">
        <el-button size="small" @click="copyText(title + '\n\n' + body, '标题与正文')">
          复制标题与正文
        </el-button>
        <el-input
          v-model="manualIssueUrl"
          class="draft-manual-input"
          placeholder="https://github.com/.../issues/..."
        />
        <el-button size="small" type="primary" :loading="savingUrl" @click="saveIssueUrl">
          保存地址
        </el-button>
      </div>
    </div>
    <template #footer>
      <el-button @click="emit('update:modelValue', false)">取消</el-button>
      <el-button type="primary" :loading="creating" :disabled="draftLoading" @click="createIssue">
        直接创建
      </el-button>
    </template>
  </el-dialog>
</template>

<script setup lang="ts">
/**
 * 起草 issue 弹窗（问题反馈页）
 *
 * 打开时向服务端拉这条记录的 issue 草稿（仓库给默认值可改；标题与正文只读，
 * 供复制）。两条开 issue 的路：[直接创建] 让服务端用 gh 创建，成功后就地显示
 * issue 链接；或复制草稿人肉到 GitHub 网页开，把地址贴回来 [保存地址] 登记。
 * 创建 / 保存成功抛 saved，父组件重拉推送结果刷新 issue 行。
 *
 * 不含定时器 / 订阅 / WebSocket，无 keep-alive 生命周期语义。
 */
import { ref } from 'vue';
import { ElMessage } from 'element-plus';
import { problemFeedbackApi } from '@/api/problemFeedback';
import { getApiErrorMessage } from '@/utils/apiError';

const props = defineProps<{ modelValue: boolean; feedbackId: number | null }>();
const emit = defineEmits<{ 'update:modelValue': [value: boolean]; saved: [] }>();

const repo = ref('');
const title = ref('');
const body = ref('');
const draftLoading = ref(false);
const draftError = ref('');
const creating = ref(false);
const createError = ref('');
const createdIssueUrl = ref('');
const manualIssueUrl = ref('');
const savingUrl = ref(false);

/** 打开时拉草稿；仓库用服务端给的默认值，标题正文清空重填 */
async function loadDraft(): Promise<void> {
  draftError.value = '';
  createError.value = '';
  createdIssueUrl.value = '';
  manualIssueUrl.value = '';
  repo.value = '';
  title.value = '';
  body.value = '';
  if (props.feedbackId === null) return;
  draftLoading.value = true;
  try {
    const { data } = await problemFeedbackApi.getIssueDraft(props.feedbackId);
    repo.value = data.repo;
    title.value = data.title;
    body.value = data.body;
  } catch (error) {
    draftError.value = getApiErrorMessage(error, 'issue 草稿加载失败');
  } finally {
    draftLoading.value = false;
  }
}

/** 复制到剪贴板；失败提示手动复制（浏览器权限或非安全上下文会拒绝） */
async function copyText(text: string, what: string): Promise<void> {
  try {
    await navigator.clipboard.writeText(text);
    ElMessage.success(`已复制${what}`);
  } catch {
    ElMessage.warning('复制失败，请手动选择文本复制');
  }
}

/** 服务端用 gh 直接创建；成功就地显示链接并抛 saved（不关窗） */
async function createIssue(): Promise<void> {
  if (props.feedbackId === null || creating.value) return;
  if (!repo.value.trim()) {
    createError.value = '仓库不能为空（格式 owner/repo）';
    return;
  }
  creating.value = true;
  createError.value = '';
  try {
    const { data } = await problemFeedbackApi.createIssue(props.feedbackId, {
      repo: repo.value.trim(),
      title: title.value,
      body: body.value,
    });
    createdIssueUrl.value = data.issue_url;
    emit('saved');
  } catch (error) {
    // 创建失败不关窗：原因留在窗内，人可改仓库或改走手动路
    createError.value = getApiErrorMessage(error, '创建 issue 失败');
  } finally {
    creating.value = false;
  }
}

/** 人肉开完 issue 后把地址登记回来；成功关窗并抛 saved */
async function saveIssueUrl(): Promise<void> {
  if (props.feedbackId === null || savingUrl.value) return;
  const url = manualIssueUrl.value.trim();
  if (!url) {
    createError.value = '先把 issue 地址贴进输入框';
    return;
  }
  savingUrl.value = true;
  createError.value = '';
  try {
    await problemFeedbackApi.saveIssueUrl(props.feedbackId, url);
    emit('saved');
    emit('update:modelValue', false);
  } catch (error) {
    createError.value = getApiErrorMessage(error, '保存 issue 地址失败');
  } finally {
    savingUrl.value = false;
  }
}
</script>

<style scoped>
.draft-hint {
  margin: 0 0 10px;
  color: var(--text-secondary);
  font-size: 13px;
}

.draft-copy-row {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  width: 100%;
}

.draft-title-text {
  flex: 1;
  font-size: 13px;
  word-break: break-word;
  padding-top: 2px;
}

.draft-body-row {
  align-items: flex-start;
}

.draft-body-text {
  flex: 1;
}

.draft-created {
  margin: 10px 0 0;
  font-size: 13px;
  word-break: break-all;
}

.draft-manual-row {
  display: flex;
  gap: 8px;
  align-items: center;
  flex-wrap: wrap;
}

.draft-manual-input {
  flex: 1;
  min-width: 240px;
}
</style>
