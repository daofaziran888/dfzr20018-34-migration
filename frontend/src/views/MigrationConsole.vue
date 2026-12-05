<template>
  <section class="page migration-console" data-testid="migration-console">
    <header class="page-head">
      <div>
        <h2>仓批编号迁移过渡</h2>
        <p class="page-desc">
          旧约定按「登记编号」文本关联采购仓批；东库与西库曾共用 <code>JK-12</code>。
          本控制台完成旧文本→实际仓批的解析、过渡凭据签发与消费、同号消歧、登记号更正与全程审计回查。
          重复旧号没有依据时只保留消歧请求，绝不默认第一条；西库不得借用东库凭据。
        </p>
      </div>
      <div class="page-actions">
        <button class="btn" data-testid="migration-refresh" type="button" :disabled="loading" @click="refreshAll">
          {{ loading ? '加载中…' : '刷新台账' }}
        </button>
      </div>
    </header>

    <p v-if="errorMessage" class="error-text migrate-banner" role="alert" data-testid="migration-error">
      {{ errorMessage }}
    </p>
    <p v-if="notice" class="ok-text migrate-banner" role="status" data-testid="migration-notice">
      {{ notice }}
    </p>

    <div class="stat-row">
      <article class="stat-card"><span class="stat-label">引用模式</span>
        <strong class="stat-value mode-value">{{ modeLabel }}</strong></article>
      <article class="stat-card"><span class="stat-label">仓批实体</span>
        <strong class="stat-value">{{ counts.warehouse_batches ?? '—' }}</strong></article>
      <article class="stat-card"><span class="stat-label">同号文本</span>
        <strong class="stat-value">{{ counts.duplicate_texts ?? '—' }}</strong></article>
      <article class="stat-card"><span class="stat-label">过渡凭据</span>
        <strong class="stat-value">{{ counts.credentials ?? '—' }}</strong></article>
      <article class="stat-card"><span class="stat-label">待消歧请求</span>
        <strong class="stat-value" :class="{ warn: counts.requests_open }">{{ counts.requests_open ?? '—' }}</strong></article>
      <article class="stat-card"><span class="stat-label">审计事件</span>
        <strong class="stat-value">{{ counts.events ?? '—' }}</strong></article>
    </div>

    <!-- 模式切换 -->
    <div class="panel">
      <div class="panel-head">
        <h3>新旧环境仓批引用切换</h3>
        <div class="mode-switch" role="group" aria-label="引用模式">
          <button v-for="m in modes" :key="m.value" type="button" class="btn"
                  :class="{ primary: mode === m.value }"
                  :data-testid="`migration-mode-${m.value}`"
                  @click="applyMode(m.value)">{{ m.label }}</button>
        </div>
      </div>
      <p class="panel-hint">
        <b>legacy 旧环境</b>：只认登记文本；<b>dual 双轨（切换期默认）</b>：旧文本与稳定实体号都接受；
        <b>new 新环境</b>：只认仓批实体号（如 BATCH-EAST-JK12）或仓储记录 id。
      </p>
    </div>

    <div class="mig-grid">
      <!-- 编号解析 -->
      <div class="panel" data-testid="resolve-panel">
        <div class="panel-head"><h3>① 旧登记文本解析 / 消歧</h3></div>
        <form class="mig-form" @submit.prevent="doResolve">
          <label class="mig-field">
            <span>仓批引用（旧号或实体号）</span>
            <input v-model="resolveForm.reference" data-testid="migration-resolve-input" placeholder="JK-12 或 BATCH-EAST-JK12" />
          </label>
          <label class="mig-field narrow">
            <span>库别依据（可选）</span>
            <select v-model="resolveForm.warehouse" data-testid="migration-resolve-warehouse">
              <option value="">无（自动判定）</option>
              <option value="东库">东库</option>
              <option value="西库">西库</option>
            </select>
          </label>
          <label class="mig-field narrow">
            <span>订单/草稿 id（可选）</span>
            <input v-model="resolveForm.orderId" data-testid="migration-resolve-order" placeholder="如 5" />
          </label>
          <button class="btn primary" type="submit" data-testid="migration-resolve-btn" :disabled="resolving">
            {{ resolving ? '解析中…' : '解析并登记' }}
          </button>
        </form>

        <div v-if="resolveResult" class="resolve-result" data-testid="resolve-result">
          <template v-if="resolveResult.status === 'resolved'">
            <div class="result-ok">
              ✅ 已按依据「{{ resolveResult.basis }}」核定到：
              <b>{{ resolveResult.chosen?.所属仓库 }} · {{ resolveResult.chosen?.batch_ref }}</b>
              （当前登记号 {{ resolveResult.chosen?.登记编号 }}，数量 {{ resolveResult.chosen?.入库数量 }}）
            </div>
          </template>
          <template v-else>
            <div class="result-warn">
              ⚠️ 旧号「{{ resolveResult.reference }}」命中 {{ resolveResult.candidate_count ?? resolveResult.candidates?.length }}
              个同号仓批且无充分依据，已生成消歧请求
              <b data-testid="resolve-request-id">{{ resolveResult.request?.request_id }}</b>；
              系统未默认第一条。请在下方候选中人工核定。
            </div>
            <table class="data-table cand-table">
              <thead><tr><th>选择</th><th>库别</th><th>仓批实体号</th><th>登记编号(快照)</th><th>数量</th><th>凭据</th></tr></thead>
              <tbody>
                <tr v-for="c in resolveResult.candidates" :key="c.warehouse_id">
                  <td>
                    <button class="link" type="button" data-testid="resolve-pick-noissue"
                            @click="chooseCandidate(resolveResult.request, c, false)">核定</button>
                    <button class="link" type="button" data-testid="resolve-pick-issue"
                            @click="chooseCandidate(resolveResult.request, c, true)">核定并继续下达</button>
                  </td>
                  <td>{{ c.所属仓库 }}</td>
                  <td>{{ c.batch_ref }}</td>
                  <td>{{ c.登记编号 }}</td>
                  <td>{{ c.入库数量 }}</td>
                  <td>{{ c.credential_id || '—' }}</td>
                </tr>
              </tbody>
            </table>
            <label v-if="resolveResult.request?.order_id" class="mig-field qty-line">
              <span>继续下达数量（kg）</span>
              <input v-model="resumeQty" data-testid="migration-resume-qty" placeholder="默认取订单数量" />
            </label>
          </template>
        </div>
      </div>

      <!-- 更正登记号 -->
      <div class="panel" data-testid="correct-panel">
        <div class="panel-head"><h3>② 仓储更正登记号</h3></div>
        <p class="panel-hint">更正只改仓储记录的登记文本并留变更史；已核定订单指向、原文本/货物快照与未消歧请求候选快照均保留。</p>
        <form class="mig-form" @submit.prevent="doCorrect">
          <label class="mig-field">
            <span>仓批记录</span>
            <select v-model="correctForm.warehouseId" data-testid="migration-correct-select">
              <option value="">选择仓批…</option>
              <option v-for="b in batches" :key="b.warehouse_id" :value="b.warehouse_id">
                #{{ b.warehouse_id }} {{ b.所属仓库 }}｜{{ b.batch_ref }}｜当前号 {{ b.登记编号 }}
                <template v-if="b.duplicate">（同号×{{ b.duplicate_count }}）</template>
              </option>
            </select>
          </label>
          <label class="mig-field narrow">
            <span>更正后登记号</span>
            <input v-model="correctForm.newNo" data-testid="migration-correct-newno" placeholder="JK-12-E" />
          </label>
          <label class="mig-field">
            <span>更正原因</span>
            <input v-model="correctForm.reason" data-testid="migration-correct-reason" placeholder="如：与西库补录同号区分" />
          </label>
          <button class="btn primary" type="submit" data-testid="migration-correct-btn" :disabled="correcting">
            {{ correcting ? '更正中…' : '执行更正并留痕' }}
          </button>
        </form>
      </div>
    </div>

    <!-- 仓批清单 -->
    <div class="panel">
      <div class="panel-head"><h3>仓批实体台账（新旧引用对照）</h3></div>
      <div class="table-scroll">
        <table class="data-table" data-testid="batch-table">
          <thead>
            <tr><th>记录id</th><th>合作库</th><th>稳定仓批实体号（新引用）</th><th>当前登记编号（旧文本）</th>
              <th>批次编号</th><th>入库数量</th><th>状态</th><th>同号</th><th>过渡凭据</th></tr>
          </thead>
          <tbody>
            <tr v-for="b in batches" :key="b.warehouse_id" :data-testid="`batch-row-${b.warehouse_id}`">
              <td>{{ b.warehouse_id }}</td>
              <td>{{ b.所属仓库 || '—' }}</td>
              <td><code>{{ b.batch_ref }}</code></td>
              <td>{{ b.登记编号 }}</td>
              <td>{{ b.批次编号 }}</td>
              <td>{{ b.入库数量 }}</td>
              <td>{{ b.status }}</td>
              <td>
                <span v-if="b.duplicate" class="tag warn-tag">同号×{{ b.duplicate_count }}</span>
                <span v-else class="tag ok-tag">唯一</span>
              </td>
              <td>{{ b.credential_id || '—' }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <div class="mig-grid">
      <!-- 过渡凭据 -->
      <div class="panel" data-testid="credential-panel">
        <div class="panel-head"><h3>③ 仓批编号过渡凭据</h3></div>
        <div class="table-scroll">
          <table class="data-table" data-testid="credential-table">
            <thead><tr><th>凭据编号</th><th>旧文本</th><th>作用域实体</th><th>承诺/已消费</th><th>状态</th><th>消费</th></tr></thead>
            <tbody>
              <tr v-for="c in credentials" :key="c.credential_id" :data-testid="`cred-row-${c.credential_id}`">
                <td><code>{{ c.credential_id }}</code></td>
                <td>{{ c.old_text }}</td>
                <td>{{ c.所属仓库 }} · {{ c.batch_ref }}</td>
                <td>{{ c.committed_quantity ?? 0 }} / {{ c.consumed_quantity ?? 0 }}</td>
                <td><span class="tag" :class="c.status === '有效' ? 'ok-tag' : 'warn-tag'">{{ c.status }}</span></td>
                <td>
                  <div class="consume-line">
                    <input v-model="consumeQty[c.credential_id]" :data-testid="`consume-qty-${c.credential_id}`" placeholder="数量" class="mini-input" />
                    <input v-model="consumeKey[c.credential_id]" :data-testid="`consume-key-${c.credential_id}`" placeholder="幂等键(可选)" class="mini-input" />
                    <button class="link" type="button" :data-testid="`consume-btn-${c.credential_id}`" @click="doConsume(c)">消费</button>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <form class="mig-form cred-create" @submit.prevent="doCreateCredential">
          <label class="mig-field narrow">
            <span>绑定仓批</span>
            <select v-model="credForm.warehouseId" data-testid="cred-create-select">
              <option value="">选择仓批…</option>
              <option v-for="b in batches" :key="b.warehouse_id" :value="b.warehouse_id">
                #{{ b.warehouse_id }} {{ b.所属仓库 }}｜{{ b.batch_ref }}
              </option>
            </select>
          </label>
          <label class="mig-field narrow"><span>旧登记文本</span>
            <input v-model="credForm.oldText" data-testid="cred-create-oldtext" placeholder="JK-12" /></label>
          <label class="mig-field narrow"><span>承接承诺量</span>
            <input v-model="credForm.committed" data-testid="cred-create-qty" placeholder="120" /></label>
          <button class="btn primary" type="submit" data-testid="cred-create-btn">签发凭据</button>
        </form>
      </div>

      <!-- 消歧请求 -->
      <div class="panel" data-testid="request-panel">
        <div class="panel-head"><h3>④ 未消歧请求（候选快照冻结保留）</h3></div>
        <div class="table-scroll">
          <table class="data-table" data-testid="request-table">
            <thead><tr><th>请求</th><th>旧号</th><th>状态</th><th>冻结候选 / 核定</th><th>操作</th></tr></thead>
            <tbody>
              <tr v-for="r in requests" :key="r.request_id" :data-testid="`request-row-${r.request_id}`">
                <td><code>{{ r.request_id }}</code><br /><span class="muted">{{ r.order_id ? `订单#${r.order_id}` : '—' }}</span></td>
                <td>{{ r.old_text }}</td>
                <td><span class="tag" :class="r.status === '待消歧' ? 'warn-tag' : 'ok-tag'">{{ r.status }}</span></td>
                <td class="cand-cell">
                  <div v-for="c in r.candidates" :key="c.warehouse_id" class="cand-line">
                    {{ c.所属仓库 }}·{{ c.batch_ref }}（快照号 {{ c.登记编号 }}）
                    <span v-if="c.credential_id" class="muted">凭据 {{ c.credential_id }}</span>
                  </div>
                  <div v-if="r.chosen" class="chosen-line">核定 → {{ r.chosen.所属仓库 }}·{{ r.chosen.batch_ref }}</div>
                </td>
                <td class="row-actions">
                  <template v-if="r.status === '待消歧'">
                    <button v-for="c in r.candidates" :key="c.warehouse_id" class="link" type="button"
                            :data-testid="`request-pick-${r.request_id}-${c.warehouse_id}`"
                            @click="chooseCandidate(r, c, false)">核定{{ c.所属仓库 }}</button>
                    <button class="link" type="button" :data-testid="`request-resume-${r.request_id}`"
                            @click="chooseCandidate(r, r.candidates[0], true)">从原草稿继续(首候选)</button>
                    <button class="link" type="button" :data-testid="`request-cancel-${r.request_id}`"
                            @click="cancelReq(r)">忽略</button>
                  </template>
                  <span v-else class="muted">已留存</span>
                </td>
              </tr>
              <tr v-if="!requests.length"><td colspan="5" class="empty-state">暂无消歧请求</td></tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- 订单参考档案 -->
    <div class="panel" data-testid="reference-panel">
      <div class="panel-head">
        <h3>⑤ 采购单历史参考档案（原登记文本 + 当时货物 + 核定指向）</h3>
        <form class="ref-form" @submit.prevent="loadOrderRef">
          <input v-model="refOrderId" class="mini-input" data-testid="reference-order-input" placeholder="采购单 id，如 4" />
          <button class="btn" type="submit" data-testid="reference-load-btn">回查</button>
        </form>
      </div>
      <div v-if="orderRef" data-testid="reference-result">
        <div class="ref-grid">
          <div><span class="muted">订单：</span>{{ orderRef.order_no }}（#{{ orderRef.order_id }}）· {{ orderRef.status }}</div>
          <div><span class="muted">原登记文本：</span><code data-testid="reference-text">{{ orderRef.原登记文本 || orderRef.reference_text }}</code></div>
          <div><span class="muted">核定指向：</span>
            <b v-if="orderRef.approved_pointer">{{ orderRef.approved_pointer.warehouse }} · {{ orderRef.approved_pointer.batch_ref }}</b>
            <span v-else>尚未核定</span>
          </div>
          <div><span class="muted">过渡凭据：</span>{{ orderRef.credential?.credential_id || '—' }}</div>
        </div>
        <details v-if="orderRef.goods_snapshot" open>
          <summary>当时货物快照</summary>
          <pre class="json-pre" data-testid="reference-snapshot">{{ JSON.stringify(orderRef.goods_snapshot, null, 2) }}</pre>
        </details>
        <details>
          <summary>关联审计事件（{{ orderRef.events?.length ?? 0 }}）</summary>
          <ul class="event-list">
            <li v-for="e in orderRef.events" :key="e.event_id">
              <code>{{ e.event_id }}</code> [{{ e.type }}] {{ e.at }} — {{ e.message }}
            </li>
          </ul>
        </details>
      </div>
    </div>

    <!-- 审计台账 -->
    <div class="panel">
      <div class="panel-head"><h3>⑥ 迁移审计台账（每次使用核对具体实体）</h3></div>
      <div class="table-scroll">
        <table class="data-table" data-testid="event-table">
          <thead><tr><th>事件</th><th>时间</th><th>类型</th><th>渠道/操作人</th><th>旧文本</th><th>当次实体</th><th>说明</th></tr></thead>
          <tbody>
            <tr v-for="e in events" :key="e.event_id" :data-testid="`event-row-${e.event_id}`">
              <td><code>{{ e.event_id }}</code></td>
              <td class="nowrap">{{ e.at }}</td>
              <td><span class="tag">{{ e.type }}</span></td>
              <td>{{ e.channel || '—' }} / {{ e.actor || '—' }}</td>
              <td>{{ e.reference_text || '—' }}</td>
              <td><code>{{ e.entity?.batch_ref || e.batch_ref || '—' }}</code></td>
              <td class="event-msg">{{ e.message }}</td>
            </tr>
            <tr v-if="!events.length"><td colspan="7" class="empty-state">暂无审计事件</td></tr>
          </tbody>
        </table>
      </div>
    </div>

    <footer class="page-foot">
      <span>仓批编号迁移过渡 · 所有写操作在单事务内更新业务行与迁移台账</span>
      <span v-if="errorMessage" class="error-text">{{ errorMessage }}</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { migrationApi, type AnyRecord } from '@/api/migration'

const loading = ref(false)
const resolving = ref(false)
const correcting = ref(false)
const errorMessage = ref('')
const notice = ref('')

const overview = ref<AnyRecord | null>(null)
const batches = ref<AnyRecord[]>([])
const credentials = ref<AnyRecord[]>([])
const requests = ref<AnyRecord[]>([])
const events = ref<AnyRecord[]>([])
const mode = ref('dual')

const modes = [
  { value: 'legacy', label: '旧环境·文本' },
  { value: 'dual', label: '双轨切换' },
  { value: 'new', label: '新环境·实体' },
]
const modeLabel = computed(() => modes.find((m) => m.value === mode.value)?.label ?? mode.value)
const counts = computed<Record<string, number>>(() => overview.value?.counts ?? {})

const resolveForm = reactive({ reference: 'JK-12', warehouse: '', orderId: '5' })
const resolveResult = ref<AnyRecord | null>(null)
const resumeQty = ref('80')

const correctForm = reactive({ warehouseId: '' as string | number, newNo: 'JK-12-E', reason: '东库核对登记号，与西库近日补录同号货区分' })
const credForm = reactive({ warehouseId: '' as string | number, oldText: 'JK-12', committed: '120' })
const consumeQty = reactive<Record<string, string>>({})
const consumeKey = reactive<Record<string, string>>({})

const refOrderId = ref('4')
const orderRef = ref<AnyRecord | null>(null)

let noticeTimer: ReturnType<typeof setTimeout> | undefined
function flash(message: string) {
  notice.value = message
  errorMessage.value = ''
  if (noticeTimer) clearTimeout(noticeTimer)
  noticeTimer = setTimeout(() => { notice.value = '' }, 6000)
}
function fail(error: unknown) {
  errorMessage.value = error instanceof Error ? error.message : '操作失败'
  notice.value = ''
}

async function refreshAll() {
  loading.value = true
  errorMessage.value = ''
  try {
    const [ov, bs, cs, rs, es, md] = await Promise.all([
      migrationApi.overview(),
      migrationApi.batches(),
      migrationApi.credentials(),
      migrationApi.requests(),
      migrationApi.events(300),
      migrationApi.getMode(),
    ])
    overview.value = ov
    batches.value = bs.items ?? []
    credentials.value = cs.items ?? []
    requests.value = rs.items ?? []
    events.value = es.items ?? []
    mode.value = md.mode
  } catch (error) {
    fail(error)
  } finally {
    loading.value = false
  }
}

async function applyMode(value: string) {
  try {
    const result = await migrationApi.setMode(value)
    mode.value = result.mode ?? value
    flash(result.message || `模式已切换为 ${value}`)
    await refreshAll()
  } catch (error) {
    fail(error)
  }
}

async function doResolve() {
  resolving.value = true
  errorMessage.value = ''
  try {
    const payload: Record<string, unknown> = {
      reference: resolveForm.reference,
      actor: '迁移控制台',
    }
    if (resolveForm.warehouse) payload.warehouse = resolveForm.warehouse
    if (resolveForm.orderId) payload.order_id = Number(resolveForm.orderId)
    resolveResult.value = await migrationApi.resolve(payload)
    if (resolveResult.value.status === 'ambiguous') {
      flash(`已生成/复用消歧请求 ${resolveResult.value.request?.request_id}，请人工核定`)
    } else {
      flash(resolveResult.value.message || '解析完成')
    }
    await refreshAll()
  } catch (error) {
    fail(error)
  } finally {
    resolving.value = false
  }
}

async function chooseCandidate(req: AnyRecord | null, candidate: AnyRecord, continueIssue: boolean) {
  if (!req) {
    fail('解析结果中没有消歧请求，请先执行解析')
    return
  }
  try {
    const payload: Record<string, unknown> = {
      choice: {
        warehouse_id: candidate.warehouse_id,
        batch_ref: candidate.batch_ref,
        credential_id: candidate.credential_id || undefined,
      },
      actor: '仓储控制台',
      reason: '控制台人工核定库别与实际仓批',
      continue_issue: continueIssue,
    }
    if (continueIssue && resumeQty.value) payload.quantity = Number(resumeQty.value)
    const result = await migrationApi.resolveRequest(req.request_id, payload)
    flash(result.message || '消歧核定完成')
    resolveResult.value = null
    await refreshAll()
    if (continueIssue && refOrderId.value) await loadOrderRef()
  } catch (error) {
    fail(error)
  }
}

async function cancelReq(req: AnyRecord) {
  try {
    const result = await migrationApi.cancelRequest(req.request_id)
    flash(result.message || '请求已忽略并保留')
    await refreshAll()
  } catch (error) {
    fail(error)
  }
}

async function doCorrect() {
  if (!correctForm.warehouseId) {
    fail('请先选择要更正的仓批记录')
    return
  }
  correcting.value = true
  try {
    const result = await migrationApi.correctNumber(correctForm.warehouseId, {
      new_registration_no: correctForm.newNo,
      reason: correctForm.reason,
      actor: '仓储-马库管',
    })
    flash(result.message || '登记号已更正并留痕')
    await refreshAll()
  } catch (error) {
    fail(error)
  } finally {
    correcting.value = false
  }
}

async function doCreateCredential() {
  if (!credForm.warehouseId) {
    fail('请选择凭据绑定的仓批')
    return
  }
  try {
    const result = await migrationApi.createCredential({
      warehouse_id: Number(credForm.warehouseId),
      old_text: credForm.oldText,
      committed_quantity: credForm.committed || 0,
      actor: '仓储管理员',
      source: '迁移控制台签发',
    })
    flash(result.message || '凭据已签发')
    await refreshAll()
  } catch (error) {
    fail(error)
  }
}

async function doConsume(cred: AnyRecord) {
  try {
    const payload: Record<string, unknown> = {
      quantity: Number(consumeQty[cred.credential_id] ?? 0) || 0,
      actor: '采购下达',
      channel: 'migration_console',
    }
    if (consumeKey[cred.credential_id]) payload.idempotency_key = consumeKey[cred.credential_id]
    const result = await migrationApi.consumeCredential(cred.credential_id, payload)
    flash(result.message || '凭据已消费')
    await refreshAll()
  } catch (error) {
    fail(error)
  }
}

async function loadOrderRef() {
  if (!refOrderId.value) return
  try {
    orderRef.value = await migrationApi.orderReference(refOrderId.value)
  } catch (error) {
    fail(error)
  }
}

onMounted(() => {
  void refreshAll()
  void loadOrderRef()
})
</script>

<style scoped>
.migration-console code { font-family: 'IBM Plex Mono', ui-monospace, monospace; font-size: 12px; }
.migrate-banner { padding: 10px 14px; border-radius: 8px; margin: 10px 0; font-size: 13px; }
.ok-text { color: #166534; background: #e8f5ec; border: 1px solid #b7dfc2; }
.error-text { color: #b42318; }
.panel { background: #fff; border: 1px solid var(--border); border-radius: 10px; padding: 16px; margin-bottom: 16px; }
.panel-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; margin-bottom: 10px; }
.panel-head h3 { margin: 0; font-size: 16px; }
.panel-hint { color: var(--muted); font-size: 12.5px; line-height: 1.7; margin: 6px 0 0; }
.mig-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(420px, 1fr)); gap: 16px; align-items: start; }
.mig-form { display: flex; flex-wrap: wrap; gap: 10px; align-items: flex-end; }
.mig-field { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--muted); flex: 1 1 180px; }
.mig-field.narrow { flex: 0 0 150px; }
.mig-field input, .mig-field select, .ref-form input, .mini-input {
  border: 1px solid #9eafa4; border-radius: 6px; padding: 8px; font: inherit; font-size: 13px; background: #fff; min-width: 0;
}
.mig-field.qty-line { margin-top: 10px; max-width: 260px; }
.mode-switch { display: flex; gap: 6px; flex-wrap: wrap; }
.mode-value.warn, .stat-value.warn { color: #b45309; }
.resolve-result { margin-top: 14px; }
.result-ok { background: #e8f5ec; border: 1px solid #b7dfc2; color: #166534; border-radius: 8px; padding: 10px 12px; font-size: 13px; line-height: 1.7; }
.result-warn { background: #fef3e2; border: 1px solid #f0d3a8; color: #92400e; border-radius: 8px; padding: 10px 12px; font-size: 13px; line-height: 1.7; margin-bottom: 10px; }
.cand-table { margin-top: 8px; }
.tag { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 12px; background: #eef2f0; color: #344e40; white-space: nowrap; }
.ok-tag { background: #e8f5ec; color: #166534; }
.warn-tag { background: #fef3e2; color: #92400e; }
.muted { color: var(--muted); font-size: 12px; }
.consume-line { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; }
.mini-input { width: 84px; padding: 6px 8px; }
.cred-create { margin-top: 12px; border-top: 1px dashed var(--border); padding-top: 12px; }
.cand-cell { font-size: 12px; line-height: 1.7; }
.cand-line { white-space: normal; }
.chosen-line { color: #166534; font-weight: 600; margin-top: 4px; }
.ref-form { display: flex; gap: 8px; }
.ref-form .mini-input { width: 160px; }
.ref-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 8px; font-size: 13px; margin-bottom: 10px; }
.json-pre { background: #1e293b; color: #e2e8f0; border-radius: 8px; padding: 12px; font-size: 12px; overflow-x: auto; max-height: 320px; overflow-y: auto; }
.event-list { margin: 8px 0 0; padding-left: 18px; font-size: 12.5px; line-height: 1.9; }
.event-msg { min-width: 260px; }
.nowrap { white-space: nowrap; }
@media (max-width: 720px) {
  .mig-grid { grid-template-columns: 1fr; }
  .mig-field.narrow { flex-basis: 100%; }
}
</style>
