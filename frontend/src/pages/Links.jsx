import { useCallback, useEffect, useMemo, useState } from "react"
import { api } from "../api"
import { Confidence, Icon, ICONS, pct, when } from "../components"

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
  const [weak, setWeak] = useState(null)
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
  const weakCount = shown.filter((e) => WEAK.has(e.kind)).length
  const weakOn = weak ?? weakCount <= 6
  const drawn = weakOn ? shown : shown.filter((e) => !WEAK.has(e.kind))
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
            {weakCount ? (
              <label className="check">
                <input type="checkbox" checked={weakOn} onChange={(event) => setWeak(event.target.checked)} /> Similar-column links ({weakCount})
              </label>
            ) : null}
            <label className="range">
              <span>Min confidence {pct(min)}</span>
              <input type="range" min={0} max={1} step={0.05} value={min} onChange={(event) => setMin(Number(event.target.value))} />
            </label>
          </div>
        </div>
        {graph ? (
          <Graph
            nodes={graph.nodes}
            edges={drawn}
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

const LANES = {
  document: { title: "Documents", note: "files and what was read from them", tag: "DOC", icon: "file", color: "#d97706" },
  table: { title: "Tables", note: "uploaded and registered data", tag: "TBL", icon: "table", color: "#0f766e" },
  view: { title: "Views", note: "built from other datasets", tag: "VIEW", icon: "layers", color: "#7c3aed" },
}
const LANE_ORDER = ["document", "table", "view"]
const laneOf = (n) => (n.origin === "view" ? "view" : n.kind === "unstructured" ? "document" : "table")

const GROUPS = {
  join: { label: "Joins", color: "#0f766e" },
  copy: { label: "Duplicates and versions", color: "#d97706" },
  shape: { label: "Same or similar columns", color: "#2563eb" },
  text: { label: "Documents and mentions", color: "#7c3aed" },
  conflict: { label: "Type conflicts", color: "#c2410c" },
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
const DIRECTED = new Set(["foreign_key", "mentions"])
const WEAK = new Set(["similar", "same_schema"])
const W = 960
const LANE_GAP = 74
const PAD = 14
const GUTTER = 46
const HEAD = 58
const CARD_H = 60
const CARD_GAP = 14

const pairKey = (e) => [e.a.dataset_id, e.b.dataset_id].sort().join("|")
const shorten = (text, size) => (text.length > size ? text.slice(0, size - 1) + "…" : text)
const subtitle = (n) => {
  if (n.origin === "view") return "A view over other tables"
  if (n.kind === "unstructured") return n.tables ? `Document · ${n.tables} extracted tables` : "Document"
  const parts = [`${n.tables || 1} table${n.tables === 1 || !n.tables ? "" : "s"}`]
  if (n.rows) parts.push(`${n.rows.toLocaleString()} rows`)
  return parts.join(" · ")
}

// Datasets sit in lanes by what they are, in the order that keeps links short; each pair gets one connector with
// its own entry point on the card, so lines never pile onto one spot.
function plan(nodes, pairs) {
  const lanes = LANE_ORDER.filter((id) => nodes.some((n) => laneOf(n) === id))
  const degree = {}
  for (const p of pairs) for (const id of [p.a, p.b]) degree[id] = (degree[id] || 0) + 1
  const order = Object.fromEntries(lanes.map((id) => [id, nodes.filter((n) => laneOf(n) === id).sort((x, y) => (degree[y.id] || 0) - (degree[x.id] || 0) || x.name.localeCompare(y.name))]))
  const laneIndex = Object.fromEntries(lanes.map((id, i) => [id, i]))
  const laneOfId = Object.fromEntries(nodes.map((n) => [n.id, laneOf(n)]))
  for (let sweep = 0; sweep < 4; sweep++) {
    const slot = {}
    for (const id of lanes) order[id].forEach((n, i) => (slot[n.id] = order[id].length > 1 ? i / (order[id].length - 1) : 0.5))
    for (const id of lanes) {
      const score = (n) => {
        const others = pairs.filter((p) => (p.a === n.id || p.b === n.id) && laneOfId[p.a] !== laneOfId[p.b]).map((p) => slot[p.a === n.id ? p.b : p.a])
        return others.length ? others.reduce((sum, v) => sum + v, 0) / others.length : slot[n.id]
      }
      order[id] = order[id].map((n, i) => ({ n, s: score(n), i })).sort((x, y) => x.s - y.s || x.i - y.i).map((item) => item.n)
    }
  }
  const laneW = Math.min(420, (W - (lanes.length - 1) * LANE_GAP) / lanes.length)
  const x0 = (W - (lanes.length * laneW + (lanes.length - 1) * LANE_GAP)) / 2
  const rows = Math.max(...lanes.map((id) => order[id].length))
  const height = HEAD + rows * (CARD_H + CARD_GAP) + PAD
  const boxes = {}
  lanes.forEach((id, li) => {
    const x = x0 + li * (laneW + LANE_GAP)
    order[id].forEach((n, i) => (boxes[n.id] = { x: x + PAD, y: HEAD + i * (CARD_H + CARD_GAP), w: laneW - 2 * PAD - GUTTER, h: CARD_H, lane: id }))
  })
  const frames = lanes.map((id, li) => ({ id, x: x0 + li * (laneW + LANE_GAP), w: laneW }))

  const ends = []
  const connectors = pairs.map((p) => {
    const first = boxes[p.a]
    const second = boxes[p.b]
    const directed = DIRECTED.has(p.best.kind)
    const [source, target] = directed ? [p.best.a.dataset_id, p.best.b.dataset_id] : laneIndex[first.lane] <= laneIndex[second.lane] ? [p.a, p.b] : [p.b, p.a]
    const same = boxes[source].lane === boxes[target].lane
    const sides = same ? ["R", "R"] : laneIndex[boxes[source].lane] < laneIndex[boxes[target].lane] ? ["R", "L"] : ["L", "R"]
    const item = { pair: p, source, target, sides, directed, same }
    ends.push({ item, which: 0, id: source, side: sides[0], other: target }, { item, which: 1, id: target, side: sides[1], other: source })
    return item
  })
  const bySide = new Map()
  for (const end of ends) {
    const key = `${end.id}|${end.side}`
    if (!bySide.has(key)) bySide.set(key, [])
    bySide.get(key).push(end)
  }
  for (const list of bySide.values()) {
    list.sort((x, y) => boxes[x.other].y - boxes[y.other].y)
    list.forEach((end, i) => {
      const box = boxes[end.id]
      const y = box.y + 12 + ((i + 0.5) / list.length) * (box.h - 24)
      end.item[end.which === 0 ? "from" : "to"] = { x: end.side === "R" ? box.x + box.w : box.x, y, side: end.side }
    })
  }
  for (const c of connectors) {
    const { from, to } = c
    const dir = (side) => (side === "R" ? 1 : -1)
    const reach = c.same ? 24 + Math.min(26, Math.abs(to.y - from.y) / 6) : Math.max(30, Math.abs(to.x - from.x) / 2)
    const p1 = { x: from.x + dir(from.side) * reach * (c.same ? 1.4 : 1), y: from.y }
    const p2 = { x: to.x + dir(to.side) * reach * (c.same ? 1.4 : 1), y: to.y }
    c.d = `M ${from.x},${from.y} C ${p1.x},${p1.y} ${p2.x},${p2.y} ${to.x},${to.y}`
    c.mid = { x: (from.x + 3 * p1.x + 3 * p2.x + to.x) / 8, y: (from.y + to.y) / 2 }
  }
  return { frames, boxes, connectors, height, laneW }
}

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
    const list = [...pairs.values()]
    for (const item of list) {
      item.edges.sort((x, y) => y.confidence - x.confidence)
      item.best = item.edges[0]
      item.confirmed = item.edges.some((e) => e.status === "confirmed")
    }
    const degree = {}
    const neighbours = {}
    for (const p of list) {
      for (const [x, y] of [[p.a, p.b], [p.b, p.a]]) {
        degree[x] = (degree[x] || 0) + 1
        ;(neighbours[x] ||= new Set()).add(y)
      }
    }
    const used = nodes.filter((n) => degree[n.id])
    return { list, used, degree, neighbours, ...(used.length ? plan(used, list) : {}) }
  }, [nodes, edges])

  if (!model.used.length) return <p className="hint">No links to show. Upload related files and they appear here.</p>
  const { list, used, degree, neighbours, frames, boxes, connectors, height } = model
  const focus = hover || selected
  const near = (id) => !focus || id === focus || neighbours[focus]?.has(id)
  const groupsPresent = [...new Set(list.map((p) => KIND_GROUP[p.best.kind] || "shape"))]
  const byId = Object.fromEntries(used.map((n) => [n.id, n]))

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
        <li>Arrow: reads from, refers to</li>
        <li className="hint">Click a dataset or a connector to filter the list below.</li>
      </ul>
      <svg className="graph lanes" viewBox={`-10 -6 ${W + 20} ${height + 12}`} role="img" aria-label="Relationship graph">
        <defs>
          {Object.entries(GROUPS).map(([id, g]) => (
            <marker key={id} id={`arrow-${id}`} viewBox="0 0 10 10" refX="9" refY="5" markerUnits="userSpaceOnUse" markerWidth="11" markerHeight="11" orient="auto-start-reverse">
              <path d="M0,0 L10,5 L0,10 z" style={{ fill: g.color }} />
            </marker>
          ))}
        </defs>
        {frames.map((frame) => {
          const lane = LANES[frame.id]
          return (
            <g key={frame.id} className="lane">
              <rect x={frame.x} y={0} width={frame.w} height={height} rx={16} style={{ stroke: lane.color, fill: lane.color }} className="lane-box" />
              <text x={frame.x + PAD + 2} y={26} className="lane-title">
                {lane.title}
              </text>
              <text x={frame.x + PAD + 2} y={43} className="lane-note">
                {lane.note}
              </text>
              <g transform={`translate(${frame.x + frame.w - PAD - 44},12)`}>
                <rect width={44} height={18} rx={9} style={{ fill: lane.color }} />
                <text x={22} y={13} textAnchor="middle" className="tag">
                  {lane.tag}
                </text>
              </g>
            </g>
          )
        })}
        {connectors.map((c) => {
          const p = c.pair
          const group = GROUPS[KIND_GROUP[p.best.kind] || "shape"]
          const on = (!focus || p.a === focus || p.b === focus) && (!pair || pair === p.key)
          const chosen = pair === p.key
          const label = `${c.same ? "" : `${KIND_LABEL[p.best.kind] || p.best.kind} `}${pct(p.best.confidence)}${p.edges.length > 1 ? ` +${p.edges.length - 1}` : ""}`
          const showLabel = on && (chosen || hover === p.a || hover === p.b || selected === p.a || selected === p.b || (!c.same && list.length <= 10))
          const arrow = c.directed ? { markerEnd: `url(#arrow-${KIND_GROUP[p.best.kind] || "shape"})` } : {}
          return (
            <g key={p.key} className={`pair ${on ? "" : "dim"}`} onClick={() => onPair(chosen ? "" : p.key)} style={{ cursor: "pointer" }}>
              <path d={c.d} className="hit" />
              <path
                d={c.d}
                className={`edge ${p.confirmed ? "confirmed" : "suggested"}`}
                {...arrow}
                style={{ stroke: group.color }}
                strokeWidth={chosen ? 4.5 : group === GROUPS.shape ? 1.75 : 2 + p.best.confidence * 2}
                strokeOpacity={chosen ? 1 : 0.4 + p.best.confidence * 0.55}
              />
              {showLabel ? (
                <g className="edge-label" transform={`translate(${c.mid.x},${c.mid.y})`}>
                  <rect x={-(label.length * 3.3 + 8)} y={-10} width={label.length * 6.6 + 16} height={20} rx={10} />
                  <text textAnchor="middle" y={4}>
                    {label}
                  </text>
                </g>
              ) : null}
              <title>{p.edges.map((e) => `${KIND_LABEL[e.kind] || e.kind} · ${pct(e.confidence)}`).join("\n")}</title>
            </g>
          )
        })}
        {used.map((n) => {
          const box = boxes[n.id]
          const lane = LANES[box.lane]
          return (
            <g
              key={n.id}
              transform={`translate(${box.x},${box.y})`}
              className={`card ${selected === n.id ? "on" : ""} ${near(n.id) ? "" : "dim"}`}
              onClick={() => onSelect(n.id)}
              onMouseEnter={() => setHover(n.id)}
              onMouseLeave={() => setHover("")}
              style={{ cursor: "pointer" }}
            >
              <rect width={box.w} height={box.h} rx={10} style={{ stroke: lane.color }} className="card-box" />
              <circle cx={24} cy={box.h / 2} r={15} style={{ fill: lane.color }} opacity={0.14} />
              <g transform={`translate(${24 - 9},${box.h / 2 - 9}) scale(0.75)`} style={{ stroke: lane.color }} className="card-icon">
                <path d={ICONS[lane.icon]} />
              </g>
              <text x={48} y={25} className="card-name">
                {shorten(n.name, Math.max(10, Math.floor((box.w - 100) / 7.4)))}
              </text>
              <text x={48} y={43} className="card-sub">
                {shorten(subtitle(byId[n.id]), Math.floor((box.w - 56) / 6))}
              </text>
              <g transform={`translate(${box.w - 38},-8)`}>
                <rect width={32} height={16} rx={8} style={{ fill: lane.color }} />
                <text x={16} y={11.5} textAnchor="middle" className="tag small">
                  {degree[n.id]}
                </text>
              </g>
              <title>{`${n.name}\n${degree[n.id]} connected dataset${degree[n.id] === 1 ? "" : "s"}`}</title>
            </g>
          )
        })}
      </svg>
    </>
  )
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
