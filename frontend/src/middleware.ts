import { defineMiddleware } from "astro:middleware"

export const onRequest = defineMiddleware(({ request, redirect }, next) => {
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

	return next()
})
