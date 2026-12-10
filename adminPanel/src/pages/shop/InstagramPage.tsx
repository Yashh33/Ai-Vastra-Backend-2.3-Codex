import { useCallback, useEffect, useState, type FormEvent, type KeyboardEvent } from "react";

import { adminFetch } from "../../lib/api";
import {
  downloadAdminFile,
  formatIndiaTime,
  indiaDate,
  instagramBase,
  LIMITS,
  type Funnel,
  type FunnelWindow,
  type InstagramSettings,
  type LeadsPage,
} from "../../lib/instagram";
import { errorMessage } from "../../lib/promptLibrary";
import type { AdminSession } from "../../lib/types";
import { InstagramPostsSection } from "./InstagramPosts";
import { InstagramSection } from "./InstagramSection";
import { useShopScreen } from "./ShopLayout";

// --------------------------------------------------------------- tags input

function TagsInput({
  values,
  onChange,
  maxItems,
  maxLength,
  lowerCase,
  placeholder,
}: {
  values: string[];
  onChange: (next: string[]) => void;
  maxItems: number;
  maxLength: number;
  lowerCase?: boolean;
  placeholder: string;
}) {
  const [draft, setDraft] = useState("");

  function add(raw: string) {
    let next = [...values];
    for (const piece of raw.split(",")) {
      let item = piece.trim().replace(/\s+/g, " ").slice(0, maxLength);
      if (lowerCase) item = item.toLowerCase();
      if (!item) continue;
      if (next.some((value) => value.toLowerCase() === item.toLowerCase())) continue;
      if (next.length >= maxItems) break;
      next = [...next, item];
    }
    onChange(next);
    setDraft("");
  }

  function handleKey(event: KeyboardEvent<HTMLInputElement>) {
    if (event.key === "Enter" || event.key === ",") {
      event.preventDefault();
      if (draft.trim()) add(draft);
    } else if (event.key === "Backspace" && !draft && values.length) {
      onChange(values.slice(0, -1));
    }
  }

  return (
    <div className="ig-tags">
      {values.map((value) => (
        <span className="ig-tag" key={value}>
          {value}
          <button type="button" aria-label={`Remove ${value}`} onClick={() => onChange(values.filter((v) => v !== value))}>
            ×
          </button>
        </span>
      ))}
      <input
        value={draft}
        maxLength={maxLength}
        placeholder={values.length >= maxItems ? `Max ${maxItems}` : placeholder}
        disabled={values.length >= maxItems}
        onChange={(event) => setDraft(event.target.value)}
        onKeyDown={handleKey}
        onBlur={() => draft.trim() && add(draft)}
      />
    </div>
  );
}

// --------------------------------------------------------------- settings

type SettingsForm = {
  ig_enabled: boolean;
  ig_keywords: string[];
  ig_allowed_cities: string[];
  ig_voucher_text: string;
  ig_voucher_valid_days: string;
  ig_daily_tryon_limit: string;
  store_address: string;
  store_maps_url: string;
};

function toForm(settings: InstagramSettings): SettingsForm {
  return {
    ig_enabled: settings.ig_enabled,
    ig_keywords: settings.ig_keywords,
    ig_allowed_cities: settings.ig_allowed_cities,
    ig_voucher_text: settings.ig_voucher_text || "",
    ig_voucher_valid_days: settings.ig_voucher_valid_days?.toString() ?? "",
    ig_daily_tryon_limit: settings.ig_daily_tryon_limit?.toString() ?? "",
    store_address: settings.store_address || "",
    store_maps_url: settings.store_maps_url || "",
  };
}

function SettingsSection({
  session,
  shopId,
  connected,
}: {
  session: AdminSession;
  shopId: string;
  connected: boolean | null;
}) {
  const url = `${instagramBase(shopId)}/settings`;
  const [form, setForm] = useState<SettingsForm | null>(null);
  const [serverConnected, setServerConnected] = useState(false);
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState<{ ok: boolean; text: string } | null>(null);

  useEffect(() => {
    let cancelled = false;
    adminFetch<InstagramSettings>(session, url)
      .then((settings) => {
        if (cancelled) return;
        setForm(toForm(settings));
        setServerConnected(settings.instagram_connected);
      })
      .catch((err) => !cancelled && setMessage({ ok: false, text: `Could not load settings: ${errorMessage(err)}` }));
    return () => {
      cancelled = true;
    };
  }, [session, url]);

  const isConnected = connected ?? serverConnected;

  function set<K extends keyof SettingsForm>(key: K, value: SettingsForm[K]) {
    setForm((current) => (current ? { ...current, [key]: value } : current));
    setMessage(null);
  }

  async function handleSave(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!form) return;
    setSaving(true);
    setMessage(null);
    try {
      const saved = await adminFetch<InstagramSettings>(session, url, { method: "PUT", body: JSON.stringify(form) });
      setForm(toForm(saved));
      setServerConnected(saved.instagram_connected);
      setMessage({ ok: true, text: "Settings saved." });
    } catch (err) {
      setMessage({ ok: false, text: errorMessage(err) });
    } finally {
      setSaving(false);
    }
  }

  return (
    <section className="section">
      <h2>Settings</h2>
      {!form ? (
        message ? <p className="error-text">{message.text}</p> : <p className="tiny muted">Loading…</p>
      ) : (
        <form className="stack" onSubmit={handleSave}>
          <label className="check ig-switch">
            <input
              type="checkbox"
              checked={form.ig_enabled}
              disabled={!form.ig_enabled && !isConnected}
              onChange={(event) => set("ig_enabled", event.target.checked)}
            />
            <span className="ig-switch-track" aria-hidden="true" />
            <strong>Instagram try-on</strong>
            <span className={form.ig_enabled ? "pill pill-ok" : "pill"}>{form.ig_enabled ? "ON" : "OFF"}</span>
          </label>
          {!isConnected ? (
            <p className="tiny warn-text">Connect the shop's Instagram account above before switching this on.</p>
          ) : null}

          <div className="grid-2">
            <div className="field">
              <span>Comment keywords (Enter to add)</span>
              <TagsInput
                values={form.ig_keywords}
                onChange={(next) => set("ig_keywords", next)}
                maxItems={LIMITS.keywords.maxItems}
                maxLength={LIMITS.keywords.maxLength}
                lowerCase
                placeholder="e.g. price"
              />
              <span className="tiny muted">
                {form.ig_keywords.length}/{LIMITS.keywords.maxItems}. A comment with one of these words gets the DM.
              </span>
            </div>
            <div className="field">
              <span>Allowed cities (Enter to add)</span>
              <TagsInput
                values={form.ig_allowed_cities}
                onChange={(next) => set("ig_allowed_cities", next)}
                maxItems={LIMITS.cities.maxItems}
                maxLength={LIMITS.cities.maxLength}
                placeholder="e.g. Ahmedabad"
              />
              <span className="tiny muted">
                {form.ig_allowed_cities.length}/{LIMITS.cities.maxItems}. Others are invited to visit the store.
              </span>
            </div>
            <label className="field">
              <span>Voucher text (optional, one line)</span>
              <input
                className="input"
                value={form.ig_voucher_text}
                maxLength={LIMITS.voucherText}
                placeholder="e.g. 10% off making charges"
                onChange={(event) => set("ig_voucher_text", event.target.value.replace(/[\r\n]+/g, " "))}
              />
              <span className="tiny muted">
                {form.ig_voucher_text.length}/{LIMITS.voucherText}. Empty = no voucher.
              </span>
            </label>
            <label className="field">
              <span>Voucher valid for (days)</span>
              <input
                className="input"
                type="number"
                min={LIMITS.voucherDays.min}
                max={LIMITS.voucherDays.max}
                value={form.ig_voucher_valid_days}
                onChange={(event) => set("ig_voucher_valid_days", event.target.value)}
              />
              <span className="tiny muted">1–60</span>
            </label>
            <label className="field">
              <span>Daily try-on limit</span>
              <input
                className="input"
                type="number"
                min={LIMITS.dailyLimit.min}
                max={LIMITS.dailyLimit.max}
                value={form.ig_daily_tryon_limit}
                onChange={(event) => set("ig_daily_tryon_limit", event.target.value)}
              />
              <span className="tiny muted">0–500 per day (India time). 0 = no new try-ons.</span>
            </label>
            <label className="field">
              <span>Store address</span>
              <input
                className="input"
                value={form.store_address}
                maxLength={LIMITS.address}
                onChange={(event) => set("store_address", event.target.value)}
              />
            </label>
            <label className="field">
              <span>Google Maps link</span>
              <input
                className="input"
                type="url"
                value={form.store_maps_url}
                placeholder="https://maps.app.goo.gl/…"
                onChange={(event) => set("store_maps_url", event.target.value)}
              />
            </label>
          </div>

          <div className="row">
            <button className="btn btn-primary" type="submit" disabled={saving}>
              {saving ? "Saving…" : "Save"}
            </button>
            {message ? <span className={message.ok ? "tiny muted" : "error-text"}>{message.text}</span> : null}
          </div>
        </form>
      )}
    </section>
  );
}

// --------------------------------------------------------------- funnel

const FUNNEL_ITEMS: { label: string; value: (w: FunnelWindow) => string }[] = [
  { label: "Comments → DMs sent", value: (w) => `${w.comments} → ${w.dms_sent}` },
  { label: "Opened", value: (w) => String(w.opened) },
  { label: "Outside city", value: (w) => String(w.outside_city) },
  { label: "Try-ons sent", value: (w) => String(w.tryons_sent) },
  { label: "Failed", value: (w) => String(w.failed) },
  { label: "Limit reached", value: (w) => String(w.limit_reached) },
  { label: "Leads", value: (w) => String(w.leads) },
  { label: "Opted out", value: (w) => String(w.opted_out) },
];

function FunnelSection({ session, shopId }: { session: AdminSession; shopId: string }) {
  const [funnel, setFunnel] = useState<Funnel | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      setFunnel(await adminFetch<Funnel>(session, `${instagramBase(shopId)}/funnel`));
      setError("");
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setLoading(false);
    }
  }, [session, shopId]);

  useEffect(() => {
    void load();
  }, [load]);

  return (
    <section className="section">
      <div className="row spread">
        <div>
          <h2>Funnel</h2>
          <p className="tiny muted">Days in India time. Each comment is counted at the step it has reached now.</p>
        </div>
        <button className="btn btn-small" type="button" onClick={() => void load()} disabled={loading}>
          {loading ? "Loading…" : "Refresh"}
        </button>
      </div>
      {error ? <p className="error-text">Could not load the funnel: {error}</p> : null}
      {funnel ? (
        <div className="table-wrap">
          <table className="table table-compact ig-funnel">
            <thead>
              <tr>
                <th />
                {FUNNEL_ITEMS.map((item) => (
                  <th key={item.label} className="num">
                    {item.label}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {(
                [
                  ["Last 7 days", funnel.last_7_days],
                  ["Last 30 days", funnel.last_30_days],
                ] as const
              ).map(([label, window]) => (
                <tr key={label}>
                  <td className="cell-title">{label}</td>
                  {FUNNEL_ITEMS.map((item) => (
                    <td key={item.label} className="num">
                      {item.value(window)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
    </section>
  );
}

// --------------------------------------------------------------- leads

function LeadsSection({ session, shopId, shopName }: { session: AdminSession; shopId: string; shopName: string }) {
  const today = new Date();
  const [page, setPage] = useState(1);
  const [data, setData] = useState<LeadsPage | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [dateFrom, setDateFrom] = useState(indiaDate(new Date(today.getTime() - 29 * 86_400_000)));
  const [dateTo, setDateTo] = useState(indiaDate(today));
  const [downloading, setDownloading] = useState(false);
  const [downloadError, setDownloadError] = useState("");

  const load = useCallback(async () => {
    setLoading(true);
    try {
      setData(await adminFetch<LeadsPage>(session, `${instagramBase(shopId)}/leads?page=${page}`));
      setError("");
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setLoading(false);
    }
  }, [session, shopId, page]);

  useEffect(() => {
    void load();
  }, [load]);

  async function handleDownload() {
    setDownloading(true);
    setDownloadError("");
    try {
      const query = new URLSearchParams();
      if (dateFrom) query.set("date_from", dateFrom);
      if (dateTo) query.set("date_to", dateTo);
      const slug = shopName.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "shop";
      await downloadAdminFile(
        session,
        `${instagramBase(shopId)}/leads.csv?${query.toString()}`,
        `instagram-leads-${slug}-${indiaDate(new Date())}.csv`
      );
    } catch (err) {
      setDownloadError(`Download failed: ${errorMessage(err)}`);
    } finally {
      setDownloading(false);
    }
  }

  const leads = data?.leads ?? [];
  return (
    <section className="section">
      <div className="row spread">
        <div>
          <h2>Leads</h2>
          <p className="tiny muted">Customers who gave their WhatsApp number. Times in India time.</p>
        </div>
        <div className="row">
          <label className="field ig-date">
            <span>From</span>
            <input className="input" type="date" value={dateFrom} onChange={(event) => setDateFrom(event.target.value)} />
          </label>
          <label className="field ig-date">
            <span>To</span>
            <input className="input" type="date" value={dateTo} onChange={(event) => setDateTo(event.target.value)} />
          </label>
          <button className="btn" type="button" onClick={() => void handleDownload()} disabled={downloading}>
            {downloading ? "Preparing…" : "Download CSV"}
          </button>
          <button className="btn btn-small" type="button" onClick={() => void load()} disabled={loading}>
            Refresh
          </button>
        </div>
      </div>
      {downloadError ? <p className="error-text">{downloadError}</p> : null}
      {error ? <p className="error-text">Could not load leads: {error}</p> : null}
      <div className="table-wrap">
        <table className="table table-compact">
          <thead>
            <tr>
              <th>Date</th>
              <th>Phone number</th>
              <th>City</th>
              <th>Post</th>
              <th>Voucher</th>
              <th>Voucher valid until</th>
              <th>WhatsApp</th>
              <th>Opted out</th>
            </tr>
          </thead>
          <tbody>
            {leads.length === 0 ? (
              <tr>
                <td colSpan={8} className="empty-cell">
                  {loading ? "Loading…" : "No leads yet."}
                </td>
              </tr>
            ) : (
              leads.map((lead) => (
                <tr key={lead.id} className={lead.opted_out_at ? "ig-opted-out" : undefined}>
                  <td>{formatIndiaTime(lead.created_at)}</td>
                  <td className="mono">{lead.phone_number ? `+${lead.phone_number}` : "—"}</td>
                  <td>{lead.city || "—"}</td>
                  <td>
                    {lead.post_permalink ? (
                      <a href={lead.post_permalink} target="_blank" rel="noreferrer">
                        Open ↗
                      </a>
                    ) : (
                      "—"
                    )}
                  </td>
                  <td className="mono">{lead.voucher_code || "—"}</td>
                  <td>{lead.voucher_expires_at ? formatIndiaTime(lead.voucher_expires_at) : "—"}</td>
                  <td>{lead.whatsapp_status || "—"}</td>
                  <td>{lead.opted_out_at ? formatIndiaTime(lead.opted_out_at) : "—"}</td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
      {data && (page > 1 || data.has_more) ? (
        <div className="row">
          <button className="btn btn-small" type="button" onClick={() => setPage(page - 1)} disabled={page <= 1 || loading}>
            ← Newer
          </button>
          <span className="tiny muted">
            Page {page}
            {data.total !== null ? ` of ${Math.max(1, Math.ceil(data.total / data.page_size))} · ${data.total} leads` : ""}
          </span>
          <button className="btn btn-small" type="button" onClick={() => setPage(page + 1)} disabled={!data.has_more || loading}>
            Older →
          </button>
        </div>
      ) : null}
    </section>
  );
}

// --------------------------------------------------------------- page

export function InstagramPage() {
  const { session, shopId, shop } = useShopScreen();
  const [connected, setConnected] = useState<boolean | null>(null);

  return (
    <div className="page">
      <header className="page-head">
        <div>
          <h1>Instagram</h1>
          <p className="muted">{shop.name}</p>
        </div>
      </header>

      <div className="stack-lg">
        <InstagramSection session={session} shopId={shopId} onStatus={setConnected} />
        <SettingsSection session={session} shopId={shopId} connected={connected} />
        <FunnelSection session={session} shopId={shopId} />
        <InstagramPostsSection session={session} shopId={shopId} />
        <LeadsSection session={session} shopId={shopId} shopName={shop.name} />
      </div>
    </div>
  );
}
