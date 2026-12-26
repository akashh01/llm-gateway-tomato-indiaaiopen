const NONE = "–";

export const count = (n) => Number(n ?? 0).toLocaleString("en-IN");
export const percent = (n) => (n == null ? NONE : `${(n * 100).toFixed(1)}%`);
export const time = (iso) =>
  new Date(iso).toLocaleString("en-IN", { dateStyle: "medium", timeStyle: "medium" });

export const shortTime = (iso) =>
  new Date(iso).toLocaleString("en-IN", {
    day: "numeric", month: "short", hour: "numeric", minute: "2-digit", second: "2-digit",
  });

export function rupees(n) {
  if (n == null) return NONE;
  const value = Number(n);
  // One request often costs a fraction of a paisa, so small amounts need more digits.
  const digits = value !== 0 && value < 1 ? 4 : 2;
  return `₹${value.toLocaleString("en-IN", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })}`;
}

export function duration(ms) {
  if (ms == null) return NONE;
  return ms < 1000 ? `${Math.round(ms)} ms` : `${(ms / 1000).toFixed(2)} s`;
}
