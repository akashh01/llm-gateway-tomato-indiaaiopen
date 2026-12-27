import { useEffect, useState } from "react";
import { api, setOnLoggedOut } from "./api.js";
import Agent from "./Agent.jsx";
import Dashboard from "./Dashboard.jsx";
import Evals from "./Evals.jsx";
import Icon from "./Icon.jsx";
import Login from "./Login.jsx";
import Prompts from "./Prompts.jsx";
import Teams from "./Teams.jsx";
import Traces from "./Traces.jsx";

const PAGES = { dashboard: Dashboard, traces: Traces, teams: Teams, prompts: Prompts, evals: Evals, agent: Agent };
const TITLES = { agent: "Refund agent" }; // the others are called what they are

/** The page lives in the address, e.g. #traces?team=..., so reload and back work. */
function readAddress() {
  const [name, query] = window.location.hash.slice(1).split("?");
  const params = new URLSearchParams(query);
  return {
    page: name in PAGES ? name : "dashboard", teamId: params.get("team"), runId: params.get("run"),
  };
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
    <div className="shell">
      <aside>
        <div className="brand"><img src="/icon.svg" alt="" />Tomato AI</div>
        <nav>
          {Object.keys(PAGES).map((name) => (
            <a key={name} href={`#${name}`} aria-current={name === address.page ? "page" : undefined}>
              <Icon name={name} />{TITLES[name] ?? name}
            </a>
          ))}
        </nav>
        <div className="account">
          <span>Logged in as <b>{role}</b></span>
          <button className="ghost" onClick={logOut}><Icon name="logout" />Log out</button>
        </div>
      </aside>
      <main>
        <Page key={`${address.teamId} ${address.runId}`} role={role} teamId={address.teamId}
          runId={address.runId} />
      </main>
    </div>
  );
}
