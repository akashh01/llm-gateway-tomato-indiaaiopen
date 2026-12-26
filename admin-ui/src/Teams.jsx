import { Fragment, useState } from "react";
import { api, useApi } from "./api.js";
import { Meter } from "./Charts.jsx";
import Drawer from "./Drawer.jsx";
import { count, rupees, time } from "./format.js";
import Icon from "./Icon.jsx";
import Keys from "./Keys.jsx";
import TeamForm from "./TeamForm.jsx";

function Budget({ team }) {
  if (team.budget_inr == null) return <>{rupees(team.spent_inr)} <span className="muted">no limit</span></>;
  const text = `${rupees(team.spent_inr)} of ${rupees(team.budget_inr)}`;
  const share = Number(team.budget_inr) ? team.spent_inr / team.budget_inr : 1;
  return <>{text}<Meter share={share} color={share >= 0.9 ? "red" : "blue"} label={text} /></>;
}

export default function Teams({ role }) {
  const [search, setSearch] = useState("");
  const [selected, setSelected] = useState(null); // a team's id, or "new"
  const [tab, setTab] = useState("settings");
  const { data: teams, error, reload } = useApi(`/teams?search=${encodeURIComponent(search)}`);
  const team = teams?.find((t) => t.id === selected);
  const mayEdit = role === "admin" || !team || team.created_by === "judge";

  function show(id) {
    setSelected(id);
    setTab("settings");
  }
  async function save(values) {
    if (team) await api(`/teams/${team.id}`, { method: "PATCH", body: values });
    else {
      setSelected((await api("/teams", { method: "POST", body: values })).id);
      setTab("keys"); // a new team can do nothing until it has one
    }
    reload();
  }

  return (
    <>
      <div className="page-head">
        <div>
          <h1>Teams</h1>
          <p className="muted">Budgets, routing, guardrails and API keys</p>
        </div>
        <button className="primary" onClick={() => show("new")}><Icon name="plus" />New team</button>
      </div>
      {role === "judge" && (
        <p className="notice">
          This is the test login. You can create teams with a budget of up to ₹50, and change the
          teams made with it.
        </p>
      )}
      {error && <p className="error" role="alert">{error}</p>}
      <label className="search">
        <Icon name="search" />
        <input type="search" aria-label="Search by name" placeholder="Search by name"
          value={search} onChange={(e) => setSearch(e.target.value)} />
      </label>
      <div className="card scroll">
        <table className="clickable">
          <thead>
            <tr>
              <th>Team</th><th>Policy</th><th>Spent this month</th>
              <th className="number">Token budget</th><th>Blocked topics</th><th>Cache</th>
              <th>Made by</th><th>Created</th>
            </tr>
          </thead>
          <tbody>
            {teams?.map((t) => (
              <tr key={t.id} onClick={() => show(t.id)}>
                <td><button className="link">{t.name}</button> <code>{t.id.slice(0, 4)}</code></td>
                <td><span className="badge">{t.policy}</span></td>
                <td><Budget team={t} /></td>
                <td className="number">
                  {t.budget_tokens == null
                    ? "no limit" : `${count(t.spent_tokens)} / ${count(t.budget_tokens)}`}
                </td>
                <td>
                  {t.blocked_topics.map((topic) => (
                    <Fragment key={topic}><span className="badge warn">{topic}</span>{" "}</Fragment>
                  ))}
                  {!t.blocked_topics.length && "–"}
                </td>
                <td>{t.cache_enabled ? "on" : "off"}</td>
                <td>{t.created_by}</td>
                <td>{time(t.created_at)}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {teams?.length === 0 && <p className="empty">No teams found.</p>}
      </div>
      {teams?.length === 200 && <p className="muted">Showing the 200 newest. Search to find others.</p>}
      {(team || selected === "new") && (
        <Drawer title={team ? team.name : "New team"} onClose={() => setSelected(null)}
          subtitle={team ? team.id : "You can create its API keys next"}>
          {!mayEdit && <p className="notice">The test login can only view this team.</p>}
          {team && (
            <div className="segments" role="group" aria-label="Section">
              {["settings", "keys"].map((name) => (
                <button key={name} aria-pressed={tab === name} onClick={() => setTab(name)}>
                  {name === "keys" ? "API keys" : "Settings"}
                </button>
              ))}
            </div>
          )}
          {/* Hidden, not removed, so that changing tabs keeps what was typed. */}
          <div key={selected} hidden={tab !== "settings"}>
            <TeamForm team={team} role={role} disabled={!mayEdit} onSave={save} />
          </div>
          {team && <div hidden={tab !== "keys"}><Keys teamId={team.id} disabled={!mayEdit} /></div>}
        </Drawer>
      )}
    </>
  );
}
