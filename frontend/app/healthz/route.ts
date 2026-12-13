import { API_BASE_URL } from "@/lib/api";

// Health check of the frontend *including* its way to the backend (API_INTERNAL_URL in
// Docker): 200 only when the Next.js server can reach the backend's /health. Used by the
// container's HEALTHCHECK and by deploy/deploy.sh - a page that renders "Could not reach
// the backend" still answers 200, so checking "/" alone would not notice.
export const dynamic = "force-dynamic";

export async function GET() {
  try {
    const res = await fetch(`${API_BASE_URL}/health`, {
      cache: "no-store",
      signal: AbortSignal.timeout(3000),
    });
    if (res.ok) {
      return Response.json({ status: "ok" });
    }
    return Response.json({ status: "backend error", backend_status: res.status }, { status: 503 });
  } catch {
    return Response.json({ status: "backend unreachable" }, { status: 503 });
  }
}
