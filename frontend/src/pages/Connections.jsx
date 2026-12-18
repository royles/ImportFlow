import { useCallback, useEffect, useState } from "react"
import { api } from "../api"
import { Field, Icon, when } from "../components"

const TYPE_LABEL = { local: "Local", s3: "S3-compatible object store", adls: "Azure Data Lake (ADLS Gen2)", gcs: "Google Cloud Storage", impala: "CDW Impala", hive: "CDW Hive" }
const SECRET_LABEL = {
  access_key_id: "Access key ID",
  secret_access_key: "Secret access key",
  session_token: "Session token",
  catalog_token: "Iceberg catalog token",
  catalog_credential: "Iceberg catalog credential",
  account_key: "Account key",
  sas_token: "SAS token",
  client_secret: "Client secret",
  service_account_json: "Service account JSON",
  password: "Password",
  token: "Token (JWT)",
}

export default function Connections() {
  const [items, setItems] = useState([])
  const [presets, setPresets] = useState(null)
  const [editing, setEditing] = useState(null)
  const [browsing, setBrowsing] = useState(null)
  const [error, setError] = useState("")

  const load = useCallback(() => {
    Promise.all([api.connections(), api.presets()])
      .then(([c, p]) => {
        setItems(c.connections)
        setPresets(p)
      })
      .catch((err) => setError(err.message))
  }, [])
  useEffect(load, [load])

  return (
    <main className="workspace wide">
      <div className="section-head row-head">
        <div>
          <h1>Connections</h1>
          <p>
            Where ImportFlow stores and reads data. Lakehouses hold raw files and Iceberg tables in an object store; warehouses (CDW Impala or
            Hive) publish tables for SQL users and store them in a lakehouse. Secrets are encrypted and never shown again.
          </p>
        </div>
        <button type="button" onClick={() => setEditing({})}>
          <Icon name="plus" size={14} /> New connection
        </button>
      </div>
      {error ? <p className="banner">{error}</p> : null}
      {editing && presets ? (
        <ConnectionForm
          initial={editing}
          presets={presets}
          lakehouses={items.filter((c) => c.role === "lakehouse" && !c.disabled)}
          onCancel={() => setEditing(null)}
          onSaved={() => {
            setEditing(null)
            load()
          }}
        />
      ) : null}
      {["lakehouse", "warehouse"].map((role) => (
        <section key={role} className="panel">
          <h2>{role === "lakehouse" ? "Lakehouses (object storage + Iceberg)" : "Warehouses"}</h2>
          <ul className="connections">
            {items
              .filter((c) => c.role === role)
              .map((c) => (
                <ConnectionRow key={c.id} item={c} items={items} onEdit={() => setEditing(c)} onBrowse={() => setBrowsing(c)} onChange={load} />
              ))}
          </ul>
        </section>
      ))}
      {browsing ? <Browse connection={browsing} onClose={() => setBrowsing(null)} /> : null}
    </main>
  )
}

function ConnectionRow({ item, items, onEdit, onBrowse, onChange }) {
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState(item.last_test?.at ? item.last_test : null)
  const [error, setError] = useState("")
  const storage = items.find((c) => c.id === item.storage_id)

  async function run(work) {
    setBusy(true)
    setError("")
    try {
      await work()
      onChange()
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy(false)
    }
  }

  return (
    <li className={`connection ${item.disabled ? "off" : ""}`}>
      <div className="row-head">
        <div>
          <strong>{item.name}</strong> <span className="badge">{TYPE_LABEL[item.type] || item.type}</span>
          {item.config?.preset ? <span className="badge">{item.config.preset}</span> : null}
          {item.is_default ? <span className="badge ok">default</span> : null}
          {item.disabled ? <span className="badge warn">disabled</span> : null}
          {item.config?.internal ? <span className="badge" title="Private network addresses are allowed for this connection">internal</span> : null}
          <p className="hint">
            {describe(item)}
            {storage ? ` · stores in ${storage.name}` : ""}
          </p>
        </div>
        <div className="row">
          <button type="button" className="small secondary" disabled={busy || item.disabled} onClick={() => run(async () => setResult(await api.testConnection(item.id)))}>
            {busy ? "Testing…" : "Test"}
          </button>
          <button type="button" className="small secondary" disabled={item.disabled} onClick={onBrowse}>
            Browse
          </button>
          {!item.is_default && !item.disabled ? (
            <button type="button" className="small ghost" onClick={() => run(() => api.updateConnection(item.id, { is_default: true }))}>
              Make default
            </button>
          ) : null}
          {!item.builtin ? (
            <>
              <button type="button" className="small ghost" onClick={onEdit}>
                Edit / rotate
              </button>
              <button type="button" className="small ghost" onClick={() => run(() => api.updateConnection(item.id, { disabled: !item.disabled }))}>
                {item.disabled ? "Enable" : "Disable"}
              </button>
              <button type="button" className="small ghost danger" onClick={() => window.confirm(`Remove ${item.name}?`) && run(() => api.deleteConnection(item.id))}>
                Remove
              </button>
            </>
          ) : null}
        </div>
      </div>
      {Object.keys(item.secrets_set || {}).length && !item.builtin ? (
        <p className="hint">
          Secrets:{" "}
          {Object.entries(item.secrets_set)
            .map(([k, set]) => `${SECRET_LABEL[k] || k} ${set ? "set" : "not set"}`)
            .join(" · ")}
        </p>
      ) : null}
      {result ? (
        <div className={`result ${result.ok ? "ok" : "fail"}`}>
          <strong>{result.ok ? "Connected" : "Failed"}</strong> <span className="hint">{when(result.at)}</span>
          <ul>
            {(result.steps || []).map((s, i) => (
              <li key={i}>{s}</li>
            ))}
          </ul>
          {result.error ? <p>{result.error}</p> : null}
        </div>
      ) : null}
      {error ? <p className="banner">{error}</p> : null}
    </li>
  )
}

function describe(item) {
  const c = item.config || {}
  if (item.type === "local") return item.role === "lakehouse" ? "Files on the application’s disk, Iceberg catalog in local SQLite." : "DuckDB over the Iceberg tables ImportFlow stores."
  if (item.type === "s3") return `s3://${c.bucket}${c.prefix ? "/" + c.prefix : ""} · ${c.endpoint_url || "AWS"} · ${c.addressing_style} · catalog ${c.catalog?.type || "sql"}`
  if (item.type === "impala" || item.type === "hive") return `${c.host}:${c.port}/${c.http_path} · ${c.database} · ${c.auth} · ${c.publish_mode}`
  if (item.type === "adls") return `${c.account_name}/${c.container}`
  if (item.type === "gcs") return `gs://${c.bucket}`
  return ""
}

function blank(role, type, presets) {
  const preset = presets.s3["aws-s3"]
  if (type === "s3")
    return {
      preset: "aws-s3",
      bucket: "",
      prefix: "",
      endpoint_url: "",
      region: preset.region,
      addressing_style: preset.addressing_style,
      signature_version: preset.signature_version,
      checksum: preset.checksum,
      sse: "none",
      kms_key_id: "",
      verify_tls: true,
      ca_bundle: "",
      credential_source: "static",
      internal: false,
      catalog: { type: "sql", uri: "", warehouse: "", namespace: "importflow" },
    }
  if (type === "impala" || type === "hive")
    return { host: "", port: 443, http_path: "cliservice", use_ssl: true, verify_ssl: true, auth: "ldap", username: "", database: "default", publish_mode: "ctas_from_parquet", internal: false }
  if (type === "adls") return { account_name: "", container: "", prefix: "", internal: false }
  if (type === "gcs") return { bucket: "", prefix: "", internal: false }
  return {}
}

function ConnectionForm({ initial, presets, lakehouses, onCancel, onSaved }) {
  const editing = Boolean(initial.id)
  const [role, setRole] = useState(initial.role || "lakehouse")
  const [type, setType] = useState(initial.type || "s3")
  const [name, setName] = useState(initial.name || "")
  const [config, setConfig] = useState(editing ? { ...blank(initial.role, initial.type, presets), ...initial.config } : blank("lakehouse", "s3", presets))
  const [secrets, setSecrets] = useState({})
  const [storage, setStorage] = useState(initial.storage_id || "")
  const [isDefault, setIsDefault] = useState(false)
  const [error, setError] = useState("")
  const [busy, setBusy] = useState(false)
  const set = (change) => setConfig((c) => ({ ...c, ...change }))
  const setCatalog = (change) => setConfig((c) => ({ ...c, catalog: { ...(c.catalog || {}), ...change } }))

  function choose(nextRole, nextType) {
    setRole(nextRole)
    setType(nextType)
    setConfig(blank(nextRole, nextType, presets))
    setSecrets({})
  }

  function applyPreset(name) {
    const p = presets.s3[name]
    set({ preset: name, region: p.region, addressing_style: p.addressing_style, signature_version: p.signature_version, checksum: p.checksum })
  }

  async function save(event) {
    event.preventDefault()
    setBusy(true)
    setError("")
    const filled = Object.fromEntries(Object.entries(secrets).filter(([, v]) => v))
    const cleanConfig = { ...config }
    if (cleanConfig.catalog && !cleanConfig.catalog.uri) delete cleanConfig.catalog.uri
    try {
      if (editing) await api.updateConnection(initial.id, { name, config: cleanConfig, ...(Object.keys(filled).length ? { secrets: filled } : {}), ...(role === "warehouse" ? { storage_id: storage } : {}) })
      else await api.createConnection({ name, role, type, config: cleanConfig, secrets: filled, storage_id: storage || undefined, is_default: isDefault })
      onSaved()
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy(false)
    }
  }

  const secretNames = (presets.secrets[type] || []).filter((s) => type !== "local")
  const preset = presets.s3[config.preset || "aws-s3"]
  return (
    <form className="panel connection-form" onSubmit={save}>
      <h2>{editing ? `Edit ${initial.name}` : "New connection"}</h2>
      {!editing ? (
        <div className="type-picker">
          {Object.entries(presets.types).flatMap(([r, types]) =>
            types
              .filter((t) => t !== "local")
              .map((t) => (
                <button key={`${r}-${t}`} type="button" className={`mode-card ${role === r && type === t ? "on" : ""}`} onClick={() => choose(r, t)}>
                  <strong>{TYPE_LABEL[t]}</strong>
                  <span className="hint">{r === "lakehouse" ? "Lakehouse" : "Warehouse"}</span>
                </button>
              )),
          )}
        </div>
      ) : null}
      {presets.stubs?.[type] ? <p className="notice">{presets.stubs[type]}</p> : null}
      <Field label="Name">
        <input value={name} onChange={(event) => setName(event.target.value)} required maxLength={64} />
      </Field>
      {type === "s3" ? (
        <>
          <Field label="Store" hint="Fills in addressing, signature and checksum defaults for the product.">
            <select value={config.preset} onChange={(event) => applyPreset(event.target.value)}>
              {Object.entries(presets.s3).map(([key, p]) => (
                <option key={key} value={key}>
                  {p.label}
                </option>
              ))}
            </select>
          </Field>
          <div className="columns even">
            <Field label="Bucket">
              <input value={config.bucket} onChange={(event) => set({ bucket: event.target.value })} required />
            </Field>
            <Field label="Prefix" hint="Optional folder inside the bucket.">
              <input value={config.prefix} onChange={(event) => set({ prefix: event.target.value })} />
            </Field>
          </div>
          <div className="columns even">
            <Field label={`Endpoint URL${preset?.endpoint_required ? "" : " (blank for AWS)"}`} hint={preset?.endpoint_required ? `For example https://objects.example.internal:${preset.default_port}` : undefined}>
              <input value={config.endpoint_url || ""} onChange={(event) => set({ endpoint_url: event.target.value })} required={preset?.endpoint_required} />
            </Field>
            <Field label="Region">
              <input value={config.region} onChange={(event) => set({ region: event.target.value })} />
            </Field>
          </div>
          <div className="columns even">
            <Field label="Addressing">
              <select value={config.addressing_style} onChange={(event) => set({ addressing_style: event.target.value })}>
                <option value="path">Path style (endpoint/bucket/key)</option>
                <option value="virtual">Virtual host (bucket.endpoint/key)</option>
                <option value="auto">Auto</option>
              </select>
            </Field>
            <Field label="Signature">
              <select value={config.signature_version} onChange={(event) => set({ signature_version: event.target.value })}>
                <option value="s3v4">Signature V4</option>
                <option value="s3">Signature V2 (legacy)</option>
              </select>
            </Field>
          </div>
          <div className="columns even">
            <Field label="Server-side encryption">
              <select value={config.sse} onChange={(event) => set({ sse: event.target.value })}>
                <option value="none">None</option>
                <option value="AES256">SSE-S3 (AES256)</option>
                <option value="aws:kms">SSE-KMS</option>
              </select>
            </Field>
            {config.sse === "aws:kms" ? (
              <Field label="KMS key ID">
                <input value={config.kms_key_id} onChange={(event) => set({ kms_key_id: event.target.value })} />
              </Field>
            ) : (
              <Field label="Checksums">
                <select value={config.checksum} onChange={(event) => set({ checksum: event.target.value })}>
                  <option value="when_supported">When supported</option>
                  <option value="when_required">When required (older stores)</option>
                </select>
              </Field>
            )}
          </div>
          <div className="columns even">
            <Field label="Credentials">
              <select value={config.credential_source} onChange={(event) => set({ credential_source: event.target.value })}>
                <option value="static">Access key below</option>
                <option value="default">From the environment (instance role, env vars)</option>
              </select>
            </Field>
            <Field label="CA bundle path" hint="Optional PEM file on the application’s disk, for private CAs.">
              <input value={config.ca_bundle} onChange={(event) => set({ ca_bundle: event.target.value })} />
            </Field>
          </div>
          <label className="check">
            <input type="checkbox" checked={config.verify_tls} onChange={() => set({ verify_tls: !config.verify_tls })} /> Verify TLS certificates
          </label>
          <fieldset className="sub-form">
            <legend>Iceberg catalog</legend>
            <div className="columns even">
              <Field label="Catalog">
                <select value={config.catalog?.type || "sql"} onChange={(event) => setCatalog({ type: event.target.value })}>
                  {presets.catalog_types.map((t) => (
                    <option key={t} value={t}>
                      {t === "sql" ? "SQL (local SQLite unless a URI is given)" : t === "rest" ? "REST" : t === "hive" ? "Hive Metastore" : t === "glue" ? "AWS Glue" : t}
                    </option>
                  ))}
                </select>
              </Field>
              <Field label="Namespace">
                <input value={config.catalog?.namespace || "importflow"} onChange={(event) => setCatalog({ namespace: event.target.value })} />
              </Field>
            </div>
            {config.catalog?.type !== "glue" ? (
              <Field label="Catalog URI" hint={config.catalog?.type === "sql" ? "Blank for local SQLite, or postgresql://… / mysql+pymysql://… (no password here)" : config.catalog?.type === "hive" ? "thrift://metastore:9083" : "https://catalog.example.com"}>
                <input value={config.catalog?.uri || ""} onChange={(event) => setCatalog({ uri: event.target.value })} />
              </Field>
            ) : null}
          </fieldset>
        </>
      ) : null}
      {type === "impala" || type === "hive" ? (
        <>
          <Field label="Host or JDBC URL" hint="Paste the CDW JDBC URL and the rest is filled in.">
            <input value={config.host} onChange={(event) => set({ host: event.target.value })} required />
          </Field>
          <div className="columns even">
            <Field label="Port">
              <input type="number" value={config.port} onChange={(event) => set({ port: Number(event.target.value) })} />
            </Field>
            <Field label="HTTP path">
              <input value={config.http_path} onChange={(event) => set({ http_path: event.target.value })} />
            </Field>
          </div>
          <div className="columns even">
            <Field label="Sign-in">
              <select value={config.auth} onChange={(event) => set({ auth: event.target.value })}>
                <option value="ldap">User name and password (LDAP)</option>
                <option value="jwt">Token (JWT)</option>
                <option value="none">None (internal test only)</option>
              </select>
            </Field>
            <Field label="User name">
              <input value={config.username} onChange={(event) => set({ username: event.target.value })} />
            </Field>
          </div>
          <div className="columns even">
            <Field label="Database">
              <input value={config.database} onChange={(event) => set({ database: event.target.value })} />
            </Field>
            <Field label="Publish tables by">
              <select value={config.publish_mode} onChange={(event) => set({ publish_mode: event.target.value })}>
                <option value="ctas_from_parquet">Staging Parquet then CREATE TABLE AS (Iceberg)</option>
                <option value="shared_catalog">Shared Iceberg catalog (refresh only)</option>
              </select>
            </Field>
          </div>
          <Field label="Stores data in" hint="The lakehouse connection whose bucket the warehouse can read.">
            <select value={storage} onChange={(event) => setStorage(event.target.value)}>
              <option value="">Default lakehouse</option>
              {lakehouses.map((l) => (
                <option key={l.id} value={l.id}>
                  {l.name}
                </option>
              ))}
            </select>
          </Field>
        </>
      ) : null}
      {type === "adls" ? (
        <div className="columns even">
          <Field label="Storage account">
            <input value={config.account_name} onChange={(event) => set({ account_name: event.target.value })} />
          </Field>
          <Field label="Container">
            <input value={config.container} onChange={(event) => set({ container: event.target.value })} />
          </Field>
        </div>
      ) : null}
      {type === "gcs" ? (
        <Field label="Bucket">
          <input value={config.bucket} onChange={(event) => set({ bucket: event.target.value })} />
        </Field>
      ) : null}
      {secretNames.length ? (
        <fieldset className="sub-form">
          <legend>Secrets {editing ? "(leave blank to keep; type a new value to rotate)" : ""}</legend>
          <div className="columns even">
            {secretNames.map((s) => (
              <Field key={s} label={SECRET_LABEL[s] || s} hint={editing && initial.secrets_set?.[s] ? "Set" : undefined}>
                {s === "service_account_json" ? (
                  <textarea rows={3} value={secrets[s] || ""} onChange={(event) => setSecrets({ ...secrets, [s]: event.target.value })} autoComplete="off" />
                ) : (
                  <input type="password" value={secrets[s] || ""} onChange={(event) => setSecrets({ ...secrets, [s]: event.target.value })} autoComplete="new-password" />
                )}
              </Field>
            ))}
          </div>
        </fieldset>
      ) : null}
      <label className="check" title="Allows private network addresses (10.x, 192.168.x, cluster hosts) and plain http for this connection">
        <input type="checkbox" checked={Boolean(config.internal)} onChange={() => set({ internal: !config.internal })} /> Internal endpoint (private network address allowed)
      </label>
      {!editing ? (
        <label className="check">
          <input type="checkbox" checked={isDefault} onChange={() => setIsDefault(!isDefault)} /> Make this the default {role}
        </label>
      ) : null}
      {error ? <p className="banner">{error}</p> : null}
      <div className="row">
        <button type="submit" disabled={busy}>
          {busy ? "Saving…" : editing ? "Save changes" : "Create connection"}
        </button>
        <button type="button" className="secondary" onClick={onCancel}>
          Cancel
        </button>
      </div>
    </form>
  )
}

function Browse({ connection, onClose }) {
  const [data, setData] = useState(null)
  const [prefix, setPrefix] = useState("")
  const [error, setError] = useState("")
  const [done, setDone] = useState("")

  const load = useCallback(
    (p = "") =>
      api
        .browse(connection.id, p)
        .then(setData)
        .catch((err) => setError(err.message)),
    [connection.id],
  )
  useEffect(() => {
    load()
  }, [load])

  async function register(payload) {
    setError("")
    setDone("")
    try {
      const reply = await api.register(connection.id, payload)
      setDone(`Registered ${reply.dataset?.name || reply.name || "it"}.`)
      load(prefix)
    } catch (err) {
      setError(err.message)
    }
  }

  return (
    <section className="panel browse">
      <div className="row-head">
        <h2>Browse {connection.name}</h2>
        <button type="button" className="ghost small" onClick={onClose} aria-label="Close">
          <Icon name="close" size={14} />
        </button>
      </div>
      <p className="hint">Register existing Iceberg or warehouse tables in the catalog without copying them, or import a file already in the bucket.</p>
      {error ? <p className="banner">{error}</p> : null}
      {done ? <p className="result ok">{done}</p> : null}
      {data?.note ? <p className="hint">{data.note}</p> : null}
      {data ? (
        <>
          <h3>Tables</h3>
          {data.tables.length === 0 ? <p className="hint">None.</p> : null}
          <ul className="browse-list">
            {data.tables.map((t) => (
              <li key={t.identifier}>
                <code>{t.identifier}</code>
                {t.registered ? (
                  <span className="badge ok">in catalog</span>
                ) : (
                  <button type="button" className="small secondary" onClick={() => register({ identifier: t.identifier })}>
                    Register
                  </button>
                )}
              </li>
            ))}
          </ul>
          {data.objects ? (
            <>
              <h3>Files</h3>
              <form
                className="row inline-form"
                onSubmit={(event) => {
                  event.preventDefault()
                  load(prefix)
                }}
              >
                <input value={prefix} onChange={(event) => setPrefix(event.target.value)} placeholder="Prefix, e.g. landing/2026/" aria-label="Prefix" />
                <button type="submit" className="secondary small">
                  List
                </button>
              </form>
              <ul className="browse-list">
                {data.objects.map((o) => (
                  <li key={o.key}>
                    <code>{o.key}</code> <span className="hint">{o.size?.toLocaleString()} bytes</span>
                    <button type="button" className="small secondary" onClick={() => register({ kind: "object", key: o.key })}>
                      Import
                    </button>
                  </li>
                ))}
                {data.objects.length === 0 ? <li className="hint">No files under this prefix.</li> : null}
              </ul>
            </>
          ) : null}
        </>
      ) : null}
    </section>
  )
}
