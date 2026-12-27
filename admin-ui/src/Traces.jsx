import { Fragment, useEffect, useState } from "react";
import { api } from "./api.js";
import Drawer from "./Drawer.jsx";
import { count, duration, rupees, shortTime, time } from "./format.js";
import Icon from "./Icon.jsx";

const PAGE = 50;
const FILTERS = {
  all: "All", errors: "Errors", refused: "Refused", fallbacks: "Fallbacks",
  cache_hits: "Cache hits",
};

// Yes/no questions of the gateway itself.
const CHECKS = {
  "same question": "Cache: is it the same question?",
  "blocked topics": "Guardrail: is it about a blocked topic?",
};

const answeredBy = (t) =>
  t.model ? `${t.provider}: ${t.model}` : t.cache === "hit" ? "cache" : "–";
const isError = (t) => t.status >= 500 || t.outcome.startsWith("stream_");

function Result({ trace }) {
  const kind = isError(trace) ? "bad" : trace.status >= 400 ? "warn" : "good";
  return <span className={`badge ${kind}`}>{trace.outcome.replaceAll("_", " ")}</span>;
}

function Facts({ title, facts }) {
  return (
    <section>
      <h3>{title}</h3>
      <dl>
        {Object.entries(facts).map(([name, value]) => (
          <Fragment key={name}><dt>{name}</dt><dd>{value}</dd></Fragment>
        ))}
      </dl>
    </section>
  );
}

function Details({ trace: t }) {
  return (
    <>
      <div className="summary">
        <div><span className="muted">Result</span><Result trace={t} /></div>
        <div><span className="muted">Latency</span><b>{duration(t.latency_ms)}</b></div>
        <div><span className="muted">Cost</span><b>{rupees(t.cost_inr)}</b></div>
        <div><span className="muted">Tokens</span><b>{count(t.total_tokens)}</b></div>
      </div>
      <section>
        <h3>Models tried</h3>
        {t.attempts.length > 0 ? (
          <ol className="attempts">
            {t.attempts.map((a, i) => (
              <li key={i}>
                {a.model}
                <span className={`badge ${a.result === "ok" ? "good" : "bad"}`}>
                  {a.result.replaceAll("_", " ")}
                </span>
              </li>
            ))}
          </ol>
        ) : (
          <p className="muted">
            {t.cache === "hit" ? "None. The answer came from the cache." : "None. It stopped before that."}
          </p>
        )}
      </section>
      {t.checks?.length > 0 && (
        <section>
          <h3>Asked a small model</h3>
          <ol className="attempts">
            {t.checks.map((c, i) => (
              <li key={i}>
                {CHECKS[c.purpose] ?? c.purpose}
                <span className={`badge ${c.answer === "failed" ? "bad" : ""}`}>{c.answer}</span>
                <span className="muted">
                  {c.model && `${c.model}, `}{duration(c.latency_ms)}, {rupees(c.cost_inr)}
                </span>
              </li>
            ))}
          </ol>
          <p className="muted">These checks are part of the cost and latency above.</p>
        </section>
      )}
      <Facts title="Request" facts={{
        Id: <code>{t.request_id}</code>,
        Team: t.team ?? "(deleted)",
        Time: time(t.created_at),
        "Asked for": `${t.requested_model}${t.stream ? " (streamed)" : ""}`,
        Policy: t.policy,
        Prompt: t.prompt ? `${t.prompt}, version ${t.prompt_version}` : "–",
        "HTTP status": t.status,
      }} />
      <Facts title="Answer" facts={{
        "Answered by": answeredBy(t),
        "Fallback used": t.fallback ? "yes" : "no",
        "First token": duration(t.first_token_ms),
        Tokens: `${count(t.prompt_tokens)} in, ${count(t.completion_tokens)} out` +
          (t.usage_estimated ? " (estimated)" : ""),
      }} />
      <Facts title="Guardrails and cache" facts={{
        "Personal data hidden":
          Object.entries(t.redactions ?? {}).map(([kind, n]) => `${n} ${kind}`).join(", ") || "none",
        "JSON repaired": t.output_repaired ? "yes" : "no",
        Cache: t.cache ?? "–",
        "Cache similarity": t.cache_similarity?.toFixed(3) ?? "–",
      }} />
    </>
  );
}

export default function Traces({ teamId, runId }) {
  const [show, setShow] = useState("all");
  const [traces, setTraces] = useState([]);
  const [more, setMore] = useState(false);
  const [open, setOpen] = useState(null);
  const [error, setError] = useState(null);

  async function load(last) {
    const query = new URLSearchParams({ show, limit: PAGE });
    if (teamId) query.set("team_id", teamId);
    if (runId) query.set("run_id", runId);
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

  const opened = traces.find((t) => t.request_id === open);

  return (
    <>
      <div className="page-head">
        <div>
          <h1>Traces</h1>
          <p className="muted">Every request, newest first. Click one to see what happened.</p>
        </div>
        <button onClick={() => load()}><Icon name="refresh" />Refresh</button>
      </div>
      <div className="row">
        <div className="segments" role="group" aria-label="Show">
          {Object.entries(FILTERS).map(([value, label]) => (
            <button key={value} aria-pressed={show === value} onClick={() => setShow(value)}>
              {label}
            </button>
          ))}
        </div>
        {(teamId || runId) && (
          <a href="#traces">{runId ? "One conversation or eval only" : "One team only"}. Show all</a>
        )}
      </div>
      {error && <p className="error" role="alert">{error}</p>}
      <div className="card scroll">
        <table className="clickable">
          <thead>
            <tr>
              <th>Time</th><th>Result</th><th>Team</th><th>Policy</th><th>Answered by</th>
              <th className="number">Tokens</th><th className="number">Cost</th>
              <th className="number">Latency</th>
            </tr>
          </thead>
          <tbody>
            {traces.map((t) => (
              <tr key={t.request_id} onClick={() => setOpen(t.request_id)}>
                <td><button className="link">{shortTime(t.created_at)}</button></td>
                <td><Result trace={t} /></td>
                <td>{t.team ?? "(deleted)"} <code>{t.team_id.slice(0, 4)}</code></td>
                <td>{t.policy}</td>
                <td>{t.model ?? answeredBy(t)}{t.fallback && <> <span className="badge">fallback</span></>}</td>
                <td className="number">{count(t.total_tokens)}</td>
                <td className="number">{rupees(t.cost_inr)}</td>
                <td className="number">{duration(t.latency_ms)}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {!traces.length && <p className="empty">No requests found.</p>}
      </div>
      {more && <button onClick={() => load(traces.at(-1))}>Show older</button>}
      {opened && (
        <Drawer title="Request details" subtitle={time(opened.created_at)} onClose={() => setOpen(null)}>
          <Details trace={opened} />
        </Drawer>
      )}
    </>
  );
}
