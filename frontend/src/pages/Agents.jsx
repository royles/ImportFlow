import { useEffect, useState } from "react"
import { api } from "../api"
import Peers from "../Peers"

export default function Agents() {
  const [agent, setAgent] = useState(null)
  const [manifest, setManifest] = useState(null)
  const [error, setError] = useState("")

  useEffect(() => {
    Promise.all([api.agent(), api.manifest()])
      .then(([a, m]) => {
        setAgent(a)
        setManifest(m)
      })
      .catch((err) => setError(err.message))
  }, [])

  const origin = window.location.origin
  return (
    <main className="workspace narrow">
      <div className="section-head">
        <h1>Agents & services</h1>
        <p>
          ChartFlow, DocFlow and any MCP client read ImportFlow through the same permissions as a signed-in user: a token from the{" "}
          <a href="#/access">Access</a> page, or MCP sign-in (OAuth) for clients that support it.
        </p>
      </div>
      {error ? <p className="banner">{error}</p> : null}
      <section className="panel">
        <h2>MCP</h2>
        <p>
          Endpoint <code>{origin}/mcp</code> (streamable HTTP).
        </p>
        <pre className="snippet-code">{`{
  "mcpServers": {
    "importflow": { "url": "${origin}/mcp" }
  }
}`}</pre>
        <pre className="snippet-code">{`claude mcp add --transport http importflow ${origin}/mcp`}</pre>
        <p className="hint">
          On Cloudera AI, turn on “Allow unauthenticated access” for the application so bearer-token clients reach it; ImportFlow then does the
          sign-in itself and every tool runs as the token’s user.
        </p>
      </section>
      <section className="panel">
        <h2>For ChartFlow and DocFlow</h2>
        <p className="hint">
          The manifest lists every dataset the caller can read with its Iceberg identifiers, storage locations and document objects (spec{" "}
          <code>{manifest?.spec}</code>). It is also written to <code>_importflow/manifest.json</code> in each lakehouse, so a service with
          bucket access can read the tables directly.
        </p>
        <pre className="snippet-code">{`curl -H "Authorization: Bearer $IMPORTFLOW_TOKEN" ${origin}/api/contract/manifest`}</pre>
        {manifest ? (
          <p className="hint">
            {manifest.datasets?.length || 0} datasets visible to you · generated {new Date(manifest.generated_at * 1000).toLocaleString()}
          </p>
        ) : null}
      </section>
      {agent ? (
        <section className="panel">
          <h2>Tools</h2>
          <ul className="tools">
            {agent.tools.map((tool) => (
              <li key={tool.name}>
                <code>{tool.name}</code>
                <span>{tool.description}</span>
              </li>
            ))}
          </ul>
        </section>
      ) : null}
      <Peers />
    </main>
  )
}
