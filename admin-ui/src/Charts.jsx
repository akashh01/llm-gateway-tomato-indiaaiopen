import { useState } from "react";

/** The top of the axis: an even number times a power of ten, so that half of it is round too. */
function axisTop(highest) {
  if (!highest) return 2;
  const power = 10 ** Math.floor(Math.log10(highest));
  const top = [1, 2, 4, 6, 8, 10].find((n) => n * power >= highest) * power;
  return top === 1 ? 2 : top;
}

/** Columns over time. `series` lists what is stacked in each column, from the bottom up. */
export function Columns({ title, rows, series, format, when }) {
  const [hovered, setHovered] = useState(null);
  const total = (row) => series.reduce((sum, s) => sum + row[s.key], 0);
  const top = axisTop(Math.max(...rows.map(total)));
  const labelEvery = Math.ceil(rows.length / 6);
  const row = rows[hovered];

  return (
    <section className="card">
      <div className="card-head">
        <h2>{title}</h2>
        {series.length > 1 && (
          <ul className="legend">
            {series.map((s) => <li key={s.key}><i className={s.color} />{s.name}</li>)}
          </ul>
        )}
      </div>
      <div className="chart" onMouseLeave={() => setHovered(null)}>
        <div className="axis" aria-hidden="true">
          {[top, top / 2, 0].map((value) => <span key={value}>{format(value)}</span>)}
        </div>
        <div className="plot" role="img" aria-label={`${title}. The table below has the numbers.`}>
          {rows.map((r, i) => (
            <div key={r.start} className="column" onMouseEnter={() => setHovered(i)}>
              <div className="stack" style={{ height: `${(total(r) / top) * 100}%` }}>
                {series.filter((s) => r[s.key] > 0).map((s) => (
                  <i key={s.key} className={s.color} style={{ flexGrow: r[s.key] / total(r) }} />
                ))}
              </div>
              {i % labelEvery === 0 && <span className="tick">{when(r.start)}</span>}
            </div>
          ))}
          {row && (
            <div className="tooltip" style={hovered < rows.length / 2
              ? { left: `${((hovered + 1) / rows.length) * 100}%` }
              : { right: `${(1 - hovered / rows.length) * 100}%` }}>
              <strong>{when(row.start, true)}</strong>
              {series.map((s) => (
                <span key={s.key}><i className={s.color} />{s.name}<b>{format(row[s.key])}</b></span>
              ))}
            </div>
          )}
        </div>
      </div>
      <details>
        <summary>Show as a table</summary>
        <div className="scroll short">
          <table>
            <thead>
              <tr>
                <th>From</th>
                {series.map((s) => <th key={s.key} className="number">{s.name}</th>)}
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <tr key={r.start}>
                  <td>{when(r.start, true)}</td>
                  {series.map((s) => <td key={s.key} className="number">{format(r[s.key])}</td>)}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
    </section>
  );
}

/** A thin bar, filled up to `share` (0 to 1). */
export function Meter({ share, color = "blue", label }) {
  return (
    <div className="meter" role="img" aria-label={label}>
      <i className={color} style={{ width: `${Math.min(share, 1) * 100}%` }} />
    </div>
  );
}
