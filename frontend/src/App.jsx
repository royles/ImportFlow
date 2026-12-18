import { useCallback, useEffect, useState } from "react"
import { api, setCsrf } from "./api"
import { Icon } from "./components"
import Access from "./pages/Access"
import Agents from "./pages/Agents"
import Audit from "./pages/Audit"
import Connections from "./pages/Connections"
import Dataset from "./pages/Dataset"
import Datasets from "./pages/Datasets"
import Inbox from "./pages/Inbox"
import Links from "./pages/Links"
import Login from "./pages/Login"
import Models from "./pages/Models"
import Query from "./pages/Query"
import Upload from "./pages/Upload"

function readRoute() {
  const hash = (window.location.hash.replace(/^#/, "") || "/").split("?")[0]
  const dataset = hash.match(/^\/datasets\/([^/]+)$/)
  if (dataset) return { name: "dataset", id: decodeURIComponent(dataset[1]) }
  for (const name of ["upload", "datasets", "documents", "inbox", "links", "query", "connections", "models", "agents", "access", "audit"]) {
    if (hash === `/${name}`) return { name }
  }
  return { name: "home" }
}

export default function App() {
  const [session, setSession] = useState(null)

  const adopt = useCallback((reply) => {
    setCsrf(reply?.csrf)
    setSession(reply)
  }, [])

  useEffect(() => {
    api
      .session()
      .then(adopt)
      .catch(() => adopt({ auth: true, user: null }))
    const signedOut = () => adopt({ auth: true, user: null })
    window.addEventListener("importflow:signed-out", signedOut)
    return () => window.removeEventListener("importflow:signed-out", signedOut)
  }, [adopt])

  if (session === null) return null
  if (session.auth && !session.user) return <Login onSignedIn={adopt} />
  return <Workspace user={session.user} auth={session.auth} onSignOut={() => api.logout().finally(() => adopt({ auth: true, user: null }))} />
}

function Workspace({ user, auth, onSignOut }) {
  const [route, setRoute] = useState(readRoute)
  const [inbox, setInbox] = useState(0)
  const [meta, setMeta] = useState(null)
  const admin = user.roles.includes("admin")

  const refreshInbox = useCallback(() => {
    api
      .guidanceCount()
      .then((reply) => setInbox(reply.open))
      .catch(() => {})
  }, [])

  useEffect(() => {
    api.meta().then(setMeta).catch(() => {})
    refreshInbox()
    const timer = setInterval(refreshInbox, 15000)
    const onChange = () => setRoute(readRoute())
    window.addEventListener("hashchange", onChange)
    window.addEventListener("importflow:changed", refreshInbox)
    return () => {
      clearInterval(timer)
      window.removeEventListener("hashchange", onChange)
      window.removeEventListener("importflow:changed", refreshInbox)
    }
  }, [refreshInbox])

  const nav = [
    ["datasets", "table", "Datasets"],
    ["documents", "file", "Documents"],
    ["inbox", "inbox", "Review inbox", inbox],
    ["links", "link", "Links & collections"],
    ["query", "code", "Explore tables"],
  ]
  const foot = [admin ? ["connections", "cloud", "Connections"] : null, admin ? ["models", "cpu", "AI models"] : null, admin ? ["audit", "history", "Audit log"] : null, ["agents", "plug", "Agents & services"], ["access", "gear", "Access"]].filter(Boolean)
  const [datasetKind, setDatasetKind] = useState("")
  useEffect(() => {
    const onKind = (event) => setDatasetKind(event.detail)
    window.addEventListener("importflow:dataset-kind", onKind)
    return () => window.removeEventListener("importflow:dataset-kind", onKind)
  }, [])
  const current = route.name === "dataset" ? (datasetKind === "unstructured" ? "documents" : "datasets") : route.name

  return (
    <div className="app">
      <aside className="sidebar">
        <a className="brand" href="#/">
          <img className="logo" src="favicon.svg" alt="" />
          ImportFlow
        </a>
        <a className="button new" href="#/upload">
          <Icon name="upload" /> Upload data
        </a>
        <nav className="kb-list top" aria-label="Main">
          {nav.map(([key, icon, label, badge]) => (
            <a key={key} href={`#/${key}`} aria-current={current === key ? "page" : undefined}>
              <Icon name={icon} size={15} />
              <span>{label}</span>
              {badge ? (
                <b className="count-badge" aria-label={`${badge} open`}>
                  {badge}
                </b>
              ) : null}
            </a>
          ))}
        </nav>
        <nav className="foot" aria-label="Settings">
          {foot.map(([key, icon, label]) => (
            <a key={key} href={`#/${key}`} aria-current={route.name === key ? "page" : undefined}>
              <Icon name={icon} size={15} />
              <span>{label}</span>
            </a>
          ))}
          {auth ? (
            <button type="button" className="signout" onClick={onSignOut} title="Sign out">
              <span>{user.username}</span>
              <small>Sign out</small>
            </button>
          ) : null}
        </nav>
      </aside>
      <div className="stage">
        <div className="page">
          {route.name === "upload" || route.name === "home" ? <Upload meta={meta} user={user} welcome={route.name === "home"} /> : null}
          {route.name === "datasets" ? <Datasets kind="structured" user={user} /> : null}
          {route.name === "documents" ? <Datasets kind="unstructured" user={user} /> : null}
          {route.name === "dataset" ? <Dataset key={route.id} id={route.id} user={user} admin={admin} /> : null}
          {route.name === "inbox" ? <Inbox onChange={refreshInbox} /> : null}
          {route.name === "links" ? <Links /> : null}
          {route.name === "query" ? <Query /> : null}
          {route.name === "connections" && admin ? <Connections /> : null}
          {route.name === "models" && admin ? <Models /> : null}
          {route.name === "audit" && admin ? <Audit /> : null}
          {route.name === "agents" ? <Agents /> : null}
          {route.name === "access" ? <Access user={user} /> : null}
        </div>
      </div>
    </div>
  )
}
