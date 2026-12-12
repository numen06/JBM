<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { Bell, CheckCheck, ChevronRight, Mail, RefreshCw, Search, Trash2 } from 'lucide-vue-next'
import PageHeader from '@/components/PageHeader.vue'
import MessageToolbar from '@/components/MessageToolbar.vue'
import DataTableShell from '@/components/DataTableShell.vue'
import PaginationBar from '@/components/PaginationBar.vue'
import Button from '@/components/ui/Button.vue'
import Badge from '@/components/ui/Badge.vue'
import Input from '@/components/ui/Input.vue'
import Select from '@/components/ui/Select.vue'
import Dialog from '@/components/ui/Dialog.vue'
import { usePagedList } from '@/composables/usePagedList'
import { useFeedback } from '@/composables/useFeedback'
import { getUnreadMessageCount, listCurrentMessages } from '@/api/messages'
import type { PushMessage } from '@/api/types'
import { useMessageStore } from '@/stores/messages'

const feedback = useFeedback()
const messageStore = useMessageStore()
const statusFilter = ref<'all' | 'unread'>('all')
const typeFilter = ref<'all' | 'notification' | 'alarm' | 'alert'>('all')
const sourceFilter = ref<'all' | 'system' | 'user'>('all')
const selectedIds = ref<Set<string>>(new Set())
const keyword = ref('')
const openedMessage = ref<PushMessage | null>(null)
const selectionMode = ref(false)

const { items, total, page, loading, error, load, pageSize } = usePagedList<PushMessage>(
  (p, s) =>
    listCurrentMessages(p, s, {
      keyword: keyword.value || undefined,
      readFlag: statusFilter.value === 'unread' ? false : undefined,
      type: typeFilter.value === 'all' ? undefined : typeFilter.value,
      sourceType: sourceFilter.value === 'all' ? undefined : sourceFilter.value,
    }),
  12,
)

function refreshVisibleMessages() {
  if (!loading.value && !selectionMode.value) {
    return load(page.value, pageSize.value, { silent: true })
  }
}
watch(() => messageStore.lastRealtimeMessage, () => { void refreshVisibleMessages() })

let syncTimer: ReturnType<typeof setInterval> | undefined
onMounted(() => {
  syncTimer = setInterval(async () => {
    if (document.hidden || loading.value) return
    try {
      const unread = await getUnreadMessageCount()
      if (syncTimer === undefined || unread === messageStore.unreadCount) return
      await Promise.all([refreshVisibleMessages(), messageStore.refreshSummary()])
    } catch {
      // Keep the current page and unread indicator while the connection recovers.
    }
  }, 10000)
})
onUnmounted(() => {
  clearInterval(syncTimer)
  syncTimer = undefined
})

const selectedList = computed(() => [...selectedIds.value])
const allChecked = computed(() => {
  if (!items.value.length) return false
  return items.value.every((message) => message.msgId && selectedIds.value.has(message.msgId))
})

function toggleFilter(filter: 'all' | 'unread') {
  statusFilter.value = filter
  selectedIds.value = new Set()
  load(1)
}

function toggleAll() {
  if (allChecked.value) {
    selectedIds.value = new Set()
    return
  }
  selectedIds.value = new Set(items.value.map((message) => message.msgId).filter(Boolean) as string[])
}

function toggleRow(message: PushMessage) {
  if (!message.msgId) return
  const next = new Set(selectedIds.value)
  if (next.has(message.msgId)) next.delete(message.msgId)
  else next.add(message.msgId)
  selectedIds.value = next
}

function formatTime(value?: string) {
  if (!value) return '-'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return date.toLocaleString()
}

function messageTime(value?: string) {
  return value?.replace('T', ' ').replace(/^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}).*$/, '$1') || ''
}

function toggleSelectionMode() {
  selectionMode.value = !selectionMode.value
  if (!selectionMode.value) selectedIds.value = new Set()
}

function messagePreview(message: PushMessage) {
  const raw = typeof message.content === 'string' ? message.content : JSON.stringify(message.content ?? '')
  return raw.replace(/\s+/g, ' ').trim() || '暂无内容'
}

async function openMessage(message: PushMessage) {
  openedMessage.value = message
  if (!message.readFlag && message.msgId) {
    await messageStore.read([message.msgId])
    message.readFlag = true
    await messageStore.refreshSummary()
  }
}

function closeMessage(open: boolean) {
  if (!open) openedMessage.value = null
}

function typeLabel(type?: string) {
  if (type === 'alarm') return '警报'
  if (type === 'alert') return '弹窗'
  return '通知'
}

function typeVariant(type?: string) {
  if (type === 'alarm' || type === 'alert') return 'destructive'
  return 'secondary'
}

function sourceLabel(message: PushMessage) {
  return message.sysMsg || !message.sendUserId ? '系统通知' : '用户消息'
}

async function refresh() {
  await load(page.value)
  await messageStore.refreshSummary()
}

function search() {
  selectedIds.value = new Set()
  load(1)
}

function filterChanged() {
  selectedIds.value = new Set()
  load(1)
}

async function markSelectedRead() {
  const ids = selectedList.value
  if (!ids.length) return
  await messageStore.read(ids)
  selectedIds.value = new Set()
  feedback.toast.success('选中消息已标记为已读')
  await refresh()
}

async function markAllRead() {
  await messageStore.readAllCurrent()
  selectedIds.value = new Set()
  feedback.toast.success('全部消息已标记为已读')
  await refresh()
}

async function markSelectedUnread() {
  const ids = selectedList.value
  if (!ids.length) return
  await messageStore.unread(ids)
  selectedIds.value = new Set()
  feedback.toast.success('选中消息已标记为未读')
  await refresh()
}

async function deleteSelected() {
  const ids = selectedList.value
  if (!ids.length) return
  const confirmed = await feedback.confirm({
    title: '删除消息',
    message: `确认删除选中的 ${ids.length} 条消息？`,
    variant: 'destructive',
  })
  if (!confirmed) return
  await messageStore.remove(ids)
  selectedIds.value = new Set()
  feedback.toast.success('选中消息已删除')
  await refresh()
}
</script>

<template>
  <div class="user-message-center">
    <PageHeader title="消息中心" />

    <MessageToolbar @search="search">
      <template #search>
        <Input v-model="keyword" aria-label="搜索消息" placeholder="搜索标题、内容或消息 ID" />
        <Button type="submit" :disabled="loading"><Search class="h-4 w-4" />搜索</Button>
      </template>
      <template #filters>
        <Select v-model="sourceFilter" aria-label="消息来源" @update:model-value="filterChanged">
          <option value="all">全部来源</option><option value="system">系统通知</option><option value="user">用户消息</option>
        </Select>
        <Select v-model="typeFilter" aria-label="消息类型" @update:model-value="filterChanged">
          <option value="all">全部类型</option><option value="notification">通知</option><option value="alarm">警报</option><option value="alert">弹窗</option>
        </Select>
      </template>
      <template #status>
        <Button :variant="statusFilter === 'all' ? 'secondary' : 'ghost'" :aria-pressed="statusFilter === 'all'" size="sm" @click="toggleFilter('all')">全部</Button>
        <Button :variant="statusFilter === 'unread' ? 'secondary' : 'ghost'" :aria-pressed="statusFilter === 'unread'" size="sm" @click="toggleFilter('unread')">未读</Button>
      </template>
      <template #actions>
        <Button v-if="messageStore.unreadCount > 0" variant="outline" :disabled="loading" @click="markAllRead"><CheckCheck class="h-4 w-4" />全部已读</Button>
        <Button variant="outline" :disabled="loading" @click="refresh"><RefreshCw class="h-4 w-4" />刷新</Button>
      </template>
      <template v-if="selectedList.length" #batch>
        <span class="text-sm text-muted-foreground">已选择 {{ selectedList.length }} 条</span>
        <Button variant="outline" size="sm" @click="markSelectedRead"><CheckCheck class="h-4 w-4" />标为已读</Button>
        <Button variant="outline" size="sm" @click="markSelectedUnread"><Mail class="h-4 w-4" />标为未读</Button>
        <Button variant="outline" size="sm" @click="deleteSelected"><Trash2 class="h-4 w-4" />删除</Button>
      </template>
    </MessageToolbar>

    <div class="message-list-heading">
      <span>共 {{ total }} 条消息</span>
      <Button variant="ghost" size="sm" :disabled="!items.length || loading" @click="toggleSelectionMode">{{ selectionMode ? '完成管理' : '批量管理' }}</Button>
    </div>
    <DataTableShell :loading="loading" :error="error" :empty="!items.length" empty-text="暂无符合条件的消息">
      <div class="message-cards" aria-label="消息列表">
        <button v-if="selectionMode" type="button" class="justify-self-start text-sm text-primary" @click="toggleAll">{{ allChecked ? '取消全选' : '全选本页' }}</button>
        <article
          v-for="message in items"
          :key="message.msgId"
          class="message-card flex items-center gap-3 rounded-lg border border-border bg-card"
          :class="{ 'message-card-unread': !message.readFlag }"
        >
          <input
            v-if="selectionMode" type="checkbox" class="ml-4 h-4 w-4 shrink-0"
            :aria-label="`选择消息：${message.title || '无标题'}`"
            :checked="!!message.msgId && selectedIds.has(message.msgId)" @change="toggleRow(message)"
          />
          <button type="button" class="flex min-w-0 flex-1 items-start gap-3 p-4 text-left" @click="openMessage(message)">
            <span class="message-icon mt-0.5 grid shrink-0 place-items-center rounded-full" aria-hidden="true">
              <Bell class="h-4 w-4" />
            </span>
            <span class="min-w-0 flex-1">
              <span class="flex items-center gap-2">
                <span class="line-clamp-2 break-all text-sm font-semibold">{{ message.title || '无标题' }}</span>
                <span v-if="!message.readFlag" class="message-dot shrink-0 rounded-full" role="img" aria-label="未读" />
              </span>
              <span class="mt-1 line-clamp-2 break-all text-sm text-muted-foreground">{{ messagePreview(message) }}</span>
              <time v-if="message.createTime" class="mt-2 block text-xs tabular-nums text-muted-foreground">{{ messageTime(message.createTime) }}</time>
            </span>
            <ChevronRight class="my-auto h-4 w-4 shrink-0 text-muted-foreground" aria-hidden="true" />
          </button>
        </article>
      </div>
      <PaginationBar :page="page" :total="total" :page-size="pageSize" @change="load" />
    </DataTableShell>
    <Dialog :open="!!openedMessage" title="消息详情" class="max-w-lg" @update:open="closeMessage">
      <div v-if="openedMessage" class="space-y-4">
        <div class="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
          <span>{{ sourceLabel(openedMessage) }}</span>
          <span>·</span>
          <span>{{ formatTime(openedMessage.createTime) }}</span>
          <Badge :variant="typeVariant(openedMessage.type)">{{ typeLabel(openedMessage.type) }}</Badge>
        </div>
        <h2 class="text-lg font-semibold leading-6">{{ openedMessage.title || '无标题' }}</h2>
        <div class="max-h-[60vh] overflow-auto whitespace-pre-wrap break-words text-sm leading-6 text-foreground/90">{{ typeof openedMessage.content === 'string' ? openedMessage.content : JSON.stringify(openedMessage.content ?? '', null, 2) }}</div>
      </div>
    </Dialog>
  </div>
</template>

<style scoped>
.message-list-heading { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 8px; font-size: 13px; color: var(--color-muted-foreground); }
.message-cards { display: grid; gap: 10px; padding: 12px; }
.message-card-unread { border-color: color-mix(in srgb, var(--color-primary) 32%, var(--color-border)); }
.message-card:hover { border-color: var(--color-primary); }
.message-icon { width: 32px; height: 32px; background: var(--color-muted); color: var(--color-muted-foreground); }
.message-card-unread .message-icon { color: var(--color-primary); background: color-mix(in srgb, var(--color-primary) 10%, transparent); }
.message-dot { width: 8px; height: 8px; background: #ed4960; }
</style>
