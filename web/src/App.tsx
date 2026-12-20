import { useCallback, useEffect, useMemo, useState, type FormEvent } from "react";
import {
  Bot,
  CheckCircle2,
  Columns3,
  Download,
  FolderSearch,
  Globe2,
  Loader2,
  LogOut,
  Menu,
  RefreshCw,
  Search,
  ShieldCheck,
  SlidersHorizontal,
  Table2,
  Trash2,
  X,
  LayoutGrid,
} from "lucide-react";
import { apiRequest, loadSession, saveSession } from "./api";
import { AssistantView } from "./components/AssistantView";
import { DetailPanel } from "./components/DetailPanel";
import { LoginView } from "./components/LoginView";
import { ResultsTable } from "./components/ResultsTable";
import {
  ALL_COLUMNS,
  ALL_COUNTRIES,
  ALL_INDUSTRIES,
  CHANNEL_TYPES,
  COLUMN_GROUPS,
  COUNTRY_STATES,
  DEFAULT_COLUMNS,
  DEFAULT_FILTERS,
  QUALITY_LABELS,
  SORT_OPTIONS,
  SUGGESTION_CHIPS,
} from "./constants";
import type { DirectoryCompany, FilterState, Lead, SearchJobStatus, UserSession } from "./types";
import { buildFinalQuery, cardId, downloadCsv, filterAndSortLeads, safe } from "./utils";

type TabId = "all" | "high" | "gaps" | "mfg" | "imp" | "trade" | "dir";

const POLL_MS = 2000;

export default function App() {
  const [session, setSession] = useState<UserSession | null>(() => loadSession());
  const [mode, setMode] = useState<"search" | "assistant">("search");
  const [mobileNavOpen, setMobileNavOpen] = useState(false);

  const [filters, setFilters] = useState<FilterState>(DEFAULT_FILTERS);
  const [rawLeads, setRawLeads] = useState<Lead[]>([]);
  const [loadingLeads, setLoadingLeads] = useState(false);
  const [error, setError] = useState("");
  const [toast, setToast] = useState("");

  const [activeJobId, setActiveJobId] = useState("");
  const [activeQuery, setActiveQuery] = useState("");
  const [jobStatus, setJobStatus] = useState<SearchJobStatus | null>(null);
  const [searching, setSearching] = useState(false);

  const [activeTab, setActiveTab] = useState<TabId>("all");
  const [viewMode, setViewMode] = useState<"cards" | "table">("cards");
  const [selectedCid, setSelectedCid] = useState<string | null>(null);
  const [cardDetails, setCardDetails] = useState<Record<string, Lead>>({});
  const [loadingDetailCid, setLoadingDetailCid] = useState<string | null>(null);

  const [visibleCols, setVisibleCols] = useState<string[]>(DEFAULT_COLUMNS);
  const [draftCols, setDraftCols] = useState<string[]>(DEFAULT_COLUMNS);
  const [showColPicker, setShowColPicker] = useState(false);

  const [confirmDelete, setConfirmDelete] = useState(false);
  const [manualDirUrl, setManualDirUrl] = useState("");
  const [manualDirQuery, setManualDirQuery] = useState("");
  const [manualDirLoading, setManualDirLoading] = useState(false);
  const [manualDirResult, setManualDirResult] = useState<{
    extracted?: number;
    saved?: number;
    companies?: DirectoryCompany[];
  } | null>(null);

  const [enrichCount, setEnrichCount] = useState(20);
  const [enrichLoading, setEnrichLoading] = useState(false);
  const [enrichMsg, setEnrichMsg] = useState("");

  const token = session?.token || "";

  const showToast = useCallback((msg: string) => {
    setToast(msg);
    window.setTimeout(() => setToast((cur) => (cur === msg ? "" : cur)), 4000);
  }, []);

  const fetchLeads = useCallback(
    async (country = filters.country) => {
      if (!token) return;
      setLoadingLeads(true);
      try {
        const countryFilter = country === "Any Country" ? "" : country.toLowerCase();
        const data = await apiRequest<Lead[]>("/leads", {
          token,
          params: { limit: 2000, country_filter: countryFilter || undefined },
          timeoutMs: 25000,
        });
        setRawLeads(Array.isArray(data) ? data : []);
      } catch (err) {
        setError(err instanceof Error ? err.message : "Failed to load leads.");
      } finally {
        setLoadingLeads(false);
      }
    },
    [token, filters.country]
  );

  // Initial load + resume recent job
  useEffect(() => {
    if (!token) return;
    void fetchLeads(filters.country);

    (async () => {
      try {
        const recent = await apiRequest<SearchJobStatus[] | { jobs?: SearchJobStatus[] }>("/jobs/recent", {
          token,
          timeoutMs: 12000,
        });
        const list = Array.isArray(recent) ? recent : recent?.jobs || [];
        const running = list.find(
          (j) => j.status === "running" || j.status === "queued"
        );
        if (running?.job_id) {
          setActiveJobId(running.job_id);
          setActiveQuery(running.query || "");
        }
      } catch {
        // non-fatal
      }
    })();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [token]);

  // Poll active search job
  useEffect(() => {
    if (!token || !activeJobId) return;
    let cancelled = false;

    const poll = async () => {
      try {
        const st = await apiRequest<SearchJobStatus>(`/search/status/${activeJobId}`, {
          token,
          timeoutMs: 20000,
        });
        if (cancelled) return;
        setJobStatus(st);
        void fetchLeads();

        if (st.status === "completed") {
          showToast(`Search complete — ${st.saved_total || 0} companies found`);
          if (!st.ask_continue) {
            setActiveJobId("");
          }
          return;
        }
        if (st.status === "failed") {
          setError(`Search failed: ${st.error || "Unknown error"}`);
          setActiveJobId("");
          return;
        }
        window.setTimeout(poll, POLL_MS);
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : "Cannot reach server.");
        }
      }
    };

    void poll();
    return () => {
      cancelled = true;
    };
  }, [token, activeJobId, fetchLeads, showToast]);

  const companyLeads = useMemo(() => {
    const seen = new Set<string>();
    const out: Lead[] = [];
    for (const l of rawLeads) {
      if (l.source === "linkedin_semantic") continue;
      const key =
        safe(l.website || l.active_website)
          .toLowerCase()
          .replace(/^https?:\/\//, "")
          .replace(/^www\./, "")
          .split("/")[0] ||
        safe(l.company).toLowerCase();
      if (key && seen.has(key)) continue;
      if (key) seen.add(key);
      out.push(l);
    }
    return out;
  }, [rawLeads]);
  const linkedinLeads = useMemo(
    () => rawLeads.filter((l) => l.source === "linkedin_semantic"),
    [rawLeads]
  );

  const tabLeads = useMemo(() => {
    switch (activeTab) {
      case "high":
        return companyLeads.filter((l) => safe(l.importance).toLowerCase() === "high");
      case "gaps":
        return companyLeads.filter(
          (l) => Array.isArray(l.compliance_gaps) && l.compliance_gaps.length > 0
        );
      case "mfg":
        return companyLeads.filter((l) => l.channel_type === "Manufacturer");
      case "imp":
        return companyLeads.filter((l) => l.channel_type === "Importer");
      case "trade":
        return companyLeads.filter((l) =>
          ["Trader", "Distributor", "Wholesaler", "Retailer"].includes(safe(l.channel_type))
        );
      case "dir":
        return companyLeads.filter((l) => Boolean(l.is_directory));
      default:
        return companyLeads;
    }
  }, [companyLeads, activeTab]);

  const filteredLeads = useMemo(
    () => filterAndSortLeads(tabLeads, filters),
    [tabLeads, filters]
  );

  const metrics = useMemo(() => {
    const high = companyLeads.filter((l) => safe(l.importance).toLowerCase() === "high").length;
    const emails = companyLeads.filter((l) => safe(l.email).includes("@")).length;
    const gaps = companyLeads.filter(
      (l) => Array.isArray(l.compliance_gaps) && l.compliance_gaps.length > 0
    ).length;
    const mfg = companyLeads.filter((l) => l.channel_type === "Manufacturer").length;
    return { total: companyLeads.length, high, emails, gaps, mfg };
  }, [companyLeads]);

  const stateOptions = useMemo(() => {
    if (filters.country === "Any Country") return ["Any"];
    return ["Any", ...(COUNTRY_STATES[filters.country] || [])];
  }, [filters.country]);

  function handleLogin(next: UserSession) {
    saveSession(next);
    setSession(next);
  }

  function handleLogout() {
    saveSession(null);
    setSession(null);
    setRawLeads([]);
    setActiveJobId("");
    setJobStatus(null);
    setSelectedCid(null);
    setCardDetails({});
    setMode("search");
  }

  function updateFilter<K extends keyof FilterState>(key: K, value: FilterState[K]) {
    setFilters((prev) => {
      const next = { ...prev, [key]: value };
      if (key === "country" && value !== prev.country) {
        next.state = "Any";
        void fetchLeads(String(value));
      }
      return next;
    });
  }

  function clearFilters() {
    setFilters(DEFAULT_FILTERS);
    void fetchLeads("Any Country");
  }

  async function startSearch(continueSearch = false, overrideQuery?: string) {
    const fq = continueSearch
      ? activeQuery
      : overrideQuery !== undefined
      ? overrideQuery
      : buildFinalQuery(filters);

    if (!fq) {
      setError("Type something to search for.");
      return;
    }

    setError("");
    setSearching(true);
    try {
      const countryFilter =
        filters.country === "Any Country" ? "" : filters.country.toLowerCase();
      const res = await apiRequest<{ job_id?: string }>("/search/start", {
        method: "POST",
        token,
        params: {
          query: fq,
          continue_search: continueSearch ? "true" : "false",
          scan_all_remaining: filters.scanAll ? "true" : "false",
          country_filter: countryFilter,
          trusted_only: "false",
          quality_threshold: filters.qualityThreshold,
        },
        timeoutMs: 30000,
      });
      setActiveJobId(res.job_id || "");
      setActiveQuery(fq);
      setJobStatus({ status: "queued", saved_total: 0, pages_scanned: 0 });
      if (!continueSearch) {
        setSelectedCid(null);
        setCardDetails({});
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Search failed.");
    } finally {
      setSearching(false);
    }
  }

  function handleSearchSubmit(e: FormEvent) {
    e.preventDefault();
    void startSearch(false);
  }

  async function handleSelectLead(row: Lead, cid: string) {
    if (selectedCid === cid) {
      setSelectedCid(null);
      return;
    }
    setSelectedCid(cid);
    if (!cardDetails[cid]) {
      setCardDetails((prev) => ({ ...prev, [cid]: row }));
      const company = safe(row.company);
      if (company) {
        setLoadingDetailCid(cid);
        try {
          const data = await apiRequest<{
            signals?: string[];
            sources?: { news?: { title?: string; url?: string }[] };
            social?: Record<string, string>;
          }>("/research/deep", {
            method: "POST",
            token,
            body: {
              company,
              website: safe(row.active_website || row.website),
              country: safe(row.country_detected) || "india",
              query: activeQuery,
            },
            timeoutMs: 45000,
          });
          setCardDetails((prev) => ({
            ...prev,
            [cid]: {
              ...(prev[cid] || row),
              _research_signals: data.signals || [],
              _research_news: (data.sources?.news || []).slice(0, 3),
              _research_social: data.social || {},
            },
          }));
        } catch {
          // keep base lead card data
        } finally {
          setLoadingDetailCid((cur) => (cur === cid ? null : cur));
        }
      }
    }
  }

  async function handleDeleteAll() {
    setError("");
    try {
      await apiRequest("/clear", { method: "DELETE", token, timeoutMs: 15000 });
      setRawLeads([]);
      setActiveJobId("");
      setActiveQuery("");
      setJobStatus(null);
      setSelectedCid(null);
      setCardDetails({});
      setConfirmDelete(false);
      showToast("All leads deleted");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to delete leads.");
    }
  }

  async function handleManualDirScan(e: FormEvent) {
    e.preventDefault();
    if (!manualDirUrl.trim()) return;
    setManualDirLoading(true);
    setError("");
    try {
      const res = await apiRequest<{
        extracted?: number;
        saved?: number;
        companies?: DirectoryCompany[];
      }>("/leads/extract-directory", {
        method: "POST",
        token,
        body: {
          website: manualDirUrl.trim(),
          content: "",
          query: manualDirQuery.trim() || activeQuery,
        },
        timeoutMs: 90000,
      });
      setManualDirResult(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Directory scan failed.");
    } finally {
      setManualDirLoading(false);
    }
  }

  async function handleEnrichCompliance() {
    setEnrichLoading(true);
    setEnrichMsg("");
    setError("");
    try {
      const cf = filters.country === "Any Country" ? "" : filters.country.toLowerCase();
      const res = await apiRequest<{ checked?: number }>("/leads/enrich-compliance", {
        method: "POST",
        token,
        params: { limit: enrichCount, country_filter: cf },
        timeoutMs: 120000,
      });
      setEnrichMsg(`Checked ${res.checked || 0} companies. Refreshing leads…`);
      await fetchLeads();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Compliance check failed.");
    } finally {
      setEnrichLoading(false);
    }
  }

  if (!session) {
    return <LoginView onLogin={handleLogin} />;
  }

  const selectedLead = selectedCid ? cardDetails[selectedCid] : null;
  const exportCols = Object.keys(ALL_COLUMNS).filter((c) =>
    filteredLeads.some((l) => l[c] !== undefined)
  );

  return (
    <div className="app-shell">
      {mobileNavOpen && (
        <div className="sidebar-backdrop" onClick={() => setMobileNavOpen(false)} />
      )}

      <aside className={`sidebar ${mobileNavOpen ? "open" : ""}`}>
        <div className="sb-head">
          <div className="sb-logo">
            Buye<em>ra</em>
          </div>
          <div className="sb-user-pill">@{session.username}</div>
          <button
            type="button"
            className="sb-close-mobile"
            onClick={() => setMobileNavOpen(false)}
            aria-label="Close sidebar"
          >
            <X size={18} />
          </button>
        </div>

        <button type="button" className="btn btn-sb-outline" onClick={handleLogout}>
          <LogOut size={14} /> Sign out
        </button>

        <div className="sb-section">Tools</div>
        <button
          type="button"
          className={`btn btn-sb-nav ${mode === "search" ? "active" : ""}`}
          onClick={() => {
            setMode("search");
            setMobileNavOpen(false);
          }}
        >
          <Search size={14} /> Lead Search
        </button>
        <button
          type="button"
          className={`btn btn-sb-nav ${mode === "assistant" ? "active" : ""}`}
          onClick={() => {
            setMode("assistant");
            setMobileNavOpen(false);
          }}
        >
          <Bot size={14} /> AI Assistant
        </button>

        <div className="sb-section">Filters</div>

        <label className="sb-field">
          <span>Country</span>
          <select
            value={filters.country}
            onChange={(e) => updateFilter("country", e.target.value)}
          >
            {ALL_COUNTRIES.map((c) => (
              <option key={c} value={c}>
                {c}
              </option>
            ))}
          </select>
        </label>

        <label className="sb-field">
          <span>State / Region</span>
          <select
            value={filters.state}
            onChange={(e) => updateFilter("state", e.target.value)}
            disabled={filters.country === "Any Country"}
          >
            {stateOptions.map((s) => (
              <option key={s} value={s}>
                {s}
              </option>
            ))}
          </select>
        </label>

        <label className="sb-field">
          <span>City</span>
          <input
            type="text"
            value={filters.city}
            onChange={(e) => updateFilter("city", e.target.value)}
            placeholder="e.g. Mumbai"
          />
        </label>

        <label className="sb-field">
          <span>Industry</span>
          <select
            value={filters.industry}
            onChange={(e) => updateFilter("industry", e.target.value)}
          >
            <option value="Any">Any</option>
            {ALL_INDUSTRIES.map((i) => (
              <option key={i} value={i}>
                {i}
              </option>
            ))}
          </select>
        </label>

        <label className="sb-field">
          <span>Business type</span>
          <select
            value={filters.channel}
            onChange={(e) => updateFilter("channel", e.target.value)}
          >
            <option value="Any">Any</option>
            {CHANNEL_TYPES.map((c) => (
              <option key={c} value={c}>
                {c}
              </option>
            ))}
          </select>
        </label>

        <label className="sb-field">
          <span>Priority</span>
          <select
            value={filters.importance}
            onChange={(e) => updateFilter("importance", e.target.value)}
          >
            <option value="Any">Any</option>
            <option value="High">High</option>
            <option value="Medium">Medium</option>
            <option value="Low">Low</option>
          </select>
        </label>

        <label className="sb-field">
          <span>Min score: {filters.minScore.toFixed(2)}</span>
          <input
            type="range"
            min={0}
            max={1}
            step={0.05}
            value={filters.minScore}
            onChange={(e) => updateFilter("minScore", Number(e.target.value))}
          />
        </label>

        <label className="sb-field">
          <span>Sort by</span>
          <select value={filters.sort} onChange={(e) => updateFilter("sort", e.target.value)}>
            {SORT_OPTIONS.map((s) => (
              <option key={s} value={s}>
                {s}
              </option>
            ))}
          </select>
        </label>

        <div className="sb-checks">
          <label>
            <input
              type="checkbox"
              checked={filters.hasEmail}
              onChange={(e) => updateFilter("hasEmail", e.target.checked)}
            />
            Has email
          </label>
          <label>
            <input
              type="checkbox"
              checked={filters.hasPhone}
              onChange={(e) => updateFilter("hasPhone", e.target.checked)}
            />
            Has phone
          </label>
          <label>
            <input
              type="checkbox"
              checked={filters.gapsOnly}
              onChange={(e) => updateFilter("gapsOnly", e.target.checked)}
            />
            Compliance issues only
          </label>
          <label>
            <input
              type="checkbox"
              checked={filters.scanAll}
              onChange={(e) => updateFilter("scanAll", e.target.checked)}
            />
            Scan all pages (slower)
          </label>
        </div>

        <div className="sb-actions">
          <button type="button" className="btn btn-sb-outline" onClick={clearFilters}>
            Clear filters
          </button>
          {confirmDelete ? (
            <div className="sb-confirm">
              <span>Delete all leads?</span>
              <div className="sb-confirm-row">
                <button type="button" className="btn btn-danger btn-sm" onClick={handleDeleteAll}>
                  Yes
                </button>
                <button
                  type="button"
                  className="btn btn-sb-outline btn-sm"
                  onClick={() => setConfirmDelete(false)}
                >
                  Cancel
                </button>
              </div>
            </div>
          ) : (
            <button
              type="button"
              className="btn btn-sb-danger"
              onClick={() => setConfirmDelete(true)}
            >
              <Trash2 size={14} /> Delete leads
            </button>
          )}
        </div>
      </aside>

      <main className="main-area">
        <div className="mobile-topbar">
          <button
            type="button"
            className="icon-btn"
            onClick={() => setMobileNavOpen(true)}
            aria-label="Open filters"
          >
            <Menu size={20} />
          </button>
          <div className="mobile-brand">
            Buye<em>ra</em>
          </div>
          <span className="mobile-user">@{session.username}</span>
        </div>

        {toast && (
          <div className="toast">
            <CheckCircle2 size={15} /> {toast}
          </div>
        )}

        {mode === "assistant" ? (
          <AssistantView token={token} onBack={() => setMode("search")} />
        ) : (
          <div className="content-wrap">
            <header className="search-hero">
              <div className="search-eyebrow">B2B Lead Discovery</div>
              <h1>Find your next customer</h1>
              <p>
                Search for importers, manufacturers, distributors, and traders — anywhere in the
                world.
              </p>
            </header>

            <form className="search-bar" onSubmit={handleSearchSubmit}>
              <div className="search-input-wrap">
                <Search size={17} className="search-icon" />
                <input
                  type="text"
                  value={filters.query}
                  onChange={(e) => updateFilter("query", e.target.value)}
                  placeholder='e.g. "LED importers Gujarat" or "pharma distributors Mumbai"'
                />
              </div>
              <button type="submit" className="btn btn-primary" disabled={searching}>
                {searching ? <Loader2 size={16} className="spin" /> : "Search"}
              </button>
              <button
                type="button"
                className="btn btn-secondary"
                onClick={() => void fetchLeads()}
                disabled={loadingLeads}
              >
                <RefreshCw size={15} className={loadingLeads ? "spin" : ""} /> Refresh
              </button>
            </form>

            <div className="chips-row">
              {SUGGESTION_CHIPS.map((chip) => (
                <button
                  key={chip}
                  type="button"
                  className="chip"
                  onClick={() => {
                    updateFilter("query", chip);
                    void startSearch(false, chip);
                  }}
                >
                  {chip}
                </button>
              ))}
            </div>

            <div className="presearch-card">
              <div className="presearch-label">
                <SlidersHorizontal size={13} /> Filter before you search
              </div>
              <div className="presearch-grid">
                <label className="field">
                  <span>Country</span>
                  <select
                    value={filters.country}
                    onChange={(e) => updateFilter("country", e.target.value)}
                  >
                    {ALL_COUNTRIES.map((c) => (
                      <option key={c} value={c}>
                        {c}
                      </option>
                    ))}
                  </select>
                </label>
                <label className="field">
                  <span>Industry</span>
                  <select
                    value={filters.industry}
                    onChange={(e) => updateFilter("industry", e.target.value)}
                  >
                    <option value="Any">Any</option>
                    {ALL_INDUSTRIES.map((i) => (
                      <option key={i} value={i}>
                        {i}
                      </option>
                    ))}
                  </select>
                </label>
                <label className="field">
                  <span>Business type</span>
                  <select
                    value={filters.channel}
                    onChange={(e) => updateFilter("channel", e.target.value)}
                  >
                    <option value="Any">Any</option>
                    {CHANNEL_TYPES.map((c) => (
                      <option key={c} value={c}>
                        {c}
                      </option>
                    ))}
                  </select>
                </label>
                <label className="field">
                  <span>Result quality</span>
                  <select
                    value={filters.qualityThreshold}
                    onChange={(e) => updateFilter("qualityThreshold", Number(e.target.value))}
                  >
                    {QUALITY_LABELS.map((lbl, idx) => (
                      <option key={lbl} value={idx}>
                        {lbl}
                      </option>
                    ))}
                  </select>
                </label>
              </div>
            </div>

            {error && (
              <div className="alert alert-error alert-dismiss">
                <span>{error}</span>
                <button type="button" className="icon-btn" onClick={() => setError("")}>
                  <X size={14} />
                </button>
              </div>
            )}

            {activeJobId && jobStatus && (
              <div className="status-banner-wrap">
                {(jobStatus.status === "running" || jobStatus.status === "queued") && (
                  <>
                    <div className="alert alert-info">
                      <Loader2 size={15} className="spin" />
                      <span>
                        Searching — <strong>{jobStatus.saved_total || 0}</strong> companies found so
                        far · {jobStatus.pages_scanned || 0} pages scanned · auto-refreshing
                      </span>
                    </div>
                    <div className="progress-track">
                      <div
                        className="progress-fill"
                        style={{
                          width: `${Math.min(((jobStatus.saved_total || 0) / 50) * 100, 100)}%`,
                        }}
                      />
                    </div>
                  </>
                )}
                {jobStatus.status === "completed" && jobStatus.ask_continue && (
                  <div className="continue-row">
                    <div className="alert alert-success">
                      Found <strong>{jobStatus.saved_total || 0}</strong> companies. More pages
                      available.
                    </div>
                    <div className="row-actions">
                      <button
                        type="button"
                        className="btn btn-primary btn-sm"
                        onClick={() => void startSearch(true)}
                      >
                        Find more →
                      </button>
                      <button
                        type="button"
                        className="btn btn-secondary btn-sm"
                        onClick={() => {
                          setActiveJobId("");
                          setJobStatus(null);
                        }}
                      >
                        Done
                      </button>
                    </div>
                  </div>
                )}
              </div>
            )}

            {companyLeads.length > 0 ? (
              <>
                <div className="metrics-grid">
                  <div className="metric-card">
                    <span>Companies</span>
                    <strong>{metrics.total}</strong>
                  </div>
                  <div className="metric-card">
                    <span>High priority</span>
                    <strong>{metrics.high}</strong>
                  </div>
                  <div className="metric-card">
                    <span>Have email</span>
                    <strong>{metrics.emails}</strong>
                  </div>
                  <div className="metric-card">
                    <span>Compliance gaps</span>
                    <strong>{metrics.gaps}</strong>
                  </div>
                  <div className="metric-card">
                    <span>Manufacturers</span>
                    <strong>{metrics.mfg}</strong>
                  </div>
                </div>

                <div className="tabs-bar">
                  {(
                    [
                      ["all", `All (${companyLeads.length})`],
                      ["high", "High priority"],
                      ["gaps", "Compliance gaps"],
                      ["mfg", "Manufacturers"],
                      ["imp", "Importers"],
                      ["trade", "Traders & distributors"],
                      ["dir", "Directories"],
                    ] as [TabId, string][]
                  ).map(([id, label]) => (
                    <button
                      key={id}
                      type="button"
                      className={`tab-btn ${activeTab === id ? "active" : ""}`}
                      onClick={() => {
                        setActiveTab(id);
                        setSelectedCid(null);
                      }}
                    >
                      {label}
                    </button>
                  ))}
                </div>

                {activeTab === "gaps" && (
                  <div className="alert alert-warn">
                    These companies are missing BIS, GST, IEC, or MCA registrations — strong
                    prospects for compliance services.
                  </div>
                )}

                {activeTab === "dir" && (
                  <div className="card tool-card">
                    <h3>
                      <FolderSearch size={16} /> Manually scan a directory URL
                    </h3>
                    <form onSubmit={handleManualDirScan} className="inline-form">
                      <input
                        type="url"
                        value={manualDirUrl}
                        onChange={(e) => setManualDirUrl(e.target.value)}
                        placeholder="https://www.indiamart.com/…"
                      />
                      <input
                        type="text"
                        value={manualDirQuery}
                        onChange={(e) => setManualDirQuery(e.target.value)}
                        placeholder="What kind of companies are listed?"
                      />
                      <button type="submit" className="btn btn-primary" disabled={manualDirLoading}>
                        {manualDirLoading ? <Loader2 size={15} className="spin" /> : "Scan"}
                      </button>
                    </form>
                    {manualDirResult && (
                      <div className="stack">
                        <div className="alert alert-success">
                          Found {manualDirResult.extracted || 0} companies, saved{" "}
                          {manualDirResult.saved || 0}
                        </div>
                        {manualDirResult.companies && manualDirResult.companies.length > 0 && (
                          <button
                            type="button"
                            className="btn btn-secondary btn-sm"
                            onClick={() =>
                              downloadCsv(
                                manualDirResult.companies!.map((c) => ({
                                  Company: safe(c.company),
                                  City: safe(c.city),
                                  Phone: safe(c.phone),
                                  Email: safe(c.email),
                                  Website: safe(c.website),
                                  Products: safe(c.products),
                                })),
                                ["Company", "City", "Phone", "Email", "Website", "Products"],
                                "directory_scan.csv"
                              )
                            }
                          >
                            <Download size={14} /> Download extracted CSV
                          </button>
                        )}
                      </div>
                    )}
                  </div>
                )}

                <div className="results-toolbar">
                  <span className="muted small">
                    <strong>
                      {filteredLeads.length !== tabLeads.length
                        ? `${filteredLeads.length} of ${tabLeads.length}`
                        : tabLeads.length}{" "}
                      companies
                    </strong>{" "}
                    · click a card to view details
                  </span>
                  <div className="toolbar-actions">
                    <button
                      type="button"
                      className="btn btn-secondary btn-sm"
                      onClick={() => {
                        setDraftCols(visibleCols);
                        setShowColPicker((v) => !v);
                      }}
                    >
                      <Columns3 size={14} /> Columns
                    </button>
                    <button
                      type="button"
                      className="btn btn-secondary btn-sm"
                      onClick={() => downloadCsv(filteredLeads, exportCols, `leads_${activeTab}.csv`)}
                      disabled={filteredLeads.length === 0}
                    >
                      <Download size={14} /> Export CSV
                    </button>
                    <div className="segmented">
                      <button
                        type="button"
                        className={viewMode === "cards" ? "active" : ""}
                        onClick={() => setViewMode("cards")}
                      >
                        <LayoutGrid size={14} /> Cards
                      </button>
                      <button
                        type="button"
                        className={viewMode === "table" ? "active" : ""}
                        onClick={() => setViewMode("table")}
                      >
                        <Table2 size={14} /> Table
                      </button>
                    </div>
                  </div>
                </div>

                {showColPicker && (
                  <div className="card col-picker">
                    {Object.entries(COLUMN_GROUPS).map(([grp, cols]) => (
                      <div key={grp} className="col-group">
                        <div className="col-group-title">{grp}</div>
                        <div className="col-group-grid">
                          {cols.map((colKey) => (
                            <label key={`${grp}_${colKey}`} className="check-inline">
                              <input
                                type="checkbox"
                                checked={draftCols.includes(colKey)}
                                onChange={(e) =>
                                  setDraftCols((prev) =>
                                    e.target.checked
                                      ? Array.from(new Set([...prev, colKey]))
                                      : prev.filter((c) => c !== colKey)
                                  )
                                }
                              />
                              {ALL_COLUMNS[colKey] || colKey}
                            </label>
                          ))}
                        </div>
                      </div>
                    ))}
                    <div className="row-actions">
                      <button
                        type="button"
                        className="btn btn-primary btn-sm"
                        onClick={() => {
                          setVisibleCols(draftCols.length > 0 ? draftCols : DEFAULT_COLUMNS);
                          setShowColPicker(false);
                        }}
                      >
                        Apply columns
                      </button>
                      <button
                        type="button"
                        className="btn btn-secondary btn-sm"
                        onClick={() => {
                          setVisibleCols(DEFAULT_COLUMNS);
                          setDraftCols(DEFAULT_COLUMNS);
                          setShowColPicker(false);
                        }}
                      >
                        Reset defaults
                      </button>
                    </div>
                  </div>
                )}

                {viewMode === "table" ? (
                  <ResultsTable
                    leads={filteredLeads}
                    columns={visibleCols}
                    filename={`leads_${activeTab}.csv`}
                  />
                ) : filteredLeads.length === 0 ? (
                  <div className="empty-state">
                    <Search size={28} />
                    <h3>No results match your filters</h3>
                    <p>Try adjusting the filters in the sidebar.</p>
                  </div>
                ) : (
                  <div className={`split-view ${selectedLead ? "has-detail" : ""}`}>
                    <div className="cards-list">
                      {filteredLeads.map((row, idx) => {
                        const cid = cardId(row, idx);
                        const isSel = selectedCid === cid;
                        const score = Number(row.final_score || 0);
                        const ringCls = score >= 0.6 ? "high" : score >= 0.35 ? "medium" : "low";
                        const imp = (safe(row.importance) || "low").toLowerCase();
                        const gaps = Array.isArray(row.compliance_gaps) ? row.compliance_gaps : [];
                        const loc = [safe(row.city), safe(row.country_detected)]
                          .filter(Boolean)
                          .join(", ");
                        const meta = [
                          loc,
                          safe(row.channel_type),
                          safe(row.email).includes("@") ? "email" : "",
                        ]
                          .filter(Boolean)
                          .join(" · ");

                        return (
                          <button
                            key={cid}
                            type="button"
                            className={`lead-card ${isSel ? "active" : ""}`}
                            onClick={() => void handleSelectLead(row, cid)}
                          >
                            <div className={`score-ring ${ringCls}`}>{score.toFixed(2)}</div>
                            <div className="lc-body">
                              <div className="lc-name">
                                {safe(row.company) || "Unknown"}
                                {row.is_directory ? " · Directory" : ""}
                              </div>
                              <div className="lc-meta">{meta || "B2B lead"}</div>
                            </div>
                            <div className="lc-badges">
                              <span
                                className={`badge b-${
                                  imp === "high" ? "high" : imp === "medium" ? "medium" : "low"
                                }`}
                              >
                                {imp === "high" ? "High" : imp === "medium" ? "Med" : "Low"}
                              </span>
                              {gaps.length > 0 ? (
                                <span className="badge b-gap">Gaps</span>
                              ) : (
                                <span className="badge b-clean">✓</span>
                              )}
                            </div>
                          </button>
                        );
                      })}
                    </div>

                    {selectedLead && selectedCid && (
                      <DetailPanel
                        lead={selectedLead}
                        token={token}
                        activeQuery={activeQuery}
                        loadingResearch={loadingDetailCid === selectedCid}
                        onClose={() => setSelectedCid(null)}
                        onUpdateLead={(updated) =>
                          setCardDetails((prev) => ({ ...prev, [selectedCid]: updated }))
                        }
                      />
                    )}
                  </div>
                )}

                {linkedinLeads.length > 0 && (
                  <details className="card tool-details">
                    <summary>LinkedIn contacts ({linkedinLeads.length})</summary>
                    <ResultsTable
                      leads={linkedinLeads}
                      columns={["name", "profile", "snippet", "searched_query", "created_at"]}
                      filename="linkedin_leads.csv"
                    />
                  </details>
                )}

                <details className="card tool-details">
                  <summary>
                    <ShieldCheck size={16} /> Check licences & registrations — BIS, GST, IEC, MCA
                  </summary>
                  <p className="muted small">
                    Find which companies are missing key Indian government registrations.
                  </p>
                  <div className="enrich-row">
                    <label className="field">
                      <span>Companies to check: {enrichCount}</span>
                      <input
                        type="range"
                        min={5}
                        max={100}
                        step={5}
                        value={enrichCount}
                        onChange={(e) => setEnrichCount(Number(e.target.value))}
                      />
                    </label>
                    <button
                      type="button"
                      className="btn btn-primary"
                      onClick={handleEnrichCompliance}
                      disabled={enrichLoading}
                    >
                      {enrichLoading ? (
                        <>
                          <Loader2 size={15} className="spin" /> Checking…
                        </>
                      ) : (
                        "Start checking"
                      )}
                    </button>
                  </div>
                  {enrichMsg && <div className="alert alert-success">{enrichMsg}</div>}
                </details>
              </>
            ) : !activeJobId && !loadingLeads ? (
              <div className="empty-state hero-empty">
                <Globe2 size={36} />
                <h3>Ready to discover leads</h3>
                <p>
                  Type what you&apos;re looking for above — try{" "}
                  <em>electronics importers Gujarat</em> or <em>steel traders Dubai</em>.
                </p>
              </div>
            ) : null}
          </div>
        )}
      </main>
    </div>
  );
}
