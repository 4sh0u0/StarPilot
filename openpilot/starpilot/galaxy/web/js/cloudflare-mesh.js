import { GxState } from './state.js'
import { GxNotice } from './notice.js'
import { requestJson } from './startup.js'

const ACTION_LABELS = { register: 'Connecting', enable: 'Starting', disable: 'Stopping', update: 'Updating', uninstall: 'Removing' }

export const CloudflareMesh = {
  name: 'CloudflareMesh',
  components: { GxState, GxNotice },
  props: { step: { type: Number, default: 3 }, mode: { type: String, required: true }, unauthorized: { type: Function, required: true } },
  data: () => ({ loading: true, status: null, token: '', busy: false, error: '', detailsOpen: false, generation: 0 }),
  computed: {
    job() { return this.status?.job || null },
    working() { return this.job?.state === 'running' },
    workingLabel() { return ACTION_LABELS[this.job?.action] || 'Working' },
    registered() { return !!this.status?.registered },
    enabled() { return !!this.status?.enabled },
    connected() { return !!this.status?.running && /connected/i.test(this.status?.connection || '') && !/disconnected/i.test(this.status?.connection || '') },
    pill() {
      if (this.working) return { text: this.workingLabel, cls: 'gx-starport-pill--soon' }
      if (this.connected) return { text: 'Connected', cls: 'gx-starport-pill--ready' }
      if (this.registered && !this.enabled) return { text: 'Paused', cls: 'gx-starport-pill--soon' }
      if (this.registered) return { text: 'Not connected', cls: 'gx-starport-pill--soon' }
      return { text: 'Not set up', cls: 'gx-starport-pill--soon' }
    },
  },
  mounted() { this.load() },
  watch: { mode() { this.generation++; this.status = null; this.load() } },
  beforeUnmount() { this.generation++; clearTimeout(this.pollTimer) },
  methods: {
    async request(path, body) {
      const generation = this.generation
      try {
        const result = await requestJson(path, { timeout: 15000, request: body === undefined ? {} : {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
        } })
        if (generation !== this.generation) throw new DOMException('Access page changed', 'AbortError')
        return result
      } catch (error) {
        if (generation !== this.generation) throw new DOMException('Access page changed', 'AbortError')
        if (error.status === 401) this.unauthorized()
        throw error
      }
    },
    schedule() {
      clearTimeout(this.pollTimer)
      if (this.working) this.pollTimer = setTimeout(() => this.load(), 3000)
    },
    async load() {
      if (this.mode !== 'local') { this.loading = false; return }
      const generation = this.generation
      try {
        this.status = await this.request('./api/galaxy/cloudflare-mesh')
        if (this.job?.state === 'failed') this.detailsOpen = true
      } catch (error) { if (error.name !== 'AbortError') this.error = error.message }
      finally { if (generation === this.generation) { this.loading = false; this.schedule() } }
    },
    async run(action) {
      if (this.mode !== 'local' || this.busy || this.working) return
      if (action === 'uninstall' && !window.confirm('Remove Cloudflare Mesh? This deletes the node registration and the downloaded client from this comma.')) return
      this.busy = true
      this.error = ''
      try {
        const body = action === 'register' ? { action, token: this.token.trim() } : { action }
        this.status = await this.request('./api/galaxy/cloudflare-mesh', body)
        if (action === 'register') this.token = ''
        this.schedule()
      } catch (error) { if (error.name !== 'AbortError') this.error = error.message }
      finally { this.busy = false }
    },
  },
  template: `<li class="gx-card gx-step" :class="{'gx-step--done': connected}" :inert="busy" :aria-busy="busy || working || undefined">
    <div class="gx-step__head">
      <span class="gx-step__num" aria-hidden="true"><i v-if="connected" class="bi bi-check-lg"></i><template v-else>{{ step }}</template></span>
      <div class="gx-remote-head__copy">
        <div class="gx-remote-head__title">
          <h3>Cloudflare Mesh</h3>
          <span v-if="mode === 'local' && !loading && status" class="gx-starport-pill" :class="pill.cls">{{ pill.text }}</span>
        </div>
        <p>Join this comma to your Cloudflare Mesh so your own devices can reach it by its private Mesh IP.</p>
      </div>
    </div>
    <div class="gx-step__body">
      <GxState v-if="mode !== 'local'">Connect to your comma to set up Cloudflare Mesh.</GxState>
      <GxState v-else-if="loading" loading>Checking Cloudflare Mesh…</GxState>
      <template v-else-if="status">
        <GxNotice v-if="!status.available" tone="warn">Cloudflare Mesh is not available in this build.</GxNotice>
        <template v-else-if="registered">
          <div class="gx-remote-list">
            <div class="gx-row gx-row--borderless gx-remote-row">
              <div class="gx-row__info">
                <span class="gx-row__label">Mesh IP</span>
                <span class="gx-row__desc">{{ status.meshIp || (enabled ? 'Not assigned yet' : 'Paused') }}<template v-if="status.connection"> · {{ status.connection }}</template></span>
              </div>
            </div>
            <div class="gx-row gx-remote-row">
              <div class="gx-row__info">
                <span class="gx-row__label">Client</span>
                <span class="gx-row__desc">{{ status.installedVersion ? 'cloudflare-mesh ' + status.installedVersion : 'Not downloaded' }}</span>
              </div>
              <button type="button" class="gx-btn gx-btn--tonal" :disabled="working" @click="run('update')">Update</button>
            </div>
            <div class="gx-row gx-remote-row">
              <div class="gx-row__info">
                <span class="gx-row__label">Mesh node</span>
                <span class="gx-row__desc">{{ enabled ? 'Starts automatically when the comma boots.' : 'Paused. The registration is kept, so you can turn it back on without a token.' }}</span>
              </div>
              <div class="gx-actions">
                <button v-if="enabled" type="button" class="gx-btn gx-btn--tonal" :disabled="working" @click="run('disable')">Turn off</button>
                <button v-else type="button" class="gx-btn gx-btn--tonal" :disabled="working" @click="run('enable')">Turn on</button>
                <button type="button" class="gx-btn gx-btn--danger" :disabled="working" @click="run('uninstall')">Remove</button>
              </div>
            </div>
          </div>
        </template>
        <template v-else>
          <p>In the Cloudflare dashboard, open Networking › Mesh › Add node, choose Linux, and copy the node token. Keep the node's Split Tunnels in Include mode with only the Mesh range so other traffic stays off the tunnel.</p>
          <div class="gx-actions">
            <input class="gx-field gx-filter-field" type="password" v-model="token" autocomplete="off" spellcheck="false" placeholder="Mesh node token" aria-label="Mesh node token" @keydown.enter="token.trim() && run('register')" />
            <button type="button" class="gx-btn" :disabled="!token.trim() || working" @click="run('register')">{{ working ? 'Connecting…' : 'Connect' }}</button>
          </div>
          <p class="gx-note">The first connection downloads the Cloudflare client and can take a while. The token is only sent to this comma.</p>
        </template>
        <GxState v-if="working" loading>{{ workingLabel }}…</GxState>
        <GxNotice v-if="job && job.state === 'failed' && !working" tone="danger">The last Cloudflare Mesh task failed.</GxNotice>
        <details v-if="job && job.log && job.log.length" :open="detailsOpen" @toggle="detailsOpen = $event.target.open">
          <summary>Last task output</summary>
          <pre class="gx-note">{{ job.log.join('\\n') }}</pre>
        </details>
        <GxNotice tone="danger" v-if="error">{{ error }}</GxNotice>
      </template>
      <GxNotice tone="danger" v-else-if="error">{{ error }}</GxNotice>
    </div>
  </li>`,
}
