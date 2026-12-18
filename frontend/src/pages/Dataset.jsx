import { useCallback, useEffect, useState } from "react"
import { api } from "../api"
import { bytes, DataTable, Field, Icon, KindBadge, pct, SharingBadge, when } from "../components"
import { Entities } from "./Upload"
import { LinkRow } from "./Links"

const earlyPreviews = new Map()

export default function Dataset({ id, user, admin }) {
  const [dataset, setDataset] = useState(null)
  const [tab, setTab] = useState("preview")
  const [error, setError] = useState("")
  const [notice, setNotice] = useState("")

  const load = useCallback(
    () =>
      api
        .dataset(id)
        .then((found) => {
          setDataset(found)
          window.dispatchEvent(new CustomEvent("importflow:dataset-kind", { detail: found.kind }))
        })
        .catch((err) => setError(err.message)),
    [id],
  )
  useEffect(() => {
    earlyPreviews.set(id, api.preview(id, "", 100).catch(() => null))
    load()
  }, [id, load])

  if (error && !dataset) return <main className="workspace"><p className="banner">{error}</p></main>
  if (!dataset) return null
  const documents = dataset.kind === "unstructured"
  const tabs = [
    ["preview", documents ? "Text" : "Preview"],
    documents ? ["document", "Details"] : ["schema", "Schema & profile"],
    ["links", `Links${dataset.links ? ` (${dataset.links})` : ""}`],
    ["versions", `Versions (${dataset.versions?.length || 0})`],
    ["use", "Use it"],
    dataset.can_edit ? ["settings", "Settings"] : null,
  ].filter(Boolean)

  async function relink() {
    try {
      await api.relink(id)
      setNotice("Matching runs again in the background.")
    } catch (err) {
      setError(err.message)
    }
  }

  return (
    <main className="workspace wide">
      <p className="crumb">
        <a href={documents ? "#/documents" : "#/datasets"}>{documents ? "Documents" : "Datasets"}</a> /
      </p>
      <div className="section-head row-head">
        <div>
          <h1>
            {dataset.name} <KindBadge kind={dataset.origin === "view" ? "view" : dataset.kind} />
          </h1>
          <p>{dataset.description || <span className="hint">No description.</span>}</p>
          <p className="meta-line">
            <SharingBadge item={dataset} me={user?.username} /> v{dataset.current_version} · {documents ? `${dataset.document?.properties?.page_count ?? "?"} pages` : `${(dataset.rows || 0).toLocaleString()} rows`} · {dataset.format} · updated {when(dataset.updated_at)}
            {dataset.tags?.map((t) => (
              <span key={t} className="chip static">
                {t}
              </span>
            ))}
          </p>
        </div>
        <div className="row">
          {dataset.can_edit ? (
            <button type="button" className="secondary small" onClick={relink} title="Look for related datasets again">
              <Icon name="refresh" size={14} /> Match again
            </button>
          ) : null}
          {!documents ? (
            <a className="button secondary small" href={api.downloadUrl(id, "", "csv")}>
              <Icon name="download" size={14} /> CSV
            </a>
          ) : null}
          {dataset.versions?.some((v) => v.object?.key) ? (
            <a className="button secondary small" href={api.rawUrl(id)}>
              <Icon name="download" size={14} /> Original
            </a>
          ) : null}
        </div>
      </div>
      {notice ? <p className="notice">{notice}</p> : null}
      {error ? <p className="banner">{error}</p> : null}
      {dataset.document?.needs_ocr ? <p className="notice">Scanned document: no text layer was found. It is flagged as needing OCR.</p> : null}
      <div className="tabs" role="tablist">
        {tabs.map(([key, label]) => (
          <button key={key} type="button" role="tab" aria-selected={tab === key} className={tab === key ? "on" : ""} onClick={() => setTab(key)}>
            {label}
          </button>
        ))}
      </div>
      {tab === "preview" ? documents ? <DocText id={id} /> : <Preview dataset={dataset} /> : null}
      {tab === "schema" ? <Schema dataset={dataset} /> : null}
      {tab === "document" ? <DocumentDetails dataset={dataset} /> : null}
      {tab === "links" ? <DatasetLinks id={id} /> : null}
      {tab === "versions" ? <Versions dataset={dataset} /> : null}
      {tab === "use" ? <UseIt dataset={dataset} /> : null}
      {tab === "settings" ? <Settings dataset={dataset} user={user} admin={admin} onSaved={load} /> : null}
    </main>
  )
}

function TablePicker({ dataset, table, setTable }) {
  const tables = dataset.tables || []
  if (tables.length < 2) return null
  return (
    <div className="tabs sub" role="tablist">
      {tables.map((t) => (
        <button key={t.name} type="button" className={table === t.name ? "on" : ""} onClick={() => setTable(t.name)}>
          {t.sheet || t.name}
        </button>
      ))}
    </div>
  )
}

function Preview({ dataset }) {
  const [table, setTable] = useState(dataset.tables?.[0]?.name || "")
  const [data, setData] = useState(null)
  const [error, setError] = useState("")
  useEffect(() => {
    let current = true
    setData(null)
    const early = earlyPreviews.get(dataset.id)
    earlyPreviews.delete(dataset.id)
    const wanted = early ? early.then((found) => (found && found.table === table ? found : null)) : Promise.resolve(null)
    wanted
      .then((found) => found || api.preview(dataset.id, table, 100))
      .then((found) => current && setData(found))
      .catch((err) => current && setError(err.message))
    return () => {
      current = false
    }
  }, [dataset.id, table])
  return (
    <section className="panel">
      <TablePicker dataset={dataset} table={table} setTable={setTable} />
      {error ? <p className="banner">{error}</p> : null}
      {data ? (
        <>
          <p className="hint">
            {data.rows.length} of {data.total_rows?.toLocaleString()} rows from <code>{data.table}</code>
          </p>
          <DataTable columns={data.columns} rows={data.rows} />
        </>
      ) : (
        <p className="hint">Loading…</p>
      )}
    </section>
  )
}

function Schema({ dataset }) {
  const [table, setTable] = useState(dataset.tables?.[0]?.name || "")
  const profile = dataset.profile?.[table]
  const validation = dataset.validation || {}
  const failures = Object.values(validation.rules || {}).flatMap((v) => (v.results || []).map((r) => r))
  return (
    <section className="panel">
      <TablePicker dataset={dataset} table={table} setTable={setTable} />
      <SourceMetadata meta={dataset.tables?.find((t) => t.name === table)?.source_metadata} />
      {failures.length ? (
        <div className="rule-results">
          <h3>Validation</h3>
          {failures.map((r, i) => (
            <p key={i} className={`result ${r.passed ? "ok" : "fail"}`}>
              <strong>{r.passed ? "Passed" : "Failed"}</strong> {r.column} {r.rule} {r.value !== undefined && r.value !== "" ? String(r.value) : ""}
              {r.passed ? "" : ` · ${r.failures} rows`}
            </p>
          ))}
        </div>
      ) : null}
      {profile ? (
        <div className="grid-wrap">
          <table className="grid profile">
            <thead>
              <tr>
                <th>Column</th>
                <th>Type</th>
                <th>Empty</th>
                <th>Distinct</th>
                <th>Range</th>
                <th>Most common</th>
              </tr>
            </thead>
            <tbody>
              {profile.columns.map((c) => (
                <tr key={c.name}>
                  <td>
                    <strong>{c.name}</strong>
                  </td>
                  <td>
                    <code>{c.type}</code>
                  </td>
                  <td>
                    <span className={c.null_ratio > 0.2 ? "warn-text" : ""}>{pct(c.null_ratio)}</span>
                  </td>
                  <td>{c.distinct?.toLocaleString()}</td>
                  <td className="hint">
                    {c.min !== null && c.min !== undefined ? `${c.min} – ${c.max}` : "—"}
                    {c.mean !== null && c.mean !== undefined ? ` · mean ${Number(c.mean).toFixed(2)}` : ""}
                  </td>
                  <td className="examples">
                    {(c.top || []).slice(0, 3).map((t) => (
                      <span key={String(t.value)} className="chip static">
                        {String(t.value)} <small>{t.count}</small>
                      </span>
                    ))}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="hint">No profile for this table.</p>
      )}
    </section>
  )
}

function SourceMetadata({ meta }) {
  if (!meta || (!meta.lines?.length && !meta.summary)) return null
  return (
    <div className="source-meta">
      <h3>Source metadata</h3>
      <p className="hint">
        From the top of {meta.file}, where the table starts on row {meta.table_start_row}. Read by {meta.interpreted_by || "rules"}.
      </p>
      {meta.summary ? <p>{meta.summary}</p> : null}
      <table className="meta-lines">
        <tbody>
          {(meta.lines || []).map((line) => (
            <tr key={line.row}>
              <td className="num">{line.row + 1}</td>
              <td>
                <span className="badge">{(line.role || "other").replace("_", " ")}</span>
              </td>
              <td>{line.key || ""}</td>
              <td>{line.value}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

function DocText({ id }) {
  const [text, setText] = useState(null)
  const [error, setError] = useState("")
  useEffect(() => {
    api
      .text(id)
      .then(setText)
      .catch((err) => setError(err.message))
  }, [id])
  if (error) return <p className="banner">{error}</p>
  if (!text) return <p className="hint">Loading…</p>
  return (
    <section className="panel doc-text">
      {text.pages.length === 0 ? <p className="hint">No text was extracted.</p> : null}
      {text.pages.map((p) => (
        <article key={p.page}>
          <h3>Page {p.page}</h3>
          <pre>{p.text || "(no text)"}</pre>
        </article>
      ))}
    </section>
  )
}

function DocumentDetails({ dataset }) {
  const doc = dataset.document || {}
  const insight = doc.insight || {}
  const props = Object.entries(doc.properties || {}).filter(([, v]) => v !== "" && v !== null)
  return (
    <section className="panel">
      <dl className="props">
        {props.map(([k, v]) => (
          <span key={k} className="prop">
            <dt>{k.replace(/_/g, " ")}</dt>
            <dd>{String(v)}</dd>
          </span>
        ))}
        {insight.language ? (
          <span className="prop">
            <dt>language</dt>
            <dd>{insight.language}</dd>
          </span>
        ) : null}
        <span className="prop">
          <dt>words</dt>
          <dd>{(insight.words || 0).toLocaleString()}</dd>
        </span>
      </dl>
      {insight.summary ? <blockquote className="summary">{insight.summary}</blockquote> : null}
      {insight.keywords?.length ? (
        <p>
          <span className="label">Keywords</span>{" "}
          {insight.keywords.map((k) => (
            <span key={k} className="chip static">
              {k}
            </span>
          ))}
        </p>
      ) : null}
      <Entities entities={insight.entities} />
      <h3>Stored as</h3>
      <p className="hint">
        Raw object <code>{doc.object?.key}</code> ({bytes(doc.object?.size)}) and metadata tables{" "}
        {(dataset.tables || []).map((t) => (
          <code key={t.name}>{t.identifier} </code>
        ))}
      </p>
    </section>
  )
}

function DatasetLinks({ id }) {
  const [links, setLinks] = useState(null)
  const load = useCallback(() => api.datasetLinks(id).then((reply) => setLinks(reply.relationships)), [id])
  useEffect(() => {
    load().catch(() => setLinks([]))
  }, [load])
  if (!links) return <p className="hint">Loading…</p>
  return (
    <section className="panel">
      {links.length === 0 ? <p className="hint">No related datasets found yet. Matching runs after each upload.</p> : null}
      <ul className="link-list">
        {links.map((link) => (
          <LinkRow key={link.id} link={link} onChange={load} />
        ))}
      </ul>
    </section>
  )
}

function Versions({ dataset }) {
  return (
    <section className="panel">
      <ol className="versions">
        {[...(dataset.versions || [])].reverse().map((v) => (
          <li key={v.number} className={v.number === dataset.current_version ? "current" : ""}>
            <div className="version-head">
              <strong>v{v.number}</strong>
              <span className="badge">{v.mode}</span>
              {v.number === dataset.current_version ? <span className="badge ok">current</span> : null}
              <span className="hint">
                {when(v.created_at)} by {v.created_by || "system"}
              </span>
            </div>
            <p className="hint">
              {v.filename ? `${v.filename} · ` : ""}
              {v.size ? `${bytes(v.size)} · ` : ""}
              {v.rows !== undefined ? `${(v.rows || 0).toLocaleString()} rows` : ""}
              {v.sha256 ? (
                <>
                  {" "}
                  · <code title={v.sha256}>{v.sha256.slice(0, 12)}…</code>
                </>
              ) : null}
            </p>
            {v.lineage?.action ? (
              <p className="hint">
                {v.lineage.kind === "append" ? "Rows appended" : "Replaced"} from <a href={`#/datasets/${v.lineage.from_dataset}`}>another dataset</a> (
                <code>{v.lineage.from_table}</code> v{v.lineage.from_version}) by action <code>{v.lineage.action}</code>
              </p>
            ) : null}
            {v.object?.key ? (
              <a className="small-link" href={api.rawUrl(dataset.id, v.number)}>
                Download this version’s original file
              </a>
            ) : null}
          </li>
        ))}
      </ol>
    </section>
  )
}

function UseIt({ dataset }) {
  const origin = window.location.origin
  const table = dataset.tables?.[0]
  return (
    <section className="panel use-it">
      <p className="hint">
        ChartFlow, DocFlow and agents read this dataset with a token from the Access page (api audience for REST, mcp for MCP). The
        storage details below are the shared contract in the ImportFlow manifest.
      </p>
      <h3>REST</h3>
      <pre className="snippet-code">{`curl -H "Authorization: Bearer $IMPORTFLOW_TOKEN" ${origin}/api/contract/datasets/${dataset.id}
curl -H "Authorization: Bearer $IMPORTFLOW_TOKEN" "${origin}/api/datasets/${dataset.id}/preview?rows=100"
curl -H "Authorization: Bearer $IMPORTFLOW_TOKEN" -X POST ${origin}/api/query \\
     -H "Content-Type: application/json" -d '{"sql": "SELECT * FROM ${table?.name || dataset.slug} LIMIT 10"}'`}</pre>
      <h3>MCP</h3>
      <pre className="snippet-code">{`describe_dataset(dataset="${dataset.id}")
${dataset.kind === "unstructured" ? `get_document_text(dataset="${dataset.id}")` : `query_datasets(sql="SELECT * FROM ${table?.name || dataset.slug} LIMIT 10")`}`}</pre>
      <h3>Storage</h3>
      <div className="grid-wrap">
        <table className="grid">
          <thead>
            <tr>
              <th>Table</th>
              <th>Iceberg identifier</th>
              <th>Location</th>
              <th>Snapshot</th>
            </tr>
          </thead>
          <tbody>
            {(dataset.tables || []).map((t) => (
              <tr key={t.name}>
                <td>
                  <code>{t.name}</code>
                  {t.cdw ? <small className="hint"> CDW {t.cdw.table}</small> : null}
                </td>
                <td>
                  <code>{t.identifier}</code>
                </td>
                <td className="examples">
                  <code>{t.location}</code>
                </td>
                <td>
                  <code>{t.snapshot_id ? String(t.snapshot_id) : "—"}</code>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  )
}

function Settings({ dataset, user, admin, onSaved }) {
  const [form, setForm] = useState({ name: dataset.name, description: dataset.description, tags: (dataset.tags || []).join(", "), visibility: dataset.visibility })
  const [share, setShare] = useState({ username: "", role: "viewer" })
  const [error, setError] = useState("")
  const [saved, setSaved] = useState("")
  const owner = admin || dataset.owner === user?.username

  async function run(work, message) {
    setError("")
    setSaved("")
    try {
      await work()
      setSaved(message)
      onSaved()
    } catch (err) {
      setError(err.message)
    }
  }

  return (
    <section className="panel settings">
      {error ? <p className="banner">{error}</p> : null}
      {saved ? <p className="result ok">{saved}</p> : null}
      <form
        onSubmit={(event) => {
          event.preventDefault()
          run(
            () =>
              api.updateDataset(dataset.id, {
                name: form.name,
                description: form.description,
                tags: form.tags.split(",").map((t) => t.trim()).filter(Boolean),
                ...(owner ? { visibility: form.visibility } : {}),
              }),
            "Saved.",
          )
        }}
      >
        <Field label="Name">
          <input value={form.name} onChange={(event) => setForm({ ...form, name: event.target.value })} />
        </Field>
        <Field label="Description">
          <textarea rows={2} value={form.description} onChange={(event) => setForm({ ...form, description: event.target.value })} />
        </Field>
        <Field label="Tags">
          <input value={form.tags} onChange={(event) => setForm({ ...form, tags: event.target.value })} />
        </Field>
        {owner && user?.username ? (
          <Field label="Visibility">
            <select value={form.visibility} onChange={(event) => setForm({ ...form, visibility: event.target.value })}>
              <option value="private">Private: you, people you share with, and admins</option>
              <option value="public">Public: everyone can read it</option>
            </select>
          </Field>
        ) : null}
        <button type="submit">Save</button>
      </form>
      {owner && user?.username ? (
        <>
          <h3>Shared with</h3>
          <ul className="shares">
            {(dataset.shares || []).map((s) => (
              <li key={s.username}>
                <strong>{s.username}</strong> <span className="badge">{s.role}</span>
                <button type="button" className="ghost small" onClick={() => run(() => api.share(dataset.id, s.username, "none"), `Stopped sharing with ${s.username}.`)}>
                  Remove
                </button>
              </li>
            ))}
            {!dataset.shares?.length ? <li className="hint">Nobody yet.</li> : null}
          </ul>
          <form
            className="row inline-form"
            onSubmit={(event) => {
              event.preventDefault()
              run(() => api.share(dataset.id, share.username, share.role), `Shared with ${share.username}.`)
            }}
          >
            <input placeholder="User name" value={share.username} onChange={(event) => setShare({ ...share, username: event.target.value })} aria-label="User name" />
            <select value={share.role} onChange={(event) => setShare({ ...share, role: event.target.value })} aria-label="Role">
              <option value="viewer">Viewer: read and query</option>
              <option value="editor">Editor: also append, replace and answer its questions</option>
            </select>
            <button type="submit" className="secondary" disabled={!share.username}>
              Share
            </button>
          </form>
          <h3>Delete</h3>
          <p className="hint">Removes it from the catalog. With “drop tables”, its Iceberg tables are dropped too. Original files are kept.</p>
          <div className="row">
            <button
              type="button"
              className="danger"
              onClick={() => window.confirm(`Delete ${dataset.name}?`) && api.deleteDataset(dataset.id, false).then(() => (window.location.hash = "#/datasets")).catch((err) => setError(err.message))}
            >
              Delete
            </button>
            <button
              type="button"
              className="danger secondary"
              onClick={() => window.confirm(`Delete ${dataset.name} and drop its tables?`) && api.deleteDataset(dataset.id, true).then(() => (window.location.hash = "#/datasets")).catch((err) => setError(err.message))}
            >
              Delete and drop tables
            </button>
          </div>
        </>
      ) : null}
    </section>
  )
}
