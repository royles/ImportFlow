import { useEffect, useMemo, useRef, useState } from "react"
import { api } from "../api"
import { DataTable, Field, Icon } from "../components"

const AGGREGATES = [
  ["count", "Count of rows"],
  ["sum", "Sum"],
  ["avg", "Average"],
  ["count_distinct", "Count of different values"],
  ["min", "Smallest"],
  ["max", "Largest"],
]
const GRAINS = ["", "day", "week", "month", "quarter", "year"]
const MEASURE_KINDS = { sum: ["numeric"], avg: ["numeric"], min: ["numeric", "temporal"], max: ["numeric", "temporal"] }
const quote = (name) => `"${name.replaceAll('"', '""')}"`

export default function Query() {
  const [tables, setTables] = useState(null)
  const [filter, setFilter] = useState("")
  const [selected, setSelected] = useState("")
  const [error, setError] = useState("")

  useEffect(() => {
    api
      .queryTables()
      .then((reply) => {
        setTables(reply.tables)
        setSelected(reply.tables[0]?.table || "")
      })
      .catch((err) => setError(err.message))
  }, [])

  const shown = useMemo(() => {
    const text = filter.trim().toLowerCase()
    return (tables || []).filter((t) => !text || t.table.toLowerCase().includes(text) || t.dataset.toLowerCase().includes(text))
  }, [tables, filter])
  const table = (tables || []).find((t) => t.table === selected)

  return (
    <main className="workspace wide">
      <div className="section-head">
        <h1>Explore tables</h1>
        <p>See how your data is shaped: the tables and columns, the common values in each column, a sample of rows, and your own questions as a table. Read-only; nothing is charted here.</p>
      </div>
      {error ? <p className="banner">{error}</p> : null}
      {tables && tables.length === 0 ? <p className="panel hint">No tables yet. Upload a file to explore it here.</p> : null}
      {tables?.length ? (
        <div className="query-layout">
          <aside className="panel table-list">
            <h2>Tables</h2>
            <input value={filter} onChange={(event) => setFilter(event.target.value)} placeholder="Find a table" aria-label="Find a table" />
            <ul className="table-cards">
              {shown.map((t) => (
                <li key={t.table}>
                  <button type="button" className={`table-card ${t.table === selected ? "on" : ""}`} onClick={() => setSelected(t.table)}>
                    <Icon name={t.view ? "layers" : t.kind === "unstructured" ? "file" : "table"} size={14} />
                    <span>
                      <strong>{t.table}</strong>
                      <small>
                        {t.dataset} · {t.columns.length} columns{t.rows != null ? ` · ${t.rows.toLocaleString()} rows` : ""}
                      </small>
                    </span>
                  </button>
                </li>
              ))}
              {shown.length === 0 ? <li className="hint">No table matches.</li> : null}
            </ul>
          </aside>
          {table ? (
            <div className="explore-main">
              <TableDetail key={table.table} table={table} />
              <Builder key={`b-${table.table}`} table={table} />
            </div>
          ) : null}
        </div>
      ) : null}
    </main>
  )
}

function TableDetail({ table }) {
  const [preview, setPreview] = useState(null)
  const [values, setValues] = useState(null)
  const [error, setError] = useState("")
  const [busy, setBusy] = useState("")

  async function loadPreview() {
    setBusy("preview")
    setError("")
    try {
      setPreview(await api.query(`SELECT * FROM ${quote(table.table)} LIMIT 25`))
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy("")
    }
  }
  useEffect(() => {
    if (table.columns.length) loadPreview()
  }, [])

  async function loadValues(column) {
    setBusy(column)
    setError("")
    try {
      setValues(await api.columnValues(table.table, column))
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy("")
    }
  }

  return (
    <section className="panel">
      <div className="row-head">
        <div>
          <h2>{table.table}</h2>
          <p className="hint">
            <a href={`#/datasets/${table.dataset_id}`}>{table.dataset}</a>
            {table.rows != null ? ` · ${table.rows.toLocaleString()} rows` : ""} · {table.columns.length} columns
            {table.view ? " · a view over other tables" : ""}
          </p>
        </div>
      </div>
      {table.columns.length ? (
        <div className="columns-list" role="group" aria-label="Columns">
          {table.columns.map((column) => (
            <button key={column.name} type="button" className={`chip ${values?.column === column.name ? "on" : ""}`} onClick={() => loadValues(column.name)} disabled={busy === column.name} title="Show common values">
              {column.name} <small>{column.type}</small>
            </button>
          ))}
        </div>
      ) : null}
      {error ? <p className="banner">{error}</p> : null}
      {values ? (
        <div className="values">
          <p className="hint">
            <strong>{values.column}</strong> ({values.type})
            {values.stats ? ` · ${values.stats.non_null} of ${values.stats.total} filled · from ${String(values.stats.min_value)} to ${String(values.stats.max_value)}` : ""}
          </p>
          <DataTable columns={[{ name: "value" }, { name: "rows" }]} rows={values.values} max={20} />
        </div>
      ) : table.columns.length ? (
        <p className="hint">Choose a column to see its most common values and range.</p>
      ) : null}
      <div className="row">
        <button type="button" className="secondary small" onClick={loadPreview} disabled={busy === "preview"}>
          {busy === "preview" ? "Loading…" : "Reload sample rows"}
        </button>
        {preview ? <span className="hint">{preview.row_count} rows in {preview.elapsed_ms} ms</span> : null}
      </div>
      {preview ? <DataTable columns={preview.columns} rows={preview.rows} max={25} /> : null}
    </section>
  )
}

function Builder({ table }) {
  const columns = table.columns
  const first = (kind) => columns.find((c) => c.kind === kind)
  const [form, setForm] = useState(() => ({ aggregate: "count", measure: "", dimension: (first("temporal") || columns.find((c) => c.kind === "text") || columns[0])?.name || "", grain: first("temporal") ? "month" : "" }))
  const [sql, setSql] = useState(`SELECT *\nFROM ${quote(table.table)}\nLIMIT 100`)
  const [result, setResult] = useState(null)
  const [error, setError] = useState("")
  const [busy, setBusy] = useState(false)
  const turn = useRef(0)

  const dimension = columns.find((c) => c.name === form.dimension)
  const isDate = dimension?.kind === "temporal"
  const kinds = MEASURE_KINDS[form.aggregate]
  const measures = columns.filter((c) => !kinds || kinds.includes(c.kind))

  function change(changes) {
    const next = { ...form, ...changes }
    if (changes.aggregate) {
      const allowed = MEASURE_KINDS[changes.aggregate]
      const fits = !next.measure || !allowed || allowed.includes(columns.find((c) => c.name === next.measure)?.kind)
      if (!fits) next.measure = ""
    }
    setForm(next)
  }

  async function write() {
    setError("")
    try {
      const out = await api.queryBuilder({ table: table.table, ...form, measure: form.aggregate === "count" ? "" : form.measure, grain: isDate ? form.grain : "" })
      setSql(out.sql)
      return out.sql
    } catch (err) {
      setError(err.message)
      return null
    }
  }

  async function run(text) {
    const query = text || sql
    const mine = ++turn.current
    setBusy(true)
    setError("")
    try {
      const out = await api.query(query)
      if (mine === turn.current) setResult(out)
    } catch (err) {
      if (mine === turn.current) {
        setError(err.message)
        setResult(null)
      }
    } finally {
      if (mine === turn.current) setBusy(false)
    }
  }

  async function writeAndRun() {
    const text = await write()
    if (text) run(text)
  }

  if (!columns.length) return null
  return (
    <section className="panel">
      <h2>Ask a question</h2>
      <p className="hint">Pick what to count or total and how to group it, or write the SQL yourself. Results are shown as a table.</p>
      <div className="split">
        <Field label="Measure">
          <select value={form.aggregate} onChange={(event) => change({ aggregate: event.target.value })}>
            {AGGREGATES.map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </Field>
        <Field label="of column" hint={kinds ? `Only ${kinds.join(" or ")} columns fit.` : ""}>
          <select value={form.measure} onChange={(event) => change({ measure: event.target.value })} disabled={form.aggregate === "count"}>
            <option value="">(rows)</option>
            {measures.map((c) => (
              <option key={c.name} value={c.name}>
                {c.name} ({c.type})
              </option>
            ))}
          </select>
        </Field>
        <Field label="Grouped by">
          <select value={form.dimension} onChange={(event) => change({ dimension: event.target.value })}>
            <option value="">(nothing)</option>
            {columns.map((c) => (
              <option key={c.name} value={c.name}>
                {c.name}
              </option>
            ))}
          </select>
        </Field>
        <Field label="Date grain">
          <select value={isDate ? form.grain : ""} onChange={(event) => change({ grain: event.target.value })} disabled={!isDate}>
            {GRAINS.map((grain) => (
              <option key={grain} value={grain}>
                {grain || "(none)"}
              </option>
            ))}
          </select>
        </Field>
      </div>
      <div className="row">
        <button type="button" onClick={writeAndRun} disabled={busy}>
          {busy ? "Running…" : "Write SQL and run"}
        </button>
        <button type="button" className="secondary" onClick={write}>
          Write SQL only
        </button>
      </div>
      <Field label="SQL (DuckDB)" hint="Edit freely, then run: one SELECT over any table you can see. Ctrl/⌘ + Enter runs it.">
        <textarea
          className="sql-box"
          rows={7}
          value={sql}
          spellCheck={false}
          onChange={(event) => setSql(event.target.value)}
          onKeyDown={(event) => (event.key === "Enter" && (event.metaKey || event.ctrlKey) ? run() : null)}
        />
      </Field>
      <div className="row">
        <button type="button" className="secondary" onClick={() => run()} disabled={busy || !sql.trim()}>
          Run SQL
        </button>
      </div>
      {error ? <p className="banner">{error}</p> : null}
      {result ? (
        <>
          <p className="hint">
            {result.row_count} rows in {result.elapsed_ms} ms{result.limited ? " (limited)" : ""}
          </p>
          <DataTable columns={result.columns} rows={result.rows} max={1000} />
        </>
      ) : null}
    </section>
  )
}
