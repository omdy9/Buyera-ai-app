import { GAP_LABELS } from "./constants";
import type { FilterState, Lead } from "./types";

export function safe(value: unknown): string {
  const s = String(value ?? "").trim();
  return ["nan", "none", "null", "undefined", ""].includes(s.toLowerCase()) ? "" : s;
}

export function cardId(row: Lead, idx: number): string {
  return String(row._id || `${safe(row.company || "?").slice(0, 20)}_${idx}`);
}

export function buildFinalQuery(filters: FilterState): string {
  const parts = [filters.query.trim()];
  const lowerQuery = filters.query.toLowerCase();
  for (const val of [filters.industry, filters.state, filters.city, filters.country]) {
    const cleaned = val.trim();
    if (
      cleaned &&
      cleaned !== "Any" &&
      cleaned !== "Any Country" &&
      !lowerQuery.includes(cleaned.toLowerCase())
    ) {
      parts.push(cleaned);
    }
  }
  return parts.filter(Boolean).join(" ").trim();
}

export function filterAndSortLeads(leads: Lead[], filters: FilterState): Lead[] {
  let out = leads.slice();

  if (filters.channel !== "Any") {
    out = out.filter((l) => safe(l.channel_type) === filters.channel);
  }
  if (filters.city.trim()) {
    const needle = filters.city.trim().toLowerCase();
    out = out.filter((l) => safe(l.city).toLowerCase().includes(needle));
  }
  const impMap: Record<string, string> = {
    High: "high",
    Medium: "medium",
    Low: "low",
  };
  const impVal = impMap[filters.importance];
  if (impVal) {
    out = out.filter((l) => safe(l.importance).toLowerCase() === impVal);
  }
  if (filters.minScore > 0) {
    out = out.filter((l) => Number(l.final_score || 0) >= filters.minScore);
  }
  if (filters.hasEmail) {
    out = out.filter((l) => safe(l.email).includes("@"));
  }
  if (filters.hasPhone) {
    out = out.filter((l) => safe(l.phone).length > 0);
  }
  if (filters.gapsOnly) {
    out = out.filter((l) => Array.isArray(l.compliance_gaps) && l.compliance_gaps.length > 0);
  }
  if (filters.industry !== "Any") {
    const needle = filters.industry.toLowerCase();
    out = out.filter((l) => safe(l.industry_detected).toLowerCase().includes(needle));
  }

  const order: Record<string, number> = { high: 0, medium: 1, low: 2 };
  switch (filters.sort) {
    case "Best Match First":
      out.sort((a, b) => Number(b.final_score || 0) - Number(a.final_score || 0));
      break;
    case "Priority (High → Low)":
      out.sort(
        (a, b) =>
          (order[safe(a.importance).toLowerCase()] ?? 3) -
          (order[safe(b.importance).toLowerCase()] ?? 3)
      );
      break;
    case "Company Name A → Z":
      out.sort((a, b) => safe(a.company).localeCompare(safe(b.company)));
      break;
    case "Company Name Z → A":
      out.sort((a, b) => safe(b.company).localeCompare(safe(a.company)));
      break;
    case "Newest First":
      out.sort((a, b) => safe(b.created_at).localeCompare(safe(a.created_at)));
      break;
    default:
      break;
  }

  return out;
}

export function formatCellValue(col: string, value: unknown): string {
  if (["bis_certified", "gst_registered", "iec_found", "mca_active"].includes(col)) {
    if (value === true) return "✓";
    if (value === false) return "✕";
    return "—";
  }
  if (col === "compliance_gaps") {
    return Array.isArray(value)
      ? value.map((g) => GAP_LABELS[String(g)] || String(g)).join(", ")
      : "";
  }
  if (["products", "certifications", "export_markets", "key_customers"].includes(col)) {
    return Array.isArray(value) ? value.map((v) => String(v)).join(", ") : safe(value);
  }
  if (col === "final_score") {
    const n = Number(value);
    return Number.isFinite(n) ? n.toFixed(3) : "";
  }
  if (col === "created_at") {
    const s = safe(value);
    if (!s) return "";
    const d = new Date(s);
    if (Number.isNaN(d.getTime())) return s;
    return d.toLocaleDateString("en-GB", { day: "2-digit", month: "short", year: "numeric" });
  }
  if (typeof value === "boolean") return value ? "Yes" : "No";
  return safe(value);
}

export function downloadCsv(rows: Record<string, unknown>[], columns: string[], filename: string) {
  const escapeCsv = (val: unknown) => {
    const raw = Array.isArray(val) ? val.join(", ") : String(val ?? "");
    const clean = raw.replace(/\r?\n/g, " ");
    const safeVal = /^[=+\-@\t\r]/.test(clean) ? `'${clean}` : clean;
    return /[",]/.test(safeVal) ? `"${safeVal.replace(/"/g, '""')}"` : safeVal;
  };
  const header = columns.map(escapeCsv).join(",");
  const body = rows.map((r) => columns.map((c) => escapeCsv(r[c])).join(",")).join("\n");
  const blob = new Blob([`${header}\n${body}`], { type: "text/csv;charset=utf-8;" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
}
