import { useEffect, useRef, useState, type FormEvent } from "react";
import { ArrowLeft, Bot, CheckCircle2, Download, Loader2, RotateCcw, Send } from "lucide-react";
import { apiRequest } from "../api";
import type { AssistantStatus, AssistantTurn, Lead } from "../types";
import { downloadCsv, safe } from "../utils";

interface Props {
  token: string;
  onBack: () => void;
}

export function AssistantView({ token, onBack }: Props) {
  const [history, setHistory] = useState<AssistantTurn[]>([]);
  const [pendingQ, setPendingQ] = useState("");
  const [pendingField, setPendingField] = useState("");
  const [ready, setReady] = useState(false);
  const [brief, setBrief] = useState<Record<string, unknown>>({});
  const [answer, setAnswer] = useState("");
  const [thinking, setThinking] = useState(false);
  const [error, setError] = useState("");

  const [jobId, setJobId] = useState("");
  const [status, setStatus] = useState<AssistantStatus | null>(null);
  const [results, setResults] = useState<Lead[]>([]);
  const startedRef = useRef(false);

  async function fetchNextQuestion(nextHistory: AssistantTurn[]) {
    setThinking(true);
    setError("");
    try {
      const res = await apiRequest<{
        ready?: boolean;
        brief_so_far?: Record<string, unknown>;
        question?: string;
        field?: string;
      }>("/assistant/ask", {
        method: "POST",
        token,
        body: { history: nextHistory },
        timeoutMs: 25000,
      });
      if (res.ready) {
        setReady(true);
        setBrief(res.brief_so_far || {});
      } else {
        setPendingQ(res.question || "What kind of leads are you looking for?");
        setPendingField(res.field || "");
      }
    } catch (err) {
      setError(
        err instanceof Error
          ? err.message
          : "Cannot reach assistant. Verify an LLM API key is configured on Vercel."
      );
    } finally {
      setThinking(false);
    }
  }

  useEffect(() => {
    if (!startedRef.current) {
      startedRef.current = true;
      void fetchNextQuestion([]);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (!jobId) return;
    let cancelled = false;

    const poll = async () => {
      try {
        const s = await apiRequest<AssistantStatus>(`/assistant/status/${jobId}`, {
          token,
          timeoutMs: 20000,
        });
        if (cancelled) return;
        setStatus(s);
        if (s.status === "completed") {
          const r = await apiRequest<{ results?: Lead[] }>(`/search/results/${jobId}`, {
            token,
            timeoutMs: 20000,
          });
          if (!cancelled) setResults(r.results || []);
          return;
        }
        if (s.status === "failed") return;
        window.setTimeout(poll, 2000);
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : "Could not load job status.");
        }
      }
    };

    void poll();
    return () => {
      cancelled = true;
    };
  }, [jobId, token]);

  function resetAll() {
    setHistory([]);
    setPendingQ("");
    setPendingField("");
    setReady(false);
    setBrief({});
    setAnswer("");
    setJobId("");
    setStatus(null);
    setResults([]);
    setError("");
    void fetchNextQuestion([]);
  }

  function handleSend(e: FormEvent) {
    e.preventDefault();
    const trimmed = answer.trim();
    if (!trimmed || thinking) return;
    const nextHistory = [
      ...history,
      { question: pendingQ, answer: trimmed, field: pendingField },
    ];
    setHistory(nextHistory);
    setAnswer("");
    setPendingQ("");
    setPendingField("");
    void fetchNextQuestion(nextHistory);
  }

  async function handleStartResearch() {
    setError("");
    setThinking(true);
    try {
      const res = await apiRequest<{ job_id?: string }>("/assistant/research", {
        method: "POST",
        token,
        body: { brief },
        timeoutMs: 20000,
      });
      setJobId(res.job_id || "");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not start research.");
    } finally {
      setThinking(false);
    }
  }

  const stage = status?.stage || "queued";
  const detail = status?.stage_detail || {};
  const progressPct =
    detail.total && detail.done ? Math.min((detail.done / Math.max(1, detail.total)) * 100, 100) : 15;

  return (
    <div className="assistant-wrap">
      <button type="button" className="btn btn-ghost btn-sm" onClick={onBack}>
        <ArrowLeft size={15} /> Back to search
      </button>

      <div className="assistant-hero">
        <div className="assistant-icon">
          <Bot size={24} />
        </div>
        <h2>AI Lead Research Assistant</h2>
        <p>
          I&apos;ll ask a few questions, then find companies whose email and phone pass our checks
          (clearly distinguishing <strong>Domain/MX valid</strong> vs{" "}
          <strong>Provider verified</strong>, and <strong>Format valid</strong> vs{" "}
          <strong>Carrier verified</strong>).
        </p>
      </div>

      {error && <div className="alert alert-error">{error}</div>}

      {jobId ? (
        <div className="card">
          <div className="alert alert-info">
            {stage === "searching" && `Searching for companies matching: ${detail.query || ""}`}
            {stage === "found_candidates" &&
              `Found ${detail.count || 0} candidate companies — now verifying contacts`}
            {stage === "verifying" &&
              `Verifying contacts: ${detail.done || 0}/${detail.total || 0} checked · ${
                detail.verified_so_far || 0
              } passed so far`}
            {stage === "done" && "Research complete!"}
            {stage === "queued" && "Queued…"}
          </div>

          {status?.status !== "completed" && status?.status !== "failed" && (
            <div className="progress-track">
              <div className="progress-fill" style={{ width: `${progressPct}%` }} />
            </div>
          )}

          {status?.status === "completed" && (
            <>
              <div className="alert alert-success">
                <CheckCircle2 size={16} /> Found <strong>{status.verified_count || 0}</strong> of{" "}
                <strong>{status.total_candidates || 0}</strong> companies with verified email and
                phone.
              </div>
              {results.length === 0 ? (
                <div className="alert alert-warn">
                  No companies passed strict verification for this brief. Try broadening your
                  location or industry.
                </div>
              ) : (
                <>
                  <div className="verified-grid">
                    {results.map((lead, idx) => (
                      <div key={String(lead._id || idx)} className="verified-card">
                        <strong>{safe(lead.company) || "Unknown"}</strong>
                        <div className="small">
                          Email: <strong>{safe(lead.email)}</strong>{" "}
                          <span className="badge b-clean">
                            {safe(lead.email_verification?.status) || "Checked"} (
                            {lead.email_verification?.score ?? "?"})
                          </span>
                        </div>
                        <div className="small">
                          Phone: <strong>{safe(lead.phone)}</strong>{" "}
                          <span className="badge b-clean">
                            {safe(lead.phone_verification?.status) || "Checked"} (
                            {lead.phone_verification?.country || "—"})
                          </span>
                        </div>
                        {safe(lead.active_website || lead.website) && (
                          <a
                            href={safe(lead.active_website || lead.website)}
                            target="_blank"
                            rel="noreferrer"
                            className="inline-link small"
                          >
                            {safe(lead.active_website || lead.website)}
                          </a>
                        )}
                      </div>
                    ))}
                  </div>
                  <button
                    type="button"
                    className="btn btn-secondary btn-sm"
                    onClick={() =>
                      downloadCsv(
                        results,
                        ["company", "email", "phone", "active_website", "compliance_gaps"],
                        "verified_leads.csv"
                      )
                    }
                  >
                    <Download size={14} /> Download verified CSV
                  </button>
                </>
              )}
              <div className="row-actions">
                <button type="button" className="btn btn-secondary" onClick={resetAll}>
                  <RotateCcw size={14} /> New research
                </button>
              </div>
            </>
          )}

          {status?.status === "failed" && (
            <div className="stack">
              <div className="alert alert-error">
                Research failed: {status.error || "Unknown error"}
              </div>
              <button type="button" className="btn btn-secondary" onClick={resetAll}>
                <RotateCcw size={14} /> Try again
              </button>
            </div>
          )}
        </div>
      ) : (
        <div className="chat-panel">
          <div className="chat-messages">
            {history.map((turn, i) => (
              <div key={i} className="chat-turn">
                <div className="bubble bubble-assistant">{turn.question}</div>
                <div className="bubble bubble-user">{turn.answer}</div>
              </div>
            ))}
            {thinking && (
              <div className="bubble bubble-assistant muted">
                <Loader2 size={14} className="spin" /> Thinking…
              </div>
            )}
            {!thinking && !ready && pendingQ && (
              <div className="bubble bubble-assistant">{pendingQ}</div>
            )}
          </div>

          {ready ? (
            <div className="brief-box">
              <div className="alert alert-success">
                <CheckCircle2 size={16} /> Got everything I need. Ready to start verified research.
              </div>
              <ul className="brief-list">
                {Object.entries(brief)
                  .filter(([, v]) => Boolean(v))
                  .map(([k, v]) => (
                    <li key={k}>
                      <strong>{k.replace(/_/g, " ")}:</strong> {String(v)}
                    </li>
                  ))}
              </ul>
              <div className="row-actions">
                <button type="button" className="btn btn-primary" onClick={handleStartResearch}>
                  Start verified research
                </button>
                <button type="button" className="btn btn-secondary" onClick={resetAll}>
                  <RotateCcw size={14} /> Start over
                </button>
              </div>
            </div>
          ) : (
            <form onSubmit={handleSend} className="chat-input-row">
              <input
                type="text"
                value={answer}
                onChange={(e) => setAnswer(e.target.value)}
                placeholder="Type your answer…"
                disabled={thinking}
              />
              <button type="submit" className="btn btn-primary" disabled={thinking || !answer.trim()}>
                <Send size={15} />
              </button>
            </form>
          )}
        </div>
      )}
    </div>
  );
}
