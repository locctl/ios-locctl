const API = 'http://127.0.0.1:8777'

// Connection-refused means backend isn't up yet, retry with backoff.
// Other HTTP errors (4xx/5xx) are real errors and propagate immediately.
async function fetchWithRetry(url: string, opts: RequestInit, maxAttempts = 15): Promise<Response> {
  let lastErr: unknown
  for (let i = 0; i < maxAttempts; i++) {
    try {
      return await fetch(url, opts)
    } catch (e) {
      lastErr = e
      const delay = Math.min(500 + i * 300, 2000)
      await new Promise((r) => setTimeout(r, delay))
    }
  }
  throw lastErr ?? new Error('fetch failed')
}

// Bilingual backend error code → user-facing message.
// Looks up the currently selected language from localStorage (set by i18n/index.ts).
const ERROR_I18N: Record<string, { zh: string; en: string }> = {
  python313_missing: { zh: '需要 Python 3.13+ 才能啟動 WiFi Tunnel', en: 'Python 3.13+ is required to start the Wi-Fi tunnel' },
  tunnel_script_missing: { zh: '找不到 wifi_tunnel.py 腳本', en: 'wifi_tunnel.py script not found' },
  tunnel_spawn_failed: { zh: '無法啟動 Tunnel 進程', en: 'Failed to spawn tunnel process' },
  tunnel_exited: { zh: 'Tunnel 進程異常結束', en: 'Tunnel process exited unexpectedly' },
  tunnel_timeout: { zh: 'Tunnel 啟動逾時,請確認 iPhone 解鎖且與電腦同網段', en: 'Tunnel startup timed out, ensure iPhone is unlocked and on the same subnet' },
  no_device: { zh: '尚未連接任何 iOS 裝置,請先透過 USB 連線', en: 'No iOS device connected, connect via USB first' },
  no_position: { zh: '尚未取得目前位置,請先跳點到一個座標', en: 'No current position, teleport to a coordinate first' },
  tunnel_lost: { zh: 'WiFi Tunnel 連線中斷,請重新建立', en: 'Wi-Fi tunnel dropped, please reconnect' },
  cooldown_active: { zh: '冷卻中,請等待後再跳點', en: 'Cooldown active, wait before teleporting' },
  repair_needs_usb: { zh: '重新配對需要 USB, 請先用線連接 iPhone', en: 'Re-pair needs USB, please connect the iPhone first' },
  usbmux_unavailable: { zh: '無法列出 USB 裝置,請確認驅動與 Apple Mobile Device Service 是否正常', en: 'Cannot list USB devices, check iTunes/Apple Mobile Device Service' },
  trust_failed: { zh: 'USB 信任失敗, 請在 iPhone 上點「信任」後再試', en: 'USB trust failed, tap Trust on the iPhone and retry' },
  remote_pair_failed: { zh: 'RemotePairing 記錄重建失敗', en: 'RemotePairing record rebuild failed' },
  device_lost: { zh: '裝置連線中斷(USB 拔除或 Tunnel 死亡),請重新插上 USB 後再操作', en: 'Device connection lost (USB unplugged or tunnel died), please reconnect USB and try again' },
  ios_unsupported: {
    zh: '裝置 iOS 版本過舊,ios-locctl 僅支援 iOS 17 以上。請升級 iOS 後再試。',
    en: 'This device runs an unsupported iOS version. ios-locctl requires iOS 17 or later. Please update and try again.',
  },
}

function currentLang(): 'zh' | 'en' {
  try {
    const v = localStorage.getItem('locwarp.lang')
    if (v === 'en' || v === 'zh') return v
  } catch { /* ignore */ }
  return (typeof navigator !== 'undefined' && navigator.language?.toLowerCase().startsWith('zh')) ? 'zh' : 'en'
}

function formatError(detail: unknown, fallback: string): string {
  if (typeof detail === 'string') return detail
  if (Array.isArray(detail)) {
    const first = detail[0]
    if (first && typeof first === 'object') {
      const d = first as { msg?: string; loc?: Array<string | number> }
      if (d.msg) {
        const where = Array.isArray(d.loc) ? d.loc.join('.') : ''
        return where ? `${where}: ${d.msg}` : d.msg
      }
    }
    return fallback
  }
  if (detail && typeof detail === 'object') {
    const d = detail as { code?: string; message?: string }
    if (d.code === 'remote_pair_failed' && d.message) return d.message
    if (d.code && ERROR_I18N[d.code]) return ERROR_I18N[d.code][currentLang()]
    if (d.message) return d.message
  }
  return fallback
}

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const opts: RequestInit = {
    method,
    headers: { 'Content-Type': 'application/json' },
  }
  if (body !== undefined) opts.body = JSON.stringify(body)
  // A lost POST response must not be replayed: connect, navigate and restore
  // all have device-side effects. Reads are safe to retry during startup.
  const retryable = ['GET', 'HEAD', 'OPTIONS'].includes(method.toUpperCase())
  const res = await fetchWithRetry(`${API}${path}`, opts, retryable ? 15 : 1)
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: res.statusText }))
    throw new Error(formatError(err.detail, res.statusText))
  }
  return res.json()
}

// Device
export const listDevices = () => request<any[]>('GET', '/api/device/list')
export const connectDevice = (udid: string, wifiIp?: string) =>
  request<any>('POST', `/api/device/${udid}/connect`, wifiIp ? { wifi_ip: wifiIp } : undefined)
export const disconnectDevice = (udid: string) => request<any>('DELETE', `/api/device/${udid}/connect`)
export const wifiRepair = () => request<{ status: string; udid: string; name: string; ios_version: string; remote_record_regenerated: boolean }>('POST', '/api/device/wifi/repair')

// Location simulation
export const teleport = (lat: number, lng: number) =>
  request<any>('POST', '/api/location/teleport', { lat, lng })
export interface SpeedOpts { speed_kmh?: number | null; speed_min_kmh?: number | null; speed_max_kmh?: number | null }
export interface PauseOpts { pause_enabled?: boolean; pause_min?: number; pause_max?: number }
const sp = (o?: SpeedOpts) => ({
  speed_kmh: o?.speed_kmh ?? null,
  speed_min_kmh: o?.speed_min_kmh ?? null,
  speed_max_kmh: o?.speed_max_kmh ?? null,
})
const pp = (o?: PauseOpts) => (o ? {
  pause_enabled: o.pause_enabled ?? true,
  pause_min: o.pause_min ?? 5,
  pause_max: o.pause_max ?? 20,
} : {})
export const navigate = (lat: number, lng: number, mode: string, speed?: SpeedOpts, direct_route = false) =>
  request<any>('POST', '/api/location/navigate', { lat, lng, mode, direct_route, ...sp(speed) })
export const startLoop = (waypoints: { lat: number; lng: number }[], mode: string, speed?: SpeedOpts, pause?: PauseOpts, direct_route = false) =>
  request<any>('POST', '/api/location/loop', { waypoints, mode, direct_route, ...sp(speed), ...pp(pause) })
export const multiStop = (waypoints: { lat: number; lng: number }[], mode: string, stop_duration: number, loop: boolean, speed?: SpeedOpts, pause?: PauseOpts, direct_route = false) =>
  request<any>('POST', '/api/location/multistop', { waypoints, mode, stop_duration, loop, direct_route, ...sp(speed), ...pp(pause) })
export const randomWalk = (center: { lat: number; lng: number }, radius_m: number, mode: string, speed?: SpeedOpts, pause?: PauseOpts, direct_route = false) =>
  request<any>('POST', '/api/location/randomwalk', { center, radius_m, mode, direct_route, ...sp(speed), ...pp(pause) })
export const joystickStart = (mode: string, speed?: SpeedOpts) =>
  request<any>('POST', '/api/location/joystick/start', { mode, ...sp(speed) })
export const joystickStop = () => request<any>('POST', '/api/location/joystick/stop')
export const pauseSim = () => request<any>('POST', '/api/location/pause')
export const resumeSim = () => request<any>('POST', '/api/location/resume')
export const restoreSim = () => request<any>('POST', '/api/location/restore')
export const stopSim = () => request<any>('POST', '/api/location/stop')
export const getStatus = () => request<any>('GET', '/api/location/status')

// Cooldown
export const getCooldownStatus = () => request<any>('GET', '/api/location/cooldown/status')
export const setCooldownEnabled = (enabled: boolean) =>
  request<any>('PUT', '/api/location/cooldown/settings', { enabled })
export const dismissCooldown = () => request<any>('POST', '/api/location/cooldown/dismiss')

// Coord format
export const getCoordFormat = () => request<any>('GET', '/api/location/settings/coord-format')
export const setCoordFormat = (format: string) =>
  request<any>('PUT', '/api/location/settings/coord-format', { format })

// Geocoding
export const searchAddress = (q: string) => request<any[]>('GET', `/api/geocode/search?q=${encodeURIComponent(q)}`)
export const reverseGeocode = (lat: number, lng: number) =>
  request<any>('GET', `/api/geocode/reverse?lat=${lat}&lng=${lng}`)

// Bookmarks
export const getBookmarks = () => request<any>('GET', '/api/bookmarks')
export const createBookmark = (bm: any) => request<any>('POST', '/api/bookmarks', bm)
export const updateBookmark = (id: string, bm: any) => request<any>('PUT', `/api/bookmarks/${id}`, bm)
export const deleteBookmark = (id: string) => request<any>('DELETE', `/api/bookmarks/${id}`)
export const moveBookmarks = (ids: string[], catId: string) =>
  request<any>('POST', '/api/bookmarks/move', { bookmark_ids: ids, target_category_id: catId })
export const getCategories = () => request<any[]>('GET', '/api/bookmarks/categories')
export const createCategory = (cat: any) => request<any>('POST', '/api/bookmarks/categories', cat)
export const updateCategory = (id: string, cat: any) => request<any>('PUT', `/api/bookmarks/categories/${id}`, cat)
export const deleteCategory = (id: string) => request<any>('DELETE', `/api/bookmarks/categories/${id}`)

export const bookmarksExportUrl = () => `${API}/api/bookmarks/export`
export interface ImportResult {
  imported: number
  skipped_duplicates: number
  errors: string[]
}
export const importBookmarksCsv = (csv: string) =>
  request<ImportResult>('POST', '/api/bookmarks/import', { csv })

// ── Bookmarks Sheets sync (Phase B1 + B2) ────────────────────────
export interface SyncStatus {
  configured: boolean
  sheet_id: string
  tab_name: string
  webhook_url: string
  webhook_configured: boolean
  pending_local_count: number
  last_synced_at: string
  total_count: number
  per_category: Record<string, number>
  added: number
  updated: number
  removed: number
}
export const getSyncStatus = () => request<SyncStatus>('GET', '/api/bookmarks/sync/status')

interface SyncConfigPatch {
  sheet_url_or_id?: string | null
  tab_name?: string | null
  webhook_url?: string | null
}
export const setSyncConfig = (patch: SyncConfigPatch) =>
  request<{ status: string; sheet_id: string; tab_name: string; webhook_url: string }>(
    'PUT', '/api/bookmarks/sync/config', patch,
  )

export const syncBookmarks = () =>
  request<SyncStatus & { status: string; skipped_rows: string[] }>('POST', '/api/bookmarks/sync')

export interface UploadResult {
  status: 'ok' | 'noop'
  added: number
  updated: number
  deleted?: number
  skipped: number
  flipped_to_cloud: number
  purged_local?: number
  skipped_items?: Array<{ name: string; reason: string }>
  message?: string
}
export const uploadLocalBookmarks = () =>
  request<UploadResult>('POST', '/api/bookmarks/upload')

export interface SyncCheckResult {
  configured: boolean
  cloud_count: number
  local_cloud_count: number
  has_updates: boolean
  error?: string
}
export const checkSyncDiff = () =>
  request<SyncCheckResult>('GET', '/api/bookmarks/sync/check')

export const openLog = () => request<{ status: string; path: string }>('POST', '/api/system/open-log')
export const getDiagnostics = () => request<{ text: string }>('GET', '/api/system/diagnostics')
export const openLogFolder = () => request<{ status: string; path: string }>('POST', '/api/system/open-log-folder')

// ── Setup wizard (Phase E) ────────────────────────────────────────
export const triggerDevModeToggle = () =>
  request<{ status: string; udid: string; next_step: string }>('POST', '/api/device/trigger-dev-mode-toggle')
export const enableDevMode = () =>
  request<{ status: string; udid: string; next_step: string }>('POST', '/api/device/enable-dev-mode')
export const mountDdi = () =>
  request<{ status: string; udid: string }>('POST', '/api/device/mount-ddi')

export const applySpeed = (mode: string, opts: { speed_kmh?: number | null; speed_min_kmh?: number | null; speed_max_kmh?: number | null }) =>
  request<{ status: string; speed_mps: number }>('POST', '/api/location/apply-speed', {
    mode,
    speed_kmh: opts.speed_kmh ?? null,
    speed_min_kmh: opts.speed_min_kmh ?? null,
    speed_max_kmh: opts.speed_max_kmh ?? null,
  })

// Routes
export const planRoute = (start: any, end: any, profile: string) =>
  request<any>('POST', '/api/route/plan', { start, end, profile })
export const getSavedRoutes = () => request<any[]>('GET', '/api/route/saved')
export const saveRoute = (route: any) => request<any>('POST', '/api/route/saved', route)
export const deleteRoute = (id: string) => request<any>('DELETE', `/api/route/saved/${id}`)
export const renameRoute = (id: string, name: string, updated_by = '') =>
  request<any>('PATCH', `/api/route/saved/${id}`, { name, updated_by })
export const getRouteSyncStatus = () => request<SyncStatus>('GET', '/api/route/sync/status')
export const syncRoutes = () => request<SyncStatus & { status: string; skipped_rows: string[] }>('POST', '/api/route/sync')
export const uploadLocalRoutes = () => request<UploadResult>('POST', '/api/route/upload')

// GPX import/export
export async function importGpx(file: File): Promise<{ status: string; id: string; points: number }> {
  const form = new FormData()
  form.append('file', file)
  const res = await fetch(`${API}/api/route/gpx/import`, { method: 'POST', body: form })
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: res.statusText }))
    throw new Error(formatError(err.detail, res.statusText))
  }
  return res.json()
}

export function exportGpxUrl(routeId: string): string {
  return `${API}/api/route/gpx/export/${routeId}`
}
