import { Download } from "lucide-react";
import { ALL_COLUMNS } from "../constants";
import type { Lead } from "../types";
import { downloadCsv, formatCellValue } from "../utils";

interface Props {
  leads: Lead[];
  columns: string[];
  filename: string;
}

export function ResultsTable({ leads, columns, filename }: Props) {
  if (leads.length === 0) {
    return <div className="empty-state">No results. Try adjusting your filters.</div>;
  }

  return (
    <div className="table-block">
      <div className="table-wrap">
        <table className="data-table">
          <thead>
            <tr>
              {columns.map((col) => (
                <th key={col}>{ALL_COLUMNS[col] || col}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {leads.map((lead, idx) => (
              <tr key={String(lead._id || idx)}>
                {columns.map((col) => {
                  const val = formatCellValue(col, lead[col]);
                  if (col === "active_website" && val.startsWith("http")) {
                    return (
                      <td key={col}>
                        <a href={val} target="_blank" rel="noreferrer" className="inline-link">
                          {val.replace(/^https?:\/\//, "").slice(0, 36)}
                        </a>
                      </td>
                    );
                  }
                  if (col === "email" && val.includes("@")) {
                    return (
                      <td key={col}>
                        <a href={`mailto:${val}`} className="inline-link">
                          {val}
                        </a>
                      </td>
                    );
                  }
                  return (
                    <td key={col} title={val}>
                      {val.length > 90 ? `${val.slice(0, 90)}…` : val}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <button
        type="button"
        className="btn btn-secondary btn-sm"
        onClick={() => downloadCsv(leads, columns, filename)}
      >
        <Download size={14} /> Download CSV
      </button>
    </div>
  );
}
