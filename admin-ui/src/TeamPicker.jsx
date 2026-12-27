import { useEffect } from "react";
import { useApi } from "./api.js";

/** The admin picks a team. A team's own login only has one. */
export default function TeamPicker({ value, onChange }) {
  const { data } = useApi("/teams");
  // Graders' test teams are left out: there can be hundreds.
  const teams = data?.filter((t) => t.created_by !== "eval");
  const only = teams?.length === 1 ? teams[0].id : null;
  useEffect(() => {
    if (only && onChange && value !== only) onChange(only);
  }, [only]);
  return (
    <label>
      Team
      <select name="team" required value={value} onChange={onChange && ((e) => onChange(e.target.value))}>
        {onChange && !only && <option value="">Choose a team</option>}
        {teams?.map((t) => <option key={t.id} value={t.id}>{t.name} ({t.id.slice(0, 4)})</option>)}
      </select>
      {teams?.length === 0 && <span className="muted">Create a team first, on the Teams page.</span>}
    </label>
  );
}
