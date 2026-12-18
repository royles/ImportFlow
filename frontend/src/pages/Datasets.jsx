import { useEffect, useState } from "react"
import { api } from "../api"
import { Icon, KindBadge, SharingBadge, when } from "../components"

export default function Datasets({ kind, user }) {
  const [items, setItems] = useState(null)
  const [search, setSearch] = useState("")
  const [error, setError] = useState("")
  const documents = kind === "unstructured"

  useEffect(() => {
    const timer = setTimeout(() => {
      api
        .datasets({ kind, search })
        .then((reply) => setItems(reply.datasets))
        .catch((err) => setError(err.message))
    }, 200)
    return () => clearTimeout(timer)
  }, [kind, search])

  return (
    <main className="workspace wide">
      <div className="section-head row-head">
        <div>
          <h1>{documents ? "Documents" : "Datasets"}</h1>
          <p>
            {documents
              ? "PDFs and other documents, kept as raw objects with their text, entities and pages in linked Iceberg tables."
              : "Tables stored as Iceberg in the warehouse. Each save is a version; ChartFlow and DocFlow read them through the API or MCP."}
          </p>
        </div>
        <a className="button" href="#/upload">
          <Icon name="upload" size={14} /> Upload
        </a>
      </div>
      <div className="toolbar">
        <span className="search">
          <Icon name="search" size={14} />
          <input value={search} onChange={(event) => setSearch(event.target.value)} placeholder={`Search ${documents ? "documents" : "datasets"}…`} aria-label="Search" />
        </span>
      </div>
      {error ? <p className="banner">{error}</p> : null}
      {items && items.length === 0 ? (
        <div className="empty-state">
          <h2>{search ? "Nothing matches" : `No ${documents ? "documents" : "datasets"} yet`}</h2>
          <p>
            <a href="#/upload">Upload a file</a> to get started.
          </p>
        </div>
      ) : null}
      {items?.length ? (
        <div className="grid-wrap">
          <table className="grid catalog">
            <thead>
              <tr>
                <th>Name</th>
                <th>Kind</th>
                <th>{documents ? "Pages" : "Rows"}</th>
                <th>Version</th>
                <th>Links</th>
                <th>Access</th>
                <th>Updated</th>
              </tr>
            </thead>
            <tbody>
              {items.map((d) => (
                <tr key={d.id}>
                  <td>
                    <a href={`#/datasets/${d.id}`} className="ds-name">
                      <Icon name={documents ? "file" : d.origin === "view" ? "layers" : "table"} size={14} />
                      {d.name}
                    </a>
                    <small className="hint">
                      {d.filename || d.slug}
                      {d.tables?.length > 1 && !documents ? ` · ${d.tables.length} tables` : ""}
                    </small>
                    {d.document?.needs_ocr ? <span className="badge warn">Needs OCR</span> : null}
                  </td>
                  <td>
                    <KindBadge kind={d.origin === "view" ? "view" : d.kind} />
                    <small className="hint"> {d.format}</small>
                  </td>
                  <td>{documents ? d.document?.properties?.page_count ?? "—" : (d.rows ?? 0).toLocaleString()}</td>
                  <td>v{d.current_version}</td>
                  <td>{d.links ? <span className="badge">{d.links}</span> : <span className="hint">—</span>}</td>
                  <td>
                    <SharingBadge item={d} me={user?.username} />
                  </td>
                  <td className="hint">{when(d.updated_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
    </main>
  )
}
