import { defineMiddleware } from "astro:middleware"
import { promisify } from "node:util"
import { brotliCompress, gzip } from "node:zlib"

const gzipAsync = promisify(gzip)
const brotliAsync = promisify(brotliCompress)

const COMPRESSIBLE = /^(text\/|application\/(json|xml|javascript)|image\/svg\+xml)/
const MIN_BYTES = 1024

// Railway's edge does not compress, and Astro's node adapter does not either,
// so HTML and the ~8 MB /data/map.json would go out raw. Brotli (quality 4,
// fast) when accepted, else gzip.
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
	const accept = request.headers.get("accept-encoding") ?? ""
	const useBr = /\bbr\b/.test(accept)
	if (!useBr && !/\bgzip\b/.test(accept)) return response

	const body = Buffer.from(await response.arrayBuffer())
	const headers = new Headers(response.headers)
	headers.append("Vary", "Accept-Encoding")
	if (body.length < MIN_BYTES) {
		headers.set("Content-Length", String(body.length))
		return new Response(body, { status: response.status, headers })
	}
	const out = useBr
		? await brotliAsync(body, { params: { 1: 4 } }) // BROTLI_PARAM_QUALITY = 1
		: await gzipAsync(body, { level: 6 })
	headers.set("Content-Encoding", useBr ? "br" : "gzip")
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

	// Redirect non-www to www in production
	if (host === "urbanhazardmaps.com") {
		url.protocol = "https:"
		url.hostname = "www.urbanhazardmaps.com"
		url.port = ""
		return redirect(url.toString(), 301)
	}

	return compress(request, await next())
})
