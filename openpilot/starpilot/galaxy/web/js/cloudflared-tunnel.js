import { GxState } from './state.js'
import { GxNotice } from './notice.js'
import { requestJson } from './startup.js'
import { localize } from './localization.js'

const ACTION_LABELS = { setup: 'Connecting', protocol: 'Switching protocol', enable: 'Starting', disable: 'Stopping', update: 'Updating', uninstall: 'Removing' }
export const PROTOCOL_OPTIONS = [
  { value: 'auto', label: 'Automatic (QUIC, falls back to HTTP/2)' },
  { value: 'http2', label: 'HTTP/2 (TCP, best when cellular blocks QUIC)' },
  { value: 'quic', label: 'QUIC only' },
]

export const CloudflaredTunnel = {
  name: 'CloudflaredTunnel',
  components: { GxState, GxNotice },
  props: { step: { type: Number, default: 4 }, mode: { type: String, required: true }, unauthorized: { type: Function, required: true } },
  data: () => ({ loading: true, status: null, token: '', protocol: 'auto', busy: false, error: '', detailsOpen: false, generation: 0 }),
  computed: {
    protocols: () => PROTOCOL_OPTIONS,
    job() { return this.status?.job || null },
    working() { return this.job?.state === 'running' },
    workingLabel() { return ACTION_LABELS[this.job?.action] || 'Working' },
    configured() { return !!this.status?.configured },
    enabled() { return !!this.status?.enabled },
    connections() { return this.status?.running ? (this.status?.connections ?? 0) : 0 },
    connected() { return this.connections > 0 },
    pill() {
      if (this.working) return { text: this.workingLabel, cls: 'gx-starport-pill--soon' }
      if (this.connected) return { text: 'Connected', cls: 'gx-starport-pill--ready' }
      if (this.configured && !this.enabled) return { text: 'Paused', cls: 'gx-starport-pill--soon' }
      if (this.configured) return { text: 'Not connected', cls: 'gx-starport-pill--soon' }
      return { text: 'Not set up', cls: 'gx-starport-pill--soon' }
    },
    connectionText() {
      if (this.connected) return 'Connected to Cloudflare'
      if (!this.enabled) return 'Paused'
      return this.status?.running ? 'Waiting for Cloudflare' : 'Not running'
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
        this.status = await this.request('./api/galaxy/cloudflared')
        if (!this.configured && this.status?.protocol) this.protocol = this.status.protocol
        if (this.job?.state === 'failed') this.detailsOpen = true
      } catch (error) { if (error.name !== 'AbortError') this.error = error.message }
      finally { if (generation === this.generation) { this.loading = false; this.schedule() } }
    },
    async run(action, extra = {}) {
      if (this.mode !== 'local' || this.busy || this.working) return
      if (action === 'uninstall' && !window.confirm(localize('Remove Cloudflare Tunnel? This deletes the tunnel token and the downloaded cloudflared from this comma.'))) return
      this.busy = true
      this.error = ''
      try {
        const body = action === 'setup' ? { action, token: this.token.trim(), protocol: this.protocol } : { action, ...extra }
        this.status = await this.request('./api/galaxy/cloudflared', body)
        if (action === 'setup') this.token = ''
        this.schedule()
      } catch (error) { if (error.name !== 'AbortError') this.error = error.message }
      finally { this.busy = false }
    },
    changeProtocol(event) {
      const protocol = event.target.value
      if (protocol !== this.status?.protocol) this.run('protocol', { protocol })
    },
  },
  template: `<li class="gx-card gx-step" :class="{'gx-step--done': connected}" :inert="busy" :aria-busy="busy || working || undefined">
    <div class="gx-step__head">
      <span class="gx-step__num" aria-hidden="true"><i v-if="connected" class="bi bi-check-lg"></i><template v-else>{{ step }}</template></span>
      <div class="gx-remote-head__copy">
        <div class="gx-remote-head__title">
          <h3>Cloudflare Tunnel</h3>
          <span v-if="mode === 'local' && !loading && status" class="gx-starport-pill" :class="pill.cls">{{ pill.text }}</span>
        </div>
        <p>Run a lightweight cloudflared connector so the hostnames you set up in Cloudflare reach this comma. No VPN interface or firewall changes.</p>
      </div>
    </div>
    <div class="gx-step__body">
      <GxState v-if="mode !== 'local'">Connect to your comma to set up Cloudflare Tunnel.</GxState>
      <GxState v-else-if="loading" loading>Checking Cloudflare Tunnel…</GxState>
      <template v-else-if="status">
        <GxNotice v-if="!status.available" tone="warn">Cloudflare Tunnel is not available in this build.</GxNotice>
        <template v-else-if="configured">
          <div class="gx-remote-list">
            <div class="gx-row gx-row--borderless gx-remote-row">
              <div class="gx-row__info">
                <span class="gx-row__label">Tunnel</span>
                <span class="gx-row__desc">{{ connectionText }}</span>
              </div>
            </div>
            <div class="gx-row gx-remote-row">
              <div class="gx-row__info">
                <span class="gx-row__label">Protocol</span>
                <span class="gx-row__desc">Use HTTP/2 if the tunnel will not connect on cellular.</span>
              </div>
              <select class="gx-field" aria-label="Tunnel protocol" :value="status.protocol" :disabled="working" @change="changeProtocol">
                <option v-for="option in protocols" :key="option.value" :value="option.value">{{ option.label }}</option>
              </select>
            </div>
            <div class="gx-row gx-remote-row">
              <div class="gx-row__info">
                <span class="gx-row__label">Client</span>
                <span v-if="status.installedVersion" class="gx-row__desc" translate="no">cloudflared {{ status.installedVersion }}</span>
                <span v-else class="gx-row__desc">Not downloaded</span>
              </div>
              <button type="button" class="gx-btn gx-btn--tonal" :disabled="working" @click="run('update')">Update</button>
            </div>
            <div class="gx-row gx-remote-row">
              <div class="gx-row__info">
                <span class="gx-row__label">Connector</span>
                <span class="gx-row__desc">{{ enabled ? 'Starts automatically when the comma boots.' : 'Paused. The token is kept, so you can turn it back on without pasting it again.' }}</span>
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
          <p>In the Cloudflare dashboard, open Networking › Tunnels › Create a tunnel, choose Cloudflared, and copy the token or the whole install command.</p>
          <p>Then add public hostnames for this tunnel and protect them with Cloudflare Access, for example:</p>
          <ul translate="no">
            <li><code>Galaxy → http://localhost:8085</code></li>
            <li><code>SSH → ssh://localhost:22</code></li>
          </ul>
          <div class="gx-actions">
            <input class="gx-field gx-filter-field" type="password" v-model="token" autocomplete="off" spellcheck="false" placeholder="Tunnel token" aria-label="Tunnel token" @keydown.enter="token.trim() && run('setup')" />
            <select class="gx-field" aria-label="Tunnel protocol" :value="protocol" @change="protocol = $event.target.value">
              <option v-for="option in protocols" :key="option.value" :value="option.value">{{ option.label }}</option>
            </select>
            <button type="button" class="gx-btn" :disabled="!token.trim() || working" @click="run('setup')">{{ working ? 'Connecting…' : 'Connect' }}</button>
          </div>
          <p class="gx-note">The first connection downloads cloudflared and can take a while. The token is only sent to this comma. Galaxy opened through the tunnel still asks for the Galaxy password.</p>
        </template>
        <GxState v-if="working" loading>{{ workingLabel }}…</GxState>
        <GxNotice v-if="job && job.state === 'failed' && !working" tone="danger">The last Cloudflare Tunnel task failed.</GxNotice>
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
