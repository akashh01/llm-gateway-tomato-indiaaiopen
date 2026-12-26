import { useCallback, useEffect, useState } from "react";

let onLoggedOut = () => {};
export const setOnLoggedOut = (callback) => (onLoggedOut = callback);

/** Call the admin API. The browser sends the login cookie by itself. */
export async function api(path, { method = "GET", body } = {}) {
  const response = await fetch(`/admin${path}`, {
    method,
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body && JSON.stringify(body),
  });
  const data = await response.json().catch(() => ({}));
  if (response.ok) return data;
  if (response.status === 401 && path !== "/login") onLoggedOut();
  const detail = data.detail;
  throw new Error(
    Array.isArray(detail) // a rejected field: say which one
      ? detail.map((d) => `${d.loc.at(-1)}: ${d.msg}`).join(", ")
      : detail || `The server answered ${response.status}`,
  );
}

/** Load something, and again whenever `path` changes or reload() is called. */
export function useApi(path) {
  const [state, setState] = useState({ data: null, error: null });
  const [version, setVersion] = useState(0);
  useEffect(() => {
    let current = true; // ignore an answer that a newer request has overtaken
    api(path)
      .then((data) => current && setState({ data, error: null }))
      .catch((error) => current && setState((old) => ({ ...old, error: error.message })));
    return () => (current = false);
  }, [path, version]);
  const reload = useCallback(() => setVersion((v) => v + 1), []);
  return { ...state, reload };
}
