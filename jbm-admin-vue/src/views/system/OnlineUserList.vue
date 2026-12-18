<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { RefreshCw, RotateCcw, Search } from 'lucide-vue-next'
import PageHeader from '@/components/PageHeader.vue'
import DataTableShell from '@/components/DataTableShell.vue'
import PaginationBar from '@/components/PaginationBar.vue'
import OrgTreeSelect from '@/components/OrgTreeSelect.vue'
import Button from '@/components/ui/Button.vue'
import Input from '@/components/ui/Input.vue'
import Select from '@/components/ui/Select.vue'
import Table from '@/components/ui/Table.vue'
import Badge from '@/components/ui/Badge.vue'
import { usePagedList } from '@/composables/usePagedList'
import { usePermission } from '@/composables/usePermission'
import { useFeedback } from '@/composables/useFeedback'
import { listApps } from '@/api/app'
import {
  expireToken,
  expireTokenImmediately,
  kickoutUser,
  listOnlineUsers,
  logoutUser,
} from '@/api/online'
import type { BaseApp, SysUserOnline } from '@/api/types'
import { sessionStatus } from '@/api/auth'
import { useAuthStore } from '@/stores/auth'
import { optionalSnowflakeIdParam, toSnowflakeIdString } from '@/lib/snowflakeId'

const { hasAction, isSuperAdmin } = usePermission()
const feedback = useFeedback()

const userName = ref('')
const ipaddr = ref('')
const appIdFilter = ref<number | string>('')
const companyIdFilter = ref<number | string | null>('')
const apps = ref<BaseApp[]>([])
const policy = ref<Record<string, number> | null>(null)

function duration(seconds: number) {
  if (seconds % 86400 === 0) return `${seconds / 86400} 天`
  if (seconds % 3600 === 0) return `${seconds / 3600} 小时`
  return `${Math.round(seconds / 60)} 分钟`
}
const actionError = ref('')
const actionLoading = ref(false)

const appNameMap = computed(() => {
  const map = new Map<string, string>()
  for (const app of apps.value) {
    if (app.appId != null) {
      const key = toSnowflakeIdString(app.appId)
      if (!map.has(key)) map.set(key, app.appName ?? key)
    }
  }
  return map
})

const appOptions = computed(() => {
  const seen = new Set<string>()
  return apps.value.filter((app) => {
    if (app.appId == null) return false
    const key = toSnowflakeIdString(app.appId)
    if (seen.has(key)) return false
    seen.add(key)
    return true
  })
})

onMounted(async () => {
  try {
    const data = await listApps(1, 200)
    apps.value = data.contents ?? []
  } catch {
    apps.value = []
  }
  try {
    const status = await sessionStatus(useAuthStore().accessToken)
    policy.value = { ...status.policy, 'mobile-refresh-seconds': status.mobileRefreshSeconds }
  } catch { policy.value = null }
})

function buildSearch() {
  return {
    userName: userName.value.trim() || undefined,
    ipaddr: ipaddr.value.trim() || undefined,
    appId: optionalSnowflakeIdParam(appIdFilter.value),
    companyId:
      isSuperAdmin.value
        ? optionalSnowflakeIdParam(companyIdFilter.value)
        : undefined,
  }
}

const { items, total, page, loading, error, load, pageSize } = usePagedList<SysUserOnline>(
  (p, s) => listOnlineUsers(p, s, buildSearch()),
)

const activeFilters = computed(() => {
  const filters: string[] = []
  if (userName.value.trim()) filters.push(`用户：${userName.value.trim()}`)
  if (ipaddr.value.trim()) filters.push(`IP：${ipaddr.value.trim()}`)
  if (appIdFilter.value) {
    filters.push(`应用：${appNameMap.value.get(toSnowflakeIdString(appIdFilter.value)) ?? appIdFilter.value}`)
  }
  if (companyIdFilter.value) filters.push('已筛组织')
  return filters
})

const pageStats = computed(() => {
  const browserCount = new Set(items.value.map((row) => row.terminalType).filter(Boolean)).size
  const current = items.value.some((row) => isCurrentSession(row))
  return { browserCount, current }
})

function appLabel(row: SysUserOnline) {
  if (row.appName) return row.appName
  if (row.appId == null) return '-'
  return appNameMap.value.get(toSnowflakeIdString(row.appId)) ?? String(row.appId)
}

function search() {
  load(1)
}

function resetFilters() {
  userName.value = ''
  ipaddr.value = ''
  appIdFilter.value = ''
  companyIdFilter.value = ''
  load(1)
}

function parseTime(t?: string) {
  if (!t) return '-'
  const date = new Date(t)
  if (Number.isNaN(date.getTime())) return t
  return date.getTime()
}

function formatTime(t?: string) {
  const time = parseTime(t)
  if (typeof time !== 'number') return time
  return new Date(time).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false })
}

function effectiveExpiredAt(row: SysUserOnline) {
  const time = parseTime(row.reauthRequiredAt ?? row.expiredTime)
  return typeof time === 'number' ? time : undefined
}

function formatEffectiveExpiredTime(row: SysUserOnline) {
  const time = effectiveExpiredAt(row)
  if (time == null) return '-'
  return formatTime(new Date(time).toISOString())
}

function terminalLabel(row: SysUserOnline) {
  return ({ web: 'Web', miniapp: '小程序', app: 'APP', probe: '飞鸽探针' } as Record<string, string>)[row.terminalType ?? ''] ?? '未记录'
}

function isExpired(row: SysUserOnline) {
  const time = effectiveExpiredAt(row)
  return time != null && time < Date.now()
}

function isCurrentSession(row: SysUserOnline) {
  return row.currentSession === true
}

function shortToken(tokenId?: string) {
  if (!tokenId) return '-'
  if (tokenId.length <= 18) return tokenId
  return `${tokenId.slice(0, 10)}...${tokenId.slice(-6)}`
}

async function runAction(fn: () => Promise<unknown>) {
  actionError.value = ''
  actionLoading.value = true
  try {
    await fn()
    await load(page.value)
  } catch (e) {
    actionError.value = e instanceof Error ? e.message : '操作失败'
  } finally {
    actionLoading.value = false
  }
}

async function handleKickout(row: SysUserOnline) {
  if (!row.tokenId || isCurrentSession(row)) return
  const confirmed = await feedback.confirm({
    title: '踢出在线用户',
    message: `将立即踢出 ${row.userName ?? row.tokenId}，该会话需要重新登录。`,
    variant: 'destructive',
  })
  if (!confirmed) return
  await runAction(() => kickoutUser(row.tokenId!))
}

async function handleLogout(row: SysUserOnline) {
  if (!row.tokenId || isCurrentSession(row)) return
  const confirmed = await feedback.confirm({
    title: '注销令牌',
    message: `将注销 ${row.userName ?? row.tokenId} 的令牌，适合处理异常或泄露会话。`,
    variant: 'destructive',
  })
  if (!confirmed) return
  await runAction(() => logoutUser(row.tokenId!))
}

async function handleExpire(row: SysUserOnline) {
  if (!row.tokenId) return
  const raw = await feedback.prompt({
    title: '调整访问凭证有效期',
    message: `让 ${row.userName ?? row.tokenId} 的访问凭证在多少分钟后过期？客户端仍可自动续期；需要重新登录请使用踢下线。`,
    defaultValue: '30',
    placeholder: '分钟',
  })
  if (raw == null) return
  const minutes = Number.parseInt(raw, 10)
  if (!Number.isFinite(minutes) || minutes <= 0) {
    feedback.toast.error('过期时间必须为正整数（分钟）。', '输入无效')
    return
  }
  await runAction(() => expireToken(row.tokenId!, minutes))
}

async function handleExpireImmediately(row: SysUserOnline) {
  if (!row.tokenId || isCurrentSession(row)) return
  const confirmed = await feedback.confirm({
    title: '立即过期会话',
    message: `将立即让 ${row.userName ?? row.tokenId} 的会话失效。`,
    variant: 'destructive',
  })
  if (!confirmed) return
  await runAction(() => expireTokenImmediately(row.tokenId!))
}
</script>

<template>
  <div class="space-y-4">
    <PageHeader
      title="在线用户"
      description="截止时间取闲置、续期和最长授权期限中的最早时间；自动刷新不计为用户操作。时间均为北京时间。"
    >
      <template #actions>
        <OrgTreeSelect
          v-if="isSuperAdmin"
          v-model="companyIdFilter"
          placeholder="全部组织"
          class="w-44"
          @update:model-value="search"
        />
        <Select v-model="appIdFilter" class="w-40" @change="search">
          <option value="">全部应用</option>
          <option v-for="app in appOptions" :key="app.appId" :value="app.appId">
            {{ app.appName || app.appCode || app.appId }}
          </option>
        </Select>
        <Input v-model="userName" placeholder="用户名" class="w-36" @keyup.enter="search" />
        <Input v-model="ipaddr" placeholder="IP 地址" class="w-36" @keyup.enter="search" />
        <Button variant="outline" @click="search">
          <Search class="h-4 w-4" />
          查询
        </Button>
        <Button variant="ghost" :disabled="loading || actionLoading" @click="resetFilters">
          <RotateCcw class="h-4 w-4" />
          重置
        </Button>
        <Button variant="outline" :disabled="loading || actionLoading" @click="load(page)">
          <RefreshCw class="h-4 w-4" />
          刷新
        </Button>
      </template>
    </PageHeader>

    <div v-if="policy" class="flex flex-wrap gap-x-5 gap-y-2 rounded-md border px-3 py-2 text-xs text-muted-foreground">
      <span>Web 普通用户闲置：{{ duration(policy['web-idle-seconds']) }}</span>
      <span>超级管理员闲置：{{ duration(policy['web-admin-idle-seconds']) }}</span>
      <span>Web 最长授权：{{ duration(policy['web-absolute-seconds']) }}</span>
      <span>移动端未续期：{{ duration(policy['mobile-refresh-seconds']) }}</span>
      <span>移动端最长授权：{{ duration(policy['mobile-absolute-seconds']) }}</span>
      <span>敏感操作验证有效期：{{ duration(policy['recent-auth-seconds']) }}</span>
    </div>

    <div class="flex flex-wrap items-center gap-2 rounded-md border bg-muted/20 px-3 py-2 text-sm">
      <span>共 {{ total }} 个有效登录会话</span>
      <Badge variant="secondary">当前页 {{ items.length }} 条</Badge>
      <Badge v-if="pageStats.current" variant="outline">包含我的会话</Badge>
      <Badge v-if="pageStats.browserCount" variant="outline">{{ pageStats.browserCount }} 种终端</Badge>
      <span v-if="activeFilters.length" class="text-muted-foreground">
        筛选：{{ activeFilters.join(' / ') }}
      </span>
      <span v-else class="text-muted-foreground">未设置筛选条件</span>
    </div>

    <p v-if="actionError" class="text-sm text-destructive">{{ actionError }}</p>

    <DataTableShell :loading="loading" :error="error" :empty="!items.length" empty-text="没有匹配的在线会话">
      <div class="overflow-x-auto">
        <Table>
          <thead>
            <tr class="border-b bg-muted/50">
              <th class="h-10 px-4 text-left font-medium">用户</th>
              <th class="h-10 px-4 text-left font-medium">来源</th>
              <th class="h-10 px-4 text-left font-medium">登录终端</th>
              <th class="h-10 px-4 text-left font-medium">首次登录 / 最近续期</th>
              <th class="h-10 px-4 text-left font-medium">免登录截止时间</th>
              <th class="h-10 px-4 text-left font-medium">Token</th>
              <th class="h-10 px-4 text-right font-medium">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="row in items"
              :key="row.tokenId"
              class="border-b align-top"
              :class="isCurrentSession(row) ? 'bg-primary/5' : ''"
            >
              <td class="p-4">
                <div class="font-medium">{{ row.userName ?? '-' }}</div>
                <div class="mt-1 flex flex-wrap gap-1">
                  <Badge v-if="isCurrentSession(row)" variant="default">我的会话</Badge>
                  <Badge v-if="isExpired(row)" variant="destructive">已过期</Badge>
                  <Badge v-else variant="secondary">{{ row.sessionStatus === 'refreshable' ? '待自动续期' : '凭证有效' }}</Badge>
                </div>
                <div class="mt-1 text-xs text-muted-foreground">
                  {{ row.companyName ?? '-' }} / {{ row.deptName ?? '-' }}
                </div>
              </td>
              <td class="p-4">
                <div class="font-mono text-sm">{{ row.ipaddr ?? '-' }}</div>
                <div class="text-xs text-muted-foreground">{{ row.loginLocation ?? '-' }}</div>
                <div class="mt-1 text-xs text-muted-foreground">应用：{{ appLabel(row) }}</div>
              </td>
              <td class="p-4 text-sm">
                <Badge variant="outline">{{ terminalLabel(row) }}</Badge>
                <div v-if="row.browser || row.os" class="mt-1 text-xs text-muted-foreground">{{ row.browser }} {{ row.os }}</div>
              </td>
              <td class="p-4 text-sm text-muted-foreground">
                <div>{{ formatTime(row.loginTime) }}</div>
                <div class="mt-1 text-xs">最近续期：{{ formatTime(row.lastRefreshTime ?? undefined) }}</div>
              </td>
              <td class="p-4 text-sm text-muted-foreground">
                <div class="text-foreground">{{ row.reauthRequiredAt ? formatEffectiveExpiredTime(row) : '下次续期后显示' }}</div>
                <div v-if="row.idleExpiresAt" class="mt-1 text-xs">闲置截止：{{ formatTime(row.idleExpiresAt) }}</div>
                <div v-else class="mt-1 text-xs">自动续期可顺延，最长授权截止不顺延</div>
                <div v-if="row.absoluteExpiresAt" class="mt-1 text-xs">最长授权截止：{{ formatTime(row.absoluteExpiresAt) }}</div>
                <div class="mt-1 text-xs">访问凭证到期：{{ formatTime(row.accessTokenExpiresAt ?? row.expiredTime) }}</div>
              </td>
              <td class="p-4 font-mono text-xs text-muted-foreground" :title="row.tokenId">
                {{ shortToken(row.tokenId) }}
              </td>
              <td class="p-4 text-right">
                <div class="flex flex-wrap justify-end gap-1">
                  <Button
                    v-if="hasAction('monitor:online:forceLogout')"
                    variant="outline"
                    size="sm"
                    :disabled="actionLoading || isCurrentSession(row)"
                    title="让该会话重新登录"
                    @click="handleKickout(row)"
                  >
                    踢下线
                  </Button>
                  <Button
                    v-if="hasAction('monitor:online:logout')"
                    variant="destructive"
                    size="sm"
                    :disabled="actionLoading || isCurrentSession(row)"
                    title="注销令牌，适合处理疑似泄露会话"
                    @click="handleLogout(row)"
                  >
                    注销
                  </Button>
                  <Button
                    variant="outline"
                    size="sm"
                    :disabled="actionLoading || row.sessionStatus === 'refreshable'"
                    title="仅调整访问凭证有效期，客户端仍可自动续期"
                    @click="handleExpire(row)"
                  >
                    调整凭证有效期
                  </Button>
                  <Button
                    variant="outline"
                    size="sm"
                    :disabled="actionLoading || isCurrentSession(row)"
                    title="立即让该会话失效"
                    @click="handleExpireImmediately(row)"
                  >
                    立即过期
                  </Button>
                </div>
              </td>
            </tr>
          </tbody>
        </Table>
      </div>
      <PaginationBar :page="page" :total="total" :page-size="pageSize" @change="load" />
    </DataTableShell>
  </div>
</template>
