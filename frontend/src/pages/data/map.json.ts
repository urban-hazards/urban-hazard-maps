import type { APIRoute } from "astro"
import { fetchMarkers, fetchPoints } from "../../lib/bucket"

// Map points and markers for the home page heatmap, fetched client-side so
// they are not serialized into the HTML (which was ~14 MB).
//
// Only a complete response gets the long public cache. Any fetch error or an
// empty point layer returns 503 + no-store so a CDN or browser never keeps a
// blank map.
const unavailable = () =>
	new Response(JSON.stringify({ error: "map data unavailable" }), {
		status: 503,
		headers: {
			"Content-Type": "application/json; charset=utf-8",
			"Cache-Control": "no-store",
			"Retry-After": "60",
		},
	})

export const GET: APIRoute = async () => {
	try {
		const [
			needlePoints,
			encampmentPoints,
			wastePoints,
			needleMarkers,
			encampmentMarkers,
			wasteMarkers,
		] = await Promise.all([
			fetchPoints("needles"),
			fetchPoints("encampments"),
			fetchPoints("waste"),
			fetchMarkers("needles"),
			fetchMarkers("encampments"),
			fetchMarkers("waste"),
		])
		const layers = [needlePoints, encampmentPoints, wastePoints]
		const markers = [needleMarkers, encampmentMarkers, wasteMarkers]
		if (
			layers.some((l) => !Array.isArray(l) || l.length === 0) ||
			markers.some((m) => !Array.isArray(m))
		) {
			console.error("map.json: empty or malformed layer, returning 503")
			return unavailable()
		}
		return new Response(
			JSON.stringify({
				needlePoints,
				encampmentPoints,
				wastePoints,
				needleMarkers,
				encampmentMarkers,
				wasteMarkers,
			}),
			{
				headers: {
					"Content-Type": "application/json; charset=utf-8",
					"Cache-Control": "public, max-age=300, stale-while-revalidate=3600",
				},
			},
		)
	} catch (err) {
		console.error("map.json: fetch failed", err)
		return unavailable()
	}
}
