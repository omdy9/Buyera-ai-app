import { useState } from "react";
import { Download, ExternalLink, Loader2, Mail, Phone, Sparkles, X } from "lucide-react";
import { apiRequest } from "../api";
import { GAP_LABELS } from "../constants";
import type { DirectoryCompany, Lead } from "../types";
import { downloadCsv, safe } from "../utils";

interface Props {
  lead: Lead;
  token: string;
  activeQuery: string;
  loadingResearch: boolean;
  onClose: () => void;
  onUpdateLead: (updated: Lead) => void;
}

export function DetailPanel({
  lead,
  token,
  activeQuery,
  loadingResearch,
  onClose,
  onUpdateLead,
}: Props) {
  const [extracting, setExtracting] = useState(false);
  const [extractError, setExtractError] = useState("");

  const company = safe(lead.company) || "Unknown";
  const city = safe(lead.city);
  const country = safe(lead.country_detected);
  const industry = safe(lead.industry_detected);
  const channel = safe(lead.channel_type);
  const score = Number(lead.final_score || 0);
  const imp = (safe(lead.importance) || "low").toLowerCase();
  const gaps = Array.isArray(lead.compliance_gaps) ? lead.compliance_gaps : [];
  const email = safe(lead.email);
  const phone = safe(lead.phone);
  const website = safe(lead.active_website || lead.website);
  const linkedin = safe(lead.linkedin_url);
  const summary = safe(lead.ai_summary);
  const products = Array.isArray(lead.products)
    ? lead.products.map((p) => safe(p)).filter(Boolean)
    : safe(lead.products)
        .split(",")
        .map((p) => p.trim())
        .filter(Boolean);
  const size = safe(lead.company_size);
  const founded = safe(lead.incorporation_date);
  const turnover = safe(lead.annual_turnover);
  const certs = (lead.certifications || []).map((x) => safe(x)).filter(Boolean);
  const exports = (lead.export_markets || []).map((x) => safe(x)).filter(Boolean);
  const usp = safe(lead.usp);
  const keyCustomers = (lead.key_customers || []).map((x) => safe(x)).filter(Boolean);
  const contact = safe(lead.contact_person);
  const cTitle = safe(lead.contact_title);
  const cConf = safe(lead.contact_confidence);
  const cEmail = safe(lead.contact_email);
  const isDir = Boolean(lead.is_directory);
  const dirCompanies: DirectoryCompany[] = Array.isArray(lead.directory_companies)
    ? lead.directory_companies
    : [];
  const dirCount = Number(lead.directory_count || 0);
  const isValid = lead.is_valid_lead !== false;
  const rejection = safe(lead.rejection_reason);
  const signals = (lead._research_signals || []).map((x) => safe(x)).filter(Boolean);
  const news = Array.isArray(lead._research_news) ? lead._research_news.slice(0, 3) : [];
  const socialResearch = lead._research_social || {};
  const location = [city, country].filter(Boolean).join(", ");

  const socialLinks: { label: string; url: string }[] = [];
  if (website) socialLinks.push({ label: "Website", url: website });
  if (linkedin) socialLinks.push({ label: "LinkedIn", url: linkedin });
  for (const [key, label] of [
    ["twitter_url", "X"],
    ["facebook_url", "Facebook"],
    ["instagram_url", "Instagram"],
    ["youtube_url", "YouTube"],
    ["whatsapp_url", "WhatsApp"],
  ] as const) {
    const val = safe(lead[key]);
    if (val) socialLinks.push({ label, url: val });
  }
  for (const [plat, label] of [
    ["linkedin", "LinkedIn"],
    ["twitter", "X"],
    ["facebook", "Facebook"],
    ["instagram", "Instagram"],
    ["youtube", "YouTube"],
  ] as const) {
    const val = safe(socialResearch[plat]);
    const existing = safe(lead[`${plat}_url`]);
    if (val && !existing) socialLinks.push({ label, url: val });
  }

  async function handleExtractDirectory() {
    setExtracting(true);
    setExtractError("");
    try {
      const res = await apiRequest<{ companies?: DirectoryCompany[] }>("/leads/extract-directory", {
        method: "POST",
        token,
        body: {
          website,
          content: safe(lead.content),
          query: activeQuery,
        },
        timeoutMs: 120000,
      });
      onUpdateLead({
        ...lead,
        directory_companies: res.companies || [],
      });
    } catch (err) {
      setExtractError(err instanceof Error ? err.message : "Extraction failed.");
    } finally {
      setExtracting(false);
    }
  }

  return (
    <aside className="detail-panel">
      <div className="dp-top-row">
        <div className="dp-badges">
          <span className={`badge b-${imp === "high" ? "high" : imp === "medium" ? "medium" : "low"}`}>
            {imp === "high" ? "High" : imp === "medium" ? "Medium" : "Low"}
          </span>
          <span className="badge b-score">{score.toFixed(2)}</span>
          {isDir && <span className="badge b-dir">Directory</span>}
        </div>
        <button type="button" className="icon-btn" onClick={onClose} aria-label="Close details">
          <X size={16} />
        </button>
      </div>

      <h3 className="dp-company-name">{company}</h3>
      <p className="dp-location">{[location, channel].filter(Boolean).join(" · ") || "Company profile"}</p>

      {loadingResearch && (
        <div className="dp-loading">
          <Loader2 size={14} className="spin" />
          <span>Fetching live research signals…</span>
        </div>
      )}

      {(industry || channel || size || founded || turnover) && (
        <div className="dp-tags">
          {industry && <span className="dp-tag">{industry}</span>}
          {channel && <span className="dp-tag">{channel}</span>}
          {size && <span className="dp-tag">{size} employees</span>}
          {founded && <span className="dp-tag">Est. {founded}</span>}
          {turnover && <span className="dp-tag dp-tag-green">{turnover}</span>}
        </div>
      )}

      {summary && (
        <section className="dp-section">
          <div className="dp-section-label">About</div>
          <p className="dp-body">{summary}</p>
        </section>
      )}

      {usp && (
        <section className="dp-section">
          <div className="dp-section-label">Unique selling point</div>
          <p className="dp-body">
            <em>{usp}</em>
          </p>
        </section>
      )}

      {products.length > 0 && (
        <section className="dp-section">
          <div className="dp-section-label">Products & services</div>
          <p className="dp-body">{products.slice(0, 8).join(" · ")}</p>
        </section>
      )}

      {contact && (
        <section className="dp-section">
          <div className="dp-section-label">Key contact</div>
          <p className="dp-body">
            <strong>{contact}</strong>
            {cTitle ? ` — ${cTitle}` : ""}
            {cConf && cConf !== "low" && <span className="muted-green"> ({cConf} confidence)</span>}
            {cEmail && cEmail.includes("@") && cEmail !== email && (
              <>
                <br />
                <a className="inline-link" href={`mailto:${cEmail}`}>
                  {cEmail}
                </a>
              </>
            )}
          </p>
        </section>
      )}

      <section className="dp-section">
        <div className="dp-section-label">Compliance &amp; registry status</div>
        <div className="dp-badges">
          {gaps.length > 0 ? (
            gaps.map((g) => (
              <span key={g} className="badge b-gap">
                {GAP_LABELS[g] || g}
              </span>
            ))
          ) : (
            <span className="badge b-clean">No unverified registry flags recorded</span>
          )}
        </div>
        {(lead.bis_status || lead.gst_status || lead.dgft_status || lead.mca_status) && (
          <div className="small muted" style={{ marginTop: 6 }}>
            {[
              lead.bis_status ? `BIS: ${lead.bis_status}` : "",
              lead.gst_status ? `GST: ${lead.gst_status}` : "",
              lead.dgft_status ? `DGFT: ${lead.dgft_status}` : "",
              lead.mca_status ? `MCA: ${lead.mca_status}` : "",
            ]
              .filter(Boolean)
              .join(" · ")}
          </div>
        )}
      </section>

      {lead.score_breakdown && Object.keys(lead.score_breakdown).length > 0 && (
        <section className="dp-section">
          <div className="dp-section-label">
            Lead score breakdown ({lead.lead_score_100 ?? Math.round(score * 100)}/100)
          </div>
          <div className="small">
            {Object.entries(lead.score_breakdown).map(([k, v]) => (
              <div key={k} style={{ display: "flex", justifyContent: "space-between", gap: 8 }}>
                <span>{k.replace(/_/g, " ")}</span>
                <strong>
                  {v.score ?? 0}/{v.weight ?? 0}
                </strong>
              </div>
            ))}
          </div>
          {Array.isArray(lead.score_reasons) && lead.score_reasons.length > 0 && (
            <div className="small muted" style={{ marginTop: 6 }}>
              {lead.score_reasons.slice(0, 3).join(" · ")}
            </div>
          )}
        </section>
      )}

      {certs.length > 0 && (
        <section className="dp-section">
          <div className="dp-section-label">Certifications</div>
          <p className="dp-body">{certs.slice(0, 8).join(" · ")}</p>
        </section>
      )}

      {exports.length > 0 && (
        <section className="dp-section">
          <div className="dp-section-label">Export markets</div>
          <p className="dp-body">{exports.slice(0, 6).join(" · ")}</p>
        </section>
      )}

      {keyCustomers.length > 0 && (
        <section className="dp-section">
          <div className="dp-section-label">Key customers</div>
          <p className="dp-body">{keyCustomers.slice(0, 4).join(" · ")}</p>
        </section>
      )}

      {signals.length > 0 && (
        <section className="dp-section">
          <div className="dp-section-label">Live signals</div>
          <div className="dp-tags">
            {signals.map((s, i) => (
              <span key={i} className="dp-tag">
                <Sparkles size={11} /> {s}
              </span>
            ))}
          </div>
        </section>
      )}

      {news.some((n) => n.title) && (
        <section className="dp-section">
          <div className="dp-section-label">Recent news</div>
          <div className="news-list">
            {news
              .filter((n) => n.title)
              .map((n, i) => (
                <a
                  key={i}
                  href={n.url || "#"}
                  target="_blank"
                  rel="noreferrer"
                  className="dp-link"
                >
                  {safe(n.title).slice(0, 80)} <ExternalLink size={12} />
                </a>
              ))}
          </div>
        </section>
      )}

      {!isValid && rejection && <div className="alert alert-error">AI note: {rejection}</div>}

      {(email.includes("@") || phone || socialLinks.length > 0) && (
        <div className="dp-links">
          {email.includes("@") && (
            <a className="dp-link" href={`mailto:${email}`}>
              <Mail size={13} /> {email}
            </a>
          )}
          {phone && (
            <a className="dp-link" href={`tel:${phone}`}>
              <Phone size={13} /> {phone}
            </a>
          )}
          {socialLinks.map((lnk, i) => (
            <a key={i} className="dp-link" href={lnk.url} target="_blank" rel="noreferrer">
              {lnk.label} <ExternalLink size={12} />
            </a>
          ))}
        </div>
      )}

      {isDir && (
        <div className="dir-box">
          <div className="alert alert-warn">
            Directory page — contains ~{dirCount || dirCompanies.length} companies
          </div>

          {dirCompanies.length > 0 ? (
            <>
              <div className="dir-list">
                {dirCompanies.slice(0, 30).map((c, i) => (
                  <div key={i} className="dir-item">
                    <strong>{safe(c.company) || "—"}</strong>
                    {safe(c.city) && <span className="muted"> · {safe(c.city)}</span>}
                    {safe(c.products) && <div className="muted small">{safe(c.products).slice(0, 70)}</div>}
                  </div>
                ))}
              </div>
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                onClick={() =>
                  downloadCsv(
                    dirCompanies.map((c) => ({
                      Company: safe(c.company),
                      City: safe(c.city),
                      Phone: safe(c.phone),
                      Email: safe(c.email),
                      Website: safe(c.website),
                      Products: safe(c.products),
                    })),
                    ["Company", "City", "Phone", "Email", "Website", "Products"],
                    `dir_${safe(lead._id || "export").slice(0, 8)}.csv`
                  )
                }
              >
                <Download size={14} /> Download directory CSV
              </button>
            </>
          ) : (
            <>
              {extractError && <div className="alert alert-error">{extractError}</div>}
              <button
                type="button"
                className="btn btn-primary btn-full"
                onClick={handleExtractDirectory}
                disabled={extracting}
              >
                {extracting ? (
                  <>
                    <Loader2 size={15} className="spin" /> Extracting with AI…
                  </>
                ) : (
                  "Extract all companies from this directory"
                )}
              </button>
            </>
          )}
        </div>
      )}
    </aside>
  );
}
