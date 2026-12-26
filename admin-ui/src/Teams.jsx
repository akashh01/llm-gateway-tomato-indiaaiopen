import { useState } from "react";
import { api, useApi } from "./api.js";
import { count, rupees, time } from "./format.js";
import Keys from "./Keys.jsx";
import TeamForm from "./TeamForm.jsx";

export default function Teams({ role }) {
  const [search, setSearch] = useState("");
  const [selected, setSelected] = useState(null); // a team's id, or "new"
  const { data: teams, error, reload } = useApi(`/teams?search=${encodeURIComponent(search)}`);
  const team = teams?.find((t) => t.id === selected);
  const mayEdit = role === "admin" || !team || team.created_by === "judge";

  async function save(values) {
    if (team) await api(`/teams/${team.id}`, { method: "PATCH", body: values });
    else setSelected((await api("/teams", { method: "POST", body: values })).id);
    reload();
  }

  return (
    <>
      <div className="row">
        <h1>Teams</h1>
        <input type="search" aria-label="Search by name" placeholder="Search by name"
          value={search} onChange={(e) => setSearch(e.target.value)} />
        <button className="primary" onClick={() => setSelected("new")}>New team</button>
      </div>
      {role === "judge" && (
        <p className="muted">
          This is the test login. You can create teams with a budget of up to ₹50, and change the
          teams made with it.
        </p>
      )}
      {error && <p className="error" role="alert">{error}</p>}
      {(team || selected === "new") && (
        <section key={selected} className="card">
          <div className="row">
            <h2>{team ? team.name : "New team"}</h2>
            <button onClick={() => setSelected(null)}>Close</button>
          </div>
          {!mayEdit && <p className="muted">The test login can only view this team.</p>}
          <TeamForm team={team} role={role} disabled={!mayEdit} onSave={save} />
          {team && <Keys teamId={team.id} disabled={!mayEdit} />}
        </section>
      )}
      <div className="card scroll">
        <table>
          <thead>
            <tr>
              <th>Team</th><th>Policy</th><th className="number">Spent this month</th>
              <th className="number">Budget</th><th className="number">Token budget</th>
              <th>Blocked topics</th><th>Made by</th><th>Created</th>
            </tr>
          </thead>
          <tbody>
            {teams?.map((t) => (
              <tr key={t.id}>
                <td>
                  <button className="link" onClick={() => { setSelected(t.id); window.scrollTo(0, 0); }}>
                    {t.name}
                  </button>{" "}
                  <span className="muted">{t.id.slice(0, 4)}</span>
                </td>
                <td>{t.policy}</td>
                <td className="number">{rupees(t.spent_inr)}</td>
                <td className="number">{t.budget_inr == null ? "no limit" : rupees(t.budget_inr)}</td>
                <td className="number">
                  {t.budget_tokens == null
                    ? "no limit" : `${count(t.spent_tokens)} / ${count(t.budget_tokens)}`}
                </td>
                <td>{t.blocked_topics.join(", ") || "–"}</td>
                <td>{t.created_by}</td>
                <td>{time(t.created_at)}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {teams?.length === 0 && <p className="muted">No teams found.</p>}
      </div>
      {teams?.length === 200 && <p className="muted">Showing the 200 newest. Search to find others.</p>}
    </>
  );
}
