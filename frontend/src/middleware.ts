import { defineMiddleware } from "astro:middleware"
import { createHash } from "node:crypto"
import { promisify } from "node:util"
import { brotliCompress, constants, gzip } from "node:zlib"
import { pickEncoding } from "./lib/encoding"

const gzipAsync = promisify(gzip)
const brotliAsync = promisify(brotliCompress)

const COMPRESSIBLE = /^(text\/|application\/(json|xml|javascript)|image\/svg\+xml)/
const MIN_BYTES = 1024

// Railway's edge does not compress, and Astro's node adapter does not either,
// so HTML and the ~8 MB /data/map.json would go out raw. Brotli (quality 4,
// fast) when accepted, else gzip.

// Compressed copies of large bodies, keyed by encoding + content hash, so a
// 5-minute-cacheable payload (map.json) is compressed once per data version,
// not once per request. In-flight work is shared; entries are capped.
const CACHE_MIN_BYTES = 64 * 1024
const CACHE_MAX_ENTRIES = 8
const compressedCache = new Map<string, Promise<Buffer>>()

function compressCached(body: Buffer, enc: "br" | "gzip"): Promise<Buffer> {
	const run = () =>
		enc === "br"
			? brotliAsync(body, { params: { [constants.BROTLI_PARAM_QUALITY]: 4 } })
			: gzipAsync(body, { level: 6 })
	if (body.length < CACHE_MIN_BYTES) return run()
	const key = `${enc}:${createHash("sha1").update(body).digest("hex")}`
	const hit = compressedCache.get(key)
	if (hit) {
		// refresh recency
		compressedCache.delete(key)
		compressedCache.set(key, hit)
		return hit
	}
	const p = run()
	p.catch(() => compressedCache.delete(key))
	compressedCache.set(key, p)
	while (compressedCache.size > CACHE_MAX_ENTRIES) {
		const oldest = compressedCache.keys().next().value
		if (oldest === undefined) break
		compressedCache.delete(oldest)
	}
	return p
}

async function compress(request: Request, response: Response): Promise<Response> {
	const type = response.headers.get("content-type") ?? ""
	if (
		!response.body ||
		response.headers.has("content-encoding") ||
		response.status < 200 ||
		response.status === 204 ||
		response.status === 304 ||
		request.method === "HEAD" ||
		!COMPRESSIBLE.test(type)
	) {
		return response
	}
	// Every compressible response varies by Accept-Encoding, including the
	// identity ones, so shared caches never mix the two.
	const headers = new Headers(response.headers)
	headers.append("Vary", "Accept-Encoding")
	const enc = pickEncoding(request.headers.get("accept-encoding") ?? "")
	const body = Buffer.from(await response.arrayBuffer())
	if (!enc || body.length < MIN_BYTES) {
		headers.set("Content-Length", String(body.length))
		return new Response(body, { status: response.status, headers })
	}
	const out = await compressCached(body, enc)
	headers.set("Content-Encoding", enc)
	headers.set("Content-Length", String(out.length))
	return new Response(out, { status: response.status, headers })
}

export const onRequest = defineMiddleware(async ({ request, redirect }, next) => {
	const url = new URL(request.url)
	// Behind Railway's proxy the request URL can carry an internal host, so
	// prefer the forwarded/Host header the client actually used.
	const host = (
		request.headers.get("x-forwarded-host") ??
		request.headers.get("host") ??
		url.hostname
	)
		.split(",")[0]
		.trim()
		.split(":")[0]

	// Redirect non-www to www in production (health probes are exempt)
	if (host === "urbanhazardmaps.com" && url.pathname !== "/health") {
		url.protocol = "https:"
		url.hostname = "www.urbanhazardmaps.com"
		url.port = ""
		return redirect(url.toString(), 301)
	}

	return compress(request, await next())
})
