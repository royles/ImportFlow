import { useEffect, useState } from "react"
import { api } from "../api"
import { Field } from "../components"

const ROLES = [
  {
    id: "llm",
    title: "LLM",
    providers: [
      ["none", "None"],
      ["bedrock", "Amazon Bedrock"],
      ["openai", "OpenAI client API"],
    ],
    blurb: "The primary model. Reads the top of table files and answers any other text question. With none, the rules are used.",
  },
  {
    id: "vision",
    title: "Vision model (OCR)",
    providers: [
      ["same", "Same as the LLM"],
      ["none", "None"],
      ["bedrock", "Amazon Bedrock"],
      ["openai", "OpenAI client API"],
    ],
    blurb: "Reads scanned pages and images. It must accept images; not every LLM does.",
  },
  {
    id: "speech",
    title: "Speech-to-text model",
    providers: [
      ["none", "None"],
      ["openai", "OpenAI client API"],
    ],
    blurb: "Turns voice snippets into text. Needs a server with the /audio/transcriptions endpoint, such as Whisper.",
  },
]

const SUGGESTIONS = {
  llm: {
    bedrock: ["anthropic.claude-sonnet-4-5-20250929-v1:0", "us.anthropic.claude-3-5-haiku-20241022-v1:0", "amazon.nova-pro-v1:0"],
    openai: ["gpt-4.1", "gpt-4.1-mini", "gpt-4o-mini"],
  },
  vision: {
    bedrock: ["anthropic.claude-sonnet-4-5-20250929-v1:0", "amazon.nova-pro-v1:0"],
    openai: ["gpt-4.1", "gpt-4o"],
  },
  speech: { openai: ["whisper-1", "gpt-4o-mini-transcribe"] },
}

const EMPTY_SECRETS = { access_key_id: "", secret_access_key: "", session_token: "", api_key: "" }

export default function Models() {
  const [saved, setSaved] = useState(null)
  const [draft, setDraft] = useState(null)
  const [secrets, setSecrets] = useState(EMPTY_SECRETS)
  const [clear, setClear] = useState([])
  const [results, setResults] = useState({})
  const [testing, setTesting] = useState("")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const [notice, setNotice] = useState("")

  function adopt(next) {
    setSaved(next)
    const roles = {}
    for (const role of ROLES) roles[role.id] = { provider: "", model: "", base_url: "", region: "", ...next[role.id] }
    setDraft({ region: next.bedrock.region, base_url: next.openai.base_url, internal: next.openai.internal, ...roles })
    setSecrets(EMPTY_SECRETS)
    setClear([])
  }

  useEffect(() => {
    api
      .getModels()
      .then(adopt)
      .catch((err) => setError(err.message))
  }, [])

  function payload() {
    const bedrock = { region: draft.region }
    for (const key of ["access_key_id", "secret_access_key", "session_token"]) bedrock[key] = secrets[key]
    const out = { bedrock, openai: { base_url: draft.base_url, internal: draft.internal, api_key: secrets.api_key }, clear }
    for (const role of ROLES) {
      const { provider, model, base_url, region } = draft[role.id]
      out[role.id] = { provider, model, base_url, region }
    }
    return out
  }

  const setCredential = (event) => setSecrets((current) => ({ ...current, [event.target.name]: event.target.value }))
  const toggleClear = (name) => setClear((current) => (current.includes(name) ? current.filter((item) => item !== name) : [...current, name]))

  function setRole(role, changes) {
    setDraft((current) => ({ ...current, [role]: { ...current[role], ...changes } }))
    setResults((current) => ({ ...current, [role]: undefined }))
  }

  async function testRole(role) {
    setTesting(role)
    try {
      const result = await api.testModel(role, payload())
      setResults((current) => ({ ...current, [role]: result }))
    } catch (err) {
      setResults((current) => ({ ...current, [role]: { ok: false, detail: err.message } }))
    } finally {
      setTesting("")
    }
  }

  async function onSave(event) {
    event.preventDefault()
    setBusy(true)
    setError("")
    setNotice("")
    try {
      adopt(await api.saveModels(payload()))
      setNotice("Saved. Changes apply to the next call.")
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy(false)
    }
  }

  if (!saved || !draft) return <main className="workspace">{error ? <p className="banner">{error}</p> : <p className="muted">Loading…</p>}</main>

  return (
    <form className="workspace models" onSubmit={onSave}>
      <div className="section-head">
        <h1>Models</h1>
        <p>Credentials and the models ImportFlow uses. Secrets are stored encrypted on the server and never shown again: paste one and save.</p>
      </div>
      {error ? <p className="banner">{error}</p> : null}
      {notice ? <p className="notice">{notice}</p> : null}

      <div className="columns even">
        <section className="panel">
          <h2>AWS Bedrock</h2>
          <Field label="Default region" hint={`Blank uses ${saved.bedrock.effective_region} from the environment or the default.`}>
            <input value={draft.region} onChange={(event) => setDraft({ ...draft, region: event.target.value })} placeholder={saved.bedrock.effective_region} />
          </Field>
          {[
            ["access_key_id", "Access key id"],
            ["secret_access_key", "Secret access key"],
            ["session_token", "Session token"],
          ].map(([name, label]) => (
            <Secret key={name} label={label} name={name} isSet={saved.bedrock[`${name}_set`]} value={secrets[name]} onChange={setCredential} cleared={clear.includes(`bedrock.${name}`)} onClear={() => toggleClear(`bedrock.${name}`)} />
          ))}
          <p className="hint">{saved.bedrock.credential_source === "saved" ? "Using the saved keys." : "No keys saved: the Cloudera AI runtime role or AWS environment credentials are used."}</p>
        </section>

        <section className="panel">
          <h2>OpenAI client API</h2>
          <Field
            label="Default base URL"
            hint={saved.openai.effective_base_url && !draft.base_url ? `Blank uses ${saved.openai.effective_base_url}.` : "Blank means https://api.openai.com/v1. Works with any server that speaks this API, such as Cloudera AI Inference."}
          >
            <input value={draft.base_url} onChange={(event) => setDraft({ ...draft, base_url: event.target.value })} placeholder="https://api.openai.com/v1" />
          </Field>
          <Field label="Network" group>
            <label className="inline">
              <input type="checkbox" checked={draft.internal || saved.openai.internal_from_environment} disabled={saved.openai.internal_from_environment} onChange={(event) => setDraft({ ...draft, internal: event.target.checked })} /> Server is on a private network or uses plain http
            </label>
          </Field>
          <Secret label="API key" name="api_key" isSet={saved.openai.api_key_set} value={secrets.api_key} onChange={setCredential} cleared={clear.includes("openai.api_key")} onClear={() => toggleClear("openai.api_key")} />
          <p className="hint">
            {saved.openai.api_key_source === "saved" && "Using the saved key."}
            {saved.openai.api_key_source === "environment" && "No key saved: the key from the environment is used."}
            {saved.openai.api_key_source === "none" && "No key yet. A server that needs none can be used with just a base URL."}
          </p>
        </section>
      </div>

      <div className="roles">
        {ROLES.map((role) => (
          <RoleCard
            key={role.id}
            role={role}
            value={draft[role.id]}
            fallbackRegion={draft.region || saved.bedrock.effective_region}
            fallbackUrl={draft.base_url || saved.openai.effective_base_url || "https://api.openai.com/v1"}
            result={results[role.id]}
            testing={testing === role.id}
            onChange={(changes) => setRole(role.id, changes)}
            onTest={() => testRole(role.id)}
          />
        ))}
      </div>

      <section className="panel">
        <div className="row">
          <button type="submit" disabled={busy}>
            {busy ? "Saving…" : "Save settings"}
          </button>
          <button
            type="button"
            className="secondary"
            disabled={Boolean(testing)}
            onClick={async () => {
              for (const role of ROLES) await testRole(role.id)
            }}
          >
            {testing ? "Testing…" : "Test all"}
          </button>
        </div>
        <p className="hint">Tests send one small real request using what is on this page, saved or not. A key left blank keeps the saved one.</p>
      </section>

      <section className="panel">
        <h2>Where models are used</h2>
        <ul className="plain">
          {saved.features.map((feature) => (
            <li key={feature.feature}>
              <strong>{feature.label}</strong> uses the {ROLES.find((role) => role.id === feature.role)?.title}. Sends: {feature.sends}
            </li>
          ))}
        </ul>
        <p className="hint">The vision and speech models are set up here for scanned pages and voice snippets; no feature calls them yet.</p>
      </section>
    </form>
  )
}

function Secret({ label, name, isSet, value, onChange, cleared, onClear }) {
  return (
    <Field label={label}>
      <input type="password" name={name} value={value} onChange={onChange} autoComplete="off" placeholder={isSet ? "Saved. Type to replace." : "Not set"} disabled={cleared} />
      {isSet ? (
        <span className="inline">
          <input type="checkbox" checked={cleared} onChange={onClear} /> Remove the saved value on save
        </span>
      ) : null}
    </Field>
  )
}

function RoleCard({ role, value, fallbackRegion, fallbackUrl, result, testing, onChange, onTest }) {
  const provider = value.provider || (value.model ? "openai" : "none")
  const fixed = ["none", "same"].includes(provider)
  const listId = `models-${role.id}`
  const suggestions = SUGGESTIONS[role.id][provider] || []
  return (
    <section className="panel role">
      <h2>{role.title}</h2>
      <p className="hint">{role.blurb}</p>
      <div className="split">
        <Field label="Provider">
          <select value={provider} onChange={(event) => onChange({ provider: event.target.value, model: SUGGESTIONS[role.id][event.target.value]?.[0] || "" })}>
            {role.providers.map(([id, label]) => (
              <option key={id} value={id}>
                {label}
              </option>
            ))}
          </select>
        </Field>
        <Field label="Model id" hint={fixed ? "Nothing to set." : "Pick a suggestion or type any model id."}>
          <input value={value.model} onChange={(event) => onChange({ provider, model: event.target.value })} list={listId} disabled={fixed} placeholder={fixed ? "" : "Model id"} />
          <datalist id={listId}>
            {suggestions.map((model) => (
              <option key={model} value={model} />
            ))}
          </datalist>
        </Field>
      </div>
      {provider === "bedrock" ? (
        <Field label="AWS region" hint={value.region ? "This model is called in this region." : `Blank uses the Bedrock region above: ${fallbackRegion}.`}>
          <input value={value.region || ""} onChange={(event) => onChange({ provider, region: event.target.value })} placeholder={fallbackRegion} />
        </Field>
      ) : null}
      {provider === "openai" ? (
        <Field label="Base URL" hint={value.base_url ? "This model is called at this address." : `Blank uses the default base URL: ${fallbackUrl}`}>
          <input value={value.base_url || ""} onChange={(event) => onChange({ provider, base_url: event.target.value })} placeholder={fallbackUrl} />
        </Field>
      ) : null}
      <div className="row">
        <button type="button" className="secondary" onClick={onTest} disabled={testing}>
          {testing ? "Testing…" : "Test"}
        </button>
        {result ? <Result result={result} /> : null}
      </div>
    </section>
  )
}

function Result({ result }) {
  const status = result.skipped ? "skip" : result.ok ? "ok" : "fail"
  const label = result.skipped ? "Nothing to test" : result.ok ? "Works" : "Failed"
  return (
    <p className={`result ${status}`} role="status">
      <strong>{label}</strong>
      {result.latency_ms ? ` · ${result.latency_ms} ms` : ""} · {result.detail}
    </p>
  )
}
