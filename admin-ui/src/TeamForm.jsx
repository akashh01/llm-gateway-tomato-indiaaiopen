import { useState } from "react";

const POLICIES = ["cheapest", "fastest", "best"];
const numberOrNull = (text) => (text === "" ? null : Number(text));

export default function TeamForm({ team, role, disabled, onSave }) {
  const [message, setMessage] = useState(null);

  async function submit(event) {
    event.preventDefault();
    const form = new FormData(event.target);
    setMessage(null);
    try {
      await onSave({
        name: form.get("name"),
        policy: form.get("policy"),
        budget_inr: numberOrNull(form.get("budget_inr")),
        budget_tokens: numberOrNull(form.get("budget_tokens")),
        blocked_topics: form.get("blocked_topics").split(",").map((t) => t.trim()).filter(Boolean),
        cache_enabled: form.has("cache_enabled"),
        cache_threshold: Number(form.get("cache_threshold")),
        cache_ttl_s: Math.round(Number(form.get("cache_minutes")) * 60),
      });
      setMessage({ text: "Saved. The gateway uses it within 10 seconds." });
    } catch (e) {
      setMessage({ text: e.message, failed: true });
    }
  }

  return (
    <form onSubmit={submit}>
      <fieldset disabled={disabled} className="fields">
        <h3>General</h3>
        <label>
          Name
          <input name="name" required maxLength="100" defaultValue={team?.name} />
        </label>
        <label>
          Policy
          <select name="policy" defaultValue={team?.policy}>
            {POLICIES.map((policy) => <option key={policy}>{policy}</option>)}
          </select>
        </label>
        <h3>Budget per month</h3>
        <label>
          Rupees
          <input name="budget_inr" type="number" min="0" step="any" placeholder="no limit"
            max={role === "judge" ? 50 : undefined} required={role === "judge"}
            defaultValue={team ? team.budget_inr : 50} />
        </label>
        <label>
          Tokens
          <input name="budget_tokens" type="number" min="0" placeholder="no limit"
            defaultValue={team?.budget_tokens} />
        </label>
        <h3>Guardrails</h3>
        <label className="wide">
          Blocked topics, separated by commas
          <input name="blocked_topics" placeholder="none"
            defaultValue={team?.blocked_topics.join(", ")} />
        </label>
        <h3>Cache</h3>
        <label>
          Least similarity, 0 to 1
          <input name="cache_threshold" type="number" min="0" max="1" step="any" required
            defaultValue={team?.cache_threshold ?? 0.78} />
        </label>
        <label>
          Keep answers for, minutes
          <input name="cache_minutes" type="number" min="0" step="any" required
            defaultValue={(team?.cache_ttl_s ?? 3600) / 60} />
        </label>
        <label className="check">
          <input name="cache_enabled" type="checkbox" defaultChecked={team?.cache_enabled ?? true} />
          Use the cache
        </label>
      </fieldset>
      {!disabled && <button className="primary">{team ? "Save changes" : "Create team"}</button>}
      {message && (
        <p className={message.failed ? "error" : "muted"} role="status">{message.text}</p>
      )}
    </form>
  );
}
