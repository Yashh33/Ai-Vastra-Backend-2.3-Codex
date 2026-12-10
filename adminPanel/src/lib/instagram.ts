import type { AdminSession } from "./types";

/** Same lists and limits as the backend (instagram_tryon/shop_admin_api.py). */
export const PIECE_TYPES = ["earrings", "necklace", "ring", "bangle", "set", "other"] as const;
export type PieceType = (typeof PIECE_TYPES)[number];

export const LIMITS = {
  keywords: { maxItems: 30, maxLength: 30 },
  cities: { maxItems: 20, maxLength: 40 },
  voucherText: 80,
  voucherDays: { min: 1, max: 60 },
  dailyLimit: { min: 0, max: 500 },
  address: 200,
  maxImageBytes: 10 * 1024 * 1024,
};

export type InstagramSettings = {
  ig_enabled: boolean;
  ig_keywords: string[];
  ig_allowed_cities: string[];
  ig_voucher_text: string | null;
  ig_voucher_valid_days: number | null;
  ig_daily_tryon_limit: number | null;
  store_address: string | null;
  store_maps_url: string | null;
  instagram_connected: boolean;
};

export type FunnelWindow = {
  from: string;
  total_sessions: number;
  total_leads: number;
  opted_out_leads: number;
  comments: number;
  dms_sent: number;
  opened: number;
  outside_city: number;
  tryons_sent: number;
  failed: number;
  limit_reached: number;
  leads: number;
  opted_out: number;
  by_status: Record<string, number>;
};

export type Funnel = {
  timezone: string;
  last_7_days: FunnelWindow;
  last_30_days: FunnelWindow;
};

export type InstagramPost = {
  id: string;
  ig_media_id: string;
  permalink: string | null;
  caption: string | null;
  media_type: string | null;
  piece_type: string | null;
  status: "pending" | "preparing" | "ready" | "failed" | string;
  error: string | null;
  is_overridden: boolean;
  voucher_text: string | null;
  voucher_valid_days: number | null;
  prepared_at: string | null;
  created_at: string | null;
  source_frame_url: string | null;
  model_image_url: string | null;
  sessions_count: number;
  tryons_sent_count: number;
};

export type PostsPage = {
  page: number;
  page_size: number;
  total: number | null;
  has_more: boolean;
  posts: InstagramPost[];
};

export type InstagramLead = {
  id: string;
  created_at: string | null;
  phone_number: string | null;
  city: string | null;
  post_permalink: string | null;
  voucher_code: string | null;
  voucher_expires_at: string | null;
  whatsapp_status: string | null;
  opted_out_at: string | null;
};

export type LeadsPage = {
  page: number;
  page_size: number;
  total: number | null;
  has_more: boolean;
  leads: InstagramLead[];
};

export function instagramBase(shopId: string) {
  return `/admin/shops/${encodeURIComponent(shopId)}/instagram`;
}

/** Date and time in India, e.g. "11 Dec 2026, 1:30 pm". */
export function formatIndiaTime(value: string | null | undefined): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString("en-IN", {
    timeZone: "Asia/Kolkata",
    day: "numeric",
    month: "short",
    year: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
}

/** YYYY-MM-DD of a date in India. */
export function indiaDate(date: Date): string {
  return date.toLocaleDateString("en-CA", { timeZone: "Asia/Kolkata" });
}

/** Downloads a file from an admin endpoint (the secret goes in a header, so no plain link). */
export async function downloadAdminFile(session: AdminSession, path: string, fallbackName: string): Promise<void> {
  const response = await fetch(`${session.apiBaseUrl}${path}`, {
    headers: { "x-admin-secret": session.adminSecret },
  });
  if (!response.ok) {
    let detail = `HTTP ${response.status}`;
    try {
      const payload = (await response.json()) as { detail?: unknown };
      if (typeof payload.detail === "string" && payload.detail.trim()) detail = payload.detail;
    } catch {
      // keep the HTTP status
    }
    throw new Error(detail);
  }
  const disposition = response.headers.get("content-disposition") || "";
  const match = /filename="?([^";]+)"?/i.exec(disposition);
  const blob = await response.blob();
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = match ? match[1] : fallbackName;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
