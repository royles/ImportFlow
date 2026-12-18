import { useEffect, useState } from "react"
import { api } from "../api"
import { DataTable, Icon } from "../components"

export default function Query() {
  const [tables, setTables] = useState([])
  const [sql, setSql] = useState("")
  const [result, setResult] = useState(null)
  const [error, setError] = useState("")
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    api
      .queryTables()
      .then((reply) => {
        setTables(reply.tables)
        if (reply.tables[0]) setSql(`SELECT *\nFROM ${reply.tables[0].table}\nLIMIT 100`)
      })
      .catch((err) => setError(err.message))
  }, [])

  async function run(event) {
    event?.preventDefault()
    setBusy(true)
    setError("")
    try {
      setResult(await api.query(sql))
    } catch (err) {
      setError(err.message)
      setResult(null)
    } finally {
      setBusy(false)
    }
  }

  return (
    <main className="workspace wide">
      <div className="section-head">
        <h1>Query</h1>
        <p>Read-only SQL (DuckDB) over every table you can see. One SELECT at a time; files, settings and other databases are out of reach.</p>
      </div>
      <div className="query-layout">
        <aside className="panel table-list">
          <h2>Tables</h2>
          {tables.length === 0 ? <p className="hint">No tables yet.</p> : null}
          <ul>
            {tables.map((t) => (
              <li key={t.table}>
                <details>
                  <summary>
                    <Icon name={t.view ? "layers" : t.kind === "unstructured" ? "file" : "table"} size={13} />
                    <code>{t.table}</code>
                  </summary>
                  <ul className="cols">
                    {t.columns.map((c) => (
                      <li key={c.name}>
                        <button type="button" className="ghost small" onClick={() => setSql((s) => `${s}${s.endsWith(" ") || s.endsWith("\n") ? "" : " "}${c.name}`)}>
                          {c.name}
                        </button>
                        <small>{c.type}</small>
                      </li>
                    ))}
                  </ul>
                  <button type="button" className="small secondary" onClick={() => setSql(`SELECT *\nFROM ${t.table}\nLIMIT 100`)}>
                    Select all
                  </button>
                </details>
              </li>
            ))}
          </ul>
        </aside>
        <section className="panel query-main">
          <form onSubmit={run}>
            <textarea
              className="sql"
              rows={8}
              value={sql}
              spellCheck={false}
              onChange={(event) => setSql(event.target.value)}
              onKeyDown={(event) => (event.key === "Enter" && (event.metaKey || event.ctrlKey) ? run(event) : null)}
              aria-label="SQL"
            />
            <div className="row">
              <button type="submit" disabled={busy || !sql.trim()}>
                {busy ? "Running…" : "Run"}
              </button>
              <span className="hint">Ctrl/⌘ + Enter</span>
            </div>
          </form>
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
      </div>
    </main>
  )
}
