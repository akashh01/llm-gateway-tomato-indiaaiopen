import { useEffect, useState } from "react";
import { api, useApi } from "./api.js";
import { Meter } from "./Charts.jsx";
import Drawer from "./Drawer.jsx";
import { duration, percent, rupees, shortTime } from "./format.js";
import Icon from "./Icon.jsx";
import TeamPicker, { mayEdit } from "./TeamPicker.jsx";

const unfinished = (run) => run.status === "queued" || run.status === "running";
const KIND = { done: "good", failed: "bad" };
const EXAMPLE = [
  { variables: { item: "Veg thali" }, input: "It arrived cold.", expected: "approve" },
  { variables: { item: "Cold coffee" }, input: "I changed my mind.", expected: "reject" },
];

function Status({ run }) {
  const done = run.summary.reduce((sum, s) => sum + s.answered, 0);
  const all = run.cases * run.versions.length * run.models.length;
  return (
    <span className={`badge ${KIND[run.status] ?? "warn"}`}>
      {run.status}{run.status === "running" && ` ${done}/${all}`}
    </span>
  );
}

function Summary({ run }) {
  return (
    <div className="scroll">
      <table>
        <thead>
          <tr>
            <th>Model</th><th>Version</th><th>Accuracy</th>
            <th className="number">Average latency</th><th className="number">Cost</th>
            <th className="number">Failed calls</th>
          </tr>
        </thead>
        <tbody>
          {run.summary.map((s) => (
            <tr key={`${s.model} ${s.version}`}>
              <td>{s.model}</td>
              <td>v{s.version}</td>
              <td>
                {percent(s.accuracy)} <span className="muted">{s.correct} of {s.answered - s.failed}</span>
                <Meter share={s.accuracy ?? 0} label={`Accuracy ${percent(s.accuracy)}`} />
              </td>
              <td className="number">{duration(s.latency_ms)}</td>
              <td className="number">{rupees(s.cost_inr)}</td>
              <td className="number">{s.failed}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Run({ id }) {
  const { data: run, reload } = useApi(`/evals/${id}`);
  useRefresh(run && unfinished(run), reload);
  if (!run) return null;
  const cases = Object.groupBy(run.results, (r) => r.case_no);
  return (
    <>
      <div className="row">
        <Status run={run} />
        <span className="muted">Dataset {run.dataset}, {run.cases} cases</span>
        <a href={`#traces?run=${run.id}`}>See its traces</a>
      </div>
      {run.error && <p className="error">{run.error}</p>}
      <Summary run={run} />
      {Object.entries(cases).map(([number, results]) => (
        <section key={number} className="version">
          <h3>{Number(number) + 1}. {results[0].input}</h3>
          <p className="muted">
            {Object.entries(results[0].variables).map(([name, value]) => `${name}: ${value}`).join(", ")}
          </p>
          <p>Expected: <b>{results[0].expected}</b></p>
          <div className="answers">
            {results.map((r) => (
              <div key={`${r.model} ${r.version}`}>
                <span className="muted">{r.model}, v{r.version}</span>
                <span className={`badge ${r.correct ? "good" : "bad"}`}>
                  {r.correct ? "right" : r.error ? "failed" : "wrong"}
                </span>
                <span>{r.error ?? (r.answer.slice(0, 200) || "(empty)")}</span>
              </div>
            ))}
          </div>
        </section>
      ))}
    </>
  );
}

/** Calls reload() every 2 seconds while `active`. */
function useRefresh(active, reload) {
  useEffect(() => {
    if (!active) return undefined;
    const timer = setInterval(reload, 2000);
    return () => clearInterval(timer);
  }, [active, reload]);
}

function Choices({ legend, name, options }) {
  return (
    <fieldset className="choices">
      <legend>{legend}</legend>
      {options.map((o) => (
        <label key={o.value} className="check">
          <input type="checkbox" name={name} value={o.value} disabled={o.disabled}
            defaultChecked={o.checked} />
          {o.label}
        </label>
      ))}
    </fieldset>
  );
}

function NewRun({ role, onStarted }) {
  const [team, setTeam] = useState("");
  const [name, setName] = useState("");
  const [error, setError] = useState(null);
  const { data: prompts } = useApi("/prompts");
  const { data: datasets } = useApi("/datasets");
  const { data: models } = useApi("/models");
  const own = prompts?.filter((p) => p.team_id === team) ?? [];
  const sets = datasets?.filter((d) => d.team_id === team) ?? [];
  const prompt = own.find((p) => p.name === name);
  const ready = models?.filter((m) => m.ready) ?? [];

  async function submit(event) {
    event.preventDefault();
    const form = new FormData(event.target);
    const body = {
      prompt: name, versions: form.getAll("versions").map(Number), models: form.getAll("models"),
      dataset_id: form.get("dataset"),
    };
    if (!body.versions.length || !body.models.length) {
      setError("Choose at least one version and one model.");
      return;
    }
    if (body.versions.length > 2 || body.models.length > 2) {
      setError("Choose at most two versions and two models.");
      return;
    }
    try {
      onStarted((await api(`/teams/${team}/evals`, { method: "POST", body })).id);
    } catch (e) {
      setError(e.message);
    }
  }

  return (
    <form className="form" onSubmit={submit}>
      <TeamPicker role={role} value={team} onChange={(id) => { setTeam(id); setName(""); }} />
      <label>
        Prompt
        <select required value={name} onChange={(e) => setName(e.target.value)}>
          <option value="">Choose a prompt</option>
          {own.map((p) => <option key={p.id}>{p.name}</option>)}
        </select>
      </label>
      {prompt && (
        <Choices key={prompt.id} legend="Versions, at most two" name="versions"
          options={Array.from({ length: prompt.latest_version }, (_, i) => prompt.latest_version - i)
            .map((v) => ({
              value: v, checked: v > prompt.latest_version - 2,
              label: `Version ${v}${v === prompt.live_version ? " (live)" : ""}`,
            }))} />
      )}
      <label>
        Dataset
        <select name="dataset" required>
          {sets.map((d) => <option key={d.id} value={d.id}>{d.name} ({d.cases.length} cases)</option>)}
        </select>
      </label>
      {models && (
        <Choices legend="Models, at most two" name="models" options={models.map((m) => ({
          value: m.name, disabled: !m.ready, checked: ready.slice(0, 2).includes(m),
          label: `${m.name}${m.ready ? "" : " (no key)"}`,
        }))} />
      )}
      {error && <p className="error" role="alert">{error}</p>}
      <button className="primary">Start</button>
      <p className="muted">
        The calls are paid from this team&apos;s budget. An answer is right if it equals the expected
        one, not counting capitals and punctuation around it.
      </p>
    </form>
  );
}

function Dataset({ dataset, role, onSaved }) {
  const editable = !dataset || mayEdit(role, dataset);
  const [error, setError] = useState(null);

  async function submit(event) {
    event.preventDefault();
    const form = new FormData(event.target);
    try {
      const cases = JSON.parse(form.get("cases"));
      if (dataset) await api(`/datasets/${dataset.id}`, { method: "PUT", body: { cases } });
      else {
        await api(`/teams/${form.get("team")}/datasets`, {
          method: "POST", body: { name: form.get("name"), cases },
        });
      }
      onSaved();
    } catch (e) {
      setError(e.message);
    }
  }
  return (
    <form className="form" onSubmit={submit}>
      {!dataset && <TeamPicker role={role} />}
      {!dataset && (
        <label>
          Name
          <input name="name" required pattern="[a-z0-9][a-z0-9_\-]{0,63}" placeholder="refund-cases"
            title="Small letters, digits, - and _" />
        </label>
      )}
      <label>
        Cases as JSON: the prompt&apos;s variables, the user&apos;s message and the right answer
        <textarea name="cases" rows="24" required readOnly={!editable} spellCheck="false"
          defaultValue={JSON.stringify(dataset?.cases ?? EXAMPLE, null, 2)} />
      </label>
      {error && <p className="error" role="alert">{error}</p>}
      {editable && <button className="primary">Save dataset</button>}
    </form>
  );
}

export default function Evals({ role }) {
  const { data: runs, error, reload } = useApi("/evals");
  const { data: datasets, reload: reloadDatasets } = useApi("/datasets");
  const [open, setOpen] = useState(null); // { run }, { dataset }, or { form: "run" | "dataset" }
  useRefresh(runs?.some(unfinished), reload);
  const run = runs?.find((r) => r.id === open?.run);
  const close = () => setOpen(null);

  return (
    <>
      <div className="page-head">
        <div>
          <h1>Evals</h1>
          <p className="muted">Compare prompt versions and models before you promote one</p>
        </div>
        <button className="primary" onClick={() => setOpen({ form: "run" })}><Icon name="plus" />New run</button>
      </div>
      {error && <p className="error" role="alert">{error}</p>}
      <section className="card">
        <div className="card-head"><h2>Runs</h2></div>
        <div className="scroll">
          <table className="clickable">
            <thead>
              <tr>
                <th>Started</th><th>Prompt</th><th>Team</th><th>Versions</th><th>Status</th><th>Best</th>
              </tr>
            </thead>
            <tbody>
              {runs?.map((r) => {
                const best = r.summary.toSorted((a, b) => b.accuracy - a.accuracy || a.cost_inr - b.cost_inr)[0];
                return (
                  <tr key={r.id} onClick={() => setOpen({ run: r.id })}>
                    <td><button className="link">{shortTime(r.created_at)}</button></td>
                    <td>{r.prompt}</td>
                    <td>{r.team} <code>{r.team_id.slice(0, 4)}</code></td>
                    <td>{r.versions.map((v) => `v${v}`).join(", ")}</td>
                    <td><Status run={r} /></td>
                    <td>{r.status === "done" && best
                      ? `v${best.version} on ${best.model}, ${percent(best.accuracy)}` : "–"}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
        {runs?.length === 0 && <p className="empty">No runs yet.</p>}
      </section>
      <section className="card">
        <div className="card-head">
          <h2>Datasets</h2>
          <button onClick={() => setOpen({ form: "dataset" })}><Icon name="plus" />New dataset</button>
        </div>
        <div className="scroll">
          <table className="clickable">
            <thead><tr><th>Dataset</th><th>Team</th><th className="number">Cases</th></tr></thead>
            <tbody>
              {datasets?.map((d) => (
                <tr key={d.id} onClick={() => setOpen({ dataset: d })}>
                  <td><button className="link">{d.name}</button></td>
                  <td>{d.team} <code>{d.team_id.slice(0, 4)}</code></td>
                  <td className="number">{d.cases.length}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {datasets?.length === 0 && <p className="empty">No datasets yet.</p>}
      </section>
      {open?.run && (
        <Drawer wide title={run ? `Eval of ${run.prompt}` : "Eval"} subtitle={run?.team} onClose={close}>
          <Run id={open.run} />
        </Drawer>
      )}
      {open?.form === "run" && (
        <Drawer title="New run" onClose={close}>
          <NewRun role={role} onStarted={(id) => { reload(); setOpen({ run: id }); }} />
        </Drawer>
      )}
      {(open?.dataset || open?.form === "dataset") && (
        <Drawer title={open.dataset?.name ?? "New dataset"} subtitle={open.dataset?.team} onClose={close}>
          <Dataset dataset={open.dataset} role={role}
            onSaved={() => { reloadDatasets(); close(); }} />
        </Drawer>
      )}
    </>
  );
}
