import { useCallback, useEffect, useState } from "react"
import { api } from "../api"
import { Field, Icon, when } from "../components"

const SECRET_LABEL = { api_key: "API key", access_key_id: "Access key ID", secret_access_key: "Secret access key", session_token: "Session token" }

export default function Models() {
  const [data, setData] = useState(null)
  const [presets, setPresets] = useState(null)
  const [editing, setEditing] = useState(null)
  const [error, setError] = useState("")

  const load = useCallback(() => {
    Promise.all([api.models(), api.modelPresets()])
      .then(([m, p]) => {
        setData(m)
        setPresets(p)
      })
      .catch((err) => setError(err.message))
  }, [])
  useEffect(load, [load])

  return (
    <main className="workspace wide">
      <div className="section-head row-head">
        <div>
          <h1>AI models</h1>
          <p>
            Language models ImportFlow may ask about your files, for example to find where a table starts under a few lines of notes. Each use
            below can be switched off or given its own model. What is sent is listed for each use. Keys are encrypted and never shown again. With
            no model set up, everything falls back to rules.
          </p>
        </div>
        <button type="button" onClick={() => setEditing({})}>
          <Icon name="plus" size={14} /> New model
        </button>
      </div>
      {error ? <p className="banner">{error}</p> : null}
      {editing && presets ? (
        <ModelForm
          initial={editing}
          presets={presets}
          onCancel={() => setEditing(null)}
          onSaved={() => {
            setEditing(null)
            load()
          }}
        />
      ) : null}
      <section className="panel">
        <h2>Models</h2>
        {data && !data.models.length ? <p className="hint">No model is set up. Add one, or set IMPORTFLOW_LLM_BASE_URL and IMPORTFLOW_LLM_MODEL on the application.</p> : null}
        <ul className="connections">
          {(data?.models || []).map((m) => (
            <ModelRow key={m.id} item={m} presets={presets} onEdit={() => setEditing(m)} onChange={load} />
          ))}
        </ul>
      </section>
      {data && presets ? <Uses uses={data.uses} models={data.models} onChange={load} /> : null}
    </main>
  )
}

function ModelRow({ item, presets, onEdit, onChange }) {
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState(item.last_test?.at ? item.last_test : null)
  const [error, setError] = useState("")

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

  const c = item.config || {}
  return (
    <li className={`connection ${item.disabled ? "off" : ""}`}>
      <div className="row-head">
        <div>
          <strong>{item.name}</strong> <span className="badge">{presets?.providers?.[item.provider] || item.provider}</span>
          {item.is_default ? <span className="badge ok">default</span> : null}
          {item.disabled ? <span className="badge warn">disabled</span> : null}
          {item.builtin ? <span className="badge environment">environment</span> : null}
          {c.internal ? <span className="badge" title="Private network addresses and plain http are allowed for this model">internal</span> : null}
          <p className="hint">
            {c.model}
            {c.base_url ? ` · ${c.base_url}` : ""}
            {c.region ? ` · ${c.region}` : ""}
          </p>
        </div>
        <div className="row">
          <button type="button" className="small secondary" disabled={busy || item.disabled} onClick={() => run(async () => setResult(await api.testModel(item.id)))}>
            {busy ? "Testing…" : "Test"}
          </button>
          {!item.is_default && !item.disabled && !item.builtin ? (
            <button type="button" className="small ghost" onClick={() => run(() => api.updateModel(item.id, { is_default: true }))}>
              Make default
            </button>
          ) : null}
          {!item.builtin ? (
            <>
              <button type="button" className="small ghost" onClick={onEdit}>
                Edit / rotate key
              </button>
              <button type="button" className="small ghost" onClick={() => run(() => api.updateModel(item.id, { disabled: !item.disabled }))}>
                {item.disabled ? "Enable" : "Disable"}
              </button>
              <button type="button" className="small ghost danger" onClick={() => window.confirm(`Remove ${item.name}?`) && run(() => api.deleteModel(item.id))}>
                Remove
              </button>
            </>
          ) : null}
        </div>
      </div>
      {Object.keys(item.secrets_set || {}).length ? (
        <p className="hint">
          {Object.entries(item.secrets_set)
            .map(([k, set]) => `${SECRET_LABEL[k] || k} ${set ? "set" : "not set"}`)
            .join(" · ")}
          {c.api_key_env ? ` · also read from ${c.api_key_env}` : ""}
        </p>
      ) : null}
      {result ? (
        <div className={`result ${result.ok ? "ok" : "fail"}`}>
          <strong>{result.ok ? "Answered" : "Failed"}</strong> <span className="hint">{when(result.at)}{result.ok ? ` · ${result.ms} ms` : ""}</span>
          {result.error ? <p>{result.error}</p> : null}
        </div>
      ) : null}
      {error ? <p className="banner">{error}</p> : null}
    </li>
  )
}

function Uses({ uses, models, onChange }) {
  const [error, setError] = useState("")
  async function save(purpose, change) {
    setError("")
    try {
      await api.setModelUses({ [purpose.purpose]: { enabled: purpose.enabled, model_id: purpose.model_id, ...change } })
      onChange()
    } catch (err) {
      setError(err.message)
    }
  }
  return (
    <section className="panel">
      <h2>Where models are used</h2>
      {error ? <p className="banner">{error}</p> : null}
      <table className="model-purposes">
        <thead>
          <tr>
            <th>Use</th>
            <th>On</th>
            <th>Model</th>
            <th>What is sent</th>
          </tr>
        </thead>
        <tbody>
          {uses.map((u) => (
            <tr key={u.purpose}>
              <td>
                <strong>{u.label}</strong>
                <p className="hint">{u.description}</p>
              </td>
              <td>
                <input type="checkbox" checked={u.enabled} aria-label={`Use a model to ${u.label}`} onChange={() => save(u, { enabled: !u.enabled })} />
              </td>
              <td>
                <select value={u.model_id} disabled={!u.enabled} onChange={(event) => save(u, { model_id: event.target.value })}>
                  <option value="">Default model</option>
                  {models
                    .filter((m) => !m.disabled)
                    .map((m) => (
                      <option key={m.id} value={m.id}>
                        {m.name}
                      </option>
                    ))}
                </select>
                <p className="hint">{u.enabled ? (u.effective_model ? `Uses ${u.effective_model.name}` : "No model available, so rules are used") : "Rules only"}</p>
              </td>
              <td className="hint">{u.sends}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  )
}

function blank(provider, preset) {
  return {
    model: "",
    base_url: preset?.base_url && !preset.base_url.includes("<") ? preset.base_url : "",
    internal: Boolean(preset?.internal),
    json_mode: preset?.json_mode ?? true,
    auth_header: "bearer",
    timeout: 30,
    max_tokens: 1500,
    verify_tls: true,
    ca_bundle: "",
    api_key_env: "",
    region: "",
    preset: preset?.key || "",
  }
}

function ModelForm({ initial, presets, onCancel, onSaved }) {
  const editing = Boolean(initial.id)
  const [provider, setProvider] = useState(initial.provider || "openai")
  const [name, setName] = useState(initial.name || "")
  const [config, setConfig] = useState(editing ? { ...blank(initial.provider), ...initial.config } : blank("openai", { key: "openai", ...presets.presets.openai }))
  const [secrets, setSecrets] = useState({})
  const [isDefault, setIsDefault] = useState(false)
  const [error, setError] = useState("")
  const [busy, setBusy] = useState(false)
  const set = (change) => setConfig((c) => ({ ...c, ...change }))
  const preset = presets.presets[config.preset]

  function applyPreset(key) {
    const p = presets.presets[key]
    setProvider(p.provider)
    setConfig(blank(p.provider, { key, ...p }))
    setSecrets({})
  }

  async function save(event) {
    event.preventDefault()
    setBusy(true)
    setError("")
    const filled = Object.fromEntries(Object.entries(secrets).filter(([, v]) => v))
    try {
      if (editing) await api.updateModel(initial.id, { name, config, ...(Object.keys(filled).length ? { secrets: filled } : {}) })
      else await api.createModel({ name, provider, config, secrets: filled, is_default: isDefault })
      onSaved()
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy(false)
    }
  }

  return (
    <form className="panel connection-form" onSubmit={save}>
      <h2>{editing ? `Edit ${initial.name}` : "New model"}</h2>
      {!editing ? (
        <Field label="Start from" hint={preset?.note}>
          <select value={config.preset} onChange={(event) => applyPreset(event.target.value)}>
            {Object.entries(presets.presets).map(([key, p]) => (
              <option key={key} value={key}>
                {p.label}
              </option>
            ))}
          </select>
        </Field>
      ) : null}
      <Field label="Name">
        <input value={name} onChange={(event) => setName(event.target.value)} required maxLength={64} />
      </Field>
      <Field label="Model" hint={preset?.model_hint ? `For example ${preset.model_hint}` : undefined}>
        <input value={config.model} onChange={(event) => set({ model: event.target.value })} required />
      </Field>
      {provider !== "bedrock" ? (
        <>
          <Field label="Base URL" hint={preset?.base_url?.includes("<") ? `For example ${preset.base_url}` : "Ends in /v1 for OpenAI-compatible servers."}>
            <input value={config.base_url} onChange={(event) => set({ base_url: event.target.value })} required />
          </Field>
          <div className="columns even">
            <Field label="Allow private addresses (internal)" hint="Needed for a model inside your network, or plain http. Admins only.">
              <select value={config.internal ? "yes" : "no"} onChange={(event) => set({ internal: event.target.value === "yes" })}>
                <option value="no">No</option>
                <option value="yes">Yes, this endpoint is internal</option>
              </select>
            </Field>
            <Field label="CA bundle path" hint="Optional PEM file on the application’s disk, for private CAs.">
              <input value={config.ca_bundle} onChange={(event) => set({ ca_bundle: event.target.value })} />
            </Field>
          </div>
          <div className="columns even">
            <Field label="API key" hint={editing ? "Leave blank to keep the saved key." : "Stored encrypted. Blank for servers that need none."}>
              <input type="password" autoComplete="new-password" value={secrets.api_key || ""} onChange={(event) => setSecrets({ api_key: event.target.value })} />
            </Field>
            <Field label="Or read the key from an environment variable" hint="The variable's name, for example MY_LLM_KEY.">
              <input value={config.api_key_env} onChange={(event) => set({ api_key_env: event.target.value })} />
            </Field>
          </div>
          {provider === "openai" ? (
            <div className="columns even">
              <Field label="Send the key as">
                <select value={config.auth_header} onChange={(event) => set({ auth_header: event.target.value })}>
                  <option value="bearer">Authorization: Bearer</option>
                  <option value="api-key">api-key header</option>
                </select>
              </Field>
              <Field label="JSON mode" hint="Asks the server for a JSON reply. Switched off automatically if the server refuses it.">
                <select value={config.json_mode ? "on" : "off"} onChange={(event) => set({ json_mode: event.target.value === "on" })}>
                  <option value="on">On</option>
                  <option value="off">Off</option>
                </select>
              </Field>
            </div>
          ) : null}
        </>
      ) : (
        <>
          <Field label="AWS region">
            <input value={config.region} onChange={(event) => set({ region: event.target.value })} placeholder="us-east-1" required />
          </Field>
          <p className="hint">Leave the keys blank to use the application’s own AWS credentials (instance role or environment).</p>
          <div className="columns even">
            {["access_key_id", "secret_access_key"].map((key) => (
              <Field key={key} label={SECRET_LABEL[key]}>
                <input type="password" autoComplete="new-password" value={secrets[key] || ""} onChange={(event) => setSecrets({ ...secrets, [key]: event.target.value })} />
              </Field>
            ))}
          </div>
        </>
      )}
      <div className="columns even">
        <Field label="Timeout (seconds)">
          <input type="number" min={5} max={300} value={config.timeout} onChange={(event) => set({ timeout: Number(event.target.value) })} />
        </Field>
        <Field label="Longest reply (tokens)">
          <input type="number" min={100} max={8000} value={config.max_tokens} onChange={(event) => set({ max_tokens: Number(event.target.value) })} />
        </Field>
      </div>
      {!editing ? (
        <label className="check">
          <input type="checkbox" checked={isDefault} onChange={() => setIsDefault(!isDefault)} /> Make this the default model
        </label>
      ) : null}
      {error ? <p className="banner">{error}</p> : null}
      <div className="row">
        <button type="submit" disabled={busy}>
          {busy ? "Saving…" : "Save"}
        </button>
        <button type="button" className="secondary" onClick={onCancel}>
          Cancel
        </button>
      </div>
    </form>
  )
}
