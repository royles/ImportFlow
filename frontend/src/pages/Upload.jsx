import { useEffect, useRef, useState } from "react"
import { api, uploadFile } from "../api"
import { bytes, Confidence, DataTable, Field, Icon, KindBadge, pct, Sharing } from "../components"
import Interpretation from "./Interpretation"

const STEPS = ["Detected", "Columns & rules", "Save"]

export default function Upload({ meta, user, welcome }) {
  const [items, setItems] = useState([])
  const [selected, setSelected] = useState(null)
  const [dragging, setDragging] = useState(false)
  const input = useRef(null)
  const queue = useRef(Promise.resolve())

  const patch = (key, change) => setItems((list) => list.map((item) => (item.key === key ? { ...item, ...(typeof change === "function" ? change(item) : change) } : item)))

  function add(files) {
    const added = Array.from(files).map((file) => ({ key: `${file.name}-${file.size}-${Math.random()}`, file, status: "waiting", sent: 0 }))
    if (!added.length) return
    setItems((list) => [...list, ...added])
    setSelected((current) => current || added[0].key)
    for (const item of added) {
      queue.current = queue.current.then(() => send(item))
    }
  }

  async function send(item) {
    const limit = meta?.max_upload_bytes
    if (limit && item.file.size > limit) {
      patch(item.key, { status: "error", error: `This file is ${bytes(item.file.size)}; the limit is ${bytes(limit)}.` })
      return
    }
    if (item.file.size === 0) {
      patch(item.key, { status: "error", error: "This file is empty." })
      return
    }
    patch(item.key, { status: "uploading" })
    try {
      const upload = await uploadFile(item.file, { onProgress: (sent) => patch(item.key, { sent }) })
      patch(item.key, { status: "analysed", upload, plan: planFrom(upload.analysis) })
    } catch (err) {
      patch(item.key, { status: "error", error: err.message })
    }
  }

  const active = items.find((item) => item.key === selected)
  const accept = meta?.extensions?.join(",")

  return (
    <main className="workspace wide upload-page">
      <div className="section-head">
        <h1>{welcome ? "Welcome to ImportFlow" : "Upload data"}</h1>
        <p>
          Drop spreadsheets, CSV files or PDFs. Tables are stored as Iceberg tables in the warehouse; documents are kept as raw
          objects in the lakehouse with their extracted details as linked tables. ChartFlow and DocFlow can read both.
        </p>
      </div>
      <div
        className={`dropzone ${dragging ? "dragging" : ""}`}
        onDragOver={(event) => {
          event.preventDefault()
          setDragging(true)
        }}
        onDragLeave={() => setDragging(false)}
        onDrop={(event) => {
          event.preventDefault()
          setDragging(false)
          add(event.dataTransfer.files)
        }}
        onClick={() => input.current?.click()}
        role="button"
        tabIndex={0}
        onKeyDown={(event) => (event.key === "Enter" || event.key === " " ? input.current?.click() : null)}
      >
        <Icon name="upload" size={28} />
        <strong>Drag files here, or click to choose</strong>
        <span className="hint">
          {meta ? `Up to ${bytes(meta.max_upload_bytes)} each. Sent in ${bytes(meta.chunk_bytes)} chunks and checked with SHA-256.` : null}
        </span>
        <span className="formats">
          {(meta?.formats || []).map((f) => (
            <span key={f.name} className={`chip static kind-${f.kind}`} title={f.extensions.join(" ")}>
              {f.label}
            </span>
          ))}
        </span>
        <input ref={input} type="file" multiple hidden accept={accept} onChange={(event) => add(event.target.files)} />
      </div>

      {items.length ? (
        <div className="upload-layout">
          <ul className="upload-queue" aria-label="Files">
            {items.map((item) => (
              <li key={item.key}>
                <button type="button" className={`queue-item ${item.key === selected ? "active" : ""} ${item.status}`} onClick={() => setSelected(item.key)}>
                  <span className="queue-name">
                    <Icon name={item.upload?.analysis?.kind === "unstructured" ? "file" : "table"} size={14} />
                    {item.file.name}
                  </span>
                  <span className="queue-state">{statusText(item)}</span>
                  {item.status === "uploading" ? (
                    <span className="meter">
                      <span style={{ width: pct(item.sent / item.file.size) }} />
                    </span>
                  ) : null}
                </button>
              </li>
            ))}
          </ul>
          {active ? <Review key={active.key} item={active} meta={meta} user={user} onPatch={(change) => patch(active.key, change)} /> : null}
        </div>
      ) : (
        <ol className="how-it-works">
          <li>
            <strong>Upload</strong>
            <span>Large files are sent in chunks and verified; nothing is executed or rendered.</span>
          </li>
          <li>
            <strong>Check</strong>
            <span>ImportFlow detects the format, header row and column types. Change anything before saving.</span>
          </li>
          <li>
            <strong>Save</strong>
            <span>Create a dataset, replace one, or append to one. Every save is a version you can go back to.</span>
          </li>
          <li>
            <strong>Link</strong>
            <span>In the background, ImportFlow finds joins, duplicates and documents that mention your tables.</span>
          </li>
        </ol>
      )}
    </main>
  )
}

function statusText(item) {
  if (item.status === "waiting") return "Waiting"
  if (item.status === "uploading" && item.sent >= item.file.size) return "Reading the file…"
  if (item.status === "uploading") return `Uploading ${pct(item.sent / item.file.size)} of ${bytes(item.file.size)}`
  if (item.status === "analysed") return `${item.upload.analysis.classification.label} · ready to review`
  if (item.status === "saving") return "Saving…"
  if (item.status === "saved") return `Saved as ${item.result.dataset.name}`
  return item.error || "Failed"
}

function planFrom(analysis) {
  return {
    sheets: (analysis.sheets || []).map((sheet) => ({ ...sheet, columns: sheet.columns.map((c) => ({ ...c })), rules: [] })),
    name: analysis.suggestions?.name || "",
    description: analysis.suggestions?.description || "",
    suggested: analysis.suggestions?.description || "",
    tags: (analysis.suggestions?.tags || []).join(", "),
    suggestedTags: (analysis.suggestions?.tags || []).join(", "),
    visibility: "private",
    mode: "create",
    dataset_id: "",
    warehouse_id: "",
    lakehouse_id: "",
    keep_raw: true,
    on_validation_fail: "keep",
  }
}

function Review({ item, meta, user, onPatch }) {
  const [step, setStep] = useState(0)
  const [error, setError] = useState("")
  const [busy, setBusy] = useState(false)
  if (item.status === "error") return <section className="panel review-panel"><p className="banner">{item.error}</p></section>
  if (item.status === "waiting" || item.status === "uploading") {
    return (
      <section className="panel review-panel">
        <h2>{item.file.name}</h2>
        <p className="hint">{statusText(item)}</p>
        <div className="meter big">
          <span style={{ width: pct(item.sent / item.file.size) }} />
        </div>
      </section>
    )
  }
  if (item.status === "saved") return <Saved item={item} />

  const analysis = item.upload.analysis
  const plan = item.plan
  const structured = analysis.kind === "structured"
  const setPlan = (change) => onPatch((current) => ({ plan: { ...current.plan, ...change } }))

  async function redetect(options) {
    setBusy(true)
    setError("")
    try {
      const upload = await api.analyse(item.upload.id, { ...(analysis.options || {}), ...options })
      onPatch((current) => {
        const fresh = planFrom(upload.analysis)
        const edited = current.plan.description !== current.plan.suggested
        const tagsEdited = current.plan.tags !== current.plan.suggestedTags
        return { upload, plan: { ...fresh, name: current.plan.name, description: edited ? current.plan.description : fresh.description, tags: tagsEdited ? current.plan.tags : fresh.tags } }
      })
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy(false)
    }
  }

  async function save() {
    setBusy(true)
    setError("")
    onPatch({ status: "saving" })
    try {
      const payload = {
        name: plan.name,
        description: plan.description,
        tags: plan.tags.split(",").map((t) => t.trim()).filter(Boolean),
        visibility: plan.visibility,
        mode: plan.mode,
        dataset_id: plan.mode === "create" ? undefined : plan.dataset_id,
        warehouse_id: plan.warehouse_id || undefined,
        lakehouse_id: plan.lakehouse_id || undefined,
        keep_raw: plan.keep_raw,
        on_validation_fail: plan.on_validation_fail,
        sheets: plan.sheets.map((s) => ({ name: s.name, include: s.include, columns: s.columns, rules: s.rules.filter((r) => r.column && r.rule) })),
      }
      const result = await api.commit(item.upload.id, payload)
      onPatch({ status: "saved", result })
      window.dispatchEvent(new Event("importflow:changed"))
    } catch (err) {
      onPatch({ status: "analysed" })
      setError(err.message)
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="panel review-panel">
      <div className="review-head">
        <div>
          <h2>{item.file.name}</h2>
          <p className="hint">
            {bytes(item.file.size)} · SHA-256 <code title={item.upload.sha256}>{item.upload.sha256.slice(0, 12)}…</code>
          </p>
        </div>
        <KindBadge kind={analysis.kind} />
      </div>
      <ol className="stepper">
        {STEPS.map((label, index) =>
          !structured && index === 1 ? null : (
            <li key={label} className={index === step ? "current" : index < step ? "done" : ""}>
              <button type="button" className="ghost" onClick={() => setStep(index)}>
                <span className="num">{index < step ? <Icon name="check" size={12} /> : index + 1}</span>
                {label}
              </button>
            </li>
          ),
        )}
      </ol>
      {error ? <p className="banner">{error}</p> : null}
      {step === 0 ? <Detected analysis={analysis} plan={plan} setPlan={setPlan} busy={busy} onRedetect={redetect} /> : null}
      {step === 1 && structured ? <Columns plan={plan} setPlan={setPlan} meta={meta} /> : null}
      {step === 2 ? <SaveStep analysis={analysis} plan={plan} setPlan={setPlan} user={user} /> : null}
      <div className="wizard-foot">
        {step > 0 ? (
          <button type="button" className="secondary" onClick={() => setStep(step === 2 && !structured ? 0 : step - 1)}>
            Back
          </button>
        ) : (
          <span />
        )}
        {step < 2 ? (
          <button type="button" onClick={() => setStep(step === 0 && !structured ? 2 : step + 1)} disabled={busy}>
            Next
          </button>
        ) : (
          <button type="button" onClick={save} disabled={busy || !plan.name.trim() || (plan.mode !== "create" && !plan.dataset_id)}>
            {busy ? "Saving…" : plan.mode === "create" ? "Save dataset" : plan.mode === "append" ? "Append rows" : "Replace data"}
          </button>
        )}
      </div>
    </section>
  )
}

function Detected({ analysis, plan, setPlan, busy, onRedetect }) {
  const c = analysis.classification
  const structured = analysis.kind === "structured"
  const delimited = analysis.format === "delimited"
  const [delimiter, setDelimiter] = useState(analysis.options?.delimiter || "")
  const identical = analysis.suggestions?.identical || []
  const targets = analysis.suggestions?.append_targets || []
  const [ai, setAi] = useState(null)
  useEffect(() => {
    api
      .aiStatus()
      .then((status) => setAi(status.purposes?.table_structure || null))
      .catch(() => setAi(null))
  }, [])
  const useAi = analysis.options?.use_ai !== false

  function setHeader(sheet, value) {
    const row = Number(value) - 1
    if (delimited) onRedetect({ header_row: row })
    else onRedetect({ header_rows: { ...(analysis.options?.header_rows || {}), [sheet.name]: row } })
  }

  return (
    <div className="step-body">
      <div className={`classify ${c.ambiguous ? "ambiguous" : ""}`}>
        <div>
          <strong>{c.label}</strong>
          <span className="hint">
            {structured ? "Structured: stored as Iceberg tables in the warehouse." : "Unstructured: raw object in the lakehouse plus extracted metadata tables."}
          </span>
          <ul className="reasons">
            {c.reasons.map((reason) => (
              <li key={reason}>{reason}</li>
            ))}
          </ul>
        </div>
        <Confidence value={c.confidence} />
      </div>
      {c.alternatives?.length ? (
        <p className="alternatives">
          <span className="hint">Not right? Read it as</span>
          {c.alternatives.map((alt) => (
            <button key={alt.format} type="button" className="chip" disabled={busy} onClick={() => onRedetect({ format: alt.format, kind: alt.kind })}>
              {alt.label} <small>{pct(alt.confidence)}</small>
            </button>
          ))}
        </p>
      ) : null}
      {c.ambiguous ? <p className="notice">The format is not certain. It is saved as detected and a question is added to the review inbox.</p> : null}
      {identical.length ? (
        <p className="notice">
          This exact file was already saved as{" "}
          {identical.map((d, i) => (
            <span key={d.id}>
              {i ? ", " : ""}
              <a href={`#/datasets/${d.id}`}>{d.name}</a>
            </span>
          ))}
          . You can still save it again.
        </p>
      ) : null}
      {targets.length && plan.mode === "create" && structured ? (
        <div className="notice suggestion">
          <span>
            There is already a dataset called <strong>{targets[0].name}</strong>. Add these rows to it, or replace it, instead of making a new one?
          </span>
          <button type="button" className="small secondary" onClick={() => setPlan({ mode: "append", dataset_id: targets[0].id })}>
            Append to {targets[0].name}
          </button>
        </div>
      ) : null}

      {structured ? (
        <>
          {delimited ? (
            <div className="row inline-form">
              <Field label="Delimiter" hint="Blank to detect. Use \t for tabs.">
                <input value={delimiter} maxLength={2} onChange={(event) => setDelimiter(event.target.value)} />
              </Field>
              <button type="button" className="secondary" disabled={busy} onClick={() => onRedetect({ delimiter: delimiter === "\\t" ? "\t" : delimiter })}>
                Read again
              </button>
            </div>
          ) : null}
          {ai?.enabled ? (
            <label className="check ai-toggle" title={ai.sends}>
              <input type="checkbox" checked={useAi} disabled={busy} onChange={() => onRedetect({ use_ai: !useAi })} />
              <span>
                Let <strong>{ai.model}</strong> read the top of the file <small className="hint">Sends: {ai.sends}</small>
              </span>
            </label>
          ) : null}
          <h3>{plan.sheets.length > 1 ? `${plan.sheets.length} sheets` : "Table"}</h3>
          <ul className="sheets">
            {plan.sheets.map((sheet, index) => (
              <li key={sheet.name} className={sheet.include ? "" : "off"}>
                <label className="check">
                  <input
                    type="checkbox"
                    checked={sheet.include}
                    onChange={() => setPlan({ sheets: plan.sheets.map((s, i) => (i === index ? { ...s, include: !s.include } : s)) })}
                  />
                  <strong>{sheet.name}</strong>
                </label>
                <span className="hint">
                  {sheet.rows.toLocaleString()} rows · {sheet.columns.length} columns
                  {sheet.truncated ? " · truncated" : ""}
                </span>
                <label className="header-row">
                  Header row
                  <input
                    type="number"
                    min={0}
                    max={60}
                    defaultValue={sheet.header_row + 1}
                    disabled={busy}
                    onBlur={(event) => Number(event.target.value) !== sheet.header_row + 1 && setHeader(sheet, event.target.value)}
                    title="0 means the sheet has no header row"
                  />
                  <Confidence value={sheet.header_confidence} />
                </label>
                {sheet.notes?.length ? <span className="hint">{sheet.notes.join(" ")}</span> : null}
                {sheet.interpretation ? <Interpretation info={sheet.interpretation} ai={ai} busy={busy} onAgain={() => onRedetect({ reinterpret: true })} /> : null}
              </li>
            ))}
          </ul>
        </>
      ) : (
        <DocumentSummary doc={analysis.document} />
      )}
    </div>
  )
}

function DocumentSummary({ doc }) {
  if (!doc) return null
  const props = doc.properties || {}
  return (
    <div className="doc-summary">
      {doc.needs_ocr ? (
        <p className="notice">
          This looks like a scanned document{doc.scanned_pages?.length ? ` (pages ${doc.scanned_pages.join(", ")})` : ""}: it has little or no
          text. It is stored and flagged as needing OCR; text search and mention matching will not find it yet.
        </p>
      ) : null}
      {doc.status !== "complete" ? <p className="notice">Extraction: {doc.status}. {doc.error}</p> : null}
      <dl className="props">
        {props.title ? (
          <>
            <dt>Title</dt>
            <dd>{props.title}</dd>
          </>
        ) : null}
        {props.author ? (
          <>
            <dt>Author</dt>
            <dd>{props.author}</dd>
          </>
        ) : null}
        {props.page_count ? (
          <>
            <dt>Pages</dt>
            <dd>{props.page_count}</dd>
          </>
        ) : null}
        {doc.language ? (
          <>
            <dt>Language</dt>
            <dd>{doc.language}</dd>
          </>
        ) : null}
        <dt>Words</dt>
        <dd>{(doc.words || 0).toLocaleString()}</dd>
      </dl>
      {doc.summary ? <blockquote className="summary">{doc.summary}</blockquote> : null}
      <Entities entities={doc.entities} />
      {doc.notes?.length ? <p className="hint">{doc.notes.join(" ")}</p> : null}
    </div>
  )
}

export function Entities({ entities }) {
  const kinds = Object.entries(entities || {}).filter(([, values]) => values.length)
  if (!kinds.length) return null
  return (
    <div className="entities">
      {kinds.map(([kind, values]) => (
        <p key={kind}>
          <span className="label">{kind}</span>
          {values.slice(0, 12).map((v) => (
            <span key={v} className="chip static">
              {v}
            </span>
          ))}
        </p>
      ))}
    </div>
  )
}

function Columns({ plan, setPlan, meta }) {
  const included = plan.sheets.map((s, i) => [s, i]).filter(([s]) => s.include)
  const [tab, setTab] = useState(included[0]?.[1] ?? 0)
  const sheet = plan.sheets[tab]
  if (!sheet) return <p className="hint">Choose at least one sheet in the first step.</p>
  const updateSheet = (change) => setPlan({ sheets: plan.sheets.map((s, i) => (i === tab ? { ...s, ...change } : s)) })
  const updateColumn = (index, change) => updateSheet({ columns: sheet.columns.map((c, i) => (i === index ? { ...c, ...change } : c)) })
  const names = sheet.columns.filter((c) => c.include).map((c) => c.name)

  return (
    <div className="step-body">
      {included.length > 1 ? (
        <div className="tabs" role="tablist">
          {included.map(([s, i]) => (
            <button key={s.name} type="button" role="tab" aria-selected={i === tab} className={i === tab ? "on" : ""} onClick={() => setTab(i)}>
              {s.name}
            </button>
          ))}
        </div>
      ) : null}
      <div className="grid-wrap">
        <table className="grid columns-table">
          <thead>
            <tr>
              <th>Keep</th>
              <th>Column</th>
              <th>Type</th>
              <th>Format</th>
              <th>Confidence</th>
              <th>Examples</th>
            </tr>
          </thead>
          <tbody>
            {sheet.columns.map((col, index) => (
              <tr key={col.source} className={col.include ? "" : "off"}>
                <td>
                  <input type="checkbox" checked={col.include} onChange={() => updateColumn(index, { include: !col.include })} aria-label={`Keep ${col.name}`} />
                </td>
                <td>
                  <input className="cell-input" value={col.name} onChange={(event) => updateColumn(index, { name: event.target.value })} aria-label="Column name" />
                  {col.label && col.label !== col.name ? <small className="hint">from “{col.label}”</small> : null}
                </td>
                <td>
                  <select value={col.type} onChange={(event) => updateColumn(index, { type: event.target.value })} aria-label="Type">
                    {(meta?.types || [col.type]).map((t) => (
                      <option key={t}>{t}</option>
                    ))}
                  </select>
                  {col.mismatches ? <small className="warn-text">{col.mismatches} values won’t convert</small> : null}
                </td>
                <td>
                  {["DATE", "TIMESTAMP"].includes(col.type) ? (
                    <input className="cell-input narrow" value={col.format || ""} placeholder="auto" onChange={(event) => updateColumn(index, { format: event.target.value })} aria-label="Format" />
                  ) : (
                    <span className="hint">—</span>
                  )}
                </td>
                <td>
                  <Confidence value={col.confidence} />
                </td>
                <td className="examples">{(col.examples || []).slice(0, 3).join(", ")}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <Rules sheet={sheet} names={names} rules={meta?.rules || []} onChange={(rules) => updateSheet({ rules })} />
      <h3>Preview</h3>
      <DataTable columns={sheet.columns.map((c) => c.name)} rows={sheet.preview || []} max={20} />
    </div>
  )
}

function Rules({ sheet, names, rules, onChange }) {
  const list = sheet.rules || []
  const set = (index, change) => onChange(list.map((r, i) => (i === index ? { ...r, ...change } : r)))
  return (
    <div className="rules">
      <h3>Validation rules</h3>
      <p className="hint">Checked against every row when you save. Choose on the Save step whether failures stop the save.</p>
      {list.map((rule, index) => (
        <div key={index} className="rule-row">
          <select value={rule.column} onChange={(event) => set(index, { column: event.target.value })} aria-label="Column">
            <option value="">Column…</option>
            {names.map((n) => (
              <option key={n}>{n}</option>
            ))}
          </select>
          <select value={rule.rule} onChange={(event) => set(index, { rule: event.target.value })} aria-label="Rule">
            {rules.map((r) => (
              <option key={r}>{r}</option>
            ))}
          </select>
          {["min", "max", "allowed", "pattern"].includes(rule.rule) ? (
            <input
              value={rule.value ?? ""}
              placeholder={rule.rule === "allowed" ? "a, b, c" : rule.rule === "pattern" ? "regular expression" : "value"}
              onChange={(event) => set(index, { value: rule.rule === "allowed" ? event.target.value.split(",").map((v) => v.trim()) : event.target.value })}
              aria-label="Value"
            />
          ) : (
            <span />
          )}
          <button type="button" className="ghost icon" onClick={() => onChange(list.filter((_, i) => i !== index))} aria-label="Remove rule">
            <Icon name="close" size={14} />
          </button>
        </div>
      ))}
      <button type="button" className="secondary small" onClick={() => onChange([...list, { column: names[0] || "", rule: rules[0] || "required", value: "" }])}>
        <Icon name="plus" size={14} /> Add rule
      </button>
    </div>
  )
}

function SaveStep({ analysis, plan, setPlan, user }) {
  const [targets, setTargets] = useState([])
  const [choices, setChoices] = useState(null)
  const structured = analysis.kind === "structured"

  useEffect(() => {
    api
      .datasets({ kind: analysis.kind })
      .then((reply) => setTargets(reply.datasets.filter((d) => d.can_edit && d.origin !== "view")))
      .catch(() => {})
    api.choices().then(setChoices).catch(() => {})
  }, [analysis.kind])

  const sinks = structured ? choices?.warehouse || [] : choices?.lakehouse || []
  return (
    <div className="step-body">
      <fieldset className="modes">
        <legend>What should this file do?</legend>
        {[
          ["create", "Create a new dataset", "A new dataset with its own history."],
          ["append", "Append to a dataset", "Add these rows to an existing dataset as a new version."],
          ["replace", "Replace a dataset", "Make this file the dataset’s new version. Earlier versions stay in its history."],
        ].map(([value, label, help]) =>
          !structured && value === "append" ? null : (
            <label key={value} className={`mode-card ${plan.mode === value ? "on" : ""}`}>
              <input type="radio" name="mode" value={value} checked={plan.mode === value} onChange={() => setPlan({ mode: value })} />
              <strong>{label}</strong>
              <span className="hint">{help}</span>
            </label>
          ),
        )}
      </fieldset>
      {plan.mode !== "create" ? (
        <Field label="Dataset">
          <select value={plan.dataset_id} onChange={(event) => setPlan({ dataset_id: event.target.value })}>
            <option value="">Choose…</option>
            {targets.map((d) => (
              <option key={d.id} value={d.id}>
                {d.name} ({d.rows?.toLocaleString()} rows, v{d.current_version})
              </option>
            ))}
          </select>
        </Field>
      ) : (
        <>
          <Field label="Name">
            <input value={plan.name} onChange={(event) => setPlan({ name: event.target.value })} maxLength={120} />
          </Field>
          <Field label="Description" hint="Helps people and agents in ChartFlow and DocFlow find it.">
            <textarea rows={2} placeholder="Optional" value={plan.description} onChange={(event) => setPlan({ description: event.target.value })} maxLength={2000} />
          </Field>
          <Field label="Tags" hint={plan.suggestedTags && plan.tags === plan.suggestedTags ? "Suggested from the file. Comma-separated; edit freely." : "Comma-separated."}>
            <input value={plan.tags} onChange={(event) => setPlan({ tags: event.target.value })} />
          </Field>
          {user?.username ? <Sharing value={plan.visibility} onChange={(visibility) => setPlan({ visibility })} noun="dataset" /> : null}
        </>
      )}
      <details className="advanced">
        <summary>Storage and checks</summary>
        {sinks.length > 1 ? (
          <Field label={structured ? "Warehouse" : "Lakehouse"} hint="Connections an admin made available.">
            <select
              value={structured ? plan.warehouse_id : plan.lakehouse_id}
              onChange={(event) => setPlan(structured ? { warehouse_id: event.target.value } : { lakehouse_id: event.target.value })}
            >
              <option value="">Default</option>
              {sinks.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.name}
                </option>
              ))}
            </select>
          </Field>
        ) : (
          <p className="hint">Stored in {sinks[0]?.name || "the default " + (structured ? "warehouse" : "lakehouse")}.</p>
        )}
        {structured ? (
          <>
            <label className="check">
              <input type="checkbox" checked={plan.keep_raw} onChange={() => setPlan({ keep_raw: !plan.keep_raw })} />
              Keep the original file in the lakehouse
            </label>
            <label className="check">
              <input
                type="checkbox"
                checked={plan.on_validation_fail === "reject"}
                onChange={() => setPlan({ on_validation_fail: plan.on_validation_fail === "reject" ? "keep" : "reject" })}
              />
              Don’t save if a validation rule fails
            </label>
          </>
        ) : null}
      </details>
    </div>
  )
}

function Saved({ item }) {
  const { dataset, validation, conversion_failures: failures } = item.result
  const failed = Object.entries(validation || {}).flatMap(([sheet, v]) => (v.results || []).filter((r) => !r.passed).map((r) => ({ sheet, ...r })))
  const unconverted = Object.entries(failures || {}).flatMap(([sheet, cols]) => Object.entries(cols).map(([col, n]) => `${sheet}.${col}: ${n}`))
  return (
    <section className="panel review-panel saved-panel">
      <p className="result ok">
        <Icon name="check" /> <strong>Saved {dataset.name}</strong> · version {item.result.version} · {dataset.rows?.toLocaleString()} rows
      </p>
      {failed.length ? (
        <p className="notice">
          Some rules failed: {failed.map((r) => `${r.column} ${r.rule} (${r.failures} rows)`).join("; ")}. The data was saved; fix it and upload a new version.
        </p>
      ) : null}
      {unconverted.length ? <p className="notice">Values that could not be converted were left empty: {unconverted.join("; ")}.</p> : null}
      <p className="hint">ImportFlow is now looking for related datasets in the background. Anything it is unsure about goes to the review inbox.</p>
      <div className="row">
        <a className="button" href={`#/datasets/${dataset.id}`}>
          Open dataset
        </a>
        <a className="button secondary" href="#/inbox">
          Review inbox
        </a>
      </div>
    </section>
  )
}
