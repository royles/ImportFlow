import { useCallback, useEffect, useMemo, useState } from "react"
import { api } from "../api"
import { Confidence, Icon, pct, when } from "../components"

const KIND_LABEL = {
  foreign_key: "References",
  joinable: "Joinable",
  duplicate: "Duplicate",
  version_of: "Version of",
  similar: "Similar columns",
  same_schema: "Same columns",
  schema_conflict: "Type conflict",
  mentions: "Mentions",
  similar_document: "Similar document",
}

// "orders__products.product" -> "products.product"; a single-table dataset shows just the column.
const column = (text) => {
  const [table, ...rest] = (text || "").split(".")
  const name = rest.join(".")
  if (!name || name.startsWith("__")) return ""
  return table.includes("__") ? `${table.split("__").pop()}.${name}` : name
}

export function LinkRow({ link, onChange }) {
  const [error, setError] = useState("")
  const [open, setOpen] = useState(false)
  async function decide(status) {
    try {
      await api.decideLink(link.id, status)
      onChange?.()
    } catch (err) {
      setError(err.message)
    }
  }
  const ev = link.evidence || {}
  return (
    <li className={`link-row ${link.status}`}>
      <div className="link-main">
        <span className={`badge link-${link.kind}`}>{KIND_LABEL[link.kind] || link.kind}</span>
        <span className="link-ends">
          <a href={`#/datasets/${link.a.dataset_id}`}>{link.a.name}</a>
          {column(link.a.column) ? <code>{column(link.a.column)}</code> : null}
          <Icon name={link.kind === "foreign_key" ? "chevronRight" : "link"} size={12} />
          <a href={`#/datasets/${link.b.dataset_id}`}>{link.b.name}</a>
          {column(link.b.column) ? <code>{column(link.b.column)}</code> : null}
        </span>
        <Confidence value={link.confidence} />
        <span className="link-actions">
          {link.status === "suggested" ? (
            <>
              <button type="button" className="small secondary" onClick={() => decide("confirmed")} title="Confirm this link">
                <Icon name="check" size={12} /> Confirm
              </button>
              <button type="button" className="small ghost" onClick={() => decide("rejected")} title="Reject this link">
                Reject
              </button>
            </>
          ) : (
            <>
              <span className={`badge ${link.status === "confirmed" ? "ok" : ""}`}>{link.status}</span>
              <button type="button" className="small ghost" onClick={() => decide("suggested")} title="Undo the decision">
                <Icon name="undo" size={12} />
              </button>
            </>
          )}
          <button type="button" className="small ghost" onClick={() => setOpen(!open)} aria-expanded={open}>
            Evidence
          </button>
        </span>
      </div>
      {open ? <Evidence evidence={ev} /> : null}
      {error ? <p className="banner">{error}</p> : null}
    </li>
  )
}

export function Evidence({ evidence }) {
  const rows = []
  const add = (label, value) => value !== undefined && value !== null && value !== "" && rows.push([label, value])
  add("Why", evidence.reason)
  add("Values found in the other", evidence.containment !== undefined ? pct(evidence.containment) : undefined)
  add("Value overlap (Jaccard)", evidence.jaccard !== undefined ? pct(evidence.jaccard) : undefined)
  add("Column name similarity", evidence.name_similarity !== undefined ? pct(evidence.name_similarity) : undefined)
  add("Shared columns", evidence.shared?.join(", "))
  add("Type conflicts", evidence.conflicts?.join(", "))
  add("Rows in common", evidence.row_overlap !== undefined ? pct(evidence.row_overlap) : undefined)
  add("Values similarity", evidence.value_similarity !== undefined ? pct(evidence.value_similarity) : undefined)
  add("Direction", evidence.direction)
  add("Parent is a key", evidence.parent_is_key === undefined ? undefined : evidence.parent_is_key ? "yes" : "no")
  add("Values mentioned", evidence.matched !== undefined ? `${evidence.matched} of ${evidence.of} sampled values` : undefined)
  add("Strong matches", evidence.entity_matches?.slice(0, 8).join(", "))
  add("Text overlap", evidence.text_jaccard !== undefined ? pct(evidence.text_jaccard) : undefined)
  add("Shared entities", evidence.shared_entities?.slice(0, 8).join(", "))
  add("Examples", evidence.examples?.slice(0, 6).join(", "))
  add("Same file", evidence.sha256 ? "identical content (SHA-256)" : undefined)
  if (!rows.length) return <pre className="snippet-code out">{JSON.stringify(evidence, null, 2)}</pre>
  return (
    <dl className="evidence">
      {rows.map(([label, value]) => (
        <span key={label} className="prop">
          <dt>{label}</dt>
          <dd>{value}</dd>
        </span>
      ))}
    </dl>
  )
}

export default function Links() {
  const [graph, setGraph] = useState(null)
  const [collections, setCollections] = useState([])
  const [actions, setActions] = useState([])
  const [min, setMin] = useState(0)
  const [kind, setKind] = useState("")
  const [selected, setSelected] = useState("")
  const [error, setError] = useState("")

  const load = useCallback(() => {
    Promise.all([api.graph(), api.collections(), api.actions()])
      .then(([g, c, a]) => {
        setGraph(g)
        setCollections(c.collections)
        setActions(a.actions)
      })
      .catch((err) => setError(err.message))
  }, [])
  useEffect(load, [load])

  const edges = (graph?.edges || []).filter((e) => e.confidence >= min && (!kind || e.kind === kind) && (!selected || e.a.dataset_id === selected || e.b.dataset_id === selected))
  const kinds = [...new Set((graph?.edges || []).map((e) => e.kind))]

  return (
    <main className="workspace wide">
      <div className="section-head">
        <h1>Links & collections</h1>
        <p>
          How your datasets relate: joins, duplicates, versions and documents that mention table values. Every link carries its evidence and a
          confidence. Nothing is merged without review unless an admin turns on auto-apply.
        </p>
      </div>
      {error ? <p className="banner">{error}</p> : null}
      <section className="panel">
        <div className="row-head">
          <h2>Relationship graph</h2>
          <div className="toolbar">
            <select value={kind} onChange={(event) => setKind(event.target.value)} aria-label="Kind">
              <option value="">All kinds</option>
              {kinds.map((k) => (
                <option key={k} value={k}>
                  {KIND_LABEL[k] || k}
                </option>
              ))}
            </select>
            <label className="range">
              Min confidence {pct(min)}
              <input type="range" min={0} max={1} step={0.05} value={min} onChange={(event) => setMin(Number(event.target.value))} />
            </label>
          </div>
        </div>
        {graph ? <Graph nodes={graph.nodes} edges={edges} selected={selected} onSelect={(id) => setSelected(id === selected ? "" : id)} /> : null}
        {selected ? (
          <p className="hint">
            Showing links of one dataset.{" "}
            <button type="button" className="ghost small" onClick={() => setSelected("")}>
              Show all
            </button>
          </p>
        ) : null}
        <ul className="link-list">
          {edges.slice(0, 200).map((link) => (
            <LinkRow key={link.id} link={link} onChange={load} />
          ))}
          {graph && edges.length === 0 ? <li className="hint">No links match.</li> : null}
        </ul>
      </section>
      <Collections items={collections} onChange={load} />
      <Actions items={actions} onChange={load} />
    </main>
  )
}

const COLORS = { structured: "var(--accent)", unstructured: "#d97706", view: "#7c3aed" }

function Graph({ nodes, edges, selected, onSelect }) {
  const used = useMemo(() => {
    const ids = new Set(edges.flatMap((e) => [e.a.dataset_id, e.b.dataset_id]))
    return nodes.filter((n) => ids.has(n.id) || n.id === selected)
  }, [nodes, edges, selected])
  const width = 760
  const height = Math.max(260, Math.min(520, 120 + used.length * 22))
  const positions = useMemo(() => layout(used, edges, width, height), [used, edges, height])
  if (!used.length) return <p className="hint">No links yet. Upload related files and they appear here.</p>
  const pairs = new Map()
  for (const e of edges) {
    const key = [e.a.dataset_id, e.b.dataset_id].sort().join("|")
    const best = pairs.get(key)
    if (!best || best.confidence < e.confidence) pairs.set(key, e)
  }
  return (
    <svg className="graph" viewBox={`0 0 ${width} ${height}`} role="img" aria-label="Relationship graph">
      {[...pairs.values()].map((e) => {
        const a = positions[e.a.dataset_id]
        const b = positions[e.b.dataset_id]
        if (!a || !b) return null
        return (
          <line
            key={e.id}
            x1={a.x}
            y1={a.y}
            x2={b.x}
            y2={b.y}
            className={`edge ${e.kind} ${e.status}`}
            strokeWidth={1 + e.confidence * 3}
            strokeOpacity={0.25 + e.confidence * 0.6}
          >
            <title>{`${KIND_LABEL[e.kind] || e.kind} · ${pct(e.confidence)}`}</title>
          </line>
        )
      })}
      {used.map((n) => {
        const p = positions[n.id]
        const color = COLORS[n.origin === "view" ? "view" : n.kind] || COLORS.structured
        return (
          <g key={n.id} transform={`translate(${p.x},${p.y})`} className={`node ${selected === n.id ? "on" : ""}`} onClick={() => onSelect(n.id)} style={{ cursor: "pointer" }}>
            <circle r={selected === n.id ? 11 : 8} fill={color} />
            <text x={12} y={4}>
              {n.name.length > 26 ? n.name.slice(0, 25) + "…" : n.name}
            </text>
            <title>{n.name}</title>
          </g>
        )
      })}
    </svg>
  )
}

// A small force layout: a fixed number of steps, so it is stable and cheap for a few hundred nodes.
function layout(nodes, edges, width, height) {
  const pos = {}
  nodes.forEach((n, i) => {
    const angle = (2 * Math.PI * i) / Math.max(1, nodes.length)
    pos[n.id] = { x: width / 2 + Math.cos(angle) * width * 0.35, y: height / 2 + Math.sin(angle) * height * 0.38 }
  })
  const links = edges.filter((e) => pos[e.a.dataset_id] && pos[e.b.dataset_id])
  const ideal = Math.min(160, Math.sqrt((width * height) / Math.max(1, nodes.length)))
  for (let step = 0; step < 200; step++) {
    const force = {}
    for (const n of nodes) force[n.id] = { x: 0, y: 0 }
    for (let i = 0; i < nodes.length; i++) {
      for (let j = i + 1; j < nodes.length; j++) {
        const a = pos[nodes[i].id], b = pos[nodes[j].id]
        const dx = a.x - b.x, dy = a.y - b.y
        const d = Math.max(1, Math.hypot(dx, dy))
        const push = (ideal * ideal) / d / d
        force[nodes[i].id].x += (dx / d) * push * 4
        force[nodes[i].id].y += (dy / d) * push * 4
        force[nodes[j].id].x -= (dx / d) * push * 4
        force[nodes[j].id].y -= (dy / d) * push * 4
      }
    }
    for (const e of links) {
      const a = pos[e.a.dataset_id], b = pos[e.b.dataset_id]
      const dx = b.x - a.x, dy = b.y - a.y
      const d = Math.max(1, Math.hypot(dx, dy))
      const pull = ((d - ideal) / d) * 0.05 * (0.5 + e.confidence)
      force[e.a.dataset_id].x += dx * pull
      force[e.a.dataset_id].y += dy * pull
      force[e.b.dataset_id].x -= dx * pull
      force[e.b.dataset_id].y -= dy * pull
    }
    const cool = 1 - step / 200
    for (const n of nodes) {
      const p = pos[n.id]
      p.x = Math.min(width - 150, Math.max(20, p.x + Math.max(-20, Math.min(20, force[n.id].x)) * cool))
      p.y = Math.min(height - 20, Math.max(20, p.y + Math.max(-20, Math.min(20, force[n.id].y)) * cool))
    }
  }
  return pos
}

function Collections({ items, onChange }) {
  const [error, setError] = useState("")
  const run = (work) => work().then(onChange).catch((err) => setError(err.message))
  return (
    <section className="panel">
      <h2>Collections</h2>
      <p className="hint">Groups of datasets that belong together, found from confident links. Accept one to keep it, or dismiss it.</p>
      {error ? <p className="banner">{error}</p> : null}
      {items.length === 0 ? <p className="hint">No collections yet.</p> : null}
      <ul className="collections">
        {items.map((c) => {
          const tables = c.members.filter((m) => m.kind === "structured")
          return (
            <li key={c.id} className={`collection ${c.status}`}>
              <div className="row-head">
                <div>
                  <strong>{c.name}</strong> <span className="badge">{c.status}</span> <Confidence value={c.confidence} />
                  <p className="hint">
                    {Object.entries(c.evidence?.kinds || {})
                      .map(([k, n]) => `${n} ${KIND_LABEL[k] || k}`)
                      .join(" · ")}
                  </p>
                </div>
                <div className="row">
                  {c.status === "proposed" ? (
                    <button type="button" className="small" onClick={() => run(() => api.updateCollection(c.id, { status: "active" }))}>
                      Accept
                    </button>
                  ) : null}
                  {tables.length >= 2 ? (
                    <button
                      type="button"
                      className="small secondary"
                      title={`Proposes a read-only view that stacks ${tables[0].name} and ${tables[1].name}; review it under Merge actions`}
                      onClick={() => run(() => api.proposeAction("unified_view", tables.slice(0, 2).map((m) => m.id)))}
                    >
                      <Icon name="layers" size={12} /> Propose unified view
                    </button>
                  ) : null}
                  {c.status !== "dismissed" ? (
                    <button type="button" className="small ghost" onClick={() => run(() => api.updateCollection(c.id, { status: "dismissed" }))}>
                      Dismiss
                    </button>
                  ) : null}
                </div>
              </div>
              <p className="members">
                {c.members.map((m) => (
                  <a key={m.id} href={`#/datasets/${m.id}`} className="chip">
                    <Icon name={m.kind === "unstructured" ? "file" : "table"} size={12} /> {m.name}
                  </a>
                ))}
                {c.hidden_members ? <span className="hint"> +{c.hidden_members} you can’t see</span> : null}
              </p>
            </li>
          )
        })}
      </ul>
    </section>
  )
}

const ACTION_LABEL = { append: "Append rows", new_version: "New version", unified_view: "Unified view" }

function Actions({ items, onChange }) {
  const [error, setError] = useState("")
  const run = (id, verb) =>
    api
      .actionVerb(id, verb)
      .then(() => {
        onChange()
        window.dispatchEvent(new Event("importflow:changed"))
      })
      .catch((err) => setError(err.message))
  return (
    <section className="panel">
      <h2>Merge actions</h2>
      <p className="hint">
        Proposed changes wait for review. Applied actions record lineage and can be undone, newest first, while nothing newer has changed the
        target.
      </p>
      {error ? <p className="banner">{error}</p> : null}
      {items.length === 0 ? <p className="hint">No actions yet.</p> : null}
      <ul className="actions-list">
        {items.map((a) => {
          const source = a.dataset_names[a.payload.source] || a.payload.source
          const target = a.dataset_names[a.payload.target] || a.payload.target
          return (
            <li key={a.id} className={`action ${a.status}`}>
              <span className="badge">{ACTION_LABEL[a.kind] || a.kind}</span>
              <span>
                {a.kind === "unified_view" ? (
                  <>View over {a.datasets.map((d) => a.dataset_names[d]).join(", ")}</>
                ) : (
                  <>
                    <a href={`#/datasets/${a.payload.source}`}>{source}</a> → <a href={`#/datasets/${a.payload.target}`}>{target}</a>
                  </>
                )}
              </span>
              <span className={`badge ${a.status === "applied" ? "ok" : ""}`}>{a.status}</span>
              <span className="hint">{a.applied_at ? `by ${a.applied_by || "system"}, ${when(a.applied_at)}` : when(a.created_at)}</span>
              <span className="link-actions">
                {a.status === "proposed" ? (
                  <>
                    <button type="button" className="small" onClick={() => run(a.id, "apply")}>
                      Apply
                    </button>
                    <button type="button" className="small ghost" onClick={() => run(a.id, "reject")}>
                      Reject
                    </button>
                  </>
                ) : null}
                {a.status === "applied" ? (
                  <button type="button" className="small secondary" onClick={() => run(a.id, "undo")}>
                    <Icon name="undo" size={12} /> Undo
                  </button>
                ) : null}
              </span>
            </li>
          )
        })}
      </ul>
    </section>
  )
}
