import { AlertTriangle, Check, ChevronLeft, ChevronRight, Plus } from "lucide-react";

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

// One look per cell state (see GET /finance/imports/coverage).
const CELL = {
  done:     { cls: "bg-emerald-500 text-white border-emerald-500 hover:bg-emerald-600", label: "Done" },
  review:   { cls: "bg-amber-100 text-amber-800 border-amber-300 hover:bg-amber-200", label: "Uploaded, needs review" },
  accounts: { cls: "bg-violet-100 text-violet-800 border-violet-300 hover:bg-violet-200", label: "Uploaded, create account" },
  missing:  { cls: "bg-white text-red-600 border-red-300 border-dashed hover:bg-red-50", label: "Not uploaded" },
  open:     { cls: "bg-white text-slate-400 border-slate-300 border-dashed hover:bg-slate-50", label: "This month (statement not out yet)" },
  future:   { cls: "bg-slate-50 text-slate-300 border-slate-100", label: "Later" },
  none:     { cls: "bg-slate-50 text-slate-300 border-slate-100", label: "Before this account's first statement" },
};

const STEPS = [
  { n: 1, title: "Copy the AI prompt", hint: "Get AI prompt, or click a red month" },
  { n: 2, title: "Run it in another AI", hint: "Prompt + your PDF statement" },
  { n: 3, title: "Paste the JSON", hint: "Validate & stage below" },
  { n: 4, title: "Review & approve", hint: "Amber months still need this" },
];

const fmtPeriod = (i) => `${i.period_start || "?"} → ${i.period_end || "?"}`;

function cellTitle(row, c, year) {
  const head = `${row.name} · ${MONTHS[c.month - 1]} ${year}: ${CELL[c.state].label}`;
  if (!c.imports.length) return head;
  return [head, ...c.imports.map((i) =>
    `#${i.id} ${i.institution || "Statement"} ${fmtPeriod(i)}${i.open_rows ? ` · ${i.open_rows} of ${i.total_rows} rows open` : ""}`)].join("\n");
}

function CellContent({ c }) {
  if (c.state === "done") return <Check className="w-3.5 h-3.5" />;
  if (c.state === "review") {
    const open = c.imports.reduce((n, i) => n + i.open_rows, 0);
    return <span className="text-[11px] font-bold">{open || "…"}</span>;
  }
  if (c.state === "accounts") return <Plus className="w-3.5 h-3.5" />;
  if (c.state === "missing") return <span className="text-[11px] font-bold">!</span>;
  if (c.state === "none") return <span className="text-[11px]">–</span>;
  return null;
}

/**
 * Year × month grid of statement uploads per account, with the 4-step workflow
 * above it. Clicking an uploaded month opens that import; clicking a missing
 * month opens the AI prompt (step 1).
 */
export default function ImportCoverage({ data, year, onYear, onOpenImport, onMissing, error }) {
  const thisYear = new Date().getFullYear();
  const s = data?.summary;

  return (
    <div className="bg-white rounded-2xl border border-slate-200 shadow-sm p-6">
      <div className="flex flex-wrap items-center justify-between gap-3 mb-4">
        <div>
          <h2 className="text-lg font-bold text-slate-800">Statements</h2>
          <p className="text-xs text-slate-400">Each statement counts for the month its period ends.</p>
        </div>
        <div className="flex items-center gap-1">
          <button onClick={() => onYear(year - 1)} className="p-1.5 rounded-lg text-slate-500 hover:bg-slate-100" aria-label="Previous year">
            <ChevronLeft className="w-4 h-4" />
          </button>
          <span className="text-sm font-bold text-slate-700 w-12 text-center">{year}</span>
          <button onClick={() => onYear(year + 1)} disabled={year >= thisYear}
            className="p-1.5 rounded-lg text-slate-500 hover:bg-slate-100 disabled:opacity-30" aria-label="Next year">
            <ChevronRight className="w-4 h-4" />
          </button>
        </div>
      </div>

      <ol className="grid grid-cols-2 md:grid-cols-4 gap-2 mb-5">
        {STEPS.map((st) => (
          <li key={st.n} className="flex items-start gap-2 rounded-xl bg-slate-50 px-3 py-2">
            <span className="flex-none w-5 h-5 rounded-full bg-indigo-600 text-white text-[11px] font-bold flex items-center justify-center">{st.n}</span>
            <span>
              <span className="block text-xs font-semibold text-slate-700">{st.title}</span>
              <span className="block text-[11px] text-slate-400">{st.hint}</span>
            </span>
          </li>
        ))}
      </ol>

      {s && (s.accounts + s.review + s.missing > 0) && (
        <div className="flex flex-wrap gap-2 mb-3 text-xs font-semibold">
          {s.missing > 0 && <span className="text-red-700 bg-red-50 border border-red-200 rounded-full px-2.5 py-0.5">{s.missing} not uploaded</span>}
          {s.accounts > 0 && <span className="text-violet-700 bg-violet-50 border border-violet-200 rounded-full px-2.5 py-0.5">{s.accounts} need an account</span>}
          {s.review > 0 && <span className="text-amber-800 bg-amber-50 border border-amber-200 rounded-full px-2.5 py-0.5">{s.review} to review</span>}
        </div>
      )}

      {error && (
        <p className="text-sm text-red-600 flex items-center gap-1 mb-3"><AlertTriangle className="w-4 h-4" /> {error}</p>
      )}

      {!data ? (
        <div className="h-24 animate-pulse bg-slate-50 rounded-xl" />
      ) : data.accounts.length === 0 ? (
        <p className="text-sm text-slate-400">No statement accounts yet. Upload your first statement below and its accounts appear here.</p>
      ) : (
        <div className="overflow-x-auto -mx-2 px-2">
          <table className="w-full border-separate table-fixed min-w-[40rem]" style={{ borderSpacing: "4px" }}>
            <thead>
              <tr>
                <th className="text-left text-[11px] font-semibold text-slate-400 uppercase tracking-wide pr-3 w-48">Account</th>
                {MONTHS.map((m) => (
                  <th key={m} className="text-[11px] font-semibold text-slate-400">{m}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {data.accounts.map((row) => (
                <tr key={row.ref}>
                  <td className="pr-3 py-0.5">
                    <div className="text-sm font-semibold text-slate-700 leading-tight truncate">{row.name}</div>
                    <div className="text-[11px] text-slate-400 leading-tight">
                      {row.institution || row.ref}{!row.exists && <span className="text-violet-600"> · not created yet</span>}
                    </div>
                  </td>
                  {row.months.map((c) => {
                    const clickable = c.imports.length > 0 || c.state === "missing";
                    return (
                      <td key={c.month} className="p-0">
                        <button
                          type="button"
                          disabled={!clickable}
                          title={cellTitle(row, c, year)}
                          aria-label={cellTitle(row, c, year)}
                          onClick={() => (c.imports.length ? onOpenImport(c.imports[0].id) : onMissing(row, c.month))}
                          className={`w-full h-8 rounded-lg border flex items-center justify-center transition-colors disabled:cursor-default ${CELL[c.state].cls}`}
                        >
                          <CellContent c={c} />
                        </button>
                      </td>
                    );
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      <div className="flex flex-wrap gap-x-4 gap-y-1 mt-3 text-[11px] text-slate-500">
        {["done", "review", "accounts", "missing", "open"].map((k) => (
          <span key={k} className="flex items-center gap-1.5">
            <span className={`w-3 h-3 rounded border ${CELL[k].cls}`} /> {CELL[k].label}
          </span>
        ))}
      </div>
    </div>
  );
}
