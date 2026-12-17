import type { APIRoute } from "astro"
import { fetchPageStats } from "../lib/bucket"

const SITE = "https://www.urbanhazardmaps.com"

function slugify(name: string): string {
	return name
		.toLowerCase()
		.replace(/[^a-z0-9]+/g, "-")
		.replace(/^-|-$/g, "")
}

export const GET: APIRoute = async () => {
	const stats = await fetchPageStats("needles")

	const lastmod = stats.generated ? `<lastmod>${stats.generated.slice(0, 10)}</lastmod>` : ""
	const entry = (path: string) => `  <url><loc>${SITE}${path}</loc>${lastmod}</url>`
	const urls = [
		entry("/"),
		entry(`/methodology`),
		entry(`/data-quality`),
		entry(`/mattress`),
		entry(`/fix`),
		...stats.hoods.map((h) => entry(`/neighborhoods/${h.slug || slugify(h.name)}`)),
	]

	const xml = `<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
${urls.join("\n")}
</urlset>`

	return new Response(xml, {
		headers: { "Content-Type": "application/xml; charset=utf-8" },
	})
}
