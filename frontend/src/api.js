import { Sha256 } from "./sha256"

let csrf = ""
export const setCsrf = (value) => {
  csrf = value || ""
}

async function request(path, options = {}) {
  const headers = { ...(options.raw ? {} : { "Content-Type": "application/json" }), ...(options.headers || {}) }
  if (csrf && options.method && options.method !== "GET") headers["X-CSRF-Token"] = csrf
  const response = await fetch(path, { ...options, headers, credentials: "same-origin" })
  if (response.status === 401 && !path.startsWith("/api/auth/")) window.dispatchEvent(new Event("importflow:signed-out"))
  if (response.status === 204) return null
  const text = await response.text()
  let body = null
  try {
    body = text ? JSON.parse(text) : null
  } catch {
    // not JSON
  }
  if (!response.ok) throw new Error(errorMessage(body, response.statusText || `Request failed (${response.status})`))
  return body
}

function errorMessage(body, fallback) {
  if (!body) return fallback
  if (typeof body.detail === "string") return body.detail
  if (Array.isArray(body.detail)) return body.detail.map((item) => item.msg || String(item)).join(" ")
  return fallback
}

const json = (method, payload) => ({ method, body: JSON.stringify(payload ?? {}) })
const ds = (id) => `/api/datasets/${encodeURIComponent(id)}`
const qs = (params) => new URLSearchParams(Object.entries(params).filter(([, v]) => v !== undefined && v !== "" && v !== null)).toString()

export const api = {
  meta: () => request("/api/meta"),
  peers: () => request("/api/peers"),
  agent: () => request("/api/agent"),
  startUpload: (filename, size) => request("/api/uploads", json("POST", { filename, size })),
  sendChunk: (id, index, blob) => request(`/api/uploads/${id}/chunks/${index}`, { method: "PUT", body: blob, raw: true, headers: { "Content-Type": "application/octet-stream" } }),
  completeUpload: (id, sha256, options) => request(`/api/uploads/${id}/complete`, json("POST", { sha256, options })),
  analyse: (id, options) => request(`/api/uploads/${id}/analyse`, json("POST", { options })),
  commit: (id, payload) => request(`/api/uploads/${id}/commit`, json("POST", payload)),
  cancelUpload: (id) => request(`/api/uploads/${id}`, { method: "DELETE" }),
  datasets: (params = {}) => request(`/api/datasets?${qs(params)}`),
  dataset: (id) => request(ds(id)),
  updateDataset: (id, payload) => request(ds(id), json("PATCH", payload)),
  deleteDataset: (id, purge = false) => request(`${ds(id)}?purge=${purge}`, { method: "DELETE" }),
  share: (id, username, role) => request(`${ds(id)}/shares`, json("PUT", { username, role })),
  preview: (id, table = "", rows = 50) => request(`${ds(id)}/preview?${qs({ table, rows })}`),
  profile: (id, table = "") => request(`${ds(id)}/profile?${qs({ table })}`),
  text: (id) => request(`${ds(id)}/text`),
  datasetLinks: (id) => request(`${ds(id)}/relationships`),
  relink: (id) => request(`${ds(id)}/relink`, { method: "POST" }),
  downloadUrl: (id, table, format) => `${ds(id)}/download?${qs({ table, format })}`,
  rawUrl: (id, version) => `${ds(id)}/raw?${qs({ version })}`,
  query: (sql) => request("/api/query", json("POST", { sql })),
  queryTables: () => request("/api/query/tables"),
  relationships: (params = {}) => request(`/api/relationships?${qs(params)}`),
  graph: () => request("/api/graph"),
  decideLink: (id, status, reason = "") => request(`/api/relationships/${id}`, json("PATCH", { status, reason })),
  guidance: (status = "open") => request(`/api/guidance?${qs({ status })}`),
  guidanceCount: () => request("/api/guidance/count"),
  answer: (id, option, reason, remember) => request(`/api/guidance/${id}/answer`, json("POST", { option, reason, remember })),
  revisit: (id, forgetRule = true) => request(`/api/guidance/${id}/revisit`, json("POST", { forget_rule: forgetRule })),
  rules: () => request("/api/rules"),
  deleteRule: (signature) => request(`/api/rules/${encodeURIComponent(signature)}`, { method: "DELETE" }),
  collections: (includeDismissed = false) => request(`/api/collections?${qs({ include_dismissed: includeDismissed || undefined })}`),
  updateCollection: (id, payload) => request(`/api/collections/${id}`, json("PATCH", payload)),
  actions: (status = "") => request(`/api/actions?${qs({ status })}`),
  proposeAction: (kind, datasets, payload = {}) => request("/api/actions", json("POST", { kind, datasets, payload })),
  actionVerb: (id, verb) => request(`/api/actions/${id}/${verb}`, { method: "POST" }),
  choices: () => request("/api/connection-choices"),
  aiStatus: () => request("/api/ai/status"),
  models: () => request("/api/models"),
  modelPresets: () => request("/api/models/presets"),
  createModel: (payload) => request("/api/models", json("POST", payload)),
  updateModel: (id, payload) => request(`/api/models/${id}`, json("PATCH", payload)),
  deleteModel: (id) => request(`/api/models/${id}`, { method: "DELETE" }),
  testModel: (id) => request(`/api/models/${id}/test`, json("POST", {})),
  setModelUses: (payload) => request("/api/models/uses", json("PUT", payload)),
  connections: () => request("/api/connections"),
  presets: () => request("/api/connections/presets"),
  createConnection: (payload) => request("/api/connections", json("POST", payload)),
  updateConnection: (id, payload) => request(`/api/connections/${id}`, json("PATCH", payload)),
  deleteConnection: (id) => request(`/api/connections/${id}`, { method: "DELETE" }),
  testConnection: (id, write = true) => request(`/api/connections/${id}/test`, json("POST", { write })),
  browse: (id, prefix = "") => request(`/api/connections/${id}/browse?${qs({ prefix })}`),
  register: (id, payload) => request(`/api/connections/${id}/register`, json("POST", payload)),
  manifest: () => request("/api/contract/manifest"),
  audit: (params) => request(`/api/audit?${qs(params)}`),
  jobs: () => request("/api/jobs"),
  rescan: () => request("/api/jobs/rescan", { method: "POST" }),
  session: () => request("/api/auth/session"),
  login: (username, password) => request("/api/auth/login", json("POST", { username, password })),
  logout: () => request("/api/auth/logout", { method: "POST" }),
  changePassword: (current, next) => request("/api/auth/password", json("POST", { current, new: next })),
  users: () => request("/api/auth/users"),
  createUser: (payload) => request("/api/auth/users", json("POST", payload)),
  updateUser: (name, payload) => request(`/api/auth/users/${encodeURIComponent(name)}`, json("PATCH", payload)),
  deleteUser: (name) => request(`/api/auth/users/${encodeURIComponent(name)}`, { method: "DELETE" }),
  tokens: (all = false) => request(`/api/auth/tokens${all ? "?all=true" : ""}`),
  createToken: (payload) => request("/api/auth/tokens", json("POST", payload)),
  revokeToken: (id) => request(`/api/auth/tokens/${id}`, { method: "DELETE" }),
}

// Sends the file in chunks, hashing as it goes so the whole file is never held in memory.
// A failed chunk is retried; the server ignores a chunk it already has.
export async function uploadFile(file, { onProgress, signal, options } = {}) {
  const started = await api.startUpload(file.name, file.size)
  const size = started.chunk_size
  const hash = new Sha256()
  let index = 0
  for (let offset = 0; offset < file.size; offset += size) {
    if (signal?.aborted) {
      await api.cancelUpload(started.id).catch(() => {})
      throw new Error("Upload cancelled.")
    }
    const blob = file.slice(offset, offset + size)
    hash.update(new Uint8Array(await blob.arrayBuffer()))
    for (let attempt = 0; ; attempt++) {
      try {
        await api.sendChunk(started.id, index, blob)
        break
      } catch (err) {
        if (attempt >= 3) throw err
        await new Promise((resolve) => setTimeout(resolve, 1000 * 2 ** attempt))
      }
    }
    index++
    onProgress?.(Math.min(file.size, offset + size), file.size)
  }
  return api.completeUpload(started.id, hash.hex(), options || {})
}
