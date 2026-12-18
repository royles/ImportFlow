import { useCallback, useEffect, useState } from "react"
import { api } from "../api"
import { Confidence, Icon, when } from "../components"
import { Evidence } from "./Links"

const KIND_TITLE = {
  classification: "What kind of file is this?",
  duplicate_or_version: "Duplicate or new version?",
  schema_conflict: "Columns disagree",
  merge: "Combine these?",
  join_key: "Which join key?",
}

export default function Inbox({ onChange }) {
  const [status, setStatus] = useState("open")
  const [items, setItems] = useState(null)
  const [rules, setRules] = useState([])
  const [error, setError] = useState("")

  const load = useCallback(() => {
    Promise.all([api.guidance(status), api.rules()])
      .then(([g, r]) => {
        setItems(g.guidance)
        setRules(r.rules)
      })
      .catch((err) => setError(err.message))
    onChange?.()
  }, [status, onChange])
  useEffect(load, [load])

  return (
    <main className="workspace wide">
      <div className="section-head">
        <h1>Review inbox</h1>
        <p>
          Cases ImportFlow was not sure about. Your data is already saved and stays on its own until you decide; nothing here blocks an upload.
          Answers can be remembered as rules for similar cases, and any answer can be revisited.
        </p>
      </div>
      <div className="tabs" role="tablist">
        {[
          ["open", "Open"],
          ["answered", "Answered"],
        ].map(([key, label]) => (
          <button key={key} type="button" role="tab" aria-selected={status === key} className={status === key ? "on" : ""} onClick={() => setStatus(key)}>
            {label}
          </button>
        ))}
      </div>
      {error ? <p className="banner">{error}</p> : null}
      {items && items.length === 0 ? (
        <div className="empty-state">
          <h2>{status === "open" ? "All clear" : "Nothing answered yet"}</h2>
          <p>{status === "open" ? "No questions are waiting." : "Answers you give appear here so you can revisit them."}</p>
        </div>
      ) : null}
      <ul className="inbox">
        {(items || []).map((item) => (
          <Question key={item.id} item={item} onDone={load} />
        ))}
      </ul>
      <Rules rules={rules} onChange={load} />
    </main>
  )
}

function Question({ item, onDone }) {
  const [choice, setChoice] = useState(item.recommended)
  const [reason, setReason] = useState("")
  const [remember, setRemember] = useState(true)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const [showEvidence, setShowEvidence] = useState(false)
  const answered = item.status === "answered"
  const chosen = item.options.find((o) => o.id === item.answer)

  async function act(work) {
    setBusy(true)
    setError("")
    try {
      await work()
      onDone()
      window.dispatchEvent(new Event("importflow:changed"))
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy(false)
    }
  }

  return (
    <li className={`panel question-card ${item.status}`}>
      <div className="row-head">
        <span className="badge">{KIND_TITLE[item.kind] || item.kind}</span>
        <span className="hint">{when(item.created_at)}</span>
      </div>
      <h3>{item.question}</h3>
      <p className="members">
        {item.datasets.map((d) => (
          <a key={d} className="chip" href={`#/datasets/${d}`}>
            <Icon name="table" size={12} /> {item.dataset_names[d] || d}
          </a>
        ))}
      </p>
      <button type="button" className="ghost small" onClick={() => setShowEvidence(!showEvidence)} aria-expanded={showEvidence}>
        {showEvidence ? "Hide evidence" : "Show evidence"}
      </button>
      {showEvidence ? <Evidence evidence={item.evidence.classification ? { reason: item.evidence.classification.reasons?.join(" ") } : item.evidence} /> : null}
      {answered ? (
        <div className="answer-box">
          <p>
            <strong>{chosen?.label || item.answer}</strong>{" "}
            <span className="hint">
              {item.decided_by === "rule" ? "decided by a learned rule" : item.decided_by === "auto" ? "applied automatically" : `answered by ${item.decided_by}`}, {when(item.decided_at)}
            </span>
          </p>
          {item.reason ? <p className="hint">“{item.reason}”</p> : null}
          <button type="button" className="secondary small" disabled={busy} onClick={() => act(() => api.revisit(item.id))} title="Undo the effect where possible and ask again">
            <Icon name="undo" size={12} /> Revisit
          </button>
        </div>
      ) : (
        <form
          onSubmit={(event) => {
            event.preventDefault()
            act(() => api.answer(item.id, choice, reason, remember))
          }}
        >
          <div className="options" role="radiogroup" aria-label="Options">
            {item.options.map((o) => (
              <label key={o.id} className={`option ${choice === o.id ? "on" : ""} ${o.id === "keep_standalone" ? "keep" : ""}`}>
                <input type="radio" name={`opt-${item.id}`} checked={choice === o.id} onChange={() => setChoice(o.id)} />
                <span className="option-text">
                  <strong>
                    {o.label} {o.id === item.recommended ? <span className="badge ok">Recommended</span> : null}
                  </strong>
                  <span className="hint">{o.description}</span>
                </span>
                {o.confidence !== undefined ? <Confidence value={o.confidence} /> : null}
              </label>
            ))}
          </div>
          <div className="answer-foot">
            <input value={reason} onChange={(event) => setReason(event.target.value)} placeholder="Why? (optional, kept in the audit log)" aria-label="Reason" />
            <label className="check" title="Apply the same answer to similar cases in future">
              <input type="checkbox" checked={remember} onChange={() => setRemember(!remember)} /> Remember for similar cases
            </label>
            <button type="submit" disabled={busy || !choice}>
              {busy ? "Applying…" : "Answer"}
            </button>
          </div>
        </form>
      )}
      {error ? <p className="banner">{error}</p> : null}
    </li>
  )
}

function Rules({ rules, onChange }) {
  const [error, setError] = useState("")
  if (!rules.length) return null
  return (
    <section className="panel">
      <h2>Learned rules</h2>
      <p className="hint">Answers remembered for similar cases. Remove a rule to be asked again next time.</p>
      {error ? <p className="banner">{error}</p> : null}
      <ul className="rules-list">
        {rules.map((r) => (
          <li key={r.signature}>
            <span className="badge">{KIND_TITLE[r.kind] || r.kind}</span>
            <strong>{r.answer.replace(/_/g, " ")}</strong>
            <span className="hint">
              taught by {r.created_by || "system"} · used {r.uses} time{r.uses === 1 ? "" : "s"}
              {r.reason ? ` · “${r.reason}”` : ""}
            </span>
            <button type="button" className="ghost small" onClick={() => api.deleteRule(r.signature).then(onChange).catch((err) => setError(err.message))}>
              Remove
            </button>
          </li>
        ))}
      </ul>
    </section>
  )
}
