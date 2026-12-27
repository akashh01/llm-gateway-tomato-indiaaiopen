import { useState } from "react";
import { api, useApi } from "./api.js";
import Drawer from "./Drawer.jsx";
import { time } from "./format.js";
import Icon from "./Icon.jsx";
import TeamPicker, { mayEdit } from "./TeamPicker.jsx";

const variablesOf = (template) =>
  [...new Set([...template.matchAll(/\{\{\s*(\w+)\s*\}\}/g)].map((match) => match[1]))];

function Template({ value, onChange, rows = 10 }) {
  const names = variablesOf(value);
  return (
    <label>
      Text, with blanks written as {"{{name}}"}
      <textarea name="template" required maxLength="20000" rows={rows} value={value}
        onChange={(e) => onChange(e.target.value)} />
      <span className="muted">Variables: {names.join(", ") || "none"}</span>
    </label>
  );
}

function NewPrompt({ role, onCreated }) {
  const [template, setTemplate] = useState("");
  const [error, setError] = useState(null);

  async function submit(event) {
    event.preventDefault();
    const form = new FormData(event.target);
    try {
      const body = { name: form.get("name"), template };
      onCreated((await api(`/teams/${form.get("team")}/prompts`, { method: "POST", body })).id);
    } catch (e) {
      setError(e.message);
    }
  }
  return (
    <form className="form" onSubmit={submit}>
      <TeamPicker role={role} />
      <label>
        Name, which apps use to ask for it
        <input name="name" required pattern="[a-z0-9][a-z0-9_\-]{0,63}" placeholder="order-summary"
          title="Small letters, digits, - and _" />
      </label>
      <Template value={template} onChange={setTemplate} />
      {error && <p className="error" role="alert">{error}</p>}
      <button className="primary">Create prompt</button>
    </form>
  );
}

function Versions({ prompt, editable, onChanged }) {
  const { data: versions, reload } = useApi(`/prompts/${prompt.id}/versions`);
  const [draft, setDraft] = useState(null);
  const [error, setError] = useState(null);
  const live = versions?.find((v) => v.version === prompt.live_version);

  async function run(action) {
    try {
      setError(null);
      await action();
      reload();
      onChanged();
    } catch (e) {
      setError(e.message);
    }
  }
  const save = (event) => {
    event.preventDefault();
    run(async () => {
      await api(`/prompts/${prompt.id}/versions`, { method: "POST", body: { template: draft } });
      setDraft(null);
    });
  };
  const promote = (v) => {
    const added = v.variables.filter((name) => !live?.variables.includes(name));
    const warning = added.length
      ? `\n\nIt needs new variables: ${added.join(", ")}. Requests that do not send them will fail.`
      : "";
    if (window.confirm(`Make version ${v.version} live for every app that uses this prompt?${warning}`)) {
      run(() => api(`/prompts/${prompt.id}/promote`, { method: "POST", body: { version: v.version } }));
    }
  };

  return (
    <>
      {error && <p className="error" role="alert">{error}</p>}
      {editable && draft === null && (
        <button className="fit" onClick={() => setDraft(versions?.[0]?.template ?? "")}>
          <Icon name="plus" />New version
        </button>
      )}
      {draft !== null && (
        <form className="form" onSubmit={save}>
          <Template value={draft} onChange={setDraft} rows={14} />
          <div className="row">
            <button className="primary">Save as a new version</button>
            <button type="button" onClick={() => setDraft(null)}>Cancel</button>
            <span className="muted">Saving does not make it live.</span>
          </div>
        </form>
      )}
      {versions?.map((v) => (
        <section key={v.version} className="version">
          <div className="row">
            <h3>Version {v.version}</h3>
            {v.version === prompt.live_version && <span className="badge good">live</span>}
            <span className="muted grow">{time(v.created_at)}, by {v.created_by}</span>
            {editable && v.version !== prompt.live_version && (
              <button onClick={() => promote(v)}>Promote</button>
            )}
          </div>
          <pre>{v.template}</pre>
        </section>
      ))}
      <section>
        <h3>How an app uses it</h3>
        <pre>{JSON.stringify({
          model: "auto",
          prompt: {
            name: prompt.name,
            variables: Object.fromEntries((live?.variables ?? []).map((name) => [name, "..."])),
          },
          messages: [{ role: "user", content: "..." }],
        }, null, 2)}</pre>
      </section>
    </>
  );
}

export default function Prompts({ role }) {
  const { data: prompts, error, reload } = useApi("/prompts");
  const [selected, setSelected] = useState(null); // a prompt's id, or "new"
  const prompt = prompts?.find((p) => p.id === selected);

  return (
    <>
      <div className="page-head">
        <div>
          <h1>Prompts</h1>
          <p className="muted">Each team&apos;s prompts. Promoting a version needs no deploy.</p>
        </div>
        <button className="primary" onClick={() => setSelected("new")}><Icon name="plus" />New prompt</button>
      </div>
      {error && <p className="error" role="alert">{error}</p>}
      <div className="card scroll">
        <table className="clickable">
          <thead>
            <tr>
              <th>Prompt</th><th>Team</th><th>Live version</th><th>Newest version</th><th>Live since</th>
            </tr>
          </thead>
          <tbody>
            {prompts?.map((p) => (
              <tr key={p.id} onClick={() => setSelected(p.id)}>
                <td><button className="link">{p.name}</button></td>
                <td>{p.team} <code>{p.team_id.slice(0, 4)}</code></td>
                <td><span className="badge good">v{p.live_version}</span></td>
                <td>v{p.latest_version}</td>
                <td>{time(p.live_since)}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {prompts?.length === 0 && <p className="empty">No prompts yet.</p>}
      </div>
      {(prompt || selected === "new") && (
        <Drawer title={prompt ? prompt.name : "New prompt"} onClose={() => setSelected(null)}
          subtitle={prompt ? prompt.team : "Version 1 is live at once"}>
          {prompt ? (
            <>
              {!mayEdit(role, prompt) && (
                <p className="notice">The test login can only view this team&apos;s prompts.</p>
              )}
              <Versions prompt={prompt} editable={mayEdit(role, prompt)} onChanged={reload} />
            </>
          ) : (
            <NewPrompt role={role} onCreated={(id) => { setSelected(id); reload(); }} />
          )}
        </Drawer>
      )}
    </>
  );
}
