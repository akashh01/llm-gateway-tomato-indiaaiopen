import { useState } from "react";
import { api, useApi } from "./api.js";
import { time } from "./format.js";

const readRpm = (form) => {
  const rpm = new FormData(form).get("rpm");
  return { rpm: rpm === "" ? null : Number(rpm) };
};

export default function Keys({ teamId, disabled }) {
  const { data: keys, error, reload } = useApi(`/teams/${teamId}/keys`);
  const [created, setCreated] = useState(null);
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
    run(async () =>
      setCreated((await api(`/teams/${teamId}/keys`, { method: "POST", body })).api_key));
  };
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
      <h2>Keys</h2>
      {(error || failure) && <p className="error" role="alert">{error || failure}</p>}
      {created && (
        <p className="notice" role="status">
          Copy this key now. It cannot be shown again: <code>{created}</code>
        </p>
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
                  <td><code>…{key.hint}</code></td>
                  <td>
                    {disabled || key.revoked_at ? key.rpm ?? "no limit" : (
                      <form className="row" onSubmit={(e) => change(e, key)}>
                        <input name="rpm" type="number" min="0" placeholder="no limit"
                          aria-label={`Requests per minute of key ${key.hint}`} defaultValue={key.rpm} />
                        <button>Save</button>
                      </form>
                    )}
                  </td>
                  <td>{time(key.created_at)}</td>
                  <td>
                    {key.revoked_at ? "revoked"
                      : disabled ? "active"
                      : <button onClick={() => revoke(key)}>Revoke</button>}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {keys?.length === 0 && <p className="muted">No keys yet.</p>}
      {!disabled && (
        <form className="row" onSubmit={create}>
          <input name="rpm" type="number" min="0" placeholder="no limit"
            aria-label="Requests per minute of the new key" />
          <span className="muted">requests per minute</span>
          <button className="primary">Create key</button>
        </form>
      )}
    </>
  );
}
