import type { APIRoute } from "astro"
import { GET as indexGet } from "./sitemap-index.xml"

// /sitemap.xml is the conventional location; serve the same index.
export const GET: APIRoute = (ctx) => indexGet(ctx)
