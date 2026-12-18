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
  const [pair, setPair] = useState("")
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

  const shown = (graph?.edges || []).filter((e) => e.confidence >= min && (!kind || e.kind === kind))
  const edges = shown
    .filter((e) => (!selected || e.a.dataset_id === selected || e.b.dataset_id === selected) && (!pair || [e.a.dataset_id, e.b.dataset_id].sort().join("|") === pair))
    .sort((x, y) => (x.status === "suggested" ? 0 : 1) - (y.status === "suggested" ? 0 : 1) || y.confidence - x.confidence)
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
              <span>Min confidence {pct(min)}</span>
              <input type="range" min={0} max={1} step={0.05} value={min} onChange={(event) => setMin(Number(event.target.value))} />
            </label>
          </div>
        </div>
        {graph ? (
          <Graph
            nodes={graph.nodes}
            edges={shown}
            selected={selected}
            pair={pair}
            onSelect={(id) => {
              setPair("")
              setSelected(id === selected ? "" : id)
            }}
            onPair={(key) => {
              setSelected("")
              setPair(key)
            }}
          />
        ) : null}
        {selected || pair ? (
          <p className="hint">
            Showing {edges.length} link{edges.length === 1 ? "" : "s"} of {selected ? "one dataset" : "one pair of datasets"}.{" "}
            <button
              type="button"
              className="ghost small"
              onClick={() => {
                setSelected("")
                setPair("")
              }}
            >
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

const NODE_COLORS = { structured: "var(--accent)", unstructured: "#d97706", view: "#7c3aed" }

const GROUPS = {
  join: { label: "Joins", color: "var(--accent)" },
  copy: { label: "Duplicates and versions", color: "#d97706" },
  shape: { label: "Same or similar columns", color: "#2563eb" },
  text: { label: "Documents and mentions", color: "#7c3aed" },
  conflict: { label: "Type conflicts", color: "var(--danger)" },
}
const KIND_GROUP = {
  foreign_key: "join",
  joinable: "join",
  duplicate: "copy",
  version_of: "copy",
  same_schema: "shape",
  similar: "shape",
  schema_conflict: "conflict",
  mentions: "text",
  similar_document: "text",
}
const WIDTH = 860
const pairKey = (e) => [e.a.dataset_id, e.b.dataset_id].sort().join("|")
const shorten = (text, size) => (text.length > size ? text.slice(0, size - 1) + "…" : text)

function Graph({ nodes, edges, selected, pair, onSelect, onPair }) {
  const [hover, setHover] = useState("")
  const model = useMemo(() => {
    const pairs = new Map()
    for (const e of edges) {
      const key = pairKey(e)
      const item = pairs.get(key) || { key, a: e.a.dataset_id, b: e.b.dataset_id, edges: [] }
      item.edges.push(e)
      pairs.set(key, item)
    }
    for (const item of pairs.values()) {
      item.edges.sort((x, y) => y.confidence - x.confidence)
      item.best = item.edges[0]
      item.confirmed = item.edges.some((e) => e.status === "confirmed")
    }
    const degree = {}
    const neighbours = {}
    for (const p of pairs.values()) {
      for (const [x, y] of [[p.a, p.b], [p.b, p.a]]) {
        degree[x] = (degree[x] || 0) + 1
        ;(neighbours[x] ||= new Set()).add(y)
      }
    }
    const used = nodes.filter((n) => degree[n.id])
    const { pos, height } = layout(used, [...pairs.values()], WIDTH)
    return { pairs: [...pairs.values()], used, pos, height, degree, neighbours }
  }, [nodes, edges])

  if (!model.used.length) return <p className="hint">No links match. Upload related files and they appear here.</p>
  const { pairs, used, pos, height, degree, neighbours } = model
  const focus = hover || selected
  const near = (id) => !focus || id === focus || neighbours[focus]?.has(id)
  const groupsPresent = [...new Set(pairs.map((p) => KIND_GROUP[p.best.kind] || "shape"))]

  return (
    <>
      <ul className="graph-legend">
        {groupsPresent.map((g) => (
          <li key={g}>
            <span className="swatch" style={{ background: GROUPS[g].color }} /> {GROUPS[g].label}
          </li>
        ))}
        <li>
          <span className="swatch dashed" /> Suggested
        </li>
        <li>
          <span className="swatch solid" /> Confirmed
        </li>
        <li className="hint">Click a dataset or a line to filter the list below.</li>
      </ul>
      <svg className="graph" viewBox={`0 0 ${WIDTH} ${height}`} role="img" aria-label="Relationship graph">
        {pairs.map((p) => {
          const a = pos[p.a]
          const b = pos[p.b]
          const group = GROUPS[KIND_GROUP[p.best.kind] || "shape"]
          const on = (!focus || p.a === focus || p.b === focus) && (!pair || pair === p.key)
          const chosen = pair === p.key
          return (
            <g key={p.key} className={`pair ${on ? "" : "dim"}`} onClick={() => onPair(chosen ? "" : p.key)} style={{ cursor: "pointer" }}>
              <line x1={a.x} y1={a.y} x2={b.x} y2={b.y} className="hit" />
              <line
                x1={a.x}
                y1={a.y}
                x2={b.x}
                y2={b.y}
                className={`edge ${p.confirmed ? "confirmed" : "suggested"} ${chosen ? "chosen" : ""}`}
                stroke={group.color}
                strokeWidth={group === GROUPS.shape ? 1.5 : 2 + p.best.confidence * 3}
                strokeOpacity={chosen ? 1 : 0.35 + p.best.confidence * 0.6}
              />
              <EdgeLabel a={a} b={b} pair={p} show={on && (chosen || hover === p.a || hover === p.b || pairs.length <= 8)} />
              <title>{p.edges.map((e) => `${KIND_LABEL[e.kind] || e.kind} · ${pct(e.confidence)}`).join("\n")}</title>
            </g>
          )
        })}
        {used.map((n) => {
          const p = pos[n.id]
          const color = NODE_COLORS[n.origin === "view" ? "view" : n.kind] || NODE_COLORS.structured
          const radius = 8 + Math.min(8, (degree[n.id] || 0) * 1.5) + (selected === n.id ? 2 : 0)
          return (
            <g
              key={n.id}
              transform={`translate(${p.x},${p.y})`}
              className={`node ${selected === n.id ? "on" : ""} ${near(n.id) ? "" : "dim"}`}
              onClick={() => onSelect(n.id)}
              onMouseEnter={() => setHover(n.id)}
              onMouseLeave={() => setHover("")}
              style={{ cursor: "pointer" }}
            >
              <circle r={radius} fill={color} />
              <text y={radius + 15} textAnchor="middle">
                {shorten(n.name, 30)}
              </text>
              <title>{`${n.name}\n${degree[n.id]} connected dataset${degree[n.id] === 1 ? "" : "s"}`}</title>
            </g>
          )
        })}
      </svg>
    </>
  )
}

function EdgeLabel({ a, b, pair, show }) {
  if (!show) return null
  const text = `${KIND_LABEL[pair.best.kind] || pair.best.kind} ${pct(pair.best.confidence)}${pair.edges.length > 1 ? ` +${pair.edges.length - 1}` : ""}`
  const x = (a.x + b.x) / 2
  const y = (a.y + b.y) / 2
  const width = text.length * 6.4 + 14
  return (
    <g className="edge-label" transform={`translate(${x},${y})`}>
      <rect x={-width / 2} y={-10} width={width} height={20} rx={10} />
      <text textAnchor="middle" y={4}>
        {text}
      </text>
    </g>
  )
}

// Each group of connected datasets is laid out on its own (a Fruchterman-Reingold pass with a fixed start, so the picture is
// the same every time), then the groups are packed side by side.
function layout(nodes, pairs, width) {
  const index = new Map(nodes.map((n, i) => [n.id, i]))
  const parent = nodes.map((_, i) => i)
  const find = (i) => (parent[i] === i ? i : (parent[i] = find(parent[i])))
  for (const p of pairs) parent[find(index.get(p.a))] = find(index.get(p.b))
  const groups = new Map()
  nodes.forEach((n, i) => {
    const root = find(i)
    if (!groups.has(root)) groups.set(root, [])
    groups.get(root).push(n)
  })
  const parts = [...groups.values()].sort((x, y) => y.length - x.length)
  const alone = parts.length === 1
  const placed = parts.map((members) => {
    const n = members.length
    const w = alone ? width : n === 1 ? 240 : n === 2 ? 440 : Math.min(width, Math.round(180 * Math.sqrt(n) + 140))
    const h = n === 1 ? 110 : n === 2 ? 150 : Math.max(280, Math.min(640, Math.round(w * 0.62)))
    const ids = new Set(members.map((m) => m.id))
    return { members, w, h, pos: arrange(members, pairs.filter((p) => ids.has(p.a) && ids.has(p.b)), w, h) }
  })
  const pos = {}
  let x = 0
  let y = 0
  let row = 0
  for (const part of placed) {
    if (x > 0 && x + part.w > width) {
      x = 0
      y += row + 10
      row = 0
    }
    for (const [id, p] of Object.entries(part.pos)) pos[id] = { x: p.x + x, y: p.y + y }
    x += part.w + 10
    row = Math.max(row, part.h)
  }
  return { pos, height: y + row }
}

function arrange(nodes, pairs, w, h) {
  const out = {}
  if (nodes.length === 1) return { [nodes[0].id]: { x: w / 2, y: h / 2 - 10 } }
  if (nodes.length === 2) return { [nodes[0].id]: { x: w * 0.22, y: h / 2 - 10 }, [nodes[1].id]: { x: w * 0.78, y: h / 2 - 10 } }
  const mx = 70
  const top = 36
  const bottom = 46
  nodes.forEach((n, i) => {
    const angle = (2 * Math.PI * i) / nodes.length
    out[n.id] = { x: w / 2 + Math.cos(angle) * (w / 2 - mx), y: (top + h - bottom) / 2 + Math.sin(angle) * ((h - top - bottom) / 2) }
  })
  const k = Math.sqrt((w * h) / nodes.length) * 0.9
  const steps = 300
  for (let step = 0; step < steps; step++) {
    const move = Object.fromEntries(nodes.map((n) => [n.id, { x: 0, y: 0 }]))
    for (let i = 0; i < nodes.length; i++) {
      for (let j = i + 1; j < nodes.length; j++) {
        const a = out[nodes[i].id]
        const b = out[nodes[j].id]
        const dx = a.x - b.x || 0.01
        const dy = a.y - b.y || 0.01
        const d = Math.max(1, Math.hypot(dx, dy))
        const push = (k * k) / d
        move[nodes[i].id].x += (dx / d) * push
        move[nodes[i].id].y += (dy / d) * push
        move[nodes[j].id].x -= (dx / d) * push
        move[nodes[j].id].y -= (dy / d) * push
      }
    }
    for (const p of pairs) {
      const a = out[p.a]
      const b = out[p.b]
      const dx = b.x - a.x
      const dy = b.y - a.y
      const d = Math.max(1, Math.hypot(dx, dy))
      const pull = ((d * d) / k) * (0.5 + p.best.confidence)
      move[p.a].x += (dx / d) * pull
      move[p.a].y += (dy / d) * pull
      move[p.b].x -= (dx / d) * pull
      move[p.b].y -= (dy / d) * pull
    }
    const temperature = (w / 8) * (1 - step / steps) + 0.5
    for (const n of nodes) {
      const m = move[n.id]
      const size = Math.max(1, Math.hypot(m.x, m.y))
      const p = out[n.id]
      p.x = Math.min(w - mx, Math.max(mx, p.x + (m.x / size) * Math.min(size, temperature)))
      p.y = Math.min(h - bottom, Math.max(top, p.y + (m.y / size) * Math.min(size, temperature)))
    }
  }
  const xs = nodes.map((n) => out[n.id].x)
  const ys = nodes.map((n) => out[n.id].y)
  const [x0, x1, y0, y1] = [Math.min(...xs), Math.max(...xs), Math.min(...ys), Math.max(...ys)]
  for (const n of nodes) {
    const p = out[n.id]
    p.x = x1 > x0 ? mx + ((p.x - x0) / (x1 - x0)) * (w - 2 * mx) : w / 2
    p.y = y1 > y0 ? top + ((p.y - y0) / (y1 - y0)) * (h - top - bottom) : (top + h - bottom) / 2
  }
  return out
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
