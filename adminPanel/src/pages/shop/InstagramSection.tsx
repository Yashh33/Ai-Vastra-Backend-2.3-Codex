import { useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";

import { adminFetch } from "../../lib/api";
import { errorMessage } from "../../lib/promptLibrary";
import type { AdminSession } from "../../lib/types";

type InstagramStatus = {
  connected: boolean;
  ig_username: string | null;
  connected_at: string | null;
  token_expires_at: string | null;
  token_expired: boolean;
  configured: boolean;
};

// Same reasons as the backend (instagram_tryon/connect_api.REASON_TEXT).
const REASON_TEXT: Record<string, string> = {
  denied: "Instagram login was cancelled.",
  not_configured: "Instagram connect is not set up on the backend yet.",
  invalid_state: "This connect link is not valid. Start again.",
  expired_state: "This connect link expired (15 minutes). Start again.",
  state_used: "This connect link was already used. Start again.",
  missing_code: "Instagram did not send a login code. Try again.",
  shop_not_found: "The shop no longer exists.",
  token_exchange_failed: "Instagram did not accept the login. Try again.",
  profile_failed: "Could not read the Instagram account. Try again.",
  linked_to_other_shop: "This Instagram account is already linked to another shop.",
  save_failed: "Could not save the connection. Try again.",
  webhook_subscribe_failed: "Connected, but Instagram notifications could not be switched on. Connect again to retry.",
};

export type InstagramNotice = { ok: boolean; text: string } | null;

/** Reads ?instagram=connected / ?instagram=error&reason=... once (after the Instagram login), then removes them. */
export function useInstagramReturnNotice(): InstagramNotice {
  const [searchParams, setSearchParams] = useSearchParams();
  const [notice, setNotice] = useState<InstagramNotice>(null);

  useEffect(() => {
    const result = searchParams.get("instagram");
    if (!result) return;
    if (result === "connected") {
      setNotice({ ok: true, text: "Instagram connected." });
    } else {
      const reason = searchParams.get("reason") || "";
      setNotice({ ok: false, text: `Instagram not connected: ${REASON_TEXT[reason] || "something went wrong. Try again."}` });
    }
    const next = new URLSearchParams(searchParams);
    next.delete("instagram");
    next.delete("reason");
    setSearchParams(next, { replace: true });
  }, [searchParams, setSearchParams]);

  return notice;
}

export function InstagramNoticeLine({ notice }: { notice: InstagramNotice }) {
  if (!notice) return null;
  return <p className={notice.ok ? "notice" : "notice error-text"}>{notice.text}</p>;
}

function formatDate(value: string | null) {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleDateString();
}

export function InstagramSection({
  session,
  shopId,
  onStatus,
}: {
  session: AdminSession;
  shopId: string;
  /** Told whether the shop is connected, after each load / disconnect. */
  onStatus?: (connected: boolean) => void;
}) {
  const base = `/admin/shops/${encodeURIComponent(shopId)}/instagram`;
  const notice = useInstagramReturnNotice();
  const [status, setStatus] = useState<InstagramStatus | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");

  async function load() {
    setLoading(true);
    try {
      const next = await adminFetch<InstagramStatus>(session, base);
      setStatus(next);
      onStatus?.(next.connected);
    } catch (err) {
      setMessage(`Could not load Instagram status: ${errorMessage(err)}`);
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    void load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [shopId]);

  async function handleConnect() {
    setBusy(true);
    setMessage("");
    try {
      const result = await adminFetch<{ authorize_url: string }>(session, `${base}/connect-url`, { method: "POST" });
      window.location.assign(result.authorize_url);
    } catch (err) {
      setMessage(`Connect failed: ${errorMessage(err)}`);
      setBusy(false);
    }
  }

  async function handleDisconnect() {
    const name = status?.ig_username ? `@${status.ig_username}` : "this Instagram account";
    if (!window.confirm(`Disconnect ${name} from this shop?`)) return;
    setBusy(true);
    setMessage("");
    try {
      const next = await adminFetch<InstagramStatus>(session, `${base}/disconnect`, { method: "POST" });
      setStatus(next);
      onStatus?.(next.connected);
      setMessage("Instagram disconnected.");
    } catch (err) {
      setMessage(`Disconnect failed: ${errorMessage(err)}`);
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="section">
      <h2>Connection</h2>
      <InstagramNoticeLine notice={notice} />
      {loading ? (
        <p className="tiny muted">Loading…</p>
      ) : status?.connected ? (
        <div className="stack">
          <p>
            Connected as <strong>@{status.ig_username || "unknown"}</strong>{" "}
            {status.token_expired ? (
              <span className="warn-text">(login expired: connect again)</span>
            ) : (
              <span className="muted">(renews automatically)</span>
            )}
          </p>
          <p className="tiny muted">
            Connected {formatDate(status.connected_at)} · current login valid until {formatDate(status.token_expires_at)}
          </p>
          <div className="row">
            <button className="btn" type="button" onClick={() => void handleConnect()} disabled={busy}>
              {busy ? "Working…" : "Reconnect"}
            </button>
            <button className="btn btn-danger-outline" type="button" onClick={() => void handleDisconnect()} disabled={busy}>
              Disconnect
            </button>
          </div>
        </div>
      ) : (
        <div className="stack">
          <p className="muted">Not connected</p>
          {status && !status.configured ? (
            <p className="tiny warn-text">Instagram connect is not set up on the backend yet.</p>
          ) : null}
          <div className="row">
            <button className="btn btn-primary" type="button" onClick={() => void handleConnect()} disabled={busy}>
              {busy ? "Opening Instagram…" : "Connect Instagram"}
            </button>
          </div>
        </div>
      )}
      {message ? <p className="tiny muted">{message}</p> : null}
    </section>
  );
}
