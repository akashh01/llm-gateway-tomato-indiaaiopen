import { useApi } from "./api.js";

/** The server decides. This only hides what it would refuse. */
export const mayEdit = (role, { team_created_by }) => role === "admin" || team_created_by === "judge";

/** The teams this login may change. Graders' test teams are left out: there can be hundreds. */
export default function TeamPicker({ role, value, onChange }) {
  const { data } = useApi("/teams");
  const teams = data?.filter((t) =>
    mayEdit(role, { team_created_by: t.created_by }) && t.created_by !== "eval");
  return (
    <label>
      Team
      <select name="team" required value={value} onChange={onChange && ((e) => onChange(e.target.value))}>
        {onChange && <option value="">Choose a team</option>}
        {teams?.map((t) => <option key={t.id} value={t.id}>{t.name} ({t.id.slice(0, 4)})</option>)}
      </select>
      {teams?.length === 0 && <span className="muted">Create a team first, on the Teams page.</span>}
    </label>
  );
}
