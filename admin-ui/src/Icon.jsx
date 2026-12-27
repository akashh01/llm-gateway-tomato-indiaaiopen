// Drawn here instead of adding an icon library for a dozen small pictures.
const PATHS = {
  dashboard: "M4 20V10M10 20V4M16 20v-8M21 20H3",
  traces: "M4 6h16M4 12h16M4 18h10",
  teams: "M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8ZM2 21a7 7 0 0 1 14 0M16 3.5a4 4 0 0 1 0 7M22 21a7 7 0 0 0-4-6.3",
  prompts: "M5 4h14v12H9l-4 4zM9 8h6M9 12h4",
  evals: "M4 6l2 2 3-4M4 14l2 2 3-4M13 6h7M13 14h7M4 20h16",
  agent: "M12 7V3M5 7h14v11H5zM9 12h.01M15 12h.01M2 11v4M22 11v4",
  refresh: "M20 11a8 8 0 1 0-2 6.3M20 5v6h-6",
  close: "M6 6l12 12M18 6 6 18",
  search: "M11 18a7 7 0 1 0 0-14 7 7 0 0 0 0 14ZM20 20l-4-4",
  plus: "M12 5v14M5 12h14",
  logout: "M9 4H5v16h4M14 8l4 4-4 4M18 12H9",
};

export default function Icon({ name }) {
  return (
    <svg className="icon" viewBox="0 0 24 24" aria-hidden="true">
      <path d={PATHS[name]} />
    </svg>
  );
}
