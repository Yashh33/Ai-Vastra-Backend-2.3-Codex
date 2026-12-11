import { useCallback, useEffect, useRef, useState, type ChangeEvent } from "react";

import { adminFetch } from "../../lib/api";
import { instagramBase, LIMITS, PIECE_TYPES, type InstagramPost, type PostsPage } from "../../lib/instagram";
import { errorMessage } from "../../lib/promptLibrary";
import type { AdminSession } from "../../lib/types";

const REFRESH_MS = 10_000;

function isWorking(status: string) {
  return status === "pending" || status === "preparing";
}

function statusPill(post: InstagramPost) {
  if (post.status === "ready") return <span className="pill pill-ok">Ready</span>;
  if (post.status === "failed") return <span className="pill pill-bad">Failed</span>;
  if (isWorking(post.status)) return <span className="pill pill-run">Preparing</span>;
  return <span className="pill">{post.status}</span>;
}

function ImageSlot({ label, url, post }: { label: string; url: string | null; post: InstagramPost }) {
  let body;
  if (url) {
    body = (
      <a href={url} target="_blank" rel="noreferrer">
        <img src={url} alt={label} loading="lazy" />
      </a>
    );
  } else if (isWorking(post.status)) {
    body = <span className="muted">Preparing…</span>;
  } else if (post.status === "failed") {
    body = <span className="error-text">Failed: {post.error || "unknown error"}</span>;
  } else {
    body = <span className="muted">—</span>;
  }
  return (
    <figure className="ig-img-slot">
      <div className="ig-img-box">{body}</div>
      <figcaption className="tiny muted">{label}</figcaption>
    </figure>
  );
}

function PostCard({
  session,
  shopId,
  initial,
}: {
  session: AdminSession;
  shopId: string;
  initial: InstagramPost;
}) {
  const postUrl = `${instagramBase(shopId)}/posts/${encodeURIComponent(initial.id)}`;
  const [post, setPost] = useState(initial);
  const [pieceType, setPieceType] = useState(initial.piece_type || "unknown");
  const [voucherText, setVoucherText] = useState(initial.voucher_text || "");
  const [voucherDays, setVoucherDays] = useState(initial.voucher_valid_days?.toString() || "");
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState("");
  const [message, setMessage] = useState<{ ok: boolean; text: string } | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);

  const applyPost = useCallback((next: InstagramPost, resetForm: boolean) => {
    setPost(next);
    if (resetForm) {
      setPieceType(next.piece_type || "unknown");
      setVoucherText(next.voucher_text || "");
      setVoucherDays(next.voucher_valid_days?.toString() || "");
      setDirty(false);
    }
  }, []);

  useEffect(() => {
    applyPost(initial, true);
  }, [initial, applyPost]);

  // Every 10 s while the worker is on it.
  useEffect(() => {
    if (!isWorking(post.status)) return;
    const timer = window.setInterval(async () => {
      try {
        const next = await adminFetch<InstagramPost>(session, postUrl);
        setPost(next);
        if (!dirty) setPieceType(next.piece_type || "unknown");
      } catch {
        // try again on the next tick
      }
    }, REFRESH_MS);
    return () => window.clearInterval(timer);
  }, [post.status, session, postUrl, dirty]);

  function edit<T>(setter: (value: T) => void) {
    return (value: T) => {
      setter(value);
      setDirty(true);
      setMessage(null);
    };
  }

  async function handleSave() {
    setBusy("save");
    setMessage(null);
    try {
      const body: Record<string, unknown> = { voucher_text: voucherText, voucher_valid_days: voucherDays };
      if ((PIECE_TYPES as readonly string[]).includes(pieceType)) body.piece_type = pieceType;
      applyPost(await adminFetch<InstagramPost>(session, postUrl, { method: "PUT", body: JSON.stringify(body) }), true);
      setMessage({ ok: true, text: "Saved." });
    } catch (err) {
      setMessage({ ok: false, text: errorMessage(err) });
    } finally {
      setBusy("");
    }
  }

  async function handleSwap(event: ChangeEvent<HTMLInputElement>) {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (!file) return;
    if (file.size > LIMITS.maxImageBytes) {
      setMessage({ ok: false, text: "The photo is over 10 MB. Upload a smaller one." });
      return;
    }
    setBusy("swap");
    setMessage(null);
    try {
      const form = new FormData();
      form.append("file", file);
      if ((PIECE_TYPES as readonly string[]).includes(pieceType)) form.append("piece_type", pieceType);
      const next = await adminFetch<InstagramPost>(session, `${postUrl}/image`, { method: "POST", body: form });
      applyPost(next, !dirty);
      setMessage({
        ok: true,
        text: next.status === "ready" ? "Photo uploaded and saved." : "Photo uploaded. The model image is being made again.",
      });
    } catch (err) {
      setMessage({ ok: false, text: `Swap failed: ${errorMessage(err)}` });
    } finally {
      setBusy("");
    }
  }

  async function handleRetry() {
    setBusy("retry");
    setMessage(null);
    try {
      await adminFetch(session, `/admin/instagram/posts/${encodeURIComponent(post.id)}/requeue`, { method: "POST" });
      setPost({ ...post, status: "pending", error: null });
      setMessage({ ok: true, text: "Queued again." });
    } catch (err) {
      setMessage({ ok: false, text: `Retry failed: ${errorMessage(err)}` });
    } finally {
      setBusy("");
    }
  }

  return (
    <article className="card ig-post-card">
      <div className="row spread">
        <div className="row tight">
          {statusPill(post)}
          {post.is_overridden ? <span className="pill pill-warn">Own photo</span> : null}
          <span className="tiny muted">{post.media_type || ""}</span>
        </div>
        {post.permalink ? (
          <a className="tiny" href={post.permalink} target="_blank" rel="noreferrer">
            Open on Instagram ↗
          </a>
        ) : null}
      </div>

      <div className="ig-post-images">
        <ImageSlot label="Picked image" url={post.source_frame_url} post={post} />
        {/* The model image is off by default: no empty box when a post has none. */}
        {post.model_image_url ? <ImageSlot label="Model image" url={post.model_image_url} post={post} /> : null}
      </div>

      {post.caption ? <p className="tiny muted ig-caption">{post.caption}</p> : null}
      <p className="tiny muted">
        {post.sessions_count} session{post.sessions_count === 1 ? "" : "s"} · {post.tryons_sent_count} try-on
        {post.tryons_sent_count === 1 ? "" : "s"} sent
      </p>

      <label className="field">
        <span>Piece type</span>
        <select className="input" value={pieceType} onChange={(event) => edit(setPieceType)(event.target.value)}>
          {(PIECE_TYPES as readonly string[]).includes(pieceType) ? null : (
            <option value={pieceType} disabled>
              {pieceType || "unknown"}
            </option>
          )}
          {PIECE_TYPES.map((type) => (
            <option key={type} value={type}>
              {type}
            </option>
          ))}
        </select>
      </label>
      <div className="ig-voucher-row">
        <label className="field">
          <span>Voucher text</span>
          <input
            className="input"
            value={voucherText}
            maxLength={LIMITS.voucherText}
            placeholder="Shop default"
            onChange={(event) => edit(setVoucherText)(event.target.value)}
          />
        </label>
        <label className="field">
          <span>Days</span>
          <input
            className="input"
            type="number"
            min={LIMITS.voucherDays.min}
            max={LIMITS.voucherDays.max}
            value={voucherDays}
            placeholder="Default"
            onChange={(event) => edit(setVoucherDays)(event.target.value)}
          />
        </label>
      </div>

      <div className="row">
        <button className="btn btn-primary btn-small" type="button" onClick={() => void handleSave()} disabled={!!busy || !dirty}>
          {busy === "save" ? "Saving…" : "Save"}
        </button>
        <button
          className="btn btn-small"
          type="button"
          onClick={() => fileInput.current?.click()}
          disabled={!!busy || post.status === "preparing"}
          title={post.status === "preparing" ? "Wait until preparing has finished" : "Upload a jewellery photo of this piece"}
        >
          {busy === "swap" ? "Uploading…" : "Swap image"}
        </button>
        {post.status === "failed" ? (
          <button className="btn btn-small" type="button" onClick={() => void handleRetry()} disabled={!!busy}>
            {busy === "retry" ? "Queuing…" : "Retry"}
          </button>
        ) : null}
        <input
          ref={fileInput}
          type="file"
          accept="image/jpeg,image/png,image/webp"
          hidden
          onChange={(event) => void handleSwap(event)}
        />
      </div>
      {message ? <p className={message.ok ? "tiny muted" : "error-text"}>{message.text}</p> : null}
    </article>
  );
}

export function InstagramPostsSection({ session, shopId }: { session: AdminSession; shopId: string }) {
  const [page, setPage] = useState(1);
  const [data, setData] = useState<PostsPage | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    setLoading(true);
    try {
      setData(await adminFetch<PostsPage>(session, `${instagramBase(shopId)}/posts?page=${page}`));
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

  const posts = data?.posts ?? [];
  return (
    <section className="section">
      <div className="row spread">
        <div>
          <h2>Posts</h2>
          <p className="tiny muted">
            A post appears here after its first matching comment. Picture links stay valid 15 minutes: click Refresh
            after that.
          </p>
        </div>
        <button className="btn btn-small" type="button" onClick={() => void load()} disabled={loading}>
          {loading ? "Loading…" : "Refresh"}
        </button>
      </div>
      {error ? <p className="error-text">Could not load posts: {error}</p> : null}
      {posts.length === 0 && !loading && !error ? <p className="muted">No posts yet.</p> : null}
      <div className="ig-post-grid">
        {posts.map((post) => (
          <PostCard key={post.id} session={session} shopId={shopId} initial={post} />
        ))}
      </div>
      {data && (page > 1 || data.has_more) ? (
        <div className="row">
          <button className="btn btn-small" type="button" onClick={() => setPage(page - 1)} disabled={page <= 1 || loading}>
            ← Newer
          </button>
          <span className="tiny muted">
            Page {page}
            {data.total !== null ? ` of ${Math.max(1, Math.ceil(data.total / data.page_size))}` : ""}
          </span>
          <button className="btn btn-small" type="button" onClick={() => setPage(page + 1)} disabled={!data.has_more || loading}>
            Older →
          </button>
        </div>
      ) : null}
    </section>
  );
}
