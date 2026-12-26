import { Fragment, useEffect, useState } from "react";
import { api } from "./api.js";
import { count, duration, rupees, time } from "./format.js";

const PAGE = 50;
const FILTERS = {
  all: "All requests", errors: "Errors", refused: "Refused", fallbacks: "Fallbacks",
  cache_hits: "Cache hits",
};

const isError = (t) => t.status >= 500 || t.outcome.startsWith("stream_");

function Details({ trace }) {
  const facts = {
    "Request id": trace.request_id,
    "Asked for": `${trace.requested_model}${trace.stream ? " (streamed)" : ""}`,
    "HTTP status": trace.status,
    Tokens: `${count(trace.prompt_tokens)} in, ${count(trace.completion_tokens)} out` +
      (trace.usage_estimated ? " (estimated)" : ""),
    "First token": duration(trace.first_token_ms),
    "Models tried": trace.attempts.map((a) => `${a.model}: ${a.result}`).join(" → ") || "none",
    "Personal data hidden":
      Object.entries(trace.redactions ?? {}).map(([kind, n]) => `${n} ${kind}`).join(", ") || "none",
    "JSON repaired": trace.output_repaired ? "yes" : "no",
    "Cache similarity": trace.cache_similarity?.toFixed(3) ?? "–",
  };
  return (
    <dl>
      {Object.entries(facts).map(([name, value]) => (
        <Fragment key={name}><dt>{name}</dt><dd>{value}</dd></Fragment>
      ))}
    </dl>
  );
}

export default function Traces({ teamId }) {
  const [show, setShow] = useState("all");
  const [traces, setTraces] = useState([]);
  const [more, setMore] = useState(false);
  const [open, setOpen] = useState(null);
  const [error, setError] = useState(null);

  async function load(last) {
    const query = new URLSearchParams({ show, limit: PAGE });
    if (teamId) query.set("team_id", teamId);
    if (last) {
      query.set("before", last.created_at);
      query.set("before_id", last.request_id);
    }
    try {
      const page = await api(`/traces?${query}`);
      setTraces((old) => (last ? [...old, ...page] : page));
      setMore(page.length === PAGE);
      setError(null);
    } catch (e) {
      setError(e.message);
    }
  }
  useEffect(() => { load(); }, [show]);

  return (
    <>
      <div className="row">
        <h1>Traces</h1>
        <select aria-label="Show" value={show} onChange={(e) => setShow(e.target.value)}>
          {Object.entries(FILTERS).map(([value, label]) => (
            <option key={value} value={value}>{label}</option>
          ))}
        </select>
        <button onClick={() => load()}>Refresh</button>
        {teamId && <a href="#traces">One team only. Show all teams</a>}
      </div>
      {error && <p className="error" role="alert">{error}</p>}
      <div className="card scroll">
        <table>
          <thead>
            <tr>
              <th>Time</th><th>Team</th><th>Route</th><th>Answered by</th>
              <th className="number">Tokens</th><th className="number">Cost</th>
              <th className="number">Latency</th><th>Cache</th><th>Fallback</th><th>Result</th>
            </tr>
          </thead>
          <tbody>
            {traces.map((t) => (
              <Fragment key={t.request_id}>
                <tr>
                  <td>
                    <button className="link" aria-expanded={open === t.request_id}
                      onClick={() => setOpen(open === t.request_id ? null : t.request_id)}>
                      {time(t.created_at)}
                    </button>
                  </td>
                  <td>{t.team ?? "(deleted)"} <span className="muted">{t.team_id.slice(0, 4)}</span></td>
                  <td>{t.policy}</td>
                  <td>{t.model ? `${t.provider}: ${t.model}` : t.cache === "hit" ? "cache" : "–"}</td>
                  <td className="number">{count(t.total_tokens)}</td>
                  <td className="number">{rupees(t.cost_inr)}</td>
                  <td className="number">{duration(t.latency_ms)}</td>
                  <td>{t.cache ?? "–"}</td>
                  <td>{t.fallback ? "yes" : "no"}</td>
                  <td className={isError(t) ? "error" : ""}>{t.outcome}</td>
                </tr>
                {open === t.request_id && (
                  <tr><td colSpan="10"><Details trace={t} /></td></tr>
                )}
              </Fragment>
            ))}
          </tbody>
        </table>
        {!traces.length && <p className="muted">No requests found.</p>}
      </div>
      {more && <button onClick={() => load(traces.at(-1))}>Show older</button>}
    </>
  );
}
