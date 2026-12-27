import { useState } from "react";
import { useApi } from "./api.js";
import { Columns, Meter } from "./Charts.jsx";
import { count, duration, percent, rupees } from "./format.js";
import Icon from "./Icon.jsx";

const PERIODS = { 1: "1 hour", 24: "24 hours", 168: "7 days", 720: "30 days" };
const REQUESTS = [
  { key: "answered", name: "Answered by a model", color: "blue" },
  { key: "cache_hits", name: "From the cache", color: "aqua" },
  { key: "refused", name: "Refused", color: "violet" },
  { key: "errors", name: "Errors", color: "red" },
];
const SPEND = [{ key: "cost_inr", name: "Spend", color: "blue" }];

function Tile({ label, value, note }) {
  return (
    <div className="card tile">
      <span>{label}</span>
      <strong>{value}</strong>
      <span className="muted">{note}</span>
    </div>
  );
}

function Models({ models }) {
  const most = Math.max(...models.map((m) => m.cost_inr));
  return (
    <section className="card">
      <div className="card-head"><h2>Spend by model</h2></div>
      {models.map((m) => (
        <div key={`${m.provider}/${m.model}`} className="model">
          <span><b>{m.model}</b> <span className="muted">{m.provider}</span></span>
          <span>{rupees(m.cost_inr)}</span>
          <Meter share={most ? m.cost_inr / most : 0} label={`${m.model}: ${rupees(m.cost_inr)}`} />
          <span className="muted">{count(m.requests)} requests, {count(m.tokens)} tokens</span>
        </div>
      ))}
      {!models.length && <p className="empty">No model was used in this period.</p>}
    </section>
  );
}

function TeamTable({ teams }) {
  return (
    <section className="card">
      <div className="card-head"><h2>Teams</h2></div>
      <div className="scroll">
        <table>
          <thead>
            <tr>
              <th>Team</th>
              <th className="number">Spend</th>
              <th className="number">Requests</th>
              <th className="number">p50</th>
              <th className="number">p95</th>
              <th className="number">Error rate</th>
              <th className="number">Refused</th>
              <th className="number">Fallbacks</th>
              <th className="number">Cache hits</th>
            </tr>
          </thead>
          <tbody>
            {teams.map((team) => (
              <tr key={team.team_id}>
                <td>
                  <a href={`#traces?team=${team.team_id}`}>{team.team ?? "(deleted)"}</a>{" "}
                  <code>{team.team_id.slice(0, 4)}</code>
                </td>
                <td className="number">{rupees(team.cost_inr)}</td>
                <td className="number">{count(team.requests)}</td>
                <td className="number">{duration(team.p50_ms)}</td>
                <td className="number">{duration(team.p95_ms)}</td>
                <td className="number">{percent(team.error_rate)}</td>
                <td className="number">{count(team.refused)}</td>
                <td className="number">{count(team.fallbacks)}</td>
                <td className="number">{percent(team.cache_hit_rate)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {!teams.length && <p className="empty">No requests in this period.</p>}
      {teams.length === 100 && <p className="muted">Showing the 100 teams that spent the most.</p>}
    </section>
  );
}

export default function Dashboard({ user }) {
  const [hours, setHours] = useState(24);
  const { data, error, reload } = useApi(`/stats?hours=${hours}`);
  const total = data?.total;
  const byDay = hours > 24;
  // `full` is for the tooltip and the table. The axis has less room.
  const when = (iso, full) => new Date(iso).toLocaleString("en-IN", {
    ...((byDay || full) && { day: "numeric", month: "short" }),
    ...((!byDay || (full && hours < 720)) && { hour: "numeric", minute: "2-digit" }),
  });

  return (
    <>
      <div className="page-head">
        <div>
          <h1>Dashboard</h1>
          <p className="muted">Spend, speed and failures {user.is_admin ? "across all teams" : "of your team"}</p>
        </div>
        <div className="segments" role="group" aria-label="Period">
          {Object.entries(PERIODS).map(([value, label]) => (
            <button key={value} aria-pressed={hours === Number(value)}
              onClick={() => setHours(Number(value))}>{label}</button>
          ))}
        </div>
        <button onClick={reload}><Icon name="refresh" />Refresh</button>
      </div>
      {error && <p className="error" role="alert">{error}</p>}
      {total && (
        <>
          <div className="tiles">
            <Tile label="Spend" value={rupees(total.cost_inr)} note={`${count(total.tokens)} tokens`} />
            <Tile label="Requests" value={count(total.requests)} note={`${count(total.refused)} refused`} />
            <Tile label="p50 latency" value={duration(total.p50_ms)} note="half are faster" />
            <Tile label="p95 latency" value={duration(total.p95_ms)} note="95% are faster" />
            <Tile label="Error rate" value={percent(total.error_rate)} note={`${count(total.errors)} errors`} />
            <Tile label="Cache hit rate" value={percent(total.cache_hit_rate)}
              note={`${count(total.cache_hits)} hits, ${count(total.cache_misses)} misses`} />
          </div>
          <Columns title="Requests" rows={data.timeline} series={REQUESTS} format={count} when={when} />
          <div className="halves">
            <Columns title="Spend" rows={data.timeline} series={SPEND} format={rupees} when={when} />
            <Models models={data.models} />
          </div>
          {user.is_admin && <TeamTable teams={data.teams} />}
          <p className="muted">
            Latency covers successful requests that reached a provider, not cache hits. Errors are
            failures on our side. Refused means over a limit, a blocked topic or an invalid request.
            Spend by model leaves out the small checks made for cached or refused requests.
          </p>
        </>
      )}
    </>
  );
}
