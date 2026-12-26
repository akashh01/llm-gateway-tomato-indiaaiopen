import { useEffect, useState } from "react";
import { api, setOnLoggedOut } from "./api.js";
import Dashboard from "./Dashboard.jsx";
import Login from "./Login.jsx";
import Teams from "./Teams.jsx";
import Traces from "./Traces.jsx";

const PAGES = { dashboard: Dashboard, traces: Traces, teams: Teams };

/** The page lives in the address, e.g. #traces?team=..., so reload and back work. */
function readAddress() {
  const [name, query] = window.location.hash.slice(1).split("?");
  return { page: name in PAGES ? name : "dashboard", teamId: new URLSearchParams(query).get("team") };
}

export default function App() {
  const [role, setRole] = useState(undefined); // undefined: not known yet, null: logged out
  const [address, setAddress] = useState(readAddress);

  useEffect(() => {
    setOnLoggedOut(() => setRole(null));
    api("/me").then((me) => setRole(me.role)).catch(() => setRole(null));
    const onChange = () => setAddress(readAddress());
    window.addEventListener("hashchange", onChange);
    return () => window.removeEventListener("hashchange", onChange);
  }, []);

  if (role === undefined) return null;
  if (role === null) return <Login onLogin={setRole} />;

  const Page = PAGES[address.page];
  const logOut = () => api("/logout", { method: "POST" }).finally(() => setRole(null));
  return (
    <>
      <header>
        <strong>Tomato AI Platform</strong>
        <nav>
          {Object.keys(PAGES).map((name) => (
            <a key={name} href={`#${name}`} aria-current={name === address.page ? "page" : undefined}>
              {name}
            </a>
          ))}
        </nav>
        <span className="muted">Logged in as {role}</span>
        <button onClick={logOut}>Log out</button>
      </header>
      <main>
        <Page key={address.teamId} role={role} teamId={address.teamId} />
      </main>
    </>
  );
}
