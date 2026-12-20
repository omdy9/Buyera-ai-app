import { useState, type FormEvent } from "react";
import { ArrowRight, Loader2 } from "lucide-react";
import { apiRequest } from "../api";
import type { UserSession } from "../types";

interface Props {
  onLogin: (session: UserSession) => void;
}

export function LoginView({ onLogin }: Props) {
  const [tab, setTab] = useState<"login" | "register">("login");
  const [username, setUsername] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    setError("");
    const u = username.trim().toLowerCase();

    if (!u || !password) {
      setError("Enter your username and password.");
      return;
    }
    if (tab === "register") {
      if (password !== confirm) {
        setError("Passwords don't match.");
        return;
      }
      if (password.length < 6) {
        setError("Password must be at least 6 characters.");
        return;
      }
    }

    setLoading(true);
    try {
      const path = tab === "login" ? "/auth/login" : "/auth/register";
      const body =
        tab === "login" ? { username: u, password } : { username: u, password, email: email.trim() };
      const data = await apiRequest<UserSession>(path, { method: "POST", body, timeoutMs: 15000 });
      onLogin({
        token: data.token,
        user_id: data.user_id,
        username: data.username,
        role: data.role || "user",
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Authentication failed.");
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="auth-page">
      <div className="auth-card">
        <div className="auth-brand">
          Buye<em>ra</em>
        </div>
        <p className="auth-subtitle">AI-powered B2B lead discovery</p>

        <div className="auth-tabs" role="tablist">
          <button
            type="button"
            role="tab"
            aria-selected={tab === "login"}
            className={`auth-tab ${tab === "login" ? "active" : ""}`}
            onClick={() => {
              setTab("login");
              setError("");
            }}
          >
            Sign in
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === "register"}
            className={`auth-tab ${tab === "register" ? "active" : ""}`}
            onClick={() => {
              setTab("register");
              setError("");
            }}
          >
            Create account
          </button>
        </div>

        <form onSubmit={handleSubmit} className="auth-form">
          <label className="field">
            <span>Username</span>
            <input
              type="text"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              placeholder={tab === "login" ? "your-username" : "choose a username"}
              autoComplete="username"
            />
          </label>

          {tab === "register" && (
            <label className="field">
              <span>Email (optional)</span>
              <input
                type="email"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                placeholder="you@company.com"
                autoComplete="email"
              />
            </label>
          )}

          <label className="field">
            <span>Password</span>
            <input
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder={tab === "login" ? "••••••••" : "min. 6 characters"}
              autoComplete={tab === "login" ? "current-password" : "new-password"}
            />
          </label>

          {tab === "register" && (
            <label className="field">
              <span>Confirm password</span>
              <input
                type="password"
                value={confirm}
                onChange={(e) => setConfirm(e.target.value)}
                placeholder="repeat password"
                autoComplete="new-password"
              />
            </label>
          )}

          {error && <div className="alert alert-error">{error}</div>}

          <button type="submit" className="btn btn-primary btn-full" disabled={loading}>
            {loading ? (
              <Loader2 size={16} className="spin" />
            ) : (
              <>
                {tab === "login" ? "Sign in" : "Create account"}
                <ArrowRight size={16} />
              </>
            )}
          </button>
        </form>
      </div>
    </div>
  );
}
