import { useState } from "react";
import { useApi } from "./api.js";
import { count, duration, percent, rupees } from "./format.js";

const PERIODS = { 1: "Last hour", 24: "Last 24 hours", 168: "Last 7 days", 720: "Last 30 days" };

function Tile({ label, value, note }) {
  return (
    <div className="card tile">
      <span className="muted">{label}</span>
      <strong>{value}</strong>
      <span className="muted">{note}</span>
    </div>
  );
}

export default function Dashboard() {
  const [hours, setHours] = useState(24);
  const { data, error, reload } = useApi(`/stats?hours=${hours}`);
  const total = data?.total;

  return (
    <>
      <div className="row">
        <h1>Dashboard</h1>
        <select aria-label="Period" value={hours} onChange={(e) => setHours(e.target.value)}>
          {Object.entries(PERIODS).map(([value, label]) => (
            <option key={value} value={value}>{label}</option>
          ))}
        </select>
        <button onClick={reload}>Refresh</button>
      </div>
      {error && <p className="error" role="alert">{error}</p>}
      {total && (
        <>
          <div className="tiles">
            <Tile label="Requests" value={count(total.requests)} note={`${count(total.refused)} refused`} />
            <Tile label="p50 latency" value={duration(total.p50_ms)} note="half are faster" />
            <Tile label="p95 latency" value={duration(total.p95_ms)} note="95% are faster" />
            <Tile label="Error rate" value={percent(total.error_rate)} note={`${count(total.errors)} errors`} />
            <Tile label="Spend" value={rupees(total.cost_inr)} note={`${count(total.tokens)} tokens`} />
            <Tile label="Cache hit rate" value={percent(total.cache_hit_rate)}
              note={`${count(total.cache_hits)} hits, ${count(total.cache_misses)} misses`} />
          </div>
          <h2>By team</h2>
          <div className="card scroll">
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
                {data.teams.map((team) => (
                  <tr key={team.team_id}>
                    <td>
                      <a href={`#traces?team=${team.team_id}`}>{team.team ?? "(deleted)"}</a>{" "}
                      <span className="muted">{team.team_id.slice(0, 4)}</span>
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
            {!data.teams.length && <p className="muted">No requests in this period.</p>}
          </div>
          <p className="muted">
            Latency covers successful requests that reached a provider, not cache hits. Errors are
            failures on our side. Refused means over a limit, a blocked topic or an invalid request.
            {data.teams.length === 100 && " Showing the 100 teams that spent the most."}
          </p>
        </>
      )}
    </>
  );
}
