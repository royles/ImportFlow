const ROLE = {
  source: "Source",
  title: "Title",
  last_updated: "Last updated",
  owner: "Owner",
  period: "Period",
  description: "Description",
  units: "Units",
  other: "Note",
}

const BY = { model: "Read by the model", rules: "Read by rules", chosen: "Header row chosen by you" }

export default function Interpretation({ info, ai, busy, onAgain }) {
  const lines = info.metadata || []
  const rows = info.table_start || 0
  if (!lines.length && !info.summary && !info.notes?.length && info.source !== "model") return null
  return (
    <div className="interpretation">
      <div className="row-head">
        <strong>
          {rows ? `Table starts on row ${rows + 1}` : "Table starts on row 1"}
          {lines.length ? ` · ${lines.length} metadata line${lines.length === 1 ? "" : "s"} above it` : ""}
        </strong>
        <span className="row">
          <span className={`badge ${info.source === "model" ? "saved" : ""}`}>
            {BY[info.source] || info.source}
            {info.source === "model" && info.model ? ` (${info.model})` : ""}
          </span>
          {ai?.enabled && info.source !== "chosen" ? (
            <button type="button" className="small ghost" disabled={busy} onClick={onAgain}>
              Ask again
            </button>
          ) : null}
        </span>
      </div>
      {info.summary ? <p className="hint">{info.summary}</p> : null}
      {lines.length ? (
        <table className="meta-lines">
          <tbody>
            {lines.map((line) => (
              <tr key={line.row}>
                <td className="num">{line.row + 1}</td>
                <td>
                  <span className="badge">{ROLE[line.role] || line.role}</span>
                </td>
                <td>{line.key || ""}</td>
                <td>{line.value}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : null}
      {info.notes?.length ? <p className="hint">{info.notes.join(" ")}</p> : null}
      <p className="hint">These lines are saved with the table as its source metadata. Change “Header row” if the table starts somewhere else.</p>
    </div>
  )
}
