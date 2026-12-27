import { useState } from "react";
import { api, useApi } from "./api.js";
import { time } from "./format.js";

const readRpm = (form) => {
  const rpm = new FormData(form).get("rpm");
  return { rpm: rpm === "" ? null : Number(rpm) };
};

export default function Keys({ teamId, user }) {
  const { data: keys, error, reload } = useApi(`/teams/${teamId}/keys`);
  const locked = (key) => key.label && !user.is_admin; // the platform made it for itself
  const [created, setCreated] = useState(null);
  const [copied, setCopied] = useState(false);
  const [failure, setFailure] = useState(null);

  async function run(action) {
    try {
      setFailure(null);
      await action();
      reload();
    } catch (e) {
      setFailure(e.message);
    }
  }
  const create = (event) => {
    event.preventDefault();
    const body = readRpm(event.target);
    run(async () => {
      setCreated((await api(`/teams/${teamId}/keys`, { method: "POST", body })).api_key);
      setCopied(false);
    });
  };
  const copy = () => navigator.clipboard.writeText(created).then(
    () => setCopied(true),
    () => setFailure("The browser did not allow copying. Select the key and copy it yourself."),
  );
  const change = (event, key) => {
    event.preventDefault();
    const body = readRpm(event.target);
    run(() => api(`/keys/${key.id}`, { method: "PATCH", body }));
  };
  const revoke = (key) => {
    if (window.confirm(`Revoke the key ending in ${key.hint}? This cannot be undone.`)) {
      run(() => api(`/keys/${key.id}`, { method: "DELETE" }));
    }
  };

  return (
    <>
      {(error || failure) && <p className="error" role="alert">{error || failure}</p>}
      {created && (
        <div className="notice" role="status">
          <b>Copy this key now. It cannot be shown again.</b>
          <code className="key">{created}</code>
          <button className="primary" onClick={copy}>{copied ? "Copied" : "Copy key"}</button>
        </div>
      )}
      {keys?.length > 0 && (
        <div className="scroll">
          <table>
            <thead>
              <tr><th>Key</th><th>Requests per minute</th><th>Created</th><th>Status</th></tr>
            </thead>
            <tbody>
              {keys.map((key) => (
                <tr key={key.id}>
                  <td><code>…{key.hint}</code> {key.label && <span className="badge">{key.label}</span>}</td>
                  <td>
                    {locked(key) || key.revoked_at ? key.rpm ?? "no limit" : (
                      <form className="row" onSubmit={(e) => change(e, key)}>
                        <input name="rpm" type="number" min="0" placeholder="no limit"
                          aria-label={`Requests per minute of key ${key.hint}`} defaultValue={key.rpm} />
                        <button>Save</button>
                      </form>
                    )}
                  </td>
                  <td>{time(key.created_at)}</td>
                  <td>
                    {key.revoked_at ? <span className="badge">revoked</span>
                      : locked(key) ? <span className="badge good">active</span>
                      : <button onClick={() => revoke(key)}>Revoke</button>}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {keys?.length === 0 && <p className="empty">No keys yet. The team needs one to send requests.</p>}
      <form className="row new-key" onSubmit={create}>
        <label>
          Requests per minute
          <input name="rpm" type="number" min="0" placeholder="no limit" />
        </label>
        <button className="primary">Create key</button>
      </form>
    </>
  );
}
