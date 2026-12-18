import { useEffect, useState } from "react"
import { api } from "../api"
import { Icon, when } from "../components"

const PAGE = 50

export default function Audit() {
  const [data, setData] = useState(null)
  const [action, setAction] = useState("")
  const [offset, setOffset] = useState(0)
  const [open, setOpen] = useState(null)
  const [error, setError] = useState("")

  useEffect(() => {
    api
      .audit({ action, limit: PAGE, offset })
      .then(setData)
      .catch((err) => setError(err.message))
  }, [action, offset])

  return (
    <main className="workspace wide">
      <div className="section-head row-head">
        <div>
          <h1>Audit log</h1>
          <p>Every upload, save, share, link decision, answer, merge, query and connection change, with who did it and from where.</p>
        </div>
        <a className="button secondary" href="/api/audit/export">
          <Icon name="download" size={14} /> Export CSV
        </a>
      </div>
      <div className="toolbar">
        <input
          value={action}
          onChange={(event) => {
            setOffset(0)
            setAction(event.target.value)
          }}
          placeholder="Filter by action, e.g. upload.commit"
          aria-label="Action"
        />
      </div>
      {error ? <p className="banner">{error}</p> : null}
      {data ? (
        <>
          <div className="grid-wrap">
            <table className="grid audit">
              <thead>
                <tr>
                  <th>When</th>
                  <th>Who</th>
                  <th>From</th>
                  <th>Action</th>
                  <th>Dataset</th>
                  <th>Detail</th>
                </tr>
              </thead>
              <tbody>
                {data.entries.map((e) => (
                  <tr key={e.id} onClick={() => setOpen(open === e.id ? null : e.id)} className="clickable">
                    <td className="hint">{when(e.at)}</td>
                    <td>{e.username || "system"}</td>
                    <td>
                      <span className="badge">{e.surface}</span>
                    </td>
                    <td>
                      <code>{e.action}</code>
                    </td>
                    <td>{e.dataset_id ? <a href={`#/datasets/${e.dataset_id}`}>{e.dataset_id}</a> : ""}</td>
                    <td className="examples">{open === e.id ? <pre className="snippet-code out">{JSON.stringify(e.detail, null, 2)}</pre> : summary(e.detail)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="row">
            <button type="button" className="secondary small" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE))}>
              Newer
            </button>
            <span className="hint">
              {data.total ? `${offset + 1}–${Math.min(offset + PAGE, data.total)} of ${data.total}` : "No entries"}
            </span>
            <button type="button" className="secondary small" disabled={offset + PAGE >= data.total} onClick={() => setOffset(offset + PAGE)}>
              Older
            </button>
          </div>
        </>
      ) : null}
    </main>
  )
}

function summary(detail) {
  return Object.entries(detail || {})
    .filter(([, v]) => typeof v !== "object")
    .slice(0, 4)
    .map(([k, v]) => `${k}: ${String(v).slice(0, 40)}`)
    .join(" · ")
}
