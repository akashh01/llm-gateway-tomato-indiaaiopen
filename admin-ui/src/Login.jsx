import { useState } from "react";
import { api } from "./api.js";

export default function Login({ onLogin }) {
  const [error, setError] = useState(null);

  async function submit(event) {
    event.preventDefault();
    const body = Object.fromEntries(new FormData(event.target));
    try {
      onLogin((await api("/login", { method: "POST", body })).role);
    } catch (e) {
      setError(e.message);
    }
  }

  return (
    <form className="card login" onSubmit={submit}>
      <h1>Tomato AI Platform</h1>
      <label>
        Username
        <input name="username" autoComplete="username" required autoFocus />
      </label>
      <label>
        Password
        <input name="password" type="password" autoComplete="current-password" required />
      </label>
      {error && <p className="error" role="alert">{error}</p>}
      <button className="primary">Log in</button>
    </form>
  );
}
